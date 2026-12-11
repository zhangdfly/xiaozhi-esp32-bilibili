#include "gifdec.h"

#include <esp_log.h>
#include <limits.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define TAG "GIF"

#define LZW_MAXBITS 12
#define LZW_TABLE_SIZE (1 << LZW_MAXBITS)
#define LZW_CACHE_SIZE (LZW_TABLE_SIZE * 4)

static gd_GIF* gif_open(gd_GIF* gif);
static bool f_gif_open(gd_GIF* gif, const void* path, size_t data_size, bool is_file);
static inline void f_gif_read(gd_GIF* gif, void* buf, size_t len);
static inline uint8_t f_gif_read_u8(gd_GIF* gif);
static inline int f_gif_seek(gd_GIF* gif, size_t pos, int k);
static void f_gif_close(gd_GIF* gif);

#if LV_USE_DRAW_SW_ASM == LV_DRAW_SW_ASM_HELIUM
#include "gifdec_mve.h"
#endif

static inline uint16_t gif_rgb_to_rgb565(uint8_t r, uint8_t g, uint8_t b) {
    return (uint16_t)(((uint16_t)(r & 0xF8u) << 8) | ((uint16_t)(g & 0xFCu) << 3) | (b >> 3));
}

static void build_palette_rgb565(gd_Palette* pal) {
    for (int i = 0; i < pal->size; i++) {
        const uint8_t* c = &pal->colors[i * 3];
        pal->colors565[i] = gif_rgb_to_rgb565(c[0], c[1], c[2]);
    }
}

static uint16_t read_num(gd_GIF* gif) {
    uint8_t bytes[2] = {0, 0};

    f_gif_read(gif, bytes, 2);
    return (uint16_t)(bytes[0] + (((uint16_t)bytes[1]) << 8));
}

static bool scan_has_bytes(const gd_GIF* gif, size_t pos, size_t need) {
    if (gif->data_size == 0) {
        return true;
    }
    return pos <= gif->data_size && need <= gif->data_size - pos;
}

static bool scan_skip_sub_blocks(const gd_GIF* gif, size_t* pos) {
    const uint8_t* raw = (const uint8_t*)gif->data;
    while (true) {
        if (!scan_has_bytes(gif, *pos, 1)) {
            return false;
        }
        uint8_t sz = raw[(*pos)++];
        if (sz == 0) {
            return true;
        }
        if (!scan_has_bytes(gif, *pos, sz)) {
            return false;
        }
        *pos += sz;
    }
}

/* Lightweight pre-scan for in-memory GIFs on 16-bit displays:
 * returns true only when >=1 frame exists, NO frame uses transparency,
 * and frame 0 covers the entire (0, 0, width, height) canvas.
 * In that case LV_COLOR_FORMAT_RGB565 output is bit-exact with LVGL ARGB8888
 * blending while halving PSRAM bandwidth and avoiding per-pixel alpha math. */
