"""nerd mode: off by default, never says what's on, and can't hurt the loop or the remote when it breaks."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import control, nerd
from adswap.detector import CtxDetector, Detector, FastDetector
from adswap.live import Pipeline
from tests.test_remote import Base, Http

PI = Path(__file__).resolve().parents[1]
URL = "https://tv.youtube.com/watch/secret123"


def status(d, ts, covered=False, p=0.1, **kw):
    control.write_status(d, now=ts, health="ok", detail="", state="GAME", p_ad=p, covered=covered, enabled=True, override=None,
                         why="detector", p_frame=[0.7, 0.2, 0.1], enter=0.6, leave=0.3, url=URL, title="Big Game",
                         debug={"kind": "CtxDetector", "ms": [90.0, 40.0, 0.4]}, **kw)


class Brain(unittest.TestCase):
    def test_numbers_from_the_shipped_detectors(self):
        for cls, name in ((Detector, "model.npz"), (CtxDetector, "model_ctx.npz"), (FastDetector, "model_fast.npz")):
            det = cls.load(str(PI / "model" / name))
            pipe = Pipeline(det, 1.0)
            for t in range(5):
                pipe.add(float(t), np.zeros(det.dim, np.float32))
            pipe.step_ms = (40.0, 0.5)
            d = nerd.brain(pipe, mock.Mock(grab_ms=90.0))["debug"]
            self.assertEqual(d["kind"], cls.__name__)
            self.assertAlmostEqual(sum(d["belief"]), 1, places=2)
            self.assertAlmostEqual(d["belief"][2], float(det.alpha[2].sum()), places=3)
            self.assertEqual(d["ms"], [90.0, 40.0, 0.5])
            json.dumps(d)

    def test_anything_unexpected_is_just_missing(self):
        self.assertEqual(nerd.brain(None), {})
        self.assertEqual(nerd.brain(mock.Mock(detector=mock.Mock(alpha="?"))), {})


class PiNumbers(unittest.TestCase):
    def test_reads_a_pi(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            def put(p, s):
                (t / p).parent.mkdir(parents=True, exist_ok=True)
                (t / p).write_text(s)
            put("proc/stat", "cpu 1 1 1 1 1 1 1 1\ncpu0 100 0 0 100 0 0 0 0\n")
            put("proc/meminfo", "MemTotal: 8192000 kB\nMemAvailable: 6144000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
            put("sys/class/thermal/thermal_zone0/temp", "61234\n")
            put("sys/devices/platform/soc/soc:firmware/get_throttled", "50001\n")
            row = "(python) S 1 " + " ".join(["0"] * 9) + " {} 0 " + " ".join(["0"] * 6) + " 777"
            put("proc/42/stat", "42 " + row.format(100))
            put("proc/42/statm", "9 5000 1000")
            clock = [0.0]
            pi = nerd.Pi(t, proc=str(t / "proc"), sysfs=str(t / "sys"), clock=lambda: clock[0], vcgencmd="")
            pi.read(42)
            put("proc/stat", "cpu0 175 0 0 125 0 0 0 0\n")
            put("proc/42/stat", "42 " + row.format(300))
            clock[0] = 2.0
            r = pi.read(42)
        self.assertEqual((r["cpu"], r["temp_c"], r["mem"]["used_mb"]), ([75], 61.2, 2000))
        self.assertEqual(r["power"], {"now": ["low voltage"], "since_boot": ["low voltage", "throttled"]})
        self.assertEqual(r["procs"][0][:2], ["detector and cover", 100])

    def test_not_a_pi_is_blanks_not_a_crash(self):
        with tempfile.TemporaryDirectory() as t:
            r = nerd.Pi(t, proc=t + "/no", sysfs=t + "/no", vcgencmd="").read(1)
        self.assertIsNone(r["cpu"])
        self.assertIsNone(r["temp_c"])


class History(Base):
    def add(self, ts, **kw):
        status(self.d, ts, **kw)
        self.r.nerd.add(control.read_status(self.d, now=ts))

    def test_off_keeps_nothing(self):
        self.add(100.0)
        self.assertEqual(len(self.r.nerd.rows), 0)
        self.r.act("nerd_on")
        self.add(101.0)
        self.assertEqual(len(self.r.nerd.rows), 1)
        self.r.act("nerd_off")
        self.add(102.0)
        self.assertEqual(len(self.r.nerd.rows), 0)

    def test_what_changed_and_only_new_rows(self):
        self.r.act("nerd_on")
        self.add(100.0)
        self.add(101.0, covered=True, p=0.8)
        self.add(101.0 + nerd.KEEP_S, covered=False, p=0.2)
        v = self.r.nerd.view(control.read_status(self.d), since=0)
        self.assertEqual([e[1] for e in v["events"]], ["Cover up, detector, P(ad) 0.80", "Cover down, detector, P(ad) 0.20"])
        self.assertEqual([r[0] for r in v["rows"]], [101.0, 101.0 + nerd.KEEP_S])        # the first one is too old by now
        self.assertEqual(len(v["cols"]), len(v["rows"][0]))
        self.assertEqual(len(self.r.nerd.view({}, since=101.0)["rows"]), 1)


class Page(Http):
    def test_off_until_asked(self):
        self.assertEqual(self.req("GET", "/nerd")[0], 404)
        self.assertEqual(self.req("GET", "/api/nerd")[0], 404)
        self.assertFalse(self.req("GET", "/api/state")[1]["adswap"]["nerd"])
        self.assertTrue(self.req("POST", "/api/action", {"action": "nerd_on"})[1]["ok"])
        self.assertEqual(self.req("GET", "/nerd")[0], 200)
        self.assertTrue(self.req("GET", "/api/nerd")[1]["ok"])
        self.assertTrue(self.req("GET", "/api/state")[1]["adswap"]["nerd"])
        self.req("POST", "/api/action", {"action": "nerd_off"})
        self.assertEqual(self.req("GET", "/api/nerd")[0], 404)

    def test_same_gate_as_the_remote(self):
        self.r.act("nerd_on")
        self.assertEqual(self.req("GET", "/api/nerd", headers={"X-Adswap": None})[0], 403)
        self.assertEqual(self.req("GET", "/nerd", host="evil.example")[0], 403)
        self.stop()
        self.start(token="s3cret")
        self.assertEqual(self.req("GET", "/api/nerd")[0], 401)
        self.assertNotIn("s3cret", json.dumps(self.req("GET", "/api/nerd", headers={"X-Adswap-Token": "s3cret"})[1]))

    def test_never_says_whats_on(self):
        self.r.act("nerd_on")
        status(self.d, self.r.clock(), show={"title": "Big Game"})
        s = json.loads((self.d / "status.json").read_text())
        (self.d / "status.json").write_text(json.dumps({**s, "detail": f"stuck on {URL}"}))
        self.r.sample()
        got = json.dumps(self.req("GET", "/api/nerd")[1])
        self.assertIn("CtxDetector", got)
        for secret in ("secret123", "Big Game", "Zed Network"):
            self.assertNotIn(secret, got)

    def test_a_missing_page_or_bad_question_leaves_the_remote_alone(self):
        self.r.act("nerd_on")
        with mock.patch.object(nerd, "PAGE", self.d / "gone.html"):
            self.assertEqual(self.req("GET", "/nerd")[0], 404)
        self.assertEqual(self.req("GET", "/api/nerd?since=x")[0], 400)
        self.assertEqual(self.req("GET", "/")[0], 200)

    def test_page_is_self_contained(self):
        html = nerd.PAGE.read_text()
        self.assertNotRegex(html, r"(src|href)=\"(https?:)?//")
        self.assertNotIn("innerHTML", html)


class Command(unittest.TestCase):
    def test_skipper_nerd(self):
        with tempfile.TemporaryDirectory() as t:
            box = Path(t) / "box"
            (box / ".venv/bin").mkdir(parents=True)
            (box / ".venv/bin/python").write_text("#!/bin/sh\n")
            (box / ".venv/bin/python").chmod(0o755)
            (box / "skipper").write_text((PI / "skipper").read_text())
            run = lambda *a: subprocess.run(["bash", str(box / "skipper"), "nerd", *a], capture_output=True, text=True,
                                            env={"PATH": "/usr/bin:/bin", "HOME": t, "ADSWAP_STATE_DIR": t + "/state"})
            self.assertEqual(run().stdout.strip(), "off")
            r = run("on")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stdout, re.compile(r"http://\S+:8080/nerd"))
            self.assertEqual(run().stdout.strip(), "on")
            self.assertTrue(nerd.Nerd(t + "/state").on())
            run("off")
            self.assertEqual(run().stdout.strip(), "off")
            self.assertEqual(run("maybe").returncode, 2)


for _t in dir(Http):        # only the server is borrowed: its own tests run in test_remote
    if _t.startswith("test") and getattr(Page, _t) is getattr(Http, _t):
        setattr(Page, _t, None)
del Base, Http
