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
                                    bool playback_idle = true, bool voice_detected = false,
                                    bool manual_listen_hold_active = false) {
    AmbientContext ctx;
    ctx.is_idle = true;
    ctx.bilibili_active = bilibili_active;
    ctx.supports_ambient_protocol = true;
    ctx.channel_opened = channel_opened;
    ctx.playback_idle = playback_idle;
    ctx.voice_detected = voice_detected;
    ctx.manual_listen_hold_active = manual_listen_hold_active;
    return ctx;
}

// Helper exercising the default 180 ms local VAD onset debounce before triggering capture.
static AmbientActions ConfirmSpeechOnset(AmbientListenPolicy& policy, int64_t onset_ms,
                                         AmbientContext ctx) {
    auto d0 = policy.OnVadChange(true, onset_ms, ctx);
    assert(!d0.start_audio_capture && !d0.open_channel && !d0.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    assert(policy.ShouldRunFastTimer());
    assert(!policy.IsSessionActive());
    ctx.voice_detected = true;
    auto d1 = policy.OnTick(onset_ms + 120, ctx);
    assert(!d1.start_audio_capture && !d1.open_channel && !d1.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    return policy.OnTick(onset_ms + kAmbientDefaultVadOnsetDebounceMs, ctx);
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
    // Default ring holds 8 frames (480 ms = 300 ms pre-onset + 180 ms onset debounce)
    // so draining after 180 ms onset debounce retains the full 300 ms pre-roll intact.
    assert(kAmbientDefaultPreRollFrames == 8);
    assert(kAmbientDefaultVadOnsetDebounceMs == 180);
    AmbientPreRollRing default_ring;
    assert(default_ring.Capacity() == 8);
    assert(default_ring.Empty());
    // Push 2 old frames + 5 pre-onset frames (300 ms) + 3 onset-debounce frames (180 ms) = 10 frames.
    for (int i = 0; i < 10; ++i) {
        std::vector<int16_t> frame(960, static_cast<int16_t>(100 + i));
        default_ring.Push(std::move(frame));
    }
    assert(default_ring.Size() == 8);
    auto drained_default = default_ring.Drain();
    assert(default_ring.Empty());
    assert(drained_default.size() == 8);
    for (size_t idx = 0; idx < 8; ++idx) {
        assert(drained_default[idx].size() == 960);
        // Frames 2..6 are the full 300 ms pre-onset; frames 7..9 are the 180 ms onset speech.
        assert(drained_default[idx][0] == static_cast<int16_t>(102 + idx));
    }

    // Explicit 5-frame ring still bounds cleanly in chronological order.
    AmbientPreRollRing ring(5);
    assert(ring.Capacity() == 5);
    for (int i = 0; i < 7; ++i) {
        std::vector<int16_t> frame(960, static_cast<int16_t>(200 + i));
        ring.Push(std::move(frame));
    }
    assert(ring.Size() == 5);
    auto drained = ring.Drain();
    assert(drained.size() == 5);
    for (size_t idx = 0; idx < 5; ++idx) {
        assert(drained[idx][0] == static_cast<int16_t>(202 + idx));
    }
}

static void TestVadOnsetDebounceFiltersShortNoiseAndPreservesSpeech() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    auto init = policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);
    assert(init.update_monitoring && init.refresh_status_bar);
    assert(policy.ShouldShowAmbientWakeStatus());
    assert(policy.IsAmbientWakeEnabled());
    assert(!policy.ShouldShowCapturingStatus());

    // 1. Short knock/noise bursts (< 180 ms: 60 ms, 120 ms, 179 ms) are locally discarded
    //    with ZERO open_channel, ZERO start_audio_capture, ZERO send_start_ambient, ZERO cooldown.
    for (int64_t dur : {int64_t{60}, int64_t{120}, int64_t{179}}) {
        const int64_t t0 = 2000 + dur * 10;
        auto s0 = policy.OnVadChange(true, t0, ctx);
        assert(!s0.start_audio_capture && !s0.open_channel && !s0.send_start_ambient);
        assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
        assert(policy.ShouldRunFastTimer());
        assert(policy.IsMonitoringDesired());
        assert(policy.ShouldShowAmbientWakeStatus());
        assert(!policy.ShouldSendAudio() && !policy.ShouldBufferSendAudio());

        AmbientContext speaking_ctx = ctx;
        speaking_ctx.voice_detected = true;
        auto tick = policy.OnTick(t0 + dur - 1, speaking_ctx);
        assert(!tick.start_audio_capture && !tick.open_channel && !tick.send_start_ambient);
        assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);

        auto drop = policy.OnVadChange(false, t0 + dur, ctx);
        assert(!drop.start_audio_capture && !drop.open_channel && !drop.send_start_ambient &&
               !drop.send_stop_listening && !drop.close_channel);
        assert(policy.GetPhase() == AmbientPhase::kMonitoring);
        assert(!policy.ShouldRunFastTimer());
    }

    // 2. If playback_idle flips false (chime) or voice_detected drops before 180 ms, OnTick cancels.
    policy.OnVadChange(true, 10000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    auto chime_ctx = MakeIdleWsCtx(false, false, /*playback_idle=*/false, /*voice_detected=*/true);
    auto c1 = policy.OnTick(10180, chime_ctx);
    assert(!c1.open_channel && !c1.start_audio_capture);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    policy.OnVadChange(true, 11000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    auto dropped_vad_ctx = MakeIdleWsCtx(false, false, true, /*voice_detected=*/false);
    auto c2 = policy.OnTick(11180, dropped_vad_ctx);
    assert(!c2.open_channel && !c2.start_audio_capture);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 3. Sustained speech >= 180 ms promotes cleanly at exact 180 ms (flushing full pre-roll ring).
    auto go = ConfirmSpeechOnset(policy, 12000, ctx);
    assert(go.start_audio_capture && go.open_channel && !go.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kOpeningChannel);

    // 4. Preemption during kOnsetDebouncing never closes an idle keepalive channel.
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 12300, ctx);
    policy.OnServerAmbientResponse("ignore", "too_short", 13000, ctx);
    policy.OnTick(14000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.IsChannelOpenedByAmbient());

    policy.OnVadChange(true, 15000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    auto pre = policy.OnPreempted(15080, ctx);
    assert(!pre.close_channel && !pre.stop_audio_capture && pre.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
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

    // Local VAD detects sustained speech (>= 180 ms) -> buffers pre-roll and silently opens WSS.
    auto a2 = ConfirmSpeechOnset(policy, 2000, ctx);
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
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);

    auto a1 = policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);
    assert(a1.update_monitoring);
    assert(!policy.ShouldShowCapturingStatus());  // Only capture_only shows "采声中".
    assert(policy.ShouldShowAmbientWakeStatus());
    assert(policy.GetStatus(1000).remaining_minutes == 0);

    // Early server wake (SileroVAD triggers while firmware is still streaming).
    auto a2 = ConfirmSpeechOnset(policy, 2000, ctx);
    assert(a2.start_audio_capture && a2.open_channel && !a2.send_start_ambient);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    auto a2b = policy.OnChannelOpenResult(true, 2350, ctx);
    assert(a2b.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);

    auto a3 = policy.OnServerAmbientResponse("wake", "yaya_keyword", 3200, ctx);
    assert(a3.wake_device);
    assert(a3.stop_audio_capture && a3.discard_send_queue && a3.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kWakingUp);
    assert(!policy.IsMonitoringDesired());

    // Device leaves idle (Speaking -> Listening multi-turn).
    AmbientContext speaking_ctx = ctx;
    speaking_ctx.is_idle = false;
    auto a4 = policy.OnEnvironmentChanged(3210, speaking_ctx);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!a4.close_channel);  // Never close active chat WSS!

    // Conversation ends and channel closes -> enters 3000 ms post-close cooldown,
    // then resumes kMonitoring cleanly.
    auto idle_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    auto a5 = policy.OnEnvironmentChanged(25000, idle_ctx);
    assert(!a5.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());
    assert(!policy.ShouldShowAmbientWakeStatus());
    assert(policy.IsAmbientWakeEnabled());  // Keeps awake cat during 3 s post-close cooldown.
    auto a5b = policy.OnTick(28000, idle_ctx);
    assert(a5b.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.ShouldShowAmbientWakeStatus());

    // Second wake via yaya_voice after listen:stop (kAwaitingServer).
    auto a6 = ConfirmSpeechOnset(policy, 29000, idle_ctx);
    assert(a6.open_channel);
    idle_ctx.channel_opened = true;
    idle_ctx.voice_detected = false;  // Speech ended during WSS open!
    auto a7 = policy.OnChannelOpenResult(true, 29500, idle_ctx);
    assert(a7.send_start_ambient);
    // Silence timer must already be armed at 29500 so 30600 triggers listen:stop!
    auto a8 = policy.OnTick(30600, idle_ctx);
    assert(a8.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);

    auto a9 = policy.OnServerAmbientResponse("wake", "yaya_voice", 31100, idle_ctx);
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
    ConfirmSpeechOnset(policy, 128000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 128400, ctx);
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
    ConfirmSpeechOnset(policy, 201000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 201400, ctx);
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
    ConfirmSpeechOnset(policy, 2000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 2400, ctx);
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
    ConfirmSpeechOnset(policy, 2000, ctx);
    auto f1 = policy.OnChannelOpenResult(false, 2500, ctx);
    assert(f1.stop_audio_capture && f1.discard_send_queue);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(5400, ctx);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(5500, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 2. Max segment duration cap (11000 ms) during continuous speech (confirmed at 10180 ms).
    auto o1 = ConfirmSpeechOnset(policy, 10000, ctx);
    assert(o1.open_channel);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    auto o2 = policy.OnChannelOpenResult(true, 10300, ctx);
    assert(o2.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);
    auto t1 = policy.OnTick(21179, ctx);
    assert(!t1.send_stop_listening);
    auto t2 = policy.OnTick(21180, ctx);
    assert(t2.stop_audio_capture && t2.send_stop_listening);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);

    // 3. Missing server response recovers after 8000 ms safety timeout.
    policy.OnTick(29179, ctx);
    assert(policy.GetPhase() == AmbientPhase::kAwaitingServer);
    policy.OnTick(29180, ctx);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(30180, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

static void TestAllServerIgnoreReasonsAndDisconnect() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    const char* reasons[] = {
        "capture_only",      "not_target_speaker", "no_keyword",
        "too_short",         "speaker_not_ready",  "adult_directed",
        "ambient_off",
    };
    int64_t t = 2000;
    bool first = true;
    for (const char* reason : reasons) {
        auto s = ConfirmSpeechOnset(policy, t, ctx);
        if (first) {
            assert(s.open_channel && !s.send_start_ambient);
            ctx.channel_opened = true;
            ctx.voice_detected = true;
            auto opened = policy.OnChannelOpenResult(true, t + 280, ctx);
            assert(opened.send_start_ambient);
            first = false;
        } else {
            assert(s.send_start_ambient && !s.open_channel);
        }
        auto ig = policy.OnServerAmbientResponse("ignore", reason, t + 600, ctx);
        assert(!ig.wake_device && ig.stop_audio_capture && ig.discard_send_queue);
        assert(policy.GetPhase() == AmbientPhase::kCooldown);
        policy.OnTick(t + 1600, ctx);
        assert(policy.GetPhase() == AmbientPhase::kMonitoring);
        t += 3000;
    }

    // Unexpected WSS disconnect mid-stream recovers to cooldown -> monitoring.
    ConfirmSpeechOnset(policy, t, ctx);
    ctx.channel_opened = false;
    auto dc = policy.OnChannelClosed(t + 400, ctx);
    assert(dc.stop_audio_capture && dc.discard_send_queue);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    policy.OnTick(t + 1400, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

static void TestPttHotChannelBlocksAmbientAndResumesAfterCooldown() {
    AmbientListenPolicy policy;
    auto offline_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    auto a0 = policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, offline_ctx);
    assert(a0.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 1. User starts PTT -> preempts ambient, enters Connecting -> Listening (hot WSS open).
    auto ptt_start_ctx = MakeIdleWsCtx(/*channel_opened=*/false, false, true, false,
                                       /*manual_listen_hold_active=*/true);
    auto p0 = policy.OnPreempted(2000, ptt_start_ctx);
    assert(!p0.close_channel && p0.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    AmbientContext listening_ctx;
    listening_ctx.is_idle = false;
    listening_ctx.supports_ambient_protocol = true;
    listening_ctx.channel_opened = true;
    listening_ctx.manual_listen_hold_active = true;
    policy.OnEnvironmentChanged(2200, listening_ctx);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    // 2. User releases PTT (listen:stop -> Idle) while hot WSS stays open awaiting server reply!
    auto hot_idle_ctx = MakeIdleWsCtx(/*channel_opened=*/true);
    auto r1 = policy.OnEnvironmentChanged(5000, hot_idle_ctx);
    assert(!r1.update_monitoring && !r1.open_channel && !r1.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.IsMonitoringDesired());
    assert(!policy.GetStatus(5000).monitoring_now);

    // Room voice while waiting for server reply MUST NEVER trigger mode="ambient"!
    auto v1 = policy.OnVadChange(true, 5300, hot_idle_ctx);
    assert(!v1.start_audio_capture && !v1.open_channel && !v1.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    auto tk1 = policy.OnTick(5800, hot_idle_ctx);
    assert(!tk1.update_monitoring && !tk1.open_channel && !tk1.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    // 3. Server replies (Speaking -> tts:stop -> Idle with hot keepalive WSS still open).
    AmbientContext speaking_ctx = hot_idle_ctx;
    speaking_ctx.is_idle = false;
    policy.OnEnvironmentChanged(6200, speaking_ctx);
    auto r2 = policy.OnEnvironmentChanged(12000, hot_idle_ctx);
    assert(!r2.update_monitoring && !r2.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    auto v2 = policy.OnVadChange(true, 13000, hot_idle_ctx);
    assert(!v2.start_audio_capture && !v2.send_start_ambient && !v2.open_channel);

    // 4. Turn 2 PTT on the warm keepalive channel: OnPreempted is a no-op (never closes WSS).
    auto p2 = policy.OnPreempted(15000, hot_idle_ctx);
    assert(!p2.close_channel && !p2.update_monitoring);

    // 5. Server eventually closes idle hot WSS at 30000 ms -> enters 3000 ms silent cooldown!
    auto dc = policy.OnChannelClosed(30000, offline_ctx);
    assert(!dc.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());
    assert(!policy.GetStatus(30000).monitoring_now);
    assert(policy.ShouldRunFastTimer());

    // Before 3000 ms elapses, VAD and ticks stay suspended.
    auto v3 = policy.OnVadChange(true, 31500, offline_ctx);
    assert(!v3.start_audio_capture && !v3.open_channel && !v3.send_start_ambient);
    auto tk2 = policy.OnTick(32999, offline_ctx);
    assert(!tk2.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());

    // At 33000 ms (>= 3000 ms post-close cooldown), ambient resumes monitoring cleanly!
    auto tk3 = policy.OnTick(33000, offline_ctx);
    assert(tk3.update_monitoring && tk3.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.IsMonitoringDesired());

    // Offline speech (>= 180 ms) now opens a fresh ambient channel cleanly.
    auto v4 = ConfirmSpeechOnset(policy, 34000, offline_ctx);
    assert(v4.start_audio_capture && v4.open_channel && !v4.send_start_ambient);
}

static void TestCloseDuringSpeakingAndManualHoldSuppression() {
    AmbientListenPolicy policy;
    auto offline_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kCaptureOnly, 60, 1000, offline_ctx);
    assert(policy.ShouldShowCapturingStatus());

    // Enter Speaking on a conversation channel.
    AmbientContext speaking_ctx;
    speaking_ctx.is_idle = false;
    speaking_ctx.supports_ambient_protocol = true;
    speaking_ctx.channel_opened = true;
    policy.OnEnvironmentChanged(2000, speaking_ctx);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.ShouldShowCapturingStatus());

    // Channel closes while still in Speaking at 10000 ms; Idle arrives 10 ms later.
    speaking_ctx.channel_opened = false;
    policy.OnChannelClosed(10000, speaking_ctx);
    auto idle_enter = policy.OnEnvironmentChanged(10010, offline_ctx);
    assert(!idle_enter.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());
    assert(!policy.ShouldShowCapturingStatus());  // Must not show "采声中" during suspended cooldown.

    // Still suspended at 12999 ms, resumes at 13000 ms.
    assert(!policy.OnTick(12999, offline_ctx).update_monitoring);
    auto resumed = policy.OnTick(13000, offline_ctx);
    assert(resumed.update_monitoring && resumed.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.ShouldShowCapturingStatus());

    // If user starts holding PTT while ambient is opening WSS, OnChannelOpenResult
    // MUST refuse to start ambient streaming and MUST NOT close the freshly opened WSS.
    auto open_act = ConfirmSpeechOnset(policy, 15000, offline_ctx);
    assert(open_act.open_channel);
    auto ptt_hold_ctx = MakeIdleWsCtx(/*channel_opened=*/true, false, true, true,
                                      /*manual_listen_hold_active=*/true);
    auto res = policy.OnChannelOpenResult(true, 15400, ptt_hold_ctx);
    assert(!res.send_start_ambient && !res.close_channel);
    assert(res.stop_audio_capture && res.discard_send_queue && res.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.IsChannelOpenedByAmbient());
}

static void TestAmbientKeepaliveNoStaleTimestampAndWarmHandoff() {
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    // 1. Ambient opens WSS #1, receives ignore at t=5000, releases keepalive at t=50000.
    ConfirmSpeechOnset(policy, 2000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 2400, ctx);
    policy.OnServerAmbientResponse("ignore", "not_target_speaker", 5000, ctx);
    policy.OnTick(6000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.IsChannelOpenedByAmbient());

    auto ka = policy.OnTick(50000, ctx);
    assert(ka.close_channel);
    assert(!policy.IsChannelOpenedByAmbient());

    // Synchronous/queued OnChannelClosed from ambient self-close must NOT arm external cooldown.
    ctx.channel_opened = false;
    auto self_dc = policy.OnChannelClosed(50001, ctx);
    assert(!self_dc.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 2. 100 s later (t=150000), ambient opens WSS #2 -> last_activity_ms_ must be fresh!
    auto open2 = ConfirmSpeechOnset(policy, 150000, ctx);
    assert(open2.open_channel);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    auto res2 = policy.OnChannelOpenResult(true, 150400, ctx);
    assert(res2.send_start_ambient);
    policy.OnServerAmbientResponse("ignore", "no_keyword", 152000, ctx);
    policy.OnTick(153000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(!policy.OnTick(153500, ctx).close_channel);

    // 3. PTT preempts while ambient is silently kMonitoring on WSS #2 -> keeps WSS open (0 ms!)
    //    and hands ownership to external conversation so returning to Idle does NOT hijack it.
    auto handoff = policy.OnPreempted(160000, ctx);
    assert(!handoff.close_channel && handoff.update_monitoring);
    assert(!policy.IsChannelOpenedByAmbient());
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    auto back_idle_hot = policy.OnEnvironmentChanged(165000, ctx);
    assert(!back_idle_hot.update_monitoring && !back_idle_hot.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.OnVadChange(true, 165500, ctx).send_start_ambient);

    // Once that handed-off conversation channel closes, enforce 3000 ms cooldown.
    ctx.channel_opened = false;
    policy.OnChannelClosed(180000, ctx);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());
    assert(policy.OnTick(183000, ctx).update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 4. Preempt during active ambient streaming (sets close_channel=true); even if the
    //    superseded OnChannelClosed never reaches the policy because PTT bumped generation
    //    and entered Connecting, the subsequent PTT channel close must STILL enforce 3000 ms cooldown.
    ConfirmSpeechOnset(policy, 190000, ctx);
    ctx.channel_opened = true;
    ctx.voice_detected = true;
    policy.OnChannelOpenResult(true, 190350, ctx);
    assert(policy.GetPhase() == AmbientPhase::kStreaming);
    auto preempt_active = policy.OnPreempted(190500, ctx);
    assert(preempt_active.close_channel);

    // Superseded ambient OnChannelClosed is skipped; PTT moves to Connecting/Listening then Idle.
    AmbientContext ptt_connecting = ctx;
    ptt_connecting.is_idle = false;
    ptt_connecting.channel_opened = false;
    policy.OnEnvironmentChanged(190505, ptt_connecting);
    ptt_connecting.channel_opened = true;
    policy.OnEnvironmentChanged(191200, ptt_connecting);

    // PTT releases to Idle (hot WSS open) -> ambient stays Inactive.
    auto ptt_hot_idle = MakeIdleWsCtx(/*channel_opened=*/true);
    policy.OnEnvironmentChanged(194000, ptt_hot_idle);
    assert(policy.GetPhase() == AmbientPhase::kInactive);
    assert(!policy.IsMonitoringDesired());

    // PTT hot WSS closes at 210000 -> MUST enforce full 3000 ms post-close cooldown!
    auto ptt_offline = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.OnChannelClosed(210000, ptt_offline);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(!policy.IsMonitoringDesired());
    assert(!policy.OnTick(212999, ptt_offline).update_monitoring);
    assert(policy.OnTick(213000, ptt_offline).update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

static void TestIdleExternalChannelReclaimAndRecovery() {
    // 1. Default non-PTT mode (music_interrupt_only / disabled / long_press): 3,000 ms grace.
    AmbientListenPolicy policy;
    auto offline_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, offline_ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Simulate non-ambient conversation/PTT channel left hot after tts:stop -> Idle.
    auto hot_busy_ctx = MakeIdleWsCtx(/*channel_opened=*/true);
    hot_busy_ctx.idle_busy = true;
    hot_busy_ctx.idle_external_channel_grace_ms = 3000;
    policy.OnEnvironmentChanged(2000, hot_busy_ctx);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    // While idle_busy == true (awaiting ASR/LLM/MCP), MUST NOT close even after 10 s!
    assert(!policy.OnTick(5000, hot_busy_ctx).close_channel);
    assert(!policy.OnTick(12000, hot_busy_ctx).close_channel);

    // While playback_idle == false (TTS draining), MUST NOT close even after 10 s!
    auto hot_draining_ctx = hot_busy_ctx;
    hot_draining_ctx.idle_busy = false;
    hot_draining_ctx.playback_idle = false;
    policy.OnEnvironmentChanged(12500, hot_draining_ctx);
    assert(!policy.OnTick(22500, hot_draining_ctx).close_channel);

    // While manual_listen_hold_active == true, MUST NOT close!
    auto hot_hold_ctx = hot_draining_ctx;
    hot_hold_ctx.playback_idle = true;
    hot_hold_ctx.manual_listen_hold_active = true;
    policy.OnEnvironmentChanged(23000, hot_hold_ctx);
    assert(!policy.OnTick(33000, hot_hold_ctx).close_channel);

    // Once truly idle (not busy, playback drained, no hold), 3,000 ms grace begins.
    auto hot_idle_ctx = MakeIdleWsCtx(/*channel_opened=*/true);
    hot_idle_ctx.idle_busy = false;
    hot_idle_ctx.playback_idle = true;
    hot_idle_ctx.idle_external_channel_grace_ms = 3000;
    policy.OnEnvironmentChanged(40000, hot_idle_ctx);
    assert(!policy.OnTick(42999, hot_idle_ctx).close_channel);

    // If MCP tool starts at 42500 ms (idle_busy=true), grace timer MUST reset!
    hot_busy_ctx.idle_busy = true;
    policy.OnEnvironmentChanged(42500, hot_busy_ctx);
    assert(!policy.OnTick(44000, hot_busy_ctx).close_channel);
    policy.OnEnvironmentChanged(45000, hot_idle_ctx);
    assert(!policy.OnTick(47999, hot_idle_ctx).close_channel);

    // At exactly 48000 ms (3,000 ms of true idle), policy actively closes the idle hot channel!
    auto reclaim = policy.OnTick(48000, hot_idle_ctx);
    assert(reclaim.close_channel);

    // OnChannelClosed immediately recovers to kMonitoring with ZERO redundant 3 s cooldown!
    auto recovered = policy.OnChannelClosed(48005, offline_ctx);
    assert(recovered.update_monitoring && recovered.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.IsMonitoringDesired());

    // Speech onset immediately opens a fresh ambient channel cleanly.
    auto wake_try = ConfirmSpeechOnset(policy, 49000, offline_ctx);
    assert(wake_try.start_audio_capture && wake_try.open_channel);

    // 2. Push-to-talk mode with ambient_wake enabled: 15,000 ms grace (not 120 s lockout!).
    AmbientListenPolicy ptt_policy;
    ptt_policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, offline_ctx);
    auto ptt_hot_ctx = MakeIdleWsCtx(/*channel_opened=*/true);
    ptt_hot_ctx.idle_busy = false;
    ptt_hot_ctx.playback_idle = true;
    ptt_hot_ctx.idle_external_channel_grace_ms = 15000;
    ptt_policy.OnEnvironmentChanged(10000, ptt_hot_ctx);
    assert(!ptt_policy.OnTick(13000, ptt_hot_ctx).close_channel);
    assert(!ptt_policy.OnTick(24999, ptt_hot_ctx).close_channel);
    auto ptt_reclaim = ptt_policy.OnTick(25000, ptt_hot_ctx);
    assert(ptt_reclaim.close_channel);
    auto ptt_rec = ptt_policy.OnChannelClosed(25005, offline_ctx);
    assert(ptt_rec.update_monitoring && ptt_rec.refresh_status_bar);
    assert(ptt_policy.GetPhase() == AmbientPhase::kMonitoring);

    // 3. When ambient mode is kOff, policy MUST NEVER close an open external channel.
    AmbientListenPolicy off_policy;
    assert(off_policy.GetMode() == AmbientMode::kOff);
    off_policy.OnEnvironmentChanged(1000, hot_idle_ctx);
    assert(!off_policy.OnTick(100000, hot_idle_ctx).close_channel);
}

static void TestBilibiliNaturalFinishAndInterruptMusicRecovery() {
    AmbientListenPolicy policy;
    auto offline_ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, offline_ctx);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Scenario A: Bilibili starts after conversation tts:stop closes WS; song finishes naturally
    // 60 s later -> immediate zero-delay recovery to ambient_wake kMonitoring!
    auto bili_hot = MakeIdleWsCtx(/*channel_opened=*/true, /*bilibili_active=*/true);
    auto s1 = policy.OnEnvironmentChanged(5000, bili_hot);
    assert(s1.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    auto bili_offline = MakeIdleWsCtx(/*channel_opened=*/false, /*bilibili_active=*/true);
    policy.OnChannelClosed(5500, bili_offline);
    assert(policy.GetPhase() == AmbientPhase::kInactive);

    auto nat_finish = policy.OnEnvironmentChanged(65500, offline_ctx);
    assert(nat_finish.update_monitoring && nat_finish.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
    assert(policy.IsMonitoringDesired());

    // Scenario B: kInterruptMusic stops Bilibili early (only 1 s after tts:stop closed WS) ->
    // observes remaining 2 s post-close cooldown with fast timer armed, then auto-recovers!
    policy.OnEnvironmentChanged(70000, bili_hot);
    policy.OnChannelClosed(70500, bili_offline);
    auto early_stop = policy.OnEnvironmentChanged(71500, offline_ctx);
    assert(!early_stop.update_monitoring);
    assert(policy.GetPhase() == AmbientPhase::kCooldown);
    assert(policy.ShouldRunFastTimer());
    assert(!policy.OnTick(73499, offline_ctx).update_monitoring);
    auto early_rec = policy.OnTick(73500, offline_ctx);
    assert(early_rec.update_monitoring && early_rec.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // Scenario C: kInterruptMusic stops Bilibili > 3 s after tts:stop while stray hot WS remained
    // open -> reclaims stray WS after 3 s grace and immediately restores kMonitoring!
    policy.OnEnvironmentChanged(80000, bili_hot);
    auto stray_hot_idle = MakeIdleWsCtx(/*channel_opened=*/true, /*bilibili_active=*/false);
    stray_hot_idle.idle_external_channel_grace_ms = 3000;
    policy.OnEnvironmentChanged(90000, stray_hot_idle);
    assert(!policy.OnTick(92999, stray_hot_idle).close_channel);
    assert(policy.OnTick(93000, stray_hot_idle).close_channel);
    auto stray_rec = policy.OnChannelClosed(93005, offline_ctx);
    assert(stray_rec.update_monitoring && stray_rec.refresh_status_bar);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);
}

static void TestOnsetEnergyGateAndZeroDurationRegression() {
    // 1. ComputePcmFrameRms accuracy and overflow safety.
    assert(ComputePcmFrameRms(nullptr, 0) == 0);
    std::vector<int16_t> silence(960, 0);
    assert(ComputePcmFrameRms(silence.data(), silence.size()) == 0);
    std::vector<int16_t> low_hum(960, 90);
    assert(ComputePcmFrameRms(low_hum.data(), low_hum.size()) == 90);
    assert(ComputePcmFrameRms(low_hum.data(), low_hum.size()) < kAmbientDefaultMinOnsetRms);
    std::vector<int16_t> soft_speech(960, 420);
    assert(ComputePcmFrameRms(soft_speech.data(), soft_speech.size()) == 420);
    assert(ComputePcmFrameRms(soft_speech.data(), soft_speech.size()) >= kAmbientDefaultMinOnsetRms);
    std::vector<int16_t> extreme(960, static_cast<int16_t>(-32768));
    assert(ComputePcmFrameRms(extreme.data(), extreme.size()) == 32768);

    // 2. AmbientPreRollRing recent RMS sliding window & reset on Drain/Clear.
    AmbientPreRollRing ring(8);
    assert(ring.MaxRecentRms() == 0);
    assert(!ring.HasRecentSpeechEnergy());
    ring.Push(std::vector<int16_t>(960, 500));
    assert(ring.HasRecentSpeechEnergy());
    for (int i = 0; i < 4; ++i) {
        ring.Push(std::vector<int16_t>(960, 60));
    }
    // Speech frame aged outside the 4-frame (240 ms) onset window.
    assert(ring.MaxRecentRms(4) == 60);
    assert(!ring.HasRecentSpeechEnergy());
    ring.Push(std::vector<int16_t>(960, 300));
    assert(ring.MaxRecentRms(4) == 300);
    assert(ring.HasRecentSpeechEnergy());
    auto drained = ring.Drain();
    assert(drained.size() == 6);
    assert(ring.MaxRecentRms() == 0);
    assert(!ring.HasRecentSpeechEnergy());

    // 3. Low-energy room hum (ambient_onset_has_energy=false) with persistent VAD_SPEECH for
    //    2.5 s MUST NOT open channel or send listen:start(ambient) (prevents duration_s=0.00).
    AmbientListenPolicy policy;
    auto ctx = MakeIdleWsCtx(/*channel_opened=*/false);
    policy.SetMode(AmbientMode::kAmbientWake, 0, 1000, ctx);

    ctx.voice_detected = true;
    ctx.ambient_onset_has_energy = false;
    auto v0 = policy.OnVadChange(true, 2000, ctx);
    assert(!v0.open_channel && !v0.start_audio_capture && !v0.send_start_ambient);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    for (int64_t t = 2060; t <= 4500; t += 60) {
        auto tk = policy.OnTick(t, ctx);
        assert(!tk.open_channel && !tk.start_audio_capture && !tk.send_start_ambient);
        assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);
    }
    // When hum stops, cleanly returns to kMonitoring with ZERO cooldown penalty!
    ctx.voice_detected = false;
    auto v_end = policy.OnVadChange(false, 4560, ctx);
    assert(!v_end.send_stop_listening && !v_end.close_channel);
    assert(policy.GetPhase() == AmbientPhase::kMonitoring);

    // 4. Soft speech arriving after brief low-energy rustle immediately triggers capture on the
    //    next tick once ambient_onset_has_energy flips true, without waiting for VAD to reset!
    ctx.voice_detected = true;
    ctx.ambient_onset_has_energy = false;
    policy.OnVadChange(true, 5000, ctx);
    assert(!policy.OnTick(5240, ctx).open_channel);
    assert(policy.GetPhase() == AmbientPhase::kOnsetDebouncing);

    ctx.ambient_onset_has_energy = true;
    auto speech_go = policy.OnTick(5300, ctx);
    assert(speech_go.start_audio_capture && speech_go.open_channel);
    assert(policy.GetPhase() == AmbientPhase::kOpeningChannel);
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
    } else if (std::strcmp(name, "ptt_hot_channel") == 0) {
        TestPttHotChannelBlocksAmbientAndResumesAfterCooldown();
    } else if (std::strcmp(name, "close_speaking_hold") == 0) {
        TestCloseDuringSpeakingAndManualHoldSuppression();
    } else if (std::strcmp(name, "keepalive_handoff") == 0) {
        TestAmbientKeepaliveNoStaleTimestampAndWarmHandoff();
    } else if (std::strcmp(name, "onset_debounce") == 0) {
        TestVadOnsetDebounceFiltersShortNoiseAndPreservesSpeech();
    } else if (std::strcmp(name, "idle_ext_reclaim") == 0) {
        TestIdleExternalChannelReclaimAndRecovery();
    } else if (std::strcmp(name, "bilibili_recovery") == 0) {
        TestBilibiliNaturalFinishAndInterruptMusicRecovery();
    } else if (std::strcmp(name, "onset_energy_gate") == 0) {
        TestOnsetEnergyGateAndZeroDurationRegression();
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
                "-std=c++23",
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

    def test_ptt_hot_channel_blocks_ambient_and_resumes_after_cooldown(self):
        self._run_case("ptt_hot_channel")

    def test_close_during_speaking_and_manual_hold_suppression(self):
        self._run_case("close_speaking_hold")

    def test_ambient_keepalive_no_stale_timestamp_and_warm_handoff(self):
        self._run_case("keepalive_handoff")

    def test_vad_onset_debounce_filters_short_noise_and_preserves_preroll(self):
        self._run_case("onset_debounce")

    def test_idle_external_channel_reclaim_3s_default_and_15s_ptt(self):
        self._run_case("idle_ext_reclaim")

    def test_bilibili_natural_finish_and_touch_interrupt_recover_ambient(self):
        self._run_case("bilibili_recovery")

    def test_onset_energy_gate_prevents_zero_duration_ambient_uploads(self):
        self._run_case("onset_energy_gate")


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

        # Silent ambient standby stores PCM pre-roll without touching encode/send queues,
        # tracks recent onset RMS energy, resets Opus encoder on fresh streaming, and drops 0-byte frames.
        self.assertIn("ambient_preroll_ring_.Push(std::move(data));", as_cc)
        self.assertIn("ambient_preroll_flush_queue_", as_cc)
        self.assertIn("ambient_recent_max_rms_", as_cc)
        self.assertIn("HasAmbientOnsetEnergy", as_h)
        self.assertIn("esp_opus_enc_reset(opus_encoder_);", as_cc)
        self.assertIn("if (out.encoded_bytes > 0)", as_cc)
        self.assertIn("audio_send_queue_.clear();", as_cc)

        afe_cc = (AUDIO_DIR / "engines" / "afe_audio_engine.cc").read_text(encoding="utf-8")
        self.assertIn("CONFIG_CORES3_DEFAULT_AMBIENT_WAKE", afe_cc)
        self.assertIn("afe_config->vad_mode = VAD_MODE_2;", afe_cc)
        self.assertIn("afe_config->vad_min_speech_ms = 160;", afe_cc)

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
        self.assertEqual(zh_lang["strings"].get("AMBIENT_WAKE"), "倾听中")
        self.assertEqual(en_lang["strings"].get("AMBIENT_WAKE"), "Listening")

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

        # Status bar micro-hint in idle capture_only & ambient_wake modes and silent connect guard.
        self.assertIn("Lang::Strings::AMBIENT_CAPTURING", app_cc)
        self.assertIn("Lang::Strings::AMBIENT_WAKE", app_cc)
        self.assertIn("ambient_silent_opening_", app_cc)
        self.assertIn("audio_channel_generation_", app_cc)
        self.assertIn("closed_while_idle", app_cc)
        self.assertIn("ctx.manual_listen_hold_active", app_cc)
        self.assertIn("ambient_policy_.IsChannelOpenedByAmbient()", app_cc)

        # ContinueAmbientOpenAudioChannel must never hijack an already-opened channel
        # or send mode="ambient" if PTT/WakeWord arrived during the handshake.
        cont_match = re.search(
            r"void Application::ContinueAmbientOpenAudioChannel\(\)\s*\{.*?\n\}",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(cont_match)
        cont_body = cont_match.group(0)
        self.assertIn("protocol_->IsAudioChannelOpened()", cont_body)
        self.assertIn("has_pending_preemption()", cont_body)

        # HandleStopListeningEvent must keep the open WebSocket hot (never close it);
        # idle non-ambient channel reclaim runs via AmbientListenPolicy once idle & not busy.
        stop_match = re.search(
            r"void Application::HandleStopListeningEvent\(\)\s*\{.*?\n\}",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(stop_match)
        self.assertNotIn("CloseAudioChannel(", stop_match.group(0))
        self.assertIn("ctx.idle_busy = IsIdleBusy();", app_cc)
        self.assertIn("ctx.idle_external_channel_grace_ms =", app_cc)
        self.assertIn("ctx.ambient_onset_has_energy = audio_service_.HasAmbientOnsetEnergy();", app_cc)
        self.assertIn("SetIdleExternalChannelGraceMs(", app_cc)
        self.assertIn("still_inactive_session = !ambient_policy_.IsSessionActive();", app_cc)

    def test_cores3_registers_ambient_mcp_tools_with_nvs_privacy_guard(self):
        board_cc = (CORES3_DIR / "m5stack_core_s3.cc").read_text(encoding="utf-8")
        self.assertIn('"self.audio_input.get_ambient_mode"', board_cc)
        self.assertIn('"self.audio_input.set_ambient_mode"', board_cc)
        self.assertIn("ResolveAmbientDurationMinutes", board_cc)
        self.assertIn("ShouldPersistAmbientModeToNvs", board_cc)
        self.assertIn("CONFIG_CORES3_DEFAULT_AMBIENT_WAKE", board_cc)
        self.assertIn('kDefaultAmbientMode = "ambient_wake"', board_cc)
        self.assertIn('settings.GetString("ambient_mode", "")', board_cc)
        self.assertIn('settings.SetString("ambient_mode"', board_cc)
        self.assertIn('"remaining_minutes"', board_cc)


if __name__ == "__main__":
    unittest.main()
