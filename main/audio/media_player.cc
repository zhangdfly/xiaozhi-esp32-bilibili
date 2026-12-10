#include "media_player.h"

#include <array>
#include <chrono>
#include <condition_variable>
#include <new>
#include <utility>

#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include "board.h"
#include "fixed_queue.h"
#include "http.h"
#include "ogg_demuxer.h"

namespace {
constexpr int kHttpTimeoutMs = 15000;
constexpr size_t kHttpReadBufferSize = 1024;
constexpr size_t kBufferedPacketCapacity = 128;
constexpr size_t kReadHighWatermark = 64;
constexpr size_t kReadyPacketCount = 8;
constexpr uint32_t kMediaTaskStackSize = 10240;
constexpr UBaseType_t kMediaTaskPriority = 1;

bool IsHttpsUrl(const std::string& url) { return url.compare(0, 8, "https://") == 0; }

bool IsOggContentType(const std::string& content_type) {
    return content_type.compare(0, 9, "audio/ogg") == 0 ||
           content_type.compare(0, 15, "application/ogg") == 0;
}
}  // namespace

struct MediaPlayer::Session {
    std::mutex mutex;
    std::condition_variable condition;
    FixedQueue<std::unique_ptr<AudioStreamPacket>, kBufferedPacketCapacity> packets;
    std::string audio_url;
    std::string bearer_token;
    BufferedCallback buffered_callback;
    FinishedCallback finished_callback;
    uint32_t playback_id = 0;
    uint32_t audio_generation = 0;
    uint32_t media_position_ms = 0;
    bool active = true;
    bool cancelled = false;
    bool output_enabled = false;
    bool buffered_notified = false;
    bool worker_running = true;
    bool all_packets_submitted = false;
    bool completion_reported = false;
    bool packet_error = false;
    bool audio_packet_received = false;
};

struct MediaPlayer::WorkerContext {
    MediaPlayer* player;
    std::shared_ptr<Session> session;
};

MediaPlayer::MediaPlayer(AudioService& audio_service) : audio_service_(audio_service) {}

MediaPlayer::~MediaPlayer() { Stop(); }

bool MediaPlayer::Prepare(std::string audio_url, std::string bearer_token, uint32_t playback_id,
                          BufferedCallback buffered_callback, FinishedCallback finished_callback) {
    if (playback_id == 0 || !IsHttpsUrl(audio_url) || bearer_token.empty()) {
        return false;
    }

    auto session = std::make_shared<Session>();
    session->audio_url = std::move(audio_url);
    session->bearer_token = std::move(bearer_token);
    session->playback_id = playback_id;
    session->buffered_callback = std::move(buffered_callback);
    session->finished_callback = std::move(finished_callback);

    std::shared_ptr<Session> previous;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        previous = std::move(current_session_);
        current_session_ = session;
    }
    if (previous != nullptr) {
        std::lock_guard<std::mutex> lock(previous->mutex);
        previous->active = false;
        previous->cancelled = true;
        previous->buffered_callback = nullptr;
        previous->finished_callback = nullptr;
        previous->packets.clear();
        previous->condition.notify_all();
    }

    auto context = new (std::nothrow) WorkerContext{this, session};
    if (context == nullptr) {
        CompleteSession(session, "Failed to allocate media worker context");
        return false;
    }
    BaseType_t created = xTaskCreate(WorkerEntry, "media_http", kMediaTaskStackSize, context,
                                     kMediaTaskPriority, nullptr);
    if (created != pdPASS) {
        delete context;
        CompleteSession(session, "Failed to create media HTTP task");
        return false;
    }
    return true;
}

void MediaPlayer::SetOutputEnabled(uint32_t playback_id, bool enabled) {
    std::shared_ptr<Session> session;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        session = current_session_;
    }
    if (session == nullptr) {
        return;
    }
    std::lock_guard<std::mutex> lock(session->mutex);
    if (!session->active || session->playback_id != playback_id) {
        return;
    }
    if (enabled) {
        session->audio_generation = audio_service_.GetPlaybackGeneration();
    }
    session->output_enabled = enabled;
    session->condition.notify_all();
}

void MediaPlayer::Stop() {
    std::shared_ptr<Session> session;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        session = std::move(current_session_);
    }
    if (session == nullptr) {
        return;
    }
    std::lock_guard<std::mutex> lock(session->mutex);
    session->active = false;
    session->cancelled = true;
    session->buffered_callback = nullptr;
    session->finished_callback = nullptr;
    session->packets.clear();
    session->condition.notify_all();
}

