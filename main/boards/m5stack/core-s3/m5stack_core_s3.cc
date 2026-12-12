#include <driver/i2c_master.h>
#include <esp_lcd_ili9341.h>
#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <esp_log.h>
#include <esp_timer.h>

#include <cmath>
#include <cstdio>
#include <string>

#include "application.h"
#include "audio/ambient_listen_policy.h"
#include "audio/engines/wake_threshold_policy.h"
#include "axp2101.h"
#include "config.h"
#include "cores3_audio_codec.h"
#include "display/lcd_display.h"
#include "esp_video.h"
#include "i2c_device.h"
#include "mcp_server.h"
#include "power_save_timer.h"
#include "settings.h"
#include "touch_guard.h"
#include "wifi_board.h"

#define TAG "M5StackCoreS3Board"

class Pmic : public Axp2101 {
public:
    // Power Init
    Pmic(i2c_master_bus_handle_t i2c_bus, uint8_t addr) : Axp2101(i2c_bus, addr) {
        uint8_t data = ReadReg(0x90);
        data |= 0b10110100;
        WriteReg(0x90, data);
        WriteReg(0x99, (0b11110 - 5));
        WriteReg(0x97, (0b11110 - 2));
        WriteReg(0x69, 0b00110101);
        WriteReg(0x30, 0b111111);
        WriteReg(0x90, 0xBF);
        WriteReg(0x94, 33 - 5);
        WriteReg(0x95, 33 - 5);
    }

    void SetBrightness(uint8_t brightness) {
        brightness = ((brightness + 641) >> 5);
        WriteReg(0x99, brightness);
    }
};

class CustomBacklight : public Backlight {
public:
    CustomBacklight(Pmic* pmic) : pmic_(pmic) {}

    void SetBrightnessImpl(uint8_t brightness) override {
        pmic_->SetBrightness(target_brightness_);
        brightness_ = target_brightness_;
    }

private:
    Pmic* pmic_;
};

class Aw9523 : public I2cDevice {
public:
    // Exanpd IO Init
    Aw9523(i2c_master_bus_handle_t i2c_bus, uint8_t addr) : I2cDevice(i2c_bus, addr) {
        WriteReg(0x02, 0b00000111);  // P0
        WriteReg(0x03, 0b10001111);  // P1
        WriteReg(0x04, 0b00011000);  // CONFIG_P0
        WriteReg(0x05, 0b00001100);  // CONFIG_P1
        WriteReg(0x11, 0b00010000);  // GCR P0 port is Push-Pull mode.
        WriteReg(0x12, 0b11111111);  // LEDMODE_P0
        WriteReg(0x13, 0b11111111);  // LEDMODE_P1
    }

    void ResetAw88298() {
        ESP_LOGI(TAG, "Reset AW88298");
        WriteReg(0x02, 0b00000011);
        vTaskDelay(pdMS_TO_TICKS(10));
        WriteReg(0x02, 0b00000111);
        vTaskDelay(pdMS_TO_TICKS(50));
    }

    void ResetIli9342() {
        ESP_LOGI(TAG, "Reset IlI9342");
        WriteReg(0x03, 0b10000001);
        vTaskDelay(pdMS_TO_TICKS(20));
        WriteReg(0x03, 0b10000011);
        vTaskDelay(pdMS_TO_TICKS(10));
    }
};

class Ft6336 : public I2cDevice {
public:
    struct TouchPoint_t {
        int num = 0;
        int x = -1;
        int y = -1;
    };

    Ft6336(i2c_master_bus_handle_t i2c_bus, uint8_t addr) : I2cDevice(i2c_bus, addr) {
        uint8_t chip_id = ReadReg(0xA3);
        ESP_LOGI(TAG, "Get chip ID: 0x%02X", chip_id);
        read_buffer_ = new uint8_t[6];
    }

    ~Ft6336() { delete[] read_buffer_; }

    void UpdateTouchPoint() {
        ReadRegs(0x02, read_buffer_, 6);
        tp_.num = read_buffer_[0] & 0x0F;
        tp_.x = ((read_buffer_[1] & 0x0F) << 8) | read_buffer_[2];
        tp_.y = ((read_buffer_[3] & 0x0F) << 8) | read_buffer_[4];
    }

    inline const TouchPoint_t& GetTouchPoint() { return tp_; }

private:
    uint8_t* read_buffer_ = nullptr;
    TouchPoint_t tp_;
};

class M5StackCoreS3Board : public WifiBoard {
private:
    i2c_master_bus_handle_t i2c_bus_;
    Pmic* pmic_;
    Aw9523* aw9523_;
    Ft6336* ft6336_;
    LcdDisplay* display_;
    EspVideo* camera_;
    esp_timer_handle_t touchpad_timer_;
    PowerSaveTimer* power_save_timer_;
    CoreS3TouchGuard touch_guard_;

