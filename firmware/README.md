# RTD logger firmware

ESP32-S3 reading 8 MAX31865 modules (7 PT100 + 1 PT1000, 3-wire) every 10 s and publishing
them over MQTT to AWS IoT Core. Pin map and wiring are in `../docs/rtd-logger-spec.html` section 05.

## Build and flash

Pick the environment that matches your module's memory. `esptool` tells you:
`esptool --port COMx flash-id` and the chip line ("Embedded PSRAM 8MB" or "2MB", flash size).

| Module | Environment |
|---|---|
| ESP32-S3-WROOM-1-**N16R8** (16 MB flash, 8 MB octal PSRAM), the board used so far | `esp32s3-n16r8` |
| ESP32-S3-WROOM-1-**N8R2** (8 MB flash, 2 MB quad PSRAM) | `esp32s3-n8r2` |

The wrong choice builds and flashes, but the PSRAM is then not found and the offline queue shrinks to 1,500 rows.

```bash
cp include/secrets.example.h include/secrets.h   # then fill in MQTT_HOST (Wi-Fi is entered on the device, see below)
# copy the device certificate files into certs/ (commands in certs/README.md)
pio run -e esp32s3-n16r8 -t upload --upload-port COM8
pio device monitor
```

PlatformIO needs Python 3.10 or newer. On Windows, set `PYTHONUTF8=1` when you redirect its output to a file or
pipe; otherwise its console reader can crash on a progress character, the pipe fills, and the upload appears to hang.
Host-side tests for the offline queue: `pio test -e native` (needs a C++ compiler on the PATH).

A healthy start prints the sensor self-test, then `mqtt: connected` within a few seconds of Wi-Fi and the clock being
ready. If it prints `broker refused the connection`, `DEVICE_ID` in `include/config.h` does not match the IoT thing
name of the certificate. A TLS error with a `tls` code usually means the clock was wrong when it connected or the root
CA file is not `AmazonRootCA1.pem`.

## Check before first power-up

- Each module's solder jumpers are set for 3-wire.
- `R_REF_PT100` and `R_REF_PT1000` in `include/config.h` match the resistors actually fitted on your modules.
- `MAINS_HZ` is 50 or 60 for your supply.
- `certs/` holds the three files and `DEVICE_ID` equals the certificate's thing name (`rtd-logger-01`).

## Wire mode per probe

`CH_THREE_WIRE` in `include/config.h` must match each probe: `true` for a 3-wire probe, `false` for a 2-wire one
(currently ch2, ch3 and ch5 are 2-wire). For a 2-wire probe, tie the module's F+ and RTD+ terminals together and F- and
RTD- together. Checking a channel: run the diagnostic (`pio run -e diag-n16r8 -t upload`) and compare the two
settings of its wire-mode test.

- A **2-wire probe read in 3-wire mode comes out about three times too high** (a 111 Ω probe reads about 333 Ω, i.e.
  660 °C). If a channel reads absurdly high, this is the first thing to check.
- A **3-wire probe reads about the same in both modes** (the 3-wire reading a Ω or so lower, the lead resistance).
- If **neither setting gives a sensible value**, the wiring or the probe is at fault, not the setting.

## Sensor readings

The boot self-test prints, per channel, the raw ADC count, the MAX31865 fault bits, the resistance and the verdict.

- A channel with **no sensor connected reports 0.00 °C**. That is detected when the reading is outside what a
  PT100/PT1000 can produce (-200 to 850 °C: an unplugged probe pins the reading at full scale, about 430 Ω on a
  430 Ω reference, and a short reads near 0 Ω) or when the chip flags open leads (fault bits `0x38`). The serial log
  says `chN: no sensor detected` once when this starts and `sensor detected` when a probe is plugged in.
- A module that **does not answer on SPI** (all zeros on the bus: a loose SCK/MOSI/MISO, 3V3, GND or CS wire, or an
  unpowered module) is not an empty channel. It is sent as `null`, the serial log says `module not responding on SPI`,
  and the self-test marks it `MODULE NOT RESPONDING`. A raw reading of 0 with no fault on every channel at once is the
  signature of this.
- Any other fault on a connected probe is still sent as `null`, so a real problem is not mistaken for a temperature.
- 0.00 °C is also a real temperature (ice water), so an unplugged channel and a probe at exactly 0 °C look the same
  in the data. The `ok=n/8` count in the serial log is the number of channels with a working sensor.

