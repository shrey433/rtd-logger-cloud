"""Logins, sessions and who may see which logger.

Roles: an "admin" sees everything and manages the fleet; a "customer" user belongs to one customer and sees only
that customer's loggers. On first use the admin account is created from RTD_DASHBOARD_USER / RTD_DASHBOARD_PASSWORD.
With no password configured and no accounts (local development) everything is open.
"""
import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import db

COOKIE = "rtd_session"
SESSION_S = 7 * 86400
MIN_PASSWORD = 8
MAX_FAILURES = 8          # wrong passwords for one name from one address ...
FAILURE_WINDOW_S = 300    # ... within this time lock that pair out


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str
    customer_id: Optional[int]

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def can_see(self, device: dict) -> bool:
        return self.is_admin or (self.customer_id is not None and device.get("customer_id") == self.customer_id)


OPEN_ADMIN = User(0, "admin", "admin", None)


class LockedOut(Exception):
    pass


_failures: dict = {}
_lock = threading.Lock()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        given = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1)
    except ValueError:
        return False
    return hmac.compare_digest(given.hex(), digest)


_DUMMY = hash_password(secrets.token_hex(8))  # checked for unknown names, so they take as long as known ones


def _user(row) -> User:
    return User(row["id"], row["username"], row["role"], row["customer_id"])


def bootstrap() -> bool:
    """Create the first admin from the environment. True if any account exists."""
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return True
        password = os.environ.get("RTD_DASHBOARD_PASSWORD", "")
        if not password:
            return False
        conn.execute("INSERT OR IGNORE INTO users (username, password, role, created_at) VALUES (?, ?, 'admin', ?)",
                     (os.environ.get("RTD_DASHBOARD_USER", "admin"), hash_password(password), int(time.time())))
    return True


def verify(username: str, password: str, address: str) -> Optional[User]:
    key = (address, username.lower())
    now = time.time()
    with _lock:
        recent = [t for t in _failures.get(key, []) if now - t < FAILURE_WINDOW_S]
        _failures[key] = recent
        if len(recent) >= MAX_FAILURES:
            raise LockedOut()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    ok = check_password(password, row["password"] if row else _DUMMY)
    if not (ok and row and not row["disabled"]):
        with _lock:
            _failures.setdefault(key, []).append(now)
        return None
    with _lock:
        _failures.pop(key, None)
    return _user(row)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(user: User) -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        conn.execute("INSERT INTO sessions (token_hash, user_id, expires) VALUES (?, ?, ?)",
                     (_digest(token), user.id, now + SESSION_S))
    return token


def end_session(token: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_digest(token),))


def end_user_sessions(user_id: int, keep_token: str = "") -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash != ?",
                     (user_id, _digest(keep_token) if keep_token else ""))


def session_user(token: str) -> Optional[User]:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash=? AND s.expires >= ? AND u.disabled = 0", (_digest(token), int(time.time()))).fetchone()
    return _user(row) if row else None


def identify(cookie: str, authorization: str, address: str) -> Optional[User]:
    """Who is asking: a session cookie, or HTTP Basic for scripts."""
    if not bootstrap():
        return OPEN_ADMIN
    if cookie:
        user = session_user(cookie)
        if user:
            return user
    if authorization.lower().startswith("basic "):
        try:
            name, _, password = base64.b64decode(authorization[6:]).decode("utf-8").partition(":")
            return verify(name, password, address)
        except (ValueError, UnicodeDecodeError):
            return None
    return None
