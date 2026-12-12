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
    kPushToTalk = 3,
    kMusicInterruptOnly = 4,
};

enum class TouchAction : uint8_t {
    kNone = 0,
    kEnterWifiConfig = 1,
    kToggleChat = 2,
    kNotifyLongPressHint = 3,
    kPttStart = 4,
    kPttCommit = 5,
    kPttCancel = 6,
    kInterruptMusic = 7,
};

inline constexpr int32_t kCoreS3ShortTapMaxMs = 500;
inline constexpr int32_t kCoreS3MinLongPressMs = 500;
inline constexpr int32_t kCoreS3MaxLongPressMs = 5000;
inline constexpr int32_t kCoreS3DefaultLongPressMs = 1500;
// Tolerate transient FT6336 0-point glitches up to 60 ms (2-3 polls at 20 ms)
// during a continuous hold without resetting the hold timer or breaking PTT.
inline constexpr int32_t kCoreS3ReleaseDebounceMs = 60;
// Require at least 2 consecutive multi-touch polls (40 ms) before invalidating
// a press in legacy long_press/short_tap modes, avoiding single-frame glitches.
inline constexpr int kCoreS3MultiTouchConfirmPolls = 2;
// Rate-limit on-screen hints when a short tap or short PTT hold is ignored.
inline constexpr int32_t kCoreS3HintCooldownMs = 3000;

// M5Stack CoreS3 logical touchscreen resolution and 4-layer PTT edge-guard limits.
inline constexpr int32_t kCoreS3ScreenWidth = 320;
inline constexpr int32_t kCoreS3ScreenHeight = 240;
inline constexpr int32_t kCoreS3MinEdgeMarginX = 0;
inline constexpr int32_t kCoreS3MaxEdgeMarginX = 120;
inline constexpr int32_t kCoreS3DefaultEdgeMarginX = 20;  // safe center x in [20, 299] (~2.5mm bezel guard)
inline constexpr int32_t kCoreS3MinEdgeMarginY = 0;
inline constexpr int32_t kCoreS3MaxEdgeMarginY = 90;
inline constexpr int32_t kCoreS3DefaultEdgeMarginY = 18;  // safe center y in [18, 221] (~74.4% usable area)
inline constexpr int32_t kCoreS3PttPressDebounceMs = 120;
inline constexpr int32_t kCoreS3PttMinCommitMs = 350;
inline constexpr int32_t kCoreS3PttMaxHoldMs = 30000;
// Small coordinate slack allowed during the 120 ms debounce window after a
// strict center-zone landing, preventing tiny finger tremor on the boundary
// from cancelling activation while still rejecting fast swipes to the bezel.
inline constexpr int32_t kCoreS3PttDebounceHysteresisPx = 16;

// Versioned NVS schema for `cores3_touch` so upgrades from legacy pre-v2
// push_to_talk / edge_margin=0x0 residues cleanly migrate once to the compiled
// defaults (`music_interrupt_only` + 20x18 px + `ambient_wake`), while
// preserving all subsequent user/MCP choices once `touch_cfg_ver >= 2`.
inline constexpr int32_t kCoreS3TouchConfigVersion = 2;
inline constexpr char kCoreS3TouchConfigVersionKey[] = "touch_cfg_ver";
static_assert(sizeof(kCoreS3TouchConfigVersionKey) - 1 <= 15,
              "NVS key must be <= 15 characters");

// Idle non-ambient hot WebSocket grace timeouts before yielding back to
// ambient_wake: short (3 s) when touch does not initiate manual PTT turns,
// longer (15 s) in push_to_talk mode so follow-up holds stay warm without
// locking out ambient_wake for the server's full 120 s keepalive window.
inline constexpr int64_t kCoreS3IdleExternalChannelGraceMs = 3000;
inline constexpr int64_t kCoreS3PttIdleExternalChannelGraceMs = 15000;

