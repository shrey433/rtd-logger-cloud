import asyncio
import csv
import hmac
import io
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import admin, auth, backup, db, ota
from .ingest import Payload, store_readings
from .live import hub
from .mqtt_ingest import ingest as mqtt_ingest

MAX_RANGE_S = 400 * 86400
OPEN_PATHS = {"/ingest", "/healthz", "/login.html", "/api/login"}
PAGES = {"/", "/index.html", "/admin.html"}
STATIC = os.path.join(os.path.dirname(__file__), "static")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    auth.bootstrap()
    hub.bind(asyncio.get_running_loop())
    if mqtt_ingest.configured():
        mqtt_ingest.start()
    scheduler = asyncio.create_task(backup.scheduler()) if backup.config()["repo"] else None
    yield
    if scheduler:
        scheduler.cancel()
    mqtt_ingest.stop()


app = FastAPI(title="RTD Logger cloud", lifespan=lifespan)
app.include_router(ota.router)
app.include_router(admin.router)


def _address(request: Request) -> str:
    return request.client.host if request.client else ""


@app.middleware("http")
async def sign_in(request: Request, call_next):
    path = request.url.path
    # A page on another site cannot add this header, so it cannot act with a signed-in browser's cookie.
    if path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS") \
            and request.headers.get("x-rtd") != "1":
        return JSONResponse({"detail": "missing X-RTD header"}, status_code=403)
    if path not in OPEN_PATHS and not path.startswith("/ota/"):
        try:
            user = await run_in_threadpool(auth.identify, request.cookies.get(auth.COOKIE, ""),
                                           request.headers.get("authorization", ""), _address(request))
        except auth.LockedOut:
            return JSONResponse({"detail": "too many wrong passwords, wait a few minutes"}, status_code=429)
        if user is None:
            if path in PAGES:
                return FileResponse(os.path.join(STATIC, "login.html"), status_code=401)
            return JSONResponse({"detail": "sign in first"}, status_code=401)
        if path == "/admin.html" and not user.is_admin:
            return RedirectResponse("/")
        request.state.user = user
    response: Response = await call_next(request)
    if path in PAGES:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
    return response


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


class PasswordChange(BaseModel):
    current: str = Field(max_length=128)
    new: str = Field(min_length=auth.MIN_PASSWORD, max_length=128)


