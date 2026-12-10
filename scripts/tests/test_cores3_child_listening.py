import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CORES3_DIR = ROOT / "main" / "boards" / "m5stack" / "core-s3"


TOUCH_GUARD_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>

#include "touch_guard.h"

static void TestModeParsingAndClamping() {
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kShortTap)) == "short_tap");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kLongPress)) == "long_press");
    assert(std::string_view(TouchChatModeToString(TouchChatMode::kDisabled)) == "disabled");

    assert(ParseTouchChatMode("short_tap") == TouchChatMode::kShortTap);
    assert(ParseTouchChatMode("long_press") == TouchChatMode::kLongPress);
    assert(ParseTouchChatMode("disabled") == TouchChatMode::kDisabled);
    assert(!ParseTouchChatMode("").has_value());
    assert(!ParseTouchChatMode("tap").has_value());
    assert(!ParseTouchChatMode("LONG_PRESS").has_value());

    assert(ClampCoreS3LongPressMs(100) == kCoreS3MinLongPressMs);
    assert(ClampCoreS3LongPressMs(500) == 500);
    assert(ClampCoreS3LongPressMs(1500) == 1500);
    assert(ClampCoreS3LongPressMs(5000) == 5000);
    assert(ClampCoreS3LongPressMs(9999) == kCoreS3MaxLongPressMs);
}

static void TestLongPressAntiAccidentalTouch() {
    CoreS3TouchGuard guard(TouchChatMode::kLongPress, 1500);
    assert(guard.GetMode() == TouchChatMode::kLongPress);
    assert(guard.GetLongPressMs() == 1500);

    // Idle release without press does nothing.
    assert(guard.Update(0, 0, false) == TouchAction::kNone);

    // Child short tap (200 ms) must be ignored during normal operation.
    assert(guard.Update(1, 1000, false) == TouchAction::kNone);
    assert(guard.Update(1, 1100, false) == TouchAction::kNone);
    assert(guard.Update(0, 1200, false) == TouchAction::kNone);

    // Child medium press (1480 ms < 1500 ms) must be ignored.
    assert(guard.Update(1, 2000, false) == TouchAction::kNone);
    assert(guard.Update(1, 3480, false) == TouchAction::kNone);
    assert(guard.Update(0, 3499, false) == TouchAction::kNone);

    // Deliberate single-finger continuous hold >= 1500 ms fires once and latches.
    assert(guard.Update(1, 5000, false) == TouchAction::kNone);
    assert(guard.Update(1, 6480, false) == TouchAction::kNone);
    assert(guard.Update(1, 6500, false) == TouchAction::kToggleChat);
    // Holding longer must not fire a second time.
    assert(guard.Update(1, 7000, false) == TouchAction::kNone);
    assert(guard.Update(1, 9000, false) == TouchAction::kNone);
    assert(guard.Update(0, 9100, false) == TouchAction::kNone);

    // Next fresh long press after release fires cleanly again.
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(guard.Update(1, 11500, false) == TouchAction::kToggleChat);
    assert(guard.Update(0, 11600, false) == TouchAction::kNone);
}

static void TestMultiTouchPalmRejection() {
    CoreS3TouchGuard guard(TouchChatMode::kLongPress, 1500);

    // Child grabs screen with 2 fingers from the start.
    assert(guard.Update(2, 1000, false) == TouchAction::kNone);
    assert(guard.Update(2, 3000, false) == TouchAction::kNone);
    assert(guard.Update(1, 3500, false) == TouchAction::kNone);
    assert(guard.Update(0, 3600, false) == TouchAction::kNone);

    // Starts with 1 finger, adds second finger mid-hold -> invalidated for whole cycle.
    assert(guard.Update(1, 5000, false) == TouchAction::kNone);
    assert(guard.Update(1, 5800, false) == TouchAction::kNone);
    assert(guard.Update(2, 5900, false) == TouchAction::kNone);
    assert(guard.Update(1, 6100, false) == TouchAction::kNone);
    assert(guard.Update(1, 8000, false) == TouchAction::kNone);
    assert(guard.Update(0, 8100, false) == TouchAction::kNone);

    // Subsequent clean single-finger long press works again.
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(guard.Update(1, 11500, false) == TouchAction::kToggleChat);
    assert(guard.Update(0, 11600, false) == TouchAction::kNone);
}

