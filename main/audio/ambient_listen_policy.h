#ifndef AMBIENT_LISTEN_POLICY_H_
#define AMBIENT_LISTEN_POLICY_H_

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

// Pure C++ host-testable state machine for CoreS3 unawakened local AFE VAD
// ambient listening (`capture_only` and `ambient_wake`), aligned with the
// xiaozhi-server ambient wire protocol:
//   Uplink   : {"session_id":"...","type":"listen","state":"start","mode":"ambient"}
//              -> Opus frames (with ~300 ms pre-roll)
//              -> {"session_id":"...","type":"listen","state":"stop"}
//   Downlink : {"type":"ambient","action":"ignore","reason":"..."}
//              {"type":"ambient","action":"wake","reason":"yaya_keyword"|"yaya_voice"}

enum class AmbientMode {
    kOff = 0,
    kCaptureOnly = 1,
    kAmbientWake = 2,
};

enum class AmbientPhase {
    kInactive = 0,
    kMonitoring = 1,
    kOpeningChannel = 2,
    kStreaming = 3,
    kAwaitingServer = 4,
    kCooldown = 5,
    kWakingUp = 6,
};

inline constexpr int kAmbientDefaultCaptureDurationMinutes = 60;
inline constexpr int kAmbientMaxDurationMinutes = 480;
inline constexpr size_t kAmbientDefaultPreRollFrames = 5;  // 5 * 60 ms = 300 ms

inline const char* AmbientModeToString(AmbientMode mode) {
    switch (mode) {
        case AmbientMode::kOff:
            return "off";
        case AmbientMode::kCaptureOnly:
            return "capture_only";
        case AmbientMode::kAmbientWake:
            return "ambient_wake";
    }
    return "off";
}

inline std::optional<AmbientMode> ParseAmbientMode(std::string_view raw) {
    if (raw == "off") {
        return AmbientMode::kOff;
    }
    if (raw == "capture_only") {
        return AmbientMode::kCaptureOnly;
    }
    if (raw == "ambient_wake") {
        return AmbientMode::kAmbientWake;
    }
    return std::nullopt;
}

inline bool IsValidAmbientDurationMinutes(int duration_minutes) {
    return duration_minutes >= 0 && duration_minutes <= kAmbientMaxDurationMinutes;
}

inline int ClampAmbientDurationMinutes(int duration_minutes) {
    return std::clamp(duration_minutes, 0, kAmbientMaxDurationMinutes);
}

inline int ResolveAmbientDurationMinutes(AmbientMode mode, int requested_minutes,
                                         bool explicitly_set) {
    if (mode == AmbientMode::kOff) {
        return 0;
    }
    if (!explicitly_set) {
        return mode == AmbientMode::kCaptureOnly ? kAmbientDefaultCaptureDurationMinutes : 0;
    }
    return ClampAmbientDurationMinutes(requested_minutes);
}

// Privacy invariant: timed capture/wake sessions (duration_minutes > 0) must
// never be permanently persisted across reboots. Only `off` or an explicit
// continuous session (`duration_minutes == 0`) is written as active to NVS.
inline bool ShouldPersistAmbientModeToNvs(AmbientMode mode, int duration_minutes) {
    return mode == AmbientMode::kOff || duration_minutes == 0;
}

inline std::string FormatStartListeningPayload(std::string_view session_id,
                                               std::string_view mode_wire) {
    std::string message;
    message.reserve(session_id.size() + mode_wire.size() + 64);
    message += "{\"session_id\":\"";
    message += session_id;
    message += "\",\"type\":\"listen\",\"state\":\"start\",\"mode\":\"";
    message += mode_wire;
    message += "\"}";
    return message;
}

struct AmbientConfig {
    int64_t silence_timeout_ms = 1100;          // 1000-1200 ms local VAD silence -> listen:stop
    int64_t max_segment_ms = 11000;             // 10-12 s max single segment -> listen:stop
    int64_t ignore_cooldown_ms = 1000;          // ~1000 ms cooldown after server ignore
    int64_t error_cooldown_ms = 3000;           // Backoff when silent WSS connect fails
    int64_t server_response_timeout_ms = 8000;  // Safety recovery if server drops ambient reply
    int64_t idle_channel_keepalive_ms = 45000;  // Release idle ambient WSS during quiet periods
    size_t pre_roll_frames = kAmbientDefaultPreRollFrames;
};

