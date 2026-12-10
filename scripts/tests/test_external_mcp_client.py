import os
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "main"
BILIBILI_DIR = MAIN_DIR / "bilibili"
MANAGED_CJSON = ROOT / "managed_components" / "espressif__cjson" / "cJSON"


MINI_CJSON_HEADER = r"""
#ifndef MINI_CJSON_H_
#define MINI_CJSON_H_

#include <cstddef>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct cJSON {
    struct cJSON* next;
    struct cJSON* prev;
    struct cJSON* child;
    int type;
    char* valuestring;
    int valueint;
    double valuedouble;
    char* string;
} cJSON;

cJSON* cJSON_CreateObject(void);
cJSON* cJSON_AddStringToObject(cJSON* object, const char* name, const char* string);
cJSON* cJSON_AddNumberToObject(cJSON* object, const char* name, double number);
int cJSON_AddItemToObject(cJSON* object, const char* string, cJSON* item);
char* cJSON_PrintUnformatted(const cJSON* item);
void cJSON_Delete(cJSON* item);
void cJSON_free(void* object);
cJSON* cJSON_Parse(const char* value);
cJSON* cJSON_Duplicate(const cJSON* item, int recurse);
cJSON* cJSON_GetObjectItem(const cJSON* object, const char* string);
cJSON* cJSON_GetArrayItem(const cJSON* array, int index);
int cJSON_IsObject(const cJSON* item);
int cJSON_IsArray(const cJSON* item);
int cJSON_IsString(const cJSON* item);
int cJSON_IsNumber(const cJSON* item);
int cJSON_IsTrue(const cJSON* item);

#define cJSON_ArrayForEach(element, array) \
    for (element = ((array) != nullptr) ? (array)->child : nullptr; element != nullptr; \
         element = element->next)

#ifdef __cplusplus
}
#endif

#endif
"""

