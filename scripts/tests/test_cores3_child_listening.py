import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "main"
CORES3_DIR = MAIN_DIR / "boards" / "m5stack" / "core-s3"
MANAGED_CJSON = ROOT / "managed_components" / "espressif__cjson" / "cJSON"


TOUCH_GUARD_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>

#include "touch_guard.h"

static TouchAction ReleaseFully(CoreS3TouchGuard& guard, int64_t release_ms,
                                bool is_starting_state) {
    // 20 ms polls: 0, 20, 40, 60 ms remain inside debounce window; 80 ms (> 60 ms) finalizes.
    assert(guard.Update(0, release_ms, is_starting_state) == TouchAction::kNone);
    assert(guard.Update(0, release_ms + 20, is_starting_state) == TouchAction::kNone);
    assert(guard.Update(0, release_ms + 40, is_starting_state) == TouchAction::kNone);
    assert(guard.Update(0, release_ms + 60, is_starting_state) == TouchAction::kNone);
    return guard.Update(0, release_ms + 80, is_starting_state);
}

static void TestModeParsingAndClamping() {
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kMusicInterruptOnly)) ==
           "music_interrupt_only");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kPushToTalk)) == "push_to_talk");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kShortTap)) == "short_tap");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kLongPress)) == "long_press");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kDisabled)) == "disabled");

    assert(ParseTouchChatMode("music_interrupt_only") == TouchChatMode::kMusicInterruptOnly);
    assert(ParseTouchChatMode("push_to_talk") == TouchChatMode::kPushToTalk);
    assert(ParseTouchChatMode("short_tap") == TouchChatMode::kShortTap);
    assert(ParseTouchChatMode("long_press") == TouchChatMode::kLongPress);
    assert(ParseTouchChatMode("disabled") == TouchChatMode::kDisabled);
    assert(!ParseTouchChatMode("").has_value());
    assert(!ParseTouchChatMode("tap").has_value());
    assert(!ParseTouchChatMode("LONG_PRESS").has_value());
    assert(!ParseTouchChatMode("MUSIC_INTERRUPT_ONLY").has_value());

    assert(ClampCoreS3LongPressMs(100) == kCoreS3MinLongPressMs);
    assert(ClampCoreS3LongPressMs(500) == 500);
    assert(ClampCoreS3LongPressMs(1500) == 1500);
    assert(ClampCoreS3LongPressMs(5000) == 5000);
    assert(ClampCoreS3LongPressMs(9999) == kCoreS3MaxLongPressMs);
}

static void TestLongPressWithReleaseDebounceAndHintCooldown() {
    CoreS3TouchGuard guard(TouchChatMode::kLongPress, 1500);
    assert(guard.GetMode() == TouchChatMode::kLongPress);
    assert(guard.GetLongPressMs() == 1500);

    // Idle release without press does nothing.
    assert(guard.Update(0, 0, false) == TouchAction::kNone);

    // First blocked short tap (200 ms) emits rate-limited long-press hint on confirmed release.
    assert(guard.Update(1, 1000, false) == TouchAction::kNone);
    assert(guard.Update(1, 1100, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 1200, false) == TouchAction::kNotifyLongPressHint);

    // Second short tap within 3000 ms cooldown is silently ignored (no hint spam).
    assert(guard.Update(1, 2000, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 2150, false) == TouchAction::kNone);

    // Short tap after 3000 ms cooldown emits hint again.
    assert(guard.Update(1, 4500, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 4650, false) == TouchAction::kNotifyLongPressHint);

    // Continuous 1-finger hold with transient 40 ms release glitch (2 polls of 0) still succeeds!
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(guard.Update(1, 10500, false) == TouchAction::kNone);
    assert(guard.Update(0, 10520, false) == TouchAction::kNone);
    assert(guard.Update(0, 10540, false) == TouchAction::kNone);
    assert(guard.Update(1, 10560, false) == TouchAction::kNone);
    // Also test 60 ms glitch (3 polls of 0: 11020, 11040, 11060 -> recovers at 11080).
    assert(guard.Update(0, 11020, false) == TouchAction::kNone);
    assert(guard.Update(0, 11040, false) == TouchAction::kNone);
    assert(guard.Update(0, 11060, false) == TouchAction::kNone);
    assert(guard.Update(1, 11080, false) == TouchAction::kNone);
    assert(guard.Update(1, 11480, false) == TouchAction::kNone);
    assert(guard.Update(1, 11500, false) == TouchAction::kToggleChat);
    // Holding longer and then releasing must NOT fire again and must NOT emit hint.
    assert(guard.Update(1, 12500, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 12600, false) == TouchAction::kNone);
}

static void TestMultiTouchThumbGlitchVsPalmRejection() {
    CoreS3TouchGuard guard(TouchChatMode::kLongPress, 1500);

    // Single-frame thumb ghost point (1 poll of num=2) must NOT cancel adult long press.
    assert(guard.Update(1, 1000, false) == TouchAction::kNone);
    assert(guard.Update(1, 1500, false) == TouchAction::kNone);
    assert(guard.Update(2, 1520, false) == TouchAction::kNone);
    assert(guard.Update(1, 1540, false) == TouchAction::kNone);
    assert(guard.Update(1, 2500, false) == TouchAction::kToggleChat);
    assert(ReleaseFully(guard, 2600, false) == TouchAction::kNone);

    // Two consecutive polls of num=2 (palm/two-finger grab) invalidate the entire press cycle.
    assert(guard.Update(1, 5000, false) == TouchAction::kNone);
    assert(guard.Update(2, 5500, false) == TouchAction::kNone);
    assert(guard.Update(2, 5520, false) == TouchAction::kNone);
    assert(guard.Update(1, 5540, false) == TouchAction::kNone);
    assert(guard.Update(1, 8000, false) == TouchAction::kNone);
    // Palm release also emits no hint.
    assert(ReleaseFully(guard, 8100, false) == TouchAction::kNone);

    // Clean single-finger long press works again afterwards.
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(guard.Update(1, 11500, false) == TouchAction::kToggleChat);
    assert(ReleaseFully(guard, 11600, false) == TouchAction::kNone);
}

static TouchAction ReleaseFullyXY(CoreS3TouchGuard& guard, int x, int y, int64_t release_ms,
                                  bool is_starting_state, bool is_music_playing = false) {
    assert(guard.Update(0, x, y, release_ms, is_starting_state, is_music_playing) ==
           TouchAction::kNone);
    assert(guard.Update(0, x, y, release_ms + 20, is_starting_state, is_music_playing) ==
           TouchAction::kNone);
    assert(guard.Update(0, x, y, release_ms + 40, is_starting_state, is_music_playing) ==
           TouchAction::kNone);
    assert(guard.Update(0, x, y, release_ms + 60, is_starting_state, is_music_playing) ==
           TouchAction::kNone);
    return guard.Update(0, x, y, release_ms + 80, is_starting_state, is_music_playing);
}

static void TestBootWifiProvisioningAlwaysPreserved() {
    for (TouchChatMode mode : {TouchChatMode::kMusicInterruptOnly, TouchChatMode::kPushToTalk,
                               TouchChatMode::kShortTap, TouchChatMode::kLongPress,
                               TouchChatMode::kDisabled}) {
        CoreS3TouchGuard guard(mode, 1500);

        // Short tap (450 ms < 500 ms; even after 80 ms debounce confirmation, press
        // duration is 450 ms) during kDeviceStateStarting enters Wi-Fi config.
        assert(guard.Update(1, 100, true) == TouchAction::kNone);
        assert(ReleaseFully(guard, 550, true) == TouchAction::kEnterWifiConfig);

        // Full-screen privilege during boot: even an edge corner tap (5, 5) enters Wi-Fi config.
        assert(guard.Update(1, 5, 5, 600, true) == TouchAction::kNone);
        assert(ReleaseFullyXY(guard, 5, 5, 800, true) == TouchAction::kEnterWifiConfig);

        // Long press (>= 500 ms) during kDeviceStateStarting must NOT toggle chat or enter config.
        assert(guard.Update(1, 1000, true) == TouchAction::kNone);
        assert(guard.Update(1, 3000, true) == TouchAction::kNone);
        assert(ReleaseFully(guard, 3100, true) == TouchAction::kNone);

        // Touch that began in Starting state and released after leaving Starting must not
        // spuriously toggle chat, trigger PTT, or show hint.
        assert(guard.Update(1, 4000, true) == TouchAction::kNone);
        assert(ReleaseFully(guard, 4150, false) == TouchAction::kNone);
    }
}

