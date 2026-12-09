"""tests for adswap/heartbeat.py: what the health ping says, and that it never says what is on."""
import configparser
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from adswap import control, heartbeat

ROOT = Path(__file__).resolve().parents[1]
PUSH = "https://kuma.example:3001/api/push/AbC123?status=up&msg=OK&ping="
NOW = 1_800_000_000.0


def status(d, now=NOW, **fields):
    control.write_json(Path(d) / "status.json", {"ts": now, "pid": 1, **fields})


def query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query, keep_blank_values=True))


class PingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def ping(self, now=NOW, **kw):
        sent = []
        url = heartbeat.once(PUSH, self.d, now=now, send=sent.append, temp=55.0, hot=False, ver="abc123", **kw)
        self.assertEqual(sent, [url])
        return query(url), url

    def test_playing_is_up_ok(self):
        status(self.d, health="ok", state="GAME", url="https://tv.youtube.com/watch/SECRET", video_t=1234.5)
        q, _ = self.ping()
        self.assertEqual(q, {"status": "up", "msg": "ok vabc123 55C", "ping": ""})

    def test_never_sends_what_is_on(self):
        status(self.d, health="stalled", detail="frozen at Chiefs vs Broncos", state="BREAK", p_ad=0.93,
               url="https://tv.youtube.com/watch/SECRET?vp=x", video_t=99.0, title="Chiefs at Broncos")
        for now in (NOW, NOW + 400):
            status(self.d, now=now, health="stalled", detail="frozen at Chiefs vs Broncos",
                   url="https://tv.youtube.com/watch/SECRET", title="Chiefs at Broncos")
            q, url = self.ping(now=now)
            self.assertEqual(set(q), {"status", "msg", "ping"})
            for leak in ("SECRET", "Chiefs", "Broncos", "BREAK", "0.93", "frozen"):
                self.assertNotIn(leak, url)

    def test_monitor_query_is_replaced_not_kept(self):
        status(self.d, health="ok")
        _, url = self.ping()
        self.assertTrue(url.startswith("https://kuma.example:3001/api/push/AbC123?"))
        self.assertEqual(url.count("status="), 1)

    def test_stall_is_healing_then_down_after_bad_s(self):
        status(self.d, health="error_page", detail="an error occurred")
        self.assertEqual(self.ping()[0]["status"], "up")
        status(self.d, now=NOW + 60, health="error_page", detail="an error occurred")
        self.assertTrue(self.ping(now=NOW + 60)[0]["msg"].startswith("healing"))
        status(self.d, now=NOW + 301, health="error_page")
        q, _ = self.ping(now=NOW + 301)
        self.assertEqual((q["status"], q["msg"].split()[0]), ("down", "unhealthy"))
        status(self.d, now=NOW + 400, health="ok")   # healed: up at once, and the clock starts over
        self.assertEqual(self.ping(now=NOW + 400)[0]["status"], "up")
        status(self.d, now=NOW + 460, health="stalled")
        self.assertEqual(self.ping(now=NOW + 460)[0]["status"], "up")

    def test_idle_on_purpose_is_ok(self):
        for detail in heartbeat.IDLE_DETAILS:
            status(self.d, health="no_video", detail=detail)
            for now in (NOW, NOW + 1000):
                status(self.d, now=now, health="no_video", detail=detail)
                self.assertEqual(self.ping(now=now)[0]["msg"].split()[0], "ok", detail)

    def test_not_running(self):
        q, _ = self.ping()      # no status.json at all
        self.assertEqual(q["status"], "up")
        q, _ = self.ping(now=NOW + 301)
        self.assertEqual((q["status"], q["msg"].split()[0]), ("down", "not_running"))
        status(self.d, now=NOW, health="ok")   # an old file: live.py stopped writing it
        q, _ = self.ping(now=NOW + 700)
        self.assertEqual(q["msg"].split()[0], "not_running")

    def test_hot(self):
        status(self.d, health="ok")
        url = heartbeat.once(PUSH, self.d, now=NOW, temp=83.0, hot=True, ver="v1")
        self.assertEqual(query(url)["msg"], "ok hot vv1 83C")


class SmallTests(unittest.TestCase):
    def test_read_url(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "u"
            self.assertIsNone(heartbeat.read_url(path=p))
            p.write_text("https://k.example/api/push/x\n")
            self.assertEqual(heartbeat.read_url(path=p), "https://k.example/api/push/x")
            p.write_text("file:///etc/passwd\n")
            self.assertIsNone(heartbeat.read_url(path=p))

    def test_version_is_sanitised(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(heartbeat.version(d), "unknown")
            (Path(d) / "VERSION").write_text("v1.2-3-gabc&x=<y>\n")
            self.assertEqual(heartbeat.version(d), "v1.2-3-gabcxy")

    def test_throttled(self):
        class R:
            def __init__(self, out):
                self.stdout = out
        self.assertTrue(heartbeat.throttled(lambda *a, **k: R("throttled=0x50005\n")))
        self.assertFalse(heartbeat.throttled(lambda *a, **k: R("throttled=0x50000\n")))
        self.assertFalse(heartbeat.throttled(lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())))

    def test_main_without_url_does_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            heartbeat.URL_FILE, old = Path(d) / "missing", heartbeat.URL_FILE
            try:
                self.assertEqual(heartbeat.main(["--state-dir", d]), 0)
            finally:
                heartbeat.URL_FILE = old

    def test_timer_unit(self):
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read(ROOT / "systemd" / "adswap-heartbeat.timer")
        self.assertEqual(cp["Timer"]["OnUnitActiveSec"], "60")
        svc = (ROOT / "systemd" / "adswap-heartbeat.service").read_text()
        self.assertIn("-m adswap.heartbeat", svc)


if __name__ == "__main__":
    unittest.main()
