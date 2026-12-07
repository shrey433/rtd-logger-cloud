# RTD Logger cloud

Firmware, ingest API and dashboard for the 8-channel RTD temperature logger (ESP32-S3 + MAX31865).

- `firmware/` is the ESP32-S3 PlatformIO project (see `firmware/README.md`)
- `app/` is the cloud server that receives the uploads, stores them, and serves the dashboard
- `docs/rtd-logger-spec.html` is the design spec: architecture, BOM, wiring and payload format

The sections below cover the cloud server.

- **MQTT in:** loggers publish one reading per message to `rtd/<device_id>/telemetry`; the app subscribes with QoS 1 and acknowledges a message only after it is stored
- `POST /ingest` takes the same readings over HTTPS (bearer token required); the firmware now uses MQTT, so this is kept for testing
- `GET /` is the dashboard: tiles and chart update the moment a reading arrives (server-sent events from `/api/stream`), with gaps for outages, latest readings, and CSV export
- SQLite storage, one wide row per device per timestamp, so a backlog re-sent after a Wi-Fi outage is de-duplicated

## Run locally

```bash
pip install -r requirements-dev.txt
export RTD_API_TOKEN=dev-token          # PowerShell: $env:RTD_API_TOKEN="dev-token"
python tools/dev_broker.py --port 1883 &          # throwaway local MQTT broker, no AWS needed
export MQTT_HOST=127.0.0.1 MQTT_PORT=1883 MQTT_TLS=0
python -m uvicorn app.main:app --port 8000
python tools/simulate.py --token dev-token --backfill-hours 24 --outage 3:10-3:40 --live --mqtt-host 127.0.0.1
```

Open http://127.0.0.1:8000. Without `MQTT_HOST` the app still runs and takes readings over HTTP only. Run the tests with `python -m pytest` (one test starts a real local broker). `GET /healthz` reports `mqtt: subscribed` once the app is receiving.

## Configuration

| Variable | Purpose |
|---|---|
| `RTD_API_TOKEN` | Bearer token the loggers send. Unset means `/ingest` answers 503. |
| `RTD_DASHBOARD_PASSWORD` | Turns on HTTP Basic auth for the dashboard and `/api/*` (`/ingest` and `/healthz` stay open). |
| `RTD_DASHBOARD_USER` | Basic auth user, default `admin`. |
| `RTD_DB` | SQLite path, default `data/rtd.db` (`/data/rtd.db` in the Docker image). |
| `BACKUP_REPO` | SSH URL of the private data repo for the nightly backup. Unset means no backup and no pruning. |
| `BACKUP_SSH_KEY`, `BACKUP_TZ`, `BACKUP_AT`, `RETENTION_DAYS`, `BACKUP_DIR` | Deploy key path, the timezone that defines a "day" (default `Asia/Kolkata`), run time (default `00:30`), days kept in the database (default `30`), and where the local clone lives (default beside the database). |
| `MQTT_HOST` | Broker to subscribe to. Unset means MQTT is off. For AWS IoT Core, the account's `iot:Data-ATS` endpoint. |
| `MQTT_PORT`, `MQTT_TLS` | Default `8883` with TLS on; set `MQTT_TLS=0` for a local broker. |
| `MQTT_CA`, `MQTT_CERT`, `MQTT_KEY` | Root CA and the app's client certificate and key (AWS IoT Core authenticates with these). |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | For brokers that use passwords instead of certificates. |
| `MQTT_CLIENT_ID` | Default `rtd-dashboard`. Fixed, so the broker keeps QoS 1 messages for the app while it restarts. |

See `.env.example` and `deploy/.env.example`.

## Backup and retention

Set `BACKUP_REPO` (an SSH URL to a private GitHub repo) and the app does this once a day at 00:30 `BACKUP_TZ` (default `Asia/Kolkata`), and once shortly after every start:

