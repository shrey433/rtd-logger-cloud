#!/usr/bin/env python3
"""Give a logger its identity over USB. Needed once per board, after flashing the firmware over USB.

  python tools/provision.py rtd-logger-02 COM8        (run from the firmware folder)

Sends the logger's name, probe layout, server addresses and AWS certificate; the board stores them in flash and
restarts. Saved Wi-Fi and unsent readings are left alone, and firmware updates never touch the identity.
Certificates come from ../deploy/certs/ and the server addresses from ../deploy/.env. Needs pyserial.
"""
import json
import os
import sys
import time

import serial

# Per unit: channels with a PT1000 probe (4300 ohm module; every other channel is a PT100) and channels with a
# 2-wire probe (every other channel is 3-wire).
UNITS = {
    "rtd-logger-01": {"pt1000": (8,), "two_wire": ()},
    "rtd-logger-02": {"pt1000": (), "two_wire": ()},
    "rtd-logger-03": {"pt1000": (), "two_wire": ()},
}

FIRMWARE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(FIRMWARE, "..", "deploy")


def read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


def mask(channels) -> int:
    return sum(1 << (ch - 1) for ch in channels)


def identity(name: str) -> dict:
    env = dict(line.split("=", 1) for line in read(os.path.join(DEPLOY, ".env")).splitlines()
               if "=" in line and not line.startswith("#"))
    certs = os.path.join(DEPLOY, "certs")
    domain = env["DOMAIN"].strip()
    return {
        "id": name,
        "host": env["MQTT_HOST"].strip(),
        "dash": f"https://{domain}",
        "ota": f"https://{domain}/ota",
        "ca": read(os.path.join(certs, "AmazonRootCA1.pem")),
        "cert": read(os.path.join(certs, f"{name}.cert.pem")),
        "key": read(os.path.join(certs, f"{name}.private.key")),
        "pt1000": mask(UNITS[name]["pt1000"]),
        "wire3": 0xFF & ~mask(UNITS[name]["two_wire"]),
    }


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in UNITS:
        sys.exit(f"usage: python tools/provision.py <{' | '.join(UNITS)}> <port>")
    name, port = sys.argv[1], sys.argv[2]
    line = ("PROVISION " + json.dumps(identity(name), separators=(",", ":")) + "\n").encode()

    link = serial.Serial()
    link.port, link.baudrate, link.timeout = port, 115200, 0.2
    link.dtr = link.rts = False  # do not reset the board just by opening the port
    link.open()
    with link:
        for attempt in range(3):
            link.reset_input_buffer()
            link.write(b"\n")
            for i in range(0, len(line), 256):
                link.write(line[i:i + 256])
                link.flush()
                time.sleep(0.03)
            seen, end = "", time.time() + 12
            while time.time() < end:
                seen += link.read(512).decode("utf-8", "replace")
                if f"PROVISION OK {name}" in seen:
                    print(f"{name} stored on the board at {port}; it is restarting")
                    return
                if "PROVISION FAILED" in seen:
                    break
            print(f"no confirmation yet (attempt {attempt + 1} of 3)")
    sys.exit("the board did not accept the identity; check the port and that the current firmware is flashed")


if __name__ == "__main__":
    main()