void MediaPlayer::OnAudioOutputDrained() {
    std::shared_ptr<Session> session;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        session = current_session_;
    }
    if (session == nullptr) {
        return;
    }

    bool complete = false;
    {
        std::lock_guard<std::mutex> lock(session->mutex);
        complete = session->active && session->all_packets_submitted;
    }
    if (complete) {
        CompleteSession(session, "");
    }
}

bool MediaPlayer::IsActive() const {
    std::lock_guard<std::mutex> lock(mutex_);
    return current_session_ != nullptr;
}

void MediaPlayer::WorkerEntry(void* arg) {
    std::unique_ptr<WorkerContext> context(static_cast<WorkerContext*>(arg));
    context->player->WorkerTask(context->session);
    vTaskDelete(nullptr);
}

void MediaPlayer::WorkerTask(const std::shared_ptr<Session>& session) {
    auto network = Board::GetInstance().GetNetwork();
    if (network == nullptr) {
        CompleteSession(session, "Network interface is unavailable");
        return;
    }
    auto http = network->CreateHttp(0);
    if (http == nullptr) {
        CompleteSession(session, "Failed to create media HTTP client");
        return;
    }
    http->SetTimeout(kHttpTimeoutMs);
    http->SetKeepAlive(false);
    http->SetHeader("Authorization", "Bearer " + session->bearer_token);
    http->SetHeader("Accept", "audio/ogg, application/ogg");
    http->SetHeader("Accept-Encoding", "identity");

    auto opened = http->Open("GET", session->audio_url);
    if (!opened) {
        CompleteSession(session, "Failed to open media stream: " + opened.error().ToString());
        return;
    }
    auto status = http->GetStatusCode();
    if (!status) {
        http->Close();
        CompleteSession(session, "Failed to read media HTTP status: " + status.error().ToString());
        return;
    }
    if (*status < 200 || *status >= 300) {
        http->Close();
        CompleteSession(session, "Media gateway returned HTTP " + std::to_string(*status));
        return;
    }
    if (!IsOggContentType(http->GetResponseHeader("content-type"))) {
        http->Close();
        CompleteSession(session, "Media gateway returned a non-Ogg response");
        return;
    }

    auto demuxer = std::make_unique<OggDemuxer>();
    demuxer->OnPacket(
        [session](const uint8_t* data, int sample_rate, int frame_duration_ms, size_t size) {
            std::lock_guard<std::mutex> lock(session->mutex);
            if (!session->active || session->cancelled || session->packet_error) {
                return;
            }
            if (session->packets.full()) {
                session->packet_error = true;
                return;
            }

            auto packet = std::make_unique<AudioStreamPacket>();
            packet->sample_rate = sample_rate;
            packet->frame_duration = frame_duration_ms;
            packet->playback_id = session->playback_id;
            packet->media_position_ms = session->media_position_ms;
            packet->payload.assign(data, data + size);
            session->media_position_ms += frame_duration_ms;
            if (!session->packets.push_back(std::move(packet))) {
                session->packet_error = true;
                return;
            }
            session->audio_packet_received = true;
        });

    auto buffer = std::make_unique<std::array<char, kHttpReadBufferSize>>();
    bool stream_complete = false;
    std::string stream_error;
    while (true) {
        if (!DrainBufferedPackets(session) || !WaitForReadCapacity(session)) {
            break;
        }
        bool needs_drain = false;
        {
            std::lock_guard<std::mutex> lock(session->mutex);
            if (!session->active || session->cancelled) {
                break;
            }
            needs_drain = session->output_enabled && !session->packets.empty();
        }
        if (needs_drain) {
            continue;
        }

        auto read = http->Read(buffer->data(), buffer->size());
        if (!read) {
            stream_error = "Failed to read media stream: " + read.error().ToString();
            break;
        }
        if (*read == 0) {
            stream_complete = demuxer->Finish();
            if (!stream_complete) {
                stream_error = "Media Ogg stream ended before a complete audio stream";
            }
            break;
        }
        if (*read < 0) {
            stream_error = "Media gateway returned a negative HTTP read length";
            break;
        }
        demuxer->Process(reinterpret_cast<const uint8_t*>(buffer->data()), *read);
        if (demuxer->HasError()) {
            stream_error = "Media gateway returned an invalid Ogg/Opus stream";
            break;
        }
        {
            std::lock_guard<std::mutex> lock(session->mutex);
            if (session->packet_error) {
                stream_error = "Media prebuffer exceeded its bounded queue";
                break;
            }
        }
        NotifyBuffered(session);
    }
    http->Close();

    bool audio_packet_received = false;
    {
        std::lock_guard<std::mutex> lock(session->mutex);
        session->worker_running = false;
        if (!session->active || session->cancelled) {
            return;
        }
        audio_packet_received = session->audio_packet_received;
    }
    if (!stream_error.empty()) {
        CompleteSession(session, std::move(stream_error));
        return;
    }
    if (!stream_complete) {
        return;
    }
    if (!audio_packet_received) {
        CompleteSession(session, "Media Ogg stream contains no audio packets");
        return;
    }

    NotifyBuffered(session);
    while (true) {
        if (!DrainBufferedPackets(session)) {
            return;
        }
        std::unique_lock<std::mutex> lock(session->mutex);
        if (!session->active || session->cancelled) {
            return;
        }
        if (session->packets.empty()) {
            session->all_packets_submitted = true;
            break;
        }
        session->condition.wait_for(lock, std::chrono::milliseconds(250));
    }

    if (audio_service_.IsPlaybackIdle()) {
        CompleteSession(session, "");
    }
}

