"""End-to-end tests. Each one runs a real server on a temporary folder and port.

    python3 -m unittest discover tests
"""

import hashlib
import http.client
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from collections import namedtuple
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

import transfer  # noqa: E402

PART = transfer.PART_SIZE


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ServerCase(unittest.TestCase):
    pin = ""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.port = free_port()
        self.start()
        self.addCleanup(self.stop)

    def start(self):
        env = dict(
            os.environ,
            SHARE_DATA_DIR=str(self.data),
            SHARE_DISCOVERY_PORT=str(free_port()),
            SHARE_PIN=self.pin,
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1", "--port", str(self.port)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("server did not start")

    def stop(self, sig=signal.SIGTERM):
        self.proc.send_signal(sig)
        self.proc.wait(5)
        self.errors = self.proc.stderr.read().decode()
        self.proc.stderr.close()

    def call(self, method, path, body=None, headers=None, conn=None):
        own = conn is None
        conn = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        if isinstance(body, dict):
            body = json.dumps(body)
        conn.request(method, path, body, headers or {})
        res = conn.getresponse()
        data = res.read()
        if own:
            conn.close()
        if "json" in (res.headers["Content-Type"] or ""):
            data = json.loads(data)
        return res, data

    # Upload helpers
    def open(self, data, name="movie.bin", key="k1"):
        res, out = self.call("POST", "/api/uploads", {"key": key, "name": name, "size": len(data)})
        self.assertEqual(res.status, 200, out)
        return out

    def part(self, session, data, n, **headers):
        body = data[n * PART : (n + 1) * PART]
        return self.call(
            "PUT", f"/api/uploads/{session['id']}/{n}", body, {"X-Crc32": f"{zlib.crc32(body):08x}", **headers}
        )

    def drop_mid_part(self, session, data, n):
        """Send half a part, then vanish."""
        body = data[n * PART : (n + 1) * PART]
        with socket.create_connection(("127.0.0.1", self.port)) as s:
            s.sendall(
                f"PUT /api/uploads/{session['id']}/{n} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            )
            s.sendall(body[: len(body) // 2])

    def assertStored(self, file, data):
        res, got = self.call("GET", f"/api/files/{file['id']}")
        self.assertEqual(res.status, 200)
        self.assertEqual(sha(got), sha(data))
        self.assertEqual(list(self.data.glob("files/*.part")), [])


class Uploads(ServerCase):
    def test_parts_in_any_order(self):
        data = os.urandom(PART * 3 + 12345)
        s = self.open(data)
        self.assertEqual(s["have"], [])
        for n in (3, 0, 2):
            self.assertIsNone(self.part(s, data, n)[1]["file"])
        file = self.part(s, data, 1)[1]["file"]
        self.assertEqual((file["name"], file["size"]), ("movie.bin", len(data)))
        self.assertStored(file, data)

    def test_resumes_after_dropped_connections(self):
        data = os.urandom(PART * 5 + 1)
        s = self.open(data)
        self.part(s, data, 0)
        for n in (1, 2, 3):
            self.drop_mid_part(s, data, n)
        self.part(s, data, 4)
        again = self.open(data)
        self.assertEqual((again["id"], again["have"]), (s["id"], [0, 4]))
        for n in (1, 2, 3, 5):
            _, out = self.part(again, data, n)
        self.assertStored(out["file"], data)

    def test_survives_restart_and_kill(self):
        data = os.urandom(PART * 4)
        s = self.open(data)
        self.part(s, data, 0)
        self.part(s, data, 2)
        self.stop()
        self.start()
        self.assertEqual(self.open(data)["have"], [0, 2])
        self.part(s, data, 1)
        self.stop(signal.SIGKILL)
        self.start()
        again = self.open(data)
        self.assertEqual(again["id"], s["id"])
        self.assertLessEqual({0, 2}, set(again["have"]))
        for n in set(range(4)) - set(again["have"]):
            _, out = self.part(again, data, n)
        self.assertStored(out["file"], data)

    def test_damaged_part_is_refused(self):
        data = os.urandom(PART + 10)
        s = self.open(data)
        self.assertEqual(self.part(s, data, 0, **{"X-Crc32": "deadbeef"})[0].status, 422)
        self.assertEqual(self.open(data)["have"], [])
        self.assertEqual(self.call("PUT", f"/api/uploads/{s['id']}/1", b"short")[0].status, 400)
        self.assertEqual(self.call("PUT", f"/api/uploads/{s['id']}/9", b"x" * 10)[0].status, 400)
        self.part(s, data, 0)
        self.assertStored(self.part(s, data, 1)[1]["file"], data)

    def test_repeating_the_last_part_returns_the_same_file(self):
        data = os.urandom(PART + 10)
        s = self.open(data)
        self.part(s, data, 0)
        first = self.part(s, data, 1)[1]["file"]
        self.assertEqual(self.part(s, data, 1)[1]["file"], first)
        self.assertEqual(len(self.call("GET", "/api/files")[1]["files"]), 1)

    def test_same_part_twice_at_once(self):
        data = os.urandom(PART * 2)
        s = self.open(data)
        results = []
        jobs = [threading.Thread(target=lambda n=n: results.append(self.part(s, data, n)[0].status)) for n in (0, 1) * 4]
        [j.start() for j in jobs]
        [j.join() for j in jobs]
        self.assertEqual(results, [200] * 8)
        files = self.call("GET", "/api/files")[1]["files"]
        self.assertEqual(len(files), 1)
        self.assertStored(files[0], data)

    def test_many_files_at_once(self):
        blobs = {f"f{i}.bin": os.urandom(random.randrange(PART, PART * 3)) for i in range(5)}

        def send(name, data):
            s = self.open(data, name, name)
            for n in range((len(data) + PART - 1) // PART):
                self.part(s, data, n)

        jobs = [threading.Thread(target=send, args=kv) for kv in blobs.items()]
        [j.start() for j in jobs]
        [j.join() for j in jobs]
        files = self.call("GET", "/api/files")[1]["files"]
        self.assertEqual(len(files), 5)
        for f in files:
            self.assertStored(f, blobs[f["name"]])

    def test_cancel_removes_everything(self):
        data = os.urandom(PART * 2)
        s = self.open(data)
        self.part(s, data, 0)
        self.assertEqual(self.call("DELETE", f"/api/uploads/{s['id']}")[0].status, 200)
        self.assertEqual(self.part(s, data, 1)[0].status, 404)
        self.assertEqual(list(self.data.glob("files/*")), [])

    def test_small_upload(self):
        data = os.urandom(50_000)
        head = {"X-File-Name": "%E0%B2%95%E0%B2%A8%E0%B3%8D%E0%B2%A8%E0%B2%A1" * 9 + ".txt", "X-Upload-Key": "once"}
        res, out = self.call("PUT", "/api/files", data, head)
        self.assertEqual(res.status, 201)
        self.assertEqual(self.call("PUT", "/api/files", data, head)[1], out)  # retry makes no copy
        self.assertStored(out["file"], data)
        self.assertEqual(self.call("PUT", "/api/files", data, {"X-Crc32": "00000000"})[0].status, 422)
        self.assertEqual(self.call("PUT", "/api/files", b"", {"X-File-Name": "empty"})[0].status, 201)
        self.assertEqual(len(self.call("GET", "/api/files")[1]["files"]), 2)

    def test_dropped_small_upload_leaves_nothing(self):
        with socket.create_connection(("127.0.0.1", self.port)) as s:
            s.sendall(b"PUT /api/files HTTP/1.1\r\nContent-Length: 1000\r\n\r\nabc")
        time.sleep(0.3)
        self.assertEqual(list(self.data.glob("files/*")), [])
        self.stop()
        self.assertEqual(self.errors, "")
        self.start()


class DiskSpace(unittest.TestCase):
    def test_refuses_when_full(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            ups = transfer.Uploads(conn, Path(tmp), lambda up: {})
            usage = namedtuple("usage", "total used free")
            with mock.patch("shutil.disk_usage", return_value=usage(0, 0, transfer.KEEP_FREE + 1000)):
                ups.start("a", "a", "x/y", 600, "")
                with self.assertRaises(transfer.HttpError) as caught:  # 600 are already promised
                    ups.start("b", "b", "x/y", 600, "")
            self.assertEqual(caught.exception.status, 507)

    def test_forgets_old_uploads(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            ups = transfer.Uploads(conn, Path(tmp), lambda up: {})
            up, _ = ups.start("a", "a", "x/y", 600, "")
            up.updated_at -= transfer.EXPIRE_AFTER + 1
            ups.sweep()
            self.assertEqual((ups.active, os.listdir(tmp)), ({}, []))


class Terminal(ServerCase):
    """find_notes.py send / get against a real server."""

    def notes(self, *args):
        cmd = [sys.executable, "-B", str(ROOT / "find_notes.py"), "--url", f"http://127.0.0.1:{self.port}", *args]
        proc = subprocess.Popen(cmd, cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out = proc.communicate(timeout=60)[0]
        return proc.returncode, out

    def setUp(self):
        super().setUp()
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def tree(self, root):
        return {str(p.relative_to(root)): sha(p.read_bytes()) for p in root.rglob("*") if p.is_file()}

    def test_folder_round_trip(self):
        trip = self.work / "trip"
        (trip / "day 1").mkdir(parents=True)
        (trip / "film.bin").write_bytes(os.urandom(PART * 4 + 7))
        (trip / "day 1" / "\u0c95\u0ca8\u0ccd\u0ca8\u0ca1.txt").write_text("hello")
        (trip / "empty").touch()
        self.assertEqual(self.notes("send", "trip")[0], 0)
        self.assertEqual(self.notes("send", "trip")[0], 0)  # repeating makes no copies
        self.assertEqual(len(self.call("GET", "/api/files")[1]["files"]), 3)
        code, out = self.notes("get", "trip", "-o", "back")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(self.work / "back" / "trip"), self.tree(trip))

    def test_get_never_overwrites(self):
        (self.work / "a.txt").write_text("one")
        self.notes("send", "a.txt")
        self.assertEqual(self.notes("get", "a.txt")[0], 0)
        self.assertEqual((self.work / "a (1).txt").read_text(), "one")

    def test_send_continues_while_the_server_restarts(self):
        data = os.urandom(PART * 60)
        (self.work / "big.bin").write_bytes(data)
        result = []
        job = threading.Thread(target=lambda: result.append(self.notes("send", "big.bin")))
        job.start()
        while not self.call("GET", "/api/uploads")[1]["uploads"] and job.is_alive():
            time.sleep(0.005)
        self.stop()
        time.sleep(0.5)
        self.start()
        job.join(60)
        self.assertEqual(result[0][0], 0, result)
        self.assertStored(self.call("GET", "/api/files")[1]["files"][0], data)

    def test_errors_are_explained(self):
        self.assertIn("Nothing is shared yet", self.notes("get", "x")[1])
        code, out = self.notes("send", "missing.txt")
        self.assertEqual((code, "Not a file or folder" in out), (1, True))


class CleanNames(unittest.TestCase):
    def test_paths_cannot_escape(self):
        import server

        self.assertEqual(server.clean_path("photos/trip/a.jpg"), "photos/trip/a.jpg")
        self.assertEqual(server.clean_path("../../etc/passwd"), "etc/passwd")
        self.assertEqual(server.clean_path("C:\\x\\..\\b.txt"), "C_/x/b.txt")
        self.assertEqual(server.clean_path("/.."), "unnamed_file")


class LanAddresses(unittest.TestCase):
    def test_cable_comes_first(self):
        import server

        listing = (
            "2: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever\n"
            "3: wlan0    inet 192.168.1.5/24 brd 192.168.1.255 scope global wlan0\\       valid_lft forever\n"
            "4: eth0@if7    inet 192.168.1.9/24 brd 192.168.1.255 scope global eth0\\       valid_lft forever\n"
        )
        ranks = {"eth0": 0, "wlan0": 1, "docker0": 2}
        with mock.patch("subprocess.check_output", return_value=listing), mock.patch.object(
            server, "_link_rank", ranks.get
        ):
            self.assertEqual(server.detect_lan_ips(), ["192.168.1.9", "192.168.1.5", "172.17.0.1"])


class Downloads(ServerCase):
    def setUp(self):
        super().setUp()
        self.blob = os.urandom(300_000)
        self.file = self.call("PUT", "/api/files", self.blob, {"X-File-Name": "a.bin"})[1]["file"]
        self.url = f"/api/files/{self.file['id']}"

    def get(self, **headers):
        res, body = self.call("GET", self.url, headers={k.replace("_", "-"): v for k, v in headers.items()})
        return res.status, body

    def test_ranges(self):
        self.assertEqual(self.get(Range="bytes=100-199"), (206, self.blob[100:200]))
        self.assertEqual(self.get(Range="bytes=299990-"), (206, self.blob[-10:]))
        self.assertEqual(self.get(Range="bytes=-10"), (206, self.blob[-10:]))
        self.assertEqual(self.get(Range="bytes=0-9999999"), (206, self.blob))
        for bad in ("bytes=300000-", "bytes=5-1", "bytes=x-y", "bytes=-0"):
            self.assertEqual(self.get(Range=bad)[0], 416, bad)

    def test_resume_only_if_unchanged(self):
        etag = self.call("GET", self.url)[0].headers["ETag"]
        self.assertEqual(self.get(Range="bytes=5-9", If_Range=etag), (206, self.blob[5:10]))
        self.assertEqual(self.get(Range="bytes=5-9", If_Range='"other"'), (200, self.blob))

    def test_connection_is_reused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.call("GET", "/api/health", conn=conn)
        sock = conn.sock
        self.assertEqual(self.call("GET", "/api/files/nope", conn=conn)[0].status, 404)
        self.assertEqual(self.call("POST", "/api/clips", b"not json", conn=conn)[0].status, 400)
        self.assertEqual(self.call("PUT", "/api/uploads/nope/0", b"x" * PART, conn=conn)[0].status, 404)
        self.assertEqual(self.call("GET", self.url, conn=conn)[1], self.blob)
        self.assertIs(conn.sock, sock)
        conn.close()

    def test_speed_endpoints(self):
        self.assertEqual(len(self.call("GET", "/api/speed?bytes=1000000")[1]), 1_000_000)
        self.assertEqual(self.call("POST", "/api/speed", b"x" * 1_000_000)[0].status, 200)
        self.assertEqual(self.call("GET", "/api/speed?bytes=x")[0].status, 400)

    def test_static_files_stay_inside_their_folder(self):
        self.assertEqual(self.call("GET", "/")[0].status, 200)
        for path in ("/../server.py", "/%2e%2e/server.py", "/nope"):
            self.assertEqual(self.call("GET", path)[0].status, 404)

    def test_stops_quickly_with_live_clients(self):
        with socket.create_connection(("127.0.0.1", self.port)) as s:
            s.sendall(b"GET /api/events HTTP/1.1\r\n\r\n")
            self.assertIn(b"peers", s.recv(4096) + s.recv(4096))
            t = time.time()
            self.stop()
            self.assertLess(time.time() - t, 1.5)
        self.assertEqual((self.proc.returncode, self.errors), (0, ""))
        self.start()


if __name__ == "__main__":
    unittest.main()
