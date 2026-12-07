#!/usr/bin/env python3
"""Build, sign and publish an over-the-air firmware release. Run from the firmware folder.

  python tools/ota_release.py keys                                   create the signing key (once)
  python tools/ota_release.py build                                  make a signed file to upload on the admin page
  python tools/ota_release.py publish rtd-logger-02 [more loggers]   release the current source to those loggers
  python tools/ota_release.py status                                 what each logger has been offered
  python tools/ota_release.py withdraw rtd-logger-02                 stop offering anything to that logger

Raise FW_BUILD (and FW_VERSION) in include/config.h before publishing: a logger installs a release only if its
build number is higher than the one it runs. Nothing is installed on a logger you did not name.

The private signing key is ../deploy/keys/ota_signing.pem (git-ignored). Back it up somewhere safe: loggers only
accept releases signed with it, so losing it means updating every logger over USB again.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

FIRMWARE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(FIRMWARE, "..", "deploy")
KEY = os.path.join(DEPLOY, "keys", "ota_signing.pem")
PUBKEY_HEADER = os.path.join(FIRMWARE, "include", "ota_pubkey.h")
SSH_KEY = os.path.join(DEPLOY, "certs", "rtd-server-key.pem")


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def keys() -> None:
    os.makedirs(os.path.dirname(KEY), exist_ok=True)
    if not os.path.isfile(KEY):
        run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", KEY])
        print(f"signing key created: {os.path.normpath(KEY)}")
    pem = run(["openssl", "ec", "-in", KEY, "-pubout"], capture_output=True, text=True).stdout.strip().splitlines()
    body = "\n".join(f'    "{line}\\n"' for line in pem)
    with open(PUBKEY_HEADER, "w", newline="\n") as f:
        f.write("// Written by tools/ota_release.py: the public half of the release signing key.\n#pragma once\n\n"
                f"static const char OTA_PUBLIC_KEY[] =\n{body};\n")
    print("public key written to include/ota_pubkey.h")


def config_value(name: str) -> str:
    with open(os.path.join(FIRMWARE, "include", "config.h"), encoding="utf-8") as f:
        return re.search(rf'^#define {name} +"?([^"\n]+?)"?\s*$', f.read(), re.M).group(1)


def build(hardware: str, number: int) -> bytes:
    env = dict(os.environ, PYTHONUTF8="1", RTD_EXTRA_FLAGS=f"-DFW_BUILD={number}")
    pio = shutil.which("pio") or sys.exit("pio is not on the PATH")
    run([pio, "run", "-d", FIRMWARE, "-e", f"esp32s3-{hardware}"], env=env, stdout=subprocess.DEVNULL)
    with open(os.path.join(FIRMWARE, ".pio", "build", f"esp32s3-{hardware}", "firmware.bin"), "rb") as f:
        return f.read()


def sign(message: bytes) -> str:
    der = run(["openssl", "dgst", "-sha256", "-sign", KEY], input=message, capture_output=True).stdout
    return base64.b64encode(der).decode()


def make_manifest(image: bytes, number: int, version: str, hardware: str) -> dict:
    digest = hashlib.sha256(image).hexdigest()
    path = f"files/rtd-{hardware}-{number}-{digest[:12]}.bin"
    message = f"rtd-logger-ota\n{number}\n{version}\n{hardware}\n{len(image)}\n{digest}\n".encode()
    return {"build": number, "version": version, "hardware": hardware, "size": len(image), "sha256": digest,
            "path": path, "signature": sign(message)}


def server() -> str:
    with open(os.path.join(DEPLOY, ".env"), encoding="utf-8") as f:
        return "ubuntu@" + re.search(r"^DOMAIN=(\S+)", f.read(), re.M).group(1)


def ssh(command: str, **kw):
    return run(["ssh", "-i", SSH_KEY, "-o", "ConnectTimeout=20", "-o", "StrictHostKeyChecking=accept-new", server(), command], **kw)


def upload(local: str, target: str) -> None:
    """Copy a file into the app's data volume at /data/ota/<target>; readers never see a half-written file."""
    run(["scp", "-q", "-i", SSH_KEY, "-o", "ConnectTimeout=20", "-o", "StrictHostKeyChecking=accept-new", local, f"{server()}:/tmp/ota-upload"])
    ssh("cd ~/rtd/deploy && "
        f"docker compose exec -T app mkdir -p /data/ota/{os.path.dirname(target)} && "
        f"docker compose cp /tmp/ota-upload app:/data/ota/{target}.new && "
        f"docker compose exec -T app mv /data/ota/{target}.new /data/ota/{target} && rm /tmp/ota-upload",
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def bundle(image: bytes, manifest: dict) -> str:
    """The file the admin page accepts: the image and its signed description. It holds no secrets."""
    folder = os.path.join(FIRMWARE, "releases")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"rtd-{manifest['hardware']}-build{manifest['build']}-{manifest['version']}.rtdfw")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("firmware.bin", image)
    return path


def publish(devices, image: bytes, manifest: dict) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        blob, doc = os.path.join(tmp, "image.bin"), os.path.join(tmp, "manifest.json")
        with open(blob, "wb") as f:
            f.write(image)
        with open(doc, "w") as f:
            json.dump(manifest, f)
        upload(blob, manifest["path"])
        for device in devices:
            upload(doc, f"{device}/manifest.json")
            print(f"{device}: offered {manifest['version']} (build {manifest['build']}, {manifest['hardware']})")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("keys")
    sub.add_parser("status")
    made = sub.add_parser("build")
    made.add_argument("--hardware", choices=["n16r8", "n8r2"], default="n16r8")
    made.add_argument("--build", type=int, help="override FW_BUILD from config.h")
    pub = sub.add_parser("publish")
    pub.add_argument("devices", nargs="+")
    pub.add_argument("--hardware", choices=["n16r8", "n8r2"], default="n16r8")
    pub.add_argument("--build", type=int, help="override FW_BUILD from config.h")
    sub.add_parser("withdraw").add_argument("devices", nargs="+")
    args = p.parse_args()

    for device in getattr(args, "devices", []):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", device):
            sys.exit(f"not a logger name: {device}")
    if args.command == "keys":
        keys()
    elif args.command in ("publish", "build"):
        if not os.path.isfile(KEY):
            sys.exit("no signing key: run `python tools/ota_release.py keys` first (then USB-flash the loggers)")
        number = args.build or int(config_value("FW_BUILD"))
        image = build(args.hardware, number)
        manifest = make_manifest(image, number, config_value("FW_VERSION"), args.hardware)
        if args.command == "build":
            print(f"upload this file on the admin page: {bundle(image, manifest)}")
        else:
            publish(args.devices, image, manifest)
    elif args.command == "withdraw":
        for device in args.devices:
            ssh(f"cd ~/rtd/deploy && docker compose exec -T app rm -f /data/ota/{device}/manifest.json")
            print(f"{device}: nothing offered")
    else:
        ssh("cd ~/rtd/deploy && docker compose exec -T app sh -c "
            "'for f in /data/ota/*/manifest.json; do [ -f \"$f\" ] || continue; "
            "echo \"$f\" | cut -d/ -f4; grep -o \"\\\"build\\\": [0-9]*, \\\"version\\\": \\\"[^\\\"]*\\\"\" \"$f\"; done'")


if __name__ == "__main__":
    main()
