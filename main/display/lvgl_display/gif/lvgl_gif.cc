#include "lvgl_gif.h"
#include <esp_log.h>
#include <algorithm>
#include <cstring>

#if defined(__has_include)
#if __has_include(<sdkconfig.h>)
#include <sdkconfig.h>
#endif
#endif

#define TAG "LvglGif"

namespace {
constexpr uint32_t kMinTimerPeriodMs = 10;

uint32_t DefaultMinFrameDelayMs() {
#ifdef CONFIG_LVGL_GIF_MIN_FRAME_DELAY_MS
    return static_cast<uint32_t>(CONFIG_LVGL_GIF_MIN_FRAME_DELAY_MS);
#else
    return 0;
#endif
}
}  // namespace

LvglGif::LvglGif(const lv_img_dsc_t* img_dsc)
    : gif_(nullptr),
      timer_(nullptr),
      last_call_(0),
      current_frame_delay_ms_(0),
      min_frame_delay_ms_(DefaultMinFrameDelayMs()),
      playing_(false),
      loaded_(false),
      loop_delay_ms_(0),
      loop_waiting_(false),
      loop_wait_start_(0) {
    if (!img_dsc || !img_dsc->data) {
        ESP_LOGE(TAG, "Invalid image descriptor");
        return;
    }

    gif_ = gd_open_gif_data_with_size(img_dsc->data, img_dsc->data_size);
    if (!gif_) {
        ESP_LOGE(TAG, "Failed to open GIF from image descriptor");
        return;
    }

    // Setup LVGL image descriptor (opaque GIFs render directly to RGB565 on 16-bit displays)
    const uint8_t bpp = gif_->is_rgb565 ? 2 : 4;
    memset(&img_dsc_, 0, sizeof(img_dsc_));
    img_dsc_.header.magic = LV_IMAGE_HEADER_MAGIC;
    img_dsc_.header.flags = LV_IMAGE_FLAGS_MODIFIABLE;
    img_dsc_.header.cf = gif_->is_rgb565 ? LV_COLOR_FORMAT_RGB565 : LV_COLOR_FORMAT_ARGB8888;
    img_dsc_.header.w = gif_->width;
    img_dsc_.header.h = gif_->height;
    img_dsc_.header.stride = gif_->width * bpp;
    img_dsc_.data = gif_->canvas;
    img_dsc_.data_size = static_cast<uint32_t>(gif_->width) * gif_->height * bpp;

    // Render initial background/frame state
    if (gif_->canvas) {
        gd_render_frame(gif_, gif_->canvas);
    }

    loaded_ = true;
    ESP_LOGD(TAG, "GIF loaded from image descriptor: %dx%d (%s, min_delay=%lu ms)", gif_->width,
             gif_->height, gif_->is_rgb565 ? "RGB565" : "ARGB8888",
             static_cast<unsigned long>(min_frame_delay_ms_));
}

// Destructor
LvglGif::~LvglGif() { Cleanup(); }

// LvglImage interface implementation
const lv_img_dsc_t* LvglGif::image_dsc() const {
    if (!loaded_) {
        return nullptr;
    }
    return &img_dsc_;
}

void LvglGif::ScheduleTimer(uint32_t delay_ms) {
    if (!timer_) {
        return;
    }
    const uint32_t period_ms = std::max(delay_ms, kMinTimerPeriodMs);
    lv_timer_set_period(timer_, period_ms);
    lv_timer_reset(timer_);
}

// Animation control methods
void LvglGif::Start() {
    if (!loaded_ || !gif_) {
        ESP_LOGW(TAG, "GIF not loaded, cannot start");
        return;
    }

    if (!timer_) {
        timer_ = lv_timer_create(
            [](lv_timer_t* timer) {
                LvglGif* gif_obj = static_cast<LvglGif*>(lv_timer_get_user_data(timer));
                gif_obj->NextFrame();
            },
            std::max(min_frame_delay_ms_, kMinTimerPeriodMs), this);
    }

    if (timer_) {
        playing_ = true;
        loop_waiting_ = false;  // Reset loop waiting state
        current_frame_delay_ms_ = 0;
        last_call_ = lv_tick_get();
        lv_timer_resume(timer_);
        lv_timer_reset(timer_);

        // Render first frame immediately and schedule exact next-frame wake period
        NextFrame();

        ESP_LOGD(TAG, "GIF animation started");
    }
}

void LvglGif::Pause() {
    if (timer_) {
        playing_ = false;
        lv_timer_pause(timer_);
        ESP_LOGD(TAG, "GIF animation paused");
    }
}

void LvglGif::Resume() {
    if (!loaded_ || !gif_) {
        ESP_LOGW(TAG, "GIF not loaded, cannot resume");
        return;
    }

    if (timer_) {
        playing_ = true;
        uint32_t remaining_ms = kMinTimerPeriodMs;
        if (loop_waiting_) {
            uint32_t wait_elapsed = lv_tick_elaps(loop_wait_start_);
            remaining_ms =
                wait_elapsed < loop_delay_ms_ ? (loop_delay_ms_ - wait_elapsed) : kMinTimerPeriodMs;
        } else {
            uint32_t elapsed = lv_tick_elaps(last_call_);
            remaining_ms = elapsed < current_frame_delay_ms_ ? (current_frame_delay_ms_ - elapsed)
                                                             : kMinTimerPeriodMs;
        }
        ScheduleTimer(remaining_ms);
        lv_timer_resume(timer_);
        ESP_LOGD(TAG, "GIF animation resumed");
    }
}