static bool gif_can_use_rgb565(const gd_GIF* gif, uint16_t width, uint16_t height,
                               size_t anim_start) {
#if LV_COLOR_DEPTH == 16
    if (gif->is_file || gif->data == NULL) {
        return false;
    }
    const uint8_t* raw = (const uint8_t*)gif->data;
    size_t pos = anim_start;
    int frame_count = 0;

    while (true) {
        if (!scan_has_bytes(gif, pos, 1)) {
            return false;
        }
        uint8_t sep = raw[pos++];
        if (sep == ';') {
            break;
        } else if (sep == '!') {
            if (!scan_has_bytes(gif, pos, 1)) {
                return false;
            }
            uint8_t label = raw[pos++];
            if (label == 0xF9) {
                if (!scan_has_bytes(gif, pos, 2)) {
                    return false;
                }
                uint8_t blk_sz = raw[pos++];
                if (blk_sz == 0 || !scan_has_bytes(gif, pos, blk_sz)) {
                    return false;
                }
                uint8_t rdit = raw[pos];
                if (rdit & 0x01u) {
                    /* Frame uses transparency -> keep ARGB8888. */
                    return false;
                }
                pos += blk_sz;
                if (!scan_skip_sub_blocks(gif, &pos)) {
                    return false;
                }
            } else {
                if (!scan_skip_sub_blocks(gif, &pos)) {
                    return false;
                }
            }
        } else if (sep == ',') {
            if (!scan_has_bytes(gif, pos, 9)) {
                return false;
            }
            uint16_t fx = (uint16_t)(raw[pos] | ((uint16_t)raw[pos + 1] << 8));
            uint16_t fy = (uint16_t)(raw[pos + 2] | ((uint16_t)raw[pos + 3] << 8));
            uint16_t fw = (uint16_t)(raw[pos + 4] | ((uint16_t)raw[pos + 5] << 8));
            uint16_t fh = (uint16_t)(raw[pos + 6] | ((uint16_t)raw[pos + 7] << 8));
            uint8_t fisrz = raw[pos + 8];
            pos += 9;

            if (frame_count == 0 && (fx != 0 || fy != 0 || fw != width || fh != height)) {
                return false;
            }
            frame_count++;

            if (fisrz & 0x80u) {
                size_t lct_bytes = (size_t)(1u << ((fisrz & 0x07u) + 1u)) * 3u;
                if (!scan_has_bytes(gif, pos, lct_bytes)) {
                    return false;
                }
                pos += lct_bytes;
            }
            /* Skip LZW minimum code size byte + image data sub-blocks. */
            if (!scan_has_bytes(gif, pos, 1)) {
                return false;
            }
            pos += 1;
            if (!scan_skip_sub_blocks(gif, &pos)) {
                return false;
            }
        } else {
            return false;
        }
    }
    return frame_count > 0;
#else
    (void)gif;
    (void)width;
    (void)height;
    (void)anim_start;
    return false;
#endif
}

gd_GIF* gd_open_gif_file(const char* fname) {
    gd_GIF gif_base;
    memset(&gif_base, 0, sizeof(gif_base));

    bool res = f_gif_open(&gif_base, fname, 0, true);
    if (!res)
        return NULL;

    return gif_open(&gif_base);
}

gd_GIF* gd_open_gif_data(const void* data) { return gd_open_gif_data_with_size(data, 0); }

gd_GIF* gd_open_gif_data_with_size(const void* data, size_t data_size) {
    gd_GIF gif_base;
    memset(&gif_base, 0, sizeof(gif_base));

    bool res = f_gif_open(&gif_base, data, data_size, false);
    if (!res)
        return NULL;

    return gif_open(&gif_base);
}