struct AmbientContext {
    bool is_idle = false;
    bool bilibili_active = false;
    bool supports_ambient_protocol = false;
    bool channel_opened = false;
    bool playback_idle = true;
    bool voice_detected = false;
};

struct AmbientActions {
    bool start_audio_capture = false;
    bool stop_audio_capture = false;
    bool discard_send_queue = false;
    bool open_channel = false;
    bool send_start_ambient = false;
    bool send_stop_listening = false;
    bool close_channel = false;
    bool wake_device = false;
    bool mode_expired = false;
    bool refresh_status_bar = false;
    bool update_monitoring = false;
};

struct AmbientStatus {
    AmbientMode mode = AmbientMode::kOff;
    AmbientPhase phase = AmbientPhase::kInactive;
    bool active = false;
    bool monitoring_now = false;
    int remaining_minutes = 0;
};

// Bounded PCM pre-roll ring storing up to ~300 ms (5 x 60 ms @ 16 kHz mono)
// during silent standby with zero Opus encoding and zero network traffic.
class AmbientPreRollRing {
public:
    explicit AmbientPreRollRing(size_t max_frames = kAmbientDefaultPreRollFrames)
        : max_frames_(max_frames == 0 ? 1 : max_frames) {}

    void Push(std::vector<int16_t>&& frame) {
        if (frames_.size() >= max_frames_) {
            frames_.pop_front();
        }
        frames_.push_back(std::move(frame));
    }

    std::deque<std::vector<int16_t>> Drain() {
        std::deque<std::vector<int16_t>> out;
        out.swap(frames_);
        return out;
    }

    void Clear() { frames_.clear(); }
    size_t Size() const { return frames_.size(); }
    size_t Capacity() const { return max_frames_; }
    bool Empty() const { return frames_.empty(); }

private:
    size_t max_frames_;
    std::deque<std::vector<int16_t>> frames_;
};

class AmbientListenPolicy {
public:
    explicit AmbientListenPolicy(const AmbientConfig& config = AmbientConfig{}) : config_(config) {}

    AmbientMode GetMode() const { return mode_; }
    AmbientPhase GetPhase() const { return phase_; }
    bool IsEnabled() const { return mode_ != AmbientMode::kOff; }
    bool IsMonitoringDesired() const { return phase_ != AmbientPhase::kInactive; }
    bool IsSessionActive() const {
        return phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming ||
               phase_ == AmbientPhase::kAwaitingServer;
    }
    bool ShouldSendAudio() const { return phase_ == AmbientPhase::kStreaming; }
    bool ShouldBufferSendAudio() const { return phase_ == AmbientPhase::kOpeningChannel; }
    bool ShouldRunFastTimer() const {
        return phase_ == AmbientPhase::kStreaming || phase_ == AmbientPhase::kAwaitingServer ||
               phase_ == AmbientPhase::kCooldown;
    }
    bool IsChannelOpenedByAmbient() const { return channel_opened_by_ambient_; }
    bool ShouldShowCapturingStatus() const {
        return mode_ == AmbientMode::kCaptureOnly && phase_ != AmbientPhase::kInactive;
    }

    int GetRemainingMinutes(int64_t now_ms) const {
        if (mode_ == AmbientMode::kOff || expires_at_ms_ <= 0) {
            return 0;
        }
        const int64_t remaining_ms = expires_at_ms_ - now_ms;
        if (remaining_ms <= 0) {
            return 0;
        }
        return static_cast<int>((remaining_ms + 59999LL) / 60000LL);
    }