static void TestBootWifiProvisioningAlwaysPreserved() {
    for (TouchChatMode mode :
         {TouchChatMode::kShortTap, TouchChatMode::kLongPress, TouchChatMode::kDisabled}) {
        CoreS3TouchGuard guard(mode, 1500);

        // Short tap (< 500 ms) during kDeviceStateStarting enters Wi-Fi config.
        assert(guard.Update(1, 100, true) == TouchAction::kNone);
        assert(guard.Update(0, 350, true) == TouchAction::kEnterWifiConfig);

        // Long press during kDeviceStateStarting must NOT toggle chat or enter config.
        assert(guard.Update(1, 1000, true) == TouchAction::kNone);
        assert(guard.Update(1, 3000, true) == TouchAction::kNone);
        assert(guard.Update(0, 3100, true) == TouchAction::kNone);

        // Touch that began in Starting state and released after leaving Starting must not
        // spuriously toggle chat.
        assert(guard.Update(1, 4000, true) == TouchAction::kNone);
        assert(guard.Update(0, 4150, false) == TouchAction::kNone);
    }
}

static void TestDisabledAndShortTapAndRuntimeSwitch() {
    CoreS3TouchGuard guard(TouchChatMode::kDisabled, 1500);

    // Disabled mode ignores both short taps and very long holds.
    assert(guard.Update(1, 1000, false) == TouchAction::kNone);
    assert(guard.Update(0, 1100, false) == TouchAction::kNone);
    assert(guard.Update(1, 2000, false) == TouchAction::kNone);
    assert(guard.Update(1, 8000, false) == TouchAction::kNone);
    assert(guard.Update(0, 8100, false) == TouchAction::kNone);

    // Runtime switch to legacy short_tap mode.
    guard.SetMode(TouchChatMode::kShortTap);
    assert(guard.Update(1, 10000, false) == TouchAction::kNone);
    assert(guard.Update(0, 10250, false) == TouchAction::kToggleChat);
    // >= 500 ms does not trigger short_tap.
    assert(guard.Update(1, 11000, false) == TouchAction::kNone);
    assert(guard.Update(0, 11500, false) == TouchAction::kNone);
    // Multi-finger short tap ignored in short_tap mode too.
    assert(guard.Update(2, 12000, false) == TouchAction::kNone);
    assert(guard.Update(0, 12100, false) == TouchAction::kNone);

    // Runtime switch mid-press from short_tap -> disabled suppresses release trigger.
    assert(guard.Update(1, 13000, false) == TouchAction::kNone);
    guard.SetMode(TouchChatMode::kDisabled);
    assert(guard.Update(0, 13100, false) == TouchAction::kNone);

    // Runtime threshold update in long_press mode.
    guard.SetMode(TouchChatMode::kLongPress);
    guard.SetLongPressMs(2200);
    assert(guard.GetLongPressMs() == 2200);
    assert(guard.Update(1, 20000, false) == TouchAction::kNone);
    assert(guard.Update(1, 21500, false) == TouchAction::kNone);
    assert(guard.Update(1, 22200, false) == TouchAction::kToggleChat);
    assert(guard.Update(0, 22300, false) == TouchAction::kNone);
}

int main() {
    TestModeParsingAndClamping();
    TestLongPressAntiAccidentalTouch();
    TestMultiTouchPalmRejection();
    TestBootWifiProvisioningAlwaysPreserved();
    TestDisabledAndShortTapAndRuntimeSwitch();
    std::printf("CoreS3TouchGuard host tests passed!\n");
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

    def test_kconfig_and_cores3_hardware_invariants(self):
        kconfig = (ROOT / "main" / "Kconfig.projbuild").read_text(encoding="utf-8")
        for symbol in (
            "config AFE_ENABLE_WEBRTC_NS",
            "config AFE_ENABLE_AGC",
            "config AFE_AGC_TARGET_LEVEL_DBFS",
            "config AFE_WAKENET_AGGRESSIVE_MODE",
            "config CORES3_CHILD_LISTENING_MODE",
            "config CORES3_TOUCH_CHAT_SHORT_TAP",
            "config CORES3_TOUCH_CHAT_LONG_PRESS",
            "config CORES3_TOUCH_CHAT_DISABLED",
            "config CORES3_TOUCH_LONG_PRESS_MS",
            "config CORES3_INPUT_GAIN_DB",
        ):
            self.assertIn(symbol, kconfig)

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
        self.assertRegex(cores3_cfg, r"#define\s+AUDIO_INPUT_REFERENCE\s+false\b")

        afe_src = (ROOT / "main" / "audio" / "engines" / "afe_audio_engine.cc").read_text(
            encoding="utf-8"
        )
        self.assertIn("afe_config->aec_init = codec_->input_reference();", afe_src)
        self.assertIn("CONFIG_AFE_ENABLE_WEBRTC_NS", afe_src)
        self.assertIn("CONFIG_AFE_ENABLE_AGC", afe_src)
        self.assertIn("CONFIG_AFE_WAKENET_AGGRESSIVE_MODE", afe_src)


if __name__ == "__main__":
    unittest.main()