static gd_GIF* gif_open(gd_GIF* gif_base) {
    uint8_t sigver[3];
    uint16_t width, height, depth;
    uint8_t fdsz, bgidx, aspect;
    uint8_t* bgcolor;
    int gct_sz;
    gd_GIF* gif = NULL;

    /* Header */
    f_gif_read(gif_base, sigver, 3);
    if (memcmp(sigver, "GIF", 3) != 0) {
        ESP_LOGW(TAG, "invalid signature");
        goto fail;
    }
    /* Version */
    f_gif_read(gif_base, sigver, 3);
    if (memcmp(sigver, "89a", 3) != 0 && memcmp(sigver, "87a", 3) != 0) {
        ESP_LOGW(TAG, "invalid version");
        goto fail;
    }
    /* Width x Height */
    width = read_num(gif_base);
    height = read_num(gif_base);
    /* FDSZ */
    f_gif_read(gif_base, &fdsz, 1);
    /* Presence of GCT */
    if (!(fdsz & 0x80)) {
        ESP_LOGW(TAG, "no global color table");
        goto fail;
    }
    /* Color Space's Depth */
    depth = ((fdsz >> 4) & 7) + 1;
    /* Ignore Sort Flag. */
    /* GCT Size */
    gct_sz = 1 << ((fdsz & 0x07) + 1);
    /* Background Color Index */
    f_gif_read(gif_base, &bgidx, 1);
    /* Aspect Ratio */
    f_gif_read(gif_base, &aspect, 1);
    /* Create gd_GIF Structure. */
    if (0 == width || 0 == height) {
        ESP_LOGW(TAG, "Zero size image");
        goto fail;
    }

    size_t anim_start_preview =
        (size_t)f_gif_seek(gif_base, 0, LV_FS_SEEK_CUR) + (size_t)3 * (size_t)gct_sz;
    bool use_rgb565 = gif_can_use_rgb565(gif_base, width, height, anim_start_preview);
    size_t bpp = use_rgb565 ? 2u : 4u;
    size_t pixel_count = (size_t)width * (size_t)height;
    size_t header_size = (sizeof(gd_GIF) + 3u) & ~((size_t)3u);
    if (pixel_count == 0 ||
        ((size_t)INT_MAX - header_size - LZW_CACHE_SIZE - 4u) / (bpp + 1u) < pixel_count) {
        ESP_LOGW(TAG, "Image dimensions are too large");
        goto fail;
    }

    size_t canvas_size = bpp * pixel_count;
    size_t frame_size = pixel_count;
    size_t lzw_offset = (header_size + canvas_size + frame_size + 3u) & ~((size_t)3u);
    size_t total_size = lzw_offset + LZW_CACHE_SIZE;

    gif = lv_malloc(total_size);
    if (!gif)
        goto fail;
    memcpy(gif, gif_base, sizeof(gd_GIF));
    gif->width = width;
    gif->height = height;
    gif->depth = depth;
    gif->is_rgb565 = use_rgb565 ? 1u : 0u;
    gif->has_prev_frame = 0;
    gif->canvas_rendered = 0;
    /* Read GCT */
    gif->gct.size = gct_sz;
    f_gif_read(gif, gif->gct.colors, 3 * gif->gct.size);
    if (gif->is_rgb565) {
        build_palette_rgb565(&gif->gct);
    }
    gif->palette = &gif->gct;
    gif->bgindex = bgidx;
    gif->canvas = (uint8_t*)gif + header_size;
    gif->frame = gif->canvas + canvas_size;
    gif->lzw_cache = (uint8_t*)gif + lzw_offset;
    if (gif->bgindex) {
        memset(gif->frame, gif->bgindex, pixel_count);
    } else {
        memset(gif->frame, 0, pixel_count);
    }
    bgcolor = &gif->palette->colors[gif->bgindex * 3];

    if (gif->is_rgb565) {
        uint16_t bg565 = gif->palette->colors565[gif->bgindex];
        uint16_t* dst16 = (uint16_t*)gif->canvas;
        for (size_t i = 0; i < pixel_count; i++) {
            dst16[i] = bg565;
        }
    } else {
#ifdef GIFDEC_FILL_BG
        GIFDEC_FILL_BG(gif->canvas, gif->width * gif->height, 1, gif->width * gif->height, bgcolor,
                       0x00);
#else
        for (size_t i = 0; i < pixel_count; i++) {
            gif->canvas[i * 4 + 0] = *(bgcolor + 2);
            gif->canvas[i * 4 + 1] = *(bgcolor + 1);
            gif->canvas[i * 4 + 2] = *(bgcolor + 0);
            gif->canvas[i * 4 + 3] = 0x00;  // 初始化为透明，让第一帧根据自己的透明度设置来渲染
        }
#endif
    }
    gif->anim_start = f_gif_seek(gif, 0, LV_FS_SEEK_CUR);
    gif->loop_count = -1;
    goto ok;
fail:
    f_gif_close(gif_base);
ok:
    return gif;
}

static void discard_sub_blocks(gd_GIF* gif) {
    uint8_t size;

    do {
        size = f_gif_read_u8(gif);
        if (size > 0) {
            f_gif_seek(gif, size, LV_FS_SEEK_CUR);
        }
    } while (size);
}

