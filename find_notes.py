#!/usr/bin/env python3
"""
ShareNotes from any computer on the network. One file, no dependencies, Linux and macOS.

  notes                        find ShareNotes and open it in the browser
  notes send FILE_OR_FOLDER... send files; run it again after an interruption to continue
  notes list                   show what is shared
  notes get [NAME]             fetch a file or folder (asks which one without a name)

Options: --url http://IP:PORT   --pin PIN   -o FOLDER (for get)   --port 8080   --no-open
"""

import argparse
import collections
import concurrent.futures
import getpass
import hashlib
import http.client
import json
import mimetypes
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zlib

DISCOVERY_PORT = int(os.environ.get("SHARE_DISCOVERY_PORT", "41234"))
DISCOVERY_MAGIC = b"SHARENOTES_DISCOVER"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def discover_via_udp(timeout: float = 0.8) -> str | None:
    """Fastest method (~5ms): UDP broadcast to find ShareNotes on the current Wi-Fi."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(timeout)
    try:
        sock.sendto(DISCOVERY_MAGIC, ("255.255.255.255", DISCOVERY_PORT))
        data, addr = sock.recvfrom(2048)
        info = json.loads(data.decode("utf-8"))
        if info.get("service") == "sharenotes":
            port = info.get("port", 8080)
            host_ip = addr[0]
            if host_ip.startswith("127.") and info.get("ips"):
                host_ip = info["ips"][0]
            return f"http://{host_ip}:{port}"
    except Exception:
        return None
    finally:
        sock.close()
    return None


def _probe_host(ip: str, port: int) -> str | None:
    url = f"http://{ip}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=0.35) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("status") == "ok":
                    return f"http://{ip}:{port}"
    except Exception:
        pass
    return None


def discover_via_subnet_scan(port: int) -> str | None:
    """Fallback if router blocks UDP broadcast: parallel /24 scan (~0.5s)."""
    local_ip = get_local_ip()
    if local_ip.startswith("127."):
        return _probe_host("127.0.0.1", port)

    prefix = ".".join(local_ip.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        futures = {pool.submit(_probe_host, ip, port): ip for ip in candidates}
        for fut in concurrent.futures.as_completed(futures):
            found = fut.result()
            if found:
                pool.shutdown(wait=False, cancel_futures=True)
                return found
    return None


def open_url(url: str):
    system = platform.system()
    try:
        if system == "Darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif system == "Linux":
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
    except Exception:
        webbrowser.open(url)


# ---------------------------------------------------------------------------
# Transfers: a shared list of small tasks, worked off by four connections
# ---------------------------------------------------------------------------
STREAMS = 4
PART = 2 * 1024 * 1024
BLOCK = 64 * 1024
SLOW_LINK = 20e6  # bytes/s: below this, compressing text-like files saves time


class Offline(Exception):
    """The network failed: worth trying again."""


class Refused(Exception):
    """The host answered with an error."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Host:
    def __init__(self, url: str, pin: str = ""):
        self.url = url if "://" in url else f"http://{url}"
        self.netloc = urllib.parse.urlsplit(self.url).netloc
        self.pin = pin
        self.local = threading.local()  # one connection per worker

    def call(self, method: str, path: str, body=None, headers=None, on_data=None):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = self.local.conn = http.client.HTTPConnection(self.netloc, timeout=60)
        try:
            conn.request(method, path, body, {**(headers or {}), **({"X-Share-Pin": self.pin} if self.pin else {})})
            res = conn.getresponse()
            if on_data and res.status < 300:
                while block := res.read(BLOCK):
                    on_data(block)
                return None
            data = res.read()
        except Refused:  # raised by on_data: the rest of this answer is unwanted
            conn.close()
            self.local.conn = None
            raise
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            self.local.conn = None
            raise Offline(str(exc) or type(exc).__name__)
        try:
            data = json.loads(data)
        except ValueError:
            data = {}
        if res.status >= 300:
            raise Refused(res.status, data.get("error", f"HTTP {res.status}"))
        return data

    def unlock(self):
        """Ask for the PIN if the host wants one."""
        while True:
            try:
                return self.call("GET", "/api/info")
            except Refused as exc:
                if exc.status != 401 or not sys.stdin.isatty():
                    raise
                self.pin = getpass.getpass("PIN: ")


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