## How a cycle works

1. Wait for a valid clock (DS3231 or NTP), then read all 8 channels with one-shot conversions (about 0.6 s).
2. If the MQTT session is up, publish the oldest queued row (if any) and then the new row, each as its own QoS 1
   message on `rtd/<DEVICE_ID>/telemetry`. A row counts as delivered only when the broker's PUBACK arrives, so a
   reconnect catches up one row per cycle.
3. If MQTT is down or a publish is not acknowledged within 4 s, push the row onto the PSRAM queue (40,000 rows,
   roughly 111 hours) and also append it to a LittleFS file on the flash `spiffs` partition (up to 36,000 rows,
   roughly 100 hours).
4. After a reset or power cut, `FlashBacklog::begin()` reloads every unsent row from flash into the queue. A row is
   released from flash only once the broker has acknowledged it; if the device dies between the acknowledgement and
   that bookkeeping, the row is simply sent again and the server drops the duplicate.
5. NTP re-syncs once a day and updates the DS3231.

Flash is only written while rows are being queued, so a healthy connection causes no flash wear. If flash cannot be
mounted the logger carries on with the RAM queue alone. Each message also carries `backlog`, the number of rows still
waiting on the device, which the dashboard shows.

`partitions.csv` already reserves two app slots and `otadata`, so OTA can be added later without a USB reflash.

## Wi-Fi setup

The Wi-Fi name and password are not in the firmware. A device with nothing saved opens its own network,
`RTD-Logger-XXXX` (the last digits come from the MAC address), with the password `WIFI_SETUP_PASSWORD` from
`include/config.h` (`Logger01`; WPA2 needs at least 8 characters). Join it with a phone; the setup page opens by
itself, or go to `http://192.168.4.1/`. Pick the network, enter its password, tap Connect. The page shows the progress
(joining, getting an address) and, if it fails, the reason: wrong password, network not found / not 2.4 GHz, router
refused, or no address. When it works it shows the dashboard link (`DASHBOARD_URL` in `config.h`); only someone who
joined the setup network sees that page, and the dashboard still asks for its own login. The details are saved in
flash only after a successful join.

To move the device to another network, hold the BOOT button for 5 seconds: the saved Wi-Fi is erased and the setup
network opens again. If the saved network is unreachable for 10 minutes the setup network also reopens (the saved
details are kept and still retried). 2.4 GHz networks only. Without a DS3231 fitted the device needs internet for the
time, so it starts sampling once it has joined a network.

## Setting up a logger (identity and updates)

All loggers run the same firmware. What makes a logger itself (name, probe layout, server addresses, AWS
certificate) is stored in the board's flash and written once over USB:

```bash
pio run -e esp32s3-n16r8 -t upload --upload-port COM8      # the common firmware
python tools/provision.py rtd-logger-02 COM8                # this unit's identity
```

`tools/provision.py` has the unit list at its top (which channels are PT1000 or 2-wire). Certificates come from
`../deploy/certs/` (made by `deploy/aws_iot_setup.py`), server addresses from `../deploy/.env`. Flashing the
firmware again, or an over-the-air update, keeps the identity, the saved Wi-Fi and unsent readings.
Use the build that matches the board: `esp32s3-n16r8` or `esp32s3-n8r2`.

## Over-the-air updates

A logger checks `https://<server>/ota/<name>/manifest.json` 30 seconds after it comes online and every 6 hours.
It installs a release only if the release is signed with our key, is for its hardware, has a higher `FW_BUILD`, and
the downloaded file matches the signed hash. The new version is on trial: it is kept once the cloud accepts a
reading, and if that does not happen within 10 minutes (or it crashes) the bootloader returns to the previous one.
A build that was rolled back is not installed again, so the next release needs a higher build number.

To release:

1. Raise `FW_BUILD` (and `FW_VERSION`) in `include/config.h`.
2. `python tools/ota_release.py publish rtd-logger-02 rtd-logger-03` builds, signs and uploads it, and offers it
   to exactly the loggers you name. Add `--hardware n8r2` for boards with that module.
3. `python tools/ota_release.py status` lists what is offered; `withdraw <name>` stops offering.

The signing key is `../deploy/keys/ota_signing.pem` (git-ignored). Back it up: loggers only accept releases signed
with it, so losing it means updating every logger over USB. Its public half is `include/ota_pubkey.h`.
Updates need the server's HTTPS address to stay stable; it is stored in each logger's identity.