static void TestDisabledAndShortTapAndRuntimeSwitch() {
    CoreS3TouchGuard guard(TouchChatMode::kDisabled, 1500);

    // Disabled mode ignores both short taps and very long holds (and emits no hint).
    assert(guard.Update(1, 1000, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 1100, false) == TouchAction::kNone);
    assert(guard.Update(1, 2000, false) == TouchAction::kNone);
    assert(guard.Update(1, 8000, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 8100, false) == TouchAction::kNone);

    // Runtime switch to legacy short_tap mode.
    guard.SetMode(TouchChatMode::kShortTap);
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 10250, false) == TouchAction::kToggleChat);
    // >= 500 ms does not trigger short_tap.
    assert(guard.Update(1, 11000, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 11500, false) == TouchAction::kNone);
    // Confirmed 2-finger tap ignored in short_tap mode too.
    assert(guard.Update(2, 12000, false) == TouchAction::kNone);
    assert(guard.Update(2, 12020, false) == TouchAction::kNone);
    assert(ReleaseFully(guard, 12100, false) == TouchAction::kNone);

    // Runtime switch mid-press from short_tap -> disabled suppresses release trigger.
    assert(guard.Update(1, 13000, false) == TouchAction::kNone);
    guard.SetMode(TouchChatMode::kDisabled);
    assert(ReleaseFully(guard, 13100, false) == TouchAction::kNone);

    // Runtime threshold update in long_press mode.
    guard.SetMode(TouchChatMode::kLongPress);
    guard.SetLongPressMs(2200);
    assert(guard.GetLongPressMs() == 2200);
    assert(guard.Update(1, 20000, false) == TouchAction::kNone);
    assert(guard.Update(1, 21500, false) == TouchAction::kNone);
    assert(guard.Update(1, 22200, false) == TouchAction::kToggleChat);
    assert(ReleaseFully(guard, 22300, false) == TouchAction::kNone);
}

static void TestPushToTalkDefaultsAndMarginValidation() {
    CoreS3TouchGuard default_guard;
    assert(default_guard.GetMode() == TouchChatMode::kMusicInterruptOnly);
    assert(default_guard.GetEdgeMarginX() == 20);
    assert(default_guard.GetEdgeMarginY() == 18);
    assert(default_guard.GetScreenWidth() == 320);
    assert(default_guard.GetScreenHeight() == 240);
    assert(CoreS3TouchGuard::GetPttPressDebounceMs() == 120);
    assert(CoreS3TouchGuard::GetPttMinCommitMs() == 350);
    assert(CoreS3TouchGuard::GetPttMaxHoldMs() == 30000);

    assert(std::string_view(TouchChatModeToString(TouchChatMode::kPushToTalk)) == "push_to_talk");
    assert(ParseTouchChatMode("push_to_talk") == TouchChatMode::kPushToTalk);
    assert(!ParseTouchChatMode("PUSH_TO_TALK").has_value());
    assert(!ParseTouchChatMode("ptt").has_value());

    assert(!IsValidCoreS3EdgeMarginX(-1));
    assert(IsValidCoreS3EdgeMarginX(0));
    assert(IsValidCoreS3EdgeMarginX(20));
    assert(IsValidCoreS3EdgeMarginX(120));
    assert(!IsValidCoreS3EdgeMarginX(121));
    assert(ClampCoreS3EdgeMarginX(-10) == 0);
    assert(ClampCoreS3EdgeMarginX(200) == 120);

    assert(!IsValidCoreS3EdgeMarginY(-1));
    assert(IsValidCoreS3EdgeMarginY(0));
    assert(IsValidCoreS3EdgeMarginY(18));
    assert(IsValidCoreS3EdgeMarginY(90));
    assert(!IsValidCoreS3EdgeMarginY(91));
    assert(ClampCoreS3EdgeMarginY(-5) == 0);
    assert(ClampCoreS3EdgeMarginY(150) == 90);

    // Exact default safe-zone boundaries: x in [20, 299] (280 px), y in [18, 221] (204 px).
    assert(default_guard.IsInCenterSafeZone(20, 18));
    assert(default_guard.IsInCenterSafeZone(299, 221));
    assert(default_guard.IsInCenterSafeZone(160, 120));
    assert(!default_guard.IsInCenterSafeZone(19, 120));
    assert(!default_guard.IsInCenterSafeZone(300, 120));
    assert(!default_guard.IsInCenterSafeZone(160, 17));
    assert(!default_guard.IsInCenterSafeZone(160, 222));
    assert(!default_guard.IsInCenterSafeZone(-1, 120));
    assert(!default_guard.IsInCenterSafeZone(320, 120));
    assert(!default_guard.IsInCenterSafeZone(160, -1));
    assert(!default_guard.IsInCenterSafeZone(160, 240));

    // Extreme margin 0x0 still rejects out-of-range coordinates.
    default_guard.SetEdgeMarginX(0);
    default_guard.SetEdgeMarginY(0);
    assert(default_guard.IsInCenterSafeZone(0, 0));
    assert(default_guard.IsInCenterSafeZone(319, 239));
    assert(!default_guard.IsInCenterSafeZone(-1, 0));
    assert(!default_guard.IsInCenterSafeZone(320, 0));
    assert(!default_guard.IsInCenterSafeZone(0, 240));

    // Max margin 120x90 -> x in [120, 199], y in [90, 149].
    default_guard.SetEdgeMarginX(120);
    default_guard.SetEdgeMarginY(90);
    assert(default_guard.IsInCenterSafeZone(120, 90));
    assert(default_guard.IsInCenterSafeZone(199, 149));
    assert(!default_guard.IsInCenterSafeZone(119, 90));
    assert(!default_guard.IsInCenterSafeZone(200, 90));
    assert(!default_guard.IsInCenterSafeZone(120, 89));
    assert(!default_guard.IsInCenterSafeZone(120, 150));
}

