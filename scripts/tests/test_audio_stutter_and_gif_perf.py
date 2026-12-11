import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "main"
GIF_DIR = MAIN_DIR / "display" / "lvgl_display" / "gif"


class AudioStutterAndGifPerfTests(unittest.TestCase):
    def _compile_and_run_host_gif_tests(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            stub_dir = tmp / "stubs"
            stub_dir.mkdir()

            # Minimal LVGL + esp_log stubs for compiling gifdec.c & lvgl_gif.cc natively.
            (stub_dir / "esp_log.h").write_text(
                """#pragma once
#define ESP_LOGE(tag, fmt, ...) ((void)0)
#define ESP_LOGW(tag, fmt, ...) ((void)0)
#define ESP_LOGI(tag, fmt, ...) ((void)0)
#define ESP_LOGD(tag, fmt, ...) ((void)0)
""",
                encoding="utf-8",
            )

            (stub_dir / "lvgl.h").write_text(
                """#pragma once
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LV_COLOR_DEPTH 16
#define LV_DRAW_SW_ASM_NONE 0
#define LV_DRAW_SW_ASM_HELIUM 2
#define LV_USE_DRAW_SW_ASM LV_DRAW_SW_ASM_NONE
#define LV_IMAGE_HEADER_MAGIC 0x19
#define LV_IMAGE_FLAGS_MODIFIABLE (1 << 4)
#define LV_COLOR_FORMAT_RGB565 0x12
#define LV_COLOR_FORMAT_ARGB8888 0x10

typedef int lv_fs_res_t;
#define LV_FS_RES_OK 0
#define LV_FS_RES_FS_ERR 1
#define LV_FS_MODE_RD 1
#define LV_FS_SEEK_SET 0
#define LV_FS_SEEK_CUR 1

typedef struct { void* file_d; } lv_fs_file_t;

static inline void* lv_malloc(size_t sz) { return malloc(sz); }
static inline void* lv_realloc(void* p, size_t sz) { return realloc(p, sz); }
static inline void lv_free(void* p) { free(p); }

static inline lv_fs_res_t lv_fs_open(lv_fs_file_t* f, const char* path, int mode) {
    (void)f; (void)path; (void)mode; return LV_FS_RES_FS_ERR;
}
static inline lv_fs_res_t lv_fs_read(lv_fs_file_t* f, void* buf, uint32_t btr, uint32_t* br) {
    (void)f; (void)buf; (void)btr; if (br) *br = 0; return LV_FS_RES_FS_ERR;
}
static inline lv_fs_res_t lv_fs_seek(lv_fs_file_t* f, uint32_t pos, int whence) {
    (void)f; (void)pos; (void)whence; return LV_FS_RES_FS_ERR;
}
static inline lv_fs_res_t lv_fs_tell(lv_fs_file_t* f, uint32_t* pos) {
    (void)f; if (pos) *pos = 0; return LV_FS_RES_FS_ERR;
}
static inline lv_fs_res_t lv_fs_close(lv_fs_file_t* f) { (void)f; return LV_FS_RES_OK; }

typedef struct {
    uint32_t magic : 8;
    uint32_t cf : 8;
    uint32_t flags : 16;
    uint32_t w : 16;
    uint32_t h : 16;
    uint32_t stride : 16;
    uint32_t reserved_2 : 16;
} lv_image_header_t;

typedef struct {
    lv_image_header_t header;
    uint32_t data_size;
    const uint8_t* data;
    const void* reserved;
    const void* reserved_2;
} lv_img_dsc_t;

typedef struct lv_timer_s lv_timer_t;
typedef void (*lv_timer_cb_t)(lv_timer_t*);

struct lv_timer_s {
    lv_timer_cb_t cb;
    uint32_t period;
    void* user_data;
    int paused;
    int reset_count;
    int set_period_count;
};

extern uint32_t g_test_tick_ms;
extern lv_timer_t* g_last_timer;

static inline uint32_t lv_tick_get(void) { return g_test_tick_ms; }
static inline uint32_t lv_tick_elaps(uint32_t prev) { return g_test_tick_ms - prev; }

static inline lv_timer_t* lv_timer_create(lv_timer_cb_t cb, uint32_t period, void* user_data) {
    lv_timer_t* t = (lv_timer_t*)calloc(1, sizeof(lv_timer_t));
    t->cb = cb;
    t->period = period;
    t->user_data = user_data;
    g_last_timer = t;
    return t;
}
static inline void* lv_timer_get_user_data(lv_timer_t* t) { return t->user_data; }
static inline void lv_timer_set_period(lv_timer_t* t, uint32_t period) {
    t->period = period;
    t->set_period_count++;
}
static inline void lv_timer_reset(lv_timer_t* t) { t->reset_count++; }
static inline void lv_timer_pause(lv_timer_t* t) { t->paused = 1; }
static inline void lv_timer_resume(lv_timer_t* t) { t->paused = 0; }
static inline void lv_timer_delete(lv_timer_t* t) {
    if (g_last_timer == t) g_last_timer = NULL;
    free(t);
}

#ifdef __cplusplus
}
#endif
""",
                encoding="utf-8",
            )

            # Stub parent header referenced by lvgl_gif.h ("../lvgl_image.h")
            gif_inc_parent = tmp / "inc_wrap"
            (gif_inc_parent / "gif").mkdir(parents=True)
            (gif_inc_parent / "lvgl_image.h").write_text("#pragma once\n", encoding="utf-8")
            for fname in ("gifdec.h", "gifdec.c", "lvgl_gif.h", "lvgl_gif.cc"):
                (gif_inc_parent / "gif" / fname).write_text(
                    (GIF_DIR / fname).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )

            driver = tmp / "test_gif_driver.cc"
            driver.write_text(
                r"""
#undef NDEBUG
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

#include "gif/gifdec.h"
#include "gif/lvgl_gif.h"

uint32_t g_test_tick_ms = 0;
lv_timer_t* g_last_timer = nullptr;

static uint16_t ExpectedRgb565(uint8_t r, uint8_t g, uint8_t b) {
    return static_cast<uint16_t>(((r & 0xF8u) << 8) | ((g & 0xFCu) << 3) | (b >> 3));
}

static void AppendLE16(std::vector<uint8_t>& out, uint16_t v) {
    out.push_back(static_cast<uint8_t>(v & 0xFF));
    out.push_back(static_cast<uint8_t>((v >> 8) & 0xFF));
}

// Real GIF LZW encoder supporting arbitrary 8-bit indices (tests 9/10/11/12-bit code width bumps!)
static std::vector<uint8_t> EncodeLzwSubBlocks(const std::vector<uint8_t>& indices, int min_code_size) {
    const int clear_code = 1 << min_code_size;
    const int eoi_code = clear_code + 1;
    int code_size = min_code_size + 1;
    int next_code = eoi_code + 1;

    std::vector<uint8_t> bytes;
    uint32_t bit_buf = 0;
    int bit_cnt = 0;
    auto emit = [&](int code) {
        bit_buf |= (static_cast<uint32_t>(code) << bit_cnt);
        bit_cnt += code_size;
        while (bit_cnt >= 8) {
            bytes.push_back(static_cast<uint8_t>(bit_buf & 0xFF));
            bit_buf >>= 8;
            bit_cnt -= 8;
        }
    };

    // Simple dictionary: map (prefix, suffix) -> code
    std::vector<int> dict_prefix(4096, -1);
    std::vector<uint8_t> dict_suffix(4096, 0);
    auto reset = [&]() {
        code_size = min_code_size + 1;
        next_code = eoi_code + 1;
    };

    emit(clear_code);
    reset();
    if (!indices.empty()) {
        int prefix = indices[0];
        for (size_t i = 1; i < indices.size(); ++i) {
            uint8_t k = indices[i];
            int found = -1;
            for (int c = eoi_code + 1; c < next_code; ++c) {
                if (dict_prefix[c] == prefix && dict_suffix[c] == k) {
                    found = c;
                    break;
                }
            }
            if (found >= 0) {
                prefix = found;
            } else {
                emit(prefix);
                if (next_code < 4096) {
                    dict_prefix[next_code] = prefix;
                    dict_suffix[next_code] = k;
                    next_code++;
                    if (next_code > (1 << code_size) && code_size < 12) {
                        code_size++;
                    }
                } else {
                    emit(clear_code);
                    reset();
                }
                prefix = k;
            }
        }
        emit(prefix);
    }
    emit(eoi_code);
    if (bit_cnt > 0) {
        bytes.push_back(static_cast<uint8_t>(bit_buf & 0xFF));
    }

    std::vector<uint8_t> out;
    out.push_back(static_cast<uint8_t>(min_code_size));
    size_t pos = 0;
    while (pos < bytes.size()) {
        size_t chunk = bytes.size() - pos;
        if (chunk > 255) chunk = 255;
        out.push_back(static_cast<uint8_t>(chunk));
        out.insert(out.end(), bytes.begin() + pos, bytes.begin() + pos + chunk);
        pos += chunk;
    }
    out.push_back(0x00);
    return out;
}

struct FrameSpec {
    uint16_t fx, fy, fw, fh;
    uint16_t delay_cs;
    uint8_t disposal;
    bool transparent;
    uint8_t tindex;
    bool interlace;
    std::vector<uint8_t> lct_rgb;  // empty = use GCT
    std::vector<uint8_t> pixels;
};

static std::vector<uint8_t> BuildGif(uint16_t w, uint16_t h, const std::vector<uint8_t>& gct_rgb,
                                     uint8_t bgidx, const std::vector<FrameSpec>& frames) {
    assert(gct_rgb.size() == 256 * 3);
    std::vector<uint8_t> out;
    const char* hdr = "GIF89a";
    out.insert(out.end(), hdr, hdr + 6);
    AppendLE16(out, w);
    AppendLE16(out, h);
    out.push_back(0xF7);  // GCT=1, 256 colors
    out.push_back(bgidx);
    out.push_back(0x00);
    out.insert(out.end(), gct_rgb.begin(), gct_rgb.end());

    const uint8_t netscape[] = {
        0x21, 0xFF, 0x0B,
        'N', 'E', 'T', 'S', 'C', 'A', 'P', 'E', '2', '.', '0',
        0x03, 0x01, 0x00, 0x00, 0x00,
    };
    out.insert(out.end(), netscape, netscape + sizeof(netscape));

    for (const auto& f : frames) {
        out.push_back(0x21);
        out.push_back(0xF9);
        out.push_back(0x04);
        uint8_t rdit = static_cast<uint8_t>(((f.disposal & 3) << 2) | (f.transparent ? 1 : 0));
        out.push_back(rdit);
        AppendLE16(out, f.delay_cs);
        out.push_back(f.tindex);
        out.push_back(0x00);

        out.push_back(0x2C);
        AppendLE16(out, f.fx);
        AppendLE16(out, f.fy);
        AppendLE16(out, f.fw);
        AppendLE16(out, f.fh);
        uint8_t fisrz = (f.interlace ? 0x40 : 0x00) | (f.lct_rgb.empty() ? 0x00 : 0x87);
        out.push_back(fisrz);
        if (!f.lct_rgb.empty()) {
            assert(f.lct_rgb.size() == 256 * 3);
            out.insert(out.end(), f.lct_rgb.begin(), f.lct_rgb.end());
        }
        auto lzw = EncodeLzwSubBlocks(f.pixels, 8);
        out.insert(out.end(), lzw.begin(), lzw.end());
    }
    out.push_back(0x3B);
    return out;
}

static std::vector<uint8_t> MakeDistinctPalette() {
    std::vector<uint8_t> pal(256 * 3, 0);
    // Index 0: Pure Red (R=255, G=0, B=0) -> catches R/B swap!
    pal[0] = 0xFF; pal[1] = 0x00; pal[2] = 0x00;
    // Index 1: Pure Green (R=0, G=255, B=0)
    pal[3] = 0x00; pal[4] = 0xFF; pal[5] = 0x00;
    // Index 2: Pure Blue (R=0, G=0, B=255) -> catches R/B swap!
    pal[6] = 0x00; pal[7] = 0x00; pal[8] = 0xFF;
    // Index 3: MiaoMiao Cream (#FFF7EC)
    pal[9] = 0xFF; pal[10] = 0xF7; pal[11] = 0xEC;
    // Index 4: Warm Orange (#E88A38)
    pal[12] = 0xE8; pal[13] = 0x8A; pal[14] = 0x38;
    for (int i = 5; i < 256; ++i) {
        pal[i * 3 + 0] = static_cast<uint8_t>((i * 37) & 0xFF);
        pal[i * 3 + 1] = static_cast<uint8_t>((i * 73) & 0xFF);
        pal[i * 3 + 2] = static_cast<uint8_t>((i * 113) & 0xFF);
    }
    return pal;
}

static void TestOpaqueRgb565AndLzwCodeGrowth() {
    auto pal = MakeDistinctPalette();
    const uint16_t w = 64, h = 40;
    // Frame 0: rich non-repeating pattern so LZW table grows past 512 (9->10->11 bits)
    std::vector<uint8_t> f0(w * h);
    for (size_t i = 0; i < f0.size(); ++i) {
        f0[i] = static_cast<uint8_t>((i * 29 + (i / w) * 13) & 0xFF);
    }
    f0[0] = 0;  // Red
    f0[1] = 1;  // Green
    f0[2] = 2;  // Blue
    f0[3] = 3;  // Cream #FFF7EC
    f0[4] = 4;  // Orange #E88A38

    // Frame 1: LCT override with swapped colors, disposal=2
    auto lct = MakeDistinctPalette();
    lct[0] = 0x10; lct[1] = 0x20; lct[2] = 0xF0;
    std::vector<uint8_t> f1(w * h, 0);
    f1[10] = 4;

    // Frame 2: back to GCT, interlaced!
    std::vector<uint8_t> f2_logical(w * h);
    for (uint16_t y = 0; y < h; ++y) {
        for (uint16_t x = 0; x < w; ++x) {
            f2_logical[y * w + x] = static_cast<uint8_t>((y + x) % 5);
        }
    }
    std::vector<uint8_t> f2_interlaced;
    const int starts[4] = {0, 4, 2, 1};
    const int steps[4] = {8, 8, 4, 2};
    for (int p = 0; p < 4; ++p) {
        for (int y = starts[p]; y < h; y += steps[p]) {
            f2_interlaced.insert(f2_interlaced.end(), f2_logical.begin() + y * w,
                                 f2_logical.begin() + (y + 1) * w);
        }
    }

    auto blob = BuildGif(w, h, pal, 3, {
        {0, 0, w, h, 18, 2, false, 0, false, {}, f0},
        {0, 0, w, h, 55, 2, false, 0, false, lct, f1},
        {0, 0, w, h, 20, 2, false, 0, true, {}, f2_interlaced},
    });

    lv_img_dsc_t src_dsc = {};
    src_dsc.data = blob.data();
    src_dsc.data_size = static_cast<uint32_t>(blob.size());

    g_test_tick_ms = 1000;
    LvglGif gif(&src_dsc);
    assert(gif.IsLoaded());
    const lv_img_dsc_t* out_dsc = gif.image_dsc();
    assert(out_dsc != nullptr);
    assert(out_dsc->header.cf == LV_COLOR_FORMAT_RGB565);
    assert(out_dsc->header.stride == w * 2);
    assert(out_dsc->data_size == static_cast<uint32_t>(w * h * 2));

    int cb_count = 0;
    gif.SetFrameCallback([&]() { cb_count++; });
    gif.SetMinFrameDelayMs(300);
    gif.Start();

    // Frame 0 rendered IMMEDIATELY on Start(), even with min_frame_delay_ms=300!
    assert(cb_count == 1);
    const auto* px16 = reinterpret_cast<const uint16_t*>(out_dsc->data);
    assert(px16[0] == 0xF800);  // Pure Red (NO R/B swap!)
    assert(px16[1] == 0x07E0);  // Pure Green
    assert(px16[2] == 0x001F);  // Pure Blue (NO R/B swap!)
    assert(px16[3] == ExpectedRgb565(0xFF, 0xF7, 0xEC));
    assert(px16[4] == ExpectedRgb565(0xE8, 0x8A, 0x38));
    for (size_t i = 0; i < f0.size(); ++i) {
        uint8_t idx = f0[i];
        assert(px16[i] == ExpectedRgb565(pal[idx * 3], pal[idx * 3 + 1], pal[idx * 3 + 2]));
    }

    // Dynamic timer must be clamped from 180 ms -> 300 ms (NOT 10 ms polling!)
    assert(g_last_timer != nullptr);
    assert(g_last_timer->period == 300);

    // Advance only 180 ms: must NOT advance yet, reschedules to 120 ms remaining
    g_test_tick_ms += 180;
    g_last_timer->cb(g_last_timer);
    assert(cb_count == 1);
    assert(g_last_timer->period == 120);

    // Advance remaining 120 ms -> Frame 1 (LCT, native 550 ms > 300 ms!)
    g_test_tick_ms += 120;
    g_last_timer->cb(g_last_timer);
    assert(cb_count == 2);
    assert(g_last_timer->period == 550);
    assert(px16[0] == ExpectedRgb565(0x10, 0x20, 0xF0));
    assert(px16[10] == ExpectedRgb565(0xE8, 0x8A, 0x38));

    // Advance 550 ms -> Frame 2 (interlaced, GCT restored!)
    g_test_tick_ms += 550;
    g_last_timer->cb(g_last_timer);
    assert(cb_count == 3);
    assert(g_last_timer->period == 300);  // 200 ms clamped to 300 ms
    for (size_t i = 0; i < f2_logical.size(); ++i) {
        uint8_t idx = f2_logical[i];
        assert(px16[i] == ExpectedRgb565(pal[idx * 3], pal[idx * 3 + 1], pal[idx * 3 + 2]));
    }

    // Loop wrap back to Frame 0 -> verifies disposal=2 wrap works cleanly
    g_test_tick_ms += 300;
    g_last_timer->cb(g_last_timer);
    assert(cb_count == 4);
    assert(px16[0] == 0xF800);
    assert(px16[2] == 0x001F);
}

static void TestTransparentGifFallsBackToArgb8888() {
    auto pal = MakeDistinctPalette();
    const uint16_t w = 16, h = 16;
    std::vector<uint8_t> f0(w * h, 0);  // index 0 is transparent
    f0[5] = 2;  // Pure Blue opaque pixel

    auto blob = BuildGif(w, h, pal, 3, {
        {0, 0, w, h, 10, 2, true, 0, false, {}, f0},
    });
    lv_img_dsc_t src_dsc = {};
    src_dsc.data = blob.data();
    src_dsc.data_size = static_cast<uint32_t>(blob.size());

    g_test_tick_ms = 2000;
    LvglGif gif(&src_dsc);
    assert(gif.IsLoaded());
    const lv_img_dsc_t* out_dsc = gif.image_dsc();
    assert(out_dsc->header.cf == LV_COLOR_FORMAT_ARGB8888);
    assert(out_dsc->header.stride == w * 4);
    assert(out_dsc->data_size == static_cast<uint32_t>(w * h * 4));

    gif.Start();
    // Transparent pixel stays alpha=0; opaque blue pixel is [B=255, G=0, R=0, A=255]
    assert(out_dsc->data[0 * 4 + 3] == 0x00);
    assert(out_dsc->data[5 * 4 + 0] == 0xFF);
    assert(out_dsc->data[5 * 4 + 1] == 0x00);
    assert(out_dsc->data[5 * 4 + 2] == 0x00);
    assert(out_dsc->data[5 * 4 + 3] == 0xFF);
}

static void TestPartialFirstFrameFallsBackToArgb8888() {
    auto pal = MakeDistinctPalette();
    const uint16_t w = 16, h = 16;
    std::vector<uint8_t> f0(8 * 8, 1);  // partial rect (4,4,8x8)
    auto blob = BuildGif(w, h, pal, 3, {
        {4, 4, 8, 8, 15, 2, false, 0, false, {}, f0},
    });
    lv_img_dsc_t src_dsc = {};
    src_dsc.data = blob.data();
    src_dsc.data_size = static_cast<uint32_t>(blob.size());

    LvglGif gif(&src_dsc);
    assert(gif.IsLoaded());
    assert(gif.image_dsc()->header.cf == LV_COLOR_FORMAT_ARGB8888);
}

int main() {
    TestOpaqueRgb565AndLzwCodeGrowth();
    TestTransparentGifFallsBackToArgb8888();
    TestPartialFirstFrameFallsBackToArgb8888();
    std::printf("Host gifdec/LvglGif RGB565 & dynamic timer tests passed!\n");
    return 0;
}
""",
                encoding="utf-8",
            )

            gifdec_obj = tmp / "gifdec.o"
            lvgl_gif_obj = tmp / "lvgl_gif.o"
            bin_path = tmp / "test_gif_driver"

            subprocess.run(
                [
                    "gcc",
                    "-std=c11",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{stub_dir}",
                    f"-I{gif_inc_parent / 'gif'}",
                    "-c",
                    str(gif_inc_parent / "gif" / "gifdec.c"),
                    "-o",
                    str(gifdec_obj),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "g++",
                    "-std=c++20",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{stub_dir}",
                    f"-I{gif_inc_parent}",
                    "-c",
                    str(gif_inc_parent / "gif" / "lvgl_gif.cc"),
                    "-o",
                    str(lvgl_gif_obj),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "g++",
                    "-std=c++20",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    f"-I{stub_dir}",
                    f"-I{gif_inc_parent}",
                    str(driver),
                    str(gifdec_obj),
                    str(lvgl_gif_obj),
                    "-o",
                    str(bin_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            res = subprocess.run([str(bin_path)], check=True, capture_output=True, text=True)
            self.assertIn("Host gifdec/LvglGif RGB565 & dynamic timer tests passed!", res.stdout)

    def test_gifdec_and_lvgl_gif_rgb565_host_behavior(self):
        self._compile_and_run_host_gif_tests()

    def test_audio_task_priorities_core_pinning_and_queue_headroom(self):
        audio_h = (MAIN_DIR / "audio" / "audio_service.h").read_text(encoding="utf-8")
        self.assertRegex(audio_h, r"#define\s+MAX_PLAYBACK_TASKS_IN_QUEUE\s+4\b")
        self.assertRegex(
            audio_h,
            r"#define\s+MAX_DECODE_PACKETS_IN_QUEUE\s+\(2400\s*/\s*OPUS_FRAME_DURATION_MS\)",
        )
        self.assertIn("decode_drop_count", audio_h)

        audio_cc = (MAIN_DIR / "audio" / "audio_service.cc").read_text(encoding="utf-8")
        self.assertRegex(audio_cc, r'"audio_input",\s*2048 \* 3,\s*this,\s*8,\s*&audio_input_task_handle_,\s*0')
        self.assertRegex(audio_cc, r'"audio_output",\s*2048 \* 2,\s*this,\s*6,\s*&audio_output_task_handle_')
        self.assertRegex(audio_cc, r'"opus_codec",\s*2048 \* 12,\s*this,\s*5,\s*&opus_codec_task_handle_')
        self.assertIn("Decode queue is full", audio_cc)

        media_cc = (MAIN_DIR / "audio" / "media_player.cc").read_text(encoding="utf-8")
        self.assertRegex(media_cc, r"kMediaTaskPriority\s*=\s*4;")

        afe_cc = (MAIN_DIR / "audio" / "engines" / "afe_audio_engine.cc").read_text(encoding="utf-8")
        self.assertIn("xTaskCreateStaticPinnedToCore(", afe_cc)
        self.assertRegex(afe_cc, r'"audio_afe",\s*kProcessingTaskStackSize,\s*this,\s*3,\s*processing_task_stack_,\s*processing_task_buffer_,\s*1')

    def test_websocket_priority_boost_and_tts_bilibili_arbitration(self):
        ws_cc = (MAIN_DIR / "protocols" / "websocket_protocol.cc").read_text(encoding="utf-8")
        self.assertIn("kWebsocketReceiveTaskPriority = 4", ws_cc)
        self.assertIn("vTaskPrioritySet(nullptr, kWebsocketReceiveTaskPriority)", ws_cc)

        app_h = (MAIN_DIR / "application.h").read_text(encoding="utf-8")
        self.assertIn("std::atomic<bool> aborted_{false};", app_h)

        app_cc = (MAIN_DIR / "application.cc").read_text(encoding="utf-8")
        tts_start = re.search(
            r'if \(strcmp\(state->valuestring, "start"\) == 0\) \{(.*?)\} else if \(strcmp\(state->valuestring, "stop"\) == 0\)',
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(tts_start)
        # tts:start must transition synchronously (not via Schedule) to avoid dropping WSS pre-buffer Opus frames.
        self.assertNotIn("Schedule(", tts_start.group(1))
        self.assertIn("SetDeviceState(kDeviceStateSpeaking);", tts_start.group(1))

        tts_stop = re.search(
            r'else if \(strcmp\(state->valuestring, "stop"\) == 0\) \{(.*?)\} else if \(strcmp\(state->valuestring, "sentence_start"\) == 0\)',
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(tts_stop)
        self.assertIn("protocol_->CloseAudioChannel();", tts_stop.group(1))

        on_closed = re.search(
            r"protocol_->OnAudioChannelClosed\(\[this, &board\]\(\) \{(.*?)\n    \}\);",
            app_cc,
            re.DOTALL,
        )
        self.assertIsNotNone(on_closed)
        self.assertIn("if (!bilibili_playback_.IsActive())", on_closed.group(1))

    def test_lvgl_display_lock_avoidance_and_kconfig_gif_guard(self):
        lvgl_disp_cc = (MAIN_DIR / "display" / "lvgl_display" / "lvgl_display.cc").read_text(
            encoding="utf-8"
        )
        self.assertIn("if (should_mute != muted_)", lvgl_disp_cc)
        self.assertIn("if (battery_changed || popup_changed)", lvgl_disp_cc)

        lcd_cc = (MAIN_DIR / "display" / "lcd_display.cc").read_text(encoding="utf-8")
        self.assertIn("lv_obj_invalidate(emoji_image_)", lcd_cc)

        kconfig = (MAIN_DIR / "Kconfig.projbuild").read_text(encoding="utf-8")
        self.assertRegex(
            kconfig,
            r"config LVGL_GIF_MIN_FRAME_DELAY_MS[\s\S]*?default 300 if CORES3_CHILD_LISTENING_MODE[\s\S]*?default 0\b",
        )


if __name__ == "__main__":
    unittest.main()
