import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APPLICATION_CC = ROOT / "main" / "application.cc"
LCD_DISPLAY_CC = ROOT / "main" / "display" / "lcd_display.cc"


def _extract_case_block(source: str, label: str, next_label: str) -> str:
    start = source.index(label)
    end = source.index(next_label, start + len(label))
    return source[start:end]


class P4MiaoMiaoStateHooksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_src = APPLICATION_CC.read_text(encoding="utf-8")
        cls.lcd_src = LCD_DISPLAY_CC.read_text(encoding="utf-8")

    def test_idle_connecting_listening_state_emotions(self):
        idle_block = _extract_case_block(
            self.app_src, "case kDeviceStateIdle:", "case kDeviceStateConnecting:"
        )
        self.assertIn("bilibili_playback_.IsActive()", idle_block)
        self.assertIn('display->SetEmotion("music")', idle_block)
        self.assertIn('display->SetEmotion(', idle_block)
        self.assertIn('"sleepy"', idle_block)
        self.assertNotIn('"standby"', idle_block)
        self.assertNotIn('"neutral"', idle_block)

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

    def test_bilibili_ready_finished_and_stop_emotion_hooks(self):
        ready_block = _extract_case_block(
            self.app_src,
            "bilibili_playback_.SetReadyCallback(",
            "bilibili_playback_.SetFinishedCallback(",
        )
        self.assertIn('board.GetDisplay()->SetEmotion("music");', ready_block)

        finished_block = _extract_case_block(
            self.app_src,
            "bilibili_playback_.SetFinishedCallback(",
            "if (!bilibili_playback_.Start())",
        )
        self.assertIn("GetDeviceState() == kDeviceStateIdle", finished_block)
        self.assertIn('board.GetDisplay()->SetEmotion("sleepy");', finished_block)
        self.assertNotIn('"standby"', finished_block)

        stop_match = re.search(
            r"bool Application::StopBilibiliPlayback\(\)\s*\{.*?\n\}",
            self.app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(stop_match, "Application::StopBilibiliPlayback not found")
        stop_block = stop_match.group(0)
        self.assertIn("GetDeviceState() == kDeviceStateIdle", stop_block)
        self.assertIn('board.GetDisplay()->SetEmotion("sleepy");', stop_block)
        self.assertNotIn('"standby"', stop_block)

    def test_dismiss_alert_restores_sleepy_or_music(self):
        dismiss_match = re.search(
            r"void Application::DismissAlert\(\)\s*\{.*?\n\}",
            self.app_src,
            re.DOTALL,
        )
        self.assertIsNotNone(dismiss_match, "Application::DismissAlert not found")
        dismiss_block = dismiss_match.group(0)
        self.assertIn('"sleepy"', dismiss_block)
        self.assertNotIn('"standby"', dismiss_block)
        self.assertIn('"music"', dismiss_block)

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
