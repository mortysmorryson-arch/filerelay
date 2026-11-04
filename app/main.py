from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import httpx
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse

MAX_FILE_BYTES = 200 * 1024 * 1024  # 200 MiB
CHUNK_SIZE = 1024 * 1024
ROOT = Path(__file__).resolve().parent.parent


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def connect(db_path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init_db(db_path: Path) -> None:
    with connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, filename TEXT NOT NULL, sha256 TEXT NOT NULL, expires_at TEXT NOT NULL)")


def safe_filename(filename: str | None) -> str:
    name = (filename or "file").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name).strip(" .")[:180]
    return name or "file"


def check_token(expected: str, supplied: str | None) -> None:
    if expected and not hmac.compare_digest(expected.encode("utf-8"), (supplied or "").encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing token")


def cleanup_expired(db_path: Path, relay_dir: Path) -> None:
    # Keep metadata as a tombstone so expired URLs consistently return 410.
    with connect(db_path) as db:
        rows = db.execute("SELECT id FROM files WHERE expires_at <= ?", (iso(now()),)).fetchall()
    for row in rows:
        (relay_dir / row["id"]).unlink(missing_ok=True)


def read_watchdog(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as file:
        document = yaml.safe_load(file) or {}
    if not isinstance(document, dict) or not isinstance(document.get("services", []), list):
        raise ValueError("watchdog.yml must contain a services list")
    result = []
    for item in document.get("services", []):
        if not isinstance(item, dict) or not isinstance(item.get("service"), str) or not item["service"].strip() or not isinstance(item.get("url"), str) or not item["url"].startswith(("http://", "https://")):
            raise ValueError("Each watchdog service needs a nonempty service and an http(s) url")
        try:
            url = httpx.URL(item["url"])
            if not url.host:
                raise ValueError("URL host is missing")
        except (httpx.InvalidURL, ValueError) as exc:
            raise ValueError("Invalid watchdog URL") from exc
        if any(existing["service"] == item["service"] for existing in result):
            raise ValueError("Watchdog service names must be unique")
        result.append({"service": item["service"], "url": item["url"]})
    return result


async def check_services(app: FastAPI) -> None:
    async def check(client: httpx.AsyncClient, item: dict[str, str]) -> dict:
        try:
            response = await client.get(item["url"])
            ok = 200 <= response.status_code < 400
        except httpx.HTTPError:
            ok = False
        return {"service": item["service"], "ok": ok, "checked_at": iso(now())}

    async with httpx.AsyncClient(timeout=5, follow_redirects=True) as client:
        app.state.statuses = await asyncio.gather(*(check(client, item) for item in app.state.services))


async def maintenance(app: FastAPI) -> None:
    while True:
        try:
            await asyncio.to_thread(cleanup_expired, app.state.db_path, app.state.relay_dir)
            await check_services(app)
        except Exception:
            app.state.logger.exception("Maintenance failed; will retry")
        await asyncio.sleep(60)


def create_app(data_dir: Path | None = None, watchdog_path: Path | None = None, token: str | None = None) -> FastAPI:
    import logging

    load_dotenv(ROOT / ".env", override=False)
    data_dir = Path(data_dir) if data_dir is not None else Path(os.getenv("FILE_RELAY_DATA_DIR", str(ROOT / "data")))
    watchdog_path = Path(watchdog_path) if watchdog_path is not None else ROOT / "watchdog.yml"
    configured_token = os.getenv("RELAY_UPLOAD_TOKEN", "") if token is None else token

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.relay_dir.mkdir(parents=True, exist_ok=True)
        init_db(app.state.db_path)
        app.state.services = read_watchdog(watchdog_path)
        app.state.statuses = [{"service": item["service"], "ok": None, "checked_at": None} for item in app.state.services]
        task = asyncio.create_task(maintenance(app))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="file-relay", lifespan=lifespan)
    app.state.relay_dir = data_dir / "relay"
    app.state.db_path = data_dir / "relay.sqlite3"
    app.state.token = configured_token
    app.state.max_file_bytes = MAX_FILE_BYTES
    app.state.logger = logging.getLogger("file-relay")

    @app.post("/upload", status_code=201)
    async def upload(request: Request, file: Annotated[UploadFile, File()], ttl_hours: Annotated[int, Form(ge=1, le=168)] = 24, authorization: Annotated[str | None, Header()] = None):
        supplied = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
        check_token(app.state.token, supplied)
        file_id = secrets.token_urlsafe(12)
        destination = app.state.relay_dir / file_id
        temp = app.state.relay_dir / (file_id + ".tmp")
        digest = hashlib.sha256()
        size = 0
        try:
            with temp.open("xb") as output:
                while chunk := await file.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > app.state.max_file_bytes:
                        raise HTTPException(status_code=413, detail="File exceeds 200 MiB")
                    digest.update(chunk)
                    output.write(chunk)
            expires_at = iso(now() + timedelta(hours=ttl_hours))
            temp.replace(destination)
            try:
                with connect(app.state.db_path) as db:
                    db.execute("INSERT INTO files VALUES (?, ?, ?, ?)", (file_id, safe_filename(file.filename), digest.hexdigest(), expires_at))
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        finally:
            temp.unlink(missing_ok=True)
            await file.close()
        return {"id": file_id, "url": str(request.url_for("download", file_id=file_id)), "sha256": digest.hexdigest(), "expires_at": expires_at}

    @app.get("/dl/{file_id}", name="download")
    async def download(file_id: str):
        with connect(app.state.db_path) as db:
            row = db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="File not found")
        if datetime.fromisoformat(row["expires_at"]) <= now():
            raise HTTPException(status_code=410, detail="File expired")
        path = app.state.relay_dir / row["id"]
        if not path.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        return FileResponse(path, filename=row["filename"], media_type="application/octet-stream")

    @app.delete("/dl/{file_id}", status_code=204)
    async def delete(file_id: str, token: Annotated[str | None, Query()] = None):
        check_token(app.state.token, token)
        with connect(app.state.db_path) as db:
            row = db.execute("SELECT id FROM files WHERE id = ?", (file_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="File not found")
            (app.state.relay_dir / row["id"]).unlink(missing_ok=True)
            db.execute("DELETE FROM files WHERE id = ?", (file_id,))

    @app.get("/status")
    async def status():
        return app.state.statuses

    return app


app = create_app()
