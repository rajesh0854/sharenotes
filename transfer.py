"""
Resumable uploads for ShareNotes.

A file is sent as 2 MB parts, in any order, over several connections. Each part is written
straight to its place in a ".part" file, so a dropped connection only costs the parts that
were in flight. Progress is saved in SQLite, so uploads also survive a server restart.
"""

import asyncio
import errno
import os
import re
import shutil
import time
import uuid
import zlib
from pathlib import Path

PART_SIZE = 2 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
KEEP_FREE = 100 * 1024 * 1024  # never fill the disk completely
EXPIRE_AFTER = 24 * 3600  # forget unfinished uploads after a day
SAVE_EVERY = 3.0  # seconds between progress saves
FOLLOW_TIMEOUT = 600  # seconds a download waits for a part that is still being uploaded


class HttpError(Exception):
    """Raised anywhere in a request handler to answer with a JSON error."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def disk_error(exc: OSError) -> Exception:
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return HttpError(507, "The host's disk is full")
    return exc


def disk_name(file_id: str, name: str) -> str:
    """Name on disk: unique, and short enough for the filesystem's 255-byte limit."""
    stem, ext = os.path.splitext(os.path.basename(name))
    ext = ext if len(ext.encode()) <= 20 else ""
    return f"{file_id}_{stem.encode()[:200].decode('utf-8', 'ignore')}{ext}"


def _fsync(path: Path):
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Upload:
    def __init__(self, row: dict, files_dir: Path):
        self.id, self.key, self.name = row["id"], row["key"], row["name"]
        self.mime, self.size, self.sender = row["mime"], row["size"], row["sender"]
        self.updated_at = row["updated_at"]
        self.parts = (self.size + PART_SIZE - 1) // PART_SIZE
        self.done = bytearray(row["done"] or bytes(self.parts))
        self.have = sum(self.part_len(n) for n in range(self.parts) if self.done[n])
        self.path = files_dir / f"{self.id}.part"
        self.stored_name = disk_name(self.id, self.name)
        self.final_path = files_dir / self.stored_name
        self.state = "open"  # open -> finishing -> finished, or cancelled
        self.changed = asyncio.Event()  # replaced every time a part lands
        self.saved_at = time.monotonic()
        self.told_at = 0.0

    def part_len(self, n: int) -> int:
        return min(PART_SIZE, self.size - n * PART_SIZE)

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def public(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "size": self.size,
            "mime": self.mime,
            "have": self.have,
            "sender": self.sender,
            "idle": round(max(0.0, time.time() - self.updated_at), 1),
        }

    async def wait_for(self, offset: int) -> int:
        """Wait until the part holding `offset` has arrived. Returns where that part ends."""
        n = offset // PART_SIZE
        while self.state != "cancelled" and not self.done[n]:
            await asyncio.wait_for(self.changed.wait(), FOLLOW_TIMEOUT)
        if self.state == "cancelled":
            raise ConnectionResetError("Upload was cancelled")
        return n * PART_SIZE + self.part_len(n)


