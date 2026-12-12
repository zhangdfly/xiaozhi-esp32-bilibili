#ifndef AMBIENT_LISTEN_POLICY_H_
#define AMBIENT_LISTEN_POLICY_H_

#include <algorithm>
#include <cmath>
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
    kOnsetDebouncing = 2,
    kOpeningChannel = 3,
    kStreaming = 4,
    kAwaitingServer = 5,
    kCooldown = 6,
    kWakingUp = 7,
};

inline constexpr int kAmbientDefaultCaptureDurationMinutes = 60;
inline constexpr int kAmbientMaxDurationMinutes = 480;
inline constexpr int64_t kAmbientDefaultVadOnsetDebounceMs = 180;
// 5 pre-onset frames (300 ms) + 3 onset-debounce frames (180 ms) = 8 frames (480 ms)
// so draining the ring once 180 ms onset debounce confirms speech preserves the full
// 300 ms pre-roll before speech onset without clipping the first syllable.
inline constexpr size_t kAmbientDefaultPreRollFrames = 8;
// Idle non-ambient hot WebSocket grace timeouts before closing and handing
// control back to ambient_wake (prevents 120 s server keepalive lockout).
inline constexpr int64_t kAmbientDefaultIdleExternalChannelGraceMs = 3000;
inline constexpr int64_t kAmbientPttIdleExternalChannelGraceMs = 15000;
// Local PCM RMS onset energy gate (~-46.2 dBFS) over the recent 4-frame (240 ms)
// pre-roll window so silent/low-hum WebRTC VAD false positives never upload
// unvoiced duration_s=0.00 ambient turns, while soft child speech passes cleanly.
inline constexpr int32_t kAmbientDefaultMinOnsetRms = 160;
inline constexpr size_t kAmbientOnsetEnergyWindowFrames = 4;

inline int32_t ComputePcmFrameRms(const int16_t* samples, size_t count) {
    if (samples == nullptr || count == 0) {
        return 0;
    }
    uint64_t sum_sq = 0;
    for (size_t i = 0; i < count; ++i) {
        const int64_t s = static_cast<int64_t>(samples[i]);
        sum_sq += static_cast<uint64_t>(s * s);
    }
    const double mean_sq = static_cast<double>(sum_sq) / static_cast<double>(count);
    return static_cast<int32_t>(std::sqrt(mean_sq) + 0.5);
}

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
    int64_t vad_onset_debounce_ms =
        kAmbientDefaultVadOnsetDebounceMs;          // Local VAD onset debounce (filter <180 ms noise)
    int64_t silence_timeout_ms = 1100;              // 1000-1200 ms local VAD silence -> listen:stop
    int64_t max_segment_ms = 11000;                 // 10-12 s max single segment -> listen:stop
    int64_t ignore_cooldown_ms = 1000;              // ~1000 ms cooldown after server ignore
    int64_t error_cooldown_ms = 3000;               // Backoff when silent WSS connect fails
    int64_t post_channel_close_cooldown_ms = 3000;  // Silent cooldown after hot chat channel closes
    int64_t server_response_timeout_ms = 8000;      // Safety recovery if server drops ambient reply
    int64_t idle_channel_keepalive_ms = 45000;      // Release idle ambient WSS during quiet periods
    int64_t idle_external_channel_grace_ms =
        kAmbientDefaultIdleExternalChannelGraceMs;  // Reclaim idle non-ambient hot WSS for ambient
    int32_t min_onset_rms = kAmbientDefaultMinOnsetRms;
    size_t pre_roll_frames = kAmbientDefaultPreRollFrames;
};