static void TestPushToTalkEdgeDeadZoneAndSlideRejection() {
    CoreS3TouchGuard guard(TouchChatMode::kPushToTalk);  // Explicit kPushToTalk, 20x18 margins.

    // Four edges and corners are 100% rejected even if held long or slid into center.
    struct EdgePoint {
        int x;
        int y;
    };
    const EdgePoint edges[] = {
        {19, 120},   // Left dead zone
        {300, 120},  // Right dead zone
        {160, 17},   // Top dead zone
        {160, 222},  // Bottom dead zone
        {0, 0},      // Top-left corner
        {319, 239},  // Bottom-right corner
    };
    int64_t t = 1000;
    for (const auto& pt : edges) {
        // Frame 1 on edge, immediately slides to center (160, 120) and holds for 2 s.
        assert(guard.Update(1, pt.x, pt.y, t, false) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 20, false) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 120, false) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 1000, false) == TouchAction::kNone);
        assert(!guard.IsPttActive());
        assert(ReleaseFullyXY(guard, 160, 120, t + 2000, false) == TouchAction::kNone);
        t += 3000;
    }

    // Swiping from center straight out to bezel during the 120 ms debounce is rejected
    // (debounce slack is 16 px -> x in [4, 315], y in [2, 237] for 20x18 margins).
    assert(guard.Update(1, 25, 120, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 3, 120, t + 40, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 140, false) == TouchAction::kNone);
    assert(!guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 160, 120, t + 500, false) == TouchAction::kNone);
    t += 1000;

    assert(guard.Update(1, 160, 20, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 1, t + 40, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 140, false) == TouchAction::kNone);
    assert(!guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 160, 120, t + 500, false) == TouchAction::kNone);
    t += 1000;

    // Slight finger wobble near the 20x18 boundary stays inside debounce hysteresis
    // ([4, 315] x [2, 237]) and must NOT be narrowed or cancelled during the 120 ms debounce.
    assert(guard.Update(1, 20, 18, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 4, 2, t + 60, false) == TouchAction::kNone);
    assert(guard.Update(1, 4, 2, t + 120, false) == TouchAction::kPttStart);
    assert(guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 4, 2, t + 600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
    t += 1000;

    assert(guard.Update(1, 299, 221, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 315, 237, t + 60, false) == TouchAction::kNone);
    assert(guard.Update(1, 315, 237, t + 120, false) == TouchAction::kPttStart);
    assert(guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 315, 237, t + 600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
    t += 1000;

    // Strict boundary landing at (20, 18) and (299, 221) activates cleanly after 120 ms.
    assert(guard.Update(1, 20, 18, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 20, 18, t + 100, false) == TouchAction::kNone);
    assert(guard.Update(1, 20, 18, t + 120, false) == TouchAction::kPttStart);
    assert(guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 20, 18, t + 600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
    t += 1000;

    assert(guard.Update(1, 299, 221, t, false) == TouchAction::kNone);
    assert(guard.Update(1, 299, 221, t + 120, false) == TouchAction::kPttStart);
    assert(guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 299, 221, t + 600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());

    // Narrow custom margins (< 16 px hysteresis) clamp debounce slack to 0 without narrowing.
    CoreS3TouchGuard narrow_guard(TouchChatMode::kPushToTalk, kCoreS3DefaultLongPressMs, 10, 10);
    assert(narrow_guard.Update(1, 10, 10, 1000, false) == TouchAction::kNone);
    assert(narrow_guard.Update(1, 0, 0, 1060, false) == TouchAction::kNone);
    assert(narrow_guard.Update(1, 0, 0, 1120, false) == TouchAction::kPttStart);
    assert(ReleaseFullyXY(narrow_guard, 0, 0, 1600, false) == TouchAction::kPttCommit);
}

static void TestPushToTalkDebounceCancelCommitDriftAndGlitch() {
    CoreS3TouchGuard guard(TouchChatMode::kPushToTalk);

    // 1. Light brush < 120 ms is silently swallowed (never emits kPttStart or kPttCancel).
    assert(guard.Update(1, 160, 120, 1000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 1100, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 1110, false) == TouchAction::kNone);

    // 2. Short accidental hold: >= 120 ms -> kPttStart, release at +340 ms (< 350 ms) -> kPttCancel.
    assert(guard.Update(1, 160, 120, 2000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 2120, false) == TouchAction::kPttStart);
    assert(ReleaseFullyXY(guard, 160, 120, 2460, false) == TouchAction::kPttCancel);
    // Rate-limited PTT hint: first fires, second within 3000 ms suppressed, after 3000 ms fires.
    assert(guard.ShouldNotifyPttHint(2540));
    assert(!guard.ShouldNotifyPttHint(3500));
    assert(guard.ShouldNotifyPttHint(5540));

    // 3. Exact 350 ms threshold since kPttStart -> kPttCommit.
    assert(guard.Update(1, 160, 120, 6000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 6120, false) == TouchAction::kPttStart);
    assert(ReleaseFullyXY(guard, 160, 120, 6470, false) == TouchAction::kPttCommit);

    // 4. Mid-recording drift toward screen edges + 40 ms FT6336 0-point glitch must NOT cut off.
    assert(guard.Update(1, 160, 120, 8000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 8120, false) == TouchAction::kPttStart);
    // Small hand drift outside safe center zone while holding.
    assert(guard.Update(1, 8, 120, 8300, false) == TouchAction::kNone);
    assert(guard.Update(1, 310, 230, 8500, false) == TouchAction::kNone);
    // Transient 40 ms capacitive dropout (2 polls of num=0) recovers cleanly.
    assert(guard.Update(0, 310, 230, 8520, false) == TouchAction::kNone);
    assert(guard.Update(0, 310, 230, 8540, false) == TouchAction::kNone);
    assert(guard.Update(1, 305, 225, 8560, false) == TouchAction::kNone);
    assert(guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 305, 225, 9200, false) == TouchAction::kPttCommit);
}

static void TestPushToTalkMultiTouchAndMaxHoldAndModeSwitch() {
    CoreS3TouchGuard guard(TouchChatMode::kPushToTalk);

    // 1. Multi-touch on frame 1 locks out until full release even if reduced to 1 finger.
    assert(guard.Update(2, 160, 120, 1000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 1020, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 2000, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 2100, false) == TouchAction::kNone);

    // 2. Multi-touch during 120 ms debounce locks out until full release.
    assert(guard.Update(1, 160, 120, 3000, false) == TouchAction::kNone);
    assert(guard.Update(2, 160, 120, 3060, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 3120, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 4000, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 4100, false) == TouchAction::kNone);

    // 3. Multi-touch while PTT active (< 350 ms) -> immediate kPttCancel + lock until release.
    assert(guard.Update(1, 160, 120, 5000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 5120, false) == TouchAction::kPttStart);
    assert(guard.Update(2, 160, 120, 5320, false) == TouchAction::kPttCancel);
    assert(!guard.IsPttActive());
    // Staying touched must NOT re-trigger.
    assert(guard.Update(1, 160, 120, 5500, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 6000, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 6100, false) == TouchAction::kNone);

    // 4. Multi-touch while PTT active (>= 350 ms) -> immediate kPttCommit + lock until release.
    assert(guard.Update(1, 160, 120, 7000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 7120, false) == TouchAction::kPttStart);
    assert(guard.Update(2, 160, 120, 7600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
    assert(guard.Update(1, 160, 120, 8000, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 8100, false) == TouchAction::kNone);

    // 5. 30 s safety cap auto-commits at 30000 ms and locks until full release.
    assert(guard.Update(1, 160, 120, 10000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 10120, false) == TouchAction::kPttStart);
    assert(guard.Update(1, 160, 120, 40100, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 40120, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
    assert(guard.Update(1, 160, 120, 45000, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 45100, false) == TouchAction::kNone);

    // 6. Clean press works again immediately after safety cap release.
    assert(guard.Update(1, 160, 120, 50000, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 50120, false) == TouchAction::kPttStart);
    // Even if MCP switches mode away mid-hold, release still cleanly ends PTT (no stuck mic).
    guard.SetMode(TouchChatMode::kDisabled);
    assert(ReleaseFullyXY(guard, 160, 120, 50600, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());

    // 7. Edge press started in short_tap and switched to push_to_talk mid-press must NOT start PTT.
    guard.SetMode(TouchChatMode::kShortTap);
    assert(guard.Update(1, 10, 120, 60000, false) == TouchAction::kNone);
    guard.SetMode(TouchChatMode::kPushToTalk);
    assert(guard.Update(1, 160, 120, 60200, false) == TouchAction::kNone);
    assert(!guard.IsPttActive());
    assert(ReleaseFullyXY(guard, 160, 120, 60500, false) == TouchAction::kNone);
}

static void TestMusicInterruptOnlyFullMatrix() {
    CoreS3TouchGuard guard;  // Default mode: kMusicInterruptOnly, 20x18 px margins.
    assert(guard.GetMode() == TouchChatMode::kMusicInterruptOnly);
    assert(guard.GetEdgeMarginX() == 20);
    assert(guard.GetEdgeMarginY() == 18);

    // 1. Speaking / Idle / Ambient / Listening (is_music_playing == false):
    //    short taps, 120 ms holds, 2 s long-presses, and palm touches MUST all return kNone.
    assert(guard.Update(1, 160, 120, 1000, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 1120, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 1500, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 3000, false, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 3100, false, false) == TouchAction::kNone);

    // Quick tap in Idle/Ambient also emits no hint and no chat toggle.
    assert(guard.Update(1, 160, 120, 4000, false, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 4150, false, false) == TouchAction::kNone);

    // 2. Touch starting while is_music_playing == false (e.g. during Speaking intro)
    //    must NEVER trigger kInterruptMusic even if music starts while hand stays on screen.
    assert(guard.Update(1, 160, 120, 5000, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 5060, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 5200, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 6000, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 6100, false, true) == TouchAction::kNone);

    // 3. Music playing (is_music_playing == true): light brush < 120 ms is silently rejected.
    assert(guard.Update(1, 160, 120, 7000, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 7100, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 7119, false, true) == TouchAction::kNone);

    // 4. Music playing: single finger in center steady >= 120 ms fires kInterruptMusic ONCE
    //    and stays latched until full release (zero duplicate triggers).
    assert(guard.Update(1, 160, 120, 8000, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 8100, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 8120, false, true) == TouchAction::kInterruptMusic);
    assert(guard.Update(1, 160, 120, 8140, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 9000, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, 10000, false, false) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, 10100, false, false) == TouchAction::kNone);

    // Exact 20x18 safe-zone corners (20, 18) and (299, 221) also trigger cleanly after 120 ms.
    assert(guard.Update(1, 20, 18, 11000, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 20, 18, 11120, false, true) == TouchAction::kInterruptMusic);
    assert(ReleaseFullyXY(guard, 20, 18, 11200, false, false) == TouchAction::kNone);

    assert(guard.Update(1, 299, 221, 12000, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 315, 237, 12060, false, true) == TouchAction::kNone);  // within 16px slack
    assert(guard.Update(1, 315, 237, 12120, false, true) == TouchAction::kInterruptMusic);
    assert(ReleaseFullyXY(guard, 315, 237, 12200, false, false) == TouchAction::kNone);

    // 5. All four edge dead zones & corners rejected even if slid into center and held 2 s.
    struct Pt {
        int x;
        int y;
    };
    const Pt edges[] = {{19, 120}, {300, 120}, {160, 17}, {160, 222}, {0, 0}, {319, 239}};
    int64_t t = 15000;
    for (const auto& pt : edges) {
        assert(guard.Update(1, pt.x, pt.y, t, false, true) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 20, false, true) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 120, false, true) == TouchAction::kNone);
        assert(guard.Update(1, 160, 120, t + 2000, false, true) == TouchAction::kNone);
        assert(ReleaseFullyXY(guard, 160, 120, t + 2100, false, true) == TouchAction::kNone);
        t += 3000;
    }

    // 6. Fast swipe from center straight to bezel during 120 ms debounce is rejected.
    assert(guard.Update(1, 25, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 3, 120, t + 40, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 140, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, t + 300, false, true) == TouchAction::kNone);
    t += 1000;

    // 7. Multi-touch / palm rejection (on frame 1 or during 120 ms debounce).
    assert(guard.Update(2, 160, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 20, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 200, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, t + 300, false, true) == TouchAction::kNone);
    t += 1000;

    assert(guard.Update(1, 160, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(2, 160, 120, t + 60, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 120, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 300, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, t + 400, false, true) == TouchAction::kNone);
    t += 1000;

    // 8. Transient 40 ms capacitive dropout during 120 ms hold still succeeds cleanly.
    assert(guard.Update(1, 160, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(0, 160, 120, t + 40, false, true) == TouchAction::kNone);
    assert(guard.Update(0, 160, 120, t + 60, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 80, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 120, false, true) == TouchAction::kInterruptMusic);
    assert(ReleaseFullyXY(guard, 160, 120, t + 200, false, false) == TouchAction::kNone);
    t += 1000;

    // 9. Music ends mid-debounce -> aborts cleanly without firing kInterruptMusic.
    assert(guard.Update(1, 160, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 60, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 140, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, t + 200, false, true) == TouchAction::kNone);
    t += 1000;

    // 10. MCP live edge-margin update (56x48) narrows safe zone immediately.
    guard.SetEdgeMarginX(56);
    guard.SetEdgeMarginY(48);
    assert(guard.Update(1, 40, 120, t, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 160, false, true) == TouchAction::kNone);
    assert(ReleaseFullyXY(guard, 160, 120, t + 200, false, true) == TouchAction::kNone);
    t += 1000;
    assert(guard.Update(1, 56, 48, t, false, true) == TouchAction::kNone);
    assert(guard.Update(1, 56, 48, t + 120, false, true) == TouchAction::kInterruptMusic);
    assert(ReleaseFullyXY(guard, 56, 48, t + 200, false, false) == TouchAction::kNone);
    t += 1000;

    // 11. Runtime MCP switch from music_interrupt_only -> push_to_talk -> disabled works cleanly.
    guard.SetEdgeMarginX(20);
    guard.SetEdgeMarginY(18);
    guard.SetMode(TouchChatMode::kPushToTalk);
    assert(guard.Update(1, 160, 120, t, false, false) == TouchAction::kNone);
    assert(guard.Update(1, 160, 120, t + 120, false, false) == TouchAction::kPttStart);
    // Switching back to music_interrupt_only mid-PTT still cleanly commits PTT on release!
    guard.SetMode(TouchChatMode::kMusicInterruptOnly);
    assert(ReleaseFullyXY(guard, 160, 120, t + 600, false, false) == TouchAction::kPttCommit);
    assert(!guard.IsPttActive());
}

static void TestTouchConfigVersionedMigrationAndGraceResolver() {
    static_assert(kCoreS3TouchConfigVersion == 2);
    assert(ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode::kMusicInterruptOnly) == 3000);
    assert(ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode::kDisabled) == 3000);
    assert(ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode::kLongPress) == 3000);
    assert(ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode::kShortTap) == 3000);
    assert(ResolveCoreS3IdleExternalChannelGraceMs(TouchChatMode::kPushToTalk) == 15000);

    // 1. Legacy pre-v2 NVS residue (push_to_talk + 0x0 margins, unset touch_cfg_ver=0)
    //    must migrate once to compiled default (music_interrupt_only + 20x18 + ver=2)
    //    and request one-time ambient_wake sync when CONFIG_CORES3_DEFAULT_AMBIENT_WAKE=y.
    CoreS3PersistedTouchConfig legacy_v0;
    legacy_v0.saved_version = 0;
    legacy_v0.saved_mode = "push_to_talk";
    legacy_v0.saved_long_press_ms = 2400;
    legacy_v0.saved_edge_margin_x = 0;
    legacy_v0.saved_edge_margin_y = 0;
    const auto r0 = ResolveCoreS3TouchConfig(legacy_v0, TouchChatMode::kMusicInterruptOnly,
                                             kCoreS3DefaultLongPressMs, true);
    assert(r0.migrated);
    assert(r0.should_sync_default_ambient_wake);
    assert(r0.config_version == 2);
    assert(r0.mode == TouchChatMode::kMusicInterruptOnly);
    assert(r0.long_press_ms == 1500);
    assert(r0.edge_margin_x == 20);
    assert(r0.edge_margin_y == 18);

    // 2. Legacy v1 migration with CONFIG_CORES3_DEFAULT_AMBIENT_WAKE=n must not force ambient_wake.
    CoreS3PersistedTouchConfig legacy_v1 = legacy_v0;
    legacy_v1.saved_version = 1;
    const auto r1 = ResolveCoreS3TouchConfig(legacy_v1, TouchChatMode::kMusicInterruptOnly,
                                             kCoreS3DefaultLongPressMs, false);
    assert(r1.migrated);
    assert(!r1.should_sync_default_ambient_wake);
    assert(r1.config_version == 2);
    assert(r1.mode == TouchChatMode::kMusicInterruptOnly);
    assert(r1.edge_margin_x == 20 && r1.edge_margin_y == 18);

    // 3. Once touch_cfg_ver == 2, explicit user MCP choices (push_to_talk, custom margins,
    //    long_press, disabled) MUST be respected across reboots without overwriting!
    CoreS3PersistedTouchConfig user_ptt_v2;
    user_ptt_v2.saved_version = 2;
    user_ptt_v2.saved_mode = "push_to_talk";
    user_ptt_v2.saved_long_press_ms = 2200;
    user_ptt_v2.saved_edge_margin_x = 0;
    user_ptt_v2.saved_edge_margin_y = 12;
    const auto r2 = ResolveCoreS3TouchConfig(user_ptt_v2, TouchChatMode::kMusicInterruptOnly,
                                             kCoreS3DefaultLongPressMs, true);
    assert(!r2.migrated);
    assert(!r2.should_sync_default_ambient_wake);
    assert(r2.config_version == 2);
    assert(r2.mode == TouchChatMode::kPushToTalk);
    assert(r2.long_press_ms == 2200);
    assert(r2.edge_margin_x == 0);
    assert(r2.edge_margin_y == 12);

    CoreS3PersistedTouchConfig user_disabled_v2;
    user_disabled_v2.saved_version = 2;
    user_disabled_v2.saved_mode = "disabled";
    const auto r3 = ResolveCoreS3TouchConfig(user_disabled_v2, TouchChatMode::kMusicInterruptOnly,
                                             kCoreS3DefaultLongPressMs, true);
    assert(!r3.migrated);
    assert(!r3.should_sync_default_ambient_wake);
    assert(r3.mode == TouchChatMode::kDisabled);
    assert(r3.edge_margin_x == 20 && r3.edge_margin_y == 18);

    // 4. Future config version (> 2) is also respected untouched.
    CoreS3PersistedTouchConfig future_v3;
    future_v3.saved_version = 3;
    future_v3.saved_mode = "long_press";
    future_v3.saved_long_press_ms = 1800;
    const auto r4 = ResolveCoreS3TouchConfig(future_v3, TouchChatMode::kMusicInterruptOnly,
                                             kCoreS3DefaultLongPressMs, true);
    assert(!r4.migrated);
    assert(!r4.should_sync_default_ambient_wake);
    assert(r4.config_version == 3);
    assert(r4.mode == TouchChatMode::kLongPress);
    assert(r4.long_press_ms == 1800);
}

int main() {
    TestModeParsingAndClamping();
    TestLongPressWithReleaseDebounceAndHintCooldown();
    TestMultiTouchThumbGlitchVsPalmRejection();
    TestBootWifiProvisioningAlwaysPreserved();
    TestDisabledAndShortTapAndRuntimeSwitch();
    TestPushToTalkDefaultsAndMarginValidation();
    TestPushToTalkEdgeDeadZoneAndSlideRejection();
    TestPushToTalkDebounceCancelCommitDriftAndGlitch();
    TestPushToTalkMultiTouchAndMaxHoldAndModeSwitch();
    TestMusicInterruptOnlyFullMatrix();
    TestTouchConfigVersionedMigrationAndGraceResolver();
    std::printf("CoreS3TouchGuard host tests passed!\n");
    return 0;
}
"""


MINI_CJSON_HEADER = r"""
#ifndef MINI_CJSON_H_
#define MINI_CJSON_H_

#include <cstring>

struct cJSON {
    cJSON* next = nullptr;
    cJSON* child = nullptr;
    int type = 0;  // 1=object, 2=string
    char* valuestring = nullptr;
    char* string = nullptr;
};

inline int cJSON_IsObject(const cJSON* item) { return item != nullptr && item->type == 1; }
inline int cJSON_IsString(const cJSON* item) { return item != nullptr && item->type == 2; }
inline const cJSON* cJSON_GetObjectItem(const cJSON* obj, const char* name) {
    if (!cJSON_IsObject(obj) || name == nullptr) return nullptr;
    for (const cJSON* it = obj->child; it != nullptr; it = it->next) {
        if (it->string != nullptr && std::strcmp(it->string, name) == 0) {
            return it;
        }
    }
    return nullptr;
}

#endif
"""


OTA_ASSETS_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>

#include "ota_assets_policy.h"

static void TestUrlRedaction() {
    assert(RedactUrlForLog("https://www.example.com/secret-path-123/assets.bin?sig=abc") ==
           "https://www.example.com/<redacted>");
    assert(RedactUrlForLog("http://127.0.0.1:18082/dl/tok/assets.bin") ==
           "http://127.0.0.1:18082/<redacted>");
    assert(RedactUrlForLog("https://www.example.com") == "https://www.example.com");
    assert(RedactUrlForLog("https://www.example.com?q=secret") ==
           "https://www.example.com/<redacted>");
    assert(RedactUrlForLog("not-a-url") == "<redacted>");
    assert(RedactUrlForLog("") == "<redacted>");
    assert(RedactUrlForLog("https:///empty-host") == "<redacted>");
}

static void TestEvaluateOtaAssetsUpdate() {
    const std::string sha_a =
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const std::string sha_a_upper =
        "0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF";
    const std::string sha_b =
        "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210";

    // New assets when local NVS is empty.
    auto r1 = EvaluateOtaAssetsUpdate("https://example.com/p/assets.bin", sha_a_upper, "");
    assert(r1.has_update);
    assert(r1.url == "https://example.com/p/assets.bin");
    assert(r1.sha256 == sha_a);

    // Matching sha256 (case-insensitive) -> no update.
    auto r2 = EvaluateOtaAssetsUpdate("https://example.com/p/assets.bin", sha_a_upper, sha_a);
    assert(!r2.has_update);

    // Different sha256 -> update.
    auto r3 = EvaluateOtaAssetsUpdate("https://example.com/p/assets.bin", sha_b, sha_a);
    assert(r3.has_update);
    assert(r3.sha256 == sha_b);

    // Invalid URL or empty sha256 -> rejected.
    assert(!EvaluateOtaAssetsUpdate("", sha_a, "").has_update);
    assert(!EvaluateOtaAssetsUpdate("file:///tmp/assets.bin", sha_a, "").has_update);
    assert(!EvaluateOtaAssetsUpdate("https://example.com/p/assets.bin", "", "").has_update);
}

#ifdef USE_REAL_CJSON
static void TestParseOtaAssetsJson() {
    const char* json_new =
        R"({"firmware":{"version":"2.5.0"},"assets":{"url":"https://ota.example.com/s/assets.bin","sha256":"AABBCC"}})";
    cJSON* root = cJSON_Parse(json_new);
    assert(root != nullptr);
    auto r = ParseOtaAssetsResponse(root, "112233");
    assert(r.has_update);
    assert(r.url == "https://ota.example.com/s/assets.bin");
    assert(r.sha256 == "aabbcc");

    auto same = ParseOtaAssetsResponse(root, "aabbcc");
    assert(!same.has_update);
    cJSON_Delete(root);

    cJSON* no_assets = cJSON_Parse(R"({"firmware":{"version":"2.5.0"}})");
    assert(no_assets != nullptr);
    assert(!ParseOtaAssetsResponse(no_assets, "").has_update);
    cJSON_Delete(no_assets);

    cJSON* bad_assets = cJSON_Parse(R"({"assets":{"url":"ftp://bad","sha256":"aabbcc"}})");
    assert(bad_assets != nullptr);
    assert(!ParseOtaAssetsResponse(bad_assets, "").has_update);
    cJSON_Delete(bad_assets);
}
#else
static void TestParseOtaAssetsJson() {
    cJSON url_node{nullptr, nullptr, 2, const_cast<char*>("https://ota.example.com/s/assets.bin"),
                   const_cast<char*>("url")};
    cJSON sha_node{&url_node, nullptr, 2, const_cast<char*>("AABBCC"),
                   const_cast<char*>("sha256")};
    cJSON assets_obj{nullptr, &sha_node, 1, nullptr, const_cast<char*>("assets")};
    cJSON root_obj{nullptr, &assets_obj, 1, nullptr, nullptr};

    auto r = ParseOtaAssetsResponse(&root_obj, "112233");
    assert(r.has_update);
    assert(r.url == "https://ota.example.com/s/assets.bin");
    assert(r.sha256 == "aabbcc");
    assert(!ParseOtaAssetsResponse(&root_obj, "aabbcc").has_update);
    assert(!ParseOtaAssetsResponse(nullptr, "").has_update);
}
#endif

static void TestSelfHealAntiLoopAndNvsKeys() {
    assert(std::string_view(kAssetsNvsNamespace).size() <= 15);
    assert(std::string_view(kAssetsNvsDownloadUrlKey).size() <= 15);
    assert(std::string_view(kAssetsNvsPendingSha256Key).size() <= 15);
    assert(std::string_view(kAssetsNvsOtaSha256Key).size() <= 15);

    // Corrupt partition (partition_valid == false) must report empty local SHA-256
    // so the OTA server re-delivers assets even when NVS holds a previous ota_sha256.
    assert(EffectiveLocalAssetsSha256(false, "85e7bb02") == "");
    assert(EffectiveLocalAssetsSha256(true, "85e7bb02") == "85e7bb02");

    // Self-heal when has_partition==true even if partition_valid==false.
    assert(ShouldQueueOtaAssetsUpdate(true, true, false));
    // Anti-reboot-loop: if download already failed on this boot, do not re-queue.
    assert(!ShouldQueueOtaAssetsUpdate(true, true, true));
    // No assets partition or no update -> never queue.
    assert(!ShouldQueueOtaAssetsUpdate(false, true, false));
    assert(!ShouldQueueOtaAssetsUpdate(true, false, false));
}

int main() {
    TestUrlRedaction();
    TestEvaluateOtaAssetsUpdate();
    TestParseOtaAssetsJson();
    TestSelfHealAntiLoopAndNvsKeys();
    std::printf("OtaAssetsPolicy host tests passed!\n");
    return 0;
}
"""



SOFTWARE_AEC_REF_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>
#include <vector>

#include "software_aec_ref.h"

static void TestIdleZeroFillAndNoReplay() {
    SoftwareAecRef ref(/*capacity=*/4800, /*startup_delay=*/480, /*idle_rearm=*/2400);
    assert(ref.IsIdle());
    assert(ref.BufferedSamples() == 0);

    std::vector<int16_t> out(240, 1234);
    ref.PopReference(out.data(), out.size());
    for (int16_t s : out) {
        assert(s == 0);
    }
    assert(ref.IsIdle());
}

static void TestStartupDelayAlignmentAndMidStreamJitter() {
    // 24 kHz: capacity 4800 (200ms), startup delay 480 (20ms), idle rearm 2400 (100ms).
    SoftwareAecRef ref(4800, 480, 2400);

    std::vector<int16_t> frame1(240);
    for (size_t i = 0; i < frame1.size(); ++i) {
        frame1[i] = static_cast<int16_t>(100 + i);
    }
    ref.PushPlayback(frame1.data(), frame1.size());
    assert(!ref.IsIdle());
    assert(ref.BufferedSamples() == 480 + 240);

    // First 480 popped samples must be startup alignment zeros.
    std::vector<int16_t> out(480, 777);
    ref.PopReference(out.data(), out.size());
    for (int16_t s : out) {
        assert(s == 0);
    }

    // Next 240 samples must match frame1 identically.
    std::vector<int16_t> out2(240, 0);
    ref.PopReference(out2.data(), out2.size());
    for (size_t i = 0; i < 240; ++i) {
        assert(out2[i] == static_cast<int16_t>(100 + i));
    }
    assert(ref.BufferedSamples() == 0);

    // Brief mid-stream jitter underrun (240 samples = 10ms < 100ms): outputs zeros,
    // NEVER replays frame1, and does NOT re-arm startup delay (prevents phase shift).
    std::vector<int16_t> jitter(240, 999);
    ref.PopReference(jitter.data(), jitter.size());
    for (int16_t s : jitter) {
        assert(s == 0);
    }
    assert(!ref.IsIdle());

    // Next frame arrives immediately after brief jitter -> NO extra 480-sample delay inserted!
    std::vector<int16_t> frame2(10, 555);
    ref.PushPlayback(frame2.data(), frame2.size());
    assert(ref.BufferedSamples() == 10);
    std::vector<int16_t> out3(10, 0);
    ref.PopReference(out3.data(), out3.size());
    for (int16_t s : out3) {
        assert(s == 555);
    }

    // Prolonged silence (>= 2400 samples = 100ms) re-arms idle startup delay cleanly.
    std::vector<int16_t> silence(2400, 1);
    ref.PopReference(silence.data(), silence.size());
    for (int16_t s : silence) {
        assert(s == 0);
    }
    assert(ref.IsIdle());

    ref.PushPlayback(frame2.data(), frame2.size());
    assert(ref.BufferedSamples() == 480 + 10);
}

static void TestOverflowDropsOldestAndResetClears() {
    SoftwareAecRef ref(/*capacity=*/100, /*startup_delay=*/10, /*idle_rearm=*/50);
    std::vector<int16_t> big(120);
    for (int i = 0; i < 120; ++i) {
        big[i] = static_cast<int16_t>(i + 1);
    }
    ref.PushPlayback(big.data(), big.size());
    // Capacity is 100 -> oldest 20 samples dropped, keeping [21..120].
    assert(ref.BufferedSamples() == 100);
    std::vector<int16_t> out(100, 0);
    ref.PopReference(out.data(), out.size());
    for (int i = 0; i < 100; ++i) {
        assert(out[i] == static_cast<int16_t>(i + 21));
    }

    // Push incremental overflow across wrap-around.
    std::vector<int16_t> a(60, 11);
    std::vector<int16_t> b(70, 22);
    ref.PushPlayback(a.data(), a.size());
    ref.PushPlayback(b.data(), b.size());
    assert(ref.BufferedSamples() == 100);
    ref.PopReference(out.data(), out.size());
    for (int i = 0; i < 30; ++i) assert(out[i] == 11);
    for (int i = 30; i < 100; ++i) assert(out[i] == 22);

    // Reset clears buffer and re-arms startup delay.
    ref.PushPlayback(a.data(), a.size());
    assert(ref.BufferedSamples() > 0);
    ref.Reset();
    assert(ref.BufferedSamples() == 0);
    assert(ref.IsIdle());
    ref.PopReference(out.data(), 20);
    for (int i = 0; i < 20; ++i) assert(out[i] == 0);
}

static void TestInterleaveMicAndRef() {
    const int16_t mic[4] = {10, 20, -30, 40};
    const int16_t ref[4] = {100, -200, 300, -400};
    int16_t mr[8] = {};
    SoftwareAecRef::InterleaveMicAndRef(mic, ref, mr, 4);
    assert(mr[0] == 10 && mr[1] == 100);
    assert(mr[2] == 20 && mr[3] == -200);
    assert(mr[4] == -30 && mr[5] == 300);
    assert(mr[6] == 40 && mr[7] == -400);
}

static void TestZeroStartupDelayCausalAndBurstStats() {
    // 24 kHz: 320 ms capacity (7680 samples), 0 ms startup delay (strictly causal),
    // 100 ms idle rearm (2400 samples).
    SoftwareAecRef ref(7680, 0, 2400);
    assert(ref.startup_delay_samples() == 0);
    auto st0 = ref.GetStats();
    assert(st0.is_idle && st0.overflow_count == 0 && st0.underrun_count == 0);

    // Back-to-back 60 ms TTS burst (2 x 1440 = 2880 samples) fits with zero leading delay
    // and zero overflows.
    std::vector<int16_t> burst(1440);
    for (size_t i = 0; i < burst.size(); ++i) {
        burst[i] = static_cast<int16_t>(1000 + (i % 500));
    }
    ref.PushPlayback(burst.data(), burst.size());
    ref.PushPlayback(burst.data(), burst.size());
    assert(ref.BufferedSamples() == 2880);
    auto st1 = ref.GetStats();
    assert(!st1.is_idle && st1.overflow_count == 0 && st1.underrun_count == 0);

    // First popped sample must immediately be sample[0] of burst (no leading silence!).
    std::vector<int16_t> out(240, 0);
    ref.PopReference(out.data(), out.size());
    assert(out[0] == 1000 && out[1] == 1001 && out[239] == 1239);

    // Drain remaining and trigger one active-stream underrun -> underrun_count increments once.
    std::vector<int16_t> drain(2640, 0);
    ref.PopReference(drain.data(), drain.size());
    assert(ref.BufferedSamples() == 0);
    ref.PopReference(out.data(), out.size());
    for (int16_t s : out) assert(s == 0);
    assert(ref.GetStats().underrun_count == 1);

    // Live delay update re-arms and updates startup_delay_samples.
    ref.SetStartupDelaySamples(240);
    assert(ref.startup_delay_samples() == 240);
    assert(ref.IsIdle());
    assert(ref.BufferedSamples() == 0);
    ref.PushPlayback(out.data(), 10);
    assert(ref.BufferedSamples() == 250);
}

int main() {
    TestIdleZeroFillAndNoReplay();
    TestStartupDelayAlignmentAndMidStreamJitter();
    TestOverflowDropsOldestAndResetClears();
    TestInterleaveMicAndRef();
    TestZeroStartupDelayCausalAndBurstStats();
    {
        // 24 kHz: 70 ms high-water (1680 samples), 0 ms delay, 100 ms rearm, 160 ms backing (3840).
        SoftwareAecRef paced(1680, 0, 2400, 3840);
        assert(paced.capacity() == 1680);
        assert(paced.backing_capacity() == 3840);
        std::vector<int16_t> chunk(240);
        // Fill 60 ms initial TX DMA (6 x 10 ms)
        for (int f = 0; f < 6; ++f) {
            std::fill(chunk.begin(), chunk.end(), static_cast<int16_t>(f + 1));
            paced.PushPlayback(chunk.data(), chunk.size());
        }
        assert(paced.BufferedSamples() == 1440);
        assert(paced.GetStats().overflow_count == 0);
        // Steady-state 10 ms push/pop loop (50 frames = 500 ms): ZERO overflows, ZERO underruns!
        std::vector<int16_t> out(240, 0);
        for (int f = 6; f < 56; ++f) {
            std::fill(chunk.begin(), chunk.end(), static_cast<int16_t>(f + 1));
            paced.PushPlayback(chunk.data(), chunk.size());
            assert(paced.BufferedSamples() == 1680);
            paced.PopReference(out.data(), out.size());
            assert(out[0] == static_cast<int16_t>(f - 5));
        }
        assert(paced.GetStats().overflow_count == 0);
        assert(paced.GetStats().underrun_count == 0);

        // Simulate 200 ms AudioInputTask stall: backlog is strictly capped at 70 ms (newest 7 frames)!
        for (int f = 56; f < 76; ++f) {
            std::fill(chunk.begin(), chunk.end(), static_cast<int16_t>(f + 1));
            paced.PushPlayback(chunk.data(), chunk.size());
        }
        assert(paced.BufferedSamples() == 1680);
        assert(paced.GetStats().overflow_count > 0);
        paced.PopReference(out.data(), out.size());
        // Newest 7 frames are 70..76 -> oldest retained frame is 70 (value 70).
        assert(out[0] == 70);

        // Runtime delay increase (+20 ms = 480 samples) expands high-water to 90 ms (2160) without realloc.
        paced.SetStartupDelaySamples(480);
        assert(paced.capacity() == 2160);
        assert(paced.backing_capacity() == 3840);
    }
    std::printf("SoftwareAecRef host tests passed!\n");
    return 0;
}
"""



WAKE_THRESHOLD_POLICY_TEST_DRIVER = r"""
#include <cassert>
#include <cmath>
#include <cstdio>

#include "wake_threshold_policy.h"

int main() {
    // Auto dual-threshold: factory default idle (0.0) + 0.52 playback with 500 ms hold.
    WakeThresholdPolicy policy(/*config_idle=*/0.0f, /*config_playback=*/0.52f);

    // 1. Quiet startup stays on factory default with no redundant emit.
    auto d0 = policy.Update(false, 0);
    assert(!d0.changed && d0.use_default && !d0.playback_mode);

    // 2. Playback starts -> immediately drops to 0.52.
    auto d1 = policy.Update(true, 100);
    assert(d1.changed && !d1.use_default && d1.playback_mode);
    assert(std::fabs(d1.threshold - 0.52f) < 0.001f);

    // 3. Steady playback -> no chatter.
    auto d2 = policy.Update(true, 132);
    assert(!d2.changed && d2.playback_mode);

    // 4. Playback stops -> holds 0.52 for 499 ms, restores factory default at 500 ms.
    auto d3 = policy.Update(false, 631);  // 499 ms after 132
    assert(!d3.changed && d3.playback_mode);
    auto d4 = policy.Update(false, 632);  // 500 ms after 132
    assert(d4.changed && d4.use_default && !d4.playback_mode);

    // 5. Brief gap (< 500 ms) re-triggers playback without chatter.
    auto d5 = policy.Update(true, 1000);
    assert(d5.changed && std::fabs(d5.threshold - 0.52f) < 0.001f);
    assert(!policy.Update(false, 1300).changed);  // 300 ms gap
    assert(!policy.Update(true, 1350).changed);   // resumed -> hold resets!
    assert(!policy.Update(false, 1849).changed);  // 499 ms after 1350 -> still playback
    auto d6 = policy.Update(false, 1850);         // 500 ms after 1350 -> restored
    assert(d6.changed && d6.use_default);

    // 6. User override 0.58 -> idle=0.58, playback=min(0.58, 0.52)=0.52.
    policy.SetUserOverride(0.58f);
    auto d7 = policy.Update(false, 2000);
    assert(d7.changed && !d7.use_default && std::fabs(d7.threshold - 0.58f) < 0.001f);
    auto d8 = policy.Update(true, 2050);
    assert(d8.changed && std::fabs(d8.threshold - 0.52f) < 0.001f);

    // 7. User override 0.48 -> both idle and playback clamp to 0.48.
    policy.SetUserOverride(0.48f);
    auto d9 = policy.Update(true, 2100);
    assert(d9.changed && std::fabs(d9.threshold - 0.48f) < 0.001f);
    assert(!policy.Update(false, 2700).changed);  // idle is also 0.48, no redundant call!

    // 8. Reset user override (0.0) -> restores factory default when idle.
    policy.SetUserOverride(0.0f);
    auto d10 = policy.Update(false, 2800);
    assert(d10.changed && d10.use_default);

    // 9. Global override atomic storage & HasActiveReferenceSignal ("[M, R]" R channel check)
    WakeThresholdPolicy::SetGlobalOverride(0.55f);
    assert(std::fabs(WakeThresholdPolicy::GetGlobalOverride() - 0.55f) < 0.001f);
    WakeThresholdPolicy::SetGlobalOverride(0.0f);
    assert(WakeThresholdPolicy::GetGlobalOverride() == 0.0f);

    const int16_t silent_ref[8] = {5000, 0, -4000, 50, 3000, -100, 2000, 128};
    assert(!WakeThresholdPolicy::HasActiveReferenceSignal(silent_ref, 8, 2));
    const int16_t active_ref[8] = {0, 0, 0, 0, 0, -250, 0, 0};
    assert(WakeThresholdPolicy::HasActiveReferenceSignal(active_ref, 8, 2));
    assert(!WakeThresholdPolicy::HasActiveReferenceSignal(active_ref, 8, 1));

    std::printf("WakeThresholdPolicy host tests passed!\n");
    return 0;
}
"""


class CoreS3ChildListeningTests(unittest.TestCase):
    def test_touch_guard_state_machine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "test_touch_guard.cc"
            exe = Path(tmpdir) / "test_touch_guard"
            src.write_text(TOUCH_GUARD_TEST_DRIVER, encoding="utf-8")

            compile_res = subprocess.run(
                [
                    "g++",
                    "-std=c++23",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{CORES3_DIR}",
                    str(src),
                    "-o",
                    str(exe),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                compile_res.returncode,
                0,
                f"g++ failed:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}",
            )

            run_res = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(
                run_res.returncode,
                0,
                f"test binary failed:\nstdout:\n{run_res.stdout}\nstderr:\n{run_res.stderr}",
            )
            self.assertIn("CoreS3TouchGuard host tests passed!", run_res.stdout)

    def test_software_aec_ref(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "test_software_aec_ref.cc"
            exe = Path(tmpdir) / "test_software_aec_ref"
            src.write_text(SOFTWARE_AEC_REF_TEST_DRIVER, encoding="utf-8")

            compile_res = subprocess.run(
                [
                    "g++",
                    "-std=c++23",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{CORES3_DIR}",
                    str(src),
                    "-o",
                    str(exe),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                compile_res.returncode,
                0,
                f"g++ failed:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}",
            )

            run_res = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(
                run_res.returncode,
                0,
                f"test binary failed:\nstdout:\n{run_res.stdout}\nstderr:\n{run_res.stderr}",
            )
            self.assertIn("SoftwareAecRef host tests passed!", run_res.stdout)

    def test_wake_threshold_policy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "test_wake_threshold_policy.cc"
            exe = Path(tmpdir) / "test_wake_threshold_policy"
            src.write_text(WAKE_THRESHOLD_POLICY_TEST_DRIVER, encoding="utf-8")

            compile_res = subprocess.run(
                [
                    "g++",
                    "-std=c++23",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{MAIN_DIR / 'audio' / 'engines'}",
                    str(src),
                    "-o",
                    str(exe),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                compile_res.returncode,
                0,
                f"g++ failed:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}",
            )

            run_res = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(
                run_res.returncode,
                0,
                f"test binary failed:\nstdout:\n{run_res.stdout}\nstderr:\n{run_res.stderr}",
            )
            self.assertIn("WakeThresholdPolicy host tests passed!", run_res.stdout)

    def test_ota_assets_policy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src = tmp / "test_ota_assets_policy.cc"
            exe = tmp / "test_ota_assets_policy"
            src.write_text(OTA_ASSETS_TEST_DRIVER, encoding="utf-8")

            cmd = [
                "g++",
                "-std=c++23",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{MAIN_DIR}",
            ]
            if (MANAGED_CJSON / "cJSON.c").exists():
                cmd += [
                    "-DUSE_REAL_CJSON",
                    f"-I{MANAGED_CJSON}",
                    str(src),
                    str(MANAGED_CJSON / "cJSON.c"),
                    "-o",
                    str(exe),
                ]
            else:
                (tmp / "cJSON.h").write_text(MINI_CJSON_HEADER, encoding="utf-8")
                cmd += [f"-I{tmp}", str(src), "-o", str(exe)]

            compile_res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(
                compile_res.returncode,
                0,
                f"g++ failed:\nstdout:\n{compile_res.stdout}\nstderr:\n{compile_res.stderr}",
            )

            run_res = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(
                run_res.returncode,
                0,
                f"test binary failed:\nstdout:\n{run_res.stdout}\nstderr:\n{run_res.stderr}",
            )
            self.assertIn("OtaAssetsPolicy host tests passed!", run_res.stdout)

    def test_kconfig_and_cores3_hardware_invariants(self):
        kconfig = (MAIN_DIR / "Kconfig.projbuild").read_text(encoding="utf-8")
        for symbol in (
            "config AFE_ENABLE_WEBRTC_NS",
            "config AFE_ENABLE_AGC",
            "config AFE_AGC_TARGET_LEVEL_DBFS",
            "config AFE_WAKENET_THRESHOLD_PERCENT",
            "config CORES3_CHILD_LISTENING_MODE",
            "config CORES3_TOUCH_CHAT_SHORT_TAP",
            "config CORES3_TOUCH_CHAT_LONG_PRESS",
            "config CORES3_TOUCH_CHAT_DISABLED",
            "config CORES3_TOUCH_LONG_PRESS_MS",
            "config AFE_AEC_MODE_SR_LOW_COST",
            "config AFE_AEC_MODE_FD_LOW_COST",
            "config AFE_AEC_FILTER_LENGTH",
            "config AFE_AEC_NLP_LEVEL",
            "config CORES3_SOFTWARE_AEC",
            "config CORES3_SOFTWARE_AEC_REF_DELAY_MS",
            "config CORES3_INPUT_GAIN_DB",
        ):
            self.assertIn(symbol, kconfig)
        # Dead DET_MODE_95 option must not exist (ESP-SR 2.4.6 overwrites it on 1-mic).
        self.assertNotIn("AFE_WAKENET_AGGRESSIVE_MODE", kconfig)

        # CoreS3 lacks a hardware speaker-to-ADC reference channel and must never
        # be added to CONFIG_USE_DEVICE_AEC's supported board list.
        aec_block = re.search(
            r"config USE_DEVICE_AEC\b.*?(?=\nconfig |\nendmenu)",
            kconfig,
            re.DOTALL,
        )
        self.assertIsNotNone(aec_block)
        self.assertNotIn("BOARD_TYPE_M5STACK_CORE_S3", aec_block.group(0))

        cores3_cfg = (CORES3_DIR / "config.h").read_text(encoding="utf-8")
        self.assertIn("#if CONFIG_CORES3_SOFTWARE_AEC", cores3_cfg)
        self.assertRegex(cores3_cfg, r"#define\s+AUDIO_INPUT_REFERENCE\s+true\b")
        self.assertRegex(cores3_cfg, r"#define\s+AUDIO_INPUT_REFERENCE\s+false\b")

        codec_cc = (CORES3_DIR / "cores3_audio_codec.cc").read_text(encoding="utf-8")
        # Software AEC must keep ES7210 strictly on MIC1 (never enable MIC2 channel_mask bit 1).
        self.assertIn("#if !CONFIG_CORES3_SOFTWARE_AEC", codec_cc)
        self.assertIn("aec_ref_.PushPlayback(", codec_cc)
        self.assertIn("aec_ref_.PopReference(", codec_cc)
        self.assertIn("SoftwareAecRef::InterleaveMicAndRef(", codec_cc)
        self.assertIn("aec_ref_.Reset()", codec_cc)
        self.assertIn("kSoftwareAecBaseMaxBufferMs = 70", codec_cc)
        self.assertIn("AUDIO_CODEC_DMA_FRAME_NUM", codec_cc)
        self.assertRegex(
            kconfig,
            r"config CORES3_SOFTWARE_AEC_REF_DELAY_MS[\s\S]*?default 0\b",
        )
        self.assertRegex(
            kconfig,
            r"config CORES3_INPUT_GAIN_DB[\s\S]*?default 30 if CORES3_SOFTWARE_AEC\b",
        )

        afe_cc = (ROOT / "main/audio/engines/afe_audio_engine.cc").read_text(encoding="utf-8")
        self.assertIn("AFE_TYPE_SR", afe_cc)
        self.assertIn("AEC_MODE_SR_LOW_COST", afe_cc)
        self.assertIn("SR_LOW_COST(NLP_OFF)", afe_cc)
        self.assertIn("WakeThresholdPolicy::HasActiveReferenceSignal(", afe_cc)
        self.assertIn("WakeThresholdPolicy::GetGlobalOverride()", afe_cc)

        board_cc = (CORES3_DIR / "m5stack_core_s3.cc").read_text(encoding="utf-8")
        self.assertIn("self.audio_input.set_aec_delay", board_cc)
        self.assertIn("self.audio_input.set_wake_threshold", board_cc)
        self.assertIn("config AFE_WAKENET_PLAYBACK_THRESHOLD_PERCENT", kconfig)
        self.assertRegex(
            kconfig,
            r"config AFE_WAKENET_PLAYBACK_THRESHOLD_PERCENT[\s\S]*?default 52\b",
        )

        afe_src = (MAIN_DIR / "audio" / "engines" / "afe_audio_engine.cc").read_text(
            encoding="utf-8"
        )
        self.assertIn("afe_config->aec_init = codec_->input_reference();", afe_src)
        self.assertIn("CONFIG_AFE_ENABLE_WEBRTC_NS", afe_src)
        self.assertIn("CONFIG_AFE_ENABLE_AGC", afe_src)
        self.assertIn("CONFIG_AFE_WAKENET_THRESHOLD_PERCENT", afe_src)
        self.assertIn("set_wakenet_threshold", afe_src)
        self.assertNotIn("DET_MODE_95", afe_src)

        ota_src = (MAIN_DIR / "ota.cc").read_text(encoding="utf-8")
        self.assertIn("X-Assets-Sha256", ota_src)
        self.assertIn("ParseOtaAssetsResponse", ota_src)
        self.assertIn("RedactUrlForLog", ota_src)

        assets_src = (MAIN_DIR / "assets.cc").read_text(encoding="utf-8")
        self.assertIn("RedactUrlForLog", assets_src)

        # Two-phase wireless assets OTA & corrupt-partition self-heal invariants:
        # UpgradeAssets must NEVER call assets.Download() after assets.Apply().
        app_src = (MAIN_DIR / "application.cc").read_text(encoding="utf-8")
        upgrade_assets_fn = re.search(
            r"bool Application::UpgradeAssets\(.*?\n\}\n",
            app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(upgrade_assets_fn)
        upgrade_code_only = re.sub(r"//.*", "", upgrade_assets_fn.group(0))
        self.assertNotIn("assets.Download(", upgrade_code_only)
        self.assertIn("kAssetsNvsDownloadUrlKey", upgrade_assets_fn.group(0))
        self.assertIn("kAssetsNvsPendingSha256Key", upgrade_assets_fn.group(0))
        self.assertIn("Reboot()", upgrade_assets_fn.group(0))

        check_assets_fn = re.search(
            r"void Application::CheckAssetsVersion\(.*?\n\}\n",
            app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(check_assets_fn)
        self.assertIn("!assets.has_partition()", check_assets_fn.group(0))
        self.assertIn("if (assets.partition_valid())", check_assets_fn.group(0))
        self.assertIn("EraseKey(kAssetsNvsDownloadUrlKey)", check_assets_fn.group(0))
        self.assertIn("EraseKey(kAssetsNvsPendingSha256Key)", check_assets_fn.group(0))
        self.assertIn("assets_download_failed_this_boot_ = true", check_assets_fn.group(0))

        assets_h = (MAIN_DIR / "assets.h").read_text(encoding="utf-8")
        self.assertIn("bool has_partition() const", assets_h)
        self.assertIn("http->SetTimeout(30000)", assets_src)

        settings_cc = (MAIN_DIR / "settings.cc").read_text(encoding="utf-8")
        erase_fn = re.search(r"void Settings::EraseKey\(.*?\n\}\n", settings_cc, re.DOTALL)
        self.assertIsNotNone(erase_fn)
        self.assertIn("dirty_ = true;", erase_fn.group(0))

    def test_ptt_edge_guard_board_and_application_invariants(self):
        kconfig = (MAIN_DIR / "Kconfig.projbuild").read_text(encoding="utf-8")
        self.assertIn("config CORES3_TOUCH_CHAT_MUSIC_INTERRUPT_ONLY", kconfig)
        self.assertIn("default CORES3_TOUCH_CHAT_MUSIC_INTERRUPT_ONLY", kconfig)
        self.assertIn("config CORES3_TOUCH_CHAT_PUSH_TO_TALK", kconfig)
        self.assertIn("config CORES3_DEFAULT_AMBIENT_WAKE", kconfig)
        self.assertRegex(
            kconfig,
            r"config CORES3_DEFAULT_AMBIENT_WAKE[\s\S]*?default y\b",
        )

        board_cc = (CORES3_DIR / "m5stack_core_s3.cc").read_text(encoding="utf-8")
        self.assertIn(
            "touch_guard_.Update(touch_point.num, touch_point.x, touch_point.y, now_ms,",
            board_cc,
        )
        for token in (
            "TouchAction::kInterruptMusic",
            "app.IsBilibiliPlaying()",
            "app.InterruptMusicPlayback()",
            "music_interrupt_only",
            "TouchAction::kPttStart",
            "TouchAction::kPttCommit",
            "TouchAction::kPttCancel",
            "app.StartListening()",
            "app.StopListening()",
            "app.CancelListening()",
            "ShouldNotifyPttHint(now_ms)",
            "按住中心说话，松开发送",
            '"edge_margin_x"',
            '"edge_margin_y"',
            '"press_debounce_ms"',
            '"min_commit_ms"',
            '"max_hold_ms"',
            '"screen_width"',
            '"screen_height"',
            'GetInt("edge_margin_x", -1)',
            'GetInt("edge_margin_y", -1)',
            "IsValidCoreS3EdgeMarginX",
            "IsValidCoreS3EdgeMarginY",
            "margin_x_prop.is_explicitly_set()",
            "margin_y_prop.is_explicitly_set()",
            "kCoreS3DefaultEdgeMarginX",
            "kCoreS3DefaultEdgeMarginY",
            "default 20",
            "default 18",
            "kCoreS3TouchConfigVersionKey",
            "kCoreS3TouchConfigVersion",
            "ResolveCoreS3TouchConfig",
            "ResolveCoreS3IdleExternalChannelGraceMs",
            "SetIdleExternalChannelGraceMs",
            "should_sync_default_ambient_wake",
            '"config_version"',
        ):
            self.assertIn(token, board_cc, f"Missing expected touch token in m5stack_core_s3.cc: {token}")

        app_h = (MAIN_DIR / "application.h").read_text(encoding="utf-8")
        for token in (
            "MAIN_EVENT_CANCEL_LISTENING",
            "void CancelListening();",
            "void HandleCancelListeningEvent();",
            "bool IsBilibiliPlaying() const;",
            "void InterruptMusicPlayback();",
            "manual_listen_hold_active_",
            "pending_manual_listening_",
            "audio_channel_generation_",
        ):
            self.assertIn(token, app_h)

        app_cc = (MAIN_DIR / "application.cc").read_text(encoding="utf-8")
        interrupt_fn = re.search(
            r"void Application::InterruptMusicPlayback\(\).*?\n\}\n",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(interrupt_fn, "Application::InterruptMusicPlayback not found")
        interrupt_body = interrupt_fn.group(0)
        self.assertIn("GetDeviceState() != kDeviceStateIdle", interrupt_body)
        self.assertIn("bilibili_playback_.IsPlaying()", interrupt_body)
        self.assertIn("StopBilibiliPlayback()", interrupt_body)
        self.assertIn("已停止播放", interrupt_body)
        self.assertNotIn("AbortSpeaking", interrupt_body)
        start_fn = re.search(
            r"void Application::HandleStartListeningEvent\(\).*?\n\}\n",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(start_fn)
        start_body = start_fn.group(0)
        for token in (
            "StopBilibiliPlayback()",
            "AbortAmbientForPreemption()",
            "AbortSpeaking(kAbortReasonWakeWordDetected)",
            "SetListeningMode(kListeningModeManualStop)",
            "audio_service_.ResetDecoder()",
            "state == kDeviceStateListening",
            "state == kDeviceStateConnecting",
            "Lang::Strings::PTT_CONNECTING",
            "Lang::Strings::PTT_LISTENING",
            "audio_channel_generation_.fetch_add(1",
        ):
            self.assertIn(token, start_body, f"Missing token in HandleStartListeningEvent: {token}")

        stop_fn = re.search(
            r"void Application::HandleStopListeningEvent\(\).*?\n\}\n",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(stop_fn)
        stop_body = stop_fn.group(0)
        self.assertIn("state == kDeviceStateConnecting", stop_body)
        self.assertIn("PopPacketFromSendQueue()", stop_body)
        self.assertIn("protocol_->SendStopListening()", stop_body)
        self.assertNotIn("CloseAudioChannel(", stop_body)

        cancel_fn = re.search(
            r"void Application::HandleCancelListeningEvent\(\).*?\n\}\n",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(cancel_fn)
        cancel_body = cancel_fn.group(0)
        self.assertIn("audio_service_.ClearSendQueue()", cancel_body)
        self.assertIn("protocol_->SendAbortSpeaking(kAbortReasonNone)", cancel_body)
        self.assertNotIn("SendStopListening", cancel_body)

        zh_lang = (MAIN_DIR / "assets/locales/zh-CN/language.json").read_text(encoding="utf-8")
        en_lang = (MAIN_DIR / "assets/locales/en-US/language.json").read_text(encoding="utf-8")
        self.assertIn('"PTT_CONNECTING": "正在连接，请按住…"', zh_lang)
        self.assertIn('"PTT_CONNECTING":', en_lang)
        self.assertIn('"PTT_LISTENING": "按住说话中… 松开发送"', zh_lang)
        self.assertIn('"PTT_LISTENING":', en_lang)


if __name__ == "__main__":
    unittest.main()
