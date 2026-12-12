import os
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BILIBILI_DIR = ROOT / "main" / "bilibili"


TEST_DRIVER = r"""
#include <atomic>
#include <cassert>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <expected>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "audio_service.h"
#include "external_mcp_client.h"
#include "media_player.h"
#include "playback_controller.h"

// ---- Lightweight host mocks ----

struct MockEspTimer {
    esp_timer_cb_t cb = nullptr;
    void* arg = nullptr;
    std::string name;
    bool running = false;
    int64_t timeout_us = 0;
};

static std::mutex g_timer_mu;
static std::vector<MockEspTimer*> g_timers;

esp_err_t esp_timer_create(const esp_timer_create_args_t* args, esp_timer_handle_t* out) {
    auto* t = new MockEspTimer{args->callback, args->arg, args->name ? args->name : "", false, 0};
    std::lock_guard<std::mutex> lock(g_timer_mu);
    g_timers.push_back(t);
    *out = t;
    return ESP_OK;
}
esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t timeout_us) {
    std::lock_guard<std::mutex> lock(g_timer_mu);
    h->running = true;
    h->timeout_us = static_cast<int64_t>(timeout_us);
    return ESP_OK;
}
esp_err_t esp_timer_stop(esp_timer_handle_t h) {
    std::lock_guard<std::mutex> lock(g_timer_mu);
    h->running = false;
    return ESP_OK;
}
esp_err_t esp_timer_delete(esp_timer_handle_t h) {
    {
        std::lock_guard<std::mutex> lock(g_timer_mu);
        for (auto it = g_timers.begin(); it != g_timers.end(); ++it) {
            if (*it == h) {
                g_timers.erase(it);
                break;
            }
        }
    }
    delete h;
    return ESP_OK;
}

static MockEspTimer* FindTimer(const std::string& name) {
    std::lock_guard<std::mutex> lock(g_timer_mu);
    for (auto* t : g_timers) {
        if (t->name == name) return t;
    }
    return nullptr;
}

static std::vector<std::thread> g_threads;
BaseType_t xTaskCreate(TaskFunction_t fn, const char*, uint32_t, void* arg, UBaseType_t,
                       TaskHandle_t* out) {
    g_threads.emplace_back([fn, arg]() { fn(arg); });
    if (out) *out = reinterpret_cast<TaskHandle_t>(1);
    return pdPASS;
}
void vTaskDelete(TaskHandle_t) {}

struct Harness {
    std::mutex mu;
    int reset_decoder_calls = 0;
    int resolve_calls = 0;
    int prepare_calls = 0;
    int media_stop_calls = 0;
    int set_output_true_calls = 0;
    int set_output_false_calls = 0;
    bool next_prepare_succeeds = true;
    std::string last_prepared_url;
    uint32_t last_prepared_gen = 0;
    MediaPlayer::FinishedCallback last_finished_cb;
    std::string next_resolve_url = "https://music.example.com/v1/play/tok-1";
    std::string next_resolve_media_id = "BV1test:1";
    std::string next_resolve_title = "棒棒糖";

    void Reset() {
        std::lock_guard<std::mutex> lock(mu);
        reset_decoder_calls = 0;
        resolve_calls = 0;
        prepare_calls = 0;
        media_stop_calls = 0;
        set_output_true_calls = 0;
        set_output_false_calls = 0;
        next_prepare_succeeds = true;
        last_prepared_url.clear();
        last_prepared_gen = 0;
        last_finished_cb = nullptr;
    }
};

static Harness g_h;

void AudioService::ResetDecoder() {
    std::lock_guard<std::mutex> lock(g_h.mu);
    ++g_h.reset_decoder_calls;
}

ExternalMcpClient::ExternalMcpClient(std::string endpoint, std::string media_url_prefix,
                                     std::string bearer_token)
    : endpoint_(std::move(endpoint)),
      media_url_prefix_(std::move(media_url_prefix)),
      bearer_token_(std::move(bearer_token)) {}

std::expected<void, std::string> ExternalMcpClient::PrewarmSession(const CancellationCheck&) {
    return {};
}
void ExternalMcpClient::ResetSession() {}

std::expected<BilibiliAudioDescriptor, std::string> ExternalMcpClient::ResolveBilibiliAudio(
    const std::string&, int, const CancellationCheck&) {
    std::lock_guard<std::mutex> lock(g_h.mu);
    ++g_h.resolve_calls;
    BilibiliAudioDescriptor d;
    d.media_id = g_h.next_resolve_media_id;
    d.title = g_h.next_resolve_title;
    d.duration_seconds = 140;
    d.playback_url = g_h.next_resolve_url;
    d.sample_rate = 48000;
    return d;
}

MediaPlayer::MediaPlayer(AudioService& audio_service) : audio_service_(audio_service) {}
MediaPlayer::~MediaPlayer() { Stop(); }

bool MediaPlayer::Prepare(std::string audio_url, std::string, uint32_t playback_id,
                          BufferedCallback, FinishedCallback finished_callback) {
    std::lock_guard<std::mutex> lock(g_h.mu);
    ++g_h.prepare_calls;
    g_h.last_prepared_url = audio_url;
    g_h.last_prepared_gen = playback_id;
    g_h.last_finished_cb = finished_callback;
    if (!g_h.next_prepare_succeeds) {
        return false;
    }
    active_ = true;
    return true;
}

void MediaPlayer::SetOutputEnabled(uint32_t, bool enabled) {
    std::lock_guard<std::mutex> lock(g_h.mu);
    if (enabled) {
        ++g_h.set_output_true_calls;
    } else {
        ++g_h.set_output_false_calls;
    }
}

void MediaPlayer::Stop() {
    std::lock_guard<std::mutex> lock(g_h.mu);
    ++g_h.media_stop_calls;
    active_ = false;
}

void MediaPlayer::OnAudioOutputDrained() {}
bool MediaPlayer::IsActive() const { return active_; }

static void JoinThreads() {
    for (auto& t : g_threads) {
        if (t.joinable()) t.join();
    }
    g_threads.clear();
}

static const std::string kEp = "https://music.example.com/mcp";
static const std::string kPrefix = "https://music.example.com/v1/play/";
static const std::string kTok = "0123456789abcdef0123456789abcdef0123456789abcdef";

// Test 1: Official backend real timeline: speaking -> self.bilibili.play -> intro TTS -> tts:stop -> drain -> open stream
static void TestDeferredOpenDuringOfficialSpeaking() {
    g_h.Reset();
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool completed = false;
        bool ready_called = false;
        BilibiliPlaybackReady ready_out;

        ctrl.SetReadyCallback([&](const BilibiliPlaybackReady& r) {
            std::lock_guard<std::mutex> l(cb_mu);
            ready_called = true;
            ready_out = r;
        });

        auto req = ctrl.RequestPlayback("棒棒糖", 1, /*server_audio_active=*/true,
                                        [&](std::expected<BilibiliPlaybackReady, std::string> res) {
                                            assert(res.has_value());
                                            std::lock_guard<std::mutex> l(cb_mu);
                                            completed = true;
                                            cb_cv.notify_all();
                                        });
        assert(req.has_value());

        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return completed; }));
            assert(ready_called);
            assert(ready_out.title == "棒棒糖");
        }

        // CRITICAL INVARIANTS while official intro TTS is speaking:
        // 1. ResetDecoder was NEVER called (no truncation of transition sentence!)
        // 2. MediaPlayer::Prepare was NEVER called (0 concurrent TLS / 0 Wi-Fi RX buffer pinning!)
        // 3. IsActive() is true (keeps "music" emotion), while IsPlaying() is false (touch must NOT interrupt intro TTS!)
        assert(g_h.reset_decoder_calls == 0);
        assert(g_h.resolve_calls == 1);
        assert(g_h.prepare_calls == 0);
        assert(g_h.set_output_true_calls == 0);
        assert(ctrl.IsActive());
        assert(!ctrl.IsPlaying());

        // Server sends tts:stop, audio still draining -> still do NOT open stream yet!
        ctrl.OnServerTtsStopped();
        assert(g_h.prepare_calls == 0);
        assert(ctrl.IsActive());
        assert(!ctrl.IsPlaying());

        // Intro TTS drains -> NOW open GET /v1/play/ and enable output immediately!
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 1);
        assert(g_h.last_prepared_url == g_h.next_resolve_url);
        assert(g_h.set_output_true_calls == 1);
        assert(ctrl.IsActive());
        assert(ctrl.IsPlaying());

        // Stopping playback immediately clears both IsPlaying() and IsActive().
        assert(ctrl.Stop());
        assert(!ctrl.IsPlaying());
        assert(!ctrl.IsActive());
    }
    JoinThreads();
}

// Test 2: Non-speaking call -> 4s grace window -> TTS arrives -> waits -> opens after drain
static void TestGraceWindowThenServerTtsDelaysOpen() {
    g_h.Reset();
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool completed = false;
        auto req = ctrl.RequestPlayback("歌", 1, /*server_audio_active=*/false,
                                        [&](std::expected<BilibiliPlaybackReady, std::string> res) {
                                            assert(res.has_value());
                                            std::lock_guard<std::mutex> l(cb_mu);
                                            completed = true;
                                            cb_cv.notify_all();
                                        });
        assert(req.has_value());
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return completed; }));
        }

        assert(g_h.reset_decoder_calls == 1);
        assert(g_h.prepare_calls == 0);
        auto* out_timer = FindTimer("bili_output");
        assert(out_timer != nullptr && out_timer->running);
        assert(out_timer->timeout_us == 4000LL * 1000);

        // Confirmation TTS starts -> cancels grace timer, still 0 Prepare calls
        assert(ctrl.OnServerTtsStarted());
        assert(!out_timer->running);
        assert(g_h.prepare_calls == 0);

        ctrl.OnServerTtsStopped();
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 1);
        assert(g_h.set_output_true_calls == 1);
    }
    JoinThreads();
}

// Test 3: Non-speaking call with NO confirmation TTS -> grace timer fires -> opens stream
static void TestGraceTimerFiresOpensStreamWhenNoTts() {
    g_h.Reset();
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool completed = false;
        auto req = ctrl.RequestPlayback("歌", 1, /*server_audio_active=*/false,
                                        [&](std::expected<BilibiliPlaybackReady, std::string> res) {
                                            assert(res.has_value());
                                            std::lock_guard<std::mutex> l(cb_mu);
                                            completed = true;
                                            cb_cv.notify_all();
                                        });
        assert(req.has_value());
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return completed; }));
        }

        assert(g_h.prepare_calls == 0);
        assert(ctrl.IsActive());
        assert(!ctrl.IsPlaying());
        auto* out_timer = FindTimer("bili_output");
        assert(out_timer != nullptr && out_timer->running);
        out_timer->cb(out_timer->arg);
        assert(g_h.prepare_calls == 1);
        assert(g_h.set_output_true_calls == 1);
        assert(ctrl.IsPlaying());
        // If server TTS interrupts playing music, IsPlaying() drops to false immediately.
        assert(ctrl.OnServerTtsStarted());
        assert(!ctrl.IsPlaying());
        assert(ctrl.IsActive());
    }
    JoinThreads();
}

// Test 4: Stop() during deferred wait cancels cleanly and NEVER opens stale URL
static void TestStopDuringDeferredWaitNeverOpensStream() {
    g_h.Reset();
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool completed = false;
        auto req = ctrl.RequestPlayback("歌", 1, /*server_audio_active=*/true,
                                        [&](std::expected<BilibiliPlaybackReady, std::string> res) {
                                            assert(res.has_value());
                                            std::lock_guard<std::mutex> l(cb_mu);
                                            completed = true;
                                            cb_cv.notify_all();
                                        });
        assert(req.has_value());
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return completed; }));
        }
        assert(g_h.prepare_calls == 0);

        assert(ctrl.Stop());
        ctrl.OnServerTtsStopped();
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 0);
        assert(!ctrl.IsActive());
    }
    JoinThreads();
}

// Test 5: Replacement while Playing DOES reset decoder; replacement while paused in Ready during speaking does NOT
static void TestReplacementResetDecoderRules() {
    g_h.Reset();
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        // Start song 1 and enter Playing
        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool done1 = false;
        assert(ctrl.RequestPlayback("song1", 1, true, [&](auto res) {
            assert(res.has_value());
            std::lock_guard<std::mutex> l(cb_mu);
            done1 = true;
            cb_cv.notify_all();
        }).has_value());
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return done1; }));
        }
        ctrl.OnServerTtsStopped();
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 1);
        assert(g_h.reset_decoder_calls == 0);

        // Replace while Playing (even with server_audio_active=true) -> MUST ResetDecoder to stop song 1!
        g_h.next_resolve_url = "https://music.example.com/v1/play/tok-2";
        bool done2 = false;
        assert(ctrl.RequestPlayback("song2", 1, true, [&](auto res) {
            assert(res.has_value());
            std::lock_guard<std::mutex> l(cb_mu);
            done2 = true;
            cb_cv.notify_all();
        }).has_value());
        assert(g_h.reset_decoder_calls == 1);
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return done2; }));
        }
        assert(g_h.prepare_calls == 1);  // song 2 still deferred during speaking!

        // Replace again while song 2 is paused in Ready (not Playing!) during speaking -> must NOT ResetDecoder!
        g_h.next_resolve_url = "https://music.example.com/v1/play/tok-3";
        bool done3 = false;
        assert(ctrl.RequestPlayback("song3", 1, true, [&](auto res) {
            assert(res.has_value());
            std::lock_guard<std::mutex> l(cb_mu);
            done3 = true;
            cb_cv.notify_all();
        }).has_value());
        assert(g_h.reset_decoder_calls == 1);  // UNCHANGED!
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return done3; }));
        }
        ctrl.OnServerTtsStopped();
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 2);
        assert(g_h.last_prepared_url == "https://music.example.com/v1/play/tok-3");
    }
    JoinThreads();
}

// Test 6: Deferred Prepare() failure surfaces error via FinishedCallback and returns to Idle
static void TestDeferredPrepareFailureNotifiesAndCleansUp() {
    g_h.Reset();
    g_h.next_prepare_succeeds = false;
    AudioService audio;
    {
        BilibiliPlaybackController ctrl(audio, kEp, kPrefix, kTok);
        assert(ctrl.Start());

        std::string finished_err;
        ctrl.SetFinishedCallback([&](uint32_t, const std::string& err) { finished_err = err; });

        std::mutex cb_mu;
        std::condition_variable cb_cv;
        bool done = false;
        assert(ctrl.RequestPlayback("song", 1, true, [&](auto res) {
            assert(res.has_value());
            std::lock_guard<std::mutex> l(cb_mu);
            done = true;
            cb_cv.notify_all();
        }).has_value());
        {
            std::unique_lock<std::mutex> l(cb_mu);
            assert(cb_cv.wait_for(l, std::chrono::seconds(2), [&]() { return done; }));
        }

        ctrl.OnServerTtsStopped();
        ctrl.OnAudioOutputDrained();
        assert(g_h.prepare_calls == 1);
        assert(!finished_err.empty());
        assert(!ctrl.IsActive());
    }
    JoinThreads();
}

int main() {
    TestDeferredOpenDuringOfficialSpeaking();
    TestGraceWindowThenServerTtsDelaysOpen();
    TestGraceTimerFiresOpensStreamWhenNoTts();
    TestStopDuringDeferredWaitNeverOpensStream();
    TestReplacementResetDecoderRules();
    TestDeferredPrepareFailureNotifiesAndCleansUp();
    std::printf("BilibiliPlaybackController deferred-open regression tests passed!\n");
    return 0;
}
"""


