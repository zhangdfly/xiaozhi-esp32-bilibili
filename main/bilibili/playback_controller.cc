#include "playback_controller.h"

#include <algorithm>
#include <cctype>
#include <new>
#include <utility>

#include <esp_log.h>

namespace {
constexpr uint32_t kWorkerStackSize = 8192;
constexpr UBaseType_t kWorkerPriority = 2;
constexpr int64_t kPreparationTimeoutUs = 26LL * 1000 * 1000;
constexpr int64_t kServerTtsGraceUs = 4000LL * 1000;
const char* TAG = "BilibiliPlayback";

std::string TrimAsciiWhitespace(std::string value) {
    auto first = std::find_if_not(value.begin(), value.end(),
                                  [](unsigned char ch) { return std::isspace(ch); });
    auto last = std::find_if_not(value.rbegin(), value.rend(), [](unsigned char ch) {
                    return std::isspace(ch);
                }).base();
    if (first >= last) {
        return {};
    }
    return std::string(first, last);
}

bool HasAtMostUtf8Characters(const std::string& value, size_t maximum_characters) {
    size_t offset = 0;
    size_t characters = 0;
    while (offset < value.size()) {
        const uint8_t first = static_cast<uint8_t>(value[offset]);
        size_t length = 0;
        uint32_t codepoint = 0;
        if (first <= 0x7f) {
            length = 1;
            codepoint = first;
        } else if ((first & 0xe0) == 0xc0) {
            length = 2;
            codepoint = first & 0x1f;
        } else if ((first & 0xf0) == 0xe0) {
            length = 3;
            codepoint = first & 0x0f;
        } else if ((first & 0xf8) == 0xf0) {
            length = 4;
            codepoint = first & 0x07;
        } else {
            return false;
        }
        if (offset + length > value.size()) {
            return false;
        }
        for (size_t index = 1; index < length; ++index) {
            const uint8_t continuation = static_cast<uint8_t>(value[offset + index]);
            if ((continuation & 0xc0) != 0x80) {
                return false;
            }
            codepoint = (codepoint << 6) | (continuation & 0x3f);
        }
        if ((length == 2 && codepoint < 0x80) || (length == 3 && codepoint < 0x800) ||
            (length == 4 && codepoint < 0x10000) || codepoint > 0x10ffff ||
            (codepoint >= 0xd800 && codepoint <= 0xdfff)) {
            return false;
        }
        offset += length;
        if (++characters > maximum_characters) {
            return false;
        }
    }
    return true;
}
}  // namespace

struct BilibiliPlaybackController::Request {
    uint32_t generation;
    std::string query;
    int page;
    std::mutex mutex;
    RequestCompletion completion;

    Request(uint32_t generation, std::string query, int page, RequestCompletion completion)
        : generation(generation),
          query(std::move(query)),
          page(page),
          completion(std::move(completion)) {}

    void Complete(std::expected<BilibiliPlaybackReady, std::string> result) {
        RequestCompletion callback;
        {
            std::lock_guard<std::mutex> lock(mutex);
            callback = std::move(completion);
        }
        if (callback) {
            callback(std::move(result));
        }
    }
};

BilibiliPlaybackController::BilibiliPlaybackController(AudioService& audio_service,
                                                       std::string endpoint,
                                                       std::string media_url_prefix,
                                                       std::string bearer_token)
    : audio_service_(audio_service),
      mcp_client_(std::move(endpoint), std::move(media_url_prefix), std::move(bearer_token)),
      media_player_(audio_service) {}

BilibiliPlaybackController::~BilibiliPlaybackController() {
    prewarm_cancelled_.store(true);
    worker_stopped_.store(true);
    condition_.notify_all();
    media_player_.Stop();
    if (request_timer_ != nullptr) {
        esp_timer_stop(request_timer_);
        esp_timer_delete(request_timer_);
        request_timer_ = nullptr;
    }
    if (output_timer_ != nullptr) {
        esp_timer_stop(output_timer_);
        esp_timer_delete(output_timer_);
        output_timer_ = nullptr;
    }
}

