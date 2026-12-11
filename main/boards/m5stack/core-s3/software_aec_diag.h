#ifndef CORES3_SOFTWARE_AEC_DIAG_H_
#define CORES3_SOFTWARE_AEC_DIAG_H_

#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <mutex>

// Zero-allocation real-time software AEC diagnostic monitor for CoreS3.
//
// Tracks active-playback (ref_rms > 200) signal levels, ADC clipping, AFE
// output ERLE (20*log10(mic_rms / afe_out_rms)), and 1 kHz envelope
// cross-correlation lag estimation across [-30 ms, +100 ms]:
//   - positive est_lag_ms: M lags R (causal, required for AEC convergence)
//   - negative est_lag_ms: R lags M (anti-causal, AEC cannot cancel echo)
//
// Envelope correlation (mean-removed normalized Pearson r on 1 ms |x| bins)
// is invariant to speaker polarity inversion and enclosure phase shifts while
// costing < 0.5 ms CPU once per active second.
class SoftwareAecDiag {
public:
    static constexpr float kActiveRefRmsThreshold = 200.0f;
    static constexpr int16_t kClipThreshold = 32700;
    static constexpr size_t kEnvBufSize = 1024;   // 1024 ms @ 1 kHz (power of 2)
    static constexpr size_t kCorrWindowMs = 512;  // 512 ms correlation span
    static constexpr int kMinLagMs = -30;
    static constexpr int kMaxLagMs = 100;
    static constexpr size_t kMinFilledBins = kCorrWindowMs + kMaxLagMs + (-kMinLagMs);
    static constexpr size_t kReportWindowMs = 1000;
    static constexpr uint32_t kLogEveryWindows = 3;
    static constexpr int64_t kNvsPersistIntervalMs = 30000;
    static constexpr size_t kMaxCompactHeaderBytes = 120;
    static constexpr char kNvsLastDiagKey[] = "last_aec_diag";
    static_assert(sizeof(kNvsLastDiagKey) - 1 <= 15, "NVS key must be <= 15 chars");

    struct Snapshot {
        float mic_rms = 0.0f;
        uint16_t mic_peak = 0;
        uint32_t clip_samples = 0;
        float ref_rms = 0.0f;
        float afe_out_rms = 0.0f;
        float erle_db = 0.0f;
        int est_lag_ms = 0;
        float corr_peak = 0.0f;
        bool active_playback = false;
        uint32_t active_windows = 0;
        bool aec_enabled = false;
        bool wakenet_enabled = false;
        char afe_mode[32] = "unknown";
    };

    SoftwareAecDiag() = default;

    void Reset() {
        std::lock_guard<std::mutex> lock(mutex_);
        ResetAccumulatorsLocked();
        env_write_pos_ = 0;
        env_filled_ = 0;
        bin_mic_abs_sum_ = 0;
        bin_ref_abs_sum_ = 0;
        bin_sample_count_ = 0;
        snapshot_ = Snapshot{};
        last_persisted_window_ = 0;
        last_persist_ms_ = -1;
        afe_out_sq_sum_.store(0, std::memory_order_relaxed);
        afe_out_samples_.store(0, std::memory_order_relaxed);
    }

    // Called from AfeAudioEngine::ProcessingTask() (16 kHz mono AFE output).
    void ObserveAfeOutput(const int16_t* samples, size_t count) {
        if (samples == nullptr || count == 0) {
            return;
        }
        uint64_t sq_sum = 0;
        for (size_t i = 0; i < count; ++i) {
            const int64_t v = static_cast<int64_t>(samples[i]);
            sq_sum += static_cast<uint64_t>(v * v);
        }
        afe_out_sq_sum_.fetch_add(sq_sum, std::memory_order_relaxed);
        afe_out_samples_.fetch_add(static_cast<uint32_t>(count), std::memory_order_relaxed);
    }

    void UpdateAfeState(bool aec_enabled, bool wakenet_enabled, const char* afe_mode) {
        std::lock_guard<std::mutex> lock(mutex_);
        snapshot_.aec_enabled = aec_enabled;
        snapshot_.wakenet_enabled = wakenet_enabled;
        if (afe_mode != nullptr) {
            std::strncpy(snapshot_.afe_mode, afe_mode, sizeof(snapshot_.afe_mode) - 1);
            snapshot_.afe_mode[sizeof(snapshot_.afe_mode) - 1] = '\0';
        }
    }