MINI_CJSON_SOURCE = r"""
#include "cJSON.h"

#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace {
enum JsonType {
    kInvalid = 0,
    kFalse = 1,
    kTrue = 2,
    kNull = 4,
    kNumber = 8,
    kString = 16,
    kArray = 32,
    kObject = 64,
};

char* DupStr(const char* s) {
    if (s == nullptr) return nullptr;
    size_t n = std::strlen(s);
    char* out = static_cast<char*>(std::malloc(n + 1));
    std::memcpy(out, s, n + 1);
    return out;
}

cJSON* NewNode(int type) {
    auto* n = static_cast<cJSON*>(std::calloc(1, sizeof(cJSON)));
    n->type = type;
    return n;
}

void AppendChild(cJSON* parent, cJSON* item) {
    if (parent->child == nullptr) {
        parent->child = item;
        return;
    }
    cJSON* tail = parent->child;
    while (tail->next != nullptr) tail = tail->next;
    tail->next = item;
    item->prev = tail;
}

void SkipWs(const char*& p) {
    while (*p && std::isspace(static_cast<unsigned char>(*p))) ++p;
}

bool ParseStringRaw(const char*& p, std::string& out) {
    if (*p != '"') return false;
    ++p;
    out.clear();
    while (*p && *p != '"') {
        if (*p == '\\') {
            ++p;
            if (!*p) return false;
            switch (*p) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                default: out.push_back(*p); break;
            }
            ++p;
        } else {
            out.push_back(*p++);
        }
    }
    if (*p != '"') return false;
    ++p;
    return true;
}

cJSON* ParseValue(const char*& p);

cJSON* ParseArray(const char*& p) {
    ++p;
    cJSON* arr = NewNode(kArray);
    SkipWs(p);
    if (*p == ']') {
        ++p;
        return arr;
    }
    while (*p) {
        SkipWs(p);
        cJSON* item = ParseValue(p);
        if (!item) { cJSON_Delete(arr); return nullptr; }
        AppendChild(arr, item);
        SkipWs(p);
        if (*p == ',') { ++p; continue; }
        if (*p == ']') { ++p; return arr; }
        cJSON_Delete(arr);
        return nullptr;
    }
    cJSON_Delete(arr);
    return nullptr;
}

cJSON* ParseObject(const char*& p) {
    ++p;
    cJSON* obj = NewNode(kObject);
    SkipWs(p);
    if (*p == '}') {
        ++p;
        return obj;
    }
    while (*p) {
        SkipWs(p);
        std::string key;
        if (!ParseStringRaw(p, key)) { cJSON_Delete(obj); return nullptr; }
        SkipWs(p);
        if (*p != ':') { cJSON_Delete(obj); return nullptr; }
        ++p;
        SkipWs(p);
        cJSON* val = ParseValue(p);
        if (!val) { cJSON_Delete(obj); return nullptr; }
        val->string = DupStr(key.c_str());
        AppendChild(obj, val);
        SkipWs(p);
        if (*p == ',') { ++p; continue; }
        if (*p == '}') { ++p; return obj; }
        cJSON_Delete(obj);
        return nullptr;
    }
    cJSON_Delete(obj);
    return nullptr;
}

cJSON* ParseValue(const char*& p) {
    SkipWs(p);
    if (*p == '{') return ParseObject(p);
    if (*p == '[') return ParseArray(p);
    if (*p == '"') {
        std::string s;
        if (!ParseStringRaw(p, s)) return nullptr;
        cJSON* node = NewNode(kString);
        node->valuestring = DupStr(s.c_str());
        return node;
    }
    if (std::strncmp(p, "true", 4) == 0) { p += 4; return NewNode(kTrue); }
    if (std::strncmp(p, "false", 5) == 0) { p += 5; return NewNode(kFalse); }
    if (std::strncmp(p, "null", 4) == 0) { p += 4; return NewNode(kNull); }
    if (*p == '-' || std::isdigit(static_cast<unsigned char>(*p))) {
        char* end = nullptr;
        double d = std::strtod(p, &end);
        if (end == p) return nullptr;
        p = end;
        cJSON* node = NewNode(kNumber);
        node->valuedouble = d;
        node->valueint = static_cast<int>(d);
        return node;
    }
    return nullptr;
}

void EscapeString(const char* s, std::string& out) {
    out.push_back('"');
    for (const char* p = s ? s : ""; *p; ++p) {
        if (*p == '"' || *p == '\\') { out.push_back('\\'); out.push_back(*p); }
        else if (*p == '\n') out += "\\n";
        else if (*p == '\r') out += "\\r";
        else if (*p == '\t') out += "\\t";
        else out.push_back(*p);
    }
    out.push_back('"');
}

void PrintNode(const cJSON* node, std::string& out) {
    if (!node) { out += "null"; return; }
    switch (node->type) {
        case kTrue: out += "true"; break;
        case kFalse: out += "false"; break;
        case kNull: out += "null"; break;
        case kNumber: {
            char buf[64];
            if (std::floor(node->valuedouble) == node->valuedouble) {
                std::snprintf(buf, sizeof(buf), "%.0f", node->valuedouble);
            } else {
                std::snprintf(buf, sizeof(buf), "%g", node->valuedouble);
            }
            out += buf;
            break;
        }
        case kString: EscapeString(node->valuestring, out); break;
        case kArray:
            out.push_back('[');
            for (const cJSON* c = node->child; c; c = c->next) {
                if (c != node->child) out.push_back(',');
                PrintNode(c, out);
            }
            out.push_back(']');
            break;
        case kObject:
            out.push_back('{');
            for (const cJSON* c = node->child; c; c = c->next) {
                if (c != node->child) out.push_back(',');
                EscapeString(c->string, out);
                out.push_back(':');
                PrintNode(c, out);
            }
            out.push_back('}');
            break;
        default: out += "null"; break;
    }
}
}  // namespace

extern "C" {
cJSON* cJSON_CreateObject(void) { return NewNode(kObject); }
cJSON* cJSON_AddStringToObject(cJSON* object, const char* name, const char* string) {
    cJSON* item = NewNode(kString);
    item->valuestring = DupStr(string);
    cJSON_AddItemToObject(object, name, item);
    return item;
}
cJSON* cJSON_AddNumberToObject(cJSON* object, const char* name, double number) {
    cJSON* item = NewNode(kNumber);
    item->valuedouble = number;
    item->valueint = static_cast<int>(number);
    cJSON_AddItemToObject(object, name, item);
    return item;
}
int cJSON_AddItemToObject(cJSON* object, const char* string, cJSON* item) {
    if (!object || !string || !item) return 0;
    item->string = DupStr(string);
    AppendChild(object, item);
    return 1;
}
char* cJSON_PrintUnformatted(const cJSON* item) {
    std::string out;
    PrintNode(item, out);
    return DupStr(out.c_str());
}
void cJSON_Delete(cJSON* item) {
    while (item) {
        cJSON* next = item->next;
        if (item->child) cJSON_Delete(item->child);
        std::free(item->valuestring);
        std::free(item->string);
        std::free(item);
        item = next;
    }
}
void cJSON_free(void* object) { std::free(object); }
cJSON* cJSON_Parse(const char* value) {
    if (!value) return nullptr;
    const char* p = value;
    cJSON* root = ParseValue(p);
    if (!root) return nullptr;
    SkipWs(p);
    if (*p != '\0') { cJSON_Delete(root); return nullptr; }
    return root;
}
cJSON* cJSON_Duplicate(const cJSON* item, int recurse) {
    if (!item) return nullptr;
    cJSON* copy = NewNode(item->type);
    copy->valueint = item->valueint;
    copy->valuedouble = item->valuedouble;
    copy->valuestring = DupStr(item->valuestring);
    if (recurse) {
        for (const cJSON* c = item->child; c; c = c->next) {
            cJSON* child_copy = cJSON_Duplicate(c, 1);
            child_copy->string = DupStr(c->string);
            AppendChild(copy, child_copy);
        }
    }
    return copy;
}
cJSON* cJSON_GetObjectItem(const cJSON* object, const char* string) {
    if (!object || !string) return nullptr;
    for (cJSON* c = object->child; c; c = c->next) {
        if (c->string && std::strcmp(c->string, string) == 0) return c;
    }
    return nullptr;
}
cJSON* cJSON_GetArrayItem(const cJSON* array, int index) {
    if (!array || index < 0) return nullptr;
    cJSON* c = array->child;
    while (c && index > 0) { c = c->next; --index; }
    return c;
}
int cJSON_IsObject(const cJSON* item) { return item && item->type == kObject; }
int cJSON_IsArray(const cJSON* item) { return item && item->type == kArray; }
int cJSON_IsString(const cJSON* item) { return item && item->type == kString; }
int cJSON_IsNumber(const cJSON* item) { return item && item->type == kNumber; }
int cJSON_IsTrue(const cJSON* item) { return item && item->type == kTrue; }
}
"""