static void read_plain_text_ext(gd_GIF* gif) {
    if (gif->plain_text) {
        uint16_t tx, ty, tw, th;
        uint8_t cw, ch, fg, bg;
        size_t sub_block;
        f_gif_seek(gif, 1, LV_FS_SEEK_CUR); /* block size = 12 */
        tx = read_num(gif);
        ty = read_num(gif);
        tw = read_num(gif);
        th = read_num(gif);
        cw = f_gif_read_u8(gif);
        ch = f_gif_read_u8(gif);
        fg = f_gif_read_u8(gif);
        bg = f_gif_read_u8(gif);
        sub_block = (size_t)f_gif_seek(gif, 0, LV_FS_SEEK_CUR);
        gif->plain_text(gif, tx, ty, tw, th, cw, ch, fg, bg);
        f_gif_seek(gif, sub_block, LV_FS_SEEK_SET);
    } else {
        /* Discard plain text metadata. */
        f_gif_seek(gif, 13, LV_FS_SEEK_CUR);
    }
    /* Discard plain text sub-blocks. */
    discard_sub_blocks(gif);
}

static void read_graphic_control_ext(gd_GIF* gif) {
    uint8_t rdit;

    /* Discard block size (always 0x04). */
    f_gif_seek(gif, 1, LV_FS_SEEK_CUR);
    rdit = f_gif_read_u8(gif);
    gif->gce.disposal = (rdit >> 2) & 3;
    gif->gce.input = rdit & 2;
    gif->gce.transparency = rdit & 1;
    gif->gce.delay = read_num(gif);
    gif->gce.tindex = f_gif_read_u8(gif);
    /* Skip block terminator. */
    f_gif_seek(gif, 1, LV_FS_SEEK_CUR);
}

static void read_comment_ext(gd_GIF* gif) {
    if (gif->comment) {
        size_t sub_block = (size_t)f_gif_seek(gif, 0, LV_FS_SEEK_CUR);
        gif->comment(gif);
        f_gif_seek(gif, sub_block, LV_FS_SEEK_SET);
    }
    /* Discard comment sub-blocks. */
    discard_sub_blocks(gif);
}

static void read_application_ext(gd_GIF* gif) {
    char app_id[8];
    char app_auth_code[3];
    uint16_t loop_count;

    /* Discard block size (always 0x0B). */
    f_gif_seek(gif, 1, LV_FS_SEEK_CUR);
    /* Application Identifier. */
    f_gif_read(gif, app_id, 8);
    /* Application Authentication Code. */
    f_gif_read(gif, app_auth_code, 3);
    if (!strncmp(app_id, "NETSCAPE", sizeof(app_id))) {
        /* Discard block size (0x03) and constant byte (0x01). */
        f_gif_seek(gif, 2, LV_FS_SEEK_CUR);
        loop_count = read_num(gif);
        if (gif->loop_count < 0) {
            if (loop_count == 0) {
                gif->loop_count = 0;
            } else {
                gif->loop_count = loop_count + 1;
            }
        }
        /* Skip block terminator. */
        f_gif_seek(gif, 1, LV_FS_SEEK_CUR);
    } else if (gif->application) {
        size_t sub_block = (size_t)f_gif_seek(gif, 0, LV_FS_SEEK_CUR);
        gif->application(gif, app_id, app_auth_code);
        f_gif_seek(gif, sub_block, LV_FS_SEEK_SET);
        discard_sub_blocks(gif);
    } else {
        discard_sub_blocks(gif);
    }
}

static void read_ext(gd_GIF* gif) {
    uint8_t label = f_gif_read_u8(gif);

    switch (label) {
        case 0x01:
            read_plain_text_ext(gif);
            break;
        case 0xF9:
            read_graphic_control_ext(gif);
            break;
        case 0xFE:
            read_comment_ext(gif);
            break;
        case 0xFF:
            read_application_ext(gif);
            break;
        default:
            ESP_LOGW(TAG, "unknown extension: %02X\n", label);
            discard_sub_blocks(gif);
    }
}

