#include "Ota.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <WiFi.h>
#include <esp_crt_bundle.h>
#include <esp_http_client.h>
#include <esp_ota_ops.h>
#include <mbedtls/base64.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>

#include "Identity.h"
#include "TimeSync.h"
#include "config.h"
#include "ota_pubkey.h"

// The Arduino core would otherwise declare every new image good as soon as it starts, which defeats rollback.
extern "C" bool verifyRollbackLater() { return true; }

namespace {
constexpr size_t kChunk = 4096;

bool onTrial = false;  // running a freshly installed image that has not proven itself yet
uint32_t badBuild = 0;  // a build that was installed and rolled back: not installed again
volatile bool checking = false;
volatile bool restartWanted = false;
uint32_t nextCheckMs = 0;
bool scheduled = false;

struct Release {
  uint32_t build;
  String version, hardware, sha256, path, signature;
  uint32_t size;
};

esp_http_client_handle_t openUrl(const String& url, int* status, int64_t* length) {
  esp_http_client_config_t cfg = {};
  cfg.url = url.c_str();
  cfg.crt_bundle_attach = esp_crt_bundle_attach;  // verifies the server against the public root certificates
  cfg.timeout_ms = 15000;
  cfg.buffer_size = 2048;
  esp_http_client_handle_t h = esp_http_client_init(&cfg);
  if (!h) return nullptr;
  if (esp_http_client_open(h, 0) != ESP_OK) {
    esp_http_client_cleanup(h);
    return nullptr;
  }
  *length = esp_http_client_fetch_headers(h);
  *status = esp_http_client_get_status_code(h);
  return h;
}

void closeUrl(esp_http_client_handle_t h) {
  esp_http_client_close(h);
  esp_http_client_cleanup(h);
}

// False when there is nothing to read: no release for this logger, or the server could not be reached.
bool fetchRelease(Release& r) {
  String url = String(Identity::otaUrl()) + "/" + Identity::deviceId() + "/manifest.json";
  int status = 0;
  int64_t length = 0;
  esp_http_client_handle_t h = openUrl(url, &status, &length);
  if (!h) {
    Serial.println("ota: update server not reachable");
    return false;
  }
  char body[1024];
  int n = status == 200 ? esp_http_client_read_response(h, body, sizeof(body) - 1) : 0;
  closeUrl(h);
  if (status == 404) {
    Serial.println("ota: no release assigned to this logger");
    return false;
  }
  if (status != 200 || n <= 0) {
    Serial.printf("ota: manifest request failed (HTTP %d)\n", status);
    return false;
  }
  body[n] = 0;
  JsonDocument doc;
  if (deserializeJson(doc, body)) {
    Serial.println("ota: manifest is not valid JSON");
    return false;
  }
  r.build = doc["build"] | 0u;
  r.size = doc["size"] | 0u;
  r.version = doc["version"] | "";
  r.hardware = doc["hardware"] | "";
  r.sha256 = doc["sha256"] | "";
  r.path = doc["path"] | "";
  r.signature = doc["signature"] | "";
  return r.build && r.size && r.sha256.length() == 64 && r.path.length() && r.signature.length();
}

// The signature covers everything that decides what gets installed; the file itself is covered by its hash.
bool signatureOk(const Release& r) {
  String message = "rtd-logger-ota\n" + String(r.build) + "\n" + r.version + "\n" + r.hardware + "\n" + String(r.size) +
                   "\n" + r.sha256 + "\n";
  uint8_t hash[32];
  mbedtls_sha256((const uint8_t*)message.c_str(), message.length(), hash, 0);
  uint8_t sig[128];
  size_t sigLen = 0;
  if (mbedtls_base64_decode(sig, sizeof(sig), &sigLen, (const uint8_t*)r.signature.c_str(), r.signature.length())) return false;
  mbedtls_pk_context pk;
  mbedtls_pk_init(&pk);
  bool ok = mbedtls_pk_parse_public_key(&pk, (const uint8_t*)OTA_PUBLIC_KEY, sizeof(OTA_PUBLIC_KEY)) == 0 &&
            mbedtls_pk_verify(&pk, MBEDTLS_MD_SHA256, hash, sizeof(hash), sig, sigLen) == 0;
  mbedtls_pk_free(&pk);
  return ok;
}

// Streams the image into the spare slot. The boot slot changes only after length and hash both match.
bool install(const Release& r) {
  const esp_partition_t* slot = esp_ota_get_next_update_partition(nullptr);
  if (!slot || r.size > slot->size) {
    Serial.println("ota: image does not fit the update slot");
    return false;
  }
  int status = 0;
  int64_t length = 0;
  esp_http_client_handle_t h = openUrl(String(Identity::otaUrl()) + "/" + r.path, &status, &length);
  if (!h || status != 200) {
    Serial.printf("ota: download failed to start (HTTP %d)\n", status);
    if (h) closeUrl(h);
    return false;
  }
  uint8_t* buf = (uint8_t*)malloc(kChunk);
  esp_ota_handle_t ota = 0;
  bool ok = buf && esp_ota_begin(slot, OTA_WITH_SEQUENTIAL_WRITES, &ota) == ESP_OK;
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  uint32_t got = 0, nextReport = r.size / 4;
  while (ok && got < r.size) {
    int n = esp_http_client_read(h, (char*)buf, kChunk);
    if (n <= 0) {
      Serial.printf("ota: download stopped at %lu of %lu bytes\n", (unsigned long)got, (unsigned long)r.size);
      ok = false;
      break;
    }
    if (got + n > r.size) {
      ok = false;
      break;
    }
    mbedtls_sha256_update(&sha, buf, n);
    ok = esp_ota_write(ota, buf, n) == ESP_OK;
    got += n;
    if (got >= nextReport) {
      Serial.printf("ota: downloaded %lu%%\n", (unsigned long)(got * 100ULL / r.size));
      nextReport += r.size / 4;
    }
    delay(1);  // let sampling and uploading run
  }
  closeUrl(h);
  free(buf);
  uint8_t hash[32];
  mbedtls_sha256_finish(&sha, hash);
  mbedtls_sha256_free(&sha);
  char hex[65];
  for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", hash[i]);
  if (ok && !r.sha256.equalsIgnoreCase(hex)) {
    Serial.println("ota: file hash does not match the signed release, discarding");
    ok = false;
  }
  if (!ok) {
    if (ota) esp_ota_abort(ota);
    return false;
  }
  if (esp_ota_end(ota) != ESP_OK || esp_ota_set_boot_partition(slot) != ESP_OK) {
    Serial.println("ota: the downloaded file is not a bootable image, discarding");
    return false;
  }
  return true;
}

void checkTask(void*) {
  Release r;
  if (fetchRelease(r)) {
    if (r.build <= FW_BUILD) {
      Serial.printf("ota: up to date (running build %d, offered %lu)\n", FW_BUILD, (unsigned long)r.build);
    } else if (r.build == badBuild) {
      Serial.printf("ota: build %lu was rolled back before, not installing it again\n", (unsigned long)r.build);
    } else if (r.hardware != HW_VARIANT) {
      Serial.printf("ota: release is for %s hardware, this board is %s\n", r.hardware.c_str(), HW_VARIANT);
    } else if (!signatureOk(r)) {
      Serial.println("ota: REJECTED, the release signature is not valid");
    } else {
      Serial.printf("ota: installing %s (build %lu, %lu bytes)\n", r.version.c_str(), (unsigned long)r.build,
                    (unsigned long)r.size);
      if (install(r)) {
        Preferences p;
        p.begin("ota", false);
        p.putUInt("try", r.build);
        p.end();
        Serial.println("ota: installed, restarting");
        restartWanted = true;
      }
    }
  }
  checking = false;
  vTaskDelete(nullptr);
}
}  // namespace

