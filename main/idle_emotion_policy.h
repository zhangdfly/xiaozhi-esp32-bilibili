#ifndef IDLE_EMOTION_POLICY_H_
#define IDLE_EMOTION_POLICY_H_

#include <cstdint>
#include <string_view>

inline constexpr int64_t kIdleThinkingTimeoutMs = 15000;
inline constexpr int64_t kIdleSleepySettleDebounceMs = 600;

struct IdleEmotionContext {
    bool is_music_active_or_pending = false;
    bool is_thinking_or_mcp_busy = false;
    bool audio_channel_opened = false;
    bool ambient_wake_active = false;
};

// Pure idle-emotion resolver aligned with the CoreS3 6-GIF MiaoMiao asset pack:
//   - "music"   -> music.gif   (Bilibili resolving / ready / buffering / playing)
//   - "neutral" -> neutral.gif (awake cute cat: LLM thinking, MCP tool busy,
//                               hot audio channel open, or ambient_wake active)
//   - "sleepy"  -> sleepy.gif  (napping cat: ONLY when completely offline & idle)
// Never returns "standby" (empty cat bed).
inline constexpr const char* ResolveIdleEmotion(const IdleEmotionContext& ctx) {
    if (ctx.is_music_active_or_pending) {
        return "music";
    }
    if (ctx.is_thinking_or_mcp_busy || ctx.audio_channel_opened || ctx.ambient_wake_active) {
        return "neutral";
    }
    return "sleepy";
}

// Host-testable lifecycle tracker preventing transient sleepy.gif flashes
// during LLM thinking, MCP tool execution, Bilibili deferred-open/buffering,
// or millisecond state-transition gaps.
class IdleEmotionPolicy {
public:
    explicit IdleEmotionPolicy(int64_t thinking_timeout_ms = kIdleThinkingTimeoutMs,
                               int64_t sleepy_settle_debounce_ms = kIdleSleepySettleDebounceMs)
        : thinking_timeout_ms_(thinking_timeout_ms > 0 ? thinking_timeout_ms
                                                       : kIdleThinkingTimeoutMs),
          sleepy_settle_debounce_ms_(sleepy_settle_debounce_ms >= 0 ? sleepy_settle_debounce_ms
                                                                   : 0) {}

    void OnListeningStopped(int64_t now_ms) {
        response_pending_ = true;
        response_pending_since_ms_ = now_ms;
        sleepy_candidate_since_ms_ = -1;
    }

    void OnListeningCancelled() {
        response_pending_ = false;
        response_pending_since_ms_ = -1;
    }

    void OnSttReceived(int64_t now_ms) {
        response_pending_ = true;
        response_pending_since_ms_ = now_ms;
        sleepy_candidate_since_ms_ = -1;
    }

    void OnMcpToolCallStarted(int64_t now_ms) {
        ++mcp_inflight_count_;
        response_pending_ = true;
        response_pending_since_ms_ = now_ms;
        sleepy_candidate_since_ms_ = -1;
    }

    void OnMcpToolCallFinished(int64_t now_ms, bool audio_channel_opened) {
        if (mcp_inflight_count_ > 0) {
            --mcp_inflight_count_;
        }
        if (audio_channel_opened) {
            // Keep awake while the LLM consumes the tool result and prepares its reply.
            response_pending_ = true;
            response_pending_since_ms_ = now_ms;
            sleepy_candidate_since_ms_ = -1;
        } else {
            response_pending_ = false;
            response_pending_since_ms_ = -1;
        }
    }

    void OnTtsStarted() {
        response_pending_ = false;
        response_pending_since_ms_ = -1;
        sleepy_candidate_since_ms_ = -1;
    }

    void OnChannelClosed() {
        response_pending_ = false;
        response_pending_since_ms_ = -1;
    }

    void OnError() {
        response_pending_ = false;
        response_pending_since_ms_ = -1;
        sleepy_candidate_since_ms_ = -1;
    }

    void ResetSleepyDebounce() { sleepy_candidate_since_ms_ = -1; }

    int GetMcpInflightCount() const { return mcp_inflight_count_; }

    bool IsThinkingOrMcpBusy(int64_t now_ms) const {
        if (mcp_inflight_count_ > 0) {
            return true;
        }
        if (response_pending_ && response_pending_since_ms_ >= 0 &&
            (now_ms - response_pending_since_ms_) < thinking_timeout_ms_) {
            return true;
        }
        return false;
    }

    IdleEmotionContext BuildContext(int64_t now_ms, bool is_music_active_or_pending,
                                    bool audio_channel_opened, bool ambient_wake_active) const {
        IdleEmotionContext ctx;
        ctx.is_music_active_or_pending = is_music_active_or_pending;
        ctx.is_thinking_or_mcp_busy = IsThinkingOrMcpBusy(now_ms);
        ctx.audio_channel_opened = audio_channel_opened;
        ctx.ambient_wake_active = ambient_wake_active;
        return ctx;
    }

    const char* Evaluate(int64_t now_ms, bool is_music_active_or_pending,
                         bool audio_channel_opened, bool ambient_wake_active) {
        if (response_pending_ && response_pending_since_ms_ >= 0 &&
            (now_ms - response_pending_since_ms_) >= thinking_timeout_ms_) {
            response_pending_ = false;
            response_pending_since_ms_ = -1;
        }

        const IdleEmotionContext ctx = BuildContext(now_ms, is_music_active_or_pending,
                                                    audio_channel_opened, ambient_wake_active);
        const char* resolved = ResolveIdleEmotion(ctx);
        if (std::string_view(resolved) != "sleepy") {
            sleepy_candidate_since_ms_ = -1;
            return resolved;
        }

        if (sleepy_settle_debounce_ms_ <= 0) {
            return "sleepy";
        }
        if (sleepy_candidate_since_ms_ < 0) {
            sleepy_candidate_since_ms_ = now_ms;
            return "neutral";
        }
        if ((now_ms - sleepy_candidate_since_ms_) < sleepy_settle_debounce_ms_) {
            return "neutral";
        }
        return "sleepy";
    }

private:
    int64_t thinking_timeout_ms_;
    int64_t sleepy_settle_debounce_ms_;
    bool response_pending_ = false;
    int64_t response_pending_since_ms_ = -1;
    int mcp_inflight_count_ = 0;
    int64_t sleepy_candidate_since_ms_ = -1;
};

#endif  // IDLE_EMOTION_POLICY_H_