static inline uint16_t get_key_fast(gd_GIF* gif, int key_size, uint8_t* sub_len, uint8_t* sub_done,
                                    uint32_t* bit_buf, int* bit_cnt) {
    while (*bit_cnt < key_size) {
        if (*sub_len == 0) {
            if (*sub_done) {
                return 0x1000;
            }
            uint8_t next_len = f_gif_read_u8(gif);
            if (next_len == 0) {
                *sub_done = 1;
                return 0x1000;
            }
            *sub_len = next_len;
        }
        *bit_buf |= ((uint32_t)f_gif_read_u8(gif)) << (*bit_cnt);
        *bit_cnt += 8;
        (*sub_len)--;
    }
    uint16_t key = (uint16_t)(*bit_buf & ((1u << key_size) - 1u));
    *bit_buf >>= key_size;
    *bit_cnt -= key_size;
    return key;
}

/* Zero-division, zero-realloc, single-pass stack-based LZW decompressor.
 * Return 0 on success or -1 on parse/overflow error. */
static int read_image_data(gd_GIF* gif, int interlace) {
    uint8_t sub_len = 0;
    uint8_t sub_done = 0;
    uint32_t bit_buf = 0;
    int bit_cnt = 0;
    int ret = 0;
    int key_size = (int)f_gif_read_u8(gif);
    if (key_size < 2 || key_size >= LZW_MAXBITS) {
        ESP_LOGW(TAG, "Invalid LZW key size: %d", key_size);
        discard_sub_blocks(gif);
        return -1;
    }

    uint16_t clear_code = (uint16_t)(1u << key_size);
    uint16_t stop_code = (uint16_t)(clear_code + 1u);
    uint16_t new_codes = (uint16_t)(clear_code + 2u);

    int linesize = gif->width;
    uint8_t* ptr_base = &gif->frame[(size_t)gif->fy * (size_t)linesize + gif->fx];
    uint8_t* ptr_row_start = ptr_base;
    uint8_t* ptr = ptr_row_start;
    int y = 0;
    int pass = 0;

    uint8_t* p_stack = gif->lzw_cache;
    uint8_t* p_stack_end = p_stack + LZW_TABLE_SIZE;
    uint8_t* p_suffix = gif->lzw_cache + LZW_TABLE_SIZE;
    uint16_t* p_prefix = (uint16_t*)(gif->lzw_cache + LZW_TABLE_SIZE * 2);

    int frm_off = 0;
    int frm_size = (int)gif->fw * (int)gif->fh;
    int curr_size = key_size + 1;
    int top_slot = 1 << curr_size;
    int slot = new_codes;
    int first_value = -1;
    int last_key = -1;
    uint8_t* sp = p_stack;

    while (frm_off < frm_size) {
        while (sp > p_stack) {
            if (frm_off >= frm_size) {
                ESP_LOGW(TAG, "LZW table token overflows the frame buffer");
                ret = -1;
                goto finish;
            }
            *ptr++ = *(--sp);
            frm_off += 1;
            if ((ptr - ptr_row_start) == gif->fw) {
                if (interlace) {
                    switch (pass) {
                        case 0:
                        case 1:
                            y += 8;
                            ptr_row_start += linesize * 8;
                            break;
                        case 2:
                            y += 4;
                            ptr_row_start += linesize * 4;
                            break;
                        case 3:
                            y += 2;
                            ptr_row_start += linesize * 2;
                            break;
                        default:
                            break;
                    }
                    while (y >= gif->fh && pass < 4) {
                        y = 4 >> pass;
                        ptr_row_start = ptr_base + (size_t)linesize * (size_t)y;
                        pass++;
                    }
                } else {
                    ptr_row_start += linesize;
                }
                ptr = ptr_row_start;
            }
        }

        uint16_t key = get_key_fast(gif, curr_size, &sub_len, &sub_done, &bit_buf, &bit_cnt);

        if (key == stop_code || key >= LZW_TABLE_SIZE) {
            break;
        }

        if (key == clear_code) {
            curr_size = key_size + 1;
            slot = new_codes;
            top_slot = 1 << curr_size;
            first_value = last_key = -1;
            sp = p_stack;
            continue;
        }

        uint16_t curr_code = key;
        if (curr_code == slot && first_value >= 0) {
            if (sp >= p_stack_end) {
                ret = -1;
                goto finish;
            }
            *sp++ = (uint8_t)first_value;
            curr_code = (uint16_t)last_key;
        } else if (curr_code >= slot) {
            break;
        }

        while (curr_code >= new_codes) {
            if (sp >= p_stack_end) {
                ret = -1;
                goto finish;
            }
            *sp++ = p_suffix[curr_code];
            curr_code = p_prefix[curr_code];
        }
        if (sp >= p_stack_end) {
            ret = -1;
            goto finish;
        }
        *sp++ = (uint8_t)curr_code;

        if (slot < top_slot && last_key >= 0) {
            p_suffix[slot] = (uint8_t)curr_code;
            p_prefix[slot++] = (uint16_t)last_key;
        }
        first_value = curr_code;
        last_key = key;
        if (slot >= top_slot) {
            if (curr_size < LZW_MAXBITS) {
                top_slot <<= 1;
                curr_size += 1;
            }
        }
    }

finish:
    if (sub_len > 0) {
        f_gif_seek(gif, sub_len, LV_FS_SEEK_CUR);
    }
    if (!sub_done) {
        discard_sub_blocks(gif);
    }
    return ret;
}

