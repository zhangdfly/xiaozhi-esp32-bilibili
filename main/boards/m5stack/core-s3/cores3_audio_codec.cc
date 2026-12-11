#include "cores3_audio_codec.h"

#include <driver/i2c_master.h>
#include <driver/i2s_tdm.h>
#include <esp_log.h>
#include <esp_timer.h>

#include <algorithm>

#include "settings.h"

#define TAG "CoreS3AudioCodec"

namespace {
constexpr float kCoreS3MinInputGainDb = 0.0f;
constexpr float kCoreS3MaxInputGainDb = 37.5f;
// Steady-state high-water = 60 ms I2S TX DMA depth + 10 ms jitter margin.
// Backing capacity = 160 ms accommodates 0..80 ms runtime startup delay without realloc.
constexpr size_t kSoftwareAecBaseMaxBufferMs = 70;
constexpr size_t kSoftwareAecBackingMaxBufferMs = 160;
constexpr size_t kSoftwareAecIdleRearmMs = 100;
constexpr int kSoftwareAecMinDelayMs = 0;
constexpr int kSoftwareAecMaxDelayMs = 80;
constexpr int kWakeThresholdMinPct = 40;
constexpr int kWakeThresholdMaxPct = 90;
constexpr char kNvsWakeThresholdKey[] = "wake_thr_pct";
static_assert(sizeof(kNvsWakeThresholdKey) - 1 <= 15, "NVS key must be <= 15 chars");
#ifdef CONFIG_CORES3_SOFTWARE_AEC_REF_DELAY_MS
constexpr size_t kSoftwareAecRefDelayMs = CONFIG_CORES3_SOFTWARE_AEC_REF_DELAY_MS;
#else
constexpr size_t kSoftwareAecRefDelayMs = 0;
#endif
}  // namespace

CoreS3AudioCodec::CoreS3AudioCodec(void* i2c_master_handle, int input_sample_rate,
                                   int output_sample_rate, gpio_num_t mclk, gpio_num_t bclk,
                                   gpio_num_t ws, gpio_num_t dout, gpio_num_t din,
                                   uint8_t aw88298_addr, uint8_t es7210_addr, bool input_reference)
    : aec_ref_(static_cast<size_t>(output_sample_rate) * kSoftwareAecBaseMaxBufferMs / 1000,
               static_cast<size_t>(output_sample_rate) * kSoftwareAecRefDelayMs / 1000,
               static_cast<size_t>(output_sample_rate) * kSoftwareAecIdleRearmMs / 1000,
               static_cast<size_t>(output_sample_rate) * kSoftwareAecBackingMaxBufferMs / 1000) {
    duplex_ = true;                              // 是否双工
    input_reference_ = input_reference;          // 是否使用参考输入，实现回声消除
    input_channels_ = input_reference_ ? 2 : 1;  // 输入通道数
    input_sample_rate_ = input_sample_rate;
    output_sample_rate_ = output_sample_rate;
#ifdef CONFIG_CORES3_INPUT_GAIN_DB
    input_gain_ = std::clamp(static_cast<float>(CONFIG_CORES3_INPUT_GAIN_DB), kCoreS3MinInputGainDb,
                             kCoreS3MaxInputGainDb);
#else
    input_gain_ = 30.0f;
#endif

    CreateDuplexChannels(mclk, bclk, ws, dout, din);

    // Do initialize of related interface: data_if, ctrl_if and gpio_if
    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = I2S_NUM_0,
        .rx_handle = rx_handle_,
        .tx_handle = tx_handle_,
    };
    data_if_ = audio_codec_new_i2s_data(&i2s_cfg);
    assert(data_if_ != NULL);

    // Audio Output(Speaker)
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = (i2c_port_t)1,
        .addr = aw88298_addr,
        .bus_handle = i2c_master_handle,
    };
    out_ctrl_if_ = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(out_ctrl_if_ != NULL);

    gpio_if_ = audio_codec_new_gpio();
    assert(gpio_if_ != NULL);

    aw88298_codec_cfg_t aw88298_cfg = {};
    aw88298_cfg.ctrl_if = out_ctrl_if_;
    aw88298_cfg.gpio_if = gpio_if_;
    aw88298_cfg.reset_pin = GPIO_NUM_NC;
    aw88298_cfg.hw_gain.pa_voltage = 5.0;
    aw88298_cfg.hw_gain.codec_dac_voltage = 3.3;
    aw88298_cfg.hw_gain.pa_gain = 1;
    out_codec_if_ = aw88298_codec_new(&aw88298_cfg);
    assert(out_codec_if_ != NULL);

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_OUT,
        .codec_if = out_codec_if_,
        .data_if = data_if_,
    };
    output_dev_ = esp_codec_dev_new(&dev_cfg);
    assert(output_dev_ != NULL);

    // Audio Input(Microphone)
    i2c_cfg.addr = es7210_addr;
    in_ctrl_if_ = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(in_ctrl_if_ != NULL);

    es7210_codec_cfg_t es7210_cfg = {};
    es7210_cfg.ctrl_if = in_ctrl_if_;
    es7210_cfg.mic_selected = ES7210_SEL_MIC1 | ES7210_SEL_MIC2 | ES7210_SEL_MIC3;
    in_codec_if_ = es7210_codec_new(&es7210_cfg);
    assert(in_codec_if_ != NULL);

    dev_cfg.dev_type = ESP_CODEC_DEV_TYPE_IN;
    dev_cfg.codec_if = in_codec_if_;
    input_dev_ = esp_codec_dev_new(&dev_cfg);
    assert(input_dev_ != NULL);

    ESP_LOGI(TAG, "CoreS3AudioCodec initialized");
}

