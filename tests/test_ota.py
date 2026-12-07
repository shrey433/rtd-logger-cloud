import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RTD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("RTD_OTA_DIR", str(tmp_path / "ota"))
    monkeypatch.setenv("RTD_DASHBOARD_PASSWORD", "secret")
    (tmp_path / "ota" / "files").mkdir(parents=True)
    (tmp_path / "ota" / "rtd-test").mkdir()
    (tmp_path / "ota" / "files" / "rtd-n16r8-3-abc.bin").write_bytes(b"image")
    (tmp_path / "ota" / "rtd-test" / "manifest.json").write_text('{"build": 3}')
    (tmp_path / "private.bin").write_bytes(b"not a release")
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_logger_gets_its_release_without_a_login(client):
    assert client.get("/ota/rtd-test/manifest.json").json() == {"build": 3}
    assert client.get("/ota/files/rtd-n16r8-3-abc.bin").content == b"image"


def test_logger_without_a_release_gets_404(client):
    assert client.get("/ota/rtd-other/manifest.json").status_code == 404


def test_nothing_outside_the_release_folder_is_served(client):
    for url in ("/ota/files/..%2Fprivate.bin", "/ota/files/%2E%2E%2Fprivate.bin", "/ota/..%2F/manifest.json",
                "/ota/files/missing.bin"):
        assert client.get(url).status_code in (401, 404), url


def test_the_open_paths_do_not_open_the_dashboard(client):
    assert client.get("/api/devices").status_code == 401
    assert client.get("/ota/../api/devices").status_code == 401
