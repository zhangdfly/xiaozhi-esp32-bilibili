#ifndef CORES3_TOUCH_GUARD_H_
#define CORES3_TOUCH_GUARD_H_

#include <atomic>
#include <cstdint>
#include <optional>
#include <string_view>

enum class TouchChatMode : uint8_t {
    kShortTap = 0,
    kLongPress = 1,
    kDisabled = 2,
};

enum class TouchAction : uint8_t {
    kNone = 0,
    kEnterWifiConfig = 1,
    kToggleChat = 2,
    kNotifyLongPressHint = 3,
};

inline constexpr int32_t kCoreS3ShortTapMaxMs = 500;
inline constexpr int32_t kCoreS3MinLongPressMs = 500;
inline constexpr int32_t kCoreS3MaxLongPressMs = 5000;
inline constexpr int32_t kCoreS3DefaultLongPressMs = 1500;
// Tolerate transient FT6336 0-point glitches up to 60 ms (2-3 polls at 20 ms)
// during a continuous hold without resetting the long-press timer.
inline constexpr int32_t kCoreS3ReleaseDebounceMs = 60;
// Require at least 2 consecutive multi-touch polls (40 ms) before invalidating
// a press as a child palm/two-finger grab, avoiding single-frame thumb glitches.
inline constexpr int kCoreS3MultiTouchConfirmPolls = 2;
// Rate-limit the on-screen hint when a short tap is ignored in long_press mode.
inline constexpr int32_t kCoreS3HintCooldownMs = 3000;

inline constexpr const char* TouchChatModeToString(TouchChatMode mode) {
    switch (mode) {
        case TouchChatMode::kShortTap:
            return "short_tap";
        case TouchChatMode::kLongPress:
            return "long_press";
        case TouchChatMode::kDisabled:
            return "disabled";
    }
    return "long_press";
}

inline std::optional<TouchChatMode> ParseTouchChatMode(std::string_view value) {
    if (value == "short_tap") {
        return TouchChatMode::kShortTap;
    }
    if (value == "long_press") {
        return TouchChatMode::kLongPress;
    }
    if (value == "disabled") {
        return TouchChatMode::kDisabled;
    }
    return std::nullopt;
}

inline constexpr int32_t ClampCoreS3LongPressMs(int32_t ms) {
    if (ms < kCoreS3MinLongPressMs) {
        return kCoreS3MinLongPressMs;
    }
    if (ms > kCoreS3MaxLongPressMs) {
        return kCoreS3MaxLongPressMs;
    }
    return ms;
}

// Anti-accidental-touch state machine for M5Stack CoreS3 FT6336 touchpad.
//
// Invariant: short tap (< 500 ms) during kDeviceStateStarting always triggers
// kEnterWifiConfig regardless of the active chat touch mode, preventing Wi-Fi
// provisioning lockout.
//
// Thread safety: Update() runs on a single polling context (esp_timer task),
// while SetMode()/SetLongPressMs()/GetMode()/GetLongPressMs() may be called
// concurrently from the main Application/MCP task.
class CoreS3TouchGuard {
public:
    CoreS3TouchGuard(TouchChatMode mode = TouchChatMode::kShortTap,
                     int32_t long_press_ms = kCoreS3DefaultLongPressMs)
        : mode_(mode), long_press_ms_(ClampCoreS3LongPressMs(long_press_ms)) {}

    void SetMode(TouchChatMode mode) { mode_.store(mode, std::memory_order_relaxed); }

    TouchChatMode GetMode() const { return mode_.load(std::memory_order_relaxed); }

    void SetLongPressMs(int32_t ms) {
        long_press_ms_.store(ClampCoreS3LongPressMs(ms), std::memory_order_relaxed);
    }

    int32_t GetLongPressMs() const { return long_press_ms_.load(std::memory_order_relaxed); }

    void Reset() {
        active_ = false;
        invalidated_ = false;
        long_press_fired_ = false;
        started_in_boot_ = false;
        touch_start_ms_ = 0;
        release_start_ms_ = -1;
        multi_touch_streak_ = 0;
    }

    TouchAction Update(int touch_count, int64_t now_ms, bool is_starting_state) {
        if (touch_count > 0) {
            if (!active_) {
                active_ = true;
                touch_start_ms_ = now_ms;
                release_start_ms_ = -1;
                started_in_boot_ = is_starting_state;
                long_press_fired_ = false;
                invalidated_ = false;
                multi_touch_streak_ = (touch_count > 1) ? 1 : 0;
                return TouchAction::kNone;
            }

            // Finger is still touching (or recovered within the release debounce window).
            release_start_ms_ = -1;

            if (touch_count > 1) {
                if (++multi_touch_streak_ >= kCoreS3MultiTouchConfirmPolls) {
                    invalidated_ = true;
                }
                return TouchAction::kNone;
            }
            multi_touch_streak_ = 0;

            if (is_starting_state || started_in_boot_ || invalidated_ || long_press_fired_) {
                return TouchAction::kNone;
            }

            if (GetMode() == TouchChatMode::kLongPress) {
                const int64_t held_ms = now_ms - touch_start_ms_;
                if (held_ms >= GetLongPressMs()) {
                    // Latch so a single continuous hold toggles chat only once.
                    long_press_fired_ = true;
                    invalidated_ = true;
                    return TouchAction::kToggleChat;
                }
            }
            return TouchAction::kNone;
        }

        if (!active_) {
            return TouchAction::kNone;
        }

        // Release debounce: wait until touch_count == 0 persists beyond the
        // debounce window before finalizing release; duration uses
        // release_start_ms_ so the debounce window does not inflate press time.
        if (release_start_ms_ < 0) {
            release_start_ms_ = now_ms;
            return TouchAction::kNone;
        }
        if ((now_ms - release_start_ms_) <= kCoreS3ReleaseDebounceMs) {
            return TouchAction::kNone;
        }

        const int64_t duration_ms = release_start_ms_ - touch_start_ms_;
        const bool was_invalidated = invalidated_;
        const bool was_long_press_fired = long_press_fired_;
        const bool was_boot_touch = started_in_boot_;
        Reset();

        // Always preserve boot-time short tap to enter Wi-Fi config mode.
        if (is_starting_state && duration_ms >= 0 && duration_ms < kCoreS3ShortTapMaxMs) {
            return TouchAction::kEnterWifiConfig;
        }

        if (was_boot_touch || was_long_press_fired || was_invalidated) {
            return TouchAction::kNone;
        }

        const TouchChatMode mode = GetMode();
        if (mode == TouchChatMode::kShortTap && duration_ms >= 0 &&
            duration_ms < kCoreS3ShortTapMaxMs) {
            return TouchAction::kToggleChat;
        }

        if (mode == TouchChatMode::kLongPress && duration_ms >= 0 &&
            duration_ms < GetLongPressMs()) {
            if (!has_shown_hint_ || (now_ms - last_hint_ms_) >= kCoreS3HintCooldownMs) {
                has_shown_hint_ = true;
                last_hint_ms_ = now_ms;
                return TouchAction::kNotifyLongPressHint;
            }
        }

        return TouchAction::kNone;
    }

private:
    std::atomic<TouchChatMode> mode_;
    std::atomic<int32_t> long_press_ms_;
    bool active_ = false;
    bool invalidated_ = false;
    bool long_press_fired_ = false;
    bool started_in_boot_ = false;
    bool has_shown_hint_ = false;
    int64_t touch_start_ms_ = 0;
    int64_t release_start_ms_ = -1;
    int64_t last_hint_ms_ = 0;
    int multi_touch_streak_ = 0;
};

#endif  // CORES3_TOUCH_GUARD_H_