    AmbientStatus GetStatus(int64_t now_ms) const {
        AmbientStatus status;
        if (mode_ != AmbientMode::kOff && expires_at_ms_ > 0 && now_ms >= expires_at_ms_) {
            status.mode = AmbientMode::kOff;
            status.phase = AmbientPhase::kInactive;
            status.active = false;
            status.monitoring_now = false;
            status.remaining_minutes = 0;
            return status;
        }
        status.mode = mode_;
        status.phase = phase_;
        status.active = (mode_ != AmbientMode::kOff);
        status.monitoring_now = (phase_ != AmbientPhase::kInactive);
        status.remaining_minutes = GetRemainingMinutes(now_ms);
        return status;
    }

    AmbientActions SetMode(AmbientMode mode, int duration_minutes, int64_t now_ms,
                           const AmbientContext& ctx) {
        AmbientActions actions;
        const AmbientMode old_mode = mode_;
        const bool was_monitoring = (phase_ != AmbientPhase::kInactive);

        if (mode == AmbientMode::kOff) {
            if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                actions.stop_audio_capture = true;
                actions.discard_send_queue = true;
            }
            if (phase_ == AmbientPhase::kStreaming && ctx.channel_opened) {
                actions.send_stop_listening = true;
            }
            if (channel_opened_by_ambient_ && ctx.channel_opened && ctx.is_idle) {
                actions.close_channel = true;
                channel_opened_by_ambient_ = false;
            }
            mode_ = AmbientMode::kOff;
            expires_at_ms_ = 0;
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = was_monitoring;
            actions.refresh_status_bar = (old_mode != mode_) || was_monitoring;
            return actions;
        }

        const int clamped_minutes = ClampAmbientDurationMinutes(duration_minutes);
        mode_ = mode;
        expires_at_ms_ =
            clamped_minutes > 0 ? (now_ms + static_cast<int64_t>(clamped_minutes) * 60000LL) : 0;

