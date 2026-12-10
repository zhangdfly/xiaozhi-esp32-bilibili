#include "external_mcp_client.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <cmath>
#include <cstring>
#include <utility>

#include <esp_timer.h>
#include <cJSON.h>

#include "board.h"
#include "cjson_utils.h"
#include "http.h"

namespace {
constexpr char kProtocolVersion[] = "2025-06-18";
constexpr char kResolveToolName[] = "resolve_bilibili_audio";
constexpr char kOutputProfile[] = "xiaozhi_ogg_opus_mono";
constexpr int64_t kResolveDeadlineUs = 20LL * 1000 * 1000;
constexpr int64_t kPrewarmDeadlineUs = 15LL * 1000 * 1000;
constexpr int kMaximumHttpTimeoutMs = 15000;
constexpr size_t kMaximumResponseBytes = 16 * 1024;
constexpr size_t kMaximumSessionIdBytes = 256;
constexpr size_t kMaximumPlaybackUrlBytes = 1024;
constexpr size_t kMaximumTitleBytes = 512;
constexpr size_t kMaximumMediaIdBytes = 256;
constexpr size_t kMaximumErrorMessageBytes = 512;

class ScopedHttpCloser {
public:
    explicit ScopedHttpCloser(std::unique_ptr<Http>& http) : http_(http) {}
    ~ScopedHttpCloser() {
        if (http_ != nullptr) {
            http_->Close();
            http_.reset();
        }
    }

private:
    std::unique_ptr<Http>& http_;
};

bool StartsWith(const std::string& value, const std::string& prefix) {
    return value.size() >= prefix.size() && value.compare(0, prefix.size(), prefix) == 0;
}

std::string ToLowerAscii(std::string value) {
    std::transform(value.begin(), value.end(), value.begin(),
                   [](unsigned char ch) { return static_cast<char>(std::tolower(ch)); });
    return value;
}

bool IsSessionExpiredResponse(int status_code, const std::string& body) {
    if (status_code == 404 || status_code == 410) {
        return true;
    }
    if (status_code == 400) {
        return ToLowerAscii(body).find("session") != std::string::npos;
    }
    return false;
}

bool IsSecureUrl(const std::string& url) {
    if (!StartsWith(url, "https://") || url.size() > kMaximumPlaybackUrlBytes) {
        return false;
    }
    const size_t authority_start = strlen("https://");
    const size_t path_start = url.find('/', authority_start);
    const size_t authority_end = path_start == std::string::npos ? url.size() : path_start;
    if (authority_end == authority_start) {
        return false;
    }
    const auto authority = url.substr(authority_start, authority_end - authority_start);
    return authority.find('@') == std::string::npos && url.find('#') == std::string::npos;
}

bool IsValidToken(const std::string& token) {
    if (token.size() < 32 || token.size() > 512) {
        return false;
    }
    for (unsigned char ch : token) {
        if (std::isspace(ch) || std::iscntrl(ch)) {
            return false;
        }
    }
    return true;
}

bool IsValidSessionId(const std::string& session_id) {
    if (session_id.empty() || session_id.size() > kMaximumSessionIdBytes) {
        return false;
    }
    for (unsigned char ch : session_id) {
        if (std::isspace(ch) || std::iscntrl(ch)) {
            return false;
        }
    }
    return true;
}

std::expected<std::string, std::string> SerializeJson(cJSON* json) {
    CJsonStringUniquePtr serialized(cJSON_PrintUnformatted(json));
    if (serialized == nullptr) {
        return std::unexpected("Failed to serialize Music MCP request");
    }
    return std::string(serialized.get());
}

CJsonUniquePtr ParseMatchingResponse(const std::string& body, uint32_t expected_id) {
    auto matches_id = [expected_id](const cJSON* root) {
        auto id = cJSON_GetObjectItem(root, "id");
        return cJSON_IsNumber(id) && id->valuedouble == expected_id;
    };

    CJsonUniquePtr direct(cJSON_Parse(body.c_str()));
    if (direct != nullptr && cJSON_IsObject(direct.get()) && matches_id(direct.get())) {
        return direct;
    }

    size_t line_start = 0;
    while (line_start < body.size()) {
        size_t line_end = body.find('\n', line_start);
        if (line_end == std::string::npos) {
            line_end = body.size();
        }
        size_t value_start = line_start;
        if (line_end - line_start >= 5 && body.compare(line_start, 5, "data:") == 0) {
            value_start += 5;
            while (value_start < line_end &&
                   std::isspace(static_cast<unsigned char>(body[value_start]))) {
                ++value_start;
            }
            CJsonUniquePtr event(
                cJSON_Parse(body.substr(value_start, line_end - value_start).c_str()));
            if (event != nullptr && cJSON_IsObject(event.get()) && matches_id(event.get())) {
                return event;
            }
        }
        line_start = line_end + 1;
    }
    return nullptr;
}

std::expected<const cJSON*, std::string> GetResultObject(const cJSON* response) {
    auto error = cJSON_GetObjectItem(response, "error");
    if (cJSON_IsObject(error)) {
        auto message = cJSON_GetObjectItem(error, "message");
        if (cJSON_IsString(message)) {
            return std::unexpected(
                std::string(message->valuestring).substr(0, kMaximumErrorMessageBytes));
        }
        return std::unexpected("Music MCP returned a JSON-RPC error");
    }

    auto result = cJSON_GetObjectItem(response, "result");
    if (!cJSON_IsObject(result)) {
        return std::unexpected("Music MCP response has no result object");
    }
    return result;
}

std::expected<std::string, std::string> GetRequiredString(const cJSON* object, const char* name,
                                                          size_t maximum_bytes) {
    auto value = cJSON_GetObjectItem(object, name);
    if (!cJSON_IsString(value) || value->valuestring[0] == '\0') {
        return std::unexpected(std::string("Music MCP result is missing ") + name);
    }
    std::string result(value->valuestring);
    if (result.size() > maximum_bytes) {
        return std::unexpected(std::string("Music MCP result field is too long: ") + name);
    }
    return result;
}

std::expected<CJsonUniquePtr, std::string> GetStructuredContent(const cJSON* result) {
    auto is_error = cJSON_GetObjectItem(result, "isError");
    auto structured = cJSON_GetObjectItem(result, "structuredContent");

    if (cJSON_IsTrue(is_error)) {
        if (cJSON_IsObject(structured)) {
            auto message = cJSON_GetObjectItem(structured, "message");
            if (cJSON_IsString(message)) {
                return std::unexpected(
                    std::string(message->valuestring).substr(0, kMaximumErrorMessageBytes));
            }
        }
        return std::unexpected("Music MCP could not resolve the requested audio");
    }
    if (cJSON_IsObject(structured)) {
        CJsonUniquePtr copy(cJSON_Duplicate(structured, true));
        if (copy == nullptr) {
            return std::unexpected("Failed to copy Music MCP structured content");
        }
        return copy;
    }

    auto content = cJSON_GetObjectItem(result, "content");
    if (cJSON_IsArray(content)) {
        auto first = cJSON_GetArrayItem(content, 0);
        auto text = cJSON_GetObjectItem(first, "text");
        if (cJSON_IsString(text)) {
            CJsonUniquePtr parsed_text(cJSON_Parse(text->valuestring));
            if (parsed_text != nullptr && cJSON_IsObject(parsed_text.get())) {
                return parsed_text;
            }
        }
    }
    return std::unexpected("Music MCP result has no structured content");
}

template <typename Response>
std::expected<void, std::string> CheckResponseStatus(const Response& response,
                                                     const char* operation) {
    if (response.status_code == 401 || response.status_code == 403) {
        return std::unexpected("Music MCP rejected this device credential");
    }
    if (response.status_code < 200 || response.status_code >= 300) {
        return std::unexpected(std::string(operation) + " returned HTTP " +
                               std::to_string(response.status_code));
    }
    return {};
}
}  // namespace

