import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "main"
APPLICATION_CC = MAIN_DIR / "application.cc"
LCD_DISPLAY_CC = MAIN_DIR / "display" / "lcd_display.cc"


IDLE_EMOTION_POLICY_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string_view>

#include "idle_emotion_policy.h"

static void TestResolveIdleEmotionTruthTable() {
    // Exhaustively test all 16 combinations of IdleEmotionContext.
    for (int mask = 0; mask < 16; ++mask) {
        IdleEmotionContext ctx;
        ctx.is_music_active_or_pending = (mask & 1) != 0;
        ctx.is_thinking_or_mcp_busy = (mask & 2) != 0;
        ctx.audio_channel_opened = (mask & 4) != 0;
        ctx.ambient_wake_active = (mask & 8) != 0;

        const std::string_view emo(ResolveIdleEmotion(ctx));
        assert(emo != "standby");  // Empty cat bed must NEVER be selected.
        if (ctx.is_music_active_or_pending) {
            assert(emo == "music");
        } else if (ctx.is_thinking_or_mcp_busy || ctx.audio_channel_opened ||
                   ctx.ambient_wake_active) {
            assert(emo == "neutral");
        } else {
            assert(emo == "sleepy");
        }
    }
}

static void TestListeningStopThinkingNeverFlashesSleepy() {
    IdleEmotionPolicy policy;
    int sleepy_count = 0;

    // Listening -> StopListening (hot WSS open, LLM thinking) -> stt -> tts:start.
    policy.OnListeningStopped(1000);
    for (int64_t t = 1000; t <= 4000; t += 200) {
        const std::string_view e = policy.Evaluate(t, false, /*channel_opened=*/true, false);
        assert(e == "neutral");
        if (e == "sleepy") ++sleepy_count;
    }

    // STT arrives at t=1400 (even if channel flag flickered, response_pending keeps awake).
    policy.OnSttReceived(4200);
    assert(policy.IsThinkingOrMcpBusy(4200));
    assert(std::string_view(policy.Evaluate(5000, false, false, false)) == "neutral");
    assert(std::string_view(policy.Evaluate(10000, false, true, false)) == "neutral");

    // TTS starts -> clears response_pending.
    policy.OnTtsStarted();
    assert(!policy.IsThinkingOrMcpBusy(10100));
    assert(sleepy_count == 0);
}

static void TestMcpToolCallAndSecondRoundThinkingNeverFlashesSleepy() {
    IdleEmotionPolicy policy;
    int sleepy_count = 0;

    // 1. Server sends MCP tools/call (e.g. self.get_device_status) while idle.
    policy.OnMcpToolCallStarted(2000);
    assert(policy.GetMcpInflightCount() == 1);
    assert(policy.IsThinkingOrMcpBusy(2000));
    for (int64_t t = 2000; t <= 3500; t += 250) {
        const std::string_view e = policy.Evaluate(t, false, /*channel_opened=*/true, false);
        assert(e == "neutral");
        if (e == "sleepy") ++sleepy_count;
    }

    // 2. Concurrent second MCP call starts while first is in flight.
    policy.OnMcpToolCallStarted(3600);
    assert(policy.GetMcpInflightCount() == 2);
    policy.OnMcpToolCallFinished(3800, /*channel_opened=*/true);
    assert(policy.GetMcpInflightCount() == 1);
    assert(policy.IsThinkingOrMcpBusy(3900));
    assert(std::string_view(policy.Evaluate(3900, false, false, false)) == "neutral");

    // 3. Second MCP call finishes -> still busy waiting for LLM second-round reply!
    policy.OnMcpToolCallFinished(4200, /*channel_opened=*/true);
    assert(policy.GetMcpInflightCount() == 0);
    assert(policy.IsThinkingOrMcpBusy(4200));
    for (int64_t t = 4200; t <= 8000; t += 400) {
        const std::string_view e = policy.Evaluate(t, false, /*channel_opened=*/true, false);
        assert(e == "neutral");
        if (e == "sleepy") ++sleepy_count;
    }

    // 4. LLM sends tts:start -> Speaking takes over.
    policy.OnTtsStarted();
    assert(!policy.IsThinkingOrMcpBusy(8100));
    assert(sleepy_count == 0);
}

