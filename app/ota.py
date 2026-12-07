"""Firmware releases for the loggers: static files that firmware/tools/ota_release.py puts in RTD_OTA_DIR.

  <dir>/<device>/manifest.json   the release currently offered to that logger (absent: nothing to install)
  <dir>/files/<name>.bin         the firmware images

No login: the loggers have no dashboard password, the images hold no secrets (each logger's certificate stays on
the board), and a logger installs only what carries a valid signature, whatever this server says.
"""
import os
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

DEVICE = re.compile(r"[A-Za-z0-9_-]{1,64}")
IMAGE = re.compile(r"[A-Za-z0-9._-]{1,80}\.bin")

router = APIRouter(prefix="/ota")


def _file(media_type: str, *parts: str) -> FileResponse:
    path = os.path.join(os.environ.get("RTD_OTA_DIR", "/data/ota"), *parts)
    if not os.path.isfile(path):
        raise HTTPException(404, "no such release")
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.get("/files/{name}")
def image(name: str) -> FileResponse:
    if not IMAGE.fullmatch(name):
        raise HTTPException(404, "no such release")
    return _file("application/octet-stream", "files", name)


@router.get("/{device_id}/manifest.json")
def manifest(device_id: str) -> FileResponse:
    if not DEVICE.fullmatch(device_id):
        raise HTTPException(404, "no such release")
    return _file("application/json", device_id, "manifest.json")