ExternalMcpClient::ExternalMcpClient(std::string endpoint, std::string media_url_prefix,
                                     std::string bearer_token)
    : endpoint_(std::move(endpoint)),
      media_url_prefix_(std::move(media_url_prefix)),
      bearer_token_(std::move(bearer_token)) {
    if (!IsSecureUrl(endpoint_)) {
        configuration_error_ = "Music MCP endpoint must be a valid HTTPS URL";
    } else if (!IsSecureUrl(media_url_prefix_) || media_url_prefix_.back() != '/') {
        configuration_error_ = "Music media URL prefix must be a valid HTTPS prefix ending in /";
    } else if (!IsValidToken(bearer_token_)) {
        configuration_error_ = "Music MCP device token must contain 32 to 512 non-space bytes";
    }
}

uint32_t ExternalMcpClient::NextRequestId() {
    uint32_t id = next_request_id_++;
    if (id == 0) {
        id = next_request_id_++;
    }
    return id;
}

void ExternalMcpClient::ResetSession() {
    session_id_.clear();
    initialized_notification_sent_ = false;
    resolve_tool_verified_ = false;
}

std::expected<void, std::string> ExternalMcpClient::PrewarmSession(
    const CancellationCheck& is_cancelled) {
    if (!configuration_error_.empty()) {
        return std::unexpected(configuration_error_);
    }
    if (HasVerifiedSession()) {
        return {};
    }
    const int64_t deadline_us = esp_timer_get_time() + kPrewarmDeadlineUs;
    std::unique_ptr<Http> http;
    ScopedHttpCloser closer(http);
    return EnsureSession(http, deadline_us, is_cancelled);
}

