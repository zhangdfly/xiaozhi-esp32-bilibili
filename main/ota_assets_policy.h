#ifndef OTA_ASSETS_POLICY_H_
#define OTA_ASSETS_POLICY_H_

#include <cJSON.h>

#include <cctype>
#include <string>
#include <string_view>

struct OtaAssetsUpdate {
    bool has_update = false;
    std::string url;
    std::string sha256;
};

// Strip path, query, and fragment so high-entropy OTA gateway paths or signed
// asset download URLs are never printed to logs or displayed on screen.
inline std::string RedactUrlForLog(std::string_view url) {
    const size_t scheme_pos = url.find("://");
    if (scheme_pos == std::string_view::npos || scheme_pos == 0) {
        return "<redacted>";
    }
    const size_t host_start = scheme_pos + 3;
    if (host_start >= url.size()) {
        return "<redacted>";
    }
    size_t host_end = url.find_first_of("/?#", host_start);
    if (host_end == host_start) {
        return "<redacted>";
    }
    if (host_end == std::string_view::npos) {
        return std::string(url);
    }
    std::string redacted(url.substr(0, host_end));
    redacted += "/<redacted>";
    return redacted;
}

inline std::string NormalizeLowerHex(std::string_view value) {
    std::string out;
    out.reserve(value.size());
    for (unsigned char ch : value) {
        out.push_back(static_cast<char>(std::tolower(ch)));
    }
    return out;
}

inline bool IsValidHttpUrl(std::string_view url) {
    return (url.starts_with("https://") && url.size() > 8) ||
           (url.starts_with("http://") && url.size() > 7);
}

inline OtaAssetsUpdate EvaluateOtaAssetsUpdate(std::string_view url, std::string_view remote_sha256,
                                               std::string_view local_sha256) {
    OtaAssetsUpdate result;
    if (!IsValidHttpUrl(url) || remote_sha256.empty()) {
        return result;
    }
    std::string normalized_remote = NormalizeLowerHex(remote_sha256);
    std::string normalized_local = NormalizeLowerHex(local_sha256);
    if (normalized_remote == normalized_local) {
        return result;
    }
    result.has_update = true;
    result.url = std::string(url);
    result.sha256 = std::move(normalized_remote);
    return result;
}

inline OtaAssetsUpdate ParseOtaAssetsResponse(const cJSON* root, std::string_view local_sha256) {
    if (root == nullptr || !cJSON_IsObject(root)) {
        return {};
    }
    const cJSON* assets = cJSON_GetObjectItem(root, "assets");
    if (!cJSON_IsObject(assets)) {
        return {};
    }
    const cJSON* url = cJSON_GetObjectItem(assets, "url");
    const cJSON* sha256 = cJSON_GetObjectItem(assets, "sha256");
    if (!cJSON_IsString(url) || url->valuestring == nullptr || !cJSON_IsString(sha256) ||
        sha256->valuestring == nullptr) {
        return {};
    }
    return EvaluateOtaAssetsUpdate(url->valuestring, sha256->valuestring, local_sha256);
}

#endif  // OTA_ASSETS_POLICY_H_
