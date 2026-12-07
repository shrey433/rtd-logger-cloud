#pragma once
#include <stddef.h>
#include <stdint.h>

// One firmware image serves every logger. Name, probe layout, server addresses and certificate are stored on
// the board (see Identity.h). FW_BUILD decides updates: a release is installed only if its number is higher.
#define FW_VERSION "0.2.2"
#ifndef FW_BUILD
#define FW_BUILD 7
#endif

// ---- Wiring (spec section 05) -------------------------------------------------------------
constexpr int PIN_SCK  = 12;  // FSPI IOMUX pins
constexpr int PIN_MOSI = 11;
constexpr int PIN_MISO = 13;
constexpr int PIN_SDA  = 8;   // DS3231
constexpr int PIN_SCL  = 9;
constexpr int PIN_CS[8] = {4, 5, 6, 7, 15, 16, 17, 18};  // CS1..CS8 -> channels 1..8

// ---- RTDs ---------------------------------------------------------------------------------
// Which channels are PT1000, and which probes are 2-wire, is part of each logger's stored identity. R_REF must
// be the value actually fitted on each module: Adafruit-style boards use 430 ohm (PT100) and 4300 ohm (PT1000).
// The spec's bare-IC design uses 4020 ohm for PT1000, so change this if you move to a custom board.
// For a 2-wire probe tie the module's F+ to RTD+ and F- to RTD-; measured as 3-wire it reads far too high.
constexpr float R_NOMINAL_PT100  = 100.0f;
constexpr float R_NOMINAL_PT1000 = 1000.0f;
constexpr float R_REF_PT100      = 430.0f;
constexpr float R_REF_PT1000     = 4300.0f;
constexpr int   MAINS_HZ         = 50;  // 50 or 60: sets the MAX31865 notch filter

// ---- MQTT (AWS IoT Core) --------------------------------------------------------------------
// The client id and topic come from the logger's name, which must match its IoT thing name: the policy only
// lets a device connect as itself and publish to rtd/<its name>/telemetry.
constexpr int MQTT_PORT = 8883;

// ---- Timing -------------------------------------------------------------------------------
constexpr uint32_t SAMPLE_INTERVAL_MS = 10UL * 1000UL;
constexpr uint32_t NTP_RESYNC_MS      = 24UL * 60UL * 60UL * 1000UL;
constexpr uint32_t MQTT_ACK_TIMEOUT_MS = 4000;  // how long a publish waits for the broker's PUBACK
constexpr uint32_t WIFI_RETRY_MS      = 30UL * 1000UL;
constexpr uint32_t WIFI_FALLBACK_MS   = 10UL * 60UL * 1000UL;  // saved network unreachable this long: reopen the setup network
constexpr int      PIN_WIFI_RESET     = 0;                     // BOOT button; hold it to erase the saved Wi-Fi
constexpr uint32_t WIFI_RESET_HOLD_MS = 5000;
// Password of the "RTD-Logger-XXXX" setup network. A WPA2 password must be at least 8 characters, so "Logger" alone
// is not accepted by the radio. Anyone who knows it can change this device's Wi-Fi, so treat it like a key.
#define WIFI_SETUP_PASSWORD "Logger01"
constexpr const char* NTP_SERVER_1 = "pool.ntp.org";
constexpr const char* NTP_SERVER_2 = "time.google.com";
constexpr uint32_t MIN_VALID_EPOCH = 1704067200UL;  // 2024-01-01; anything older means "clock not set"

// ---- Over-the-air updates ---------------------------------------------------------------------
constexpr uint32_t OTA_FIRST_CHECK_MS    = 30UL * 1000UL;                // after Wi-Fi and the clock are ready
constexpr uint32_t OTA_CHECK_INTERVAL_MS = 6UL * 60UL * 60UL * 1000UL;
#ifndef OTA_TRIAL_MS
#define OTA_TRIAL_MS (10UL * 60UL * 1000UL)  // a new version must get a reading accepted within this time
#endif

// ---- Offline backlog ----------------------------------------------------------------------
// 40 bytes per row, so 40000 rows is 1.6 MB of the 2 MB PSRAM: roughly 111 hours at 10 s.
// Without PSRAM (some dev boards) it falls back to a small internal-RAM queue.
constexpr size_t QUEUE_CAPACITY_PSRAM    = 40000;
constexpr size_t QUEUE_CAPACITY_INTERNAL = 1500;

// Every row that could not be uploaded is also written to flash, so a power cut does not lose it.
// Rows live in segment files on the 2 MB "spiffs" partition (LittleFS), which holds up to
// 36000 rows (1.4 MB, about 100 hours). Beyond that the oldest segment is deleted.
constexpr uint32_t FLASH_SEG_ROWS = 400;  // rows per file, about 67 minutes
constexpr size_t   FLASH_MAX_SEGS = 90;
