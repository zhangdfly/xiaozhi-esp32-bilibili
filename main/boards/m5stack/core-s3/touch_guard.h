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
};

inline constexpr int32_t kCoreS3ShortTapMaxMs = 500;
inline constexpr int32_t kCoreS3MinLongPressMs = 500;
inline constexpr int32_t kCoreS3MaxLongPressMs = 5000;
inline constexpr int32_t kCoreS3DefaultLongPressMs = 1500;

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

    TouchAction Update(int touch_count, int64_t now_ms, bool is_starting_state) {
        if (touch_count > 0) {
            if (!active_) {
                active_ = true;
                touch_start_ms_ = now_ms;
                started_in_boot_ = is_starting_state;
                invalidated_ = (touch_count > 1);
                return TouchAction::kNone;
            }

            if (touch_count > 1) {
                invalidated_ = true;
                return TouchAction::kNone;
            }

            if (is_starting_state || started_in_boot_ || invalidated_) {
                return TouchAction::kNone;
            }

            if (GetMode() == TouchChatMode::kLongPress) {
                const int64_t held_ms = now_ms - touch_start_ms_;
                if (held_ms >= GetLongPressMs()) {
                    // Latch so a single continuous hold toggles chat only once.
                    invalidated_ = true;
                    return TouchAction::kToggleChat;
                }
            }
            return TouchAction::kNone;
        }

        if (!active_) {
            return TouchAction::kNone;
        }

        active_ = false;
        const int64_t duration_ms = now_ms - touch_start_ms_;
        const bool was_invalidated = invalidated_;
        const bool was_boot_touch = started_in_boot_;
        invalidated_ = false;
        started_in_boot_ = false;

        // Always preserve boot-time short tap to enter Wi-Fi config mode.
        if (is_starting_state && duration_ms >= 0 && duration_ms < kCoreS3ShortTapMaxMs) {
            return TouchAction::kEnterWifiConfig;
        }

        if (was_boot_touch || was_invalidated) {
            return TouchAction::kNone;
        }

        if (GetMode() == TouchChatMode::kShortTap && duration_ms >= 0 &&
            duration_ms < kCoreS3ShortTapMaxMs) {
            return TouchAction::kToggleChat;
        }

        return TouchAction::kNone;
    }

private:
    std::atomic<TouchChatMode> mode_;
    std::atomic<int32_t> long_press_ms_;
    bool active_ = false;
    bool invalidated_ = false;
    bool started_in_boot_ = false;
    int64_t touch_start_ms_ = 0;
};

#endif  // CORES3_TOUCH_GUARD_H_