static void TestBilibiliDeferredOpenBufferingAndIntroGapNeverFlashesSleepy() {
    IdleEmotionPolicy policy;
    int sleepy_count = 0;
    auto check = [&](const char* e, const char* expected) {
        if (std::string_view(e) == "sleepy") ++sleepy_count;
        assert(std::string_view(e) == expected);
    };

    // 1. User asked to play a song: StopListening -> thinking -> MCP self.bilibili.play starts.
    policy.OnListeningStopped(1000);
    check(policy.Evaluate(1100, /*music=*/false, /*ch=*/true, /*ambient=*/false), "neutral");

    policy.OnMcpToolCallStarted(1500);
    check(policy.Evaluate(1550, /*music=*/false, /*ch=*/true, /*ambient=*/false), "neutral");

    // 2. RequestPlayback accepted -> bilibili_playback_.IsActive() == true immediately (Resolving).
    check(policy.Evaluate(1600, /*music=*/true, /*ch=*/true, /*ambient=*/false), "music");
    policy.OnMcpToolCallFinished(2400, /*channel_opened=*/true);
    // Deferred-open grace / waiting for LLM intro TTS: stays "music", NEVER "sleepy".
    check(policy.Evaluate(2500, /*music=*/true, /*ch=*/true, /*ambient=*/false), "music");

    // 3. Intro TTS plays (Speaking), then tts:stop closes WSS and returns to Idle while draining
    //    audio before MediaPlayer starts streaming: bilibili_playback_.IsActive() is STILL true!
    policy.OnTtsStarted();
    policy.OnChannelClosed();
    for (int64_t t = 5000; t <= 7000; t += 100) {
        check(policy.Evaluate(t, /*music=*/true, /*ch=*/false, /*ambient=*/false), "music");
    }

    // 4. Song ends while ambient_wake is ON -> seamlessly switches to awake "neutral", 0 sleepy!
    for (int64_t t = 8000; t <= 12000; t += 500) {
        check(policy.Evaluate(t, /*music=*/false, /*ch=*/false, /*ambient=*/true), "neutral");
    }
    assert(sleepy_count == 0);
}

static void TestAmbientWakeActiveAndTrueOfflineSleepySettle() {
    IdleEmotionPolicy policy;

    // 1. ambient_wake active (even offline and idle for hours) -> ALWAYS "neutral", NEVER "sleepy".
    for (int64_t t = 0; t <= 3600000; t += 60000) {
        assert(std::string_view(policy.Evaluate(t, false, false, /*ambient_wake=*/true)) ==
               "neutral");
    }

    // 2. User disables ambient_wake (offline idle): 600 ms anti-flicker settle stays "neutral".
    assert(std::string_view(policy.Evaluate(4000000, false, false, false)) == "neutral");
    assert(std::string_view(policy.Evaluate(4000599, false, false, false)) == "neutral");

    // 3. If a rapid transition (e.g. channel reopens or MCP starts) happens at +300 ms,
    //    settle debounce resets cleanly so sleepy never flashes!
    assert(std::string_view(policy.Evaluate(4000599, false, /*ch=*/true, false)) == "neutral");
    assert(std::string_view(policy.Evaluate(4000700, false, false, false)) == "neutral");
    assert(std::string_view(policy.Evaluate(4001299, false, false, false)) == "neutral");
    // Once truly offline & idle for >= 600 ms -> settles to "sleepy" (sleepy.gif)!
    assert(std::string_view(policy.Evaluate(4001300, false, false, false)) == "sleepy");

    // 4. Re-enabling ambient_wake immediately wakes cat from "sleepy" -> "neutral" with 0 ms delay!
    assert(std::string_view(policy.Evaluate(4001301, false, false, /*ambient_wake=*/true)) ==
           "neutral");

    // 5. Safety thinking timeout (15 s) clears hung response_pending if channel somehow never closed.
    IdleEmotionPolicy timeout_policy(/*thinking_timeout_ms=*/15000, /*sleepy_debounce_ms=*/600);
    timeout_policy.OnListeningStopped(10000);
    assert(timeout_policy.IsThinkingOrMcpBusy(24999));
    assert(std::string_view(timeout_policy.Evaluate(24999, false, false, false)) == "neutral");
    assert(!timeout_policy.IsThinkingOrMcpBusy(25000));
    // Starts 600 ms settle at 25000 -> settles to "sleepy" at 25600.
    assert(std::string_view(timeout_policy.Evaluate(25000, false, false, false)) == "neutral");
    assert(std::string_view(timeout_policy.Evaluate(25600, false, false, false)) == "sleepy");

    // 6. OnChannelClosed clears response_pending immediately, and OnMcpToolCallFinished with
    //    channel_opened=false does not re-arm response_pending.
    IdleEmotionPolicy close_policy(15000, 600);
    close_policy.OnMcpToolCallStarted(1000);
    close_policy.OnChannelClosed();
    assert(close_policy.IsThinkingOrMcpBusy(1100));  // MCP still running!
    close_policy.OnMcpToolCallFinished(1200, /*channel_opened=*/false);
    assert(!close_policy.IsThinkingOrMcpBusy(1200));
    assert(std::string_view(close_policy.Evaluate(1200, false, false, false)) == "neutral");
    assert(std::string_view(close_policy.Evaluate(1800, false, false, false)) == "sleepy");
}

