#pragma once

// Everything that differs between loggers: name, probe layout, server addresses and the AWS certificate.
// It lives in flash (NVS), written once over USB by tools/provision.py, so every logger runs the same
// firmware image and an over-the-air update neither contains nor touches any of it.
namespace Identity {
// Loads the stored identity. False if this board has not been provisioned yet.
bool load();

// Call from loop(): accepts "PROVISION {json}" on the serial port, stores it and restarts.
void pollSerial();

const char* deviceId();      // IoT thing name, also the MQTT client id
const char* mqttHost();      // AWS IoT Core endpoint
const char* dashboardUrl();  // shown on the Wi-Fi setup page
const char* otaUrl();        // base address for update checks, without a trailing slash
const char* rootCa();        // PEM strings
const char* deviceCert();
const char* deviceKey();
bool isPt1000(int ch);   // ch is 0-based
bool threeWire(int ch);  // false: 2-wire (or 4-wire) probe
}  // namespace Identity
