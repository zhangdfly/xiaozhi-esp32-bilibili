#ifndef CORES3_SOFTWARE_AEC_REF_H_
#define CORES3_SOFTWARE_AEC_REF_H_

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <vector>

// Thread-safe mono playback reference ring buffer for CoreS3 software digital
// AEC loopback (shared I2S_NUM_0 24 kHz full-duplex TX->RX, zero clock drift).
//
// Design properties:
// - Fixed-capacity ring buffer (zero dynamic allocation on real-time audio paths).
// - On idle->active transition, pre-fills startup_delay_samples zeros to align
//   the digital TX reference with CoreS3 I2S TX/RX DMA + acoustic latency so
//   the echo sits inside ESP-SR FD-AEC's causal adaptive filter window.
// - On underrun / playback stop, fills output with zeros (never replays stale
//   samples) and re-arms startup delay only after idle_rearm_samples of silence
//   so tiny mid-stream jitter never introduces phase shifts.
// - On overflow (> capacity_samples), drops the oldest samples to cap latency.
class SoftwareAecRef {
public:
    SoftwareAecRef(size_t capacity_samples, size_t startup_delay_samples, size_t idle_rearm_samples)
        : capacity_(std::max<size_t>(1, capacity_samples)),
          startup_delay_samples_(std::min(startup_delay_samples, capacity_)),
          idle_rearm_samples_(std::max<size_t>(1, idle_rearm_samples)),
          ring_(capacity_, 0) {}

    void Reset() {
        std::lock_guard<std::mutex> lock(mutex_);
        read_pos_ = 0;
        write_pos_ = 0;
        count_ = 0;
        idle_ = true;
        empty_run_samples_ = 0;
    }

    void PushPlayback(const int16_t* mono_samples, size_t count) {
        if (mono_samples == nullptr || count == 0) {
            return;
        }
        std::lock_guard<std::mutex> lock(mutex_);
        if (idle_) {
            idle_ = false;
            empty_run_samples_ = 0;
            PushZerosLocked(startup_delay_samples_);
        } else {
            empty_run_samples_ = 0;
        }
        PushSamplesLocked(mono_samples, count);
    }

    void PopReference(int16_t* out, size_t count) {
        if (out == nullptr || count == 0) {
            return;
        }
        std::lock_guard<std::mutex> lock(mutex_);
        const size_t available = std::min(count, count_);
        if (available > 0) {
            const size_t first = std::min(available, capacity_ - read_pos_);
            std::memcpy(out, ring_.data() + read_pos_, first * sizeof(int16_t));
            if (available > first) {
                std::memcpy(out + first, ring_.data(), (available - first) * sizeof(int16_t));
            }
            read_pos_ = (read_pos_ + available) % capacity_;
            count_ -= available;
            empty_run_samples_ = 0;
        }
        if (available < count) {
            const size_t missing = count - available;
            std::memset(out + available, 0, missing * sizeof(int16_t));
            if (!idle_) {
                empty_run_samples_ += missing;
                if (empty_run_samples_ >= idle_rearm_samples_) {
                    idle_ = true;
                }
            }
        }
    }

    size_t BufferedSamples() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return count_;
    }

    bool IsIdle() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return idle_;
    }

    size_t capacity() const { return capacity_; }
    size_t startup_delay_samples() const { return startup_delay_samples_; }

    static void InterleaveMicAndRef(const int16_t* mic, const int16_t* ref, int16_t* out_mr,
                                    size_t frames) {
        if (mic == nullptr || ref == nullptr || out_mr == nullptr) {
            return;
        }
        for (size_t i = 0; i < frames; ++i) {
            out_mr[i * 2] = mic[i];
            out_mr[i * 2 + 1] = ref[i];
        }
    }

private:
    void DropOldestLocked(size_t drop_count) {
        const size_t actual = std::min(drop_count, count_);
        read_pos_ = (read_pos_ + actual) % capacity_;
        count_ -= actual;
    }

    void PushZerosLocked(size_t zeros) {
        if (zeros == 0) {
            return;
        }
        if (zeros >= capacity_) {
            std::fill(ring_.begin(), ring_.end(), 0);
            read_pos_ = 0;
            write_pos_ = 0;
            count_ = capacity_;
            return;
        }
        if (count_ + zeros > capacity_) {
            DropOldestLocked(count_ + zeros - capacity_);
        }
        const size_t first = std::min(zeros, capacity_ - write_pos_);
        std::memset(ring_.data() + write_pos_, 0, first * sizeof(int16_t));
        if (zeros > first) {
            std::memset(ring_.data(), 0, (zeros - first) * sizeof(int16_t));
        }
        write_pos_ = (write_pos_ + zeros) % capacity_;
        count_ += zeros;
    }

    void PushSamplesLocked(const int16_t* data, size_t count) {
        if (count >= capacity_) {
            // Keep only the most recent capacity_ samples.
            const int16_t* tail = data + (count - capacity_);
            std::memcpy(ring_.data(), tail, capacity_ * sizeof(int16_t));
            read_pos_ = 0;
            write_pos_ = 0;
            count_ = capacity_;
            return;
        }
        if (count_ + count > capacity_) {
            DropOldestLocked(count_ + count - capacity_);
        }
        const size_t first = std::min(count, capacity_ - write_pos_);
        std::memcpy(ring_.data() + write_pos_, data, first * sizeof(int16_t));
        if (count > first) {
            std::memcpy(ring_.data(), data + first, (count - first) * sizeof(int16_t));
        }
        write_pos_ = (write_pos_ + count) % capacity_;
        count_ += count;
    }

    mutable std::mutex mutex_;
    size_t capacity_ = 0;
    size_t startup_delay_samples_ = 0;
    size_t idle_rearm_samples_ = 0;
    std::vector<int16_t> ring_;
    size_t read_pos_ = 0;
    size_t write_pos_ = 0;
    size_t count_ = 0;
    bool idle_ = true;
    size_t empty_run_samples_ = 0;
};

#endif  // CORES3_SOFTWARE_AEC_REF_H_