CoreS3AudioCodec::~CoreS3AudioCodec() {
    ESP_ERROR_CHECK(esp_codec_dev_close(output_dev_));
    esp_codec_dev_delete(output_dev_);
    ESP_ERROR_CHECK(esp_codec_dev_close(input_dev_));
    esp_codec_dev_delete(input_dev_);

    audio_codec_delete_codec_if(in_codec_if_);
    audio_codec_delete_ctrl_if(in_ctrl_if_);
    audio_codec_delete_codec_if(out_codec_if_);
    audio_codec_delete_ctrl_if(out_ctrl_if_);
    audio_codec_delete_gpio_if(gpio_if_);
    audio_codec_delete_data_if(data_if_);
}

void CoreS3AudioCodec::CreateDuplexChannels(gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws,
                                            gpio_num_t dout, gpio_num_t din) {
    assert(input_sample_rate_ == output_sample_rate_);

    ESP_LOGI(TAG, "Audio IOs: mclk: %d, bclk: %d, ws: %d, dout: %d, din: %d", mclk, bclk, ws, dout,
             din);

    i2s_chan_config_t chan_cfg = {
        .id = I2S_NUM_0,
        .role = I2S_ROLE_MASTER,
        .dma_desc_num = AUDIO_CODEC_DMA_DESC_NUM,
        .dma_frame_num = AUDIO_CODEC_DMA_FRAME_NUM,
        .auto_clear_after_cb = true,
        .auto_clear_before_cb = false,
        .intr_priority = 0,
    };
    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, &tx_handle_, &rx_handle_));

    i2s_std_config_t std_cfg = {
        .clk_cfg = {.sample_rate_hz = (uint32_t)output_sample_rate_,
                    .clk_src = I2S_CLK_SRC_DEFAULT,
                    .ext_clk_freq_hz = 0,
                    .mclk_multiple = I2S_MCLK_MULTIPLE_256},
        .slot_cfg = {.data_bit_width = I2S_DATA_BIT_WIDTH_16BIT,
                     .slot_bit_width = I2S_SLOT_BIT_WIDTH_AUTO,
                     .slot_mode = I2S_SLOT_MODE_STEREO,
                     .slot_mask = I2S_STD_SLOT_BOTH,
                     .ws_width = I2S_DATA_BIT_WIDTH_16BIT,
                     .ws_pol = false,
                     .bit_shift = true,
                     .left_align = true,
                     .big_endian = false,
                     .bit_order_lsb = false},
        .gpio_cfg = {.mclk = mclk,
                     .bclk = bclk,
                     .ws = ws,
                     .dout = dout,
                     .din = I2S_GPIO_UNUSED,
                     .invert_flags = {.mclk_inv = false, .bclk_inv = false, .ws_inv = false}}};

    i2s_tdm_config_t tdm_cfg = {
        .clk_cfg =
            {
                .sample_rate_hz = (uint32_t)input_sample_rate_,
                .clk_src = I2S_CLK_SRC_DEFAULT,
                .ext_clk_freq_hz = 0,
                .mclk_multiple = I2S_MCLK_MULTIPLE_256,
                .bclk_div = 8,
            },
        .slot_cfg = {.data_bit_width = I2S_DATA_BIT_WIDTH_16BIT,
                     .slot_bit_width = I2S_SLOT_BIT_WIDTH_AUTO,
                     .slot_mode = I2S_SLOT_MODE_STEREO,
                     .slot_mask = i2s_tdm_slot_mask_t(I2S_TDM_SLOT0 | I2S_TDM_SLOT1 |
                                                      I2S_TDM_SLOT2 | I2S_TDM_SLOT3),
                     .ws_width = I2S_TDM_AUTO_WS_WIDTH,
                     .ws_pol = false,
                     .bit_shift = true,
                     .left_align = false,
                     .big_endian = false,
                     .bit_order_lsb = false,
                     .skip_mask = false,
                     .total_slot = I2S_TDM_AUTO_SLOT_NUM},
        .gpio_cfg = {.mclk = mclk,
                     .bclk = bclk,
                     .ws = ws,
                     .dout = I2S_GPIO_UNUSED,
                     .din = din,
                     .invert_flags = {.mclk_inv = false, .bclk_inv = false, .ws_inv = false}}};

    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx_handle_, &std_cfg));
    ESP_ERROR_CHECK(i2s_channel_init_tdm_mode(rx_handle_, &tdm_cfg));
    ESP_ERROR_CHECK(i2s_channel_enable(tx_handle_));
    ESP_ERROR_CHECK(i2s_channel_enable(rx_handle_));
    ESP_LOGI(TAG, "Duplex channels created");
}