namespace Ota {

void begin() {
  esp_ota_img_states_t state;
  onTrial = esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK &&
            state == ESP_OTA_IMG_PENDING_VERIFY;
  Preferences p;
  p.begin("ota", false);
  uint32_t tried = p.getUInt("try", 0);
  badBuild = p.getUInt("bad", 0);
  if (tried && tried != FW_BUILD) {  // we installed it, but something older is running again
    badBuild = tried;
    p.putUInt("bad", tried);
    p.remove("try");
    Serial.printf("ota: build %lu failed its trial and was rolled back, running build %d\n", (unsigned long)tried, FW_BUILD);
  }
  p.end();
  if (onTrial) Serial.printf("ota: build %d is on trial until the cloud accepts a reading\n", FW_BUILD);
}

void confirm() {
  if (!onTrial) return;
  onTrial = false;
  esp_ota_mark_app_valid_cancel_rollback();
  Preferences p;
  p.begin("ota", false);
  p.remove("try");
  p.end();
  Serial.printf("ota: build %d confirmed and kept\n", FW_BUILD);
}

void poll() {
  uint32_t now = millis();
  if (onTrial) {
    if (now >= OTA_TRIAL_MS) {
      Serial.println("ota: no reading was accepted in time, going back to the previous version");
      Serial.flush();
      esp_ota_mark_app_invalid_rollback_and_reboot();
      onTrial = false;  // only reached if there is no previous version to go back to
    }
    return;  // never stack a second update on an unproven one
  }
  if (restartWanted) ESP.restart();
  if (checking || WiFi.status() != WL_CONNECTED || !TimeSync::valid()) return;
  if (!scheduled) {
    scheduled = true;
    nextCheckMs = now + OTA_FIRST_CHECK_MS;
  }
  if ((int32_t)(now - nextCheckMs) < 0) return;
  nextCheckMs = now + OTA_CHECK_INTERVAL_MS;
  checking = true;
  if (xTaskCreate(checkTask, "ota", 12288, nullptr, 1, nullptr) != pdPASS) checking = false;
}

}  // namespace Ota
