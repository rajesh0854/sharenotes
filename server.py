#!/usr/bin/env python3
"""
ShareNotes - Ultra-lightweight, zero-dependency LAN Live Notepad & File Hub.
Built on Python 3.14 asyncio + sqlite3 (WAL) + Server-Sent Events (SSE).
"""

import argparse
import asyncio
import datetime
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import uuid
import zipfile
import zlib
from pathlib import Path

import qr
from transfer import CHUNK_SIZE, PART_SIZE, HttpError, Uploads, disk_error, disk_name

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("SHARE_DATA_DIR", BASE_DIR / "data"))
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "share.db"

MAX_JSON_BODY = 10 * 1024 * 1024  # 10 MB max for JSON note/clip payloads
MAX_DRAIN = 8 * 1024 * 1024  # unread request body we will skip to keep a connection open
IDLE_TIMEOUT = 75  # seconds an unused connection stays open
BODY_TIMEOUT = 60  # seconds an upload may stall before it is dropped
SHARE_PIN = os.environ.get("SHARE_PIN", "").strip()
START_TIME = time.time()
SPEED_BLOCK = os.urandom(CHUNK_SIZE)  # random, so nothing on the way can compress it


# ---------------------------------------------------------------------------
# Database Layer (SQLite WAL)
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, db_path: Path):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        FILES_DIR.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self):
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS clips (
                    id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    sender TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    stored_name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mime TEXT NOT NULL,
                    sender TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS upload_keys (key TEXT PRIMARY KEY, file_id TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS upload_keys_file ON upload_keys (file_id);
                """
            )
            cur = self.conn.execute("SELECT COUNT(*) AS c FROM notes")
            if cur.fetchone()["c"] == 0:
                now = time.time()
                self.conn.execute(
                    "INSERT INTO notes (id, title, content, version, updated_at, created_at) VALUES (?, ?, ?, 1, ?, ?)",
                    (
                        "main",
                        "Main Pad",
                        "Welcome to ShareNotes!\n\nType or paste anything here — it syncs live across all devices on your Wi-Fi.\nDrag & drop files anywhere on the page or press Ctrl+V to paste screenshots.",
                        now,
                        now,
                    ),
                )

    # Notes
    def list_notes(self):
        rows = self.conn.execute(
            "SELECT id, title, content, version, updated_at, created_at FROM notes ORDER BY CASE WHEN id='main' THEN 0 ELSE 1 END, created_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_note(self, note_id: str):
        row = self.conn.execute(
            "SELECT id, title, content, version, updated_at, created_at FROM notes WHERE id = ?",
            (note_id,),
        ).fetchone()
        return dict(row) if row else None

    def create_note(self, title: str, content: str = ""):
        note_id = uuid.uuid4().hex[:10]
        now = time.time()
        title = (title or "Untitled").strip()[:80]
        with self.conn:
            self.conn.execute(
                "INSERT INTO notes (id, title, content, version, updated_at, created_at) VALUES (?, ?, ?, 1, ?, ?)",
                (note_id, title, content, now, now),
            )
        return self.get_note(note_id)

    def update_note(
        self, note_id: str, title: str | None = None, content: str | None = None, base_version: int | None = None
    ):
        existing = self.get_note(note_id)
        if not existing:
            return None
        if title is None and content == existing["content"]:
            return existing
        if content is not None and base_version is not None and base_version != existing["version"]:
            raise HttpError(409, "Someone else changed this note", note=existing)
        new_title = existing["title"] if title is None else (title.strip()[:80] or existing["title"])
        new_content = existing["content"] if content is None else content
        new_ver = existing["version"] + 1
        now = time.time()
        with self.conn:
            self.conn.execute(
                "UPDATE notes SET title = ?, content = ?, version = ?, updated_at = ? WHERE id = ?",
                (new_title, new_content, new_ver, now, note_id),
            )
        return self.get_note(note_id)

    def delete_note(self, note_id: str):
        if note_id == "main":
            return False
        with self.conn:
            cur = self.conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            return cur.rowcount > 0

    # Clips
    def list_clips(self, limit: int = 100):
        rows = self.conn.execute(
            "SELECT id, content, sender, created_at FROM clips ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def create_clip(self, content: str, sender: str = ""):
        clip_id = uuid.uuid4().hex[:10]
        now = time.time()
        with self.conn:
            self.conn.execute(
                "INSERT INTO clips (id, content, sender, created_at) VALUES (?, ?, ?, ?)",
                (clip_id, content, sender[:64], now),
            )
        return {"id": clip_id, "content": content, "sender": sender[:64], "created_at": now}

    def delete_clip(self, clip_id: str):
        with self.conn:
            cur = self.conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
            return cur.rowcount > 0

    def clear_clips(self):
        with self.conn:
            self.conn.execute("DELETE FROM clips")

    # Files
    def list_files(self):
        rows = self.conn.execute(
            "SELECT id, name, stored_name, size, mime, sender, created_at FROM files ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_file(self, file_id: str):
        row = self.conn.execute(
            "SELECT id, name, stored_name, size, mime, sender, created_at FROM files WHERE id = ?",
            (file_id,),
        ).fetchone()
        return dict(row) if row else None

    def add_file(self, file_id: str, name: str, stored_name: str, size: int, mime: str, sender: str = ""):
        now = time.time()
        with self.conn:
            self.conn.execute(
                "INSERT INTO files (id, name, stored_name, size, mime, sender, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (file_id, name, stored_name, size, mime, sender[:64], now),
            )
        return self.get_file(file_id)

    def files_in(self, folder: str = ""):
        """Files shared as part of `folder`, or all of them."""
        return [f for f in self.list_files() if not folder or f["name"].startswith(folder.rstrip("/") + "/")]

    def delete_files(self, records: list[dict]):
        for rec in records:
            try:
                (FILES_DIR / rec["stored_name"]).unlink(missing_ok=True)
            except OSError:
                pass
        with self.conn:
            for sql in ("DELETE FROM files WHERE id = ?", "DELETE FROM upload_keys WHERE file_id = ?"):
                self.conn.executemany(sql, [(rec["id"],) for rec in records])

    # Which upload produced which file, so repeating an upload makes no copy
    def remember_key(self, key: str, file_id: str):
        if key:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO upload_keys VALUES (?, ?)", (key, file_id))

    def file_for_key(self, key: str):
        row = self.conn.execute("SELECT file_id FROM upload_keys WHERE key = ?", (key,)).fetchone()
        return self.get_file(row["file_id"]) if row else None

    def storage_stats(self):
        row = self.conn.execute("SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) AS total_bytes FROM files").fetchone()
        return {"file_count": row["count"], "total_bytes": row["total_bytes"]}


# ---------------------------------------------------------------------------
# SSE Broadcaster
# ---------------------------------------------------------------------------
class EventHub:
    def __init__(self):
        self.clients: dict[asyncio.Queue, tuple[str, asyncio.StreamWriter]] = {}

    def subscribe(self, client_id: str, writer: asyncio.StreamWriter) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.clients[q] = (client_id, writer)
        self.broadcast("peers", {"count": len(self.clients)})
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self.clients.pop(q, None)
        self.broadcast("peers", {"count": len(self.clients)})

    def broadcast(self, event: str, data: dict, skip: str = ""):
        payload = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode("utf-8")
        for q, (client_id, writer) in list(self.clients.items()):
            if skip and client_id == skip:
                continue
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # Too far behind: hang up. The page reconnects by itself and reloads everything.
                self.clients.pop(q, None)
                writer.transport.abort()


class PinGuard:
    """Checks the PIN and slows down guessing: five free tries, then ever longer waits."""

    def __init__(self, port: int):
        self.cookie = f"sharenotes_{port}"
        self.failures: dict[str, tuple[int, float]] = {}
        self.token = ""
        if SHARE_PIN:
            path = DATA_DIR / "secret"
            if not path.exists():
                with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                    f.write(secrets.token_hex(32))
            self.token = hmac.new(path.read_bytes(), SHARE_PIN.encode(), "sha256").hexdigest()

    def try_pin(self, ip: str, pin: str) -> bool:
        count, wait_until = self.failures.get(ip, (0, 0.0))
        wait = wait_until - time.monotonic()
        if wait > 0:
            raise HttpError(429, f"Too many wrong PINs. Try again in {int(wait) + 1} s")
        if hmac.compare_digest(pin.encode(), SHARE_PIN.encode()):
            self.failures.pop(ip, None)
            return True
        count += 1
        pause = min(300, 5 * 2 ** (count - 5)) if count >= 5 else 0
        self.failures[ip] = (count, time.monotonic() + pause)
        return False

    def allows(self, headers: dict[str, str], ip: str) -> bool:
        if not SHARE_PIN:
            return True
        found = re.search(rf"(?:^|;)\s*{self.cookie}=([0-9a-f]+)", headers.get("cookie", ""))
        if found and hmac.compare_digest(found[1], self.token):
            return True
        return "x-share-pin" in headers and self.try_pin(ip, headers["x-share-pin"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _link_rank(iface: str) -> int:
    """Cable first, then Wi-Fi, then virtual networks such as Docker or a VPN."""
    sysfs = Path("/sys/class/net") / iface
    if not (sysfs / "device").exists():
        return 2
    return 1 if (sysfs / "wireless").exists() else 0


def detect_lan_ips() -> list[str]:
    """This computer's LAN addresses, fastest kind of link first."""
    found: list[tuple[int, str]] = []
    try:
        out = subprocess.check_output(
            [shutil.which("ip") or "/usr/sbin/ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        for iface, ip in re.findall(r"^\d+:\s+([^\s@]+)\S*\s+inet\s+([\d.]+)", out, re.M):
            found.append((_link_rank(iface), ip))
    except Exception:
        pass
    if not found:  # macOS: ask the routing table (no packet is sent)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                found.append((0, s.getsockname()[0]))
        except OSError:
            pass
    ips = [ip for _, ip in sorted(found, key=lambda f: f[0]) if not ip.startswith("127.")]
    return list(dict.fromkeys(ips)) or ["127.0.0.1"]


def sanitize_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]+", "_", name)
    return name[:180] or "unnamed_file"


def clean_text(text: str) -> str:
    return text.encode("utf-8", "replace").decode()  # no broken characters: SQLite refuses them


def clean_path(name: str) -> str:
    """A display name that may keep its folders ("photos/trip/a.jpg") but can never leave them."""
    parts = [p.strip() for p in clean_text(name).replace("\\", "/").split("/")]
    parts = [sanitize_filename(p) for p in parts if p not in ("", ".", "..")]
    return "/".join(parts[-20:]) or "unnamed_file"


def clean_mime(mime: str, name: str) -> str:
    mime = (mime or "").split(";")[0].strip().lower()
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime) or mime == "application/octet-stream":
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return mime


HTTP_STATUS = {
    200: "OK",
    201: "Created",
    206: "Partial Content",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    409: "Conflict",
    411: "Length Required",
    413: "Payload Too Large",
    416: "Range Not Satisfiable",
    422: "Unprocessable Content",
    429: "Too Many Requests",
    500: "Internal Server Error",
    507: "Insufficient Storage",
}


class Request:
    """One HTTP request on a connection that is reused for many."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer
        peer = writer.get_extra_info("peername")
        self.ip = peer[0] if peer else "unknown"
        self.method = self.path = ""
        self.query: dict[str, list[str]] = {}
        self.headers: dict[str, str] = {}
        self.unread = 0  # request body bytes not read yet
        self.keep = False  # keep the connection open afterwards
        self.sent = False  # response headers are already out
        self.expects_continue = False

    async def parse(self) -> bool:
        """Read the request line and headers. False means the client is done with the connection."""
        line = await asyncio.wait_for(self.reader.readline(), IDLE_TIMEOUT)
        if not line:
            return False
        parts = line.decode("latin-1").split()
        if len(parts) != 3:
            raise HttpError(400, "Malformed request")
        self.method = parts[0].upper()
        while True:
            line = await asyncio.wait_for(self.reader.readline(), 15)
            if line in (b"\r\n", b"\n"):
                break
            if not line or len(self.headers) > 100:
                raise HttpError(400, "Malformed headers")
            k, _, v = line.decode("latin-1").partition(":")
            self.headers[k.strip().lower()] = v.strip()

        url = urllib.parse.urlsplit(parts[1])
        self.path = urllib.parse.unquote(url.path)
        self.query = urllib.parse.parse_qs(url.query)
        if "transfer-encoding" in self.headers:
            raise HttpError(411, "Content-Length header required")
        try:
            self.unread = max(0, int(self.headers.get("content-length", "0")))
        except ValueError:
            raise HttpError(400, "Bad Content-Length")
        self.expects_continue = self.headers.get("expect", "").lower() == "100-continue"
        self.keep = parts[2] == "HTTP/1.1" and "close" not in self.headers.get("connection", "").lower()
        return True

    async def read(self, limit: int) -> bytes:
        """Read up to `limit` bytes of the body, failing if the client stalls or leaves."""
        if self.expects_continue:
            self.expects_continue = False
            self.writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        chunk = await asyncio.wait_for(self.reader.read(min(limit, self.unread)), BODY_TIMEOUT)
        if not chunk:
            raise ConnectionResetError("Client disconnected during upload")
        self.unread -= len(chunk)
        return chunk

    async def json(self) -> dict:
        if not 0 < self.unread <= MAX_JSON_BODY:
            raise HttpError(400, "Invalid JSON")
        body = bytearray()
        while self.unread:
            body += await self.read(CHUNK_SIZE)
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise HttpError(400, "Invalid JSON")
        return data

    async def drain_body(self):
        """Skip a body nobody read, so the client sees our answer and the connection stays usable."""
        if self.expects_continue:  # the client is still waiting for permission to send
            self.keep = False
            return
        budget = MAX_DRAIN
        while self.unread and budget > 0:
            budget -= len(await self.read(CHUNK_SIZE))
        if self.unread:
            self.keep = False

    async def start(self, status: int, headers: dict[str, str]):
        if self.expects_continue or self.unread > MAX_DRAIN:
            self.keep = False
        self.sent = True
        lines = [f"HTTP/1.1 {status} {HTTP_STATUS.get(status, 'OK')}"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        lines.append(f"Connection: {'keep-alive' if self.keep else 'close'}")
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))

    async def send(self, status: int, body: bytes = b"", mime: str = "text/plain; charset=utf-8", **headers):
        head = {"Content-Type": mime, "Content-Length": str(len(body)), "Cache-Control": "no-store"}
        head.update({k.replace("_", "-"): v for k, v in headers.items()})
        await self.start(status, head)
        self.writer.write(body)
        await self.writer.drain()

    async def send_json(self, status: int, data: dict):
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        await self.send(status, body, "application/json; charset=utf-8")


class ZipPipe:
    """A write-only file for zipfile: collects its output until it is sent."""

    def __init__(self):
        self.data = bytearray()

    def write(self, data) -> int:
        self.data += data
        return len(data)

    def flush(self):
        pass

    def take(self) -> bytes:
        data = bytes(self.data)
        self.data.clear()
        return data


def parse_range(spec: str, size: int) -> tuple[int, int] | None:
    """Return (start, end) inclusive for a single "bytes=" range, or None if it cannot be served."""
    first, _, last = spec[6:].split(",")[0].strip().partition("-")
    try:
        if first:
            start, end = int(first), int(last) if last else size - 1
        else:
            start, end = max(0, size - int(last)), size - 1
    except ValueError:
        return None
    end = min(end, size - 1)
    return (start, end) if 0 <= start <= end else None


# ---------------------------------------------------------------------------
# Async HTTP Server
# ---------------------------------------------------------------------------
class ShareServer:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.store = Store(DB_PATH)
        self.hub = EventHub()
        self.guard = PinGuard(port)
        self.uploads = Uploads(self.store.conn, FILES_DIR, self._file_ready, self._upload_changed)
        self.connections: set[asyncio.StreamWriter] = set()

    def _file_ready(self, up) -> dict:
        """Register a finished upload and tell every device about it."""
        rec = self.store.get_file(up.id) or self.store.add_file(
            up.id, up.name, up.stored_name, up.size, up.mime, up.sender
        )
        self.store.remember_key(up.key, up.id)
        self.hub.broadcast("file_added", {"file": rec, "storage": self.store.storage_stats()})
        return rec

    def _upload_changed(self, up):
        if up.state == "cancelled":
            self.hub.broadcast("upload_gone", {"id": up.id})
        else:
            self.hub.broadcast("upload", {"upload": up.public()})

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.connections.add(writer)
        try:
            while True:
                req = Request(reader, writer)
                try:
                    if not await req.parse():
                        break
                    await self._route(req)
                except HttpError as exc:
                    if req.sent:
                        break
                    await req.send_json(exc.status, exc.body)
                await req.drain_body()
                if not req.keep:
                    break
        except (asyncio.TimeoutError, ConnectionError):
            pass
        except Exception as exc:
            print(f"[ERROR] {req.ip} {req.method} {req.path}: {exc!r}", file=sys.stderr, flush=True)
            if not req.sent:
                try:
                    req.keep = False
                    await req.send_json(500, {"error": "Internal server error"})
                except Exception:
                    pass
        finally:
            self.connections.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _route(self, req: Request):
        method, path = req.method, req.path

        # Static files (always accessible so login/PIN screen can load)
        if method == "GET" and not path.startswith("/api/"):
            return await self._serve_static(req)

        # Health endpoint (unauthenticated for share.sh)
        if method == "GET" and path == "/api/health":
            return await req.send_json(200, {"status": "ok", "uptime": round(time.time() - START_TIME, 1)})

        # Other websites open in the same browser must not reach this server
        origin = req.headers.get("origin", "")
        if origin and method != "GET" and urllib.parse.urlsplit(origin).netloc != req.headers.get("host"):
            raise HttpError(403, "Request came from another site")

        if method == "POST" and path == "/api/login":
            if SHARE_PIN and not self.guard.try_pin(req.ip, str((await req.json()).get("pin", ""))):
                raise HttpError(401, "Incorrect PIN")
            cookie = f"{self.guard.cookie}={self.guard.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=7776000"
            return await req.send(200, b"{}", "application/json", Set_Cookie=cookie)

        # Auth check for all other /api/* routes
        if not self.guard.allows(req.headers, req.ip):
            raise HttpError(401, "PIN required", pin_required=True)

        kind, *rest = path[len("/api/") :].strip("/").split("/")
        route = f"{method} {kind}" + ("/*" * len(rest))

        if route == "GET events":
            return await self._handle_sse(req)
        if route == "GET info":
            return await self._handle_info(req)

        if route == "GET speed":
            return await self._handle_speed_download(req)
        if route == "POST speed":
            while req.unread:
                await req.read(CHUNK_SIZE)
            return await req.send_json(200, {})

        if route == "POST report":  # a page tells what went wrong on its device
            text = str((await req.json()).get("text", ""))[:300]
            print(f"[PAGE {time.strftime('%H:%M:%S')}] {req.ip}: {text!r}", file=sys.stderr, flush=True)
            return await req.send_json(200, {})

        # --- Notes ---
        if route == "GET notes":
            return await req.send_json(200, {"notes": self.store.list_notes()})
        if route == "POST notes":
            data = await req.json()
            note = self.store.create_note(data.get("title", "New Note"), data.get("content", ""))
            self.hub.broadcast("note_created", {"note": note, "client_id": data.get("client_id", "")})
            return await req.send_json(201, {"note": note})
        if route == "PUT notes/*":
            data = await req.json()
            client, title = str(data.get("client_id", "")), data.get("title")
            note = self.store.update_note(rest[0], title, data.get("content"), data.get("base_version"))
            if not note:
                raise HttpError(404, "Note not found")
            # The device that typed it already has the text; a new title goes to everyone.
            self.hub.broadcast(
                "note_updated", {"note": note, "client_id": client}, skip=client if title is None else ""
            )
            if "base_version" in data:
                note = {k: v for k, v in note.items() if k != "content"}
            return await req.send_json(200, {"note": note})
        if route == "DELETE notes/*":
            if not self.store.delete_note(rest[0]):
                raise HttpError(400, "Cannot delete note")
            self.hub.broadcast("note_deleted", {"id": rest[0]})
            return await req.send_json(200, {"deleted": rest[0]})

        # --- Quick Clips ---
        if route == "GET clips":
            return await req.send_json(200, {"clips": self.store.list_clips()})
        if route == "POST clips":
            data = await req.json()
            if not str(data.get("content", "")).strip():
                raise HttpError(400, "Empty clip")
            clip = self.store.create_clip(str(data["content"]), str(data.get("sender") or req.ip))
            self.hub.broadcast("clip_created", {"clip": clip})
            return await req.send_json(201, {"clip": clip})
        if route == "DELETE clips":
            self.store.clear_clips()
            self.hub.broadcast("clips_cleared", {})
            return await req.send_json(200, {"cleared": True})
        if route == "DELETE clips/*":
            if not self.store.delete_clip(rest[0]):
                raise HttpError(404, "Clip not found")
            self.hub.broadcast("clip_deleted", {"id": rest[0]})
            return await req.send_json(200, {"deleted": rest[0]})

        # --- Files ---
        if route == "GET files":
            return await req.send_json(200, {"files": self.store.list_files(), "storage": self.store.storage_stats()})
        if route == "PUT files":
            return await self._handle_small_upload(req)
        if route == "GET files/*":
            return await self._handle_file_download(req, rest[0])
        if route in ("DELETE files", "DELETE files/*"):
            if rest:
                doomed = [f for f in [self.store.get_file(rest[0])] if f]
            else:
                doomed = self.store.files_in(req.query.get("folder", [""])[0])
            if rest and not doomed:
                raise HttpError(404, "File not found")
            self.store.delete_files(doomed)
            ids = [f["id"] for f in doomed]
            self.hub.broadcast("files_deleted", {"ids": ids, "storage": self.store.storage_stats()})
            return await req.send_json(200, {"deleted": ids})
        if route == "GET zip":
            return await self._handle_zip(req, req.query.get("folder", [""])[0].strip("/"))

        # --- Resumable uploads ---
        if route == "GET uploads":
            return await req.send_json(200, {"uploads": [u.public() for u in self.uploads.active.values()]})
        if route == "POST uploads":
            return await self._handle_upload_start(req)
        if route == "PUT uploads/*/*":
            return await self._handle_upload_part(req, rest[0], rest[1])
        if route == "GET uploads/*":  # which parts are here, or the finished file
            up = self.uploads.active.get(rest[0])
            rec = None if up else self.store.get_file(rest[0])
            if not up and not rec:
                raise HttpError(404, "Upload not found")
            return await req.send_json(200, {"have": [n for n, d in enumerate(up.done) if d] if up else [], "file": rec})
        if route == "DELETE uploads/*":
            if not self.uploads.cancel(rest[0]):
                raise HttpError(404, "Upload not found")
            return await req.send_json(200, {"deleted": rest[0]})

        raise HttpError(404, "Not found")

    async def _handle_info(self, req: Request):
        ips = detect_lan_ips()
        urls = [f"http://{ip}:{self.port}" for ip in ips]
        try:
            qr_svg = qr.make_svg(urls[0])
        except Exception:
            qr_svg = ""
        await req.send_json(
            200,
            {
                "hostname": socket.gethostname(),
                "port": self.port,
                "ips": ips,
                "urls": urls,
                "on_host": req.ip.startswith("127.") or req.ip in ips,
                "qr_svg": qr_svg,
                "peers": len(self.hub.clients),
                "pin_enabled": bool(SHARE_PIN),
                "storage": self.store.storage_stats(),
            },
        )

    async def _handle_speed_download(self, req: Request):
        try:
            left = min(64 * 1024 * 1024, max(0, int(req.query["bytes"][0])))
        except (KeyError, ValueError):
            raise HttpError(400, "bytes=N required")
        await req.start(
            200,
            {"Content-Type": "application/octet-stream", "Content-Length": str(left), "Cache-Control": "no-store"},
        )
        while left > 0:
            req.writer.write(SPEED_BLOCK[:left])
            await req.writer.drain()
            left -= CHUNK_SIZE

    async def _handle_sse(self, req: Request):
        req.keep = False
        await req.start(200, {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        writer = req.writer
        q = self.hub.subscribe(req.query.get("client", [""])[0], writer)
        gone = asyncio.create_task(req.reader.read(1))  # ends as soon as the browser hangs up
        try:
            while not gone.done():
                message = asyncio.create_task(q.get())
                await asyncio.wait({message, gone}, timeout=20.0, return_when=asyncio.FIRST_COMPLETED)
                if message.done():
                    writer.write(message.result())
                else:
                    message.cancel()
                    writer.write(b"event: ping\ndata: {}\n\n")
                await writer.drain()
        finally:
            gone.cancel()
            await asyncio.gather(gone, return_exceptions=True)
            self.hub.unsubscribe(q)

    async def _handle_upload_start(self, req: Request):
        data = await req.json()
        size = data.get("size")
        if not isinstance(size, int) or size <= 0:
            raise HttpError(400, "File size required")
        name = clean_path(str(data.get("name", "")))
        key = clean_text(str(data.get("key", "")))[:1000]
        if data.get("skip_existing") and (known := self.store.file_for_key(key)):
            return await req.send_json(200, {"file": known})
        up, _ = self.uploads.start(
            key, name, clean_mime(str(data.get("mime", "")), name), size, req.ip
        )
        have = [n for n in range(up.parts) if up.done[n]]
        await req.send_json(200, {"id": up.id, "part_size": PART_SIZE, "have": have})

    async def _handle_upload_part(self, req: Request, upload_id: str, part: str):
        up = self.uploads.active.get(upload_id)
        rec = None
        if up:
            try:
                n = int(part)
                crc = int(req.headers["x-crc32"], 16) if "x-crc32" in req.headers else None
            except ValueError:
                raise HttpError(400, "Bad part number or checksum")
            gzipped = req.headers.get("content-encoding") == "gzip"
            rec = await self.uploads.receive_part(up, n, req.unread, crc, gzipped, req.read)
        if not up or up.state == "finished":
            rec = rec or self.store.get_file(upload_id)  # a retry after the last answer got lost
            if not rec:
                raise HttpError(404, "Upload not found")
        await req.send_json(200, {"file": rec})

    async def _handle_small_upload(self, req: Request):
        """Whole file in one request: used for small files and by curl."""
        if "content-length" not in req.headers:
            raise HttpError(411, "Content-Length header required")
        key = urllib.parse.unquote(req.headers.get("x-upload-key", ""))[:1000]
        if known := self.store.file_for_key(key):
            return await req.send_json(201, {"file": known})

        size = req.unread
        name = clean_path(urllib.parse.unquote(req.headers.get("x-file-name", "upload.bin")))
        mime = clean_mime(req.headers.get("content-type", ""), name)
        sender = urllib.parse.unquote(req.headers.get("x-sender", req.ip))
        self.uploads.check_space(size)

        file_id = uuid.uuid4().hex[:12]
        stored_name = disk_name(file_id, name)
        temp = FILES_DIR / f"{file_id}.part"
        check = 0
        try:
            with open(temp, "wb") as f:
                while req.unread:
                    chunk = await req.read(CHUNK_SIZE)
                    check = zlib.crc32(chunk, check)
                    f.write(chunk)
            if "x-crc32" in req.headers and req.headers["x-crc32"] != f"{check:08x}":
                raise HttpError(422, "File arrived damaged, send it again")
            os.rename(temp, FILES_DIR / stored_name)
        except OSError as exc:
            raise disk_error(exc)
        finally:
            temp.unlink(missing_ok=True)

        rec = self.store.add_file(file_id, name, stored_name, size, mime, sender)
        self.store.remember_key(key, file_id)
        self.hub.broadcast("file_added", {"file": rec, "storage": self.store.storage_stats()})
        await req.send_json(201, {"file": rec})

    async def _handle_file_download(self, req: Request, file_id: str):
        """Send a file. One that is still being uploaded is passed on as its parts arrive."""
        up = self.uploads.active.get(file_id)
        rec = up.public() if up else self.store.get_file(file_id)
        if not rec:
            raise HttpError(404, "File not found")
        try:
            # Unbuffered: read-ahead could pick up a part that has not arrived yet.
            f = open(up.path if up else FILES_DIR / rec["stored_name"], "rb", buffering=0)
        except OSError:
            raise HttpError(404, "File missing on disk")
        with f:
            await self._send_file(req, f, rec, os.fstat(f.fileno()).st_size, up)

    async def _handle_zip(self, req: Request, folder: str):
        """Stream several files as one zip, without a temporary copy and without compressing."""
        files = self.store.files_in(folder)
        if not files:
            raise HttpError(404, "Nothing to download")
        name = f"{os.path.basename(folder) or 'ShareNotes'}.zip"
        await req.start(
            200,
            {
                "Content-Type": "application/zip",
                "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}",
                "Transfer-Encoding": "chunked",
            },
        )
        pipe = ZipPipe()

        async def push():
            if data := pipe.take():
                req.writer.write(b"%x\r\n%b\r\n" % (len(data), data))
                await req.writer.drain()

        used: set[str] = set()
        with zipfile.ZipFile(pipe, "w", zipfile.ZIP_STORED) as archive:
            for rec in files:
                try:
                    source = open(FILES_DIR / rec["stored_name"], "rb")
                except OSError:
                    continue
                stem, ext = os.path.splitext(rec["name"])
                entry, n = rec["name"], 2
                while entry in used:  # the same name can be shared twice
                    entry, n = f"{stem} ({n}){ext}", n + 1
                used.add(entry)
                info = zipfile.ZipInfo(entry, time.localtime(rec["created_at"])[:6])
                info.external_attr = 0o644 << 16
                with source, archive.open(info, "w", force_zip64=rec["size"] > 2**31 - 1) as out:
                    while chunk := source.read(CHUNK_SIZE):
                        out.write(chunk)
                        await push()
        await push()
        req.writer.write(b"0\r\n\r\n")
        await req.writer.drain()

    async def _send_file(self, req: Request, f, rec: dict, size: int, up=None):
        """Send a file or one range of it. The ETag lets browsers resume a broken download."""
        etag = f'"{rec["id"]}-{size}"'
        start, end, status = 0, size - 1, 200
        spec = req.headers.get("range", "")
        if spec.startswith("bytes=") and req.headers.get("if-range", etag) == etag:
            span = parse_range(spec, size)
            if not span:
                return await req.send(416, Content_Range=f"bytes */{size}")
            (start, end), status = span, 206

        inline = req.query.get("inline", ["0"])[0] == "1"
        name = os.path.basename(rec["name"])
        left = end - start + 1
        headers = {
            "Content-Type": rec["mime"],
            "Content-Length": str(left),
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; "
            f"filename=\"{name.encode('ascii', 'replace').decode()}\"; filename*=UTF-8''{urllib.parse.quote(name)}",
        }
        headers["X-Content-Type-Options"] = "nosniff"
        if inline:  # a shared HTML or SVG file must not run scripts as part of this page
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        await req.start(status, headers)
        f.seek(start)
        ready = size if up is None else 0  # everything before this offset has arrived
        while left > 0:
            at = end + 1 - left
            if at >= ready:
                ready = await up.wait_for(at)
            chunk = f.read(min(CHUNK_SIZE, left, ready - at))
            if not chunk:
                raise ConnectionResetError("File got shorter while sending")
            req.writer.write(chunk)
            await req.writer.drain()
            left -= len(chunk)

    async def _serve_static(self, req: Request):
        target = (STATIC_DIR / (req.path.lstrip("/") or "index.html")).resolve()
        if not target.is_relative_to(STATIC_DIR) or not target.is_file():
            return await req.send(404, b"Not Found")
        mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
            mime += "; charset=utf-8"
        await req.send(200, target.read_bytes(), mime)

    async def housekeeping(self):
        while True:
            await asyncio.sleep(3600)
            self.uploads.sweep()


DISCOVERY_PORT = int(os.environ.get("SHARE_DISCOVERY_PORT", "41234"))
DISCOVERY_MAGIC = b"SHARENOTES_DISCOVER"


class DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, http_port: int):
        self.http_port = http_port
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr):
        if data.strip() != DISCOVERY_MAGIC or not self.transport:
            return
        ips = detect_lan_ips()
        payload = json.dumps(
            {
                "service": "sharenotes",
                "hostname": socket.gethostname(),
                "port": self.http_port,
                "ips": ips,
                "url": f"http://{ips[0]}:{self.http_port}",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            self.transport.sendto(payload, addr)
        except Exception:
            pass


async def run_server(host: str, port: int):
    app = ShareServer(host, port)
    server = await asyncio.start_server(app.handle_client, host, port, limit=CHUNK_SIZE, backlog=512)
    for sock in server.sockets:
        try:  # BBR copes far better with packet loss; available once "share.sh tune" enabled it
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_CONGESTION, b"bbr")
        except (OSError, AttributeError):
            pass
    app.uploads.load()  # only once the port is ours, so a second copy cannot disturb a running one
    loop = asyncio.get_running_loop()

    # Start UDP LAN discovery beacon (non-fatal if port busy)
    udp_transport = None
    try:
        udp_transport, _ = await loop.create_datagram_endpoint(
            lambda: DiscoveryProtocol(port),
            local_addr=("0.0.0.0", DISCOVERY_PORT),
            allow_broadcast=True,
        )
    except OSError:
        pass

    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ips = detect_lan_ips()
    print(f"[{ts}] ShareNotes listening on http://{host}:{port}", flush=True)
    for ip in ips:
        print(f"  -> LAN URL: http://{ip}:{port}", flush=True)
    if SHARE_PIN:
        print("  -> PIN protection: ENABLED", flush=True)

    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    sweeper = asyncio.create_task(app.housekeeping())
    await stop_event.wait()

    # Hang up on everyone right away: live-sync connections would otherwise never end.
    sweeper.cancel()
    server.close()
    if udp_transport:
        udp_transport.close()
    for writer in list(app.connections):
        writer.transport.abort()
    app.uploads.save_all()
    print("[INFO] ShareNotes stopped cleanly.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="ShareNotes LAN Notepad & File Hub")
    parser.add_argument("--host", default=os.environ.get("SHARE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SHARE_PORT", "8080")))
    parser.add_argument("--print-ips", action="store_true", help="Print this computer's LAN addresses and exit")
    args = parser.parse_args()
    if args.print_ips:
        print("\n".join(detect_lan_ips()))
        return
    if os.environ.get("SHARE_DETACH"):
        try:
            os.setsid()  # Ctrl+C in the terminal that started us is not meant for us
        except OSError:
            pass
    asyncio.run(run_server(args.host, args.port))


if __name__ == "__main__":
    main()