bool BilibiliPlaybackController::Start() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (worker_started_) {
        return true;
    }

    esp_timer_create_args_t timer_args = {
        .callback = OutputTimerEntry,
        .arg = this,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "bili_output",
        .skip_unhandled_events = true,
    };
    if (esp_timer_create(&timer_args, &output_timer_) != ESP_OK) {
        ESP_LOGE(TAG, "Failed to create playback output timer");
        return false;
    }
    timer_args.callback = RequestTimerEntry;
    timer_args.name = "bili_request";
    if (esp_timer_create(&timer_args, &request_timer_) != ESP_OK) {
        esp_timer_delete(output_timer_);
        output_timer_ = nullptr;
        ESP_LOGE(TAG, "Failed to create playback request timer");
        return false;
    }
    BaseType_t created = xTaskCreate(WorkerEntry, "bili_resolve", kWorkerStackSize, this,
                                     kWorkerPriority, &worker_task_);
    if (created != pdPASS) {
        esp_timer_delete(request_timer_);
        request_timer_ = nullptr;
        esp_timer_delete(output_timer_);
        output_timer_ = nullptr;
        ESP_LOGE(TAG, "Failed to create Bilibili resolve worker");
        return false;
    }
    worker_started_ = true;
    return true;
}

void BilibiliPlaybackController::PrewarmSession() {
    if (!mcp_client_.IsConfigured()) {
        return;
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!worker_started_ || worker_stopped_.load() || state_ != State::Idle ||
            pending_request_ != nullptr || current_request_ != nullptr) {
            return;
        }
        prewarm_cancelled_.store(false);
        prewarm_requested_ = true;
    }
    condition_.notify_all();
}

std::expected<void, std::string> BilibiliPlaybackController::RequestPlayback(
    std::string query, int page, bool server_audio_active, RequestCompletion completion) {
    query = TrimAsciiWhitespace(std::move(query));
    if (query.empty() || !HasAtMostUtf8Characters(query, 200)) {
        return std::unexpected("query must contain 1 to 200 valid UTF-8 characters");
    }
    if (page < 1 || page > 100) {
        return std::unexpected("page must be between 1 and 100");
    }
    if (!mcp_client_.IsConfigured()) {
        return std::unexpected(
            "Bilibili audio is enabled but its Music MCP configuration is "
            "invalid");
    }

    const uint32_t generation = AdvanceGeneration();
    auto request =
        std::make_shared<Request>(generation, std::move(query), page, std::move(completion));

    std::shared_ptr<Request> previous_pending;
    std::shared_ptr<Request> previous_current;
    bool timer_started = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!worker_started_ || worker_stopped_.load()) {
            return std::unexpected("Bilibili playback worker is unavailable");
        }
        const bool should_reset_decoder = !server_audio_active || state_ == State::Playing;
        prewarm_requested_ = false;
        CancelOutputTimerLocked();
        CancelRequestTimerLocked();
        previous_pending = std::move(pending_request_);
        previous_current = std::move(current_request_);
        media_player_.Stop();
        if (should_reset_decoder) {
            audio_service_.ResetDecoder();
        }
        pending_request_ = request;
        current_request_ = request;
        current_descriptor_.reset();
        SetStateLocked(State::Resolving);
        media_started_ = false;
        server_tts_seen_ = server_audio_active;
        server_tts_active_ = server_audio_active;
        waiting_for_server_audio_drain_ = false;
        server_audio_drained_ = !server_audio_active;
        timer_started = ArmRequestTimerLocked(generation);
        if (!timer_started) {
            pending_request_.reset();
            current_request_.reset();
            SetStateLocked(State::Idle);
            media_started_ = false;
            server_tts_seen_ = false;
            server_tts_active_ = false;
            server_audio_drained_ = false;
        }
    }
    if (previous_pending != nullptr && previous_pending != previous_current) {
        previous_pending->Complete(std::unexpected("Playback request was replaced"));
    }
    if (previous_current != nullptr) {
        previous_current->Complete(std::unexpected("Playback request was replaced"));
    }
    if (!timer_started) {
        return std::unexpected("Failed to start playback preparation timer");
    }
    condition_.notify_all();
    return {};
}

bool BilibiliPlaybackController::Stop() {
    const uint32_t event_generation = AdvanceGeneration();

    std::shared_ptr<Request> pending;
    std::shared_ptr<Request> current;
    FinishedCallback finished_callback;
    bool had_active = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        prewarm_requested_ = false;
        prewarm_cancelled_.store(true);
        had_active = state_ != State::Idle || pending_request_ != nullptr ||
                     current_request_ != nullptr || media_player_.IsActive();
        CancelOutputTimerLocked();
        CancelRequestTimerLocked();
        pending = std::move(pending_request_);
        current = std::move(current_request_);
        current_descriptor_.reset();
        SetStateLocked(State::Idle);
        media_started_ = false;
        server_tts_seen_ = false;
        server_tts_active_ = false;
        waiting_for_server_audio_drain_ = false;
        server_audio_drained_ = false;
        finished_callback = finished_callback_;
        media_player_.Stop();
        audio_service_.ResetDecoder();
    }
    if (pending != nullptr && pending != current) {
        pending->Complete(std::unexpected("Playback request was cancelled"));
    }
    if (current != nullptr) {
        current->Complete(std::unexpected("Playback request was cancelled"));
    }
    if (had_active && finished_callback) {
        finished_callback(event_generation, "");
    }
    condition_.notify_all();
    return had_active;
}