    void InitializePowerSaveTimer() {
        power_save_timer_ = new PowerSaveTimer(-1, 60, 300);
        power_save_timer_->OnEnterSleepMode([this]() {
            GetDisplay()->SetPowerSaveMode(true);
            GetBacklight()->SetBrightness(10);
        });
        power_save_timer_->OnExitSleepMode([this]() {
            GetDisplay()->SetPowerSaveMode(false);
            GetBacklight()->RestoreBrightness();
        });
        power_save_timer_->OnShutdownRequest([this]() { pmic_->PowerOff(); });
        power_save_timer_->SetEnabled(true);
    }

    void InitializeI2c() {
        // Initialize I2C peripheral
        i2c_master_bus_config_t i2c_bus_cfg = {
            .i2c_port = (i2c_port_t)1,
            .sda_io_num = AUDIO_CODEC_I2C_SDA_PIN,
            .scl_io_num = AUDIO_CODEC_I2C_SCL_PIN,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .intr_priority = 0,
            .trans_queue_depth = 0,
            .flags =
                {
                    .enable_internal_pullup = 1,
                },
        };
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_cfg, &i2c_bus_));
    }

    void I2cDetect() {
        uint8_t address;
        printf("     0  1  2  3  4  5  6  7  8  9  a  b  c  d  e  f\r\n");
        for (int i = 0; i < 128; i += 16) {
            printf("%02x: ", i);
            for (int j = 0; j < 16; j++) {
                fflush(stdout);
                address = i + j;
                esp_err_t ret = i2c_master_probe(i2c_bus_, address, pdMS_TO_TICKS(200));
                if (ret == ESP_OK) {
                    printf("%02x ", address);
                } else if (ret == ESP_ERR_TIMEOUT) {
                    printf("UU ");
                } else {
                    printf("-- ");
                }
            }
            printf("\r\n");
        }
    }

    void InitializeAxp2101() {
        ESP_LOGI(TAG, "Init AXP2101");
        pmic_ = new Pmic(i2c_bus_, 0x34);
    }

    void InitializeAw9523() {
        ESP_LOGI(TAG, "Init AW9523");
        aw9523_ = new Aw9523(i2c_bus_, 0x58);
        vTaskDelay(pdMS_TO_TICKS(50));
    }

    void InitializeTouchGuard() {
        static_assert(kCoreS3IdleExternalChannelGraceMs == kAmbientDefaultIdleExternalChannelGraceMs,
                      "CoreS3 default idle external channel grace must match AmbientListenPolicy");
        static_assert(kCoreS3PttIdleExternalChannelGraceMs == kAmbientPttIdleExternalChannelGraceMs,
                      "CoreS3 PTT idle external channel grace must match AmbientListenPolicy");

#if CONFIG_CORES3_TOUCH_CHAT_DISABLED
        constexpr TouchChatMode kCompileDefaultMode = TouchChatMode::kDisabled;
#elif CONFIG_CORES3_TOUCH_CHAT_LONG_PRESS
        constexpr TouchChatMode kCompileDefaultMode = TouchChatMode::kLongPress;
#elif CONFIG_CORES3_TOUCH_CHAT_SHORT_TAP
        constexpr TouchChatMode kCompileDefaultMode = TouchChatMode::kShortTap;
#elif CONFIG_CORES3_TOUCH_CHAT_PUSH_TO_TALK
        constexpr TouchChatMode kCompileDefaultMode = TouchChatMode::kPushToTalk;
#else
        constexpr TouchChatMode kCompileDefaultMode = TouchChatMode::kMusicInterruptOnly;
#endif

#ifdef CONFIG_CORES3_TOUCH_LONG_PRESS_MS
        constexpr int32_t kCompileDefaultLongPressMs =
            ClampCoreS3LongPressMs(CONFIG_CORES3_TOUCH_LONG_PRESS_MS);
#else
        constexpr int32_t kCompileDefaultLongPressMs = kCoreS3DefaultLongPressMs;
#endif

#if CONFIG_CORES3_DEFAULT_AMBIENT_WAKE
        constexpr bool kDefaultAmbientWakeEnabled = true;
#else
        constexpr bool kDefaultAmbientWakeEnabled = false;
#endif

        std::string saved_mode;
        CoreS3PersistedTouchConfig persisted;
        {
            Settings settings("cores3_touch", false);
            persisted.saved_version = settings.GetInt(kCoreS3TouchConfigVersionKey, 0);
            saved_mode = settings.GetString("touch_mode", "");
            persisted.saved_mode = saved_mode;
            persisted.saved_long_press_ms = settings.GetInt("long_press_ms", 0);
            persisted.saved_edge_margin_x = settings.GetInt("edge_margin_x", -1);
            persisted.saved_edge_margin_y = settings.GetInt("edge_margin_y", -1);
        }

        const auto resolved = ResolveCoreS3TouchConfig(
            persisted, kCompileDefaultMode, kCompileDefaultLongPressMs, kDefaultAmbientWakeEnabled);

        if (resolved.migrated) {
            {
                Settings settings("cores3_touch", true);
                settings.SetString("touch_mode", TouchChatModeToString(resolved.mode));
                settings.SetInt("long_press_ms", resolved.long_press_ms);
                settings.SetInt("edge_margin_x", resolved.edge_margin_x);
                settings.SetInt("edge_margin_y", resolved.edge_margin_y);
                settings.SetInt(kCoreS3TouchConfigVersionKey, resolved.config_version);
            }
            ESP_LOGI(TAG,
                     "Migrated cores3_touch NVS config (ver %ld -> %ld): legacy_mode=%s "
                     "legacy_margin=%ldx%ld -> mode=%s, long_press_ms=%ld, edge_margin=%ldx%ld",
                     static_cast<long>(persisted.saved_version),
                     static_cast<long>(resolved.config_version),
                     saved_mode.empty() ? "<unset>" : saved_mode.c_str(),
                     static_cast<long>(persisted.saved_edge_margin_x),
                     static_cast<long>(persisted.saved_edge_margin_y),
                     TouchChatModeToString(resolved.mode),
                     static_cast<long>(resolved.long_press_ms),
                     static_cast<long>(resolved.edge_margin_x),
                     static_cast<long>(resolved.edge_margin_y));

            if (resolved.should_sync_default_ambient_wake) {
                Settings audio_settings("audio", true);
                const std::string prev_ambient = audio_settings.GetString("ambient_mode", "");
                if (prev_ambient != "ambient_wake") {
                    audio_settings.SetString("ambient_mode", "ambient_wake");
                    ESP_LOGI(TAG,
                             "Synced audio/ambient_mode NVS (%s -> ambient_wake) during "
                             "touch_cfg_ver=%ld migration",
                             prev_ambient.empty() ? "<unset>" : prev_ambient.c_str(),
                             static_cast<long>(resolved.config_version));
                } else {
                    ESP_LOGI(TAG,
                             "Confirmed audio/ambient_mode NVS is ambient_wake during "
                             "touch_cfg_ver=%ld migration",
                             static_cast<long>(resolved.config_version));
                }
            }
        }

        touch_guard_.SetMode(resolved.mode);
        touch_guard_.SetLongPressMs(resolved.long_press_ms);
        touch_guard_.SetEdgeMarginX(resolved.edge_margin_x);
        touch_guard_.SetEdgeMarginY(resolved.edge_margin_y);
        Application::GetInstance().SetIdleExternalChannelGraceMs(
            ResolveCoreS3IdleExternalChannelGraceMs(touch_guard_.GetMode()));
        ESP_LOGI(TAG,
                 "Touchpad guard initialized: mode=%s, cfg_ver=%ld, long_press_ms=%ld, "
                 "edge_margin=%ldx%ld, idle_ext_grace_ms=%lld",
                 TouchChatModeToString(touch_guard_.GetMode()),
                 static_cast<long>(resolved.config_version),
                 static_cast<long>(touch_guard_.GetLongPressMs()),
                 static_cast<long>(touch_guard_.GetEdgeMarginX()),
                 static_cast<long>(touch_guard_.GetEdgeMarginY()),
                 static_cast<long long>(
                     ResolveCoreS3IdleExternalChannelGraceMs(touch_guard_.GetMode())));
    }

    void InitializeAmbientMode() {
#if CONFIG_CORES3_DEFAULT_AMBIENT_WAKE
        constexpr const char* kDefaultAmbientMode = "ambient_wake";
#else
        constexpr const char* kDefaultAmbientMode = "off";
#endif
        Settings settings("audio", false);
        const std::string saved_mode = settings.GetString("ambient_mode", "");
        const bool has_persisted_mode = !saved_mode.empty();
        auto parsed = ParseAmbientMode(has_persisted_mode ? saved_mode : kDefaultAmbientMode);
        if (!parsed.has_value()) {
            parsed = ParseAmbientMode(kDefaultAmbientMode);
        }
        if (parsed.has_value() && *parsed != AmbientMode::kOff) {
            Application::GetInstance().SetAmbientMode(*parsed, 0);
            ESP_LOGI(TAG, "Initialized ambient mode (%s): %s",
                     has_persisted_mode ? "NVS" : "default", AmbientModeToString(*parsed));
        } else if (has_persisted_mode) {
            ESP_LOGI(TAG, "Respecting persisted ambient mode from NVS: off");
        }
    }

    static cJSON* BuildAmbientStatusJson(const AmbientStatus& status) {
        cJSON* response = cJSON_CreateObject();
        if (response == nullptr) {
            return nullptr;
        }
        cJSON_AddStringToObject(response, "mode", AmbientModeToString(status.mode));
        cJSON_AddBoolToObject(response, "active", status.active);
        cJSON_AddNumberToObject(response, "remaining_minutes", status.remaining_minutes);
        cJSON_AddBoolToObject(response, "monitoring_now", status.monitoring_now);
        return response;
    }

    cJSON* BuildTouchpadStatusJson() const {
        cJSON* response = cJSON_CreateObject();
        if (response == nullptr) {
            return nullptr;
        }
        cJSON_AddStringToObject(response, "mode", TouchChatModeToString(touch_guard_.GetMode()));
        cJSON_AddNumberToObject(response, "long_press_ms", touch_guard_.GetLongPressMs());
        cJSON_AddNumberToObject(response, "edge_margin_x", touch_guard_.GetEdgeMarginX());
        cJSON_AddNumberToObject(response, "edge_margin_y", touch_guard_.GetEdgeMarginY());
        cJSON_AddNumberToObject(response, "press_debounce_ms",
                                CoreS3TouchGuard::GetPttPressDebounceMs());
        cJSON_AddNumberToObject(response, "min_commit_ms", CoreS3TouchGuard::GetPttMinCommitMs());
        cJSON_AddNumberToObject(response, "max_hold_ms", CoreS3TouchGuard::GetPttMaxHoldMs());
        cJSON_AddNumberToObject(response, "screen_width", touch_guard_.GetScreenWidth());
        cJSON_AddNumberToObject(response, "screen_height", touch_guard_.GetScreenHeight());
        cJSON_AddNumberToObject(response, "config_version", kCoreS3TouchConfigVersion);
        cJSON_AddBoolToObject(response, "boot_wifi_config_tap", true);
        return response;
    }

    void InitializeTools() {
        auto& mcp_server = McpServer::GetInstance();

        mcp_server.AddTool(
            "self.touchpad.get_mode",
            "Get the current CoreS3 touchscreen chat trigger mode (`music_interrupt_only`, "
            "`push_to_talk`, `long_press`, `disabled`, or `short_tap`), long-press threshold, "
            "center-zone edge margins, and PTT timing parameters.",
            PropertyList(), [this](const PropertyList&) -> ToolResult {
                cJSON* response = BuildTouchpadStatusJson();
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate touchpad status");
                }
                return ReturnValue(response);
            });

        mcp_server.AddTool(
            "self.touchpad.set_mode",
            "Set the CoreS3 touchscreen chat trigger mode to prevent accidental child touches.\n"
            "Valid `mode` values: `music_interrupt_only` (center-zone 4-layer edge/palm guard "
            "interrupts Bilibili music playback only; never interrupts speech or ambient "
            "listening), `push_to_talk` (center-zone hold to speak with 4-layer edge and palm "
            "guard), `long_press` (continuous single-finger hold), `disabled` (voice wake only), "
            "or `short_tap` (legacy tap). Optional `edge_margin_x` (0-120 px, default 20) and "
            "`edge_margin_y` (0-90 px, default 18) tune the center-zone edge dead-zone (default "
            "280x204 px / 74.4% usable area). Boot-time short tap for Wi-Fi provisioning is always "
            "preserved. Only call when an adult explicitly requests changing touch mode.",
            PropertyList({Property("mode", kPropertyTypeString),
                          Property("long_press_ms", kPropertyTypeInteger, 0, 0,
                                   kCoreS3MaxLongPressMs),
                          Property("edge_margin_x", kPropertyTypeInteger, kCoreS3DefaultEdgeMarginX,
                                   kCoreS3MinEdgeMarginX, kCoreS3MaxEdgeMarginX),
                          Property("edge_margin_y", kPropertyTypeInteger, kCoreS3DefaultEdgeMarginY,
                                   kCoreS3MinEdgeMarginY, kCoreS3MaxEdgeMarginY)}),
            [this](const PropertyList& properties) -> ToolResult {
                const auto& mode_str = properties["mode"].value<std::string>();
                auto parsed_mode = ParseTouchChatMode(mode_str);
                if (!parsed_mode.has_value()) {
                    return std::unexpected(
                        "Invalid touchpad mode: expected `music_interrupt_only`, `push_to_talk`, "
                        "`long_press`, `disabled`, or `short_tap`");
                }
                int long_press_ms = properties["long_press_ms"].value<int>();
                if (long_press_ms != 0 && (long_press_ms < kCoreS3MinLongPressMs ||
                                           long_press_ms > kCoreS3MaxLongPressMs)) {
                    return std::unexpected(
                        "long_press_ms must be 0 (unchanged) or between 500 and 5000");
                }
                const auto& margin_x_prop = properties["edge_margin_x"];
                const auto& margin_y_prop = properties["edge_margin_y"];
                const int edge_margin_x = margin_x_prop.value<int>();
                const int edge_margin_y = margin_y_prop.value<int>();
                if (margin_x_prop.is_explicitly_set() && !IsValidCoreS3EdgeMarginX(edge_margin_x)) {
                    return std::unexpected("edge_margin_x must be between 0 and 120");
                }
                if (margin_y_prop.is_explicitly_set() && !IsValidCoreS3EdgeMarginY(edge_margin_y)) {
                    return std::unexpected("edge_margin_y must be between 0 and 90");
                }

                touch_guard_.SetMode(*parsed_mode);
                if (long_press_ms >= kCoreS3MinLongPressMs) {
                    touch_guard_.SetLongPressMs(long_press_ms);
                }
                if (margin_x_prop.is_explicitly_set()) {
                    touch_guard_.SetEdgeMarginX(edge_margin_x);
                }
                if (margin_y_prop.is_explicitly_set()) {
                    touch_guard_.SetEdgeMarginY(edge_margin_y);
                }

                {
                    Settings settings("cores3_touch", true);
                    settings.SetString("touch_mode", TouchChatModeToString(*parsed_mode));
                    settings.SetInt("long_press_ms", touch_guard_.GetLongPressMs());
                    settings.SetInt("edge_margin_x", touch_guard_.GetEdgeMarginX());
                    settings.SetInt("edge_margin_y", touch_guard_.GetEdgeMarginY());
                    settings.SetInt(kCoreS3TouchConfigVersionKey, kCoreS3TouchConfigVersion);
                }
                Application::GetInstance().SetIdleExternalChannelGraceMs(
                    ResolveCoreS3IdleExternalChannelGraceMs(*parsed_mode));
                ESP_LOGI(TAG,
                         "Touchpad mode updated via MCP: mode=%s, cfg_ver=%ld, long_press_ms=%ld, "
                         "edge_margin=%ldx%ld, idle_ext_grace_ms=%lld",
                         TouchChatModeToString(*parsed_mode),
                         static_cast<long>(kCoreS3TouchConfigVersion),
                         static_cast<long>(touch_guard_.GetLongPressMs()),
                         static_cast<long>(touch_guard_.GetEdgeMarginX()),
                         static_cast<long>(touch_guard_.GetEdgeMarginY()),
                         static_cast<long long>(
                             ResolveCoreS3IdleExternalChannelGraceMs(*parsed_mode)));

                cJSON* response = BuildTouchpadStatusJson();
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate touchpad status");
                }
                return ReturnValue(response);
            });

        mcp_server.AddTool("self.audio_input.get_gain",
                           "Get the current CoreS3 ES7210 microphone input gain in dB (0-37).",
                           PropertyList(), [this](const PropertyList&) -> ToolResult {
                               cJSON* response = cJSON_CreateObject();
                               if (response == nullptr) {
                                   return std::unexpected("Failed to allocate mic gain status");
                               }
                               cJSON_AddNumberToObject(
                                   response, "gain_db",
                                   static_cast<int>(std::lround(GetAudioCodec()->input_gain())));
                               cJSON_AddNumberToObject(response, "min_db", 0);
                               cJSON_AddNumberToObject(response, "max_db", 37);
                               return ReturnValue(response);
                           });

        mcp_server.AddTool(
            "self.audio_input.set_gain",
            "Set the CoreS3 ES7210 microphone input gain in dB (0-37; hardware steps above 30 dB "
            "are 34.5 dB at 34-35, 36 dB at 36, and 37.5 dB at 37). Only adjust when an adult "
            "explicitly asks to tune microphone sensitivity.",
            PropertyList({Property("gain_db", kPropertyTypeInteger, 0, 37)}),
            [this](const PropertyList& properties) -> ToolResult {
                int gain_db = properties["gain_db"].value<int>();
                GetAudioCodec()->SetInputGain(static_cast<float>(gain_db));
                Settings settings("audio", true);
                settings.SetInt("input_gain_db", gain_db);
                cJSON* response = cJSON_CreateObject();
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate mic gain status");
                }
                cJSON_AddNumberToObject(response, "gain_db", gain_db);
                return ReturnValue(response);
            });

        mcp_server.AddTool(
            "self.audio_input.set_aec_delay",
            "Set the CoreS3 software AEC playback reference startup delay in ms (0-80, persisted "
            "in NVS, applied immediately). Default is 0 ms (strictly causal). Only adjust when "
            "tuning echo cancellation based on est_lag_ms.",
            PropertyList({Property("delay_ms", kPropertyTypeInteger, 0, 80)}),
            [this](const PropertyList& properties) -> ToolResult {
                int delay_ms = properties["delay_ms"].value<int>();
                auto* codec = GetCoreS3AudioCodec();
                codec->SetSoftwareAecDelayMs(delay_ms);
                Settings settings("audio", true);
                settings.SetInt("aec_delay_ms", delay_ms);
                cJSON* response = cJSON_CreateObject();
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate AEC delay status");
                }
                cJSON_AddNumberToObject(response, "startup_delay_ms",
                                        codec->GetSoftwareAecDelayMs());
                cJSON_AddBoolToObject(response, "persisted", true);
                return ReturnValue(response);
            });

        mcp_server.AddTool(
            "self.audio_input.set_wake_threshold",
            "Set optional WakeNet9 wake-word threshold override in percent (40-90; 0 restores "
            "automatic dual-threshold mode: calibrated idle default + 52% playback barge-in). "
            "Persisted in NVS and applied live.",
            PropertyList({Property("threshold_percent", kPropertyTypeInteger, 0, 90)}),
            [this](const PropertyList& properties) -> ToolResult {
                int pct = properties["threshold_percent"].value<int>();
                if (pct != 0 && (pct < 40 || pct > 90)) {
                    return std::unexpected(
                        "threshold_percent must be 0 (auto) or between 40 and 90");
                }
                WakeThresholdPolicy::SetGlobalOverride(pct == 0 ? 0.0f : pct / 100.0f);
                Settings settings("audio", true);
                settings.SetInt("wake_thr_pct", pct);
                cJSON* response = cJSON_CreateObject();
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate wake threshold status");
                }
                cJSON_AddNumberToObject(response, "threshold_percent", pct);
                cJSON_AddBoolToObject(response, "auto_dual_threshold", pct == 0);
                cJSON_AddBoolToObject(response, "persisted", true);
                return ReturnValue(response);
            });

        mcp_server.AddTool("self.audio_input.get_ambient_mode",
                           "Get the CoreS3 unawakened local-VAD ambient listening mode "
                           "(`off`, `capture_only`, or `ambient_wake`), active state, and "
                           "remaining auto-off minutes (0 means off or continuous).",
                           PropertyList(), [](const PropertyList&) -> ToolResult {
                               const auto status = Application::GetInstance().GetAmbientStatus();
                               cJSON* response = BuildAmbientStatusJson(status);
                               if (response == nullptr) {
                                   return std::unexpected("Failed to allocate ambient mode status");
                               }
                               return ReturnValue(response);
                           });

        mcp_server.AddTool(
            "self.audio_input.set_ambient_mode",
            "Set the CoreS3 unawakened local-VAD ambient listening mode (`off`, `capture_only`, "
            "or `ambient_wake`) with optional auto-off `duration_minutes` (0-480; 0 = continuous, "
            "`capture_only` defaults to 60 minutes). Timed sessions are never permanently "
            "persisted across reboots. Only adjust when an adult explicitly asks.",
            PropertyList({Property("mode", kPropertyTypeString),
                          Property("duration_minutes", kPropertyTypeInteger, 0, 0,
                                   kAmbientMaxDurationMinutes)}),
            [](const PropertyList& properties) -> ToolResult {
                const auto& mode_str = properties["mode"].value<std::string>();
                auto parsed_mode = ParseAmbientMode(mode_str);
                if (!parsed_mode.has_value()) {
                    return std::unexpected(
                        "Invalid ambient mode: expected `off`, `capture_only`, or `ambient_wake`");
                }
                const auto& duration_prop = properties["duration_minutes"];
                const int raw_duration = duration_prop.value<int>();
                if (!IsValidAmbientDurationMinutes(raw_duration)) {
                    return std::unexpected("duration_minutes must be between 0 and 480");
                }
                const int effective_duration = ResolveAmbientDurationMinutes(
                    *parsed_mode, raw_duration, duration_prop.is_explicitly_set());

                const auto status =
                    Application::GetInstance().SetAmbientMode(*parsed_mode, effective_duration);
                const bool persist =
                    ShouldPersistAmbientModeToNvs(*parsed_mode, effective_duration);
                {
                    Settings settings("audio", true);
                    settings.SetString("ambient_mode",
                                       persist ? AmbientModeToString(*parsed_mode) : "off");
                }

                cJSON* response = BuildAmbientStatusJson(status);
                if (response == nullptr) {
                    return std::unexpected("Failed to allocate ambient mode status");
                }
                cJSON_AddBoolToObject(response, "persisted", persist);
                return ReturnValue(response);
            });
    }

    void PollTouchpad() {
        ft6336_->UpdateTouchPoint();
        const auto& touch_point = ft6336_->GetTouchPoint();
        auto& app = Application::GetInstance();
        const int64_t now_ms = esp_timer_get_time() / 1000;
        const bool is_starting = app.GetDeviceState() == kDeviceStateStarting;
        const bool is_music_playing = app.IsBilibiliPlaying();

        switch (touch_guard_.Update(touch_point.num, touch_point.x, touch_point.y, now_ms,
                                    is_starting, is_music_playing)) {
            case TouchAction::kEnterWifiConfig:
                ESP_LOGI(TAG, "Boot short tap detected, entering Wi-Fi config mode");
                EnterWifiConfigMode();
                break;
            case TouchAction::kToggleChat:
                ESP_LOGI(TAG, "Touchpad chat toggle triggered (mode=%s)",
                         TouchChatModeToString(touch_guard_.GetMode()));
                app.ToggleChatState();
                break;
            case TouchAction::kInterruptMusic:
                ESP_LOGI(TAG, "Touchpad music interrupt triggered at (%d, %d)", touch_point.x,
                         touch_point.y);
                app.InterruptMusicPlayback();
                break;
            case TouchAction::kNotifyLongPressHint: {
                const int32_t ms = touch_guard_.GetLongPressMs();
                const int tenths = (ms + 50) / 100;
                char hint[48];
                if (tenths % 10 == 0) {
                    std::snprintf(hint, sizeof(hint), "长按%d秒控制对话", tenths / 10);
                } else {
                    std::snprintf(hint, sizeof(hint), "长按%d.%d秒控制对话", tenths / 10,
                                  tenths % 10);
                }
                std::string hint_str(hint);
                app.Schedule([this, hint_str = std::move(hint_str)]() {
                    if (auto* display = GetDisplay()) {
                        display->ShowNotification(hint_str.c_str(), 1500);
                    }
                });
                break;
            }
            case TouchAction::kPttStart:
                ESP_LOGI(TAG, "Touchpad PTT started at (%d, %d)", touch_point.x, touch_point.y);
                app.StartListening();
                break;
            case TouchAction::kPttCommit:
                ESP_LOGI(TAG, "Touchpad PTT committed");
                app.StopListening();
                break;
            case TouchAction::kPttCancel:
                ESP_LOGI(TAG, "Touchpad PTT cancelled (short hold < %ld ms)",
                         static_cast<long>(CoreS3TouchGuard::GetPttMinCommitMs()));
                app.CancelListening();
                if (touch_guard_.ShouldNotifyPttHint(now_ms)) {
                    // Defer one extra main-loop pass so MAIN_EVENT_STATE_CHANGED
                    // (Listening -> Idle -> SetStatus) settles before showing the
                    // hint banner and does not immediately hide it.
                    app.Schedule([this]() {
                        Application::GetInstance().Schedule([this]() {
                            if (auto* display = GetDisplay();
                                display != nullptr &&
                                Application::GetInstance().GetDeviceState() == kDeviceStateIdle) {
                                display->ShowNotification("按住中心说话，松开发送", 1500);
                            }
                        });
                    });
                }
                break;
            case TouchAction::kNone:
                break;
        }
    }

    void InitializeFt6336TouchPad() {
        ESP_LOGI(TAG, "Init FT6336");
        ft6336_ = new Ft6336(i2c_bus_, 0x38);

        // 创建定时器，20ms 间隔
        esp_timer_create_args_t timer_args = {
            .callback =
                [](void* arg) {
                    M5StackCoreS3Board* board = (M5StackCoreS3Board*)arg;
                    board->PollTouchpad();
                },
            .arg = this,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "touchpad_timer",
            .skip_unhandled_events = true,
        };

        ESP_ERROR_CHECK(esp_timer_create(&timer_args, &touchpad_timer_));
        ESP_ERROR_CHECK(esp_timer_start_periodic(touchpad_timer_, 20 * 1000));
    }

    void InitializeSpi() {
        spi_bus_config_t buscfg = {};
        buscfg.mosi_io_num = GPIO_NUM_37;
        buscfg.miso_io_num = GPIO_NUM_NC;
        buscfg.sclk_io_num = GPIO_NUM_36;
        buscfg.quadwp_io_num = GPIO_NUM_NC;
        buscfg.quadhd_io_num = GPIO_NUM_NC;
        buscfg.max_transfer_sz = DISPLAY_WIDTH * DISPLAY_HEIGHT * sizeof(uint16_t);
        ESP_ERROR_CHECK(spi_bus_initialize(SPI3_HOST, &buscfg, SPI_DMA_CH_AUTO));
    }

    void InitializeIli9342Display() {
        ESP_LOGI(TAG, "Init IlI9342");

        esp_lcd_panel_io_handle_t panel_io = nullptr;
        esp_lcd_panel_handle_t panel = nullptr;

        ESP_LOGD(TAG, "Install panel IO");
        esp_lcd_panel_io_spi_config_t io_config = {};
        io_config.cs_gpio_num = GPIO_NUM_3;
        io_config.dc_gpio_num = GPIO_NUM_35;
        io_config.spi_mode = 2;
        io_config.pclk_hz = 40 * 1000 * 1000;
        io_config.trans_queue_depth = 10;
        io_config.lcd_cmd_bits = 8;
        io_config.lcd_param_bits = 8;
        ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi(SPI3_HOST, &io_config, &panel_io));

        ESP_LOGD(TAG, "Install LCD driver");
        esp_lcd_panel_dev_config_t panel_config = {};
        panel_config.reset_gpio_num = GPIO_NUM_NC;
        panel_config.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_BGR;
        panel_config.bits_per_pixel = 16;
        ESP_ERROR_CHECK(esp_lcd_new_panel_ili9341(panel_io, &panel_config, &panel));

        esp_lcd_panel_reset(panel);
        aw9523_->ResetIli9342();

        esp_lcd_panel_init(panel);
        esp_lcd_panel_invert_color(panel, true);
        esp_lcd_panel_swap_xy(panel, DISPLAY_SWAP_XY);
        esp_lcd_panel_mirror(panel, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y);

        display_ = new SpiLcdDisplay(panel_io, panel, DISPLAY_WIDTH, DISPLAY_HEIGHT,
                                     DISPLAY_OFFSET_X, DISPLAY_OFFSET_Y, DISPLAY_MIRROR_X,
                                     DISPLAY_MIRROR_Y, DISPLAY_SWAP_XY);
    }

    void InitializeCamera() {
        static esp_cam_ctlr_dvp_pin_config_t dvp_pin_config = {
            .data_width = CAM_CTLR_DATA_WIDTH_8,
            .data_io =
                {
                    [0] = CAMERA_PIN_D0,
                    [1] = CAMERA_PIN_D1,
                    [2] = CAMERA_PIN_D2,
                    [3] = CAMERA_PIN_D3,
                    [4] = CAMERA_PIN_D4,
                    [5] = CAMERA_PIN_D5,
                    [6] = CAMERA_PIN_D6,
                    [7] = CAMERA_PIN_D7,
                },
            .vsync_io = CAMERA_PIN_VSYNC,
            .de_io = CAMERA_PIN_HREF,
            .pclk_io = CAMERA_PIN_PCLK,
            .xclk_io = CAMERA_PIN_XCLK,
        };

        esp_video_init_sccb_config_t sccb_config = {
            .init_sccb = false,
            .i2c_handle = i2c_bus_,
            .freq = 100000,
        };

        esp_video_init_dvp_config_t dvp_config = {
            .sccb_config = sccb_config,
            .reset_pin = CAMERA_PIN_RESET,
            .pwdn_pin = CAMERA_PIN_PWDN,
            .dvp_pin = dvp_pin_config,
            .xclk_freq = XCLK_FREQ_HZ,
        };

        esp_video_init_config_t video_config = {
            .dvp = &dvp_config,
        };

        camera_ = new EspVideo(video_config);
    }

