"""End-to-end tests. Each one runs a real server on a temporary folder and port.

    python3 -m unittest discover tests
"""

import gzip
import hashlib
import http.client
import io
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile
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

    def test_shared_files_named_part_survive_cleanup(self):
        file = self.call("PUT", "/api/files", b"keep me", {"X-File-Name": "movie.mkv.part"})[1]["file"]
        crumb = self.data / "files" / "0123456789ab.part"
        crumb.write_bytes(b"left by a crash")
        for path in self.data.glob("files/*"):
            os.utime(path, (1, 1))
        self.stop()
        self.start()
        self.assertEqual(self.call("GET", f"/api/files/{file['id']}")[1], b"keep me")
        self.assertFalse(crumb.exists())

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

    def test_gzipped_parts(self):
        data = b"a line of log text\n" * 200_000
        s = self.open(data)
        gz = {"Content-Encoding": "gzip"}
        for n in range((len(data) + PART - 1) // PART):
            raw = data[n * PART : (n + 1) * PART]
            url = f"/api/uploads/{s['id']}/{n}"
            self.assertEqual(self.call("PUT", url, gzip.compress(raw + b"x"), gz)[0].status, 400)  # too long
            self.assertEqual(self.call("PUT", url, gzip.compress(raw)[:-20], gz)[0].status, 422)  # cut short
            self.assertEqual(self.call("PUT", url, b"not gzip", gz)[0].status, 422)
            res, out = self.call("PUT", url, gzip.compress(raw), {**gz, "X-Crc32": f"{zlib.crc32(raw):08x}"})
            self.assertEqual(res.status, 200)
        self.assertStored(out["file"], data)

    def test_download_while_uploading(self):
        data = os.urandom(PART * 4 + 99)
        s = self.open(data)
        self.part(s, data, 0)
        got = []
        reader = threading.Thread(target=lambda: got.append(self.call("GET", f"/api/files/{s['id']}")))
        reader.start()
        for n in (2, 4, 1, 3):  # out of order: the reader must still get the right bytes
            time.sleep(0.05)
            self.part(s, data, n)
        reader.join(10)
        self.assertEqual(sha(got[0][1]), sha(data))

    def test_download_fails_if_the_upload_is_cancelled(self):
        data = os.urandom(PART * 2)
        s = self.open(data)
        self.part(s, data, 0)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", f"/api/files/{s['id']}")
        res = conn.getresponse()
        self.assertEqual(res.read(PART), data[:PART])
        self.call("DELETE", f"/api/uploads/{s['id']}")
        with self.assertRaises((http.client.IncompleteRead, ConnectionError)):
            res.read()
        conn.close()

    def test_folder_as_zip(self):
        files = {"trip/a.txt": b"one", "trip/day 1/\u0c95.txt": os.urandom(700_000), "other.txt": b"x"}
        for name, data in [*files.items(), ("trip/a.txt", b"two")]:
            self.call("PUT", "/api/files", data, {"X-File-Name": urllib.parse.quote(name)})
        archive = zipfile.ZipFile(io.BytesIO(self.call("GET", "/api/zip?folder=trip")[1]))
        self.assertIsNone(archive.testzip())
        self.assertEqual(
            {n: archive.read(n) for n in archive.namelist()},
            {"trip/a.txt": b"two", "trip/a (2).txt": b"one", "trip/day 1/\u0c95.txt": files["trip/day 1/\u0c95.txt"]},
        )
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(self.call("GET", "/api/zip")[1])).namelist()), 4)
        self.assertEqual(self.call("GET", "/api/zip?folder=tri")[0].status, 404)
        self.assertEqual(len(self.call("DELETE", "/api/files?folder=trip")[1]["deleted"]), 3)
        self.assertEqual([f["name"] for f in self.call("GET", "/api/files")[1]["files"]], ["other.txt"])
        self.assertEqual(len(list(self.data.glob("files/*"))), 1)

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
            self.addCleanup(conn.close)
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
            self.addCleanup(conn.close)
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

    def test_send_survives_a_crash_that_loses_parts(self):
        data = os.urandom(PART * 150)
        (self.work / "big.bin").write_bytes(data)
        result = []
        job = threading.Thread(target=lambda: result.append(self.notes("send", "big.bin")))
        job.start()
        while job.is_alive():
            ups = self.call("GET", "/api/uploads")[1]["uploads"]
            if ups and ups[0]["have"] > PART * 20:
                break
            time.sleep(0.002)
        self.assertTrue(job.is_alive())
        self.stop(signal.SIGKILL)
        self.start()
        job.join(60)
        self.assertEqual(result[0][0], 0, result)
        self.assertStored(self.call("GET", "/api/files")[1]["files"][0], data)

    def test_same_file_alone_and_in_a_folder(self):
        (self.work / "trip").mkdir()
        (self.work / "trip" / "a.txt").write_text("a")
        self.notes("send", "trip/a.txt")
        self.notes("send", "trip")
        self.stop()
        self.start()
        self.notes("send", "trip")  # remembered across a restart: no copies
        names = sorted(f["name"] for f in self.call("GET", "/api/files")[1]["files"])
        self.assertEqual(names, ["a.txt", "trip/a.txt"])

    def test_awkward_names(self):
        trip = self.work / "trip"
        trip.mkdir()
        for i in range(5):
            Path(os.fsdecode(bytes(trip) + b"/bad\xff%d.txt" % i)).write_text("bad")
        (trip / ("\u0c95" * 80 + ".txt")).write_text("long")
        (trip / "z.txt").write_text("z")
        code, out = self.notes("send", "trip")
        self.assertEqual((code, len(self.call("GET", "/api/files")[1]["files"])), (0, 7), out)
        self.call("PUT", "/api/files", b"longer", {"X-File-Name": "trip/" + "%E0%B2%95" * 150 + ".txt"})
        code, out = self.notes("get", "trip", "-o", "back")
        self.assertEqual((code, len(self.tree(self.work / "back"))), (0, 8), out)

    def test_errors_are_explained(self):
        self.assertIn("Nothing is shared yet", self.notes("get", "x")[1])
        code, out = self.notes("send", "missing.txt")
        self.assertEqual((code, "Not a file or folder" in out), (1, True))