class Transfer:
    def __init__(self, host: Host, total: int):
        self.host, self.total = host, total
        self.tasks = collections.deque()  # (file, function)
        self.lock = threading.Lock()
        self.busy = self.moved = self.skipped = self.wire = 0
        self.started = time.monotonic()
        self.failed: dict[str, str] = {}
        self.offline = False
        self.stop = threading.Event()

    def add(self, name: str, fn, first=False):
        (self.tasks.appendleft if first else self.tasks.append)((name, fn))

    def count(self, n: int):
        with self.lock:
            self.moved += n
        if n > 0:
            self.offline = False

    def skip(self, n: int):
        with self.lock:
            self.skipped += n

    def link_is_slow(self) -> bool:
        """Judged by what really went over the network, once there is something to judge."""
        elapsed = time.monotonic() - self.started
        return elapsed > 0.5 and self.wire / elapsed < SLOW_LINK

    def _work(self):
        while not self.stop.is_set():
            with self.lock:
                if self.tasks:
                    name, fn = self.tasks.popleft()
                    self.busy += 1
                elif self.busy:
                    name = None  # another worker may still add parts
                else:
                    return
            if name is None:
                time.sleep(0.02)
                continue
            try:
                if name not in self.failed:
                    self._attempt(fn)
            except Exception as exc:  # whatever it was, report it and carry on with the other files
                self.failed[name] = str(exc) or type(exc).__name__
            finally:
                with self.lock:
                    self.busy -= 1

    def _attempt(self, fn):
        """Network trouble is retried for as long as it takes, errors from the host a few times."""
        delay, errors = 0.5, 0
        while not self.stop.is_set():
            sent = 0

            def count(n):
                nonlocal sent
                sent += n
                self.count(n)

            try:
                fn(count)
                return
            except Offline:
                self.offline = True
            except Refused as exc:
                errors += 1
                if exc.status not in (422, 500) or errors > 7:
                    self.count(-sent)
                    raise
            except BaseException:
                self.count(-sent)
                raise
            self.count(-sent)
            self.stop.wait(delay)
            delay = min(10, delay * 2)

    def run(self) -> bool:
        start = self.started = time.monotonic()
        workers = [threading.Thread(target=self._work, daemon=True) for _ in range(STREAMS)]
        [w.start() for w in workers]
        history = collections.deque(maxlen=10)
        show = sys.stderr.isatty()
        try:
            for worker in workers:
                while worker.is_alive():
                    worker.join(0.4)
                    if show:
                        history.append((time.monotonic(), self.moved))
                        self._draw(history)
        except KeyboardInterrupt:
            self.stop.set()
            print("\nStopped. Run the same command again to continue.", file=sys.stderr)
            return False
        if show:
            print("\r\x1b[K", end="", file=sys.stderr)
        for name, reason in self.failed.items():
            print(f"Failed: {name}: {reason}", file=sys.stderr)
        took = max(0.001, time.monotonic() - start)
        print(f"{human(self.moved)} in {took:.2f} s ({human(self.moved / took)}/s)")
        return not self.failed

    def _draw(self, history):
        (t0, n0), (t1, n1) = history[0], history[-1]
        speed = max(0, n1 - n0) / (t1 - t0) if t1 > t0 else 0
        done = min(self.total, self.moved + self.skipped)
        share = done / self.total if self.total else 1
        bar = "#" * int(share * 24)
        if self.offline:
            tail = "connection lost, retrying"
        else:
            left = (self.total - done) / speed if speed else 0
            tail = f"{human(speed)}/s  {int(left // 60)}:{int(left % 60):02d} left" if speed else ""
        print(f"\r\x1b[K[{bar:<24}] {share:4.0%} of {human(self.total)}  {tail}", end="", file=sys.stderr, flush=True)


def collect(paths: list[str]) -> list[tuple[str, str]]:
    """Expand folders into (path, name to share it under)."""
    found = []
    for path in paths:
        path = os.path.abspath(path)
        if os.path.isdir(path):
            parent = os.path.dirname(path)
            for folder, dirs, names in os.walk(path):
                dirs.sort()
                for name in sorted(names):
                    full = os.path.join(folder, name)
                    if os.path.isfile(full):
                        found.append((full, os.path.relpath(full, parent)))
        elif os.path.isfile(path):
            found.append((path, os.path.basename(path)))
        else:
            sys.exit(f"Not a file or folder: {path}")
    return found