class Uploads:
    """All unfinished uploads. `on_done(upload)` registers a finished file and returns its record,
    `on_change(upload)` hears about new, progressing and cancelled ones."""

    def __init__(self, conn, files_dir: Path, on_done, on_change=lambda up: None):
        self.conn, self.files_dir, self.on_done, self.on_change = conn, files_dir, on_done, on_change
        self.active: dict[str, Upload] = {}
        self.tasks: set[asyncio.Task] = set()
        with conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, key TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                    size INTEGER NOT NULL, sender TEXT NOT NULL, done BLOB, updated_at REAL NOT NULL)"""
            )

    def load(self):
        """Pick up where the last run stopped, and clear out leftovers."""
        for row in self.conn.execute("SELECT * FROM uploads").fetchall():
            up = Upload(dict(row), self.files_dir)
            if up.path.exists():
                self.active[up.id] = up
                if all(up.done):  # stopped between the last part and the rename
                    self._register(up)
            elif up.final_path.exists():  # stopped between the rename and the registration
                self._register(up)
            else:
                self._forget(up.id)
        self.sweep()

    def sweep(self):
        """Drop uploads nobody finished, and part files left behind by a crash."""
        now = time.time()
        for up in [u for u in self.active.values() if now - u.updated_at > EXPIRE_AFTER]:
            self.cancel(up.id)
        for path in self.files_dir.glob("*.part"):
            ours = re.fullmatch(r"[0-9a-f]{12}", path.stem)  # not a shared "movie.mkv.part"
            if ours and path.stem not in self.active and now - path.stat().st_mtime > 600:
                path.unlink(missing_ok=True)

    def check_space(self, size: int):
        promised = sum(u.size - u.have for u in self.active.values())
        if shutil.disk_usage(self.files_dir).free - promised - KEEP_FREE < size:
            raise HttpError(507, "Not enough free space on the host")

    def start(self, key: str, name: str, mime: str, size: int, sender: str) -> tuple[Upload, bool]:
        """Return (upload, is_new). The same key from the same device resumes its upload."""
        for up in self.active.values():
            if key and up.key == key and up.size == size:
                return up, False
        self.check_space(size)
        row = {
            "id": uuid.uuid4().hex[:12],
            "key": key,
            "name": name,
            "mime": mime,
            "size": size,
            "sender": sender,
            "done": None,
            "updated_at": time.time(),
        }
        up = Upload(row, self.files_dir)
        with open(up.path, "wb") as f:
            f.truncate(size)
        with self.conn:
            self.conn.execute(
                "INSERT INTO uploads VALUES (:id, :key, :name, :mime, :size, :sender, :done, :updated_at)", row
            )
        self.active[up.id] = up
        self.on_change(up)
        return up, True

    async def receive_part(self, up: Upload, n: int, length: int, crc: int | None, gzipped: bool, read) -> dict | None:
        """Store one part. Returns the finished file's record if this part completed the file."""
        if not 0 <= n < up.parts:
            raise HttpError(400, "No such part")
        want = up.part_len(n)
        if length > want + 65536 or not gzipped and length != want:
            raise HttpError(400, "Wrong part size")

        unzip = zlib.decompressobj(31) if gzipped else None
        got = check = 0
        try:
            with open(up.path, "r+b") as f:
                f.seek(n * PART_SIZE)
                while length > 0:
                    chunk = await read(min(length, CHUNK_SIZE))
                    length -= len(chunk)
                    if up.state != "open" or up.done[n]:
                        continue  # cancelled, or a retry already delivered it: just drain
                    if unzip:
                        chunk = unzip.decompress(chunk, want - got + 1)
                    got += len(chunk)
                    if got > want:
                        raise HttpError(400, "Part is larger than expected")
                    check = zlib.crc32(chunk, check)
                    f.write(chunk)
        except FileNotFoundError:
            raise HttpError(404, "Upload was cancelled")
        except zlib.error:
            raise HttpError(422, "Part arrived damaged, send it again")
        except OSError as exc:
            raise disk_error(exc)

        while up.state == "finishing":
            await up.changed.wait()
        if up.state == "cancelled":
            raise HttpError(404, "Upload was cancelled")
        if up.state == "finished" or up.done[n]:
            return None
        if got != want or (crc is not None and crc != check):
            raise HttpError(422, "Part arrived damaged, send it again")

        up.done[n] = 1
        up.have += want
        up.updated_at = time.time()
        up.notify()
        if all(up.done):
            try:
                return await self._finish(up)
            except Exception:
                if up.state == "finishing":  # let the client send this part again
                    up.state, up.done[n] = "open", 0
                    up.have -= want
                    up.notify()
                raise
        if time.monotonic() - up.told_at > 1:
            up.told_at = time.monotonic()
            self.on_change(up)
        if time.monotonic() - up.saved_at > SAVE_EVERY:
            up.saved_at = time.monotonic()
            task = asyncio.create_task(self._save(up))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return None

    async def _finish(self, up: Upload) -> dict:
        up.state = "finishing"
        try:
            await asyncio.to_thread(_fsync, up.path)
        except OSError as exc:
            raise disk_error(exc)
        if up.state == "cancelled":
            raise HttpError(404, "Upload was cancelled")
        self._write_progress(up, bytes(up.done))  # only now is "complete" true on disk
        return self._register(up)

    def _register(self, up: Upload) -> dict:
        if up.path.exists():
            os.rename(up.path, up.final_path)
        rec = self.on_done(up)
        self._forget(up.id)
        up.state = "finished"
        up.notify()
        return rec

    def _forget(self, upload_id: str):
        self.active.pop(upload_id, None)
        with self.conn:
            self.conn.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))

    async def _save(self, up: Upload):
        """Flush data first, then record it, so saved progress is never ahead of the disk."""
        done = bytes(up.done)
        try:
            await asyncio.to_thread(_fsync, up.path)
        except OSError:
            return
        self._write_progress(up, done)

    def _write_progress(self, up: Upload, done: bytes):
        with self.conn:
            self.conn.execute("UPDATE uploads SET done = ?, updated_at = ? WHERE id = ?", (done, up.updated_at, up.id))

    def save_all(self):
        for up in self.active.values():
            try:
                _fsync(up.path)
            except OSError:
                continue
            self._write_progress(up, bytes(up.done))

    def cancel(self, upload_id: str) -> bool:
        up = self.active.get(upload_id)
        if not up:
            return False
        up.state = "cancelled"
        self._forget(up.id)
        up.path.unlink(missing_ok=True)
        up.notify()
        self.on_change(up)
        return True
