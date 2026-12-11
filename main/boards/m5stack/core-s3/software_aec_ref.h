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
// - Fixed backing buffer (zero dynamic allocation on real-time audio paths).
// - Enforces a tight steady-state high-water limit (base_high_water + startup_delay,
//   e.g. 70 ms = 60 ms I2S TX DMA depth + 10 ms jitter margin at delay=0) so a
//   paused/transitioning AudioInputTask can NEVER build up stale 150-300 ms
//   backlog that would push R anti-causally behind M.
// - On underrun / playback stop, fills output with zeros (never replays stale
//   samples) and re-arms startup delay only after idle_rearm_samples of silence.
class SoftwareAecRef {
public:
    struct Stats {
        size_t buffered_samples = 0;
        size_t capacity_samples = 0;
        size_t startup_delay_samples = 0;
        uint32_t overflow_count = 0;
        uint32_t underrun_count = 0;
        bool is_idle = true;
    };

    SoftwareAecRef(size_t high_water_samples, size_t startup_delay_samples,
                   size_t idle_rearm_samples, size_t backing_capacity_samples = 0)
        : backing_capacity_(
              std::max<size_t>(1, backing_capacity_samples > 0
                                      ? std::max(backing_capacity_samples, high_water_samples)
                                      : high_water_samples)),
          base_high_water_(std::max<size_t>(1, std::min(high_water_samples, backing_capacity_))),
          startup_delay_samples_(std::min(startup_delay_samples, backing_capacity_)),
          capacity_(backing_capacity_samples > 0
                        ? std::min(backing_capacity_, base_high_water_ + startup_delay_samples_)
                        : backing_capacity_),
          idle_rearm_samples_(std::max<size_t>(1, idle_rearm_samples)),
          ring_(backing_capacity_, 0) {}

    void Reset() {
        std::lock_guard<std::mutex> lock(mutex_);
        read_pos_ = 0;
        write_pos_ = 0;
        count_ = 0;
        idle_ = true;
        empty_run_samples_ = 0;
    }

    void SetStartupDelaySamples(size_t startup_delay_samples) {
        std::lock_guard<std::mutex> lock(mutex_);
        startup_delay_samples_ = std::min(startup_delay_samples, backing_capacity_);
        capacity_ = std::min(backing_capacity_, base_high_water_ + startup_delay_samples_);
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
            const size_t first = std::min(available, backing_capacity_ - read_pos_);
            std::memcpy(out, ring_.data() + read_pos_, first * sizeof(int16_t));
            if (available > first) {
                std::memcpy(out + first, ring_.data(), (available - first) * sizeof(int16_t));
            }
            read_pos_ = (read_pos_ + available) % backing_capacity_;
            count_ -= available;
            empty_run_samples_ = 0;
        }
        if (available < count) {
            const size_t missing = count - available;
            std::memset(out + available, 0, missing * sizeof(int16_t));
            if (!idle_) {
                if (available > 0 || empty_run_samples_ == 0) {
                    ++underrun_count_;
                }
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

    size_t capacity() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return capacity_;
    }

    size_t backing_capacity() const { return backing_capacity_; }

    size_t startup_delay_samples() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return startup_delay_samples_;
    }

    Stats GetStats() const {
        std::lock_guard<std::mutex> lock(mutex_);
        return Stats{
            .buffered_samples = count_,
            .capacity_samples = capacity_,
            .startup_delay_samples = startup_delay_samples_,
            .overflow_count = overflow_count_,
            .underrun_count = underrun_count_,
            .is_idle = idle_,
        };
    }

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
        read_pos_ = (read_pos_ + actual) % backing_capacity_;
        count_ -= actual;
        if (actual > 0) {
            ++overflow_count_;
        }
    }

    void PushZerosLocked(size_t zeros) {
        if (zeros == 0) {
            return;
        }
        if (zeros >= capacity_) {
            if (count_ > 0 || zeros > capacity_) {
                ++overflow_count_;
            }
            std::memset(ring_.data(), 0, capacity_ * sizeof(int16_t));
            read_pos_ = 0;
            write_pos_ = capacity_ % backing_capacity_;
            count_ = capacity_;
            return;
        }
        if (count_ + zeros > capacity_) {
            DropOldestLocked(count_ + zeros - capacity_);
        }
        const size_t first = std::min(zeros, backing_capacity_ - write_pos_);
        std::memset(ring_.data() + write_pos_, 0, first * sizeof(int16_t));
        if (zeros > first) {
            std::memset(ring_.data(), 0, (zeros - first) * sizeof(int16_t));
        }
        write_pos_ = (write_pos_ + zeros) % backing_capacity_;
        count_ += zeros;
    }

    void PushSamplesLocked(const int16_t* data, size_t count) {
        if (count >= capacity_) {
            if (count > capacity_ || count_ > 0) {
                ++overflow_count_;
            }
            const int16_t* tail = data + (count - capacity_);
            std::memcpy(ring_.data(), tail, capacity_ * sizeof(int16_t));
            read_pos_ = 0;
            write_pos_ = capacity_ % backing_capacity_;
            count_ = capacity_;
            return;
        }
        if (count_ + count > capacity_) {
            DropOldestLocked(count_ + count - capacity_);
        }
        const size_t first = std::min(count, backing_capacity_ - write_pos_);
        std::memcpy(ring_.data() + write_pos_, data, first * sizeof(int16_t));
        if (count > first) {
            std::memcpy(ring_.data(), data + first, (count - first) * sizeof(int16_t));
        }
        write_pos_ = (write_pos_ + count) % backing_capacity_;
        count_ += count;
    }

    mutable std::mutex mutex_;
    size_t backing_capacity_ = 0;
    size_t base_high_water_ = 0;
    size_t startup_delay_samples_ = 0;
    size_t capacity_ = 0;
    size_t idle_rearm_samples_ = 0;
    std::vector<int16_t> ring_;
    size_t read_pos_ = 0;
    size_t write_pos_ = 0;
    size_t count_ = 0;
    uint32_t overflow_count_ = 0;
    uint32_t underrun_count_ = 0;
    bool idle_ = true;
    size_t empty_run_samples_ = 0;
};

#endif  // CORES3_SOFTWARE_AEC_REF_H_
