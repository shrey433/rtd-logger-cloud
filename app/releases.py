"""Firmware releases uploaded from the admin page.

A release file (.rtdfw, made by `firmware/tools/ota_release.py build`) is a zip holding manifest.json and
firmware.bin, signed on the developer's PC. The server only checks the signature: it holds the public key, so it
cannot create a release a logger would accept.

  <RTD_OTA_DIR>/files/<name>.bin           images
  <RTD_OTA_DIR>/releases/<hw>-<build>.json uploaded releases
  <RTD_OTA_DIR>/<device>/manifest.json     what that logger is currently offered
"""
import base64
import hashlib
import io
import json
import os
import re
import time
import zipfile
from typing import List, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

MAX_IMAGE = 0x300000  # one application slot on the logger
MAX_BUNDLE = MAX_IMAGE + 65536
HARDWARE = ("n16r8", "n8r2")
VERSION = re.compile(r"[0-9A-Za-z._-]{1,31}")
RELEASE_ID = re.compile(r"(n16r8|n8r2)-[0-9]{1,9}")
RESERVED = {"files", "releases"}
SIGNED_FIELDS = ("build", "version", "hardware", "size", "sha256", "path", "signature")


class ReleaseError(ValueError):
    pass


def ota_dir() -> str:
    return os.environ.get("RTD_OTA_DIR", "/data/ota")


def _public_key():
    path = os.environ.get("RTD_RELEASE_PUBKEY") or os.path.join(os.path.dirname(__file__), "release_key.pub")
    with open(path, "rb") as f:
        return serialization.load_pem_public_key(f.read())


def parse_bundle(data: bytes) -> tuple:
    """Return (manifest, image) for a release file whose signature and contents check out."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            sizes = {i.filename: i.file_size for i in z.infolist()}
            if sorted(sizes) != ["firmware.bin", "manifest.json"] or len(z.infolist()) != 2:
                raise ReleaseError("not a release file: expected manifest.json and firmware.bin")
            if sizes["firmware.bin"] > MAX_IMAGE or sizes["manifest.json"] > 4096:
                raise ReleaseError("the firmware is too large for the logger")
            manifest = json.loads(z.read("manifest.json"))
            image = z.read("firmware.bin")
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError):
        raise ReleaseError("not a release file (.rtdfw)")

    if not isinstance(manifest, dict) or not all(k in manifest for k in SIGNED_FIELDS):
        raise ReleaseError("the release description is incomplete")
    build, version, hardware = manifest["build"], manifest["version"], manifest["hardware"]
    if (type(build) is not int or not 0 < build < 10 ** 9 or hardware not in HARDWARE
            or not isinstance(version, str) or not VERSION.fullmatch(version)):
        raise ReleaseError("the release description is not valid")
    digest = hashlib.sha256(image).hexdigest()
    if manifest["size"] != len(image) or manifest["sha256"] != digest:
        raise ReleaseError("the firmware does not match its description (damaged or altered)")
    if manifest["path"] != f"files/rtd-{hardware}-{build}-{digest[:12]}.bin":
        raise ReleaseError("the release description is not valid")
    message = f"rtd-logger-ota\n{build}\n{version}\n{hardware}\n{len(image)}\n{digest}\n".encode()
    try:
        _public_key().verify(base64.b64decode(manifest["signature"], validate=True), message,
                             ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, TypeError):
        raise ReleaseError("the signature is not valid: this file was not signed with your release key")
    return {k: manifest[k] for k in SIGNED_FIELDS}, image


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "wb") as f:
        f.write(data)
    os.replace(path + ".new", path)  # a logger never reads a half-written file


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, "rb") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def get(release_id: str) -> Optional[dict]:
    if not RELEASE_ID.fullmatch(release_id):
        return None
    return _read_json(os.path.join(ota_dir(), "releases", release_id + ".json"))


def listing() -> List[dict]:
    folder = os.path.join(ota_dir(), "releases")
    found = []
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        release_id = name[:-5]
        release = get(release_id) if name.endswith(".json") else None
        if release:
            found.append({"id": release_id, **{k: release[k] for k in ("build", "version", "hardware", "size")},
                          "uploaded_at": release.get("uploaded_at"), "uploaded_by": release.get("uploaded_by")})
    return sorted(found, key=lambda r: (r["build"], r["hardware"]), reverse=True)


def save(data: bytes, uploaded_by: str) -> dict:
    manifest, image = parse_bundle(data)
    release_id = f"{manifest['hardware']}-{manifest['build']}"
    existing = get(release_id)
    if existing and existing["sha256"] != manifest["sha256"]:
        raise ReleaseError(f"build {manifest['build']} was already uploaded with different contents: "
                           "raise FW_BUILD and build again")
    _write(os.path.join(ota_dir(), manifest["path"]), image)
    record = {**manifest, "uploaded_at": int(time.time()), "uploaded_by": uploaded_by}
    _write(os.path.join(ota_dir(), "releases", release_id + ".json"), json.dumps(record).encode())
    return {"id": release_id, "build": manifest["build"], "version": manifest["version"],
            "hardware": manifest["hardware"]}


def offered(device_id: str) -> Optional[dict]:
    release = _read_json(os.path.join(ota_dir(), device_id, "manifest.json"))
    return {k: release.get(k) for k in ("build", "version", "hardware")} if release else None


def offer(release: dict, device_id: str) -> None:
    manifest = {k: release[k] for k in SIGNED_FIELDS}
    _write(os.path.join(ota_dir(), device_id, "manifest.json"), json.dumps(manifest).encode())


def withdraw(device_id: str) -> None:
    try:
        os.remove(os.path.join(ota_dir(), device_id, "manifest.json"))
    except FileNotFoundError:
        pass
