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

static void TestBootWifiProvisioningAlwaysPreserved() {
    for (TouchChatMode mode :
         {TouchChatMode::kShortTap, TouchChatMode::kLongPress, TouchChatMode::kDisabled}) {
        CoreS3TouchGuard guard(mode, 1500);

        // Short tap (450 ms < 500 ms; even after 80 ms debounce confirmation, press
        // duration is 450 ms) during kDeviceStateStarting enters Wi-Fi config.
        assert(guard.Update(1, 100, true) == TouchAction::kNone);
        assert(ReleaseFully(guard, 550, true) == TouchAction::kEnterWifiConfig);

        // Long press (>= 500 ms) during kDeviceStateStarting must NOT toggle chat or enter config.
        assert(guard.Update(1, 1000, true) == TouchAction::kNone);
        assert(guard.Update(1, 3000, true) == TouchAction::kNone);
        assert(ReleaseFully(guard, 3100, true) == TouchAction::kNone);

        // Touch that began in Starting state and released after leaving Starting must not
        // spuriously toggle chat or show hint.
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

int main() {
    TestModeParsingAndClamping();
    TestLongPressWithReleaseDebounceAndHintCooldown();
    TestMultiTouchThumbGlitchVsPalmRejection();
    TestBootWifiProvisioningAlwaysPreserved();
    TestDisabledAndShortTapAndRuntimeSwitch();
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



SOFTWARE_AEC_DIAG_TEST_DRIVER = r"""
#include <cassert>
#include <cmath>
#include <cstdio>
#include <string>
#include <vector>

#include "software_aec_diag.h"

static void GenerateModulatedSignal(std::vector<int16_t>& buf, int sample_rate, int total_ms) {
    const size_t total = static_cast<size_t>(sample_rate) * static_cast<size_t>(total_ms) / 1000;
    buf.resize(total);
    // Speech/music-like bursts with distinct amplitude envelope modulation so
    // 1 kHz envelope cross-correlation has a sharp unique peak.
    uint32_t rng = 0x12345678u;
    const size_t spm = static_cast<size_t>(sample_rate / 1000);
    for (int ms = 0; ms < total_ms; ++ms) {
        // Pseudo-random syllable envelope changing every 20 ms.
        if (ms % 20 == 0) {
            rng = rng * 1664525u + 1013904223u;
        }
        const float env = ((rng >> 24) % 100 < 55) ? (0.25f + 0.75f * (((rng >> 16) & 0xFF) / 255.0f)) : 0.05f;
        for (size_t k = 0; k < spm; ++k) {
            const size_t idx = static_cast<size_t>(ms) * spm + k;
            const float t = static_cast<float>(idx) / static_cast<float>(sample_rate);
            const float carrier = std::sin(2.0f * 3.14159265f * 440.0f * t) +
                                  0.5f * std::sin(2.0f * 3.14159265f * 1100.0f * t);
            buf[idx] = static_cast<int16_t>(std::clamp(env * 8000.0f * carrier, -30000.0f, 30000.0f));
        }
    }
}

static void TestCausalInvertedEchoAndErle() {
    constexpr int kSr = 24000;
    constexpr int kSpMs = kSr / 1000;
    constexpr int kTotalMs = 1300;
    constexpr int kTrueLagMs = 15;  // M lags R by +15 ms (causal!)

    std::vector<int16_t> ref_sig;
    GenerateModulatedSignal(ref_sig, kSr, kTotalMs);
    std::vector<int16_t> mic_sig(ref_sig.size(), 0);
    const size_t lag_samples = static_cast<size_t>(kTrueLagMs * kSpMs);
    for (size_t i = lag_samples; i < ref_sig.size(); ++i) {
        // Polarity-inverted (-0.8x) echo to prove envelope correlation is phase/polarity invariant.
        mic_sig[i] = static_cast<int16_t>(-0.8f * static_cast<float>(ref_sig[i - lag_samples]));
    }
    // Inject 3 clipped samples to verify peak & clip_samples tracking.
    mic_sig[5000] = 32767;
    mic_sig[5001] = -32767;
    mic_sig[5002] = 32720;

    SoftwareAecDiag diag;
    diag.UpdateAfeState(true, true, "SR_LOW_COST(NLP_OFF)");

    const size_t chunk = 240;  // 10 ms @ 24 kHz
    std::vector<int16_t> afe_out(160);  // 10 ms @ 16 kHz, 12 dB (0.25x) residual echo
    bool logged = false;
    for (size_t pos = 0; pos + chunk <= ref_sig.size(); pos += chunk) {
        for (size_t j = 0; j < afe_out.size(); ++j) {
            afe_out[j] = static_cast<int16_t>(mic_sig[pos + (j * 3) / 2] / 4);
        }
        diag.ObserveAfeOutput(afe_out.data(), afe_out.size());
        if (diag.ObserveMicAndRef(mic_sig.data() + pos, ref_sig.data() + pos, chunk, kSr)) {
            logged = true;
        }
    }
    assert(logged);
    auto snap = diag.GetSnapshot();
    assert(snap.active_windows == 1);
    assert(snap.aec_enabled && snap.wakenet_enabled);
    assert(std::string(snap.afe_mode) == "SR_LOW_COST(NLP_OFF)");
    assert(snap.mic_peak >= 32767);
    assert(snap.clip_samples >= 3);
    assert(snap.ref_rms > 1000.0f);
    assert(snap.mic_rms > 800.0f);
    assert(snap.afe_out_rms > 100.0f);
    // 1/4 amplitude => ~12.04 dB ERLE.
    assert(snap.erle_db > 11.0f && snap.erle_db < 13.5f);
    // Estimated causal lag must match +15 ms (+/- 1 ms) with strong correlation.
    assert(snap.est_lag_ms >= kTrueLagMs - 1 && snap.est_lag_ms <= kTrueLagMs + 1);
    assert(snap.corr_peak > 0.85f);

    // Idle silence frames must flip active_playback=false WITHOUT wiping latched metrics!
    std::vector<int16_t> zeros(chunk, 0);
    for (int i = 0; i < 20; ++i) {
        assert(!diag.ObserveMicAndRef(zeros.data(), zeros.data(), chunk, kSr));
    }
    auto snap_idle = diag.GetSnapshot();
    assert(!snap_idle.active_playback);
    assert(snap_idle.active_windows == 1);
    assert(snap_idle.est_lag_ms == snap.est_lag_ms);
    assert(std::fabs(snap_idle.erle_db - snap.erle_db) < 0.01f);
}

static void TestAntiCausalNegativeLagDetection() {
    constexpr int kSr = 24000;
    constexpr int kSpMs = kSr / 1000;
    constexpr int kTotalMs = 1300;
    constexpr int kAntiCausalLeadMs = 10;  // R lags M by 10 ms => est_lag_ms = -10 ms!

    std::vector<int16_t> mic_sig;
    GenerateModulatedSignal(mic_sig, kSr, kTotalMs);
    std::vector<int16_t> ref_sig(mic_sig.size(), 0);
    const size_t delay = static_cast<size_t>(kAntiCausalLeadMs * kSpMs);
    for (size_t i = delay; i < mic_sig.size(); ++i) {
        ref_sig[i] = mic_sig[i - delay];
    }

    SoftwareAecDiag diag;
    const size_t chunk = 240;
    for (size_t pos = 0; pos + chunk <= ref_sig.size(); pos += chunk) {
        diag.ObserveMicAndRef(mic_sig.data() + pos, ref_sig.data() + pos, chunk, kSr);
    }
    auto snap = diag.GetSnapshot();
    assert(snap.active_windows >= 1);
    assert(snap.est_lag_ms >= -kAntiCausalLeadMs - 1 && snap.est_lag_ms <= -kAntiCausalLeadMs + 1);
    assert(snap.corr_peak > 0.85f);
}

int main() {
    TestCausalInvertedEchoAndErle();
    TestAntiCausalNegativeLagDetection();
    {
        // Test compact header formatting (< 120 bytes) and 30s NVS persist throttle.
        constexpr int kSr = 24000;
        std::vector<int16_t> sig;
        GenerateModulatedSignal(sig, kSr, 2600);
        SoftwareAecDiag diag;
        const size_t chunk = 240;
        char hdr[SoftwareAecDiag::kMaxCompactHeaderBytes] = {};
        // Before 1st window completes, no NVS persist.
        assert(!diag.TakePendingNvsSummary(500, 60, 30, hdr, sizeof(hdr)));
        for (size_t pos = 0; pos < 24000; pos += chunk) {
            diag.ObserveMicAndRef(sig.data() + pos, sig.data() + pos, chunk, kSr);
        }
        // First active window completes -> persists immediately.
        assert(diag.TakePendingNvsSummary(1000, 60, 30, hdr, sizeof(hdr)));
        std::string s(hdr);
        assert(s.size() > 20 && s.size() < 120);
        assert(s.find("erle=") == 0);
        assert(s.find(";lag=") != std::string::npos);
        assert(s.find(";gain=30") != std::string::npos);
        assert(s.find(";buf=60") != std::string::npos);
        // Same window does not re-persist.
        assert(!diag.TakePendingNvsSummary(40000, 60, 30, hdr, sizeof(hdr)));
        // Second active window completes -> throttled until >= 30000 ms elapsed.
        for (size_t pos = 24000; pos < 48000; pos += chunk) {
            diag.ObserveMicAndRef(sig.data() + pos, sig.data() + pos, chunk, kSr);
        }
        assert(!diag.TakePendingNvsSummary(30999, 60, 30, hdr, sizeof(hdr)));
        assert(diag.TakePendingNvsSummary(31000, 60, 30, hdr, sizeof(hdr)));
    }
    std::printf("SoftwareAecDiag host tests passed!\n");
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

    def test_software_aec_diag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "test_software_aec_diag.cc"
            exe = Path(tmpdir) / "test_software_aec_diag"
            src.write_text(SOFTWARE_AEC_DIAG_TEST_DRIVER, encoding="utf-8")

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
            self.assertIn("SoftwareAecDiag host tests passed!", run_res.stdout)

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
        self.assertIn("aec_diag_.ObserveMicAndRef(", codec_cc)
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
        self.assertIn("codec_->ObserveAfeOutput(", afe_cc)
        self.assertIn("codec_->UpdateAfeDiagState(", afe_cc)

        board_cc = (CORES3_DIR / "m5stack_core_s3.cc").read_text(encoding="utf-8")
        self.assertIn("self.audio_input.get_aec_diag", board_cc)
        self.assertIn("self.audio_input.set_aec_delay", board_cc)
        self.assertIn("self.audio_input.set_wake_threshold", board_cc)
        self.assertIn("config AFE_WAKENET_PLAYBACK_THRESHOLD_PERCENT", kconfig)
        self.assertRegex(
            kconfig,
            r"config AFE_WAKENET_PLAYBACK_THRESHOLD_PERCENT[\s\S]*?default 52\b",
        )
        ota_cc = (MAIN_DIR / "ota.cc").read_text(encoding="utf-8")
        self.assertIn("X-Aec-Diag", ota_cc)
        self.assertIn("last_aec_diag", ota_cc)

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

        custom_ww = (MAIN_DIR / "audio" / "wake_words" / "custom_wake_word.cc").read_text(
            encoding="utf-8"
        )
        self.assertIn("multinet_ == nullptr", custom_ww)
        self.assertIn("multinet_model_data_ == nullptr", custom_ww)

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

if __name__ == "__main__":
    unittest.main()