void CoreS3AudioCodec::Start() {
    AudioCodec::Start();
    Settings settings("audio", false);
    int saved_gain = settings.GetInt("input_gain_db", -1);
    if (saved_gain >= 0) {
        SetInputGain(static_cast<float>(saved_gain));
    }
    int saved_delay = settings.GetInt("aec_delay_ms", -1);
    if (saved_delay >= kSoftwareAecMinDelayMs && saved_delay <= kSoftwareAecMaxDelayMs) {
        SetSoftwareAecDelayMs(saved_delay);
    }
    int saved_thr_pct = settings.GetInt(kNvsWakeThresholdKey, 0);
    if (saved_thr_pct >= kWakeThresholdMinPct && saved_thr_pct <= kWakeThresholdMaxPct) {
        SetWakeWordThresholdOverride(static_cast<float>(saved_thr_pct) / 100.0f);
    }
    ESP_LOGI(TAG,
             "CoreS3AudioCodec configured mic gain: %.1f dB, sw_aec_delay: %d ms, wake_thr: %d%%",
             input_gain_, GetSoftwareAecDelayMs(), saved_thr_pct);
}

void CoreS3AudioCodec::ObserveAfeOutput(const int16_t* samples, size_t count) {
    aec_diag_.ObserveAfeOutput(samples, count);
}

void CoreS3AudioCodec::UpdateAfeDiagState(bool aec_enabled, bool wakenet_enabled,
                                          const char* afe_mode) {
    aec_diag_.UpdateAfeState(aec_enabled, wakenet_enabled, afe_mode);
}

void CoreS3AudioCodec::SetSoftwareAecDelayMs(int delay_ms) {
    const int clamped = std::clamp(delay_ms, kSoftwareAecMinDelayMs, kSoftwareAecMaxDelayMs);
    const size_t delay_samples =
        static_cast<size_t>(output_sample_rate_) * static_cast<size_t>(clamped) / 1000;
    aec_ref_.SetStartupDelaySamples(delay_samples);
    ESP_LOGI(TAG, "CoreS3 software AEC startup delay set to %d ms (%u samples)", clamped,
             static_cast<unsigned>(delay_samples));
}

int CoreS3AudioCodec::GetSoftwareAecDelayMs() const {
    if (output_sample_rate_ <= 0) {
        return 0;
    }
    return static_cast<int>(aec_ref_.startup_delay_samples() * 1000 /
                            static_cast<size_t>(output_sample_rate_));
}

SoftwareAecRef::Stats CoreS3AudioCodec::GetAecRefStats() const { return aec_ref_.GetStats(); }

SoftwareAecDiag::Snapshot CoreS3AudioCodec::GetAecDiagSnapshot() const {
    return aec_diag_.GetSnapshot();
}