std::expected<BilibiliAudioDescriptor, std::string> ExternalMcpClient::ResolveBilibiliAudio(
    const std::string& query, int page, const CancellationCheck& is_cancelled) {
    if (!configuration_error_.empty()) {
        return std::unexpected(configuration_error_);
    }
    const int64_t deadline_us = esp_timer_get_time() + kResolveDeadlineUs;
    std::unique_ptr<Http> http;
    ScopedHttpCloser closer(http);

    auto initialized = EnsureSession(http, deadline_us, is_cancelled);
    if (!initialized) {
        return std::unexpected(std::move(initialized.error()));
    }

    auto result = CallResolveTool(http, query, page, deadline_us, is_cancelled);
    if (result) {
        return result;
    }
    return std::unexpected(std::move(result.error()));
}

std::expected<void, std::string> ExternalMcpClient::EnsureSession(
    std::unique_ptr<Http>& http, int64_t deadline_us, const CancellationCheck& is_cancelled) {
    for (int attempt = 0; attempt < 2; ++attempt) {
        if (HasVerifiedSession()) {
            return {};
        }

        const bool had_existing_session = !session_id_.empty();
        if (session_id_.empty()) {
            const uint32_t initialize_id = NextRequestId();
            CJsonUniquePtr initialize(cJSON_CreateObject());
            CJsonUniquePtr params(cJSON_CreateObject());
            CJsonUniquePtr capabilities(cJSON_CreateObject());
            CJsonUniquePtr client_info(cJSON_CreateObject());
            if (initialize == nullptr || params == nullptr || capabilities == nullptr ||
                client_info == nullptr) {
                return std::unexpected("Failed to allocate Music MCP initialize request");
            }
            cJSON_AddStringToObject(initialize.get(), "jsonrpc", "2.0");
            cJSON_AddNumberToObject(initialize.get(), "id", initialize_id);
            cJSON_AddStringToObject(initialize.get(), "method", "initialize");
            cJSON_AddStringToObject(params.get(), "protocolVersion", kProtocolVersion);
            cJSON_AddItemToObject(params.get(), "capabilities", capabilities.release());
            cJSON_AddStringToObject(client_info.get(), "name", "xiaozhi-esp32");
            cJSON_AddStringToObject(client_info.get(), "version", "1");
            cJSON_AddItemToObject(params.get(), "clientInfo", client_info.release());
            cJSON_AddItemToObject(initialize.get(), "params", params.release());

            auto initialize_body = SerializeJson(initialize.get());
            if (!initialize_body) {
                return std::unexpected(std::move(initialize_body.error()));
            }
            auto initialize_response =
                PostJson(http, *initialize_body, false, deadline_us, is_cancelled);
            if (!initialize_response) {
                return std::unexpected(std::move(initialize_response.error()));
            }
            auto status = CheckResponseStatus(*initialize_response, "Music MCP initialize");
            if (!status) {
                return status;
            }
            if (!IsValidSessionId(initialize_response->session_id)) {
                return std::unexpected("Music MCP initialize response has no valid session ID");
            }
            auto initialize_json = ParseMatchingResponse(initialize_response->body, initialize_id);
            if (initialize_json == nullptr) {
                return std::unexpected("Music MCP initialize response is not valid JSON-RPC");
            }
            auto initialize_result = GetResultObject(initialize_json.get());
            if (!initialize_result) {
                return std::unexpected(std::move(initialize_result.error()));
            }
            auto protocol_version = cJSON_GetObjectItem(*initialize_result, "protocolVersion");
            if (!cJSON_IsString(protocol_version) ||
                strcmp(protocol_version->valuestring, kProtocolVersion) != 0) {
                return std::unexpected("Music MCP did not negotiate protocol version 2025-06-18");
            }
            session_id_ = std::move(initialize_response->session_id);
            initialized_notification_sent_ = false;
            resolve_tool_verified_ = false;
        }

        if (!initialized_notification_sent_) {
            CJsonUniquePtr initialized(cJSON_CreateObject());
            if (initialized == nullptr) {
                return std::unexpected("Failed to allocate Music MCP initialized notification");
            }
            cJSON_AddStringToObject(initialized.get(), "jsonrpc", "2.0");
            cJSON_AddStringToObject(initialized.get(), "method", "notifications/initialized");
            auto initialized_body = SerializeJson(initialized.get());
            if (!initialized_body) {
                return std::unexpected(std::move(initialized_body.error()));
            }
            auto initialized_response =
                PostJson(http, *initialized_body, true, deadline_us, is_cancelled);
            if (!initialized_response) {
                return std::unexpected(std::move(initialized_response.error()));
            }
            if (had_existing_session && attempt == 0 &&
                IsSessionExpiredResponse(initialized_response->status_code,
                                         initialized_response->body)) {
                ResetSession();
                continue;
            }
            if (initialized_response->status_code == 401 ||
                initialized_response->status_code == 403 ||
                IsSessionExpiredResponse(initialized_response->status_code,
                                         initialized_response->body)) {
                ResetSession();
            }
            auto status =
                CheckResponseStatus(*initialized_response, "Music MCP initialized notification");
            if (!status) {
                return status;
            }
            initialized_notification_sent_ = true;
        }

        if (!resolve_tool_verified_) {
            const uint32_t list_id = NextRequestId();
            CJsonUniquePtr list(cJSON_CreateObject());
            CJsonUniquePtr list_params(cJSON_CreateObject());
            if (list == nullptr || list_params == nullptr) {
                return std::unexpected("Failed to allocate Music MCP tools/list request");
            }
            cJSON_AddStringToObject(list.get(), "jsonrpc", "2.0");
            cJSON_AddNumberToObject(list.get(), "id", list_id);
            cJSON_AddStringToObject(list.get(), "method", "tools/list");
            cJSON_AddItemToObject(list.get(), "params", list_params.release());
            auto list_body = SerializeJson(list.get());
            if (!list_body) {
                return std::unexpected(std::move(list_body.error()));
            }
            auto list_response = PostJson(http, *list_body, true, deadline_us, is_cancelled);
            if (!list_response) {
                return std::unexpected(std::move(list_response.error()));
            }
            if (attempt == 0 &&
                IsSessionExpiredResponse(list_response->status_code, list_response->body)) {
                ResetSession();
                continue;
            }
            if (list_response->status_code == 401 || list_response->status_code == 403 ||
                IsSessionExpiredResponse(list_response->status_code, list_response->body)) {
                ResetSession();
            }
            auto status = CheckResponseStatus(*list_response, "Music MCP tools/list");
            if (!status) {
                return status;
            }
            auto list_json = ParseMatchingResponse(list_response->body, list_id);
            if (list_json == nullptr) {
                return std::unexpected("Music MCP tools/list response is not valid JSON-RPC");
            }
            auto list_result = GetResultObject(list_json.get());
            if (!list_result) {
                return std::unexpected(std::move(list_result.error()));
            }
            auto tools = cJSON_GetObjectItem(*list_result, "tools");
            bool found_resolve_tool = false;
            if (cJSON_IsArray(tools)) {
                cJSON* tool = nullptr;
                cJSON_ArrayForEach (tool, tools) {
                    auto name = cJSON_GetObjectItem(tool, "name");
                    if (cJSON_IsString(name) && strcmp(name->valuestring, kResolveToolName) == 0) {
                        found_resolve_tool = true;
                        break;
                    }
                }
            }
            if (!found_resolve_tool) {
                ResetSession();
                return std::unexpected("Music MCP does not expose resolve_bilibili_audio");
            }
            resolve_tool_verified_ = true;
        }
        return {};
    }
    return std::unexpected("Music MCP session could not be initialized");
}