/* Read image.
 * Return 0 on success or -1 on parse/overflow error. */
static int read_image(gd_GIF* gif) {
    uint8_t fisrz;
    int interlace;

    /* Image Descriptor. */
    gif->fx = read_num(gif);
    gif->fy = read_num(gif);
    gif->fw = read_num(gif);
    gif->fh = read_num(gif);
    if (gif->fx + (uint32_t)gif->fw > gif->width || gif->fy + (uint32_t)gif->fh > gif->height) {
        ESP_LOGW(TAG, "Frame coordinates out of image bounds");
        return -1;
    }
    fisrz = f_gif_read_u8(gif);
    interlace = fisrz & 0x40;
    /* Ignore Sort Flag. */
    /* Local Color Table? */
    if (fisrz & 0x80) {
        /* Read LCT */
        gif->lct.size = 1 << ((fisrz & 0x07) + 1);
        f_gif_read(gif, gif->lct.colors, 3 * gif->lct.size);
        if (gif->is_rgb565) {
            build_palette_rgb565(&gif->lct);
        }
        gif->palette = &gif->lct;
    } else {
        gif->palette = &gif->gct;
    }
    /* Image Data. */
    return read_image_data(gif, interlace);
}

static void render_frame_rect(gd_GIF* gif, uint8_t* buffer) {
    if (gif->fw == 0 || gif->fh == 0) {
        return;
    }
    if (gif->is_rgb565) {
        uint16_t* dst16 = (uint16_t*)buffer;
        const uint16_t* pal16 = gif->palette->colors565;
        const uint8_t* src = gif->frame;

        if (!gif->gce.transparency && gif->fx == 0 && gif->fw == gif->width) {
            size_t base = (size_t)gif->fy * (size_t)gif->width;
            size_t count = (size_t)gif->fw * (size_t)gif->fh;
            const uint8_t* s = src + base;
            uint16_t* d = dst16 + base;
            for (size_t n = 0; n < count; n++) {
                d[n] = pal16[s[n]];
            }
        } else {
            size_t row = (size_t)gif->fy * (size_t)gif->width + gif->fx;
            for (uint16_t j = 0; j < gif->fh; j++) {
                const uint8_t* s = src + row;
                uint16_t* d = dst16 + row;
                if (!gif->gce.transparency) {
                    for (uint16_t k = 0; k < gif->fw; k++) {
                        d[k] = pal16[s[k]];
                    }
                } else {
                    uint8_t tindex = gif->gce.tindex;
                    for (uint16_t k = 0; k < gif->fw; k++) {
                        uint8_t index = s[k];
                        if (index != tindex) {
                            d[k] = pal16[index];
                        }
                    }
                }
                row += gif->width;
            }
        }
        return;
    }

    int i = gif->fy * gif->width + gif->fx;
#ifdef GIFDEC_RENDER_FRAME
    GIFDEC_RENDER_FRAME(&buffer[i * 4], gif->fw, gif->fh, gif->width, &gif->frame[i],
                        gif->palette->colors, gif->gce.transparency ? gif->gce.tindex : 0x100);
#else
    int j, k;
    uint8_t index, *color;

    for (j = 0; j < gif->fh; j++) {
        for (k = 0; k < gif->fw; k++) {
            index = gif->frame[(gif->fy + j) * gif->width + gif->fx + k];
            color = &gif->palette->colors[index * 3];
            if (!gif->gce.transparency || index != gif->gce.tindex) {
                buffer[(i + k) * 4 + 0] = *(color + 2);
                buffer[(i + k) * 4 + 1] = *(color + 1);
                buffer[(i + k) * 4 + 2] = *(color + 0);
                buffer[(i + k) * 4 + 3] = 0xFF;
            }
        }
        i += gif->width;
    }
#endif
}

