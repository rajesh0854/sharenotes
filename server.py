#!/usr/bin/env python3
"""
ShareNotes - Ultra-lightweight, zero-dependency LAN Live Notepad & File Hub.
Built on Python 3.14 asyncio + sqlite3 (WAL) + Server-Sent Events (SSE).
"""

import argparse
import asyncio
import datetime
import json
import mimetypes
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

import qr

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("SHARE_DATA_DIR", BASE_DIR / "data"))
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "share.db"

CHUNK_SIZE = 65536  # 64 KB streaming chunks
MAX_JSON_BODY = 10 * 1024 * 1024  # 10 MB max for JSON note/clip payloads
SHARE_PIN = os.environ.get("SHARE_PIN", "").strip()
START_TIME = time.time()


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

    def update_note(self, note_id: str, title: str | None = None, content: str | None = None):
        existing = self.get_note(note_id)
        if not existing:
            return None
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

    def delete_file(self, file_id: str):
        rec = self.get_file(file_id)
        if not rec:
            return False
        fpath = FILES_DIR / rec["stored_name"]
        try:
            if fpath.exists():
                fpath.unlink()
        except OSError:
            pass
        with self.conn:
            self.conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
        return True

    def clear_files(self):
        for rec in self.list_files():
            fpath = FILES_DIR / rec["stored_name"]
            try:
                if fpath.exists():
                    fpath.unlink()
            except OSError:
                pass
        with self.conn:
            self.conn.execute("DELETE FROM files")

    def storage_stats(self):
        row = self.conn.execute("SELECT COUNT(*) AS count, COALESCE(SUM(size), 0) AS total_bytes FROM files").fetchone()
        return {"file_count": row["count"], "total_bytes": row["total_bytes"]}