std::expected<ExternalMcpClient::HttpResponse, std::string> ExternalMcpClient::PostJson(
    std::unique_ptr<Http>& http, const std::string& body, bool include_session, int64_t deadline_us,
    const CancellationCheck& is_cancelled) {
    auto network = Board::GetInstance().GetNetwork();
    if (network == nullptr) {
        return std::unexpected("Network interface is unavailable");
    }

    for (int attempt = 0; attempt < 2; ++attempt) {
        if (is_cancelled()) {
            if (http != nullptr) {
                http->Close();
                http.reset();
            }
            return std::unexpected("Music request was cancelled");
        }
        const int64_t remaining_us = deadline_us - esp_timer_get_time();
        if (remaining_us <= 0) {
            if (http != nullptr) {
                http->Close();
                http.reset();
            }
            return std::unexpected("Music MCP request timed out");
        }
        const int timeout_ms =
            std::min<int64_t>(kMaximumHttpTimeoutMs, (remaining_us + 999) / 1000);

        const bool reusing_connection = (http != nullptr);
        if (http == nullptr) {
            http = network->CreateHttp(0);
            if (http == nullptr) {
                return std::unexpected("Failed to create Music MCP HTTP client");
            }
        }

        http->SetTimeout(timeout_ms);
        http->SetKeepAlive(true);
        http->SetHeader("Authorization", "Bearer " + bearer_token_);
        http->SetHeader("Accept", "application/json, text/event-stream");
        http->SetHeader("Content-Type", "application/json");
        http->SetHeader("MCP-Protocol-Version", kProtocolVersion);
        if (include_session) {
            http->SetHeader("MCP-Session-Id", session_id_);
        }
        http->SetContent(std::string(body));

        auto opened = http->Open("POST", endpoint_);
        if (!opened) {
            http->Close();
            http.reset();
            if (reusing_connection && attempt == 0 && !is_cancelled()) {
                continue;
            }
            return std::unexpected("Failed to connect to Music MCP: " + opened.error().ToString());
        }

        const int64_t status_remaining_us = deadline_us - esp_timer_get_time();
        if (status_remaining_us <= 0) {
            http->Close();
            http.reset();
            return std::unexpected("Music MCP request timed out");
        }
        http->SetTimeout(
            std::min<int64_t>(kMaximumHttpTimeoutMs, (status_remaining_us + 999) / 1000));
        auto status = http->GetStatusCode();
        if (!status) {
            http->Close();
            http.reset();
            if (reusing_connection && attempt == 0 && !is_cancelled()) {
                continue;
            }
            return std::unexpected("Failed to read Music MCP HTTP status: " +
                                   status.error().ToString());
        }

        HttpResponse response;
        response.status_code = *status;
        response.session_id = http->GetResponseHeader("mcp-session-id");

        const std::string transfer_encoding =
            ToLowerAscii(http->GetResponseHeader("transfer-encoding"));
        const std::string content_length = http->GetResponseHeader("content-length");
        const bool is_chunked = transfer_encoding.find("chunked") != std::string::npos;
        const bool has_no_body = response.status_code == 202 || response.status_code == 204 ||
                                 (!is_chunked && content_length == "0");

        if (!has_no_body) {
            auto buffer = std::make_unique<std::array<char, 1024>>();
            bool retry_fresh_connection = false;
            while (!is_cancelled()) {
                const int64_t read_remaining_us = deadline_us - esp_timer_get_time();
                if (read_remaining_us <= 0) {
                    http->Close();
                    http.reset();
                    return std::unexpected("Music MCP request timed out");
                }
                http->SetTimeout(
                    std::min<int64_t>(kMaximumHttpTimeoutMs, (read_remaining_us + 999) / 1000));
                auto read = http->Read(buffer->data(), buffer->size());
                if (!read) {
                    http->Close();
                    http.reset();
                    if (reusing_connection && attempt == 0 && response.body.empty() &&
                        !is_cancelled()) {
                        retry_fresh_connection = true;
                        break;
                    }
                    return std::unexpected("Failed to read Music MCP response: " +
                                           read.error().ToString());
                }
                if (*read == 0) {
                    break;
                }
                if (*read < 0) {
                    http->Close();
                    http.reset();
                    return std::unexpected("Music MCP returned a negative HTTP read length");
                }
                if (response.body.size() + static_cast<size_t>(*read) > kMaximumResponseBytes) {
                    http->Close();
                    http.reset();
                    return std::unexpected("Music MCP response exceeds 16 KiB");
                }
                response.body.append(buffer->data(), *read);
            }
            if (retry_fresh_connection) {
                continue;
            }
        }

        if (is_cancelled()) {
            http->Close();
            http.reset();
            return std::unexpected("Music request was cancelled");
        }
        const std::string conn_header = ToLowerAscii(http->GetResponseHeader("connection"));
        if (conn_header.find("close") != std::string::npos) {
            http->Close();
            http.reset();
        }
        return response;
    }
    return std::unexpected("Failed to connect to Music MCP");
}