TEST_DRIVER = r"""
#include <algorithm>
#include <cassert>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <expected>
#include <functional>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "board.h"
#include "esp_timer.h"
#include "external_mcp_client.h"
#include "http.h"

static int64_t g_now_us = 1000000;
int64_t esp_timer_get_time() { return g_now_us; }

struct ScriptedResponse {
    bool open_error = false;
    bool status_error = false;
    bool read_error = false;
    int status_code = 200;
    std::map<std::string, std::string> headers;
    std::string body;
    int64_t new_conn_cost_us = 100000;
    int64_t reuse_conn_cost_us = 20000;
};

struct RecordedRequest {
    std::string method;
    std::string url;
    bool keep_alive = false;
    int timeout_ms = 0;
    bool reused_connection = false;
    std::map<std::string, std::string> headers;
    std::string body;
};

struct MockState {
    std::deque<ScriptedResponse> scripted;
    std::vector<RecordedRequest> requests;
    int http_creates = 0;
    int http_closes = 0;
    int read_calls_on_no_body = 0;

    void Reset() {
        scripted.clear();
        requests.clear();
        http_creates = 0;
        http_closes = 0;
        read_calls_on_no_body = 0;
        g_now_us = 1000000;
    }
};

static MockState g_state;

static std::string Lower(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(),
                   [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return s;
}

class MockHttp : public Http {
public:
    MockHttp() { ++g_state.http_creates; }
    ~MockHttp() override { Close(); }

    void SetTimeout(int timeout_ms) override { timeout_ms_ = timeout_ms; }
    void SetHeader(const std::string& key, const std::string& value) override {
        req_headers_[Lower(key)] = value;
    }
    void SetContent(std::string&& content) override { req_body_ = std::move(content); }
    void SetKeepAlive(bool enable) override { keep_alive_ = enable; }

    NetworkResult<> Open(const std::string& method, const std::string& url) override {
        assert(!g_state.scripted.empty());
        current_ = std::move(g_state.scripted.front());
        g_state.scripted.pop_front();

        const bool reused = connected_;
        g_now_us += reused ? current_.reuse_conn_cost_us : current_.new_conn_cost_us;

        RecordedRequest rec;
        rec.method = method;
        rec.url = url;
        rec.keep_alive = keep_alive_;
        rec.timeout_ms = timeout_ms_;
        rec.reused_connection = reused;
        rec.headers = req_headers_;
        rec.body = req_body_;
        g_state.requests.push_back(std::move(rec));

        req_headers_.clear();
        req_body_.clear();
        read_offset_ = 0;

        if (current_.open_error) {
            connected_ = false;
            return Fail(NetworkError{"transmit_failed"});
        }
        connected_ = true;
        return {};
    }

    void Close() override {
        if (connected_) {
            connected_ = false;
            ++g_state.http_closes;
        }
    }

    NetworkResult<int> GetStatusCode() override {
        if (current_.status_error) {
            return FailValue<int>(NetworkError{"timeout"});
        }
        return current_.status_code;
    }

    std::string GetResponseHeader(const std::string& key) const override {
        auto it = current_.headers.find(Lower(key));
        return it == current_.headers.end() ? std::string() : it->second;
    }

    NetworkResult<int> Read(char* buffer, size_t buffer_size) override {
        if (current_.status_code == 202 || current_.status_code == 204 ||
            (GetResponseHeader("transfer-encoding").find("chunked") == std::string::npos &&
             GetResponseHeader("content-length") == "0")) {
            ++g_state.read_calls_on_no_body;
        }
        if (current_.read_error) {
            return FailValue<int>(NetworkError{"server_disconnected"});
        }
        if (read_offset_ >= current_.body.size()) {
            return 0;
        }
        size_t n = std::min(buffer_size, current_.body.size() - read_offset_);
        std::memcpy(buffer, current_.body.data() + read_offset_, n);
        read_offset_ += n;
        return static_cast<int>(n);
    }

    NetworkResult<int> Write(const char*, size_t) override { return 0; }
    size_t GetBodyLength() override { return current_.body.size(); }
    std::string ReadAll() override { return current_.body; }

private:
    bool connected_ = false;
    bool keep_alive_ = false;
    int timeout_ms_ = 0;
    std::map<std::string, std::string> req_headers_;
    std::string req_body_;
    ScriptedResponse current_;
    size_t read_offset_ = 0;
};

class MockNetwork : public NetworkInterface {
public:
    std::unique_ptr<Http> CreateHttp(int) override { return std::make_unique<MockHttp>(); }
};

Board& Board::GetInstance() {
    static Board instance;
    return instance;
}

NetworkInterface* Board::GetNetwork() {
    static MockNetwork net;
    return &net;
}

static ScriptedResponse InitResp(int id, const std::string& sid,
                                 int64_t new_cost = 100000) {
    ScriptedResponse r;
    r.status_code = 200;
    r.headers = {{"connection", "keep-alive"},
                 {"transfer-encoding", "chunked"},
                 {"mcp-session-id", sid}};
    r.body = "data: {\"jsonrpc\":\"2.0\",\"id\":" + std::to_string(id) +
             ",\"result\":{\"protocolVersion\":\"2025-06-18\"}}\n\n";
    r.new_conn_cost_us = new_cost;
    return r;
}

static ScriptedResponse InitializedResp() {
    ScriptedResponse r;
    r.status_code = 202;
    r.headers = {{"connection", "keep-alive"}, {"content-length", "0"}};
    return r;
}

static ScriptedResponse ToolsListResp(int id) {
    ScriptedResponse r;
    r.status_code = 200;
    r.headers = {{"connection", "keep-alive"}, {"transfer-encoding", "chunked"}};
    r.body = "data: {\"jsonrpc\":\"2.0\",\"id\":" + std::to_string(id) +
             ",\"result\":{\"tools\":[{\"name\":\"resolve_bilibili_audio\"}]}}\n\n";
    return r;
}

static ScriptedResponse ResolveResp(int id) {
    ScriptedResponse r;
    r.status_code = 200;
    r.headers = {{"connection", "keep-alive"}, {"transfer-encoding", "chunked"}};
    r.body =
        "data: {\"jsonrpc\":\"2.0\",\"id\":" + std::to_string(id) +
        ",\"result\":{\"structuredContent\":{\"media_id\":\"BV1test:1\",\"title\":\"Song\","
        "\"playback_url\":\"https://music.example.com/v1/play/tok-123\","
        "\"open_before\":\"2026-12-10T06:30:00Z\",\"expires_at\":\"2026-12-10T12:00:00Z\","
        "\"container\":\"ogg\",\"codec\":\"opus\",\"channels\":1,\"sample_rate\":48000,"
        "\"duration_seconds\":134}}}\n\n";
    return r;
}

static const std::string kEndpoint = "https://music.example.com/mcp";
static const std::string kPrefix = "https://music.example.com/v1/play/";
static const std::string kToken = "0123456789abcdef0123456789abcdef0123456789abcdef";

static void TestKeepAliveSingleConnectionColdResolve() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    // Slow 5.5s network on fresh TLS handshake, fast reuse on Keep-Alive!
    g_state.scripted.push_back(InitResp(1, "sess-ka-1", 5500000));
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(2));
    g_state.scripted.push_back(ResolveResp(3));

    auto res = client.ResolveBilibiliAudio("test song", 1, []() { return false; });
    assert(res.has_value());
    assert(res->media_id == "BV1test:1");
    assert(res->playback_url == "https://music.example.com/v1/play/tok-123");
    assert(client.HasVerifiedSession());

    // All 4 requests must share ONE single Http instance with Keep-Alive enabled!
    assert(g_state.http_creates == 1);
    assert(g_state.http_closes == 1);
    assert(g_state.read_calls_on_no_body == 0);
    assert(g_state.requests.size() == 4);
    assert(!g_state.requests[0].reused_connection);
    assert(g_state.requests[1].reused_connection);
    assert(g_state.requests[2].reused_connection);
    assert(g_state.requests[3].reused_connection);
    for (const auto& req : g_state.requests) {
        assert(req.keep_alive);
        assert(req.timeout_ms <= 15000 && req.timeout_ms > 0);
    }
    assert(g_state.requests[1].headers["mcp-session-id"] == "sess-ka-1");
    assert(g_state.requests[3].headers["mcp-session-id"] == "sess-ka-1");
}

static void TestPrewarmThenSingleRequestResolve() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    g_state.scripted.push_back(InitResp(1, "sess-warm-1"));
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(2));

    auto warm = client.PrewarmSession([]() { return false; });
    assert(warm.has_value());
    assert(client.HasVerifiedSession());
    assert(g_state.http_creates == 1);
    assert(g_state.http_closes == 1);
    assert(g_state.requests.size() == 3);

    // Second PrewarmSession is a 0-request no-op
    auto warm2 = client.PrewarmSession([]() { return false; });
    assert(warm2.has_value());
    assert(g_state.requests.size() == 3);

    // Subsequent ResolveBilibiliAudio only sends 1 request (tools/call)!
    g_state.scripted.push_back(ResolveResp(3));
    auto res = client.ResolveBilibiliAudio("warm song", 1, []() { return false; });
    assert(res.has_value());
    assert(g_state.requests.size() == 4);
    assert(g_state.http_creates == 2);
    assert(g_state.http_closes == 2);
    assert(g_state.requests[3].headers["mcp-session-id"] == "sess-warm-1");
}

static void TestPartialSessionPreservedOnToolsListTimeout() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    g_state.scripted.push_back(InitResp(1, "sess-partial-1"));
    g_state.scripted.push_back(InitializedResp());
    // tools/list fails on reused connection, then also fails on fresh retry
    ScriptedResponse timeout_err;
    timeout_err.status_error = true;
    g_state.scripted.push_back(timeout_err);
    g_state.scripted.push_back(timeout_err);

    auto first = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(!first.has_value());
    assert(!client.HasVerifiedSession());

    // Next attempt must preserve sess-partial-1 & initialized_notification_sent_ and skip straight
    // to tools/list (id=3) + tools/call (id=4)!
    g_state.requests.clear();
    g_state.http_creates = 0;
    g_state.scripted.push_back(ToolsListResp(3));
    g_state.scripted.push_back(ResolveResp(4));

    auto second = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(second.has_value());
    assert(client.HasVerifiedSession());
    assert(g_state.http_creates == 1);
    assert(g_state.requests.size() == 2);
    assert(g_state.requests[0].headers["mcp-session-id"] == "sess-partial-1");
    assert(g_state.requests[0].body.find("\"tools/list\"") != std::string::npos);
    assert(g_state.requests[1].body.find("\"tools/call\"") != std::string::npos);
}

static void TestExpiredSessionRecoversOn404And400() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    // Warm session first
    g_state.scripted.push_back(InitResp(1, "sess-old"));
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(2));
    assert(client.PrewarmSession([]() { return false; }).has_value());

    // 1) Server returns 404 Session not found on tools/call -> rebuilds over same Keep-Alive Http!
    g_state.requests.clear();
    g_state.http_creates = 0;
    ScriptedResponse expired_404;
    expired_404.status_code = 404;
    expired_404.headers = {{"connection", "keep-alive"}, {"content-length", "28"}};
    expired_404.body = "Not Found: Session not found";
    g_state.scripted.push_back(expired_404);
    g_state.scripted.push_back(InitResp(4, "sess-new-404"));
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(5));
    g_state.scripted.push_back(ResolveResp(6));

    auto res1 = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(res1.has_value());
    assert(g_state.http_creates == 1);
    assert(g_state.requests.size() == 5);
    assert(g_state.requests[4].headers["mcp-session-id"] == "sess-new-404");

    // 2) Server returns 400 Invalid session ID on tools/call -> rebuilds cleanly!
    g_state.requests.clear();
    g_state.http_creates = 0;
    ScriptedResponse expired_400;
    expired_400.status_code = 400;
    expired_400.headers = {{"connection", "keep-alive"}, {"content-length", "18"}};
    expired_400.body = "Invalid session ID";
    g_state.scripted.push_back(expired_400);
    g_state.scripted.push_back(InitResp(8, "sess-new-400"));
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(9));
    g_state.scripted.push_back(ResolveResp(10));

    auto res2 = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(res2.has_value());
    assert(g_state.http_creates == 1);
    assert(g_state.requests.size() == 5);
    assert(g_state.requests[4].headers["mcp-session-id"] == "sess-new-400");
}

static void TestStaleKeepAliveRetriesOnFreshConnection() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    g_state.scripted.push_back(InitResp(1, "sess-retry-1"));
    // Step 2 fails on reused connection, succeeds on fresh connection!
    ScriptedResponse broken_reuse;
    broken_reuse.open_error = true;
    g_state.scripted.push_back(broken_reuse);
    g_state.scripted.push_back(InitializedResp());
    g_state.scripted.push_back(ToolsListResp(2));
    g_state.scripted.push_back(ResolveResp(3));

    auto res = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(res.has_value());
    assert(g_state.http_creates == 2);
    assert(g_state.requests.size() == 5);
    assert(g_state.requests[1].reused_connection);
    assert(!g_state.requests[2].reused_connection);
    assert(g_state.requests[3].reused_connection);
}

static void TestDeadlineExhaustionAbortsCleanly() {
    g_state.Reset();
    ExternalMcpClient client(kEndpoint, kPrefix, kToken);

    // Make step 1 burn the full 20s resolve deadline
    g_state.scripted.push_back(InitResp(1, "sess-slow", 20500000));
    auto res = client.ResolveBilibiliAudio("song", 1, []() { return false; });
    assert(!res.has_value());
    assert(res.error().find("timed out") != std::string::npos);
}

int main() {
    TestKeepAliveSingleConnectionColdResolve();
    TestPrewarmThenSingleRequestResolve();
    TestPartialSessionPreservedOnToolsListTimeout();
    TestExpiredSessionRecoversOn404And400();
    TestStaleKeepAliveRetriesOnFreshConnection();
    TestDeadlineExhaustionAbortsCleanly();
    std::printf("ExternalMcpClient host regression tests passed!\n");
    return 0;
}
"""


