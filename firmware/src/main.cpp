#include <Arduino.h>
#include <WiFi.h>
#include <time.h>

#include "FlashBacklog.h"
#include "Identity.h"
#include "Ota.h"
#include "ReadingQueue.h"
#include "Sensors.h"
#include "TimeSync.h"
#include "Uploader.h"
#include "WifiSetup.h"
#include "config.h"

static ReadingQueue backlog;
static uint32_t nextRowId;
static uint32_t nextSampleMs;
static bool provisioned;

static void initBacklog() {
  size_t cap = QUEUE_CAPACITY_INTERNAL;
  Reading* mem = nullptr;
  if (psramFound()) {
    cap = QUEUE_CAPACITY_PSRAM;
    mem = (Reading*)ps_malloc(cap * sizeof(Reading));
  }
  if (!mem) {
    cap = QUEUE_CAPACITY_INTERNAL;
    mem = (Reading*)malloc(cap * sizeof(Reading));
  }
  backlog.begin(mem, mem ? cap : 0);
  Serial.printf("backlog: %u rows (%u KB) in %s\n", (unsigned)backlog.capacity(),
                (unsigned)(backlog.capacity() * sizeof(Reading) / 1024),
                psramFound() ? "PSRAM" : "internal RAM");
}

static void queueRow(const Reading& r) {
  backlog.push(r);
  FlashBacklog::append(r);
}

static void rowDelivered() {
  Reading oldest;
  if (!backlog.peekOldest(oldest)) return;
  backlog.popOldest();
  FlashBacklog::consumeThrough(oldest.id);
}

static void runCycle() {
  if (!TimeSync::valid()) {
    Serial.println("waiting for a valid clock (RTC or NTP), skipping sample");
    return;
  }

  Reading live{};
  live.id = nextRowId++;
  live.ts = (uint32_t)time(nullptr);
  int good = Sensors::sample(live);

  // The live row always goes out with the oldest backlogged row, so a reconnect catches up
  // one row per cycle instead of flooding the server. Each is its own acknowledged message.
  const char* outcome = "offline, queued";

  if (Uploader::ready()) {
    bool linkOk = true;
    Reading oldest;
    if (backlog.peekOldest(oldest)) {
      if (Uploader::publish(oldest, backlog.size() - 1) == Uploader::Result::Ok) rowDelivered();
      else linkOk = false;  // no point waiting for a second timeout on a dead link
    }
    if (linkOk && Uploader::publish(live, backlog.size()) == Uploader::Result::Ok) {
      outcome = "sent";
      Ota::confirm();
    } else {
      queueRow(live);
      outcome = "upload failed, queued";
    }
  } else {
    queueRow(live);
  }

  Serial.printf("%lu ok=%d/%d [", (unsigned long)live.ts, good, kChannels);
  for (int ch = 0; ch < kChannels; ch++) {
    if (isnan(live.temp_c[ch])) Serial.print(" --");
    else Serial.printf(" %.2f", live.temp_c[ch]);
  }
  Serial.printf(" ] %s, backlog %u (dropped %lu)\n", outcome, (unsigned)backlog.size(),
                (unsigned long)backlog.dropped());
}

void setup() {
  Serial.setRxBufferSize(8192);  // room for a provisioning line
  Serial.begin(115200);
  delay(300);
  provisioned = Identity::load();
  Serial.printf("\nRTD logger %s (build %d, %s), device %s\n", FW_VERSION, FW_BUILD, HW_VARIANT,
                provisioned ? Identity::deviceId() : "NOT PROVISIONED");
  Ota::begin();
  if (!provisioned) return;  // wait for tools/provision.py

  initBacklog();
  FlashBacklog::begin(backlog);  // brings back anything that was unsent before a reset or power cut
  nextRowId = FlashBacklog::lastId() + 1;
  Sensors::begin();
  Sensors::selfTest();
  TimeSync::begin();

  WifiSetup::begin();  // saved network, or the setup page when there is none
  TimeSync::startNtp();
  Uploader::begin();

  nextSampleMs = millis();
}

void loop() {
  Identity::pollSerial();
  if (!provisioned) {
    static uint32_t lastNoteMs;
    if (millis() - lastNoteMs >= 5000) {
      lastNoteMs = millis();
      Serial.println("not provisioned: run tools/provision.py <device name> <port>");
    }
    Ota::poll();  // an unprovisioned board on trial still rolls back
    delay(20);
    return;
  }
  Ota::poll();
  WifiSetup::poll();
  TimeSync::poll();
  Uploader::poll();

  uint32_t now = millis();
  if ((int32_t)(now - nextSampleMs) >= 0) {
    nextSampleMs += SAMPLE_INTERVAL_MS;
    if ((int32_t)(now - nextSampleMs) >= 0) nextSampleMs = now + SAMPLE_INTERVAL_MS;  // fell behind
    runCycle();
  }
  delay(20);
}