def send(host: Host, paths: list[str]) -> bool:
    files = collect(paths)
    if not files:
        sys.exit("Nothing to send.")
    host.unlock()
    transfer = Transfer(host, sum(os.path.getsize(p) for p, _ in files))

    def put(url, body, headers, count, packed=None):
        data = packed or body

        def blocks():
            view, told = memoryview(data), 0
            for i in range(BLOCK, len(view) + BLOCK, BLOCK):
                yield view[i - BLOCK : i]
                now = len(body) * min(i, len(view)) // len(view)  # progress in original bytes
                count(now - told)
                told = now

        headers = {"Content-Length": str(len(data)), "X-Crc32": f"{zlib.crc32(body):08x}", **headers}
        if packed:
            headers["Content-Encoding"] = "gzip"
        answer = host.call("PUT", url, blocks(), headers)
        with transfer.lock:
            transfer.wire += len(data)
        return answer

    def plan(path, name):
        info = os.stat(path)
        ident = f"{socket.gethostname()}|{info.st_size}|{info.st_mtime_ns}|{name}|".encode("utf-8", "surrogateescape")
        key = hashlib.sha256(ident + os.fsencode(path)).hexdigest()
        name = os.fsencode(name.replace(os.sep, "/")).decode("utf-8", "replace")
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"

        def whole(count):
            with open(path, "rb") as f:
                body = f.read()
            quoted = {"X-File-Name": urllib.parse.quote(name), "X-Upload-Key": key}
            put("/api/files", body, {**quoted, "Content-Type": mime}, count)

        def begin(_count):
            job = {"key": key, "name": name, "mime": mime, "size": info.st_size, "skip_existing": True}
            session = host.call("POST", "/api/uploads", json.dumps(job))
            if session.get("file"):
                return transfer.skip(info.st_size)
            step, have = session["part_size"], set(session["have"])
            parts = range((info.st_size + step - 1) // step)
            state = {"left": len(parts) - len(have), "confirmed": False}
            if not state["left"]:
                raise Offline("the host is still finishing this file")
            transfer.skip(sum(min(step, info.st_size - n * step) for n in have))
            with open(path, "rb") as f:
                sample = f.read(65536)
                f.seek(info.st_size // 2)
                sample += f.read(65536)
            shrinks = len(zlib.compress(sample, 1)) < len(sample) * 0.75

            def part(n):
                def go(count):
                    with open(path, "rb") as f:
                        f.seek(n * step)
                        body = f.read(step)
                    packed = None
                    if shrinks and transfer.link_is_slow():
                        packer = zlib.compressobj(1, zlib.DEFLATED, 31)
                        packed = packer.compress(body) + packer.flush()
                    answer = put(f"/api/uploads/{session['id']}/{n}", body, {}, count, packed)
                    with transfer.lock:
                        state["left"] -= 1
                        state["confirmed"] |= bool(answer.get("file"))
                        lost = not state["left"] and not state["confirmed"]
                    if lost:
                        # The host crashed and forgot parts it had accepted: send what is missing.
                        transfer.skip(-info.st_size)
                        transfer.add(name, begin, first=True)

                return go

            for n in reversed([n for n in parts if n not in have]):
                transfer.add(name, part(n), first=True)

        transfer.add(name, whole if info.st_size <= PART else begin)

    for path, name in files:
        plan(path, name)
    print(f"Sending {len(files)} {'file' if len(files) == 1 else 'files'} to {host.url}")
    return transfer.run()


def pick(files: list[dict], wanted: str | None) -> list[dict]:
    """Find files by name, folder or part of a name. The newest wins when names repeat."""
    newest: dict[str, dict] = {}
    for f in files:  # the host lists the newest first
        newest.setdefault(f["name"], f)
    if not newest:
        sys.exit("Nothing is shared yet.")
    if wanted is None:
        entries = list(dict.fromkeys(name.split("/")[0] + ("/" if "/" in name else "") for name in newest))
        for i, entry in enumerate(entries, 1):
            size = sum(f["size"] for n, f in newest.items() if n == entry or (entry[-1] == "/" and n.startswith(entry)))
            print(f"{i:4}. {entry}  ({human(size)})")
        try:
            wanted = entries[int(input("Which one? ")) - 1]
        except (ValueError, IndexError, EOFError):
            sys.exit("Nothing chosen.")
    if wanted in newest:
        return [newest[wanted]]
    folder = [f for name, f in newest.items() if name.startswith(wanted.rstrip("/") + "/")]
    if folder:
        return folder
    close = [f for name, f in newest.items() if wanted.lower() in name.lower()]
    if len(close) == 1:
        return close
    if close:
        sys.exit("Several files match:\n" + "\n".join(f"  {f['name']}" for f in close))
    sys.exit(f"No shared file matches \"{wanted}\".")


def short(name: str) -> str:
    """Fit a name into the 255 bytes a filesystem allows, leaving room for a " (2)"."""
    if len(os.fsencode(name)) <= 240:
        return name
    stem, ext = os.path.splitext(name)
    ext = ext if len(os.fsencode(ext)) <= 20 else ""
    return stem.encode()[:200].decode("utf-8", "ignore") + ext


def get(host: Host, wanted: str | None, folder: str) -> bool:
    host.unlock()
    chosen = pick(host.call("GET", "/api/files")["files"], wanted)
    transfer = Transfer(host, sum(f["size"] for f in chosen))
    saved = []
    naming = threading.Lock()

    def plan(rec):
        parts = [short(p) for p in rec["name"].split("/") if p not in ("", ".", "..")]
        target = os.path.join(folder, *parts)
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        # The file's id is in the temporary name, so only the same file is ever continued.
        temp = os.path.join(os.path.dirname(target), f".{rec['id']}.part")
        notes = temp + ".json"
        try:
            with open(notes) as f:
                done = set(json.load(f))
            os.stat(temp)
        except (OSError, ValueError):
            done = set()
        with open(temp, "r+b" if done else "wb") as f:
            f.truncate(rec["size"])
        spans = range(0, rec["size"], PART)
        transfer.skip(sum(min(PART, rec["size"] - at) for at in done))
        left = [at for at in spans if at not in done]
        lock = threading.Lock()

        def finish():
            stem, ext = os.path.splitext(target)
            final, n = target, 1
            with naming:  # two files may want the same name at the same moment
                while os.path.exists(final):
                    final, n = f"{stem} ({n}){ext}", n + 1
                os.replace(temp, final)
            if os.path.exists(notes):
                os.remove(notes)
            saved.append(final)

        def piece(at):
            size = min(PART, rec["size"] - at)

            def go(count):
                with open(temp, "r+b") as f:
                    f.seek(at)

                    def write(block):
                        try:
                            f.write(block)
                        except OSError as exc:
                            raise Refused(0, f"cannot write here: {exc.strerror}")
                        count(len(block))

                    span = {"Range": f"bytes={at}-{at + size - 1}"}
                    host.call("GET", f"/api/files/{rec['id']}", headers=span, on_data=write)
                    if f.tell() != at + size:
                        raise Offline("short answer")
                with lock:
                    done.add(at)
                    if len(done) == len(spans):
                        finish()
                    else:
                        with open(notes, "w") as f:
                            json.dump(sorted(done), f)

            return go

        for at in left:
            transfer.add(rec["name"], piece(at))
        if not left:
            finish()

    for rec in chosen:
        try:
            plan(rec)
        except OSError as exc:
            transfer.failed[rec["name"]] = f"cannot write here: {exc.strerror}"
    print(f"Fetching {len(chosen)} {'file' if len(chosen) == 1 else 'files'} from {host.url}")
    ok = transfer.run()
    if saved:
        print(f"Saved {saved[0]}" if len(saved) == 1 else f"Saved {len(saved)} files in {os.path.abspath(folder)}")
    return ok


def show_list(host: Host) -> bool:
    host.unlock()
    for f in host.call("GET", "/api/files")["files"]:
        print(f"{human(f['size']):>10}  {time.strftime('%d %b %H:%M', time.localtime(f['created_at']))}  {f['name']}")
    return True


def find_host(port: int) -> str:
    url = discover_via_udp() or discover_via_subnet_scan(port)
    if not url:
        sys.exit("ShareNotes not found on this network. Is it running on the host? You can also pass --url.")
    return url


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=["open", "send", "list", "get"], default="open")
    parser.add_argument("names", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("--url", default=os.environ.get("SHARE_URL"), help="skip the search and use this address")
    parser.add_argument("--pin", default=os.environ.get("SHARE_PIN", ""))
    parser.add_argument("-o", "--output", default=".", metavar="FOLDER", help="where get saves files")
    parser.add_argument("-p", "--port", type=int, default=int(os.environ.get("SHARE_PORT", "8080")))
    parser.add_argument("--no-open", action="store_true", help="print the address without opening the browser")
    args = parser.parse_intermixed_args()

    if args.command == "send" and not args.names:
        parser.error("send needs at least one file or folder")
    url = args.url or find_host(args.port)
    if args.command == "open":
        print(f"Found ShareNotes: {url}")
        if not args.no_open:
            open_url(url)
        return

    host = Host(url, args.pin)
    try:
        if args.command == "send":
            ok = send(host, args.names)
        elif args.command == "get":
            ok = get(host, args.names[0] if args.names else None, args.output)
        else:
            ok = show_list(host)
    except (Offline, Refused) as exc:
        sys.exit(f"{url}: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