static void fill_rect_bg(gd_GIF* gif, uint16_t rx, uint16_t ry, uint16_t rw, uint16_t rh,
                         const uint8_t bgcolor[3], uint16_t bg565, uint8_t opa) {
    if (rw == 0 || rh == 0) {
        return;
    }
    if (gif->is_rgb565) {
        uint16_t* dst16 = (uint16_t*)gif->canvas;
        size_t row = (size_t)ry * (size_t)gif->width + rx;
        for (uint16_t j = 0; j < rh; j++) {
            uint16_t* d = dst16 + row;
            for (uint16_t k = 0; k < rw; k++) {
                d[k] = bg565;
            }
            row += gif->width;
        }
        return;
    }

    int i = ry * gif->width + rx;
#ifdef GIFDEC_FILL_BG
    GIFDEC_FILL_BG(&(gif->canvas[i * 4]), rw, rh, gif->width, (uint8_t*)bgcolor, opa);
#else
    for (uint16_t j = 0; j < rh; j++) {
        for (uint16_t k = 0; k < rw; k++) {
            gif->canvas[(i + k) * 4 + 0] = bgcolor[2];
            gif->canvas[(i + k) * 4 + 1] = bgcolor[1];
            gif->canvas[(i + k) * 4 + 2] = bgcolor[0];
            gif->canvas[(i + k) * 4 + 3] = opa;
        }
        i += gif->width;
    }
#endif
}

