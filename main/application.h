#ifndef _APPLICATION_H_
#define _APPLICATION_H_

#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/event_groups.h>
#include <freertos/task.h>

#include <atomic>
#include <cstdint>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include "ambient_listen_policy.h"
#include "audio_service.h"
#include "device_state.h"
#include "device_state_machine.h"
#include "idle_emotion_policy.h"
#include "notify/notify_player.h"
#include "ota.h"
#include "protocol.h"
#if CONFIG_BILIBILI_AUDIO_ENABLED
#include "bilibili/playback_controller.h"
#endif

// Main event bits
#define MAIN_EVENT_SCHEDULE (1 << 0)
#define MAIN_EVENT_SEND_AUDIO (1 << 1)
#define MAIN_EVENT_WAKE_WORD_DETECTED (1 << 2)
#define MAIN_EVENT_VAD_CHANGE (1 << 3)
#define MAIN_EVENT_ERROR (1 << 4)
#define MAIN_EVENT_ACTIVATION_DONE (1 << 5)
#define MAIN_EVENT_CLOCK_TICK (1 << 6)
#define MAIN_EVENT_NETWORK_CONNECTED (1 << 7)
#define MAIN_EVENT_NETWORK_DISCONNECTED (1 << 8)
#define MAIN_EVENT_TOGGLE_CHAT (1 << 9)
#define MAIN_EVENT_START_LISTENING (1 << 10)
#define MAIN_EVENT_STOP_LISTENING (1 << 11)
#define MAIN_EVENT_STATE_CHANGED (1 << 12)
#define MAIN_EVENT_PLAYBACK_DRAINED (1 << 13)
#define MAIN_EVENT_AMBIENT_TICK (1 << 14)
#define MAIN_EVENT_CANCEL_LISTENING (1 << 15)

enum AecMode {
    kAecOff,
    kAecOnDeviceSide,
    kAecOnServerSide,
};

class Application {
public:
    static Application& GetInstance() {
        static Application instance;
        return instance;
    }
    // Delete copy constructor and assignment operator
    Application(const Application&) = delete;
    Application& operator=(const Application&) = delete;

    /**
     * Initialize the application
     * This sets up display, audio, network callbacks, etc.
     * Network connection starts asynchronously.
     */
    void Initialize();

    /**
     * Run the main event loop
     * This function runs in the main task and never returns.
     * It handles all events including network, state changes, and user interactions.
     */
    void Run();

    DeviceState GetDeviceState() const { return state_machine_.GetState(); }
    bool IsVoiceDetected() const { return audio_service_.IsVoiceDetected(); }

    /**
     * Request state transition
     * Returns true if transition was successful
     */
    bool SetDeviceState(DeviceState state);

    /**
     * Schedule a callback to be executed in the main task
     */
    void Schedule(std::function<void()>&& callback);

    /**
     * Alert with status, message, emotion and optional sound
     */
    void Alert(const char* status, const char* message, const char* emotion = "",
               const std::string_view& sound = "");
    void DismissAlert();

    void AbortSpeaking(AbortReason reason);

    /**
     * Toggle chat state (event-based, thread-safe)
     * Sends MAIN_EVENT_TOGGLE_CHAT to be handled in Run()
     */
    void ToggleChatState();

    /**
     * Start listening (event-based, thread-safe)
     * Sends MAIN_EVENT_START_LISTENING to be handled in Run()
     */
    void StartListening();

    /**
     * Stop listening (event-based, thread-safe)
     * Sends MAIN_EVENT_STOP_LISTENING to be handled in Run()
     */
    void StopListening();

    /**
     * Cancel an active or pending manual listening session without triggering
     * server ASR/LLM processing (event-based, thread-safe)
     * Sends MAIN_EVENT_CANCEL_LISTENING to be handled in Run()
     */
    void CancelListening();

    /**
     * Lock-free check whether Bilibili music is actively playing (never true during AI speech).
     */
    bool IsBilibiliPlaying() const;

    /**
     * Thread-safe request to stop active Bilibili music playback without aborting AI speech.
     */
    void InterruptMusicPlayback();

    void Reboot();
    void WakeWordInvoke(const std::string& wake_word);
    bool UpgradeFirmware(const std::string& url, const std::string& version = "");
    bool UpgradeAssets(const std::string& url, const std::string& sha256);
    bool CanEnterSleepMode();
    void SendMcpMessage(const std::string& payload);
    void RegisterMcpBroadcastCallback(std::function<void(const std::string&)> callback);
    void SetAecMode(AecMode mode);
    AecMode GetAecMode() const { return aec_mode_; }
    void PlaySound(const std::string_view& sound);
    AudioService& GetAudioService() { return audio_service_; }
    AmbientStatus GetAmbientStatus();
    AmbientStatus SetAmbientMode(AmbientMode mode, int duration_minutes);
    void SetIdleExternalChannelGraceMs(int64_t grace_ms);