struct AmbientContext {
    bool is_idle = false;
    bool bilibili_active = false;
    bool supports_ambient_protocol = false;
    bool channel_opened = false;
    bool playback_idle = true;
    bool voice_detected = false;
    bool manual_listen_hold_active = false;
    bool idle_busy = false;
    // Optional per-context grace override (ms): 0 = config default, >0 = explicit, <0 = disabled.
    int64_t idle_external_channel_grace_ms = 0;
    // True when recent local PCM frames in the onset window meet minimum speech RMS energy.
    bool ambient_onset_has_energy = true;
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
        const int32_t rms = ComputePcmFrameRms(frame.data(), frame.size());
        if (frames_.size() >= max_frames_) {
            frames_.pop_front();
            frame_rms_.pop_front();
        }
        frames_.push_back(std::move(frame));
        frame_rms_.push_back(rms);
    }

    std::deque<std::vector<int16_t>> Drain() {
        std::deque<std::vector<int16_t>> out;
        out.swap(frames_);
        frame_rms_.clear();
        return out;
    }

    void Clear() {
        frames_.clear();
        frame_rms_.clear();
    }

    int32_t MaxRecentRms(size_t recent_frames = kAmbientOnsetEnergyWindowFrames) const {
        if (frame_rms_.empty() || recent_frames == 0) {
            return 0;
        }
        const size_t n = std::min(recent_frames, frame_rms_.size());
        int32_t peak = 0;
        for (size_t i = frame_rms_.size() - n; i < frame_rms_.size(); ++i) {
            peak = std::max(peak, frame_rms_[i]);
        }
        return peak;
    }

    bool HasRecentSpeechEnergy(int32_t min_rms = kAmbientDefaultMinOnsetRms,
                               size_t recent_frames = kAmbientOnsetEnergyWindowFrames) const {
        return MaxRecentRms(recent_frames) >= min_rms;
    }

    size_t Size() const { return frames_.size(); }
    size_t Capacity() const { return max_frames_; }
    bool Empty() const { return frames_.empty(); }

private:
    size_t max_frames_;
    std::deque<std::vector<int16_t>> frames_;
    std::deque<int32_t> frame_rms_;
};

class AmbientListenPolicy {
public:
    explicit AmbientListenPolicy(const AmbientConfig& config = AmbientConfig{}) : config_(config) {}