int main() {
    TestResolveIdleEmotionTruthTable();
    TestListeningStopThinkingNeverFlashesSleepy();
    TestMcpToolCallAndSecondRoundThinkingNeverFlashesSleepy();
    TestBilibiliDeferredOpenBufferingAndIntroGapNeverFlashesSleepy();
    TestAmbientWakeActiveAndTrueOfflineSleepySettle();
    std::printf("IdleEmotionPolicy host tests passed!\n");
    return 0;
}
"""


def _extract_case_block(source: str, label: str, next_label: str) -> str:
    start = source.index(label)
    end = source.index(next_label, start + len(label))
    return source[start:end]


class P4MiaoMiaoStateHooksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_src = APPLICATION_CC.read_text(encoding="utf-8")
        cls.lcd_src = LCD_DISPLAY_CC.read_text(encoding="utf-8")

    def test_idle_emotion_policy_host_cpp23(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "test_idle_emotion_policy.cc"
            exe = Path(tmpdir) / "test_idle_emotion_policy"
            src.write_text(IDLE_EMOTION_POLICY_TEST_DRIVER, encoding="utf-8")

            compile_res = subprocess.run(
                [
                    "g++",
                    "-std=c++23",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{MAIN_DIR}",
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
            self.assertIn("IdleEmotionPolicy host tests passed!", run_res.stdout)

    def test_application_has_zero_hardcoded_sleepy_or_standby(self):
        # All idle emotion choices must flow through RefreshIdleEmotion() / IdleEmotionPolicy,
        # never hardcoded "sleepy" (which caused sleepy.gif flashes during thinking/MCP/music)
        # and never "standby" (empty cat bed).
        self.assertNotIn('SetEmotion("sleepy")', self.app_src)
        self.assertNotIn('"sleepy"', self.app_src)
        self.assertNotIn('"standby"', self.app_src)

    def test_idle_connecting_listening_state_emotions(self):
        idle_block = _extract_case_block(
            self.app_src, "case kDeviceStateIdle:", "case kDeviceStateConnecting:"
        )
        self.assertIn("SyncAmbientEnvironment();", idle_block)
        self.assertIn("IsBilibiliActive()", idle_block)
        self.assertIn("RefreshIdleEmotion(/*force=*/true);", idle_block)

        connecting_block = _extract_case_block(
            self.app_src, "case kDeviceStateConnecting:", "case kDeviceStateListening:"
        )
        self.assertIn('display->SetEmotion("listening");', connecting_block)
        self.assertIn("pending_manual_listening_", connecting_block)
        self.assertIn("Lang::Strings::PTT_CONNECTING", connecting_block)
        self.assertIn("Lang::Strings::CONNECTING", connecting_block)

        listening_block = _extract_case_block(
            self.app_src, "case kDeviceStateListening:", "case kDeviceStateSpeaking:"
        )
        self.assertIn('display->SetEmotion("listening");', listening_block)
        self.assertIn("Lang::Strings::PTT_LISTENING", listening_block)

    def test_bilibili_ready_finished_stop_and_mcp_busy_emotion_hooks(self):
        ready_block = _extract_case_block(
            self.app_src,
            "bilibili_playback_.SetReadyCallback(",
            "bilibili_playback_.SetFinishedCallback(",
        )
        self.assertIn('board.GetDisplay()->SetEmotion("music");', ready_block)
        self.assertIn('last_idle_emotion_ = "music";', ready_block)

        finished_block = _extract_case_block(
            self.app_src,
            "bilibili_playback_.SetFinishedCallback(",
            "if (!bilibili_playback_.Start())",
        )
        self.assertIn("GetDeviceState() == kDeviceStateIdle", finished_block)
        self.assertIn("RefreshIdleEmotion(/*force=*/true);", finished_block)
        self.assertLess(
            finished_block.index("SyncAmbientEnvironment();"),
            finished_block.index("RefreshIdleEmotion("),
            "SetFinishedCallback must sync ambient state before resolving idle emotion",
        )

        stop_match = re.search(
            r"bool Application::StopBilibiliPlayback\(\)\s*\{.*?\n\}",
            self.app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(stop_match, "Application::StopBilibiliPlayback not found")
        stop_block = stop_match.group(0)
        self.assertIn("GetDeviceState() == kDeviceStateIdle", stop_block)
        self.assertIn("RefreshIdleEmotion(/*force=*/true);", stop_block)
        self.assertLess(
            stop_block.index("SyncAmbientEnvironment();"),
            stop_block.index("RefreshIdleEmotion("),
            "StopBilibiliPlayback must sync ambient state before resolving idle emotion",
        )

        # Verify thinking / STT / MCP / RequestPlayback / SetAmbientMode / clock hooks exist.
        for token in (
            "idle_emotion_policy_.OnListeningStopped(",
            "idle_emotion_policy_.OnListeningCancelled(",
            "idle_emotion_policy_.OnSttReceived(",
            "idle_emotion_policy_.OnTtsStarted(",
            "idle_emotion_policy_.OnChannelClosed(",
            "idle_emotion_policy_.OnMcpToolCallStarted(",
            "idle_emotion_policy_.OnMcpToolCallFinished(",
            "McpCallBusyGuard",
            "idle_emotion_policy_.Evaluate(",
            "IsAmbientWakeActive()",
            "IsIdleBusy()",
        ):
            self.assertIn(token, self.app_src, f"Missing idle emotion lifecycle hook: {token}")

    def test_dismiss_alert_restores_resolved_idle_emotion(self):
        dismiss_match = re.search(
            r"void Application::DismissAlert\(\)\s*\{.*?\n\}",
            self.app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(dismiss_match, "Application::DismissAlert not found")
        dismiss_block = dismiss_match.group(0)
        self.assertIn("RefreshIdleEmotion(/*force=*/true);", dismiss_block)
        self.assertNotIn('"sleepy"', dismiss_block)
        self.assertNotIn('"standby"', dismiss_block)

    def test_lcd_display_set_emotion_falls_back_to_neutral_for_legacy_assets(self):
        set_emo_match = re.search(
            r"void LcdDisplay::SetEmotion\(const char\* emotion\)\s*\{.*?\nvoid LcdDisplay::SetTheme",
            self.lcd_src,
            re.DOTALL,
        )
        self.assertIsNotNone(set_emo_match, "LcdDisplay::SetEmotion not found")
        body = set_emo_match.group(0)
        # Must check asset pack, then built-in noto_emoji & material_symbols (keeping robot_2/cancel),
        # and fall back to "neutral" when none match so legacy assets.bin never gets stuck.
        self.assertIn("emoji_collection->GetEmojiImage(emotion)", body)
        self.assertIn("noto_emoji_get_utf8(emotion)", body)
        self.assertIn("material_symbols_get_utf8(emotion)", body)
        self.assertIn('GetEmojiImage("neutral")', body)
        self.assertIn('noto_emoji_get_utf8("neutral")', body)


if __name__ == "__main__":
    unittest.main()