bool BilibiliPlaybackController::OnServerTtsStarted() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ == State::Idle) {
        return false;
    }
    CancelOutputTimerLocked();
    const bool should_reset_decoder = (state_ == State::Playing) || !server_tts_active_;
    server_tts_seen_ = true;
    server_tts_active_ = true;
    waiting_for_server_audio_drain_ = false;
    server_audio_drained_ = false;
    if (state_ == State::Playing) {
        SetStateLocked(State::Ready);
    }
    if (media_started_) {
        media_player_.SetOutputEnabled(generation_.load(), false);
    }
    if (should_reset_decoder) {
        audio_service_.ResetDecoder();
    }
    return should_reset_decoder;
}

void BilibiliPlaybackController::OnServerTtsStopped() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ == State::Idle) {
        return;
    }
    CancelOutputTimerLocked();
    server_tts_seen_ = true;
    server_tts_active_ = false;
    waiting_for_server_audio_drain_ = true;
    server_audio_drained_ = false;
    if (state_ == State::Playing) {
        SetStateLocked(State::Ready);
    }
    if (media_started_) {
        media_player_.SetOutputEnabled(generation_.load(), false);
    }
}

void BilibiliPlaybackController::OnAudioOutputDrained() {
    uint32_t generation = 0;
    bool start_media = false;
    bool resume_media = false;
    std::string playback_url;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (state_ != State::Idle && waiting_for_server_audio_drain_) {
            waiting_for_server_audio_drain_ = false;
            server_audio_drained_ = true;
            if (state_ == State::Ready) {
                generation = generation_.load();
                if (media_started_) {
                    SetStateLocked(State::Playing);
                    resume_media = true;
                } else if (current_descriptor_ != std::nullopt) {
                    SetStateLocked(State::Playing);
                    media_started_ = true;
                    playback_url = current_descriptor_->playback_url;
                    start_media = true;
                }
            }
        }
    }
    if (start_media) {
        StartMediaPlayback(generation, std::move(playback_url));
        return;
    }
    if (resume_media) {
        media_player_.SetOutputEnabled(generation, true);
    }
    media_player_.OnAudioOutputDrained();
}

bool BilibiliPlaybackController::IsActive() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return state_ != State::Idle || pending_request_ != nullptr || current_request_ != nullptr;
}

bool BilibiliPlaybackController::IsCurrentGeneration(uint32_t generation) const {
    return generation_.load() == generation;
}

void BilibiliPlaybackController::SetReadyCallback(ReadyCallback callback) {
    std::lock_guard<std::mutex> lock(mutex_);
    ready_callback_ = std::move(callback);
}

void BilibiliPlaybackController::SetFinishedCallback(FinishedCallback callback) {
    std::lock_guard<std::mutex> lock(mutex_);
    finished_callback_ = std::move(callback);
}

void BilibiliPlaybackController::WorkerEntry(void* arg) {
    auto* controller = static_cast<BilibiliPlaybackController*>(arg);
    controller->WorkerTask();
    vTaskDelete(nullptr);
}

void BilibiliPlaybackController::OutputTimerEntry(void* arg) {
    static_cast<BilibiliPlaybackController*>(arg)->ResumeAfterOutputDelay();
}

void BilibiliPlaybackController::RequestTimerEntry(void* arg) {
    static_cast<BilibiliPlaybackController*>(arg)->HandleRequestTimeout();
}

void BilibiliPlaybackController::WorkerTask() {
    while (!worker_stopped_.load()) {
        std::shared_ptr<Request> request;
        bool run_prewarm = false;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            condition_.wait(lock, [this]() {
                return worker_stopped_.load() || pending_request_ != nullptr || prewarm_requested_;
            });
            if (worker_stopped_.load()) {
                break;
            }
            if (pending_request_ != nullptr) {
                prewarm_requested_ = false;
                request = std::move(pending_request_);
            } else if (prewarm_requested_) {
                prewarm_requested_ = false;
                run_prewarm = true;
            }
        }

        if (run_prewarm) {
            auto prewarmed = mcp_client_.PrewarmSession(
                [this]() { return worker_stopped_.load() || prewarm_cancelled_.load(); });
            if (!prewarmed) {
                ESP_LOGW(TAG, "Music MCP session prewarm failed: %s", prewarmed.error().c_str());
            } else {
                ESP_LOGI(TAG, "Music MCP session ready");
            }
            continue;
        }

        auto descriptor = mcp_client_.ResolveBilibiliAudio(
            request->query, request->page, [this, generation = request->generation]() {
                return worker_stopped_.load() || generation_.load() != generation;
            });
        if (!descriptor) {
            FailRequest(request, std::move(descriptor.error()));
            continue;
        }
        if (generation_.load() != request->generation) {
            request->Complete(std::unexpected("Playback request was cancelled"));
            continue;
        }
        HandleResolved(request, std::move(*descriptor));
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        worker_task_ = nullptr;
    }
}