        if (CanMonitor(ctx)) {
            if (phase_ == AmbientPhase::kInactive || phase_ == AmbientPhase::kWakingUp) {
                ResetSessionState(AmbientPhase::kMonitoring);
                actions.update_monitoring = true;
            }
        } else if (phase_ != AmbientPhase::kInactive) {
            if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                actions.stop_audio_capture = true;
                actions.discard_send_queue = true;
            }
            if (ctx.bilibili_active && ctx.is_idle && channel_opened_by_ambient_ &&
                ctx.channel_opened) {
                actions.close_channel = true;
                channel_opened_by_ambient_ = false;
            }
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = true;
        }

        actions.refresh_status_bar = (old_mode != mode_) || actions.update_monitoring;
        return actions;
    }

    AmbientActions OnEnvironmentChanged(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (!CanMonitor(ctx)) {
            if (phase_ != AmbientPhase::kInactive) {
                if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                    actions.stop_audio_capture = true;
                    actions.discard_send_queue = true;
                }
                if (ctx.bilibili_active && ctx.is_idle && channel_opened_by_ambient_ &&
                    ctx.channel_opened) {
                    actions.close_channel = true;
                    channel_opened_by_ambient_ = false;
                }
                if (!ctx.is_idle) {
                    channel_opened_by_ambient_ = false;
                }
                ResetSessionState(AmbientPhase::kInactive);
                actions.update_monitoring = true;
                actions.refresh_status_bar = true;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kInactive || phase_ == AmbientPhase::kWakingUp) {
            ResetSessionState(AmbientPhase::kMonitoring);
            actions.update_monitoring = true;
            actions.refresh_status_bar = true;
        }
        return actions;
    }

    // Immediate preemption by higher-priority triggers (WakeNet9 "Hi 喵喵",
    // 1.5s long-press touch, notification playback, or disconnect).
    AmbientActions OnPreempted(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (phase_ == AmbientPhase::kInactive) {
            return actions;
        }

        const bool had_server_ambient_turn =
            (phase_ == AmbientPhase::kStreaming || phase_ == AmbientPhase::kAwaitingServer);
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
        }
        if (had_server_ambient_turn && ctx.channel_opened && channel_opened_by_ambient_) {
            actions.close_channel = true;
        }
        channel_opened_by_ambient_ = false;
        ResetSessionState(AmbientPhase::kInactive);
        actions.update_monitoring = true;
        actions.refresh_status_bar = true;
        return actions;
    }

    AmbientActions OnVadChange(bool speaking, int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }
        if (!CanMonitor(ctx)) {
            return OnEnvironmentChanged(now_ms, ctx);
        }

        AmbientActions actions;
        vad_speaking_ = speaking;

        if (phase_ == AmbientPhase::kMonitoring) {
            if (speaking && ctx.playback_idle) {
                segment_start_ms_ = now_ms;
                silence_start_ms_ = -1;
                actions.start_audio_capture = true;
                if (ctx.channel_opened) {
                    phase_ = AmbientPhase::kStreaming;
                    actions.send_start_ambient = true;
                } else {
                    phase_ = AmbientPhase::kOpeningChannel;
                    actions.open_channel = true;
                }
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
            if (speaking) {
                silence_start_ms_ = -1;
            } else if (silence_start_ms_ < 0) {
                silence_start_ms_ = now_ms;
            }
        }
        return actions;
    }

    AmbientActions OnChannelOpenResult(bool success, int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (phase_ != AmbientPhase::kOpeningChannel) {
            return actions;
        }

        if (success && CanMonitor(ctx)) {
            channel_opened_by_ambient_ = true;
            phase_ = AmbientPhase::kStreaming;
            actions.send_start_ambient = true;
            if (!ctx.voice_detected) {
                vad_speaking_ = false;
                if (silence_start_ms_ < 0) {
                    silence_start_ms_ = now_ms;
                }
            } else {
                vad_speaking_ = true;
                silence_start_ms_ = -1;
            }
            return actions;
        }

        actions.stop_audio_capture = true;
        actions.discard_send_queue = true;
        if (CanMonitor(ctx)) {
            EnterCooldown(now_ms, config_.error_cooldown_ms);
        } else {
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = true;
            actions.refresh_status_bar = true;
        }
        return actions;
    }

    AmbientActions OnChannelClosed(int64_t now_ms, const AmbientContext& ctx) {
        channel_opened_by_ambient_ = false;
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming ||
            phase_ == AmbientPhase::kAwaitingServer) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
            if (CanMonitor(ctx)) {
                EnterCooldown(now_ms, config_.ignore_cooldown_ms);
            } else {
                ResetSessionState(AmbientPhase::kInactive);
                actions.update_monitoring = true;
                actions.refresh_status_bar = true;
            }
        }
        return actions;
    }

    AmbientActions OnServerAmbientResponse(std::string_view action, std::string_view reason,
                                           int64_t now_ms, const AmbientContext& ctx) {
        (void)reason;
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (phase_ != AmbientPhase::kOpeningChannel && phase_ != AmbientPhase::kStreaming &&
            phase_ != AmbientPhase::kAwaitingServer) {
            return actions;
        }

        // Defense-in-depth: only `ambient_wake` may wake the device. In
        // `capture_only` (or `off`), any server action is handled as ignore.
        const bool allow_wake = (action == "wake") && (mode_ == AmbientMode::kAmbientWake) &&
                                ctx.is_idle && !ctx.bilibili_active;
        if (allow_wake) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
            actions.wake_device = true;
            actions.update_monitoring = true;
            actions.refresh_status_bar = true;
            channel_opened_by_ambient_ = false;
            ResetSessionState(AmbientPhase::kWakingUp);
            return actions;
        }

        actions.stop_audio_capture = true;
        actions.discard_send_queue = true;
        last_activity_ms_ = now_ms;
        if (CanMonitor(ctx)) {
            EnterCooldown(now_ms, config_.ignore_cooldown_ms);
        } else {
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = true;
            actions.refresh_status_bar = true;
        }
        return actions;
    }

    AmbientActions OnTick(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        if (phase_ == AmbientPhase::kStreaming) {
            const bool max_reached =
                segment_start_ms_ >= 0 && (now_ms - segment_start_ms_) >= config_.max_segment_ms;
            const bool silence_reached = !vad_speaking_ && silence_start_ms_ >= 0 &&
                                         (now_ms - silence_start_ms_) >= config_.silence_timeout_ms;
            if (max_reached || silence_reached) {
                phase_ = AmbientPhase::kAwaitingServer;
                awaiting_since_ms_ = now_ms;
                actions.stop_audio_capture = true;
                actions.send_stop_listening = true;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kAwaitingServer) {
            if (awaiting_since_ms_ >= 0 &&
                (now_ms - awaiting_since_ms_) >= config_.server_response_timeout_ms) {
                last_activity_ms_ = now_ms;
                if (CanMonitor(ctx)) {
                    EnterCooldown(now_ms, config_.ignore_cooldown_ms);
                } else {
                    ResetSessionState(AmbientPhase::kInactive);
                    actions.update_monitoring = true;
                    actions.refresh_status_bar = true;
                }
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kCooldown) {
            if (now_ms >= cooldown_until_ms_) {
                if (CanMonitor(ctx)) {
                    ResetSessionState(AmbientPhase::kMonitoring);
                } else {
                    ResetSessionState(AmbientPhase::kInactive);
                    actions.update_monitoring = true;
                    actions.refresh_status_bar = true;
                }
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kMonitoring) {
            if (channel_opened_by_ambient_ && ctx.channel_opened && last_activity_ms_ >= 0 &&
                (now_ms - last_activity_ms_) >= config_.idle_channel_keepalive_ms) {
                actions.close_channel = true;
                channel_opened_by_ambient_ = false;
            }
        }

        return actions;
    }

private:
    bool CanMonitor(const AmbientContext& ctx) const {
        return mode_ != AmbientMode::kOff && ctx.is_idle && !ctx.bilibili_active &&
               ctx.supports_ambient_protocol;
    }

    void ResetSessionState(AmbientPhase next_phase) {
        phase_ = next_phase;
        vad_speaking_ = false;
        segment_start_ms_ = -1;
        silence_start_ms_ = -1;
        awaiting_since_ms_ = -1;
        cooldown_until_ms_ = -1;
    }

    void EnterCooldown(int64_t now_ms, int64_t cooldown_ms) {
        phase_ = AmbientPhase::kCooldown;
        vad_speaking_ = false;
        segment_start_ms_ = -1;
        silence_start_ms_ = -1;
        awaiting_since_ms_ = -1;
        cooldown_until_ms_ = now_ms + std::max<int64_t>(0, cooldown_ms);
    }

    std::optional<AmbientActions> CheckExpiration(int64_t now_ms, const AmbientContext& ctx) {
        if (mode_ == AmbientMode::kOff || expires_at_ms_ <= 0 || now_ms < expires_at_ms_) {
            return std::nullopt;
        }

        AmbientActions actions;
        const bool was_monitoring = (phase_ != AmbientPhase::kInactive);
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
        }
        if (phase_ == AmbientPhase::kStreaming && ctx.channel_opened) {
            actions.send_stop_listening = true;
        }
        if (channel_opened_by_ambient_ && ctx.channel_opened && ctx.is_idle) {
            actions.close_channel = true;
            channel_opened_by_ambient_ = false;
        }
        mode_ = AmbientMode::kOff;
        expires_at_ms_ = 0;
        ResetSessionState(AmbientPhase::kInactive);
        actions.mode_expired = true;
        actions.update_monitoring = was_monitoring;
        actions.refresh_status_bar = true;
        return actions;
    }

    AmbientConfig config_;
    AmbientMode mode_ = AmbientMode::kOff;
    AmbientPhase phase_ = AmbientPhase::kInactive;
    int64_t expires_at_ms_ = 0;
    bool vad_speaking_ = false;
    bool channel_opened_by_ambient_ = false;
    int64_t segment_start_ms_ = -1;
    int64_t silence_start_ms_ = -1;
    int64_t awaiting_since_ms_ = -1;
    int64_t cooldown_until_ms_ = -1;
    int64_t last_activity_ms_ = -1;
};

#endif  // AMBIENT_LISTEN_POLICY_H_