inline constexpr const char* TouchChatModeToString(TouchChatMode mode) {
    switch (mode) {
        case TouchChatMode::kShortTap:
            return "short_tap";
        case TouchChatMode::kLongPress:
            return "long_press";
        case TouchChatMode::kDisabled:
            return "disabled";
        case TouchChatMode::kPushToTalk:
            return "push_to_talk";
        case TouchChatMode::kMusicInterruptOnly:
            return "music_interrupt_only";
    }
    return "music_interrupt_only";
}

inline std::optional<TouchChatMode> ParseTouchChatMode(std::string_view value) {
    if (value == "music_interrupt_only") {
        return TouchChatMode::kMusicInterruptOnly;
    }
    if (value == "push_to_talk") {
        return TouchChatMode::kPushToTalk;
    }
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

inline constexpr bool IsValidCoreS3EdgeMarginX(int32_t px) {
    return px >= kCoreS3MinEdgeMarginX && px <= kCoreS3MaxEdgeMarginX;
}

inline constexpr bool IsValidCoreS3EdgeMarginY(int32_t px) {
    return px >= kCoreS3MinEdgeMarginY && px <= kCoreS3MaxEdgeMarginY;
}

inline constexpr int32_t ClampCoreS3EdgeMarginX(int32_t px) {
    if (px < kCoreS3MinEdgeMarginX) {
        return kCoreS3MinEdgeMarginX;
    }
    if (px > kCoreS3MaxEdgeMarginX) {
        return kCoreS3MaxEdgeMarginX;
    }
    return px;
}

inline constexpr int32_t ClampCoreS3EdgeMarginY(int32_t px) {
    if (px < kCoreS3MinEdgeMarginY) {
        return kCoreS3MinEdgeMarginY;
    }
    if (px > kCoreS3MaxEdgeMarginY) {
        return kCoreS3MaxEdgeMarginY;
    }
    return px;
}

inline constexpr int64_t ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode mode) {
    return (mode == TouchChatMode::kPushToTalk) ? kCoreS3PttIdleExternalChannelGraceMs
                                                : kCoreS3IdleExternalChannelGraceMs;
}

struct CoreS3PersistedTouchConfig {
    int32_t saved_version = 0;
    std::string_view saved_mode;
    int32_t saved_long_press_ms = 0;
    int32_t saved_edge_margin_x = -1;
    int32_t saved_edge_margin_y = -1;
};

struct CoreS3ResolvedTouchConfig {
    TouchChatMode mode = TouchChatMode::kMusicInterruptOnly;
    int32_t long_press_ms = kCoreS3DefaultLongPressMs;
    int32_t edge_margin_x = kCoreS3DefaultEdgeMarginX;
    int32_t edge_margin_y = kCoreS3DefaultEdgeMarginY;
    int32_t config_version = kCoreS3TouchConfigVersion;
    bool migrated = false;
    bool should_sync_default_ambient_wake = false;
};

inline CoreS3ResolvedTouchConfig ResolveCoreS3TouchConfig(
    const CoreS3PersistedTouchConfig& persisted, TouchChatMode compile_default_mode,
    int32_t compile_default_long_press_ms = kCoreS3DefaultLongPressMs,
    bool default_ambient_wake_enabled = true) {
    CoreS3ResolvedTouchConfig out;
    out.mode = compile_default_mode;
    out.long_press_ms = ClampCoreS3LongPressMs(compile_default_long_press_ms);
    out.edge_margin_x = kCoreS3DefaultEdgeMarginX;
    out.edge_margin_y = kCoreS3DefaultEdgeMarginY;
    out.config_version = kCoreS3TouchConfigVersion;

    if (persisted.saved_version < kCoreS3TouchConfigVersion) {
        out.migrated = true;
        out.should_sync_default_ambient_wake = default_ambient_wake_enabled;
        return out;
    }

    out.config_version = persisted.saved_version;
    if (auto parsed = ParseTouchChatMode(persisted.saved_mode); parsed.has_value()) {
        out.mode = *parsed;
    }
    if (persisted.saved_long_press_ms > 0) {
        out.long_press_ms = ClampCoreS3LongPressMs(persisted.saved_long_press_ms);
    }
    if (persisted.saved_edge_margin_x >= 0) {
        out.edge_margin_x = ClampCoreS3EdgeMarginX(persisted.saved_edge_margin_x);
    }
    if (persisted.saved_edge_margin_y >= 0) {
        out.edge_margin_y = ClampCoreS3EdgeMarginY(persisted.saved_edge_margin_y);
    }
    return out;
}