void BilibiliPlaybackController::HandleResolved(const std::shared_ptr<Request>& request,
                                                BilibiliAudioDescriptor descriptor) {
    ReadyCallback ready_callback;
    BilibiliPlaybackReady ready;
    bool cancelled = false;
    bool start_media = false;
    std::string playback_url;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (generation_.load() != request->generation || current_request_ != request) {
            cancelled = true;
        } else {
            CancelRequestTimerLocked();
            SetStateLocked(State::Ready);
            media_started_ = false;
            current_descriptor_ = std::move(descriptor);
            ready.generation = request->generation;
            ready.media_id = current_descriptor_->media_id;
            ready.title = current_descriptor_->title;
            ready_callback = ready_callback_;

            if (server_tts_active_ || waiting_for_server_audio_drain_) {
                start_media = false;
            } else if (server_tts_seen_ && server_audio_drained_) {
                SetStateLocked(State::Playing);
                media_started_ = true;
                playback_url = current_descriptor_->playback_url;
                start_media = true;
            } else if (!ArmOutputTimerLocked(request->generation)) {
                SetStateLocked(State::Playing);
                media_started_ = true;
                playback_url = current_descriptor_->playback_url;
                start_media = true;
            }
        }
    }
    if (cancelled) {
        request->Complete(std::unexpected("Playback request was cancelled"));
        return;
    }
    if (ready_callback) {
        ready_callback(ready);
    }
    request->Complete(ready);
    if (start_media) {
        StartMediaPlayback(ready.generation, std::move(playback_url));
    }
}

void BilibiliPlaybackController::StartMediaPlayback(uint32_t generation, std::string playback_url) {
    if (generation_.load() != generation) {
        return;
    }
    bool prepared = media_player_.Prepare(
        std::move(playback_url), mcp_client_.bearer_token(), generation, [](uint32_t) {},
        [this](uint32_t finished_generation, const std::string& error) {
            HandleMediaFinished(finished_generation, error);
        });
    if (!prepared) {
        HandleMediaFinished(generation, "Failed to start media playback");
        return;
    }
    bool should_enable = false;
    bool stale = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (generation_.load() != generation || state_ == State::Idle) {
            stale = true;
        } else {
            should_enable = (state_ == State::Playing);
        }
    }
    if (stale) {
        media_player_.Stop();
        return;
    }
    if (should_enable) {
        media_player_.SetOutputEnabled(generation, true);
    }
}

void BilibiliPlaybackController::HandleMediaFinished(uint32_t generation, std::string error) {
    std::shared_ptr<Request> request;
    FinishedCallback finished_callback;
    uint32_t event_generation = 0;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (generation_.load() != generation || state_ == State::Idle) {
            return;
        }
        const bool should_reset_decoder = !error.empty() && (!server_tts_active_ || media_started_);
        CancelOutputTimerLocked();
        CancelRequestTimerLocked();
        SetStateLocked(State::Idle);
        media_started_ = false;
        request = std::move(current_request_);
        pending_request_.reset();
        current_descriptor_.reset();
        server_tts_seen_ = false;
        server_tts_active_ = false;
        waiting_for_server_audio_drain_ = false;
        server_audio_drained_ = false;
        finished_callback = finished_callback_;
        event_generation = generation_.load();
        if (should_reset_decoder) {
            audio_service_.ResetDecoder();
        }
    }
    if (request != nullptr && !error.empty()) {
        request->Complete(std::unexpected(error));
    }
    if (!error.empty()) {
        ESP_LOGE(TAG, "Media playback failed: %s", error.c_str());
    }
    if (finished_callback) {
        finished_callback(event_generation, error);
    }
}