void LvglGif::Stop() {
    if (timer_) {
        playing_ = false;
        lv_timer_pause(timer_);
    }

    // Reset loop waiting and timing state
    loop_waiting_ = false;
    current_frame_delay_ms_ = 0;

    if (gif_) {
        gd_rewind(gif_);
        ESP_LOGD(TAG, "GIF animation stopped and rewound");
    }
}

bool LvglGif::IsPlaying() const { return playing_; }

bool LvglGif::IsLoaded() const { return loaded_; }

int32_t LvglGif::GetLoopCount() const {
    if (!loaded_ || !gif_) {
        return -1;
    }
    return gif_->loop_count;
}

void LvglGif::SetLoopCount(int32_t count) {
    if (!loaded_ || !gif_) {
        ESP_LOGW(TAG, "GIF not loaded, cannot set loop count");
        return;
    }
    gif_->loop_count = count;
}

uint32_t LvglGif::GetLoopDelay() const { return loop_delay_ms_; }

void LvglGif::SetLoopDelay(uint32_t delay_ms) {
    loop_delay_ms_ = delay_ms;
    ESP_LOGD(TAG, "Loop delay set to %lu ms", static_cast<unsigned long>(delay_ms));
}

uint32_t LvglGif::GetMinFrameDelayMs() const { return min_frame_delay_ms_; }

void LvglGif::SetMinFrameDelayMs(uint32_t min_delay_ms) {
    min_frame_delay_ms_ = min_delay_ms;
    if (playing_ && gif_ && current_frame_delay_ms_ > 0) {
        current_frame_delay_ms_ =
            std::max(static_cast<uint32_t>(gif_->gce.delay) * 10u, min_frame_delay_ms_);
    }
}

uint16_t LvglGif::width() const {
    if (!loaded_ || !gif_) {
        return 0;
    }
    return gif_->width;
}

uint16_t LvglGif::height() const {
    if (!loaded_ || !gif_) {
        return 0;
    }
    return gif_->height;
}

void LvglGif::SetFrameCallback(std::function<void()> callback) { frame_callback_ = callback; }

void LvglGif::NextFrame() {
    if (!loaded_ || !gif_ || !playing_) {
        return;
    }

    // Check if we're in loop wait state (only for infinite loop GIFs with delay)
    if (loop_waiting_) {
        uint32_t wait_elapsed = lv_tick_elaps(loop_wait_start_);
        if (wait_elapsed < loop_delay_ms_) {
            ScheduleTimer(loop_delay_ms_ - wait_elapsed);
            return;
        }
        // Loop delay completed, continue playing
        loop_waiting_ = false;
        ESP_LOGD(TAG, "Loop delay completed, continuing GIF");
    }

    // Check if enough time has passed for the next frame
    uint32_t elapsed = lv_tick_elaps(last_call_);
    if (elapsed < current_frame_delay_ms_) {
        ScheduleTimer(current_frame_delay_ms_ - elapsed);
        return;
    }

    last_call_ = lv_tick_get();

    // Save file position before getting next frame to detect loop
    uint32_t pos_before = gif_->f_rw_p;

    // Get next frame
    int has_next = gd_get_frame(gif_);
    if (has_next <= 0) {
        // Animation truly finished (non-infinite loop) or decode error
        playing_ = false;
        if (timer_) {
            lv_timer_pause(timer_);
        }
        ESP_LOGD(TAG, "GIF animation completed");
        return;
    }

    // Detect loop by checking if file position jumped back (rewound to start)
    // This works for looping GIFs regardless of when loop_count is set
    if (loop_delay_ms_ > 0 && gif_->f_rw_p < pos_before) {
        // File position decreased, meaning GIF looped back to beginning
        // Start waiting before rendering this frame
        loop_waiting_ = true;
        loop_wait_start_ = lv_tick_get();
        ScheduleTimer(loop_delay_ms_);
        ESP_LOGD(TAG, "GIF completed one cycle, waiting %lu ms before next loop",
                 static_cast<unsigned long>(loop_delay_ms_));
        return;
    }

    // Render current frame
    if (gif_->canvas) {
        gd_render_frame(gif_, gif_->canvas);

        // Call frame callback if set
        if (frame_callback_) {
            frame_callback_();
        }
    }

    // Schedule next wake precisely for this frame's effective delay
    current_frame_delay_ms_ =
        std::max(static_cast<uint32_t>(gif_->gce.delay) * 10u, min_frame_delay_ms_);
    ScheduleTimer(current_frame_delay_ms_);
}

void LvglGif::Cleanup() {
    // Stop and delete timer
    if (timer_) {
        lv_timer_delete(timer_);
        timer_ = nullptr;
    }

    // Close GIF decoder
    if (gif_) {
        gd_close_gif(gif_);
        gif_ = nullptr;
    }

    playing_ = false;
    loaded_ = false;
    current_frame_delay_ms_ = 0;

    // Clear image descriptor
    memset(&img_dsc_, 0, sizeof(img_dsc_));
}
