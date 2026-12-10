#ifndef OTA_ASSETS_POLICY_H_
#define OTA_ASSETS_POLICY_H_

#include <cJSON.h>

#include <cctype>
#include <string>
#include <string_view>

// ESP-IDF NVS keys must be at most 15 bytes (excluding NUL terminator).
inline constexpr char kAssetsNvsNamespace[] = "assets";
inline constexpr char kAssetsNvsDownloadUrlKey[] = "download_url";
inline constexpr char kAssetsNvsPendingSha256Key[] = "pending_sha256";
inline constexpr char kAssetsNvsOtaSha256Key[] = "ota_sha256";

static_assert(std::string_view(kAssetsNvsNamespace).size() <= 15);
static_assert(std::string_view(kAssetsNvsDownloadUrlKey).size() <= 15);
static_assert(std::string_view(kAssetsNvsPendingSha256Key).size() <= 15);
static_assert(std::string_view(kAssetsNvsOtaSha256Key).size() <= 15);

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

// If the assets partition checksum is currently invalid (e.g. interrupted prior
// flash), report empty local SHA-256 so the OTA server re-delivers assets to
// self-heal the partition even if NVS still holds an older ota_sha256.
inline std::string EffectiveLocalAssetsSha256(bool partition_valid,
                                              std::string_view stored_sha256) {
    if (!partition_valid) {
        return {};
    }
    return std::string(stored_sha256);
}

// Queue a two-phase pre-Apply() assets download whenever the flash partition
// exists (even if currently corrupt/invalid) and this boot has not already
// failed an assets download (prevents infinite reboot loops).
inline bool ShouldQueueOtaAssetsUpdate(bool has_partition, bool has_new_assets,
                                       bool download_failed_this_boot) {
    return has_partition && has_new_assets && !download_failed_this_boot;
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