std::expected<BilibiliAudioDescriptor, std::string> ExternalMcpClient::CallResolveTool(
    std::unique_ptr<Http>& http, const std::string& query, int page, int64_t deadline_us,
    const CancellationCheck& is_cancelled) {
    for (int attempt = 0; attempt < 2; ++attempt) {
        const uint32_t call_id = NextRequestId();
        CJsonUniquePtr request(cJSON_CreateObject());
        CJsonUniquePtr params(cJSON_CreateObject());
        CJsonUniquePtr arguments(cJSON_CreateObject());
        if (request == nullptr || params == nullptr || arguments == nullptr) {
            return std::unexpected("Failed to allocate Music MCP tools/call request");
        }
        cJSON_AddStringToObject(request.get(), "jsonrpc", "2.0");
        cJSON_AddNumberToObject(request.get(), "id", call_id);
        cJSON_AddStringToObject(request.get(), "method", "tools/call");
        cJSON_AddStringToObject(params.get(), "name", kResolveToolName);
        cJSON_AddStringToObject(arguments.get(), "query", query.c_str());
        cJSON_AddNumberToObject(arguments.get(), "page", page);
        cJSON_AddStringToObject(arguments.get(), "output_profile", kOutputProfile);
        cJSON_AddItemToObject(params.get(), "arguments", arguments.release());
        cJSON_AddItemToObject(request.get(), "params", params.release());

        auto body = SerializeJson(request.get());
        if (!body) {
            return std::unexpected(std::move(body.error()));
        }
        auto response = PostJson(http, *body, true, deadline_us, is_cancelled);
        if (!response) {
            return std::unexpected(std::move(response.error()));
        }
        if (IsSessionExpiredResponse(response->status_code, response->body) && attempt == 0) {
            ResetSession();
            auto initialized = EnsureSession(http, deadline_us, is_cancelled);
            if (!initialized) {
                return std::unexpected(std::move(initialized.error()));
            }
            continue;
        }
        if (response->status_code == 401 || response->status_code == 403 ||
            IsSessionExpiredResponse(response->status_code, response->body)) {
            ResetSession();
        }
        auto status = CheckResponseStatus(*response, "Music MCP tools/call");
        if (!status) {
            return std::unexpected(std::move(status.error()));
        }

        auto response_json = ParseMatchingResponse(response->body, call_id);
        if (response_json == nullptr) {
            return std::unexpected("Music MCP tools/call response is not valid JSON-RPC");
        }
        auto result = GetResultObject(response_json.get());
        if (!result) {
            return std::unexpected(std::move(result.error()));
        }
        auto structured = GetStructuredContent(*result);
        if (!structured) {
            return std::unexpected(std::move(structured.error()));
        }

        BilibiliAudioDescriptor descriptor;
        auto media_id = GetRequiredString(structured->get(), "media_id", kMaximumMediaIdBytes);
        auto title = GetRequiredString(structured->get(), "title", kMaximumTitleBytes);
        auto playback_url =
            GetRequiredString(structured->get(), "playback_url", kMaximumPlaybackUrlBytes);
        auto open_before = GetRequiredString(structured->get(), "open_before", 64);
        auto expires_at = GetRequiredString(structured->get(), "expires_at", 64);
        auto container = GetRequiredString(structured->get(), "container", 16);
        auto codec = GetRequiredString(structured->get(), "codec", 16);
        if (!media_id || !title || !playback_url || !open_before || !expires_at || !container ||
            !codec) {
            if (!media_id) {
                return std::unexpected(std::move(media_id.error()));
            }
            if (!title) {
                return std::unexpected(std::move(title.error()));
            }
            if (!playback_url) {
                return std::unexpected(std::move(playback_url.error()));
            }
            if (!open_before) {
                return std::unexpected(std::move(open_before.error()));
            }
            if (!expires_at) {
                return std::unexpected(std::move(expires_at.error()));
            }
            if (!container) {
                return std::unexpected(std::move(container.error()));
            }
            return std::unexpected(std::move(codec.error()));
        }
        if (*container != "ogg" || *codec != "opus") {
            return std::unexpected("Music MCP returned an unsupported media format");
        }
        auto channels = cJSON_GetObjectItem(structured->get(), "channels");
        auto sample_rate = cJSON_GetObjectItem(structured->get(), "sample_rate");
        auto duration = cJSON_GetObjectItem(structured->get(), "duration_seconds");
        if (!cJSON_IsNumber(channels) || channels->valueint != 1 || !cJSON_IsNumber(sample_rate) ||
            (sample_rate->valueint != 8000 && sample_rate->valueint != 12000 &&
             sample_rate->valueint != 16000 && sample_rate->valueint != 24000 &&
             sample_rate->valueint != 48000) ||
            !cJSON_IsNumber(duration) || duration->valuedouble <= 0 ||
            duration->valuedouble > UINT32_MAX ||
            std::floor(duration->valuedouble) != duration->valuedouble) {
            return std::unexpected("Music MCP returned invalid audio metadata");
        }
        if (!IsAllowedPlaybackUrl(*playback_url)) {
            return std::unexpected(
                "Music MCP returned a playback URL outside the configured "
                "media gateway");
        }

        descriptor.media_id = std::move(*media_id);
        descriptor.title = std::move(*title);
        descriptor.duration_seconds = static_cast<uint32_t>(duration->valuedouble);
        descriptor.playback_url = std::move(*playback_url);
        descriptor.open_before = std::move(*open_before);
        descriptor.expires_at = std::move(*expires_at);
        descriptor.sample_rate = sample_rate->valueint;
        return descriptor;
    }
    return std::unexpected("Music MCP session could not be renewed");
}

bool ExternalMcpClient::IsAllowedPlaybackUrl(const std::string& url) const {
    if (!StartsWith(url, media_url_prefix_) || url.size() <= media_url_prefix_.size()) {
        return false;
    }
    for (size_t i = media_url_prefix_.size(); i < url.size(); ++i) {
        unsigned char ch = url[i];
        if (!std::isalnum(ch) && ch != '-' && ch != '_') {
            return false;
        }
    }
    return true;
}
