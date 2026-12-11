#ifndef _CORES3_AUDIO_CODEC_H
#define _CORES3_AUDIO_CODEC_H

#include <driver/i2c_master.h>
#include <esp_codec_dev.h>
#include <esp_codec_dev_defaults.h>

#include <atomic>
#include <mutex>
#include <vector>

#include "audio_codec.h"
#include "software_aec_diag.h"
#include "software_aec_ref.h"

class CoreS3AudioCodec : public AudioCodec {
private:
    const audio_codec_data_if_t* data_if_ = nullptr;
    const audio_codec_ctrl_if_t* out_ctrl_if_ = nullptr;
    const audio_codec_if_t* out_codec_if_ = nullptr;
    const audio_codec_ctrl_if_t* in_ctrl_if_ = nullptr;
    const audio_codec_if_t* in_codec_if_ = nullptr;
    const audio_codec_gpio_if_t* gpio_if_ = nullptr;

    esp_codec_dev_handle_t output_dev_ = nullptr;
    esp_codec_dev_handle_t input_dev_ = nullptr;
    std::mutex input_mutex_;
    SoftwareAecRef aec_ref_;
    SoftwareAecDiag aec_diag_;
    std::vector<int16_t> mic_read_buf_;
    std::vector<int16_t> ref_read_buf_;
    std::atomic<float> wake_threshold_override_{0.0f};
    std::mutex diag_persist_mutex_;
    bool diag_nvs_dirty_ = false;
    char diag_nvs_buf_[SoftwareAecDiag::kMaxCompactHeaderBytes] = {};

    void CreateDuplexChannels(gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout,
                              gpio_num_t din);

    virtual int Read(int16_t* dest, int samples) override;
    virtual int Write(const int16_t* data, int samples) override;

public:
    CoreS3AudioCodec(void* i2c_master_handle, int input_sample_rate, int output_sample_rate,
                     gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout,
                     gpio_num_t din, uint8_t aw88298_addr, uint8_t es7210_addr,
                     bool input_reference);
    virtual ~CoreS3AudioCodec();

    virtual void Start() override;
    virtual void SetOutputVolume(int volume) override;
    virtual void SetInputGain(float gain) override;
    virtual void EnableInput(bool enable) override;
    virtual void EnableOutput(bool enable) override;
    virtual void ObserveAfeOutput(const int16_t* samples, size_t count) override;
    virtual void UpdateAfeDiagState(bool aec_enabled, bool wakenet_enabled,
                                    const char* afe_mode) override;
    virtual bool IsPlaybackReferenceActive() const override;
    virtual float GetWakeWordThresholdOverride() const override;
    virtual void OnPeriodicTick() override;

    void SetSoftwareAecDelayMs(int delay_ms);
    int GetSoftwareAecDelayMs() const;
    void SetWakeWordThresholdOverride(float threshold);
    SoftwareAecRef::Stats GetAecRefStats() const;
    SoftwareAecDiag::Snapshot GetAecDiagSnapshot() const;
};

#endif  // _CORES3_AUDIO_CODEC_H