    // Called from CoreS3AudioCodec::Read() at 24 kHz (e.g. 240 frames = 10 ms).
    // Returns true once every ~3 s of active playback to emit a concise log line.
    bool ObserveMicAndRef(const int16_t* mic, const int16_t* ref, size_t frames,
                          int sample_rate_hz) {
        if (mic == nullptr || ref == nullptr || frames == 0 || sample_rate_hz < 1000) {
            return false;
        }

        const size_t samples_per_ms = static_cast<size_t>(sample_rate_hz / 1000);
        uint64_t frame_mic_sq = 0;
        uint64_t frame_ref_sq = 0;
        uint16_t frame_mic_peak = 0;
        uint32_t frame_clips = 0;

        for (size_t i = 0; i < frames; ++i) {
            const int32_t m = static_cast<int32_t>(mic[i]);
            const int32_t r = static_cast<int32_t>(ref[i]);
            const uint32_t abs_m = static_cast<uint32_t>(m < 0 ? -m : m);
            const uint32_t abs_r = static_cast<uint32_t>(r < 0 ? -r : r);

            frame_mic_sq += static_cast<uint64_t>(m) * static_cast<uint64_t>(m);
            frame_ref_sq += static_cast<uint64_t>(r) * static_cast<uint64_t>(r);
            if (abs_m > frame_mic_peak) {
                frame_mic_peak = static_cast<uint16_t>(std::min<uint32_t>(abs_m, 32768U));
            }
            if (abs_m >= static_cast<uint32_t>(kClipThreshold)) {
                ++frame_clips;
            }

            bin_mic_abs_sum_ += abs_m;
            bin_ref_abs_sum_ += abs_r;
            ++bin_sample_count_;
            if (bin_sample_count_ >= samples_per_ms) {
                mic_env_[env_write_pos_] =
                    static_cast<float>(bin_mic_abs_sum_) / static_cast<float>(bin_sample_count_);
                ref_env_[env_write_pos_] =
                    static_cast<float>(bin_ref_abs_sum_) / static_cast<float>(bin_sample_count_);
                env_write_pos_ = (env_write_pos_ + 1) & (kEnvBufSize - 1);
                if (env_filled_ < kEnvBufSize) {
                    ++env_filled_;
                }
                bin_mic_abs_sum_ = 0;
                bin_ref_abs_sum_ = 0;
                bin_sample_count_ = 0;
            }
        }

        const float frame_ref_rms =
            std::sqrt(static_cast<float>(frame_ref_sq) / static_cast<float>(frames));
        const bool active = frame_ref_rms > kActiveRefRmsThreshold;

        std::lock_guard<std::mutex> lock(mutex_);
        snapshot_.active_playback = active;
        if (!active) {
            if (window_active_samples_ == 0) {
                afe_out_sq_sum_.exchange(0, std::memory_order_relaxed);
                afe_out_samples_.exchange(0, std::memory_order_relaxed);
            }
            return false;
        }

        window_mic_sq_ += frame_mic_sq;
        window_ref_sq_ += frame_ref_sq;
        window_active_samples_ += frames;
        if (frame_mic_peak > window_mic_peak_) {
            window_mic_peak_ = frame_mic_peak;
        }
        window_clip_samples_ += frame_clips;

        const size_t report_samples = static_cast<size_t>(sample_rate_hz) * kReportWindowMs / 1000;
        if (window_active_samples_ < report_samples) {
            return false;
        }

        const float mic_rms = std::sqrt(static_cast<float>(window_mic_sq_) /
                                        static_cast<float>(window_active_samples_));
        const float ref_rms = std::sqrt(static_cast<float>(window_ref_sq_) /
                                        static_cast<float>(window_active_samples_));

        const uint64_t afe_sq = afe_out_sq_sum_.exchange(0, std::memory_order_relaxed);
        const uint32_t afe_n = afe_out_samples_.exchange(0, std::memory_order_relaxed);
        float afe_out_rms = 0.0f;
        float erle_db = 0.0f;
        if (afe_n > 0) {
            afe_out_rms = std::sqrt(static_cast<float>(afe_sq) / static_cast<float>(afe_n));
            if (mic_rms > 1.0f) {
                erle_db = 20.0f * std::log10(mic_rms / std::max(afe_out_rms, 1.0f));
            }
        }

        int est_lag_ms = snapshot_.est_lag_ms;
        float corr_peak = snapshot_.corr_peak;
        if (env_filled_ >= kMinFilledBins) {
            EstimateLagLocked(est_lag_ms, corr_peak);
        }

        snapshot_.mic_rms = mic_rms;
        snapshot_.mic_peak = window_mic_peak_;
        snapshot_.clip_samples = window_clip_samples_;
        snapshot_.ref_rms = ref_rms;
        snapshot_.afe_out_rms = afe_out_rms;
        snapshot_.erle_db = erle_db;
        snapshot_.est_lag_ms = est_lag_ms;
        snapshot_.corr_peak = corr_peak;
        ++snapshot_.active_windows;

        ResetAccumulatorsLocked();
        return (snapshot_.active_windows == 1) ||
               (snapshot_.active_windows % kLogEveryWindows == 0);
    }