/* Return 1 if got a frame; 0 if got GIF trailer; -1 if error. */
int gd_get_frame(gd_GIF* gif) {
    uint8_t sep;
    uint8_t had_prev = gif->has_prev_frame;
    uint8_t prev_disposal = gif->gce.disposal;
    uint8_t prev_transparency = (uint8_t)gif->gce.transparency;
    uint16_t prev_fx = gif->fx;
    uint16_t prev_fy = gif->fy;
    uint16_t prev_fw = gif->fw;
    uint16_t prev_fh = gif->fh;
    uint8_t prev_bgcolor[3] = {
        gif->palette->colors[gif->bgindex * 3 + 0],
        gif->palette->colors[gif->bgindex * 3 + 1],
        gif->palette->colors[gif->bgindex * 3 + 2],
    };
    uint16_t prev_bg565 = gif->palette->colors565[gif->bgindex];

    /* Preserve upstream disposal=0/1 semantics only when caller did not already
     * render the previous frame into gif->canvas (eliminates 2x canvas writes). */
    if (had_prev && prev_disposal != 2 && prev_disposal != 3 && !gif->canvas_rendered) {
        render_frame_rect(gif, gif->canvas);
    }

    sep = f_gif_read_u8(gif);
    while (sep != ',') {
        if (sep == ';') {
            f_gif_seek(gif, (size_t)gif->anim_start, LV_FS_SEEK_SET);
            if (gif->loop_count == 1 || gif->loop_count < 0) {
                return 0;
            } else if (gif->loop_count > 1) {
                gif->loop_count--;
            }
        } else if (sep == '!') {
            read_ext(gif);
        } else {
            return -1;
        }
        sep = f_gif_read_u8(gif);
    }
    if (read_image(gif) == -1) {
        return -1;
    }

    /* For disposal=2, skip the background fill whenever the new frame is opaque
     * and completely overwrites the previous frame's dirty rectangle. */
    if (had_prev && prev_disposal == 2) {
        bool covered = (!gif->gce.transparency && gif->fx <= prev_fx && gif->fy <= prev_fy &&
                        (uint32_t)gif->fx + gif->fw >= (uint32_t)prev_fx + prev_fw &&
                        (uint32_t)gif->fy + gif->fh >= (uint32_t)prev_fy + prev_fh);
        if (!covered) {
            fill_rect_bg(gif, prev_fx, prev_fy, prev_fw, prev_fh, prev_bgcolor, prev_bg565,
                         prev_transparency ? 0x00 : 0xFF);
        }
    }

    gif->has_prev_frame = 1;
    gif->canvas_rendered = 0;
    return 1;
}

void gd_render_frame(gd_GIF* gif, uint8_t* buffer) {
    render_frame_rect(gif, buffer);
    if (buffer == gif->canvas) {
        gif->canvas_rendered = 1;
    }
}

void gd_rewind(gd_GIF* gif) {
    gif->loop_count = -1;
    gif->has_prev_frame = 0;
    gif->canvas_rendered = 0;
    gif->fw = 0;
    gif->fh = 0;
    gif->gce.delay = 0;
    f_gif_seek(gif, (size_t)gif->anim_start, LV_FS_SEEK_SET);
}

void gd_close_gif(gd_GIF* gif) {
    f_gif_close(gif);
    lv_free(gif);
}

static bool f_gif_open(gd_GIF* gif, const void* path, size_t data_size, bool is_file) {
    gif->f_rw_p = 0;
    gif->data = NULL;
    gif->data_size = data_size;
    gif->is_file = is_file ? 1u : 0u;

    if (is_file) {
        lv_fs_res_t res = lv_fs_open(&gif->fd, path, LV_FS_MODE_RD);
        if (res != LV_FS_RES_OK)
            return false;
        else
            return true;
    } else {
        gif->data = (const char*)path;
        return gif->data != NULL;
    }
}

static inline uint8_t f_gif_read_u8(gd_GIF* gif) {
    if (!gif->is_file) {
        return ((const uint8_t*)gif->data)[gif->f_rw_p++];
    }
    uint8_t b = 0;
    lv_fs_read(&gif->fd, &b, 1, NULL);
    return b;
}

static void f_gif_read(gd_GIF* gif, void* buf, size_t len) {
    if (gif->is_file) {
        lv_fs_read(&gif->fd, buf, len, NULL);
    } else {
        memcpy(buf, &gif->data[gif->f_rw_p], len);
        gif->f_rw_p += (uint32_t)len;
    }
}

static int f_gif_seek(gd_GIF* gif, size_t pos, int k) {
    if (gif->is_file) {
        lv_fs_seek(&gif->fd, pos, k);
        uint32_t x;
        lv_fs_tell(&gif->fd, &x);
        return (int)x;
    } else {
        if (k == LV_FS_SEEK_CUR)
            gif->f_rw_p += (uint32_t)pos;
        else if (k == LV_FS_SEEK_SET)
            gif->f_rw_p = (uint32_t)pos;
        return (int)gif->f_rw_p;
    }
}

static void f_gif_close(gd_GIF* gif) {
    if (gif->is_file) {
        lv_fs_close(&gif->fd);
    }
}