bool CoreS3AudioCodec::IsPlaybackReferenceActive() const {
    return output_enabled_ && !aec_ref_.IsIdle();
}

float CoreS3AudioCodec::GetWakeWordThresholdOverride() const {
    return wake_threshold_override_.load(std::memory_order_relaxed);
}

void CoreS3AudioCodec::SetWakeWordThresholdOverride(float threshold) {
    float clamped = 0.0f;
    if (threshold > 0.0f) {
        clamped =
            std::clamp(threshold, kWakeThresholdMinPct / 100.0f, kWakeThresholdMaxPct / 100.0f);
    }
    wake_threshold_override_.store(clamped, std::memory_order_relaxed);
}

void CoreS3AudioCodec::OnPeriodicTick() {
    char summary[SoftwareAecDiag::kMaxCompactHeaderBytes] = {};
    {
        std::lock_guard<std::mutex> lock(diag_persist_mutex_);
        if (!diag_nvs_dirty_) {
            return;
        }
        std::memcpy(summary, diag_nvs_buf_, sizeof(summary));
        diag_nvs_dirty_ = false;
    }
    if (summary[0] != '\0') {
        Settings settings("audio", true);
        settings.SetString(SoftwareAecDiag::kNvsLastDiagKey, summary);
    }
}

void CoreS3AudioCodec::SetOutputVolume(int volume) {
    ESP_ERROR_CHECK(esp_codec_dev_set_out_vol(output_dev_, volume));
    AudioCodec::SetOutputVolume(volume);
}

void CoreS3AudioCodec::SetInputGain(float gain) {
    std::lock_guard<std::mutex> lock(input_mutex_);
    float clamped = std::clamp(gain, kCoreS3MinInputGainDb, kCoreS3MaxInputGainDb);
    AudioCodec::SetInputGain(clamped);
    if (input_enabled_ && input_dev_ != nullptr) {
        ESP_ERROR_CHECK_WITHOUT_ABORT(esp_codec_dev_set_in_channel_gain(
            input_dev_, ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0), input_gain_));
    }
}

void CoreS3AudioCodec::EnableInput(bool enable) {
    std::lock_guard<std::mutex> lock(input_mutex_);
    if (enable == input_enabled_) {
        return;
    }
    if (enable) {
        esp_codec_dev_sample_info_t fs = {
            .bits_per_sample = 16,
            .channel = 2,
            .channel_mask = ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0),
            .sample_rate = (uint32_t)output_sample_rate_,
            .mclk_multiple = 0,
        };
#if !CONFIG_CORES3_SOFTWARE_AEC
        if (input_reference_) {
            fs.channel_mask |= ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1);
        }
#endif
        ESP_ERROR_CHECK(esp_codec_dev_open(input_dev_, &fs));
        ESP_ERROR_CHECK(esp_codec_dev_set_in_channel_gain(
            input_dev_, ESP_CODEC_DEV_MAKE_CHANNEL_MASK(0), input_gain_));
        ESP_LOGI(TAG, "CoreS3 mic input enabled, gain=%.1f dB, sw_aec=%s (delay=%d ms)",
                 input_gain_,
#if CONFIG_CORES3_SOFTWARE_AEC
                 input_reference_ ? "on" : "off", GetSoftwareAecDelayMs()
#else
                 "off", 0
#endif
        );
    } else {
        ESP_ERROR_CHECK(esp_codec_dev_close(input_dev_));
    }
    AudioCodec::EnableInput(enable);
}

void CoreS3AudioCodec::EnableOutput(bool enable) {
    if (enable == output_enabled_) {
        return;
    }
    if (enable) {
        // Play 16bit 1 channel
        esp_codec_dev_sample_info_t fs = {
            .bits_per_sample = 16,
            .channel = 1,
            .channel_mask = 0,
            .sample_rate = (uint32_t)output_sample_rate_,
            .mclk_multiple = 0,
        };
        ESP_ERROR_CHECK(esp_codec_dev_open(output_dev_, &fs));
        ESP_ERROR_CHECK(esp_codec_dev_set_out_vol(output_dev_, output_volume_));
    } else {
        ESP_ERROR_CHECK(esp_codec_dev_close(output_dev_));
        aec_ref_.Reset();
    }
    AudioCodec::EnableOutput(enable);
}