void MediaPlayer::CompleteSession(const std::shared_ptr<Session>& session, std::string error) {
    FinishedCallback callback;
    uint32_t playback_id = 0;
    {
        std::lock_guard<std::mutex> lock(session->mutex);
        if (!session->active || session->cancelled || session->completion_reported) {
            return;
        }
        session->completion_reported = true;
        session->active = false;
        session->packets.clear();
        playback_id = session->playback_id;
        callback = std::move(session->finished_callback);
        session->buffered_callback = nullptr;
        session->condition.notify_all();
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (current_session_ == session) {
            current_session_.reset();
        }
    }
    if (callback) {
        callback(playback_id, error);
    }
}

void MediaPlayer::NotifyBuffered(const std::shared_ptr<Session>& session) {
    BufferedCallback callback;
    uint32_t playback_id = 0;
    {
        std::lock_guard<std::mutex> lock(session->mutex);
        if (!session->active || session->cancelled || session->buffered_notified ||
            session->packets.empty()) {
            return;
        }
        if (session->packets.size() < kReadyPacketCount && session->worker_running) {
            return;
        }
        session->buffered_notified = true;
        playback_id = session->playback_id;
        callback = session->buffered_callback;
    }
    if (callback) {
        callback(playback_id);
    }
}

bool MediaPlayer::DrainBufferedPackets(const std::shared_ptr<Session>& session) {
    while (true) {
        std::unique_ptr<AudioStreamPacket> packet;
        uint32_t audio_generation = 0;
        {
            std::lock_guard<std::mutex> lock(session->mutex);
            if (!session->active || session->cancelled) {
                return false;
            }
            if (!session->output_enabled || session->packets.empty()) {
                return true;
            }
            packet = std::move(session->packets.front());
            session->packets.pop_front();
            audio_generation = session->audio_generation;
            session->condition.notify_all();
        }

        if (!audio_service_.PushPacketToDecodeQueue(std::move(packet), true, audio_generation)) {
            bool output_still_enabled = false;
            uint32_t current_audio_generation = 0;
            {
                std::lock_guard<std::mutex> lock(session->mutex);
                if (!session->active || session->cancelled) {
                    return false;
                }
                output_still_enabled = session->output_enabled;
                current_audio_generation = session->audio_generation;
            }
            if (!output_still_enabled || current_audio_generation != audio_generation) {
                continue;
            }
            CompleteSession(session, "Audio decoder stopped accepting media packets");
            return false;
        }
    }
}

bool MediaPlayer::WaitForReadCapacity(const std::shared_ptr<Session>& session) {
    std::unique_lock<std::mutex> lock(session->mutex);
    while (session->active && !session->cancelled && !session->output_enabled &&
           (session->buffered_notified || session->packets.size() >= kReadHighWatermark)) {
        session->condition.wait_for(lock, std::chrono::milliseconds(250));
    }
    return session->active && !session->cancelled;
}