class Notes(ServerCase):
    def save(self, content, version=None, client="a", note="main"):
        body = {"content": content, "client_id": client}
        if version is not None:
            body["base_version"] = version
        res, out = self.call("PUT", f"/api/notes/{note}", body)
        return res.status, out

    def listen(self, client):
        s = socket.create_connection(("127.0.0.1", self.port))
        self.addCleanup(s.close)
        s.sendall(f"GET /api/events?client={client} HTTP/1.1\r\n\r\n".encode())
        s.settimeout(0.5)
        time.sleep(0.2)
        s.recv(65536)
        return s

    def heard(self, s):
        try:
            return s.recv(65536).decode()
        except TimeoutError:
            return ""

    def test_conflicting_save_is_refused_with_the_current_text(self):
        self.assertEqual(self.save("one", 1), (200, {"note": mock.ANY}))
        status, out = self.save("two", 1, "b")
        self.assertEqual((status, out["note"]["content"], out["note"]["version"]), (409, "one", 2))
        self.assertEqual(self.save("one", 1, "b")[0], 200)  # same text: a repeated save is no conflict
        self.assertEqual(self.save("two", 2, "b")[1]["note"]["version"], 3)
        self.assertEqual(self.save("no version, as curl would")[0], 200)

    def test_typing_is_not_sent_back_to_the_typist(self):
        a, b = self.listen("a"), self.listen("b")
        self.heard(a)
        self.save("hello", 1, "a")
        self.assertIn("hello", self.heard(b))
        self.assertNotIn("hello", self.heard(a))
        self.call("PUT", "/api/notes/main", {"title": "Renamed"})
        self.assertIn("Renamed", self.heard(a) + self.heard(b))

    def test_leaving_is_noticed_at_once(self):
        a, b = self.listen("a"), self.listen("b")
        self.heard(a)
        b.close()
        self.assertIn('"count":1', self.heard(a))

    def test_other_websites_are_refused(self):
        for origin, status in (("http://evil.example", 403), (f"http://127.0.0.1:{self.port}", 201)):
            res, _ = self.call("POST", "/api/clips", {"content": "x"}, {"Origin": origin})
            self.assertEqual(res.status, status)