@app.post("/api/login")
def login(body: Login, request: Request, response: Response) -> dict:
    auth.bootstrap()
    try:
        user = auth.verify(body.username.strip(), body.password, _address(request))
    except auth.LockedOut:
        raise HTTPException(429, "too many wrong passwords, wait a few minutes")
    if user is None:
        raise HTTPException(401, "wrong user name or password")
    response.set_cookie(auth.COOKIE, auth.start_session(user), max_age=auth.SESSION_S, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https", path="/")
    return {"username": user.username, "role": user.role}


@app.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(auth.COOKIE, "")
    if token:
        auth.end_session(token)
    response.delete_cookie(auth.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(request: Request) -> dict:
    user = request.state.user
    return {"username": user.username, "role": user.role, "signed_in": user.id != 0}


@app.post("/api/password")
def change_password(body: PasswordChange, request: Request) -> dict:
    user = request.state.user
    try:
        ok = bool(user.id) and auth.verify(user.username, body.current, _address(request)) is not None
    except auth.LockedOut:
        raise HTTPException(429, "too many wrong passwords, wait a few minutes")
    if not ok:
        raise HTTPException(400, "the current password is wrong")
    with db.connect() as conn:
        conn.execute("UPDATE users SET password=? WHERE id=?", (auth.hash_password(body.new), user.id))
    auth.end_user_sessions(user.id, keep_token=request.cookies.get(auth.COOKIE, ""))
    return {"ok": True}


def _check_device_token(authorization: Optional[str]) -> None:
    expected = os.environ.get("RTD_API_TOKEN", "")
    if not expected:
        raise HTTPException(503, "ingest disabled: RTD_API_TOKEN is not set on the server")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(401, "invalid device token")


@app.get("/healthz")
def healthz() -> dict:
    mqtt_state = "off"
    if mqtt_ingest.configured():
        mqtt_state = ("subscribed" if mqtt_ingest.subscribed
                      else "connecting" if mqtt_ingest.connected else "disconnected")
    return {"ok": True, "mqtt": mqtt_state}


@app.post("/ingest")
def ingest(payload: Payload, authorization: Optional[str] = Header(None)) -> dict:
    _check_device_token(authorization)
    return store_readings(payload.device_id, payload.fw_version, payload.backlog, payload.readings,
                          payload.fw_build, payload.hw)


def _device_or_404(request: Request, device_id: str) -> dict:
    device = db.get_device(device_id)
    # another customer's logger answers exactly like one that does not exist
    if device is None or not request.state.user.can_see(device):
        raise HTTPException(404, f"unknown device '{device_id}'")
    return device


@app.get("/api/devices")
def devices(request: Request) -> dict:
    user = request.state.user
    return {"server_time": int(time.time()), "devices": [d for d in db.list_devices() if user.can_see(d)]}


@app.get("/api/latest")
def latest(request: Request, device_id: str) -> dict:
    device = _device_or_404(request, device_id)
    rows = db.recent_rows(device_id, 2)
    return {
        "server_time": int(time.time()),
        "device": device,
        "latest": rows[0] if rows else None,
        "previous": rows[1] if len(rows) > 1 else None,
    }


@app.get("/api/recent")
def recent(request: Request, device_id: str, n: int = Query(20, ge=1, le=500)) -> dict:
    _device_or_404(request, device_id)
    return {"rows": db.recent_rows(device_id, n)}


@app.get("/api/readings")
def readings(request: Request, device_id: str, since: int, until: Optional[int] = None,
             max_points: int = Query(1200, ge=50, le=5000)) -> dict:
    device = _device_or_404(request, device_id)
    until = until or int(time.time())
    if since >= until:
        raise HTTPException(400, "since must be earlier than until")
    if until - since > MAX_RANGE_S:
        raise HTTPException(400, "range too large (max 400 days)")
    span = until - since
    bucket = max(1, -(-span // max_points))
    if bucket <= 10:  # devices sample every 10 s, so averaging below that adds nothing
        bucket = 1
    data = db.bucketed(device_id, since, until, bucket)
    return {"device_id": device_id, "types": device["types"], "since": since,
            "until": until, "bucket": bucket, **data}


@app.get("/api/backup")
def backup_status(request: Request) -> dict:
    info = backup.info()
    user = request.state.user
    if not user.is_admin:
        mine = {d["device_id"] for d in db.list_devices() if user.can_see(d)}
        info["devices"] = [d for d in info.get("devices", []) if d["device_id"] in mine]
        info = {k: info.get(k) for k in ("enabled", "retention_days", "devices", "last_error")}
        info["last_error"] = "backup problem" if info["last_error"] else None
    return info


def _stream_scope(user: auth.User, token: str) -> Optional[set]:
    """Device ids this stream may carry; None once the login is no longer valid."""
    if token and user.id:
        user = auth.session_user(token)
        if user is None:
            return None
    return {d["device_id"] for d in db.list_devices() if user.can_see(d)}


@app.get("/api/stream")
async def stream(request: Request, device_id: Optional[str] = None) -> StreamingResponse:
    """Server-sent events: one `data:` line per new reading, so open dashboards update at once."""
    queue = hub.subscribe()
    user = request.state.user
    token = request.cookies.get(auth.COOKIE, "")

    async def events():
        allowed, checked = None, 0.0
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if device_id and event["device_id"] != device_id:
                    continue
                stale = time.monotonic() - checked
                # re-read now and then (and for a logger not seen before), so changes of owner or login apply
                if allowed is None or stale > 30 or (event["device_id"] not in allowed and stale > 5):
                    allowed, checked = await run_in_threadpool(_stream_scope, user, token), time.monotonic()
                    if allowed is None:
                        return
                if event["device_id"] in allowed:
                    yield f"data: {json.dumps(event)}\n\n"
        finally:
            hub.unsubscribe(queue)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/export.csv")
def export_csv(request: Request, device_id: str, since: int, until: Optional[int] = None) -> StreamingResponse:
    _device_or_404(request, device_id)
    until = until or int(time.time())

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["timestamp_utc"] + [f"ch{i}" for i in range(1, db.CHANNELS + 1)])
        yield buf.getvalue()
        for row in db.iter_export(device_id, since, until):
            buf.seek(0)
            buf.truncate()
            stamp = datetime.fromtimestamp(row["ts"], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            writer.writerow([stamp] + ["" if row[c] is None else f"{row[c]:.2f}" for c in db.COLS])
            yield buf.getvalue()

    filename = f"{device_id}_{since}_{until}.csv"
    return StreamingResponse(generate(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


app.mount("/", StaticFiles(directory=STATIC, html=True),
          name="static")
