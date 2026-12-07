"""The admin API: the whole fleet, customers and their users, device ownership and firmware releases."""
import sqlite3
import time
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import auth, db, releases
from .ingest import DEVICE_ID_RE

USERNAME = r"^[A-Za-z0-9._@+-]{3,64}$"


def require_admin(request: Request) -> auth.User:
    user = request.state.user
    if not user.is_admin:
        raise HTTPException(403, "administrators only")
    return user


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class NewCustomer(BaseModel):
    name: str = Field(min_length=2, max_length=80)


class NewUser(BaseModel):
    username: str = Field(pattern=USERNAME)
    password: str = Field(min_length=auth.MIN_PASSWORD, max_length=128)
    role: Literal["admin", "customer"] = "customer"
    customer_id: Optional[int] = None


class UserChange(BaseModel):
    password: Optional[str] = Field(default=None, min_length=auth.MIN_PASSWORD, max_length=128)
    disabled: Optional[bool] = None


class DeviceSettings(BaseModel):
    customer_id: Optional[int] = None
    label: str = Field(default="", max_length=60)


class Offer(BaseModel):
    devices: List[str] = Field(min_length=1, max_length=500)


def _device_id_ok(device_id: str) -> str:
    if not DEVICE_ID_RE.match(device_id) or "." in device_id or device_id in releases.RESERVED:
        raise HTTPException(400, "device names use letters, digits, - and _")
    return device_id


# ---- fleet ---------------------------------------------------------------------------------

@router.get("/fleet")
def fleet() -> dict:
    devices = db.list_devices(include_unseen=True)
    for device in devices:
        rows = db.recent_rows(device["device_id"], 1)
        device["latest"] = rows[0] if rows else None
        device["offer"] = releases.offered(device["device_id"])
    return {"server_time": int(time.time()), "devices": devices, "customers": db.list_customers()}


@router.put("/devices/{device_id}")
def set_device(device_id: str, settings: DeviceSettings) -> dict:
    """Name a logger and give it to a customer. Also registers a logger before it first reports."""
    _device_id_ok(device_id)
    with db.connect() as conn:
        if settings.customer_id is not None and not conn.execute(
                "SELECT 1 FROM customers WHERE id=?", (settings.customer_id,)).fetchone():
            raise HTTPException(404, "no such customer")
        conn.execute("INSERT OR REPLACE INTO device_meta (device_id, customer_id, label) VALUES (?, ?, ?)",
                     (device_id, settings.customer_id, settings.label.strip()))
    return {"ok": True}


# ---- customers and users -------------------------------------------------------------------

@router.get("/users")
def users() -> dict:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT u.id, u.username, u.role, u.customer_id, u.disabled, c.name AS customer FROM users u "
            "LEFT JOIN customers c ON c.id = u.customer_id ORDER BY u.role, u.username").fetchall()
    return {"users": [dict(r) for r in rows], "customers": db.list_customers()}


@router.post("/customers")
def add_customer(body: NewCustomer) -> dict:
    try:
        with db.connect() as conn:
            cur = conn.execute("INSERT INTO customers (name, created_at) VALUES (?, ?)",
                               (body.name.strip(), int(time.time())))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "a customer with that name exists")
    return {"id": cur.lastrowid}


@router.delete("/customers/{customer_id}")
def remove_customer(customer_id: int) -> dict:
    """Removes the customer and its logins. Its loggers and their readings stay, unassigned."""
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE customer_id=?)",
                     (customer_id,))
        conn.execute("DELETE FROM users WHERE customer_id=?", (customer_id,))
        conn.execute("UPDATE device_meta SET customer_id=NULL WHERE customer_id=?", (customer_id,))
        if not conn.execute("DELETE FROM customers WHERE id=?", (customer_id,)).rowcount:
            raise HTTPException(404, "no such customer")
    return {"ok": True}


@router.post("/users")
def add_user(body: NewUser) -> dict:
    customer_id = body.customer_id if body.role == "customer" else None
    hashed = auth.hash_password(body.password)
    try:
        with db.connect() as conn:
            if body.role == "customer" and not conn.execute(
                    "SELECT 1 FROM customers WHERE id=?", (customer_id,)).fetchone():
                raise HTTPException(400, "choose which customer this user belongs to")
            cur = conn.execute(
                "INSERT INTO users (username, password, role, customer_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (body.username, hashed, body.role, customer_id, int(time.time())))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "that user name is taken")
    return {"id": cur.lastrowid}


def _other_user(request: Request, user_id: int) -> None:
    if user_id == request.state.user.id:
        raise HTTPException(400, "you cannot disable or delete the account you are signed in with")


@router.patch("/users/{user_id}")
def change_user(user_id: int, body: UserChange, request: Request) -> dict:
    if body.disabled:
        _other_user(request, user_id)
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
            raise HTTPException(404, "no such user")
        if body.password is not None:
            conn.execute("UPDATE users SET password=? WHERE id=?", (auth.hash_password(body.password), user_id))
        if body.disabled is not None:
            conn.execute("UPDATE users SET disabled=? WHERE id=?", (int(body.disabled), user_id))
    if body.disabled or (body.password is not None and user_id != request.state.user.id):
        auth.end_user_sessions(user_id)
    return {"ok": True}


@router.delete("/users/{user_id}")
def remove_user(user_id: int, request: Request) -> dict:
    _other_user(request, user_id)
    auth.end_user_sessions(user_id)
    with db.connect() as conn:
        if not conn.execute("DELETE FROM users WHERE id=?", (user_id,)).rowcount:
            raise HTTPException(404, "no such user")
    return {"ok": True}


# ---- firmware ------------------------------------------------------------------------------

@router.get("/releases")
def release_list() -> dict:
    return {"releases": releases.listing()}


@router.post("/releases")
async def upload_release(request: Request) -> dict:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > releases.MAX_BUNDLE:
            raise HTTPException(413, "file too large")
    try:
        return await run_in_threadpool(releases.save, bytes(data), request.state.user.username)
    except releases.ReleaseError as e:
        raise HTTPException(400, str(e))


@router.post("/releases/{release_id}/offer")
def offer_release(release_id: str, body: Offer) -> dict:
    release = releases.get(release_id)
    if release is None:
        raise HTTPException(404, "no such release")
    known = {d["device_id"]: d for d in db.list_devices(include_unseen=True)}
    for device_id in body.devices:  # check everything first, so a refusal changes nothing
        _device_id_ok(device_id)
        device = known.get(device_id)
        if device is None:
            raise HTTPException(404, f"unknown device '{device_id}'")
        if device["hw"] and device["hw"] != release["hardware"]:
            raise HTTPException(400, f"{device_id} is {device['hw']} hardware, this release is {release['hardware']}")
        if device["fw_build"] and device["fw_build"] >= release["build"]:
            raise HTTPException(400, f"{device_id} already runs build {device['fw_build']}; "
                                     "loggers only install a higher build number")
    for device_id in body.devices:
        releases.offer(release, device_id)
    return {"offered": len(body.devices)}


@router.delete("/offers/{device_id}")
def withdraw_offer(device_id: str) -> dict:
    releases.withdraw(_device_id_ok(device_id))
    return {"ok": True}