@unittest.skipUnless(shutil.which("node"), "needs node")
class MergeText(unittest.TestCase):
    def merge(self, cases):
        script = f"const m=require({json.dumps(str(ROOT / 'static' / 'merge.js'))});" + (
            "console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(0)).map(c=>m(...c))))"
        )
        out = subprocess.run(["node", "-e", script], input=json.dumps(cases), capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_known_cases(self):
        cases = {
            ("a b c", "a b c", "a X c"): "a X c",
            ("a b c", "A b c", "a b C"): "A b C",
            ("log", "log mine", "log theirs"): "log theirs mine",
            ("log", "log hel", "log hello"): "log hello",  # a save whose answer got lost
            ("word", "ward", "wird"): "ward",
            ("1\n2\n3\n4\n5", "1\n2\nmine\n4\n5", "one\n2\n3\n4\nfive"): "one\n2\nmine\n4\nfive",
            ("1\n2\n3\n4\n5", "1\n3\n4\nm\n5", "1\n2\n3\nt\n4\n5\n6"): "1\n3\nt\n4\nm\n5\n6",
            ("", "mine", ""): "mine",
            ("gone", "", "gone"): "",
        }
        self.assertEqual(self.merge([list(c) for c in cases]), list(cases.values()))

    def test_deletions_and_long_notes(self):
        lines = [f"line {i}" for i in range(1, 8)]
        mine = ["ONE", *lines[1:6], "SEVEN"]
        theirs = lines[:3] + lines[4:]
        long = [f"{i} text" if i % 3 else "" for i in range(3000)]
        long_mine, long_theirs, both = long[:], long[:], long[:]
        long_mine[5] = both[5] = "mine a"
        long_mine[2500] = both[2500] = "mine b"
        long_theirs[1201] = both[1201] = "theirs"
        got = self.merge([["\n".join(x) for x in c] for c in ((lines, mine, theirs), (long, long_mine, long_theirs))])
        self.assertEqual(got[0].split("\n"), ["ONE", "line 2", "line 3", "line 5", "line 6", "SEVEN"])
        self.assertEqual(got[1].split("\n"), both)

    def test_edits_on_separate_lines_always_survive(self):
        rng = random.Random(1)
        cases, wanted = [], []
        for _ in range(400):
            base = [rng.choice(["", "x", "same", f"line {i}"]) for i in range(rng.randrange(6, 30))]
            mine, theirs, both = base[:], base[:], base[:]
            for at in range(0, len(base), 3):  # untouched lines in between
                side = rng.choice([mine, theirs, None])
                if side is not None:
                    side[at] = both[at] = f"edit {rng.random()}"
            cases.append(["\n".join(x) for x in (base, mine, theirs)])
            wanted.append(both)
        for (base, mine, theirs), got, both in zip(cases, self.merge(cases), wanted):
            for line in both:
                if line.startswith("edit"):
                    self.assertIn(line, got.split("\n"), (base, mine, theirs))


class Pin(ServerCase):
    pin = "4821"

    def test_cookie_and_header(self):
        self.assertEqual(self.call("GET", "/api/files")[0].status, 401)
        self.assertEqual(self.call("GET", "/api/files?pin=4821")[0].status, 401)  # never in a URL
        self.assertEqual(self.call("GET", "/api/files", headers={"X-Share-Pin": "4821"})[0].status, 200)
        self.assertEqual(self.call("POST", "/api/login", {"pin": "0000"})[0].status, 401)
        res, _ = self.call("POST", "/api/login", {"pin": "4821"})
        cookie = res.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("4821", cookie)
        cookie = {"Cookie": "other=1; " + cookie.split(";")[0]}
        self.assertEqual(self.call("GET", "/api/files", headers=cookie)[0].status, 200)
        self.stop()
        self.start()
        self.assertEqual(self.call("GET", "/api/files", headers=cookie)[0].status, 200)
        self.assertEqual((self.data / "secret").stat().st_mode & 0o777, 0o600)

    def test_guessing_is_slowed_down(self):
        cookie = {"Cookie": self.call("POST", "/api/login", {"pin": "4821"})[0].headers["Set-Cookie"].split(";")[0]}
        tries = [self.call("POST", "/api/login", {"pin": str(i)})[0].status for i in range(8)]
        self.assertEqual(tries, [401] * 5 + [429] * 3)
        self.assertEqual(self.call("POST", "/api/login", {"pin": "4821"})[0].status, 429)
        self.assertEqual(self.call("GET", "/api/files", headers=cookie)[0].status, 200)  # already in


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

    def test_shared_pages_cannot_run_scripts(self):
        page = self.call("PUT", "/api/files", b"<script>1</script>", {"X-File-Name": "a.html"})[1]["file"]
        head = self.call("GET", f"/api/files/{page['id']}?inline=1")[0].headers
        self.assertIn("sandbox", head["Content-Security-Policy"])
        self.assertIn("attachment", self.call("GET", f"/api/files/{page['id']}")[0].headers["Content-Disposition"])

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

    def test_page_can_ask_which_parts_arrived(self):
        data = os.urandom(3 * PART + 5)
        up = self.call("POST", "/api/uploads", {"key": "ask", "name": "ask.bin", "size": len(data)})[1]
        put = lambda n: self.call("PUT", f"/api/uploads/{up['id']}/{n}", data[n * PART : (n + 1) * PART])
        put(2)
        self.assertEqual(self.call("GET", f"/api/uploads/{up['id']}")[1], {"have": [2], "file": None})
        for n in (0, 1, 3):
            put(n)
        self.assertEqual(self.call("GET", f"/api/uploads/{up['id']}")[1]["file"]["size"], len(data))
        self.assertEqual(self.call("GET", "/api/uploads/nope")[0].status, 404)

    def test_page_can_report_a_problem(self):
        self.assertEqual(self.call("POST", "/api/report", json.dumps({"text": "x" * 5000}))[0].status, 200)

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
