import base64
import hashlib
import io
import json
import time
import zipfile

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from test_api import AUTH, TOKEN, payload, reading

H = {"X-RTD": "1"}
KEY = ec.generate_private_key(ec.SECP256R1())


@pytest.fixture()
def app(tmp_path, monkeypatch):
    pub = tmp_path / "key.pub"
    pub.write_bytes(KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv("RTD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("RTD_OTA_DIR", str(tmp_path / "ota"))
    monkeypatch.setenv("RTD_RELEASE_PUBKEY", str(pub))
    monkeypatch.setenv("RTD_API_TOKEN", TOKEN)
    monkeypatch.setenv("RTD_DASHBOARD_PASSWORD", "Master")
    from app import auth
    auth._failures.clear()
    from app.main import app as application
    with TestClient(application):
        yield application


def signed_in(app, username, password):
    client = TestClient(app)
    r = client.post("/api/login", json={"username": username, "password": password}, headers=H)
    assert r.status_code == 200, r.text
    return client


@pytest.fixture()
def admin(app):
    return signed_in(app, "admin", "Master")


def report(client, device, **extra):
    body = {**payload([reading(int(time.time()))], device=device), **extra}
    assert client.post("/ingest", json=body, headers=AUTH).status_code == 200


def customer(admin, name, user, device):
    cid = admin.post("/api/admin/customers", json={"name": name}, headers=H).json()["id"]
    assert admin.post("/api/admin/users", json={"username": user, "password": "password-1", "customer_id": cid},
                      headers=H).status_code == 200
    assert admin.put(f"/api/admin/devices/{device}", json={"customer_id": cid, "label": name + " room"},
                     headers=H).status_code == 200
    return cid


def bundle(build, image=b"firmware-image", hardware="n16r8", key=KEY, tamper=None):
    digest = hashlib.sha256(image).hexdigest()
    message = f"rtd-logger-ota\n{build}\n0.3.0\n{hardware}\n{len(image)}\n{digest}\n".encode()
    manifest = {"build": build, "version": "0.3.0", "hardware": hardware, "size": len(image), "sha256": digest,
                "path": f"files/rtd-{hardware}-{build}-{digest[:12]}.bin",
                "signature": base64.b64encode(key.sign(message, ec.ECDSA(hashes.SHA256()))).decode()}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("firmware.bin", tamper if tamper is not None else image)
    return out.getvalue()


def test_nothing_is_visible_without_signing_in(app):
    anon = TestClient(app)
    for url in ("/api/devices", "/api/admin/fleet", "/api/stream", "/api/me", "/api/export.csv?device_id=a&since=1"):
        assert anon.get(url).status_code == 401, url
    page = anon.get("/")
    assert page.status_code == 401 and "Sign in" in page.text


def test_each_customer_sees_only_their_own_loggers(app, admin):
    for device in ("rtd-a", "rtd-b", "rtd-free"):
        report(admin, device)
    customer(admin, "Acme", "alice", "rtd-a")
    customer(admin, "Beta", "bob", "rtd-b")
    alice = signed_in(app, "alice", "password-1")
    assert [d["device_id"] for d in alice.get("/api/devices").json()["devices"]] == ["rtd-a"]
    assert alice.get("/api/latest", params={"device_id": "rtd-a"}).status_code == 200
    for other in ("rtd-b", "rtd-free", "ghost"):
        for path in ("latest", "recent", "readings", "export.csv"):
            r = alice.get(f"/api/{path}", params={"device_id": other, "since": int(time.time()) - 60})
            assert r.status_code == 404, (other, path)
    assert all(d["device_id"] == "rtd-a" for d in alice.get("/api/backup").json()["devices"])
    assert len(admin.get("/api/devices").json()["devices"]) == 3


def test_customers_cannot_use_the_admin_side(app, admin):
    report(admin, "rtd-a")
    customer(admin, "Acme", "alice", "rtd-a")
    alice = signed_in(app, "alice", "password-1")
    assert alice.get("/api/admin/fleet").status_code == 403
    assert alice.post("/api/admin/releases", content=bundle(7), headers=H).status_code == 403
    assert alice.post("/api/admin/users", json={"username": "eve", "password": "password-1", "role": "admin"},
                      headers=H).status_code == 403
    assert alice.get("/admin.html", follow_redirects=False).status_code == 307


def test_changes_need_the_header_another_site_cannot_send(admin):
    assert admin.post("/api/admin/customers", json={"name": "Acme"}).status_code == 403
    assert admin.post("/api/logout").status_code == 403


def test_repeated_wrong_passwords_are_locked_out(app):
    client = TestClient(app)
    codes = [client.post("/api/login", json={"username": "admin", "password": "nope"}, headers=H).status_code
             for _ in range(10)]
    assert codes[0] == 401 and codes[-1] == 429
    assert client.post("/api/login", json={"username": "admin", "password": "Master"}, headers=H).status_code == 429


def test_disabling_or_resetting_a_user_signs_them_out(app, admin):
    report(admin, "rtd-a")
    customer(admin, "Acme", "alice", "rtd-a")
    alice = signed_in(app, "alice", "password-1")
    uid = [u for u in admin.get("/api/admin/users").json()["users"] if u["username"] == "alice"][0]["id"]
    admin.patch(f"/api/admin/users/{uid}", json={"disabled": True}, headers=H)
    assert alice.get("/api/devices").status_code == 401
    admin_id = [u for u in admin.get("/api/admin/users").json()["users"] if u["username"] == "admin"][0]["id"]
    assert admin.delete(f"/api/admin/users/{admin_id}", headers=H).status_code == 400


def test_password_change(app, admin):
    assert admin.post("/api/password", json={"current": "wrong", "new": "a-new-password"}, headers=H).status_code == 400
    assert admin.post("/api/password", json={"current": "Master", "new": "a-new-password"}, headers=H).status_code == 200
    assert admin.get("/api/me").status_code == 200
    signed_in(app, "admin", "a-new-password")
    # the configured start-up password no longer works once it has been changed
    assert TestClient(app).get("/api/devices", auth=("admin", "Master")).status_code == 401


def test_upload_offer_and_withdraw_a_release(app, admin):
    report(admin, "rtd-a", fw_build=6, hw="n16r8")
    r = admin.post("/api/admin/releases", content=bundle(7), headers=H)
    assert r.status_code == 200, r.text
    assert admin.get("/api/admin/releases").json()["releases"][0]["id"] == "n16r8-7"
    assert TestClient(app).get("/ota/rtd-a/manifest.json").status_code == 404  # uploading offers nothing
    assert admin.post("/api/admin/releases/n16r8-7/offer", json={"devices": ["rtd-a"]}, headers=H).status_code == 200
    manifest = TestClient(app).get("/ota/rtd-a/manifest.json").json()
    assert manifest["build"] == 7
    assert TestClient(app).get("/ota/" + manifest["path"]).content == b"firmware-image"
    assert admin.get("/api/admin/fleet").json()["devices"][0]["offer"]["build"] == 7
    admin.delete("/api/admin/offers/rtd-a", headers=H)
    assert TestClient(app).get("/ota/rtd-a/manifest.json").status_code == 404


def test_bad_releases_are_refused(admin):
    other = ec.generate_private_key(ec.SECP256R1())
    for data in (b"not a zip", bundle(7, key=other), bundle(7, tamper=b"altered-image!")):
        assert admin.post("/api/admin/releases", content=data, headers=H).status_code == 400
    assert admin.post("/api/admin/releases", content=bundle(7), headers=H).status_code == 200
    assert admin.post("/api/admin/releases", content=bundle(7, image=b"different"), headers=H).status_code == 400
    assert admin.get("/api/admin/releases").json()["releases"][0]["build"] == 7


def test_release_is_not_offered_where_it_cannot_install(admin):
    report(admin, "rtd-new", fw_build=9, hw="n16r8")
    report(admin, "rtd-small", fw_build=1, hw="n8r2")
    report(admin, "rtd-ok", fw_build=1, hw="n16r8")
    admin.post("/api/admin/releases", content=bundle(7), headers=H)
    url = "/api/admin/releases/n16r8-7/offer"
    for bad in ("rtd-new", "rtd-small"):
        assert admin.post(url, json={"devices": ["rtd-ok", bad]}, headers=H).status_code == 400
    assert all(d["offer"] is None for d in admin.get("/api/admin/fleet").json()["devices"])
    assert admin.post(url, json={"devices": ["ghost"]}, headers=H).status_code == 404


def test_registered_logger_is_listed_before_it_reports(admin):
    admin.put("/api/admin/devices/rtd-later", json={"label": "Spare"}, headers=H)
    fleet = admin.get("/api/admin/fleet").json()["devices"]
    assert fleet[0]["device_id"] == "rtd-later" and fleet[0]["last_seen"] is None
    assert admin.get("/api/devices").json()["devices"] == []


def test_live_stream_scope_follows_ownership_and_login(app, admin):
    from app import auth
    from app.main import _stream_scope
    report(admin, "rtd-a")
    report(admin, "rtd-b")
    customer(admin, "Acme", "alice", "rtd-a")
    alice = signed_in(app, "alice", "password-1")
    token = alice.cookies.get(auth.COOKIE)
    assert _stream_scope(auth.session_user(token), token) == {"rtd-a"}
    user = auth.session_user(token)
    alice.post("/api/logout", headers=H)
    assert _stream_scope(user, token) is None


def test_a_customer_can_change_their_own_password(app, admin):
    report(admin, "rtd-a")
    customer(admin, "Acme", "alice", "rtd-a")
    alice, elsewhere = signed_in(app, "alice", "password-1"), signed_in(app, "alice", "password-1")
    body = {"current": "password-1", "new": "my-own-password"}
    assert alice.post("/api/password", json={**body, "new": "short"}, headers=H).status_code == 422
    assert alice.post("/api/password", json=body, headers=H).status_code == 200
    assert alice.get("/api/devices").status_code == 200
    assert elsewhere.get("/api/devices").status_code == 401  # other signed-in devices are signed out
    signed_in(app, "alice", "my-own-password")
    codes = [alice.post("/api/password", json={"current": "nope", "new": "another-password"}, headers=H).status_code
             for _ in range(10)]
    assert codes[0] == 400 and codes[-1] == 429