int CoreS3AudioCodec::Read(int16_t* dest, int samples) {
    if (!input_enabled_ || samples <= 0) {
        return samples;
    }
#if CONFIG_CORES3_SOFTWARE_AEC
    if (input_reference_ && input_channels_ == 2) {
        const size_t frames = static_cast<size_t>(samples) / 2;
        if (frames == 0) {
            return 0;
        }
        if (mic_read_buf_.size() < frames) {
            mic_read_buf_.resize(frames);
            ref_read_buf_.resize(frames);
        }
        ESP_ERROR_CHECK_WITHOUT_ABORT(
            esp_codec_dev_read(input_dev_, mic_read_buf_.data(), frames * sizeof(int16_t)));
        aec_ref_.PopReference(ref_read_buf_.data(), frames);
        const bool should_log = aec_diag_.ObserveMicAndRef(
            mic_read_buf_.data(), ref_read_buf_.data(), frames, input_sample_rate_);
        const auto r = aec_ref_.GetStats();
        const int buf_ms = input_sample_rate_ > 0
                               ? static_cast<int>(r.buffered_samples * 1000 /
                                                  static_cast<size_t>(input_sample_rate_))
                               : 0;
        if (should_log) {
            const auto d = aec_diag_.GetSnapshot();
            ESP_LOGI(TAG,
                     "AEC diag: mic=%.0f peak=%u clip=%lu ref=%.0f out=%.0f erle=%.1fdB "
                     "lag=%dms(r=%.2f) buf=%dms ovf=%lu und=%lu delay=%dms aec=%d wn=%d mode=%s",
                     d.mic_rms, static_cast<unsigned>(d.mic_peak),
                     static_cast<unsigned long>(d.clip_samples), d.ref_rms, d.afe_out_rms,
                     d.erle_db, d.est_lag_ms, d.corr_peak, buf_ms,
                     static_cast<unsigned long>(r.overflow_count),
                     static_cast<unsigned long>(r.underrun_count), GetSoftwareAecDelayMs(),
                     d.aec_enabled ? 1 : 0, d.wakenet_enabled ? 1 : 0, d.afe_mode);
        }
        char summary[SoftwareAecDiag::kMaxCompactHeaderBytes] = {};
        if (aec_diag_.TakePendingNvsSummary(esp_timer_get_time() / 1000, buf_ms,
                                            static_cast<int>(input_gain_ + 0.5f), summary,
                                            sizeof(summary))) {
            std::lock_guard<std::mutex> lock(diag_persist_mutex_);
            std::memcpy(diag_nvs_buf_, summary, sizeof(diag_nvs_buf_));
            diag_nvs_dirty_ = true;
        }
        SoftwareAecRef::InterleaveMicAndRef(mic_read_buf_.data(), ref_read_buf_.data(), dest,
                                            frames);
        return static_cast<int>(frames * 2);
    }
#endif
    ESP_ERROR_CHECK_WITHOUT_ABORT(
        esp_codec_dev_read(input_dev_, (void*)dest, samples * sizeof(int16_t)));
    return samples;
}

int CoreS3AudioCodec::Write(const int16_t* data, int samples) {
    if (!output_enabled_ || samples <= 0) {
        return samples;
    }
#if CONFIG_CORES3_SOFTWARE_AEC
    if (input_reference_) {
        // Pace writes in 10 ms (AUDIO_CODEC_DMA_FRAME_NUM = 240 frames @ 24 kHz)
        // sub-chunks and enqueue each chunk into aec_ref_ right after TX DMA
        // accepts it. This locks steady-state ref depth to TX DMA (60..70 ms)
        // across both 20 ms Bilibili and 60 ms TTS bursts and caps backlog at
        // 70 ms so AudioInputTask pauses never cause anti-causal lag drift.
        int offset = 0;
        while (offset < samples && output_enabled_) {
            const int chunk = std::min(samples - offset, AUDIO_CODEC_DMA_FRAME_NUM);
            ESP_ERROR_CHECK_WITHOUT_ABORT(esp_codec_dev_write(
                output_dev_, const_cast<int16_t*>(data + offset), chunk * sizeof(int16_t)));
            aec_ref_.PushPlayback(data + offset, static_cast<size_t>(chunk));
            offset += chunk;
        }
        return offset;
    }
#endif
    ESP_ERROR_CHECK_WITHOUT_ABORT(
        esp_codec_dev_write(output_dev_, const_cast<int16_t*>(data), samples * sizeof(int16_t)));
    return samples;
}