void BilibiliPlaybackController::FailRequest(const std::shared_ptr<Request>& request,
                                             std::string error) {
    FinishedCallback finished_callback;
    bool cancelled = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (generation_.load() != request->generation || current_request_ != request) {
            cancelled = true;
        } else {
            const bool should_reset_decoder = !server_tts_active_ || media_started_;
            CancelOutputTimerLocked();
            CancelRequestTimerLocked();
            SetStateLocked(State::Idle);
            media_started_ = false;
            current_request_.reset();
            current_descriptor_.reset();
            server_tts_seen_ = false;
            server_tts_active_ = false;
            waiting_for_server_audio_drain_ = false;
            server_audio_drained_ = false;
            finished_callback = finished_callback_;
            media_player_.Stop();
            if (should_reset_decoder) {
                audio_service_.ResetDecoder();
            }
        }
    }
    if (cancelled) {
        request->Complete(std::unexpected("Playback request was cancelled"));
        return;
    }
    request->Complete(std::unexpected(error));
    if (finished_callback) {
        finished_callback(request->generation, error);
    }
}

uint32_t BilibiliPlaybackController::AdvanceGeneration() {
    uint32_t generation = generation_.fetch_add(1) + 1;
    if (generation == 0) {
        generation = generation_.fetch_add(1) + 1;
    }
    return generation;
}

bool BilibiliPlaybackController::ArmOutputTimerLocked(uint32_t generation) {
    if (output_timer_ == nullptr) {
        return false;
    }
    esp_timer_stop(output_timer_);
    output_timer_generation_ = generation;
    output_timer_armed_ = esp_timer_start_once(output_timer_, kServerTtsGraceUs) == ESP_OK;
    return output_timer_armed_;
}

void BilibiliPlaybackController::CancelOutputTimerLocked() {
    output_timer_armed_ = false;
    if (output_timer_ != nullptr) {
        esp_timer_stop(output_timer_);
    }
}

bool BilibiliPlaybackController::ArmRequestTimerLocked(uint32_t generation) {
    if (request_timer_ == nullptr) {
        return false;
    }
    esp_timer_stop(request_timer_);
    request_timer_generation_ = generation;
    request_timer_armed_ = esp_timer_start_once(request_timer_, kPreparationTimeoutUs) == ESP_OK;
    return request_timer_armed_;
}

void BilibiliPlaybackController::CancelRequestTimerLocked() {
    request_timer_armed_ = false;
    if (request_timer_ != nullptr) {
        esp_timer_stop(request_timer_);
    }
}

void BilibiliPlaybackController::HandleRequestTimeout() {
    std::shared_ptr<Request> request;
    FinishedCallback finished_callback;
    uint32_t event_generation = 0;
    constexpr char kTimeoutError[] = "Playback preparation timed out";
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!request_timer_armed_) {
            return;
        }
        request_timer_armed_ = false;
        const uint32_t timed_out_generation = request_timer_generation_;
        if (generation_.load() != timed_out_generation || state_ != State::Resolving ||
            current_request_ == nullptr) {
            return;
        }

        const bool should_reset_decoder = !server_tts_active_ || media_started_;
        event_generation = AdvanceGeneration();
        CancelOutputTimerLocked();
        pending_request_.reset();
        request = std::move(current_request_);
        current_descriptor_.reset();
        SetStateLocked(State::Idle);
        media_started_ = false;
        server_tts_seen_ = false;
        server_tts_active_ = false;
        waiting_for_server_audio_drain_ = false;
        server_audio_drained_ = false;
        finished_callback = finished_callback_;
        media_player_.Stop();
        if (should_reset_decoder) {
            audio_service_.ResetDecoder();
        }
    }
    request->Complete(std::unexpected(kTimeoutError));
    if (finished_callback) {
        finished_callback(event_generation, kTimeoutError);
    }
    condition_.notify_all();
}

void BilibiliPlaybackController::ResumeAfterOutputDelay() {
    uint32_t generation = 0;
    bool start_media = false;
    bool resume_media = false;
    std::string playback_url;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!output_timer_armed_) {
            return;
        }
        output_timer_armed_ = false;
        generation = output_timer_generation_;
        if (generation_.load() != generation || state_ != State::Ready || server_tts_seen_ ||
            server_tts_active_ || waiting_for_server_audio_drain_) {
            return;
        }
        if (media_started_) {
            SetStateLocked(State::Playing);
            resume_media = true;
        } else if (current_descriptor_ != std::nullopt) {
            SetStateLocked(State::Playing);
            media_started_ = true;
            playback_url = current_descriptor_->playback_url;
            start_media = true;
        }
    }
    if (start_media) {
        StartMediaPlayback(generation, std::move(playback_url));
    } else if (resume_media) {
        media_player_.SetOutputEnabled(generation, true);
    }
}