1. Each finished local day of each device is written to `data/<device_id>/<year>/<YYYY-MM-DD>.csv` in that repo, committed, and pushed. Today is never exported, because it isn't finished.
2. A day is exported again if it no longer matches what was pushed, for example when a logger that was offline catches up and delivers rows from earlier days. The file is rewritten in a new commit.
3. Rows older than `RETENTION_DAYS` (30, counting today) are then deleted from the database, **only for days whose last push matches what is in the database now**. If a push fails, or a day changed after its backup, that day is kept and tried again later (the dashboard footer says "backup failing, data is being kept").
4. With `BACKUP_REPO` unset nothing is backed up and nothing is deleted.
5. Devices whose id starts with `demo-` (the simulator's) are skipped entirely, so demo data never reaches the repo and is never pruned.

`GET /api/backup` shows the last run and the newest backed-up day per device. To run it by hand: `python -m app.backup`.

On the server the push uses a deploy key that `deploy/deploy.sh` generates in `deploy/keys/` and prints. Add it to the data repo under Settings, Deploy keys, with **Allow write access**. The key never leaves the server and only works for that one repo.

## Deploying

`deploy/` holds a Docker Compose setup (the app plus Caddy for automatic HTTPS) and `aws_iot_setup.py`, which creates the IoT Core things, certificates and policies. `deploy/AWS_SETUP.md` has the steps for AWS IoT Core plus one EC2 server. Whatever host you use, two things matter:

1. **Keep the `/data` volume.** SQLite is a file; without a persistent volume every redeploy wipes the history.
2. **Serve it over HTTPS.** The dashboard password travels in a header, and the live stream needs a proxy that doesn't buffer (Caddy's `flush_interval -1`, as configured).

At 10 s sampling a device adds about 260k rows a month, which SQLite handles comfortably. If you later want a managed database or several writers, the storage code is confined to `app/db.py`.

## Payload

An MQTT message on `rtd/<device_id>/telemetry` (QoS 1), one reading per message. The device id comes from the topic, and the IoT policy only lets a certificate publish to its own topic.

```json
{
  "fw_version": "0.1.0",
  "backlog": 0,
  "ts": "2026-10-07T12:19:20Z",
  "channels": [ { "ch": 1, "type": "PT100", "temp_c": 21.70 }, "... ch 2 to 8 ..." ]
}
```

- `backlog` (optional) is how many rows are still queued on the device. The dashboard shows it as "Device queue" with the time left to catch up.
- `temp_c` is `null` when the MAX31865 reports a fault, and values outside -200 to 850 °C are stored as null.
- A reading with a timestamp before 2024 or more than a day ahead is discarded rather than stored, so one bad row can never block the device's backlog. Malformed messages are acknowledged and dropped for the same reason; a message is left unacknowledged only if storing it failed, so the broker sends it again.
- The broker's PUBACK is what the firmware treats as delivered. Re-sent rows are de-duplicated by device and timestamp.

The HTTPS `POST /ingest` endpoint takes the same readings wrapped as `{"device_id", "fw_version", "backlog", "readings": [ ... up to 50 ... ]}` with `Authorization: Bearer <RTD_API_TOKEN>`, and answers `{"accepted", "duplicates", "rejected"}`.

## Accounts and the admin page

Sign in at the dashboard address. On first start the admin account is created from `RTD_DASHBOARD_USER` /
`RTD_DASHBOARD_PASSWORD`; after that, passwords are changed in the page, and those two settings are ignored.

* **Customer**: a company or site. Its users see only the loggers assigned to it (charts, exports, live updates).
* **Admin**: sees every logger at `/admin.html`, manages customers, users and names, and releases firmware.

To add a client: Admin > Customers & users > add the customer, add a user for it, then assign its loggers on the
Devices tab. A logger can be registered by name before it first reports.

### Releasing firmware from the page

1. Raise `FW_BUILD` and `FW_VERSION` in `firmware/include/config.h`.
2. `python tools/ota_release.py build` (in `firmware/`) writes a signed `releases/*.rtdfw` file.
3. Admin > Firmware: upload it, tick the loggers, send. Try one logger first.

The signing key stays on the developer PC. The server holds only the public half (`app/release_key.pub`), so a
stolen dashboard login cannot create firmware a logger would accept. If you ever make a new signing key, update
that file too.