    Snapshot GetSnapshot() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return snapshot_;
    }

    // Pure numeric summary (< 120 B, zero audio/text/PII/secrets) suitable for
    // NVS caching (audio/last_aec_diag) and the X-Aec-Diag OTA check header.
    static size_t FormatCompactHeader(const Snapshot& d, int buf_ms, int gain_db, char* out,
                                      size_t out_size) {
        if (out == nullptr || out_size == 0) {
            return 0;
        }
        int n = std::snprintf(
            out, out_size, "erle=%.1f;lag=%d;corr=%.2f;mic=%.0f;peak=%u;clip=%lu;buf=%d;gain=%d",
            d.erle_db, d.est_lag_ms, d.corr_peak, d.mic_rms, static_cast<unsigned>(d.mic_peak),
            static_cast<unsigned long>(d.clip_samples), buf_ms, gain_db);
        if (n <= 0) {
            out[0] = '\0';
            return 0;
        }
        return std::min(static_cast<size_t>(n), out_size - 1);
    }

    // Throttled check (at most once per 30 s, only when a new active playback
    // window has completed) returning a formatted header ready for NVS storage.
    bool TakePendingNvsSummary(int64_t now_ms, int buf_ms, int gain_db, char* out,
                               size_t out_size) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (snapshot_.active_windows == 0 || snapshot_.active_windows == last_persisted_window_) {
            return false;
        }
        if (last_persist_ms_ >= 0 && (now_ms - last_persist_ms_) < kNvsPersistIntervalMs) {
            return false;
        }
        const size_t len = FormatCompactHeader(snapshot_, buf_ms, gain_db, out, out_size);
        if (len == 0) {
            return false;
        }
        last_persisted_window_ = snapshot_.active_windows;
        last_persist_ms_ = now_ms;
        return true;
    }

private:
    void ResetAccumulatorsLocked() {
        window_mic_sq_ = 0;
        window_ref_sq_ = 0;
        window_active_samples_ = 0;
        window_mic_peak_ = 0;
        window_clip_samples_ = 0;
    }

    // Normalized mean-removed Pearson correlation on 1 kHz amplitude envelopes:
    // correlates M[base + k + lag] against R[base + k] for lag in [-30, +100].
    // Positive lag => M trails R (causal). Negative lag => R trails M (anti-causal).
    void EstimateLagLocked(int& best_lag_ms, float& best_corr) const {
        constexpr size_t kMask = kEnvBufSize - 1;
        const size_t base = (env_write_pos_ - kMaxLagMs - kCorrWindowMs) & kMask;

        float r_sum = 0.0f;
        for (size_t k = 0; k < kCorrWindowMs; ++k) {
            r_sum += ref_env_[(base + k) & kMask];
        }
        const float r_mean = r_sum / static_cast<float>(kCorrWindowMs);

        float r_var = 0.0f;
        for (size_t k = 0; k < kCorrWindowMs; ++k) {
            const float dr = ref_env_[(base + k) & kMask] - r_mean;
            r_var += dr * dr;
        }
        if (r_var < 1e-3f) {
            best_lag_ms = 0;
            best_corr = 0.0f;
            return;
        }

        int out_lag = 0;
        float out_corr = -1.0f;

        for (int lag = kMinLagMs; lag <= kMaxLagMs; ++lag) {
            const size_t m_start =
                (base + static_cast<size_t>(lag + static_cast<int>(kEnvBufSize))) & kMask;
            float m_sum = 0.0f;
            for (size_t k = 0; k < kCorrWindowMs; ++k) {
                m_sum += mic_env_[(m_start + k) & kMask];
            }
            const float m_mean = m_sum / static_cast<float>(kCorrWindowMs);

            float num = 0.0f;
            float m_var = 0.0f;
            for (size_t k = 0; k < kCorrWindowMs; ++k) {
                const float dm = mic_env_[(m_start + k) & kMask] - m_mean;
                const float dr = ref_env_[(base + k) & kMask] - r_mean;
                num += dm * dr;
                m_var += dm * dm;
            }
            if (m_var < 1e-3f) {
                continue;
            }
            const float corr = num / std::sqrt(m_var * r_var);
            if (corr > out_corr) {
                out_corr = corr;
                out_lag = lag;
            }
        }

        best_lag_ms = out_lag;
        best_corr = std::max(0.0f, out_corr);
    }

    mutable std::mutex mutex_;
    std::array<float, kEnvBufSize> mic_env_{};
    std::array<float, kEnvBufSize> ref_env_{};
    size_t env_write_pos_ = 0;
    size_t env_filled_ = 0;
    uint64_t bin_mic_abs_sum_ = 0;
    uint64_t bin_ref_abs_sum_ = 0;
    size_t bin_sample_count_ = 0;

    uint64_t window_mic_sq_ = 0;
    uint64_t window_ref_sq_ = 0;
    size_t window_active_samples_ = 0;
    uint16_t window_mic_peak_ = 0;
    uint32_t window_clip_samples_ = 0;

    std::atomic<uint64_t> afe_out_sq_sum_{0};
    std::atomic<uint32_t> afe_out_samples_{0};
    uint32_t last_persisted_window_ = 0;
    int64_t last_persist_ms_ = -1;
    Snapshot snapshot_{};
};

#endif  // CORES3_SOFTWARE_AEC_DIAG_H_
