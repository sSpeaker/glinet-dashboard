"""Tests of the alert log, Telegram delivery, metrics, node alerts, the status stream and the HTTP server;
no router or network needed."""
import gzip
import http.client
import importlib.util
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

REPO = Path(__file__).resolve().parent.parent
_tmp = tempfile.TemporaryDirectory()
ROOT = Path(_tmp.name)
# collector.py keeps its database next to itself: run a copy, so a real data/ folder is never touched
shutil.copy(REPO / "collector.py", ROOT)
shutil.copytree(REPO / "cards", ROOT / "cards", ignore=shutil.ignore_patterns("__pycache__"))
shutil.copy(REPO / "index.html", ROOT)
shutil.copytree(REPO / "fonts", ROOT / "fonts")
sys.path.insert(0, str(ROOT))
import collector as c  # noqa: E402


class Clock:
    """Stands in for time.time and time.sleep: sleeping only moves the clock."""

    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ClockTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        for name in ("time", "sleep"):
            patcher = mock.patch.object(c.time, name, getattr(self.clock, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        with c.METRICS.tx() as db:
            for table in ("alerts", "meta", "raw", "rollup"):
                db.execute(f"DELETE FROM {table}")


class AlertLogTest(ClockTest):
    ALERT = {"id": "card:x:disk", "level": "warning", "text": "disk"}

    def _acked(self):
        log = c.AlertLog()
        log.update([self.ALERT])
        log.act(self.ALERT["id"], "ack")
        for _ in range(10):  # 50 s: the last "seen" in the database is 50 s old when the restart comes
            self.clock.sleep(5)
            log.update([self.ALERT])
        return log

    def test_acknowledgement_survives_a_restart(self):
        self._acked()
        self.clock.sleep(12)
        log = c.AlertLog()
        log.update([])  # the cards are still loading
        self.clock.sleep(30)
        self.assertTrue(log.update([self.ALERT])[0]["acked"])

    def test_alert_that_cleared_during_a_restart_ends(self):
        self._acked()
        self.clock.sleep(12)
        log = c.AlertLog()
        log.update([])
        self.assertEqual(log.history(), [])
        self.clock.sleep(c.AlertLog.WARMUP)
        log.update([])
        self.assertEqual([a["id"] for a in log.history()], [self.ALERT["id"]])
        self.assertFalse(log.update([self.ALERT])[0]["acked"])

    def test_acknowledgement_ends_with_the_occurrence(self):
        log = self._acked()
        self.clock.sleep(c.AlertLog.GRACE + 1)
        log.update([])
        self.assertFalse(log.update([self.ALERT])[0]["acked"])


class TelegramTest(ClockTest):
    def setUp(self):
        super().setUp()
        self.telegram = c.TelegramAlerts()
        self.sent = []

    def _deliver(self, post):
        with mock.patch.object(self.telegram, "_post", post), self.assertLogs(c.LOG, "WARNING") as logs:
            self.telegram._deliver(self.clock.now, "disk failed")
        return "\n".join(logs.output)

    def test_message_waits_for_the_internet(self):
        back = self.clock.now + 3 * 3600

        def post(text):
            if self.clock.now < back:
                raise URLError("no route")
            self.sent.append(text)
        self._deliver(post)
        self.assertEqual(len(self.sent), 1)
        self.assertRegex(self.sent[0], r"^disk failed\n\(delayed by 3 h \d+ min\)$")

    def test_message_is_dropped_after_a_day(self):
        def post(text):
            raise URLError("no route")
        self.assertIn("dropped", self._deliver(post))

    def test_broken_answer_is_retried_without_logging_its_text(self):
        def post(text):
            if not self.sent:
                self.sent.append("failed once")
                raise http.client.InvalidURL("/botSECRET/sendMessage")
            self.sent.append(text)
        self.assertNotIn("SECRET", self._deliver(post))
        self.assertEqual(self.sent[-1], "disk failed")


class MetricsTest(ClockTest):
    def _rows(self):
        with c.METRICS.tx() as db:
            return db.execute("SELECT v FROM raw WHERE series = 'a' ORDER BY ts").fetchall()

    def test_flush_in_the_middle_of_a_slot_keeps_all_its_points(self):
        for value in (0, 0, 1):
            c.METRICS.record("a", value)
            c.METRICS.flush()
            self.clock.sleep(8)
        self.assertEqual(self._rows(), [])
        self.clock.sleep(c.Metrics.SLOT)
        c.METRICS.flush()
        self.assertAlmostEqual(self._rows()[0][0], 1 / 3)

    def test_shutdown_writes_the_unfinished_slot(self):
        c.METRICS.record("a", 5)
        c.METRICS.flush(everything=True)
        self.assertEqual(self._rows(), [(5.0,)])


class NodeAlertsTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("node_card", ROOT / "cards" / "node" / "card.py")
        self.card = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.card)

    def _alerts(self, **data):
        level = {"warning": 85, "critical": 95}
        options = {"cpu_temp": level, "memory": level, "filesystem": level, "disk_temp": level, "smart_max_age_minutes": 60}
        base = {"temp": None, "mem": {"total": 0, "used": 0}, "fs": [], "disks": [], "smart_age": None, "failed": [],
                "ecc": {"uncorrectable": 0, "correctable": 0}, "containers": [], "guests": []}
        return {a["id"]: a["level"] for a in self.card.alerts({**base, **data}, options)}

    def test_each_filesystem_problem_has_its_own_id(self):
        disk = {"mount": "/d", "size": 100, "used": 94}
        self.assertEqual(self._alerts(fs=[disk]), {"fs:/d:full": "warning"})
        self.assertEqual(self._alerts(fs=[{**disk, "missing": "not mounted"}]), {"fs:/d:gone": "critical"})
        self.assertEqual(self._alerts(fs=[{**disk, "readonly": True}]), {"fs:/d:readonly": "critical"})

    def test_each_failed_service_has_its_own_id(self):
        self.assertEqual(self._alerts(failed=["a.service", "b.service"]),
                         {"failed:a.service": "warning", "failed:b.service": "warning"})


class StateTest(unittest.TestCase):
    def setUp(self):
        self.state = c.State()

    def _changes(self, seen):
        seq, message = self.state.changes(seen, 0)
        return seq, json.loads(message)

    def test_a_new_page_gets_everything(self):
        self.state.ok("router", {"uptime": 1})
        self.state.fail("dns", "no answer")
        seq, msg = self._changes(0)
        self.assertTrue(msg["full"])
        self.assertEqual(msg["sources"]["router"]["data"], {"uptime": 1})
        self.assertEqual(msg["sources"]["dns"], {"data": None, "updated": None, "error": "no answer"})
        self.assertEqual(self._changes(seq)[1]["sources"], {})

    def test_only_changed_sources_travel(self):
        self.state.ok("router", {"uptime": 1})
        self.state.ok("card:a", {"big": "x" * 1000})
        seq, _ = self._changes(0)
        self.state.ok("router", {"uptime": 2})
        self.state.ok("card:a", {"big": "x" * 1000})  # polled again, same answer
        seq, msg = self._changes(seq)
        self.assertFalse(msg["full"])
        self.assertEqual(list(msg["sources"]), ["router"])
        self.assertEqual(list(msg["fresh"]), ["card:a"])
        self.assertEqual(msg["fresh"]["card:a"], self.state.source("card:a")["updated"])

    def test_error_and_recovery_are_changes(self):
        self.state.ok("wan", {"up": True})
        seq, _ = self._changes(0)
        self.state.fail("wan", "timeout")
        seq, msg = self._changes(seq)
        self.assertEqual(msg["sources"]["wan"]["error"], "timeout")
        self.assertEqual(msg["sources"]["wan"]["data"], {"up": True})  # the last good data stays
        self.state.fail("wan", "timeout")
        seq, msg = self._changes(seq)
        self.assertEqual(msg["sources"], {})
        self.state.ok("wan", {"up": True})
        self.assertIsNone(self._changes(seq)[1]["sources"]["wan"]["error"])

    def test_removed_cards_are_named(self):
        self.state.ok("card:a", 1)
        self.state.ok("card:b", 2)
        seq, _ = self._changes(0)
        self.state.prune("card:", {"a"})
        seq, msg = self._changes(seq)
        self.assertEqual(msg["gone"], ["card:b"])
        self.assertNotIn("card:b", json.loads(self.state.snapshot())["sources"])

    def test_waits_for_news(self):
        self.state.ok("router", 1)
        seq, _ = self._changes(0)
        threading.Timer(0.05, self.state.ok, ("router", 2)).start()
        _, message = self.state.changes(seq, 5)
        self.assertEqual(json.loads(message)["sources"]["router"]["data"], 2)

    def test_the_device_list_stays_out_of_the_status(self):
        gl = mock.Mock()
        gl.call.return_value = {"clients": [
            {"mac": "aa:00:00:00:00:01", "name": "tv", "online": True, "rx": 5000, "tx": 10},
            {"mac": "aa:00:00:00:00:02", "name": "idle", "online": True, "rx": 10, "tx": 0},
            {"mac": "aa:00:00:00:00:03", "name": "away", "online": False}]}
        with mock.patch.object(c, "DEVICES", c.Devices(ROOT / "data" / "devices-test.json")):
            self.state.ok("clients", c.poll_clients(gl, self.state))
        status = json.loads(self.state.snapshot())["sources"]
        self.assertEqual(status["clients"]["data"], {"online": 2, "total": 3, "top": [{"name": "tv", "down": 5000}]})
        self.assertNotIn("devices", status)
        self.assertNotIn("devices", self._changes(0)[1]["sources"])
        self.assertEqual(len(self.state.data("devices")["devices"]), 3)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = c.ThreadingHTTPServer(("127.0.0.1", 0), c.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        c.STATE.ok("router", {"uptime": 1, "pad": "x" * 2000})
        c.STATE.ok("devices", {"devices": [{"mac": "AA", "name": "tv"}]})

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _get(self, path, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        return resp, resp.read()

    def test_page_is_compressed_and_revalidated(self):
        resp, body = self._get("/", **{"Accept-Encoding": "gzip"})
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(body), (ROOT / "index.html").read_bytes())
        self.assertLess(len(body), (ROOT / "index.html").stat().st_size / 3)
        again, nothing = self._get("/", **{"If-None-Match": resp.getheader("ETag")})
        self.assertEqual((again.status, nothing), (304, b""))
        plain, body = self._get("/")
        self.assertIsNone(plain.getheader("Content-Encoding"))
        self.assertEqual(body, (ROOT / "index.html").read_bytes())

    def test_status_is_compressed_only_when_asked(self):
        resp, body = self._get("/api/status", **{"Accept-Encoding": "gzip, br"})
        self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
        self.assertIn("router", json.loads(gzip.decompress(body))["sources"])
        resp, body = self._get("/api/status")
        self.assertIsNone(resp.getheader("Content-Encoding"))
        self.assertNotIn("devices", json.loads(body)["sources"])

    def test_fonts(self):
        resp, body = self._get("/fonts/ibm-plex-sans-latin.woff2", **{"Accept-Encoding": "gzip"})
        self.assertEqual((resp.status, resp.getheader("Content-Type"), resp.getheader("Content-Encoding")), (200, "font/woff2", None))
        self.assertEqual(body[:4], b"wOF2")
        self.assertIn("max-age", resp.getheader("Cache-Control"))
        self.assertEqual(self._get("/fonts/../collector.py")[0].status, 404)
        self.assertEqual(self._get("/fonts/README.md")[0].status, 404)

    def test_every_font_of_the_page_is_served(self):
        import re
        for name in set(re.findall(r"fonts/([\w-]+\.woff2)", (ROOT / "index.html").read_text(encoding="utf-8"))):
            self.assertEqual(self._get(f"/fonts/{name}")[0].status, 200, name)

    def test_devices(self):
        resp, body = self._get("/api/devices")
        self.assertEqual(json.loads(body)["devices"], [{"mac": "AA", "name": "tv"}])

    def test_event_stream_sends_everything_then_the_changes(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", "/api/events?every=1")
        resp = conn.getresponse()
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(resp.getheader("X-Accel-Buffering"), "no")

        def message():
            line = resp.fp.readline()
            self.assertTrue(line.startswith(b"data: "), line)
            self.assertEqual(resp.fp.readline(), b"\n")
            return json.loads(line[6:])
        first = message()
        self.assertTrue(first["full"])
        self.assertIn("router", first["sources"])
        self.assertNotIn("devices", first["sources"])
        c.STATE.ok("wan", {"rx": 1})
        second = message()
        self.assertFalse(second["full"])
        self.assertEqual(list(second["sources"]), ["wan"])
        conn.close()


if __name__ == "__main__":
    unittest.main()