class ExternalMcpClientTest(unittest.TestCase):
    def _run_host_driver(self, force_mini_cjson: bool = False):
        with tempfile.TemporaryDirectory() as directory:
            build_dir = Path(directory)
            (build_dir / "esp_timer.h").write_text(
                "#pragma once\n#include <cstdint>\nint64_t esp_timer_get_time();\n",
                encoding="utf-8",
            )
            (build_dir / "http.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include <cstddef>
                    #include <expected>
                    #include <string>

                    struct NetworkError {
                        std::string msg;
                        std::string ToString() const { return msg; }
                    };

                    template <typename T = void>
                    using NetworkResult = std::expected<T, NetworkError>;

                    class Http {
                    public:
                        virtual ~Http() = default;
                        virtual void SetTimeout(int timeout_ms) = 0;
                        virtual void SetHeader(const std::string& key, const std::string& value) = 0;
                        virtual void SetContent(std::string&& content) = 0;
                        virtual void SetKeepAlive(bool enable) = 0;
                        virtual NetworkResult<> Open(const std::string& method, const std::string& url) = 0;
                        virtual void Close() = 0;
                        virtual NetworkResult<int> Read(char* buffer, size_t buffer_size) = 0;
                        virtual NetworkResult<int> Write(const char* buffer, size_t buffer_size) = 0;
                        virtual NetworkResult<int> GetStatusCode() = 0;
                        virtual std::string GetResponseHeader(const std::string& key) const = 0;
                        virtual size_t GetBodyLength() = 0;
                        virtual std::string ReadAll() = 0;
                    protected:
                        NetworkResult<> Fail(NetworkError err) { return std::unexpected(err); }
                        template <typename T>
                        NetworkResult<T> FailValue(NetworkError err) { return std::unexpected(err); }
                    };
                    """
                ),
                encoding="utf-8",
            )
            (build_dir / "board.h").write_text(
                textwrap.dedent(
                    """
                    #pragma once
                    #include <memory>
                    #include "http.h"

                    class NetworkInterface {
                    public:
                        virtual ~NetworkInterface() = default;
                        virtual std::unique_ptr<Http> CreateHttp(int connect_id = -1) = 0;
                    };

                    class Board {
                    public:
                        static Board& GetInstance();
                        NetworkInterface* GetNetwork();
                    };
                    """
                ),
                encoding="utf-8",
            )

            extra_includes = []
            extra_sources = []
            cjson_c = MANAGED_CJSON / "cJSON.c"
            if not force_mini_cjson and cjson_c.exists():
                extra_includes.append(f"-I{MANAGED_CJSON}")
                cjson_obj = build_dir / "cJSON.o"
                cc_cmd = shlex.split(os.environ.get("CC", "cc")) + [
                    "-c",
                    str(cjson_c),
                    "-o",
                    str(cjson_obj),
                ]
                subprocess.run(cc_cmd, check=True, cwd=build_dir)
                extra_sources.append(str(cjson_obj))
            else:
                (build_dir / "cJSON.h").write_text(MINI_CJSON_HEADER, encoding="utf-8")
                cjson_cc = build_dir / "mini_cjson.cc"
                cjson_cc.write_text(MINI_CJSON_SOURCE, encoding="utf-8")
                extra_sources.append(str(cjson_cc))

            source = build_dir / "external_mcp_client_test.cc"
            source.write_text(TEST_DRIVER, encoding="utf-8")
            executable = build_dir / "external_mcp_client_test"
            command = (
                shlex.split(os.environ.get("CXX", "c++"))
                + [
                    "-std=c++23",
                    f"-I{build_dir}",
                    f"-I{MAIN_DIR}",
                    f"-I{BILIBILI_DIR}",
                ]
                + extra_includes
                + [
                    str(source),
                    str(BILIBILI_DIR / "external_mcp_client.cc"),
                ]
                + extra_sources
                + ["-o", str(executable)]
            )
            subprocess.run(command, check=True, cwd=build_dir)
            subprocess.run([executable], check=True, cwd=build_dir)

    def test_keep_alive_prewarm_recovery_and_deadlines(self):
        self._run_host_driver(force_mini_cjson=False)

    def test_keep_alive_prewarm_recovery_standalone_ci_mode(self):
        self._run_host_driver(force_mini_cjson=True)


if __name__ == "__main__":
    unittest.main()