public:
    M5StackCoreS3Board() {
        InitializePowerSaveTimer();
        InitializeI2c();
        InitializeAxp2101();
        InitializeAw9523();
        I2cDetect();
        InitializeSpi();
        InitializeIli9342Display();
        InitializeCamera();
        InitializeTouchGuard();
        InitializeAmbientMode();
        InitializeFt6336TouchPad();
        InitializeTools();
        GetBacklight()->RestoreBrightness();
    }

    CoreS3AudioCodec* GetCoreS3AudioCodec() {
        static CoreS3AudioCodec audio_codec(
            i2c_bus_, AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE, AUDIO_I2S_GPIO_MCLK,
            AUDIO_I2S_GPIO_BCLK, AUDIO_I2S_GPIO_WS, AUDIO_I2S_GPIO_DOUT, AUDIO_I2S_GPIO_DIN,
            AUDIO_CODEC_AW88298_ADDR, AUDIO_CODEC_ES7210_ADDR, AUDIO_INPUT_REFERENCE);
        return &audio_codec;
    }

    virtual AudioCodec* GetAudioCodec() override { return GetCoreS3AudioCodec(); }

    virtual Display* GetDisplay() override { return display_; }

    virtual Camera* GetCamera() override { return camera_; }

    virtual bool GetBatteryLevel(int& level, bool& charging, bool& discharging) override {
        static bool last_discharging = false;
        charging = pmic_->IsCharging();
        discharging = pmic_->IsDischarging();
        if (discharging != last_discharging) {
            power_save_timer_->SetEnabled(discharging);
            last_discharging = discharging;
        }

        level = pmic_->GetBatteryLevel();
        return true;
    }

    virtual void SetPowerSaveLevel(PowerSaveLevel level) override {
        if (level != PowerSaveLevel::LOW_POWER) {
            power_save_timer_->WakeUp();
        }
        WifiBoard::SetPowerSaveLevel(level);
    }

    virtual Backlight* GetBacklight() override {
        static CustomBacklight backlight(pmic_);
        return &backlight;
    }
};

DECLARE_BOARD(M5StackCoreS3Board);
