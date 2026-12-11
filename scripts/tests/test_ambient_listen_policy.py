import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "main"
AUDIO_DIR = MAIN_DIR / "audio"
PROTOCOLS_DIR = MAIN_DIR / "protocols"
CORES3_DIR = MAIN_DIR / "boards" / "m5stack" / "core-s3"


AMBIENT_POLICY_TEST_DRIVER = r"""
#include <cassert>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "ambient_listen_policy.h"

static AmbientContext MakeIdleWsCtx(bool channel_opened = false, bool bilibili_active = false,
                                    bool playback_idle = true, bool voice_detected = false) {
    AmbientContext ctx;
    ctx.is_idle = true;
    ctx.bilibili_active = bilibili_active;
    ctx.supports_ambient_protocol = true;
    ctx.channel_opened = channel_opened;
    ctx.playback_idle = playback_idle;
    ctx.voice_detected = voice_detected;
    return ctx;
}

static void TestModeParsingDurationAndNvsPrivacy() {
    assert(std::string(AmbientModeToString(AmbientMode::kOff)) == "off");
    assert(std::string(AmbientModeToString(AmbientMode::kCaptureOnly)) == "capture_only");
    assert(std::string(AmbientModeToString(AmbientMode::kAmbientWake)) == "ambient_wake");

    assert(ParseAmbientMode("off") == AmbientMode::kOff);
    assert(ParseAmbientMode("capture_only") == AmbientMode::kCaptureOnly);
    assert(ParseAmbientMode("ambient_wake") == AmbientMode::kAmbientWake);
    assert(!ParseAmbientMode("").has_value());
    assert(!ParseAmbientMode("CAPTURE_ONLY").has_value());
    assert(!ParseAmbientMode("yaya_any").has_value());

    assert(IsValidAmbientDurationMinutes(0));
    assert(IsValidAmbientDurationMinutes(60));
    assert(IsValidAmbientDurationMinutes(480));
    assert(!IsValidAmbientDurationMinutes(-1));
    assert(!IsValidAmbientDurationMinutes(481));

    // capture_only defaults to 60 min when omitted; explicit 0 stays 0.
    assert(ResolveAmbientDurationMinutes(AmbientMode::kCaptureOnly, 0, false) == 60);
    assert(ResolveAmbientDurationMinutes(AmbientMode::kCaptureOnly, 0, true) == 0);
    assert(ResolveAmbientDurationMinutes(AmbientMode::kCaptureOnly, 30, true) == 30);
    assert(ResolveAmbientDurationMinutes(AmbientMode::kAmbientWake, 0, false) == 0);
    assert(ResolveAmbientDurationMinutes(AmbientMode::kAmbientWake, 120, true) == 120);
    assert(ResolveAmbientDurationMinutes(AmbientMode::kOff, 60, true) == 0);

    // Privacy rule: timed sessions (>0 min) are never permanently persisted in NVS.
    assert(ShouldPersistAmbientModeToNvs(AmbientMode::kOff, 0));
    assert(ShouldPersistAmbientModeToNvs(AmbientMode::kCaptureOnly, 0));
    assert(ShouldPersistAmbientModeToNvs(AmbientMode::kAmbientWake, 0));
    assert(!ShouldPersistAmbientModeToNvs(AmbientMode::kCaptureOnly, 60));
    assert(!ShouldPersistAmbientModeToNvs(AmbientMode::kAmbientWake, 30));
}

static void TestWireProtocolStartListeningSerialization() {
    const std::string ambient = FormatStartListeningPayload("sess-42", "ambient");
    assert(ambient ==
           "{\"session_id\":\"sess-42\",\"type\":\"listen\",\"state\":\"start\",\"mode\":\"ambient\"}");
    const std::string auto_msg = FormatStartListeningPayload("sess-42", "auto");
    assert(auto_msg ==
           "{\"session_id\":\"sess-42\",\"type\":\"listen\",\"state\":\"start\",\"mode\":\"auto\"}");
    const std::string manual_msg = FormatStartListeningPayload("sess-42", "manual");
    assert(manual_msg ==
           "{\"session_id\":\"sess-42\",\"type\":\"listen\",\"state\":\"start\",\"mode\":\"manual\"}");
    const std::string rt_msg = FormatStartListeningPayload("sess-42", "realtime");
    assert(rt_msg ==
           "{\"session_id\":\"sess-42\",\"type\":\"listen\",\"state\":\"start\",\"mode\":\"realtime\"}");
    std::printf("WIRE_AMBIENT=%s\n", ambient.c_str());
}

static void TestPreRollRingChronologicalAndBounded() {
    AmbientPreRollRing ring(5);
    assert(ring.Capacity() == 5);
    assert(ring.Empty());

    // Push 7 60ms frames (420 ms total); only the newest 5 (~300 ms) must be retained in order.
    for (int i = 0; i < 7; ++i) {
        std::vector<int16_t> frame(960, static_cast<int16_t>(100 + i));
        ring.Push(std::move(frame));
    }
    assert(ring.Size() == 5);

    auto drained = ring.Drain();
    assert(ring.Empty());
    assert(drained.size() == 5);
    for (size_t idx = 0; idx < 5; ++idx) {
        assert(drained[idx].size() == 960);
        assert(drained[idx][0] == static_cast<int16_t>(102 + idx));
    }
}

static void TestCaptureOnlyFullFlowCooldownAndWakeDefense() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);

    // Default off -> idle VAD ignored.
    assert(policy.GetMode() == AmbientMode::kOff);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    auto a0 = policy.OnVadChange(true, 1000, ctx);
    assert(!a0.start_audio_capture && !a0.open_channel && !a0.send_start_ambient);

    // Enable capture_only for 60 minutes.
    auto a1 = policy.SetMode(AmbientMode::kCaptureOnly, 60, 1000, ctx);
    assert(a1.update_monitoring);
    assert(a1.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.ShouldShowCapturingStatus());
    auto st = policy.GetStatus(1000);
    assert(st.mode == AmbientMode::kCaptureOnly && st.active && st.monitoring_now);
    assert(st.remaining_minutes == 60);

    // Chime playing (playback_idle=false) must NOT trigger ambient capture.
    auto chime_ctx = MakeIdleWsCtx(false, false, /*playback_idle=*/false);
    auto a_chime = policy.OnVadChange(true, 1500, chime_ctx);
    assert(!a_chime.start_audio_capture && !a_chime.open_channel);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Local VAD detects speech -> buffers pre-roll and silently opens WSS.
    auto a2 = policy.OnVadChange(true, 2000, ctx);
    assert(a2.start_audio_capture);
    assert(a2.open_channel);
    assert(!a2.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kOpeningChannel);
    assert(policy.ShouldBufferSendAudio());
    assert(!policy.ShouldSendAudio());

    // WSS opens 250 ms later while still speaking.
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    auto a3 = policy.OnChannelOpenResult(true, 2250, ctx);
    assert(a3.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);
    assert(policy.ShouldSendAudio());
    assert(policy.IsChannelOpenedByAmbient());

    // Speech ends at 4000 ms; 1000 ms later (5000 ms) still streaming; at 5100 ms -> listen:stop.
    auto a4 = policy.OnVadChange(false, 4000, ctx);
    assert(!a4.send_stop_listening);
    auto a5 = policy.OnTick(5000, ctx);
    assert(!a5.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    auto a6 = policy.OnTick(5100, ctx);
    assert(a6.stop_audio_capture);
    assert(!a6.discard_send_queue);  // Must flush encoded tail before sending stop.
    assert(a6.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);

    // Defense-in-depth: even if server sends action="wake" during capture_only, ignore it!
    auto a7 = policy.OnServerAmbientResponse("wake", "yaya_keyword", 5400, ctx);
    assert(!a7.wake_device);
    assert(a7.stop_audio_capture && a7.discard_send_queue);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);

    // During 1000 ms cooldown, VAD speech must be ignored.
    auto a8 = policy.OnVadChange(true, 6000, ctx);
    assert(!a8.start_audio_capture && !a8.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);

    // Cooldown ends at 6400 ms -> back to silent kMonitoring.
    auto a9 = policy.OnTick(6400, ctx);
    assert(!a9.close_channel);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // After 45 s of quiet idle (5400 + 45000 = 50400 ms), idle ambient WSS closes cleanly.
    auto a10 = policy.OnTick(50400, ctx);
    assert(a10.close_channel);
    assert(!policy.IsChannelOpenedByAmbient());
}

static void TestAmbientWakeHandoffAndMultiTurnRecovery() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/true);

    auto a1 = policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);
    assert(a1.update_monitoring);
    assert(!policy.ShouldShowCapturingStatus());  // Only capture_only shows "采声中".
    assert(policy.GetStatus(1000).remaining_minutes == 0);

    // Early server wake (SileroVAD triggers while firmware is still streaming).
    auto a2 = policy.OnVadChange(true, 2000, ctx);
    assert(a2.start_audio_capture && a2.send_start_ambient && !a2.open_channel);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    auto a3 = policy.OnServerAmbientResponse("wake", "yaya_keyword", 3200, ctx);
    assert(a3.wake_device);
    assert(a3.stop_audio_capture && a3.discard_send_queue && a3.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kWakingUp);

    // Device leaves idle (Speaking -> Listening multi-turn).
    AmbientContext speaking_ctx = ctx;
    speaking_ctx.is_idle = false;
    auto a4 = policy.OnEnvironmentChanged(3210, speaking_ctx);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!a4.close_channel);  // Never close active chat WSS!

    // Conversation ends -> returns to idle -> automatically resumes kMonitoring.
    auto idle_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    auto a5 = policy.OnEnvironmentChanged(25000, idle_ctx);
    assert(a5.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Second wake via yaya_voice after listen:stop (kAwaitingServer).
    auto a6 = policy.OnVadChange(true, 26000, idle_ctx);
    assert(a6.open_channel);
    idle_ctx.channel_opened = true;
    idle_ctx.voice_detected = false;  // Speech ended during WSS open!
    auto a7 = policy.OnChannelOpenResult(true, 26300, idle_ctx);
    assert(a7.send_start_ambient);
    // Silence timer must already be armed at 26300 so 27400 triggers listen:stop!
    auto a8 = policy.OnTick(27400, idle_ctx);
    assert(a8.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);

    auto a9 = policy.OnServerAmbientResponse("wake", "yaya_voice", 27900, idle_ctx);
    assert(a9.wake_device);
    assert(policy.GetPhase() == AmbientPhase::kWakingUp);
}

static void TestTimedAutoExpiration() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);

    policy.SetMode(AmbientMode::kCaptureOnly, 2, 10000, ctx);
    assert(policy.GetRemainingMinutes(10000) == 2);
    assert(policy.GetRemainingMinutes(70001) == 1);

    // Start streaming right before expiry.
    policy.OnVadChange(true, 128000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 128200, ctx);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    // Expire at 130000 ms -> auto-reverts to kOff, stops stream, closes ambient WSS.
    auto exp = policy.OnTick(130000, ctx);
    assert(exp.mode_expired);
    assert(exp.stop_audio_capture && exp.discard_send_queue && exp.send_stop_listening);
    assert(exp.close_channel && exp.update_monitoring && exp.refresh_status_bar);
    assert(policy.GetMode() == AmbientMode::kOff);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.GetStatus(130000).active);
    assert(policy.GetStatus(130000).remaining_minutes == 0);
}

static void TestBilibiliAndProtocolMutualExclusion() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);

    policy.SetMode(AmbientMode::kAmbientWake, 0, 200000, ctx);
    policy.OnVadChange(true, 201000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 201200, ctx);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    auto bili_ctx = MakeIdleWsCtx(/*channel_opened=*/true, /*bilibili_active=*/true);
    auto b1 = policy.OnEnvironmentChanged(202000, bili_ctx);
    assert(b1.stop_audio_capture && b1.discard_send_queue && b1.close_channel &&
           b1.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    // Bilibili stops -> resumes kMonitoring automatically.
    auto after_bili = MakeIdleWsCtx(/*channel_opened=*/false, /*bilibili_active=*/false);
    auto b2 = policy.OnEnvironmentChanged(300000, after_bili);
    assert(b2.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // MQTT (non-WebSocket) protocol must never arm ambient monitoring.
    AmbientContext mqtt_ctx = MakeIdleWsCtx(false);
    mqtt_ctx.supports_ambient_protocol = false;
    auto m1 = policy.OnEnvironmentChanged(310000, mqtt_ctx);
    assert(m1.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
}

static void TestWakeWordAndTouchPreemption() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    // Preempt while streaming closes ambient-opened WSS so WakeNet9 starts fresh.
    policy.OnVadChange(true, 2000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 2200, ctx);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    auto p1 = policy.OnPreempted(2500, ctx);
    assert(p1.stop_audio_capture && p1.discard_send_queue && p1.close_channel &&
           p1.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    // Late ambient:wake after preemption must be completely ignored.
    auto late = policy.OnServerAmbientResponse("wake", "yaya_keyword", 2600, ctx);
    assert(!late.wake_device);

    // Re-entering idle after WakeNet9 chat resumes monitoring cleanly.
    ctx.channel_opened = false;
    auto r1 = policy.OnEnvironmentChanged(10000, ctx);
    assert(r1.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Preempt while silently monitoring (not streaming) must NOT close an unrelated channel.
    auto p2 = policy.OnPreempted(11000, ctx);
    assert(!p2.close_channel && p2.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
}

static void TestMaxSegmentConnectFailureAndServerTimeout() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    // 1. Silent WSS connect failure -> error cooldown (3000 ms) then recovers.
    policy.OnVadChange(true, 2000, ctx);
    auto f1 = policy.OnChannelOpenResult(false, 2500, ctx);
    assert(f1.stop_audio_capture && f1.discard_send_queue);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(5400, ctx);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(5500, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 2. Max segment duration cap (11000 ms) during continuous speech.
    ctx.channel_opened = true;
    policy.OnVadChange(true, 10000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);
    auto t1 = policy.OnTick(20999, ctx);
    assert(!t1.send_stop_listening);
    auto t2 = policy.OnTick(21000, ctx);
    assert(t2.stop_audio_capture && t2.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);

    // 3. Missing server response recovers after 8000 ms safety timeout.
    policy.OnTick(28999, ctx);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);
    policy.OnTick(29000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(30000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

static void TestAllServerIgnoreReasonsAndDisconnect() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/true);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    const char* reasons[] = {
        "capture_only",      "not_target_speaker", "no_keyword",
        "too_short",         "speaker_not_ready",  "adult_directed",
        "ambient_off",
    };
    int64_t t = 2000;
    for (const char* reason : reasons) {
        auto s = policy.OnVadChange(true, t, ctx);
        assert(s.send_start_ambient);
        auto ig = policy.OnServerAmbientResponse("ignore", reason, t + 500, ctx);
        assert(!ig.wake_device && ig.stop_audio_capture && ig.discard_send_queue);
        assert(policy.GetPhase() == AmbientPhase::kCooldown);
        policy.OnTick(t + 1500, ctx);
        assert(policy.GetPhase() == AmbientPhase::kMonitoring);
        t += 3000;
    }

    // Unexpected WSS disconnect mid-stream recovers to cooldown -> monitoring.
    policy.OnVadChange(true, t, ctx);
    ctx.channel_opened = false;
    auto dc = policy.OnChannelClosed(t + 300, ctx);
    assert(dc.stop_audio_capture && dc.discard_send_queue);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(t + 1300, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

int main(int argc, char** argv) {
    if (argc != 2) {
        std::fprintf(stderr, "Usage: %s <case>\n", argv[0]);
        return 2;
    }
    const char* name = argv[1];
    if (std::strcmp(name, "mode_nvs") == 0) {
        TestModeParsingDurationAndNvsPrivacy();
    } else if (std::strcmp(name, "wire_json") == 0) {
        TestWireProtocolStartListeningSerialization();
    } else if (std::strcmp(name, "preroll") == 0) {
        TestPreRollRingChronologicalAndBounded();
    } else if (std::strcmp(name, "capture_only") == 0) {
        TestCaptureOnlyFullFlowCooldownAndWakeDefense();
    } else if (std::strcmp(name, "ambient_wake") == 0) {
        TestAmbientWakeHandoffAndMultiTurnRecovery();
    } else if (std::strcmp(name, "auto_expire") == 0) {
        TestTimedAutoExpiration();
    } else if (std::strcmp(name, "bilibili_mutex") == 0) {
        TestBilibiliAndProtocolMutualExclusion();
    } else if (std::strcmp(name, "preemption") == 0) {
        TestWakeWordAndTouchPreemption();
    } else if (std::strcmp(name, "timeouts") == 0) {
        TestMaxSegmentConnectFailureAndServerTimeout();
    } else if (std::strcmp(name, "ignore_reasons") == 0) {
        TestAllServerIgnoreReasonsAndDisconnect();
    } else {
        std::fprintf(stderr, "Unknown case: %s\n", name);
        return 2;
    }
    std::printf("PASS:%s\n", name);
    return 0;
}
"""


class AmbientListenPolicyHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmpdir.name)
        driver_cpp = tmp / "test_ambient_policy.cc"
        cls.binary = tmp / "test_ambient_policy"
        driver_cpp.write_text(AMBIENT_POLICY_TEST_DRIVER, encoding="utf-8")

        compile_res = subprocess.run(
            [
                "g++",
                "-std=c++20",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{AUDIO_DIR}",
                str(driver_cpp),
                "-o",
                str(cls.binary),
            ],
            capture_output=True,
            text=True,
        )
        if compile_res.returncode != 0:
            raise RuntimeError(
                f"Failed to compile ambient policy test driver:\n"
                f"stdout={compile_res.stdout}\nstderr={compile_res.stderr}"
            )

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def _run_case(self, case_name: str) -> str:
        res = subprocess.run([str(self.binary), case_name], capture_output=True, text=True)
        self.assertEqual(
            res.returncode,
            0,
            f"Case {case_name} failed:\nstdout={res.stdout}\nstderr={res.stderr}",
        )
        self.assertIn(f"PASS:{case_name}", res.stdout)
        return res.stdout

    def test_mode_parsing_duration_and_nvs_privacy_rule(self):
        self._run_case("mode_nvs")

    def test_wire_protocol_start_listening_ambient_json(self):
        stdout = self._run_case("wire_json")
        wire_match = re.search(r"WIRE_AMBIENT=(\{.*\})", stdout)
        self.assertIsNotNone(wire_match)
        payload = json.loads(wire_match.group(1))
        self.assertEqual(
            payload,
            {
                "session_id": "sess-42",
                "type": "listen",
                "state": "start",
                "mode": "ambient",
            },
        )

    def test_preroll_ring_preserves_first_300ms_without_head_clipping(self):
        self._run_case("preroll")

    def test_capture_only_lifecycle_cooldown_and_wake_defense(self):
        self._run_case("capture_only")

    def test_ambient_wake_seamless_handoff_and_multiturn_recovery(self):
        self._run_case("ambient_wake")

    def test_timed_auto_expiration_reverts_to_off(self):
        self._run_case("auto_expire")

    def test_bilibili_playback_and_mqtt_mutual_exclusion(self):
        self._run_case("bilibili_mutex")

    def test_wakenet9_and_touch_preemption_priority(self):
        self._run_case("preemption")

    def test_max_segment_connect_failure_and_server_timeout_recovery(self):
        self._run_case("timeouts")

    def test_all_server_ignore_reasons_and_disconnect_recovery(self):
        self._run_case("ignore_reasons")