class PlaybackControllerTest(unittest.TestCase):
    def test_deferred_open_and_reset_decoder_state_machine(self):
        with tempfile.TemporaryDirectory() as directory:
            build_dir = Path(directory)
            (build_dir / "freertos").mkdir()
            (build_dir / "esp_log.h").write_text(
                "#pragma once\n"
                "#define ESP_LOGE(...) ((void)0)\n"
                "#define ESP_LOGW(...) ((void)0)\n"
                "#define ESP_LOGI(...) ((void)0)\n"
                "#define ESP_LOGD(...) ((void)0)\n",
                encoding="utf-8",
            )
            (build_dir / "esp_timer.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include <cstdint>
                    typedef int esp_err_t;
                    #define ESP_OK 0
                    struct MockEspTimer;
                    typedef MockEspTimer* esp_timer_handle_t;
                    typedef void (*esp_timer_cb_t)(void* arg);
                    typedef enum { ESP_TIMER_TASK = 0 } esp_timer_dispatch_t;
                    struct esp_timer_create_args_t {
                        esp_timer_cb_t callback;
                        void* arg;
                        esp_timer_dispatch_t dispatch_method;
                        const char* name;
                        bool skip_unhandled_events;
                    };
                    esp_err_t esp_timer_create(const esp_timer_create_args_t* args, esp_timer_handle_t* out);
                    esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t timeout_us);
                    esp_err_t esp_timer_stop(esp_timer_handle_t h);
                    esp_err_t esp_timer_delete(esp_timer_handle_t h);
                    """
                ),
                encoding="utf-8",
            )
            (build_dir / "freertos" / "FreeRTOS.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include <cstdint>
                    typedef int BaseType_t;
                    typedef unsigned int UBaseType_t;
                    #define pdPASS 1
                    """
                ),
                encoding="utf-8",
            )
            (build_dir / "freertos" / "task.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include "FreeRTOS.h"
                    typedef void* TaskHandle_t;
                    typedef void (*TaskFunction_t)(void*);
                    BaseType_t xTaskCreate(TaskFunction_t fn, const char* name, uint32_t stack,
                                           void* arg, UBaseType_t prio, TaskHandle_t* out);
                    void vTaskDelete(TaskHandle_t h);
                    """
                ),
                encoding="utf-8",
            )
            (build_dir / "audio_service.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    class AudioService {
                    public:
                        void ResetDecoder();
                    };
                    """
                ),
                encoding="utf-8",
            )
            (build_dir / "media_player.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include <cstdint>
                    #include <functional>
                    #include <string>
                    #include "audio_service.h"
                    class MediaPlayer {
                    public:
                        using BufferedCallback = std::function<void(uint32_t playback_id)>;
                        using FinishedCallback = std::function<void(uint32_t playback_id, const std::string& error)>;
                        explicit MediaPlayer(AudioService& audio_service);
                        ~MediaPlayer();
                        bool Prepare(std::string audio_url, std::string bearer_token, uint32_t playback_id,
                                     BufferedCallback buffered_callback, FinishedCallback finished_callback);
                        void SetOutputEnabled(uint32_t playback_id, bool enabled);
                        void Stop();
                        void OnAudioOutputDrained();
                        bool IsActive() const;
                    private:
                        AudioService& audio_service_;
                        bool active_ = false;
                    };
                    """
                ),
                encoding="utf-8",
            )

            source = build_dir / "playback_controller_test.cc"
            source.write_text(TEST_DRIVER, encoding="utf-8")
            executable = build_dir / "playback_controller_test"
            command = shlex.split(os.environ.get("CXX", "c++")) + [
                "-std=c++23",
                "-pthread",
                f"-I{build_dir}",
                f"-I{BILIBILI_DIR}",
                str(source),
                str(BILIBILI_DIR / "playback_controller.cc"),
                "-o",
                str(executable),
            ]
            subprocess.run(command, check=True, cwd=build_dir)
            subprocess.run([executable], check=True, cwd=build_dir)


if __name__ == "__main__":
    unittest.main()
