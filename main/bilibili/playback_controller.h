#ifndef BILIBILI_PLAYBACK_CONTROLLER_H_
#define BILIBILI_PLAYBACK_CONTROLLER_H_

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <expected>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>

#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include "audio_service.h"
#include "external_mcp_client.h"
#include "media_player.h"

struct BilibiliPlaybackReady {
    uint32_t generation = 0;
    std::string media_id;
    std::string title;
};

class BilibiliPlaybackController {
public:
    using RequestCompletion =
        std::function<void(std::expected<BilibiliPlaybackReady, std::string>)>;
    using ReadyCallback = std::function<void(const BilibiliPlaybackReady&)>;
    using FinishedCallback = std::function<void(uint32_t generation, const std::string& error)>;

    BilibiliPlaybackController(AudioService& audio_service, std::string endpoint,
                               std::string media_url_prefix, std::string bearer_token);
    ~BilibiliPlaybackController();

    bool Start();
    void PrewarmSession();
    std::expected<void, std::string> RequestPlayback(std::string query, int page,
                                                     bool server_audio_active,
                                                     RequestCompletion completion);
    bool Stop();

    bool OnServerTtsStarted();
    void OnServerTtsStopped();
    void OnAudioOutputDrained();

    bool IsActive() const;
    bool IsPlaying() const { return playing_.load(std::memory_order_acquire); }
    bool IsCurrentGeneration(uint32_t generation) const;
    void SetReadyCallback(ReadyCallback callback);
    void SetFinishedCallback(FinishedCallback callback);

private:
    enum class State {
        Idle,
        Resolving,
        Ready,
        Playing,
    };

    struct Request;

    AudioService& audio_service_;
    ExternalMcpClient mcp_client_;
    MediaPlayer media_player_;
    mutable std::mutex mutex_;
    std::condition_variable condition_;
    std::shared_ptr<Request> pending_request_;
    std::shared_ptr<Request> current_request_;
    std::optional<BilibiliAudioDescriptor> current_descriptor_;
    ReadyCallback ready_callback_;
    FinishedCallback finished_callback_;
    TaskHandle_t worker_task_ = nullptr;
    esp_timer_handle_t output_timer_ = nullptr;
    esp_timer_handle_t request_timer_ = nullptr;
    std::atomic<uint32_t> generation_{0};
    std::atomic<bool> worker_stopped_{false};
    std::atomic<bool> prewarm_cancelled_{false};
    std::atomic<bool> playing_{false};
    State state_ = State::Idle;
    bool worker_started_ = false;
    bool prewarm_requested_ = false;
    bool media_started_ = false;
    bool server_tts_seen_ = false;
    bool server_tts_active_ = false;
    bool waiting_for_server_audio_drain_ = false;
    bool server_audio_drained_ = false;
    bool output_timer_armed_ = false;
    uint32_t output_timer_generation_ = 0;
    bool request_timer_armed_ = false;
    uint32_t request_timer_generation_ = 0;

    static void WorkerEntry(void* arg);
    static void OutputTimerEntry(void* arg);
    static void RequestTimerEntry(void* arg);
    void WorkerTask();
    void HandleResolved(const std::shared_ptr<Request>& request,
                        BilibiliAudioDescriptor descriptor);
    void StartMediaPlayback(uint32_t generation, std::string playback_url);
    void HandleMediaFinished(uint32_t generation, std::string error);
    void FailRequest(const std::shared_ptr<Request>& request, std::string error);
    uint32_t AdvanceGeneration();
    void SetStateLocked(State next) {
        state_ = next;
        playing_.store(next == State::Playing, std::memory_order_release);
    }
    bool ArmOutputTimerLocked(uint32_t generation);
    void CancelOutputTimerLocked();
    bool ArmRequestTimerLocked(uint32_t generation);
    void CancelRequestTimerLocked();
    void HandleRequestTimeout();
    void ResumeAfterOutputDelay();
};

#endif  // BILIBILI_PLAYBACK_CONTROLLER_H_