class AmbientProtocolAndAudioIntegrationTests(unittest.TestCase):
    def test_protocol_supports_ambient_mode_and_downlink_dispatch(self):
        proto_h = (PROTOCOLS_DIR / "protocol.h").read_text(encoding="utf-8")
        proto_cc = (PROTOCOLS_DIR / "protocol.cc").read_text(encoding="utf-8")
        ws_h = (PROTOCOLS_DIR / "websocket_protocol.h").read_text(encoding="utf-8")
        ws_cc = (PROTOCOLS_DIR / "websocket_protocol.cc").read_text(encoding="utf-8")

        self.assertIn("kListeningModeAmbient", proto_h)
        self.assertIn("OnAmbientMessage", proto_h)
        self.assertIn("virtual bool SupportsAmbientListen() const { return false; }", proto_h)
        self.assertIn('return "ambient";', proto_cc)
        self.assertIn("DispatchAmbientJson", proto_cc)
        self.assertIn('cJSON_GetObjectItem(root, "action")', proto_cc)
        self.assertIn('cJSON_GetObjectItem(root, "reason")', proto_cc)

        self.assertIn("bool SupportsAmbientListen() const override { return true; }", ws_h)
        self.assertIn('strcmp(type->valuestring, "ambient") == 0', ws_cc)
        self.assertIn("DispatchAmbientJson(root);", ws_cc)

    def test_audio_service_preserves_priorities_and_zero_silence_send_queue(self):
        as_h = (AUDIO_DIR / "audio_service.h").read_text(encoding="utf-8")
        as_cc = (AUDIO_DIR / "audio_service.cc").read_text(encoding="utf-8")

        # Separate monitoring bit so IsAudioProcessorRunning() stays false in idle.
        self.assertIn("AS_EVENT_AMBIENT_MONITORING", as_h)
        self.assertIn("EnableAmbientMonitoring", as_h)
        self.assertIn("SetAmbientStreaming", as_h)
        self.assertIn("AmbientPreRollRing ambient_preroll_ring_", as_h)

        # Preserve 2.5.0.14 real-time audio task priorities.
        self.assertIn('"audio_input", 2048 * 3, this, 8, &audio_input_task_handle_, 0', as_cc)
        self.assertIn('"audio_output", 2048 * 2, this, 6, &audio_output_task_handle_', as_cc)
        self.assertIn('"opus_codec", 2048 * 12, this, 5, &opus_codec_task_handle_', as_cc)

        # Silent ambient standby stores PCM pre-roll without touching encode/send queues.
        self.assertIn("ambient_preroll_ring_.Push(std::move(data));", as_cc)
        self.assertIn("ambient_preroll_flush_queue_", as_cc)

    def test_application_wires_sync_ambient_wake_preemption_and_capturing_hint(self):
        app_cc = (MAIN_DIR / "application.cc").read_text(encoding="utf-8")
        zh_lang = json.loads(
            (MAIN_DIR / "assets" / "locales" / "zh-CN" / "language.json").read_text(
                encoding="utf-8"
            )
        )
        en_lang = json.loads(
            (MAIN_DIR / "assets" / "locales" / "en-US" / "language.json").read_text(
                encoding="utf-8"
            )
        )

        self.assertEqual(zh_lang["strings"].get("AMBIENT_CAPTURING"), "采声中")
        self.assertEqual(en_lang["strings"].get("AMBIENT_CAPTURING"), "Capturing")

        # Synchronous wake handoff before tts:start arrives.
        wake_match = re.search(
            r"void Application::HandleAmbientServerMessage\(.*?\n\}",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(wake_match)
        wake_body = wake_match.group(0)
        set_speaking_pos = wake_body.index("SetDeviceState(kDeviceStateSpeaking);")
        schedule_pos = wake_body.index("Schedule(")
        self.assertLess(
            set_speaking_pos,
            schedule_pos,
            "ambient:wake must transition to Speaking synchronously before Schedule()",
        )
        self.assertIn("listening_mode_.store(GetDefaultListeningMode());", wake_body)
        self.assertIn('SetEmotion("happy")', wake_body)

        # Preemption hooks in wake-word and touch handlers.
        for fn_name in (
            "HandleWakeWordDetectedEvent",
            "HandleToggleChatEvent",
            "HandleStartListeningEvent",
        ):
            fn_match = re.search(
                rf"void Application::{fn_name}\(\)\s*\{{.*?\n\}}",
                app_cc,
                re.DOTALL,
            )
            self.assertIsNotNone(fn_match, f"{fn_name} not found")
            self.assertIn("AbortAmbientForPreemption();", fn_match.group(0))

        # Status bar micro-hint in idle capture_only mode and silent connect guard.
        self.assertIn("Lang::Strings::AMBIENT_CAPTURING", app_cc)
        self.assertIn("ambient_silent_opening_", app_cc)

    def test_cores3_registers_ambient_mcp_tools_with_nvs_privacy_guard(self):
        board_cc = (CORES3_DIR / "m5stack_core_s3.cc").read_text(encoding="utf-8")
        self.assertIn('"self.audio_input.get_ambient_mode"', board_cc)
        self.assertIn('"self.audio_input.set_ambient_mode"', board_cc)
        self.assertIn("ResolveAmbientDurationMinutes", board_cc)
        self.assertIn("ShouldPersistAmbientModeToNvs", board_cc)
        self.assertIn('settings.GetString("ambient_mode", "off")', board_cc)
        self.assertIn('settings.SetString("ambient_mode"', board_cc)
        self.assertIn('"remaining_minutes"', board_cc)


if __name__ == "__main__":
    unittest.main()