// Anti-accidental-touch state machine for M5Stack CoreS3 FT6336 touchpad.
//
// Invariants:
// 1. Short tap (< 500 ms) anywhere on screen during kDeviceStateStarting always
//    triggers kEnterWifiConfig regardless of active chat mode or edge margins,
//    preventing Wi-Fi provisioning lockout.
// 2. In kMusicInterruptOnly mode (default for ambient listening):
//    - Never interrupts AI speech (kDeviceStateSpeaking) and never interferes
//      with idle / ambient / listening states (always returns kNone);
//    - Only when is_music_playing == true, applies the same 4-layer edge-guard
//      (default 20x18 px margins, strict center landing, single-finger only,
//      120 ms steady hold debounce) and fires kInterruptMusic ONCE, latched
//      until full release.
// 3. In kPushToTalk mode, 4 hardware guardrails protect against accidental grip
//    and child palm touches:
//    (a) Four-sided edge dead-zone with strict first-frame landing validation
//        (edge-to-center slide is 100% rejected; movement hysteresis relaxes
//        once recording is active so slight finger drift never clips speech);
//    (b) Multi-touch / palm rejection (touch_num >= 2 locks out before mic open
//        and cleanly cancels/commits + locks out once active);
//    (c) 120 ms press debounce -> kPttStart; < 350 ms hold -> kPttCancel;
//        >= 350 ms hold -> kPttCommit;
//    (d) 30 s max-hold safety cap -> auto kPttCommit + lock until full release.
//
// Thread safety: Update() / ShouldNotifyPttHint() run on a single polling
// context (esp_timer task), while setters/getters may be called concurrently
// from the main Application/MCP task.
class CoreS3TouchGuard {
public:
    CoreS3TouchGuard(TouchChatMode mode = TouchChatMode::kMusicInterruptOnly,
                     int32_t long_press_ms = kCoreS3DefaultLongPressMs,
                     int32_t edge_margin_x = kCoreS3DefaultEdgeMarginX,
                     int32_t edge_margin_y = kCoreS3DefaultEdgeMarginY,
                     int32_t screen_width = kCoreS3ScreenWidth,
                     int32_t screen_height = kCoreS3ScreenHeight)
        : mode_(mode),
          long_press_ms_(ClampCoreS3LongPressMs(long_press_ms)),
          edge_margin_x_(ClampCoreS3EdgeMarginX(edge_margin_x)),
          edge_margin_y_(ClampCoreS3EdgeMarginY(edge_margin_y)),
          screen_width_(screen_width > 0 ? screen_width : kCoreS3ScreenWidth),
          screen_height_(screen_height > 0 ? screen_height : kCoreS3ScreenHeight) {}

    void SetMode(TouchChatMode mode) { mode_.store(mode, std::memory_order_relaxed); }

    TouchChatMode GetMode() const { return mode_.load(std::memory_order_relaxed); }

    void SetLongPressMs(int32_t ms) {
        long_press_ms_.store(ClampCoreS3LongPressMs(ms), std::memory_order_relaxed);
    }

    int32_t GetLongPressMs() const { return long_press_ms_.load(std::memory_order_relaxed); }

    void SetEdgeMarginX(int32_t px) {
        edge_margin_x_.store(ClampCoreS3EdgeMarginX(px), std::memory_order_relaxed);
    }

    int32_t GetEdgeMarginX() const { return edge_margin_x_.load(std::memory_order_relaxed); }

    void SetEdgeMarginY(int32_t px) {
        edge_margin_y_.store(ClampCoreS3EdgeMarginY(px), std::memory_order_relaxed);
    }