    AmbientMode GetMode() const { return mode_; }
    AmbientPhase GetPhase() const { return phase_; }
    bool IsEnabled() const { return mode_ != AmbientMode::kOff; }
    bool IsMonitoringDesired() const {
        return phase_ != AmbientPhase::kInactive && phase_ != AmbientPhase::kWakingUp &&
               !(phase_ == AmbientPhase::kCooldown && monitoring_suspended_during_cooldown_);
    }
    bool IsSessionActive() const {
        return phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming ||
               phase_ == AmbientPhase::kAwaitingServer;
    }
    bool ShouldSendAudio() const { return phase_ == AmbientPhase::kStreaming; }
    bool ShouldBufferSendAudio() const { return phase_ == AmbientPhase::kOpeningChannel; }
    bool ShouldRunFastTimer() const {
        return phase_ == AmbientPhase::kOnsetDebouncing || phase_ == AmbientPhase::kStreaming ||
               phase_ == AmbientPhase::kAwaitingServer || phase_ == AmbientPhase::kCooldown;
    }
    bool IsChannelOpenedByAmbient() const { return channel_opened_by_ambient_; }
    bool ShouldShowCapturingStatus() const {
        return mode_ == AmbientMode::kCaptureOnly && IsMonitoringDesired();
    }
    bool ShouldShowAmbientWakeStatus() const {
        return mode_ == AmbientMode::kAmbientWake && IsMonitoringDesired();
    }
    bool IsAmbientWakeEnabled() const { return mode_ == AmbientMode::kAmbientWake; }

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
        status.monitoring_now = IsMonitoringDesired();
        status.remaining_minutes = GetRemainingMinutes(now_ms);
        return status;
    }

    AmbientActions SetMode(AmbientMode mode, int duration_minutes, int64_t now_ms,
                           const AmbientContext& ctx) {
        AmbientActions actions;
        const AmbientMode old_mode = mode_;
        const bool was_monitoring = IsMonitoringDesired();
        ObserveExternalChannel(now_ms, ctx);

        if (mode == AmbientMode::kOff) {
            if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                actions.stop_audio_capture = true;
                actions.discard_send_queue = true;
            }
            if (phase_ == AmbientPhase::kStreaming && ctx.channel_opened &&
                channel_opened_by_ambient_) {
                actions.send_stop_listening = true;
            }
            if (channel_opened_by_ambient_ && ctx.channel_opened && ctx.is_idle) {
                actions.close_channel = true;
                pending_ambient_self_close_ = true;
            }
            channel_opened_by_ambient_ = false;
            last_activity_ms_ = -1;
            idle_external_channel_since_ms_ = -1;
            post_close_cooldown_until_ms_ = -1;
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
                EnterMonitoringOrPostCloseCooldown(now_ms);
            }
            actions.update_monitoring = (IsMonitoringDesired() != was_monitoring);
        } else if (phase_ != AmbientPhase::kInactive) {
            if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                actions.stop_audio_capture = true;
                actions.discard_send_queue = true;
            }
            if (ctx.bilibili_active && ctx.is_idle && channel_opened_by_ambient_ &&
                ctx.channel_opened) {
                actions.close_channel = true;
                pending_ambient_self_close_ = true;
                channel_opened_by_ambient_ = false;
                last_activity_ms_ = -1;
            }
            if (!ctx.is_idle) {
                channel_opened_by_ambient_ = false;
                last_activity_ms_ = -1;
            }
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = was_monitoring;
        }

        TrackIdleExternalChannel(now_ms, ctx);
        actions.refresh_status_bar = (old_mode != mode_) || actions.update_monitoring;
        return actions;
    }

    AmbientActions OnEnvironmentChanged(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        ObserveExternalChannel(now_ms, ctx);
        AmbientActions actions;
        const bool was_monitoring = IsMonitoringDesired();

        if (!CanMonitor(ctx)) {
            if (phase_ != AmbientPhase::kInactive) {
                if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
                    actions.stop_audio_capture = true;
                    actions.discard_send_queue = true;
                }
                if (ctx.bilibili_active && ctx.is_idle && channel_opened_by_ambient_ &&
                    ctx.channel_opened) {
                    actions.close_channel = true;
                    pending_ambient_self_close_ = true;
                    channel_opened_by_ambient_ = false;
                    last_activity_ms_ = -1;
                }
                if (!ctx.is_idle) {
                    channel_opened_by_ambient_ = false;
                    last_activity_ms_ = -1;
                }
                ResetSessionState(AmbientPhase::kInactive);
                actions.update_monitoring = was_monitoring;
                actions.refresh_status_bar = was_monitoring;
            }
            TrackIdleExternalChannel(now_ms, ctx);
            return actions;
        }

        idle_external_channel_since_ms_ = -1;
        if (phase_ == AmbientPhase::kInactive || phase_ == AmbientPhase::kWakingUp) {
            EnterMonitoringOrPostCloseCooldown(now_ms);
            const bool now_monitoring = IsMonitoringDesired();
            actions.update_monitoring = (now_monitoring != was_monitoring);
            actions.refresh_status_bar = actions.update_monitoring;
        }
        return actions;
    }

    // Immediate preemption by higher-priority triggers (WakeNet9 "Hi 喵喵",
    // center push-to-talk, 1.5s long-press touch, notification playback, or disconnect).
    AmbientActions OnPreempted(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        idle_external_channel_since_ms_ = -1;
        const bool was_ambient_channel = channel_opened_by_ambient_;
        if (ctx.channel_opened && !was_ambient_channel) {
            last_seen_external_channel_opened_ = true;
        }

        AmbientActions actions;
        const bool was_monitoring = IsMonitoringDesired();
        if (phase_ == AmbientPhase::kInactive) {
            return actions;
        }

        const bool had_server_ambient_turn =
            (phase_ == AmbientPhase::kStreaming || phase_ == AmbientPhase::kAwaitingServer);
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
        }
        if (had_server_ambient_turn && ctx.channel_opened && was_ambient_channel) {
            actions.close_channel = true;
            pending_ambient_self_close_ = true;
        }
        channel_opened_by_ambient_ = false;
        last_activity_ms_ = -1;
        if (ctx.channel_opened && !actions.close_channel) {
            // An idle ambient keepalive channel (or just-opened socket) is being
            // handed over to a user conversation; treat it as external from now on.
            last_seen_external_channel_opened_ = true;
        }
        ResetSessionState(AmbientPhase::kInactive);
        actions.update_monitoring = was_monitoring;
        actions.refresh_status_bar = was_monitoring;
        return actions;
    }

    AmbientActions OnVadChange(bool speaking, int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }
        ObserveExternalChannel(now_ms, ctx);
        if (!CanMonitor(ctx)) {
            return OnEnvironmentChanged(now_ms, ctx);
        }

        AmbientActions actions;
        vad_speaking_ = speaking;

        if (phase_ == AmbientPhase::kMonitoring) {
            if (speaking && ctx.playback_idle) {
                if (config_.vad_onset_debounce_ms > 0 || !ctx.ambient_onset_has_energy) {
                    phase_ = AmbientPhase::kOnsetDebouncing;
                    onset_start_ms_ = now_ms;
                } else {
                    BeginAmbientCapture(now_ms, ctx, actions);
                }
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kOnsetDebouncing) {
            if (!speaking || !ctx.playback_idle) {
                ResetSessionState(AmbientPhase::kMonitoring);
                return actions;
            }
            if (onset_start_ms_ >= 0 &&
                (now_ms - onset_start_ms_) >= config_.vad_onset_debounce_ms &&
                ctx.ambient_onset_has_energy) {
                BeginAmbientCapture(now_ms, ctx, actions);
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

        if (success && CanAmbientRunInEnvironment(ctx) && ctx.channel_opened) {
            channel_opened_by_ambient_ = true;
            pending_ambient_self_close_ = false;
            last_activity_ms_ = now_ms;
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

        const bool was_monitoring = IsMonitoringDesired();
        channel_opened_by_ambient_ = false;
        last_activity_ms_ = -1;
        actions.stop_audio_capture = true;
        actions.discard_send_queue = true;
        if (success && ctx.channel_opened && ctx.is_idle && ctx.bilibili_active) {
            actions.close_channel = true;
            pending_ambient_self_close_ = true;
        }
        if (CanMonitor(ctx)) {
            EnterCooldown(now_ms, config_.error_cooldown_ms, /*suspend_monitoring=*/false);
        } else {
            if (ctx.channel_opened && !actions.close_channel) {
                last_seen_external_channel_opened_ = true;
            }
            ResetSessionState(AmbientPhase::kInactive);
            TrackIdleExternalChannel(now_ms, ctx);
            actions.update_monitoring = was_monitoring;
            actions.refresh_status_bar = was_monitoring;
        }
        return actions;
    }

    AmbientActions OnChannelClosed(int64_t now_ms, const AmbientContext& ctx) {
        const bool was_ambient_channel = channel_opened_by_ambient_ || pending_ambient_self_close_;
        channel_opened_by_ambient_ = false;
        pending_ambient_self_close_ = false;
        last_activity_ms_ = -1;
        idle_external_channel_since_ms_ = -1;
        last_seen_external_channel_opened_ = false;
        if (!was_ambient_channel) {
            ArmPostCloseCooldown(now_ms);
        }

        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        AmbientActions actions;
        const bool was_monitoring = IsMonitoringDesired();
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming ||
            phase_ == AmbientPhase::kAwaitingServer) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
            if (CanMonitor(ctx)) {
                if (!was_ambient_channel && post_close_cooldown_until_ms_ > now_ms) {
                    EnterCooldown(now_ms, post_close_cooldown_until_ms_ - now_ms,
                                  /*suspend_monitoring=*/true);
                    actions.update_monitoring = was_monitoring;
                    actions.refresh_status_bar = was_monitoring;
                } else {
                    EnterCooldown(now_ms, config_.ignore_cooldown_ms,
                                  /*suspend_monitoring=*/false);
                }
            } else {
                ResetSessionState(AmbientPhase::kInactive);
                actions.update_monitoring = was_monitoring;
                actions.refresh_status_bar = was_monitoring;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kOnsetDebouncing) {
            if (!CanMonitor(ctx)) {
                ResetSessionState(AmbientPhase::kInactive);
                actions.update_monitoring = was_monitoring;
                actions.refresh_status_bar = was_monitoring;
            } else if (!was_ambient_channel && post_close_cooldown_until_ms_ > now_ms) {
                EnterCooldown(now_ms, post_close_cooldown_until_ms_ - now_ms,
                              /*suspend_monitoring=*/true);
                actions.update_monitoring = was_monitoring;
                actions.refresh_status_bar = was_monitoring;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kInactive || phase_ == AmbientPhase::kWakingUp) {
            if (CanMonitor(ctx)) {
                EnterMonitoringOrPostCloseCooldown(now_ms);
                const bool now_monitoring = IsMonitoringDesired();
                actions.update_monitoring = (now_monitoring != was_monitoring);
                actions.refresh_status_bar = actions.update_monitoring;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kCooldown && monitoring_suspended_during_cooldown_ &&
            post_close_cooldown_until_ms_ > cooldown_until_ms_) {
            cooldown_until_ms_ = post_close_cooldown_until_ms_;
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
                                CanAmbientRunInEnvironment(ctx);
        if (allow_wake) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
            actions.wake_device = true;
            actions.update_monitoring = true;
            actions.refresh_status_bar = true;
            channel_opened_by_ambient_ = false;
            last_activity_ms_ = -1;
            idle_external_channel_since_ms_ = -1;
            last_seen_external_channel_opened_ = ctx.channel_opened;
            ResetSessionState(AmbientPhase::kWakingUp);
            return actions;
        }

        const bool was_monitoring = IsMonitoringDesired();
        actions.stop_audio_capture = true;
        actions.discard_send_queue = true;
        last_activity_ms_ = now_ms;
        if (CanMonitor(ctx)) {
            EnterCooldown(now_ms, config_.ignore_cooldown_ms, /*suspend_monitoring=*/false);
        } else {
            ResetSessionState(AmbientPhase::kInactive);
            actions.update_monitoring = was_monitoring;
            actions.refresh_status_bar = was_monitoring;
        }
        return actions;
    }

    AmbientActions OnTick(int64_t now_ms, const AmbientContext& ctx) {
        if (auto expired = CheckExpiration(now_ms, ctx); expired.has_value()) {
            return *expired;
        }

        ObserveExternalChannel(now_ms, ctx);
        if (!CanMonitor(ctx)) {
            if (phase_ != AmbientPhase::kInactive) {
                return OnEnvironmentChanged(now_ms, ctx);
            }
            TrackIdleExternalChannel(now_ms, ctx);
            AmbientActions actions;
            const int64_t grace_ms = ResolveIdleExternalChannelGraceMs(ctx);
            if (grace_ms > 0 && idle_external_channel_since_ms_ >= 0 &&
                (now_ms - idle_external_channel_since_ms_) >= grace_ms) {
                actions.close_channel = true;
                pending_ambient_self_close_ = true;
                last_seen_external_channel_opened_ = false;
                idle_external_channel_since_ms_ = -1;
            }
            return actions;
        }

        idle_external_channel_since_ms_ = -1;
        AmbientActions actions;
        if (phase_ == AmbientPhase::kOnsetDebouncing) {
            if (!ctx.playback_idle || !vad_speaking_ || !ctx.voice_detected) {
                ResetSessionState(AmbientPhase::kMonitoring);
                return actions;
            }
            if (onset_start_ms_ >= 0 &&
                (now_ms - onset_start_ms_) >= config_.vad_onset_debounce_ms &&
                ctx.ambient_onset_has_energy) {
                BeginAmbientCapture(now_ms, ctx, actions);
            }
            return actions;
        }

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
                EnterCooldown(now_ms, config_.ignore_cooldown_ms, /*suspend_monitoring=*/false);
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kCooldown) {
            if (now_ms >= cooldown_until_ms_) {
                const bool was_monitoring = IsMonitoringDesired();
                ResetSessionState(AmbientPhase::kMonitoring);
                actions.update_monitoring = !was_monitoring;
                actions.refresh_status_bar = !was_monitoring;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kMonitoring) {
            if (channel_opened_by_ambient_ && ctx.channel_opened && last_activity_ms_ >= 0 &&
                (now_ms - last_activity_ms_) >= config_.idle_channel_keepalive_ms) {
                actions.close_channel = true;
                pending_ambient_self_close_ = true;
                channel_opened_by_ambient_ = false;
                last_activity_ms_ = -1;
            }
            return actions;
        }

        if (phase_ == AmbientPhase::kInactive) {
            const bool was_monitoring = IsMonitoringDesired();
            EnterMonitoringOrPostCloseCooldown(now_ms);
            const bool now_monitoring = IsMonitoringDesired();
            actions.update_monitoring = (now_monitoring != was_monitoring);
            actions.refresh_status_bar = actions.update_monitoring;
        }

        return actions;
    }

private:
    bool CanAmbientRunInEnvironment(const AmbientContext& ctx) const {
        return mode_ != AmbientMode::kOff && ctx.is_idle && !ctx.bilibili_active &&
               ctx.supports_ambient_protocol && !ctx.manual_listen_hold_active;
    }

    bool CanMonitor(const AmbientContext& ctx) const {
        if (!CanAmbientRunInEnvironment(ctx)) {
            return false;
        }
        // Never monitor or send mode="ambient" while a non-ambient (conversation,
        // push-to-talk, or server hot-keepalive) audio channel is open. Ambient may
        // only monitor offline idle or reuse a channel opened by ambient itself.
        if (ctx.channel_opened && !channel_opened_by_ambient_) {
            return false;
        }
        return true;
    }

    int64_t ResolveIdleExternalChannelGraceMs(const AmbientContext& ctx) const {
        if (ctx.idle_external_channel_grace_ms < 0) {
            return -1;
        }
        if (ctx.idle_external_channel_grace_ms > 0) {
            return ctx.idle_external_channel_grace_ms;
        }
        return config_.idle_external_channel_grace_ms;
    }

    bool IsIdleExternalChannelEligible(const AmbientContext& ctx) const {
        return CanAmbientRunInEnvironment(ctx) && ctx.channel_opened &&
               !channel_opened_by_ambient_ && !ctx.idle_busy && ctx.playback_idle;
    }

    void TrackIdleExternalChannel(int64_t now_ms, const AmbientContext& ctx) {
        if (IsIdleExternalChannelEligible(ctx)) {
            if (idle_external_channel_since_ms_ < 0) {
                idle_external_channel_since_ms_ = now_ms;
            }
        } else {
            idle_external_channel_since_ms_ = -1;
        }
    }

    void ObserveExternalChannel(int64_t now_ms, const AmbientContext& ctx) {
        if (!ctx.is_idle) {
            pending_ambient_self_close_ = false;
        }
        if (ctx.channel_opened && !channel_opened_by_ambient_) {
            pending_ambient_self_close_ = false;
            last_seen_external_channel_opened_ = true;
        } else if (!ctx.channel_opened && last_seen_external_channel_opened_) {
            last_seen_external_channel_opened_ = false;
            ArmPostCloseCooldown(now_ms);
        }
    }

    void ArmPostCloseCooldown(int64_t now_ms) {
        if (config_.post_channel_close_cooldown_ms > 0) {
            post_close_cooldown_until_ms_ = std::max(
                post_close_cooldown_until_ms_, now_ms + config_.post_channel_close_cooldown_ms);
        }
    }

    void EnterMonitoringOrPostCloseCooldown(int64_t now_ms) {
        if (post_close_cooldown_until_ms_ > now_ms) {
            EnterCooldown(now_ms, post_close_cooldown_until_ms_ - now_ms,
                          /*suspend_monitoring=*/true);
        } else {
            ResetSessionState(AmbientPhase::kMonitoring);
        }
    }

    void BeginAmbientCapture(int64_t now_ms, const AmbientContext& ctx, AmbientActions& actions) {
        segment_start_ms_ = now_ms;
        silence_start_ms_ = -1;
        onset_start_ms_ = -1;
        actions.start_audio_capture = true;
        if (ctx.channel_opened && channel_opened_by_ambient_) {
            phase_ = AmbientPhase::kStreaming;
            actions.send_start_ambient = true;
        } else {
            phase_ = AmbientPhase::kOpeningChannel;
            actions.open_channel = true;
        }
    }

    void ResetSessionState(AmbientPhase next_phase) {
        phase_ = next_phase;
        vad_speaking_ = false;
        monitoring_suspended_during_cooldown_ = false;
        onset_start_ms_ = -1;
        segment_start_ms_ = -1;
        silence_start_ms_ = -1;
        awaiting_since_ms_ = -1;
        cooldown_until_ms_ = -1;
    }

    void EnterCooldown(int64_t now_ms, int64_t cooldown_ms, bool suspend_monitoring = false) {
        phase_ = AmbientPhase::kCooldown;
        vad_speaking_ = false;
        monitoring_suspended_during_cooldown_ = suspend_monitoring;
        onset_start_ms_ = -1;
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
        const bool was_monitoring = IsMonitoringDesired();
        if (phase_ == AmbientPhase::kOpeningChannel || phase_ == AmbientPhase::kStreaming) {
            actions.stop_audio_capture = true;
            actions.discard_send_queue = true;
        }
        if (phase_ == AmbientPhase::kStreaming && ctx.channel_opened &&
            channel_opened_by_ambient_) {
            actions.send_stop_listening = true;
        }
        if (channel_opened_by_ambient_ && ctx.channel_opened && ctx.is_idle) {
            actions.close_channel = true;
            pending_ambient_self_close_ = true;
        }
        channel_opened_by_ambient_ = false;
        last_activity_ms_ = -1;
        idle_external_channel_since_ms_ = -1;
        last_seen_external_channel_opened_ = false;
        post_close_cooldown_until_ms_ = -1;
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
    bool pending_ambient_self_close_ = false;
    bool last_seen_external_channel_opened_ = false;
    bool monitoring_suspended_during_cooldown_ = false;
    int64_t post_close_cooldown_until_ms_ = -1;
    int64_t onset_start_ms_ = -1;
    int64_t segment_start_ms_ = -1;
    int64_t silence_start_ms_ = -1;
    int64_t awaiting_since_ms_ = -1;
    int64_t cooldown_until_ms_ = -1;
    int64_t last_activity_ms_ = -1;
    int64_t idle_external_channel_since_ms_ = -1;
};

#endif  // AMBIENT_LISTEN_POLICY_H_
