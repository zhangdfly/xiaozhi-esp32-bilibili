#ifndef WAKE_THRESHOLD_POLICY_H_
#define WAKE_THRESHOLD_POLICY_H_

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstddef>
#include <cstdint>

// Dual-threshold WakeNet9 sensitivity controller with release hysteresis.
//
// Disassembly of ESP-SR 2.4.6 wakenet9l_quantized.c.obj::model_set_det_threshold
// and model_reset_det_threshold confirms both only update two float fields
// (det_threshold and det_threshold_low = 0.992 * det_threshold) without clearing
// NN or ring-buffer state, making transitions inside AfeAudioEngine::ProcessingTask
// instantaneous and glitch-free.
//
// Strategy:
// - Idle (quiet room): use built-in calibrated threshold (0.636/0.641 for
//   wn9_himiaomiao_tts) or configured idle threshold to avoid false wakes.
// - Active playback (music / TTS): immediately drop threshold (default 0.52) to
//   boost near-end barge-in recall, holding for kPlaybackHoldMs (500 ms) after
//   playback stops so inter-sentence gaps do not chatter.
class WakeThresholdPolicy {
public:
    static constexpr float kMinThreshold = 0.40f;
    static constexpr float kMaxThreshold = 0.90f;
    static constexpr int64_t kPlaybackHoldMs = 500;
    static constexpr int16_t kActiveRefSampleThreshold = 128;

    struct Decision {
        bool changed = false;
        bool use_default = true;
        float threshold = 0.0f;
        bool playback_mode = false;
    };

    WakeThresholdPolicy(float config_idle_threshold, float config_playback_threshold)
        : config_idle_threshold_(SanitizeOptional(config_idle_threshold)),
          config_playback_threshold_(SanitizeOptional(config_playback_threshold)) {}

    // Process-wide runtime override (0 = auto dual-threshold, 0.40..0.90 = override),
    // avoiding changes to the shared upstream AudioCodec base class.
    static void SetGlobalOverride(float threshold) {
        GlobalOverrideStorage().store(SanitizeOptional(threshold), std::memory_order_relaxed);
    }

    static float GetGlobalOverride() {
        return GlobalOverrideStorage().load(std::memory_order_relaxed);
    }

    // Checks whether the last channel (reference R in interleaved "[M..., R]")
    // contains non-silent playback audio.
    static bool HasActiveReferenceSignal(const int16_t* interleaved, size_t total_samples,
                                         int total_channels) {
        if (interleaved == nullptr || total_channels < 2) {
            return false;
        }
        const size_t ch = static_cast<size_t>(total_channels);
        const size_t ref_offset = ch - 1;
        for (size_t i = ref_offset; i < total_samples; i += ch) {
            const int32_t v = static_cast<int32_t>(interleaved[i]);
            const int32_t mag = v < 0 ? -v : v;
            if (mag > kActiveRefSampleThreshold) {
                return true;
            }
        }
        return false;
    }

    void SetUserOverride(float threshold) {
        const float sanitized = SanitizeOptional(threshold);
        if (std::fabs(sanitized - user_override_threshold_) >= 0.0005f) {
            user_override_threshold_ = sanitized;
            force_emit_ = true;
        }
    }

    float EffectiveIdleThreshold() const {
        return user_override_threshold_ > 0.0f ? user_override_threshold_ : config_idle_threshold_;
    }

    float EffectivePlaybackThreshold() const {
        const float idle = EffectiveIdleThreshold();
        if (config_playback_threshold_ <= 0.0f) {
            return idle;
        }
        if (idle > 0.0f) {
            return std::min(idle, config_playback_threshold_);
        }
        return config_playback_threshold_;
    }

    bool IsPlaybackMode() const { return playback_mode_; }

    Decision Update(bool playback_active, int64_t now_ms) {
        if (playback_active) {
            last_playback_active_ms_ = now_ms;
            playback_mode_ = true;
        } else if (playback_mode_) {
            if (last_playback_active_ms_ < 0 ||
                (now_ms - last_playback_active_ms_) >= kPlaybackHoldMs) {
                playback_mode_ = false;
            }
        }

        const float target =
            playback_mode_ ? EffectivePlaybackThreshold() : EffectiveIdleThreshold();
        const bool target_use_default = (target <= 0.0f);

        Decision d;
        d.use_default = target_use_default;
        d.threshold = target;
        d.playback_mode = playback_mode_;

        if (!initialized_) {
            initialized_ = true;
            applied_use_default_ = target_use_default;
            applied_threshold_ = target;
            d.changed = !target_use_default || force_emit_;
            force_emit_ = false;
            return d;
        }

        const bool mode_diff = (target_use_default != applied_use_default_);
        const bool val_diff =
            (!target_use_default && std::fabs(target - applied_threshold_) >= 0.001f);
        if (mode_diff || val_diff || force_emit_) {
            applied_use_default_ = target_use_default;
            applied_threshold_ = target;
            force_emit_ = false;
            d.changed = true;
        }
        return d;
    }

private:
    static std::atomic<float>& GlobalOverrideStorage() {
        static std::atomic<float> value{0.0f};
        return value;
    }

    static float SanitizeOptional(float v) {
        if (v <= 0.0f) {
            return 0.0f;
        }
        return std::clamp(v, kMinThreshold, kMaxThreshold);
    }

    float config_idle_threshold_ = 0.0f;
    float config_playback_threshold_ = 0.0f;
    float user_override_threshold_ = 0.0f;
    bool playback_mode_ = false;
    int64_t last_playback_active_ms_ = -1;
    bool initialized_ = false;
    bool applied_use_default_ = true;
    float applied_threshold_ = 0.0f;
    bool force_emit_ = false;
};

#endif  // WAKE_THRESHOLD_POLICY_H_
