import asyncio
import hashlib
import sqlite3
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import MAX_FILE_BYTES, check_services, cleanup_expired, create_app, iso, now, read_watchdog


@pytest.fixture
def instance(tmp_path):
    app = create_app(tmp_path / "data", tmp_path / "missing.yml", token="")
    with TestClient(app) as client:
        yield app, client


def upload(client, content=b"hello", filename="hello.txt", **kwargs):
    return client.post("/upload", files={"file": (filename, content)}, **kwargs)


def expire(app, file_id):
    with sqlite3.connect(app.state.db_path) as db:
        db.execute("UPDATE files SET expires_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), file_id))


def test_upload_download_sha_and_default_ttl(instance):
    app, client = instance
    response = upload(client, b"hello world")
    assert response.status_code == 201
    result = response.json()
    assert set(result) == {"id", "url", "sha256", "expires_at"}
    assert result["sha256"] == hashlib.sha256(b"hello world").hexdigest()
    assert client.get(result["url"]).content == b"hello world"
    from datetime import datetime
    remaining = datetime.fromisoformat(result["expires_at"]) - now()
    assert timedelta(hours=23, minutes=59) < remaining <= timedelta(hours=24)
    assert (app.state.relay_dir / result["id"]).exists()


def test_expired_is_410_before_and_after_cleanup(instance):
    app, client = instance
    result = upload(client).json()
    expire(app, result["id"])
    assert client.get(result["url"]).status_code == 410
    cleanup_expired(app.state.db_path, app.state.relay_dir)
    assert not (app.state.relay_dir / result["id"]).exists()
    assert client.get(result["url"]).status_code == 410


def test_cleanup_preserves_live_files(instance):
    app, client = instance
    live = upload(client).json()
    stale = upload(client).json()
    expire(app, stale["id"])
    cleanup_expired(app.state.db_path, app.state.relay_dir)
    assert client.get(live["url"]).status_code == 200
    assert not (app.state.relay_dir / stale["id"]).exists()


def test_upload_size_boundary_and_no_partial_file(instance):
    app, client = instance
    assert MAX_FILE_BYTES == 200 * 1024 * 1024
    app.state.max_file_bytes = 10
    assert upload(client, b"x" * 10).status_code == 201
    response = upload(client, b"x" * 11)
    assert response.status_code == 413
    assert not list(app.state.relay_dir.glob("*.tmp"))
    with sqlite3.connect(app.state.db_path) as db:
        assert db.execute("SELECT count(*) FROM files").fetchone()[0] == 1


@pytest.mark.parametrize("ttl,expected", [(0, 422), (1, 201), (168, 201), (169, 422), ("bad", 422)])
def test_ttl_validation(instance, ttl, expected):
    _, client = instance
    assert upload(client, data={"ttl_hours": str(ttl)}).status_code == expected


def test_token_for_upload_and_delete(tmp_path):
    app = create_app(tmp_path / "data", tmp_path / "none", token="secret")
    with TestClient(app) as client:
        assert upload(client).status_code == 401
        assert upload(client, headers={"Authorization": "Bearer wrong"}).status_code == 401
        result = upload(client, headers={"Authorization": "Bearer secret"}).json()
        url = result["url"]
        assert client.delete(url).status_code == 401
        assert client.delete(url, params={"token": "wrong"}).status_code == 401
        assert client.get(url).status_code == 200
        assert client.delete(url, params={"token": "secret"}).status_code == 204
        assert client.get(url).status_code == 404
        assert client.delete(url, params={"token": "secret"}).status_code == 404


def test_delete_without_token_in_local_mode(instance):
    _, client = instance
    result = upload(client).json()
    assert client.delete(result["url"]).status_code == 204
    assert client.get(result["url"]).status_code == 404


def test_safe_filename_is_not_used_as_storage_path(instance):
    app, client = instance
    result = upload(client, filename="../../outside.txt").json()
    assert not (app.state.relay_dir.parent / "outside.txt").exists()
    response = client.get(result["url"])
    assert response.status_code == 200
    assert "outside.txt" in response.headers["content-disposition"]
    assert "../" not in response.headers["content-disposition"]


def test_status_returns_snapshot_and_checks(monkeypatch, tmp_path):
    config = tmp_path / "watchdog.yml"
    config.write_text('services:\n  - service: good\n    url: https://good.test/\n  - service: down\n    url: https://down.test/\n', encoding="utf-8")
    app = create_app(tmp_path / "data", config, token="")
    original = httpx.AsyncClient
    def mock_client(*args, **kwargs):
        async def handler(request):
            if request.url.host == "down.test":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200)
        return original(transport=httpx.MockTransport(handler), **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    with TestClient(app) as client:
        asyncio.run(check_services(app))
        data = client.get("/status").json()
        assert [(s["service"], s["ok"]) for s in data] == [("good", True), ("down", False)]
        assert all(s["checked_at"] for s in data)


def test_empty_status(instance):
    _, client = instance
    assert client.get("/status").json() == []


def test_invalid_config_fails(tmp_path):
    path = tmp_path / "watchdog.yml"
    path.write_text('services:\n - service: bad\n   url: file:///etc/passwd\n', encoding="utf-8")
    with pytest.raises(ValueError):
        read_watchdog(path)


def test_real_200_mib_boundary(tmp_path):
    """Exercise the actual limit, not just the reduced limit used in unit tests."""
    path = tmp_path / "large.bin"
    with path.open("wb") as output:
        output.truncate(MAX_FILE_BYTES + 1)
    app = create_app(tmp_path / "data", tmp_path / "none", token="")
    with TestClient(app) as client:
        with path.open("rb") as file:
            response = client.post("/upload", files={"file": ("large.bin", file)})
        assert response.status_code == 413
        assert list(app.state.relay_dir.iterdir()) == []
        with path.open("r+b") as file:
            file.truncate(MAX_FILE_BYTES)
        with path.open("rb") as file:
            response = client.post("/upload", files={"file": ("large.bin", file)})
        assert response.status_code == 201
        assert response.json()["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
