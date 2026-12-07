#include "Identity.h"

#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>

namespace {
constexpr size_t kMaxLine = 8000;  // a provisioning line is about 4.5 KB

String id, host, dashboard, ota, ca, cert, key;
uint8_t pt1000Mask = 0;
uint8_t threeWireMask = 0xFF;

bool store(JsonDocument& doc) {
  const char* fields[] = {"id", "host", "dash", "ota", "ca", "cert", "key"};
  for (const char* f : fields)
    if (!doc[f].is<const char*>() || !strlen(doc[f].as<const char*>())) return false;
  if (!doc["pt1000"].is<uint8_t>() || !doc["wire3"].is<uint8_t>()) return false;

  Preferences p;
  if (!p.begin("unit", false)) return false;
  p.clear();
  bool ok = true;
  for (const char* f : fields) ok = ok && p.putString(f, doc[f].as<const char*>()) > 0;
  ok = ok && p.putUChar("pt1000", doc["pt1000"].as<uint8_t>()) == 1;
  ok = ok && p.putUChar("wire3", doc["wire3"].as<uint8_t>()) == 1;
  p.end();
  return ok;
}
}  // namespace

namespace Identity {

bool load() {
  Preferences p;
  if (!p.begin("unit", false)) return false;
  id = p.getString("id", "");
  host = p.getString("host", "");
  dashboard = p.getString("dash", "");
  ota = p.getString("ota", "");
  ca = p.getString("ca", "");
  cert = p.getString("cert", "");
  key = p.getString("key", "");
  pt1000Mask = p.getUChar("pt1000", 0);
  threeWireMask = p.getUChar("wire3", 0xFF);
  p.end();
  return id.length() && host.length() && ca.length() && cert.length() && key.length();
}

void pollSerial() {
  static String line;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c != '\n') {
      if (c != '\r' && line.length() < kMaxLine) line += c;
      continue;
    }
    if (line.startsWith("PROVISION ")) {
      JsonDocument doc;
      if (!deserializeJson(doc, line.c_str() + 10) && store(doc)) {
        Serial.printf("PROVISION OK %s\n", doc["id"].as<const char*>());
        Serial.flush();
        delay(200);
        ESP.restart();
      }
      Serial.println("PROVISION FAILED");
    }
    line = "";
  }
}

const char* deviceId() { return id.c_str(); }
const char* mqttHost() { return host.c_str(); }
const char* dashboardUrl() { return dashboard.c_str(); }
const char* otaUrl() { return ota.c_str(); }
const char* rootCa() { return ca.c_str(); }
const char* deviceCert() { return cert.c_str(); }
const char* deviceKey() { return key.c_str(); }
bool isPt1000(int ch) { return pt1000Mask & (1 << ch); }
bool threeWire(int ch) { return threeWireMask & (1 << ch); }

}  // namespace Identity