    int32_t GetEdgeMarginY() const { return edge_margin_y_.load(std::memory_order_relaxed); }

    int32_t GetScreenWidth() const { return screen_width_; }

    int32_t GetScreenHeight() const { return screen_height_; }

    static constexpr int32_t GetPttPressDebounceMs() { return kCoreS3PttPressDebounceMs; }

    static constexpr int32_t GetPttMinCommitMs() { return kCoreS3PttMinCommitMs; }

    static constexpr int32_t GetPttMaxHoldMs() { return kCoreS3PttMaxHoldMs; }

    bool IsInCenterSafeZone(int x, int y) const {
        const int32_t mx = GetEdgeMarginX();
        const int32_t my = GetEdgeMarginY();
        return x >= mx && x < (screen_width_ - mx) && y >= my && y < (screen_height_ - my);
    }

    bool IsPttActive() const { return ptt_active_; }

    bool ShouldNotifyPttHint(int64_t now_ms) {
        if (!has_shown_hint_ || (now_ms - last_hint_ms_) >= kCoreS3HintCooldownMs) {
            has_shown_hint_ = true;
            last_hint_ms_ = now_ms;
            return true;
        }
        return false;
    }

    void Reset() {
        active_ = false;
        invalidated_ = false;
        long_press_fired_ = false;
        music_interrupt_fired_ = false;
        ptt_active_ = false;
        started_in_boot_ = false;
        started_in_center_ = false;
        started_while_music_playing_ = false;
        touch_start_ms_ = 0;
        ptt_started_ms_ = 0;
        release_start_ms_ = -1;
        multi_touch_streak_ = 0;
    }