    /**
     * Reset protocol resources (thread-safe)
     * Can be called from any task to release resources allocated after network connected
     * This includes closing audio channel, resetting protocol and ota objects
     */
    void ResetProtocol();

private:
    Application();
    ~Application();

    std::mutex mutex_;
    std::deque<std::function<void()>> main_tasks_;
    std::unique_ptr<Protocol> protocol_;
    EventGroupHandle_t event_group_ = nullptr;
    esp_timer_handle_t clock_timer_handle_ = nullptr;
    esp_timer_handle_t ambient_timer_handle_ = nullptr;
    bool ambient_timer_running_ = false;
    DeviceStateMachine state_machine_;
    std::atomic<ListeningMode> listening_mode_{kListeningModeAutoStop};
    AecMode aec_mode_ = kAecOff;
    std::string last_error_message_;
    AudioService audio_service_;
    mutable std::mutex ambient_mutex_;
    AmbientListenPolicy ambient_policy_;
    mutable std::mutex idle_emotion_mutex_;
    IdleEmotionPolicy idle_emotion_policy_;
    std::string last_idle_emotion_;
    std::atomic<bool> ambient_silent_opening_{false};
    std::atomic<bool> ambient_wake_awaiting_tts_{false};
    std::atomic<int64_t> ambient_wake_started_ms_{0};
    std::atomic<int64_t> idle_external_channel_grace_ms_{kAmbientDefaultIdleExternalChannelGraceMs};
    NotifyPlayer notify_player_;
#if CONFIG_BILIBILI_AUDIO_ENABLED
    BilibiliPlaybackController bilibili_playback_;
#endif
    uint32_t notification_playback_id_ = 0;
    std::unique_ptr<Ota> ota_;

    std::function<void(const std::string&)> mcp_broadcast_callback_;

    bool has_server_time_ = false;
    std::atomic<bool> aborted_{false};
    bool assets_version_checked_ = false;
    bool assets_download_failed_this_boot_ = false;
    bool play_popup_on_listening_ =
        false;  // Flag to play popup sound after state changes to listening
    bool pending_listening_start_ =
        false;  // Waiting for playback to drain before starting listening (auto mode)
    std::atomic<bool> manual_listen_hold_active_{false};
    std::atomic<uint64_t> audio_channel_generation_{0};
    bool pending_manual_listening_ = false;
    int clock_ticks_ = 0;
    TaskHandle_t activation_task_handle_ = nullptr;

    // Event handlers
    void HandleStateChangedEvent();
    void HandleToggleChatEvent();
    void HandleStartListeningEvent();
    void HandleStopListeningEvent();
    void HandleCancelListeningEvent();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
    void HandleActivationDoneEvent();
    void HandleWakeWordDetectedEvent();
    void ContinueOpenAudioChannel(ListeningMode mode);
    void BeginWakeWordInvoke(const std::string& wake_word);
    void ContinueWakeWordInvoke(const std::string& wake_word);
    void StartListeningAudio();
    void ConfigureWakeWordForListening();
    void StartNotification(std::string audio_url, std::vector<NotifySubtitle> subtitles);
    void StopNotification();
    void HandleNotificationFinished(uint32_t playback_id, bool success);
#if CONFIG_BILIBILI_AUDIO_ENABLED
    void RegisterBilibiliTools();
    bool StopBilibiliPlayback();
#endif

    // Activation task (runs in background)
    void ActivationTask();

    // Helper methods
    void CheckAssetsVersion();
    void CheckNewVersion();
    void InitializeProtocol();
    void ShowActivationCode(const std::string& code, const std::string& message);
    void SetListeningMode(ListeningMode mode);
    ListeningMode GetDefaultListeningMode() const;

    static int64_t NowMs();
    bool IsBilibiliActive() const;
    bool IsAmbientSessionActive() const;
    bool IsAmbientWakeActive() const;
    bool IsIdleBusy() const;
    AmbientContext BuildAmbientContext() const;
    const char* GetIdleStatusText() const;
    void RefreshIdleStatusBar();
    void RefreshIdleEmotion(bool force = false);
    void OnMcpToolCallStarted();
    void OnMcpToolCallFinished();
    void UpdateAmbientTimer();
    void ApplyAmbientActions(const AmbientActions& actions);
    void SyncAmbientEnvironment();
    void AbortAmbientForPreemption();
    void HandleAmbientVadChange(bool speaking);
    void HandleAmbientTickEvent();
    void ContinueAmbientOpenAudioChannel();
    void HandleAmbientServerMessage(const std::string& action, const std::string& reason);

    // State change handler called by state machine
    void OnStateChanged(DeviceState old_state, DeviceState new_state);
};

class TaskPriorityReset {
public:
    TaskPriorityReset(BaseType_t priority) {
        original_priority_ = uxTaskPriorityGet(NULL);
        vTaskPrioritySet(NULL, priority);
    }
    ~TaskPriorityReset() { vTaskPrioritySet(NULL, original_priority_); }

private:
    BaseType_t original_priority_;
};

#endif  // _APPLICATION_H_