# ---------------------------------------------------------------------------
# SSE Broadcaster
# ---------------------------------------------------------------------------
class EventHub:
    def __init__(self):
        self.clients: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=128)
        self.clients.add(q)
        self.broadcast("peers", {"count": len(self.clients)})
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self.clients.discard(q)
        self.broadcast("peers", {"count": len(self.clients)})

    def broadcast(self, event: str, data: dict):
        payload = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode("utf-8")
        dead = []
        for q in list(self.clients):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self.clients.discard(q)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def detect_lan_ips() -> list[str]:
    ips: list[str] = []
    # Method 1: ip command (Linux)
    try:
        out = subprocess.check_output(
            ["/usr/sbin/ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        for line in out.splitlines():
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if m:
                ip = m.group(1)
                if not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
    except Exception:
        pass

    # Method 2: UDP socket route probe (no packet sent)
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
        except Exception:
            pass

    if not ips:
        ips.append("127.0.0.1")
    return ips


def sanitize_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]+", "_", name)
    return name[:180] or "unnamed_file"


HTTP_STATUS = {
    200: "OK",
    201: "Created",
    204: "No Content",
    206: "Partial Content",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    416: "Range Not Satisfiable",
    500: "Internal Server Error",
}


async def send_response(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes = b"",
    content_type: str = "application/octet-stream",
    extra_headers: dict[str, str] | None = None,
):
    reason = HTTP_STATUS.get(status, "OK")
    headers = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            headers.append(f"{k}: {v}")
    raw = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + body
    writer.write(raw)
    await writer.drain()


async def send_json(writer: asyncio.StreamWriter, status: int, data: dict | list):
    body = json.dumps(data, separators=(",", ":")).encode("utf-8")
    await send_response(writer, status, body, "application/json; charset=utf-8")


# ---------------------------------------------------------------------------
# Async HTTP Server
# ---------------------------------------------------------------------------
class ShareServer:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.store = Store(DB_PATH)
        self.hub = EventHub()

    def _check_pin(self, headers: dict[str, str], query: dict[str, list[str]]) -> bool:
        if not SHARE_PIN:
            return True
        supplied = headers.get("x-share-pin", "") or (query.get("pin", [""])[0])
        return supplied == SHARE_PIN

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if peer else "unknown"
        try:
            req_line_raw = await asyncio.wait_for(reader.readline(), timeout=15)
            if not req_line_raw:
                return
            req_line = req_line_raw.decode("latin-1").strip()
            parts = req_line.split(" ")
            if len(parts) < 2:
                await send_json(writer, 400, {"error": "Malformed request"})
                return
            method, target = parts[0].upper(), parts[1]

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=15)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("latin-1").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            parsed = urllib.parse.urlsplit(target)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query)

            # Static files (always accessible so login/PIN screen can load)
            if method == "GET" and not path.startswith("/api/"):
                await self._serve_static(writer, path)
                return

            # Health endpoint (unauthenticated for share.sh)
            if method == "GET" and path == "/api/health":
                await send_json(writer, 200, {"status": "ok", "uptime": round(time.time() - START_TIME, 1)})
                return

            # Auth check for all other /api/* routes
            if not self._check_pin(headers, query):
                await send_json(writer, 401, {"error": "PIN required", "pin_required": True})
                return

            # Route dispatch
            if method == "GET" and path == "/api/events":
                await self._handle_sse(writer)
                return

            if method == "GET" and path == "/api/info":
                ips = detect_lan_ips()
                urls = [f"http://{ip}:{self.port}" for ip in ips]
                try:
                    qr_svg = qr.make_svg(urls[0]) if urls else ""
                except Exception:
                    qr_svg = ""
                await send_json(
                    writer,
                    200,
                    {
                        "hostname": socket.gethostname(),
                        "port": self.port,
                        "ips": ips,
                        "urls": urls,
                        "qr_svg": qr_svg,
                        "peers": len(self.hub.clients),
                        "pin_enabled": bool(SHARE_PIN),
                        "storage": self.store.storage_stats(),
                    },
                )
                return

            # --- Notes ---
            if path == "/api/notes":
                if method == "GET":
                    await send_json(writer, 200, {"notes": self.store.list_notes()})
                    return
                if method == "POST":
                    data = await self._read_json(reader, headers)
                    if data is None:
                        await send_json(writer, 400, {"error": "Invalid JSON"})
                        return
                    note = self.store.create_note(data.get("title", "New Note"), data.get("content", ""))
                    self.hub.broadcast("note_created", {"note": note, "client_id": data.get("client_id", "")})
                    await send_json(writer, 201, {"note": note})
                    return

            if path.startswith("/api/notes/"):
                note_id = path[len("/api/notes/") :].strip("/")
                if method == "PUT":
                    data = await self._read_json(reader, headers)
                    if data is None:
                        await send_json(writer, 400, {"error": "Invalid JSON"})
                        return
                    note = self.store.update_note(note_id, data.get("title"), data.get("content"))
                    if not note:
                        await send_json(writer, 404, {"error": "Note not found"})
                        return
                    self.hub.broadcast("note_updated", {"note": note, "client_id": data.get("client_id", "")})
                    await send_json(writer, 200, {"note": note})
                    return
                if method == "DELETE":
                    ok = self.store.delete_note(note_id)
                    if not ok:
                        await send_json(writer, 400, {"error": "Cannot delete note"})
                        return
                    self.hub.broadcast("note_deleted", {"id": note_id})
                    await send_json(writer, 200, {"deleted": note_id})
                    return

            # --- Quick Clips ---
            if path == "/api/clips":
                if method == "GET":
                    await send_json(writer, 200, {"clips": self.store.list_clips()})
                    return
                if method == "POST":
                    data = await self._read_json(reader, headers)
                    if data is None or not str(data.get("content", "")).strip():
                        await send_json(writer, 400, {"error": "Empty clip"})
                        return
                    sender = str(data.get("sender") or peer_ip)
                    clip = self.store.create_clip(str(data["content"]), sender)
                    self.hub.broadcast("clip_created", {"clip": clip})
                    await send_json(writer, 201, {"clip": clip})
                    return
                if method == "DELETE":
                    self.store.clear_clips()
                    self.hub.broadcast("clips_cleared", {})
                    await send_json(writer, 200, {"cleared": True})
                    return

            if path.startswith("/api/clips/"):
                clip_id = path[len("/api/clips/") :].strip("/")
                if method == "DELETE":
                    ok = self.store.delete_clip(clip_id)
                    if not ok:
                        await send_json(writer, 404, {"error": "Clip not found"})
                        return
                    self.hub.broadcast("clip_deleted", {"id": clip_id})
                    await send_json(writer, 200, {"deleted": clip_id})
                    return

            # --- Files ---
            if path == "/api/files":
                if method == "GET":
                    await send_json(writer, 200, {"files": self.store.list_files(), "storage": self.store.storage_stats()})
                    return
                if method == "PUT":
                    await self._handle_file_upload(reader, writer, headers, peer_ip)
                    return
                if method == "DELETE":
                    self.store.clear_files()
                    self.hub.broadcast("files_cleared", {"storage": self.store.storage_stats()})
                    await send_json(writer, 200, {"cleared": True})
                    return

            if path.startswith("/api/files/"):
                file_id = path[len("/api/files/") :].strip("/")
                if method == "GET":
                    inline = query.get("inline", ["0"])[0] == "1"
                    await self._handle_file_download(writer, headers, file_id, inline=inline)
                    return
                if method == "DELETE":
                    ok = self.store.delete_file(file_id)
                    if not ok:
                        await send_json(writer, 404, {"error": "File not found"})
                        return
                    self.hub.broadcast("file_deleted", {"id": file_id, "storage": self.store.storage_stats()})
                    await send_json(writer, 200, {"deleted": file_id})
                    return

            await send_json(writer, 404, {"error": "Not found"})
        except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            print(f"[ERROR] {peer_ip}: {exc}", file=sys.stderr, flush=True)
            try:
                await send_json(writer, 500, {"error": "Internal server error"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_json(self, reader: asyncio.StreamReader, headers: dict[str, str]):
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return None
        if length <= 0 or length > MAX_JSON_BODY:
            return None
        body = await reader.readexactly(length)
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    async def _handle_sse(self, writer: asyncio.StreamWriter):
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: keep-alive\r\n"
            "X-Accel-Buffering: no\r\n\r\n"
        ).encode("utf-8")
        writer.write(header)
        await writer.drain()

        q = self.hub.subscribe()
        try:
            # Send initial peer count right away
            init_msg = f"event: peers\ndata: {json.dumps({'count': len(self.hub.clients)})}\n\n".encode("utf-8")
            writer.write(init_msg)
            await writer.drain()

            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    writer.write(msg)
                    await writer.drain()
                except asyncio.TimeoutError:
                    writer.write(b": ping\n\n")
                    await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self.hub.unsubscribe(q)

    async def _handle_file_upload(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
        peer_ip: str,
    ):
        try:
            content_length = int(headers.get("content-length", "-1"))
        except ValueError:
            content_length = -1

        if content_length < 0:
            await send_json(writer, 400, {"error": "Content-Length header required"})
            return

        raw_name = urllib.parse.unquote(headers.get("x-file-name", "upload.bin"))
        safe_name = sanitize_filename(raw_name)
        sender = urllib.parse.unquote(headers.get("x-sender", peer_ip))
        mime = headers.get("content-type", "").split(";")[0].strip()
        if not mime or mime == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(safe_name)
            mime = guessed or "application/octet-stream"

        file_id = uuid.uuid4().hex[:12]
        stored_name = f"{file_id}_{safe_name}"
        dest_path = FILES_DIR / stored_name

        remaining = content_length
        written = 0
        try:
            with open(dest_path, "wb") as f:
                while remaining > 0:
                    to_read = min(CHUNK_SIZE, remaining)
                    chunk = await reader.read(to_read)
                    if not chunk:
                        raise ConnectionResetError("Client disconnected during upload")
                    f.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
        except Exception:
            try:
                if dest_path.exists():
                    dest_path.unlink()
            except OSError:
                pass
            raise

        rec = self.store.add_file(file_id, safe_name, stored_name, written, mime, sender)
        self.hub.broadcast("file_added", {"file": rec, "storage": self.store.storage_stats()})
        await send_json(writer, 201, {"file": rec})

    async def _handle_file_download(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
        file_id: str,
        inline: bool = False,
    ):
        rec = self.store.get_file(file_id)
        if not rec:
            await send_json(writer, 404, {"error": "File not found"})
            return
        fpath = FILES_DIR / rec["stored_name"]
        if not fpath.exists():
            await send_json(writer, 404, {"error": "File missing on disk"})
            return

        file_size = fpath.stat().st_size
        start = 0
        end = file_size - 1
        status = 200

        range_hdr = headers.get("range", "")
        if range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            if "-" in spec:
                s_str, e_str = spec.split("-", 1)
                try:
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else file_size - 1
                    else:
                        suffix = int(e_str)
                        start = max(0, file_size - suffix)
                        end = file_size - 1
                except ValueError:
                    await send_response(writer, 416, b"", extra_headers={"Content-Range": f"bytes */{file_size}"})
                    return
                if start < 0 or start >= file_size or end < start:
                    await send_response(writer, 416, b"", extra_headers={"Content-Range": f"bytes */{file_size}"})
                    return
                end = min(end, file_size - 1)
                status = 206

        length = max(0, end - start + 1) if file_size > 0 else 0
        disp = "inline" if inline else "attachment"
        encoded_name = urllib.parse.quote(rec["name"])
        resp_headers = [
            f"HTTP/1.1 {status} {HTTP_STATUS[status]}",
            f"Content-Type: {rec['mime']}",
            f"Content-Length: {length}",
            "Accept-Ranges: bytes",
            f"Content-Disposition: {disp}; filename=\"{rec['name']}\"; filename*=UTF-8''{encoded_name}",
            "Connection: close",
        ]
        if status == 206:
            resp_headers.append(f"Content-Range: bytes {start}-{end}/{file_size}")

        writer.write(("\r\n".join(resp_headers) + "\r\n\r\n").encode("utf-8"))
        await writer.drain()

        if length > 0:
            with open(fpath, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(CHUNK_SIZE, left))
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()
                    left -= len(chunk)

    async def _serve_static(self, writer: asyncio.StreamWriter, path: str):
        if path == "/" or path == "":
            rel = "index.html"
        else:
            rel = path.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            await send_response(writer, 404, b"Not Found", "text/plain; charset=utf-8")
            return
        mime, _ = mimetypes.guess_type(str(target))
        if not mime:
            mime = "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
            mime += "; charset=utf-8"
        data = target.read_bytes()
        await send_response(writer, 200, data, mime)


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
    server = await asyncio.start_server(app.handle_client, host, port)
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

    try:
        async with server:
            await stop_event.wait()
    finally:
        if udp_transport:
            udp_transport.close()
    print("[INFO] ShareNotes stopped cleanly.", flush=True)


def main():
    parser = argparse.ArgumentParser(description="ShareNotes LAN Notepad & File Hub")
    parser.add_argument("--host", default=os.environ.get("SHARE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SHARE_PORT", "8080")))
    args = parser.parse_args()
    asyncio.run(run_server(args.host, args.port))


if __name__ == "__main__":
    main()