    TouchAction Update(int touch_count, int x, int y, int64_t now_ms, bool is_starting_state,
                       bool is_music_playing = false) {
        if (touch_count > 0) {
            if (!active_) {
                active_ = true;
                touch_start_ms_ = now_ms;
                release_start_ms_ = -1;
                started_in_boot_ = is_starting_state;
                started_in_center_ = IsInCenterSafeZone(x, y);
                started_while_music_playing_ = is_music_playing;
                long_press_fired_ = false;
                music_interrupt_fired_ = false;
                ptt_active_ = false;
                ptt_started_ms_ = 0;
                invalidated_ = false;
                multi_touch_streak_ = (touch_count > 1) ? 1 : 0;

                const TouchChatMode init_mode = GetMode();
                if (!is_starting_state && init_mode == TouchChatMode::kPushToTalk) {
                    if (touch_count >= 2 || !started_in_center_) {
                        invalidated_ = true;
                    }
                } else if (!is_starting_state && init_mode == TouchChatMode::kMusicInterruptOnly) {
                    if (!is_music_playing || touch_count >= 2 || !started_in_center_) {
                        invalidated_ = true;
                    }
                }
                return TouchAction::kNone;
            }

            // Finger is still touching (or recovered within the release debounce window).
            release_start_ms_ = -1;

            // Active PTT session handling takes priority even if mode changes mid-hold,
            // ensuring the microphone never stays latched open.
            if (ptt_active_) {
                const int64_t ptt_held_ms = now_ms - ptt_started_ms_;
                if (touch_count >= 2) {
                    ptt_active_ = false;
                    invalidated_ = true;
                    return (ptt_held_ms >= kCoreS3PttMinCommitMs) ? TouchAction::kPttCommit
                                                                  : TouchAction::kPttCancel;
                }
                if (ptt_held_ms >= kCoreS3PttMaxHoldMs) {
                    ptt_active_ = false;
                    invalidated_ = true;
                    return TouchAction::kPttCommit;
                }
                return TouchAction::kNone;
            }

            const TouchChatMode mode = GetMode();
            if (!is_starting_state && !started_in_boot_ && mode == TouchChatMode::kPushToTalk) {
                if (touch_count >= 2 || !started_in_center_) {
                    invalidated_ = true;
                    return TouchAction::kNone;
                }
                if (invalidated_) {
                    return TouchAction::kNone;
                }
                if (!IsInDebounceZone(x, y)) {
                    invalidated_ = true;
                    return TouchAction::kNone;
                }
                if ((now_ms - touch_start_ms_) >= kCoreS3PttPressDebounceMs) {
                    ptt_active_ = true;
                    ptt_started_ms_ = now_ms;
                    return TouchAction::kPttStart;
                }
                return TouchAction::kNone;
            }

            if (!is_starting_state && !started_in_boot_ &&
                mode == TouchChatMode::kMusicInterruptOnly) {
                if (music_interrupt_fired_ || invalidated_) {
                    return TouchAction::kNone;
                }
                if (!started_while_music_playing_ || !is_music_playing || touch_count >= 2 ||
                    !started_in_center_) {
                    invalidated_ = true;
                    return TouchAction::kNone;
                }
                if (!IsInDebounceZone(x, y)) {
                    invalidated_ = true;
                    return TouchAction::kNone;
                }
                if ((now_ms - touch_start_ms_) >= kCoreS3PttPressDebounceMs) {
                    music_interrupt_fired_ = true;
                    invalidated_ = true;
                    return TouchAction::kInterruptMusic;
                }
                return TouchAction::kNone;
            }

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

            if (mode == TouchChatMode::kLongPress) {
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
        const bool was_ptt_active = ptt_active_;
        const int64_t ptt_held_ms = release_start_ms_ - ptt_started_ms_;
        const bool was_boot_touch = started_in_boot_;
        Reset();

        // Always preserve boot-time short tap to enter Wi-Fi config mode.
        if (is_starting_state && !was_ptt_active && duration_ms >= 0 &&
            duration_ms < kCoreS3ShortTapMaxMs) {
            return TouchAction::kEnterWifiConfig;
        }

        if (was_ptt_active) {
            return (ptt_held_ms >= kCoreS3PttMinCommitMs) ? TouchAction::kPttCommit
                                                          : TouchAction::kPttCancel;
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
            if (ShouldNotifyPttHint(now_ms)) {
                return TouchAction::kNotifyLongPressHint;
            }
        }

        return TouchAction::kNone;
    }

    // Backward-compatible overload for callers/tests without coordinates.
    TouchAction Update(int touch_count, int64_t now_ms, bool is_starting_state) {
        return Update(touch_count, screen_width_ / 2, screen_height_ / 2, now_ms,
                      is_starting_state, false);
    }

private:
    bool IsInDebounceZone(int x, int y) const {
        const int32_t mx = GetEdgeMarginX();
        const int32_t my = GetEdgeMarginY();
        const int32_t slack_x =
            (mx > kCoreS3PttDebounceHysteresisPx) ? (mx - kCoreS3PttDebounceHysteresisPx) : 0;
        const int32_t slack_y =
            (my > kCoreS3PttDebounceHysteresisPx) ? (my - kCoreS3PttDebounceHysteresisPx) : 0;
        return x >= slack_x && x < (screen_width_ - slack_x) && y >= slack_y &&
               y < (screen_height_ - slack_y);
    }

    std::atomic<TouchChatMode> mode_;
    std::atomic<int32_t> long_press_ms_;
    std::atomic<int32_t> edge_margin_x_;
    std::atomic<int32_t> edge_margin_y_;
    int32_t screen_width_;
    int32_t screen_height_;
    bool active_ = false;
    bool invalidated_ = false;
    bool long_press_fired_ = false;
    bool music_interrupt_fired_ = false;
    bool ptt_active_ = false;
    bool started_in_boot_ = false;
    bool started_in_center_ = false;
    bool started_while_music_playing_ = false;
    bool has_shown_hint_ = false;
    int64_t touch_start_ms_ = 0;
    int64_t ptt_started_ms_ = 0;
    int64_t release_start_ms_ = -1;
    int64_t last_hint_ms_ = 0;
    int multi_touch_streak_ = 0;
};

#endif  // CORES3_TOUCH_GUARD_H_
