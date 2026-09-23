#ifndef EXTERNAL_MCP_CLIENT_H_
#define EXTERNAL_MCP_CLIENT_H_

#include <cstdint>
#include <expected>
#include <functional>
#include <string>

struct BilibiliAudioDescriptor {
    std::string media_id;
    std::string title;
    uint32_t duration_seconds = 0;
    std::string playback_url;
    std::string open_before;
    std::string expires_at;
    int sample_rate = 0;
};

class ExternalMcpClient {
public:
    using CancellationCheck = std::function<bool()>;

    ExternalMcpClient(std::string endpoint, std::string media_url_prefix, std::string bearer_token);

    bool IsConfigured() const { return configuration_error_.empty(); }
    const std::string& bearer_token() const { return bearer_token_; }

    std::expected<BilibiliAudioDescriptor, std::string> ResolveBilibiliAudio(
        const std::string& query, int page, const CancellationCheck& is_cancelled);

private:
    struct HttpResponse {
        int status_code = 0;
        std::string body;
        std::string session_id;
    };

    std::string endpoint_;
    std::string media_url_prefix_;
    std::string bearer_token_;
    std::string configuration_error_;
    std::string session_id_;
    uint32_t next_request_id_ = 1;

    uint32_t NextRequestId();
    std::expected<void, std::string> EnsureSession(int64_t deadline_us,
                                                   const CancellationCheck& is_cancelled);
    std::expected<HttpResponse, std::string> PostJson(std::string body, bool include_session,
                                                      int64_t deadline_us,
                                                      const CancellationCheck& is_cancelled);
    std::expected<BilibiliAudioDescriptor, std::string> CallResolveTool(
        const std::string& query, int page, int64_t deadline_us,
        const CancellationCheck& is_cancelled);
    bool IsAllowedPlaybackUrl(const std::string& url) const;
};

#endif  // EXTERNAL_MCP_CLIENT_H_
