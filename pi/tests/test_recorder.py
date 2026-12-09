"""tests for the --record recorder (adswap/recorder.py) and the two session tools (tools/session_report.py,
tools/session_to_game.py). temporary folders and synthetic numpy frames only: no broadcast pictures anywhere."""
import csv
import importlib.util
import itertools
import json
import re
import tempfile
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import recorder
from adswap.live import Actuator, Pipeline, Tick, run
from adswap.state import BREAK, GAME
from tests.test_detector import AD, GAME as G, frame, make_detector
from tests.test_live_readiness import MainHarness, cec_cmds

try:
    import cv2  # noqa: F401
    HAVE_CV2 = True
except ImportError:
    HAVE_CV2 = False

TOOLS = Path(__file__).resolve().parents[2] / "tools"
URL = "https://tv.youtube.com/watch/AbC123xyz?vp=0gEEdHRXZg%3D%3D"
URL2 = "https://tv.youtube.com/watch/Other_Chan-9"


def tool(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Clock:
    """wall clock that the frame source moves forward (1 s per frame)."""

    def __init__(self, t=1_763_400_000.0):
        self.t = t

    def __call__(self):
        return self.t


def img(c=0, shade=60):
    """a synthetic 640x360 frame; pixel (0,0) carries the class for the fake extractor."""
    a = np.full((360, 640, 3), shade, np.uint8)
    a[40:120, 100:300] = (shade * 3) % 255
    a[0, 0, 0] = c
    return a


def tick(t, state=GAME, p=0.1):
    return Tick(t, np.array([0.7, 0.1, 0.2]), p, state == BREAK, state, False)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "rec"
        self.clock = Clock()
        self.url = URL

    def make(self, **kw):
        kw.setdefault("threaded", False)
        kw.setdefault("rev_fn", lambda: "abc123")
        kw.setdefault("size_fn", lambda p: 0)
        kw.setdefault("free_fn", lambda p: 500e9)
        rec = recorder.Recorder(self.root, url=lambda: self.url, clock=self.clock, **kw)
        self.assertTrue(rec.start())
        self.addCleanup(rec.close)
        return rec

    def feed(self, rec, n, state=GAME, t0=None):
        """n frames + n ticks through the recorder, one second apart, the way live.run drives it."""
        t0 = self.clock.t if t0 is None else t0
        for i in range(n):
            rec.on_frame(float(i), img(i % 3))
            rec.on_tick(tick(float(i), state))
            self.clock.t += 1.0

    def sessions(self):
        return sorted(p for p in self.root.iterdir() if p.is_dir())

    def ticks(self, folder):
        with open(folder / "ticks.csv", newline="") as f:
            return list(csv.DictReader(f))

    def events(self, folder):
        return [json.loads(x) for x in (folder / "events.jsonl").read_text().splitlines()]


@unittest.skipUnless(HAVE_CV2, "needs opencv")
class RecorderTests(Base):
    def test_frames_ticks_events_and_meta_land_in_one_session_folder(self):
        model = Path(self.tmp.name) / "m.onnx"
        model.write_bytes(b"not really a model")
        rec = self.make(models=[str(model)], args={"fps": 1.0, "max_cover_s": 540})
        self.feed(rec, 5)
        rec.close()
        [s] = self.sessions()
        self.assertRegex(s.name, r"^\d{8}-\d{6}_AbC123xyz$")
        frames = sorted((s / "frames").glob("*.jpg"))
        self.assertEqual(len(frames), 5)
        self.assertTrue(all(re.fullmatch(r"\d{13}\.jpg", p.name) for p in frames))
        back = cv2.imread(str(frames[0]))
        self.assertEqual(back.shape, (360, 640, 3))   # the frame as captured, not squashed
        rows = self.ticks(s)
        self.assertEqual(list(rows[0]), recorder.TICK_FIELDS)
        self.assertEqual(len(rows), 5)
        self.assertEqual([r["frame"] + ".jpg" for r in rows], [p.name for p in frames])  # each tick names its frame
        self.assertEqual(rows[0]["state"], GAME)
        ev = self.events(s)
        self.assertEqual([e["event"] for e in ev], ["start", "stop"])
        self.assertEqual(ev[-1]["frames"], 5)
        meta = json.loads((s / "meta.json").read_text())
        self.assertEqual(meta["url"], URL)
        self.assertEqual(meta["git"], "abc123")
        self.assertEqual(meta["models"][0]["name"], "m.onnx")
        self.assertEqual(meta["models"][0]["sha1"], recorder.file_sha1(model))
        self.assertEqual(meta["args"]["max_cover_s"], 540)

    def test_a_new_session_on_a_watch_url_change_not_on_a_query_change(self):
        rec = self.make(url_every_s=1.0)
        self.feed(rec, 3)
        self.url = URL.split("?")[0] + "?vp=different"
        self.feed(rec, 3)
        self.url = URL2
        self.feed(rec, 4)
        rec.close()
        a, b = self.sessions()
        self.assertTrue(a.name.endswith("_AbC123xyz"))
        self.assertTrue(b.name.endswith("_Other_Chan-9"))
        self.assertEqual(len(list((a / "frames").glob("*.jpg"))), 6)
        self.assertEqual(len(list((b / "frames").glob("*.jpg"))), 4)
        self.assertEqual(len(self.ticks(a)) + len(self.ticks(b)), 10)
        urls = [e["url"] for e in self.events(a) if e["event"] == "url"]
        self.assertIn(URL2, urls)                     # the change is logged in the old session
        self.assertEqual(self.events(a)[-1]["why"], "new session")

    def test_url_read_failing_keeps_recording(self):
        def boom():
            raise ConnectionError("devtools down")
        rec = recorder.Recorder(self.root, url=boom, clock=self.clock, threaded=False, size_fn=lambda p: 0,
                                free_fn=lambda p: 500e9, rev_fn=lambda: None)
        self.assertTrue(rec.start())
        with self.assertLogs("adswap.recorder", "WARNING"):
            self.feed(rec, 3)
        rec.close()
        [s] = self.sessions()
        self.assertTrue(s.name.endswith("_nowatch"))
        self.assertEqual(len(list((s / "frames").glob("*.jpg"))), 3)
        self.assertTrue(rec.started)

    def test_max_gb_stops_frames_but_not_ticks(self):
        rec = self.make(max_gb=1.0, size_fn=lambda p: 2e9)
        with self.assertLogs("adswap.recorder", "ERROR") as cm:
            self.feed(rec, 6)
        rec.close()
        [s] = self.sessions()
        self.assertEqual(list((s / "frames").glob("*.jpg")), [])
        self.assertEqual(len(self.ticks(s)), 6)
        self.assertEqual(sum("no more frames" in x for x in cm.output), 1)   # said once
        self.assertIn("frames_off", [e["event"] for e in self.events(s)])

    def test_max_gb_counts_what_it_writes(self):
        rec = self.make(max_gb=1.0, size_fn=lambda p: 1e9 - 1)   # one frame over the limit
        with self.assertLogs("adswap.recorder", "ERROR"):
            self.feed(rec, 4)
        rec.close()
        [s] = self.sessions()
        self.assertEqual(len(list((s / "frames").glob("*.jpg"))), 1)
        self.assertEqual(len(self.ticks(s)), 4)

    def test_min_free_stops_frames_but_not_ticks(self):
        free = [500e9]
        rec = self.make(min_free_gb=10.0, free_fn=lambda p: free[0], check_s=2.0)
        self.feed(rec, 3)
        free[0] = 5e9
        with self.assertLogs("adswap.recorder", "ERROR") as cm:
            self.feed(rec, 5)
        rec.close()
        [s] = self.sessions()
        n = len(list((s / "frames").glob("*.jpg")))
        self.assertGreaterEqual(n, 3)
        self.assertLess(n, 8)
        self.assertEqual(len(self.ticks(s)), 8)
        self.assertEqual(sum("GB free" in x for x in cm.output), 1)

    def test_refuses_inside_a_git_work_tree(self):
        repo = Path(self.tmp.name) / "repo"
        (repo / ".git").mkdir(parents=True)
        target = repo / "some" / "rec"
        rec = recorder.Recorder(target, threaded=False)
        with self.assertLogs("adswap.recorder", "ERROR") as cm:
            self.assertFalse(rec.start())
        self.assertIn("git work tree", cm.output[0])
        self.assertFalse(target.exists())
        rec.on_frame(0.0, img())     # a refused recorder is a no-op, never an error
        rec.on_tick(tick(0.0))
        self.assertFalse(target.exists())
        self.assertIsNone(recorder.git_work_tree(Path(self.tmp.name) / "elsewhere"))

    def test_from_args_off_and_refused_give_none(self):
        class A:
            record = None
        self.assertIsNone(recorder.from_args(A()))
        repo = Path(self.tmp.name) / "repo"
        (repo / ".git").mkdir(parents=True)

        class B:
            record = str(repo / "rec")
            model = detector = clip_model = None
            record_max_gb, record_min_free_gb = 20.0, 10.0
        with self.assertLogs("adswap.recorder", "ERROR"):
            self.assertIsNone(recorder.from_args(B(), threaded=False))

    def test_never_overwrites_a_frame_or_a_session_folder(self):
        rec = self.make()
        rec.on_frame(0.0, img())
        rec.on_frame(1.0, img())       # same clock reading: same ms
        rec.close()
        [s] = self.sessions()
        self.assertEqual(len(list((s / "frames").glob("*.jpg"))), 2)
        rec2 = self.make()               # same second, same channel: a second folder, not the first one again
        rec2.on_frame(0.0, img())
        rec2.close()
        self.assertEqual(len(self.sessions()), 2)

    def test_set_enabled_off_and_on(self):
        rec = self.make()
        self.feed(rec, 2)
        rec.set_enabled(False)
        self.feed(rec, 3)
        rec.set_enabled(True)
        self.feed(rec, 2)
        rec.close()
        a, b = self.sessions()
        self.assertEqual(len(self.ticks(a)), 2)
        self.assertEqual(len(self.ticks(b)), 2)
        self.assertIn("recording_off", [e["event"] for e in self.events(a)])

    def test_a_failing_write_turns_recording_off_and_the_loop_goes_on(self):
        rec = self.make()
        calls = []
        pi, tv = cec_cmds(calls)
        act = Actuator(pi, tv)
        pipe = Pipeline(make_detector(), 1.0)
        feats = {0: G, 2: AD}
        seq = [G] * 30 + [AD] * 60 + [G] * 60
        frames = ((float(i), img(c)) for i, c in enumerate(seq))
        with mock.patch("cv2.imencode", side_effect=OSError("disk on fire")), \
                self.assertLogs("adswap.recorder", "ERROR") as cm, self.assertLogs("adswap.live", "INFO"):
            run(rec.wrap(frames), lambda im: frame(feats[int(im[0, 0, 0])]), pipe, act, False, on_result=rec.on_tick)
        self.assertEqual(calls, ["pi", "tv"])         # the cover went up and down as without the recorder
        self.assertFalse(rec.enabled)
        self.assertEqual(sum("recording is OFF" in x for x in cm.output), 1)
        [s] = self.sessions()
        self.assertEqual(list((s / "frames").glob("*.jpg")), [])
        self.assertIn("error", [e["event"] for e in self.events(s)])

    def test_a_raising_shown_or_broken_tick_never_escapes(self):
        rec = self.make(shown=lambda: 1 / 0)
        self.feed(rec, 2)                              # shown failing = empty column, still recording
        self.assertTrue(rec.enabled)
        with self.assertLogs("adswap.recorder", "ERROR"):
            rec.on_tick(object())                      # not a Tick: off, but no exception
        self.assertFalse(rec.enabled)
        rec.on_frame(9.0, img())

    def test_threaded_writer_drains_on_close(self):
        rec = self.make(threaded=True)
        self.feed(rec, 8)
        rec.close()
        [s] = self.sessions()
        self.assertEqual(len(list((s / "frames").glob("*.jpg"))), 8)
        self.assertEqual(len(self.ticks(s)), 8)
        self.assertEqual(self.events(s)[-1]["event"], "stop")

    def test_threaded_full_queue_drops_instead_of_waiting(self):
        rec = self.make(threaded=True, queue_max=2)
        slow = rec._handle

        def handle(item):
            time.sleep(0.05)
            slow(item)
        rec._handle = handle
        t0 = time.monotonic()
        with self.assertLogs("adswap.recorder", "WARNING"):
            for i in range(20):
                rec.on_frame(float(i), img())
                self.clock.t += 1
        self.assertLess(time.monotonic() - t0, 0.5)    # the loop never waited for the disk
        self.assertGreater(rec.dropped, 0)
        rec.close()

    def test_watch_id(self):
        self.assertEqual(recorder.watch_id(URL), "AbC123xyz")
        self.assertEqual(recorder.watch_id("https://tv.youtube.com/watch?v=Q_1-z"), "Q_1-z")
        self.assertIsNone(recorder.watch_id("https://tv.youtube.com/browse/live"))
        self.assertIsNone(recorder.watch_id(None))
        self.assertEqual(recorder.watch_id("https://tv.youtube.com/watch/a/../b%2F"), "a")


@unittest.skipUnless(HAVE_CV2, "needs opencv")
class MainRecordTests(MainHarness, unittest.TestCase):
    """live.main --player --record with the hardware mocked: same cover calls as without it, plus the files."""

    def frames(self):
        for i, c in enumerate([G] * 30 + [AD] * 60 + [G] * 40):
            yield float(i), img(c)

    def extract(self, im):
        return frame({0: G, 2: AD}[int(im[0, 0, 0])])

    def test_record_flag_saves_frames_and_ticks_and_leaves_the_cover_alone(self):
        self.run_main(["--player"], self.frames, extract=self.extract, player_mode=True)
        plain = list(self.calls)
        made, real = [], recorder.from_args

        wall = itertools.count(1_700_000_000)

        def inline(*a, **k):   # the fake source has no 1 s pacing: write inline so no frame is dropped, and step the
            # clock a second per reading (on a fast machine 130 frames in a few real ms run out of free <ms>.jpg names)
            made.append(real(*a, threaded=False, clock=lambda: float(next(wall)), **k))
            return made[-1]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(recorder, "from_args", inline):
            with self.assertLogs("adswap.recorder", "INFO"):
                self.run_main(["--player", "--record", f"{d}/rec"], self.frames, extract=self.extract, player_mode=True)
            made[0].close()
            self.assertEqual(self.calls, plain)
            self.assertIn("pi", plain)
            [s] = list(Path(d, "rec").iterdir())
            self.assertEqual(len(list((s / "frames").glob("*.jpg"))), 130)
            with open(s / "ticks.csv") as f:
                rows = list(csv.DictReader(f))
            self.assertGreaterEqual(len(rows), 128)
            self.assertIn(BREAK, {r["state"] for r in rows})
            self.assertIn(BREAK, {r["shown"] for r in rows})
            meta = json.loads((s / "meta.json").read_text())
            self.assertEqual(meta["args"]["record"], f"{d}/rec")

    def test_record_inside_a_repo_is_refused_and_live_runs_on(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".git").mkdir()
            with self.assertLogs("adswap.recorder", "ERROR"):
                self.run_main(["--player", "--record", f"{d}/rec"], self.frames, extract=self.extract, player_mode=True)
            self.assertIn("pi", self.calls)
            self.assertFalse(Path(d, "rec").exists())


def write_ticks(folder, rows):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "frames").mkdir(exist_ok=True)
    with open(folder / "ticks.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(recorder.TICK_FIELDS)
        for wall, state, shown in rows:
            ms = int(wall * 1000)
            (folder / "frames" / f"{ms}.jpg").write_bytes(b"x")   # placeholder bytes: the report never decodes them
            w.writerow([f"{wall:.3f}", f"{wall - rows[0][0]:.2f}", .1, .1, .8, .9 if state == BREAK else .1,
                        int(state == BREAK), state, shown, ms])


def timeline(t0, spec):
    """[(seconds, state, shown)] -> one row per second."""
    rows, t = [], t0
    for secs, state, shown in spec:
        for _ in range(secs):
            rows.append((t, state, shown))
            t += 1.0
    return rows


class SessionReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Path(self.tmp.name) / "20261117-190000_AbC"
        self.t0 = 1_763_400_000.0
        self.rows = timeline(self.t0, [
            (100, GAME, GAME),
            (150, BREAK, BREAK),     # 1: a normal break
            (300, GAME, GAME),
            (5, BREAK, BREAK),       # 2: short
            (200, GAME, GAME),
            (540, BREAK, BREAK),     # 3: hit the cap
            (400, GAME, GAME),
            (60, BREAK, GAME),       # 4: adswap was off on the phone
            (300, GAME, GAME),
            (30, BREAK, BREAK),      # 5: ends in a hole in the ticks
        ])
        tail = timeline(self.rows[-1][0] + 60, [(100, GAME, GAME)])
        write_ticks(self.s, self.rows + tail)
        (self.s / "meta.json").write_text(json.dumps({"url": URL, "args": {"max_cover_s": 540.0}}))
        self.marks = Path(self.tmp.name) / "marks.jsonl"
        ep1 = self.t0 + 100
        self.marks.write_text("\n".join(json.dumps(m) for m in [
            {"ts": ep1 + 30, "kind": "not_ad"},
            {"ts": self.t0 + 400, "kind": "ad"},              # nowhere near a cover
            {"ts": self.t0 - 86400, "kind": "ad"},            # another day: ignored
        ]) + "\nnot json\n")
        self.rep = tool("session_report")

    def run_report(self):
        import io
        out = io.StringIO()
        eps, lonely = self.rep.report(self.s, self.marks, out=out)
        return eps, lonely, out.getvalue()

    def test_episodes_and_flags(self):
        eps, lonely, text = self.run_report()
        self.assertEqual([round(e["length"]) for e in eps], [150, 5, 540, 60, 30])
        flags = [e["flags"] for e in eps]
        self.assertEqual(flags[0], ["mark:not_ad"])
        self.assertEqual(flags[1], ["short"])
        self.assertEqual(flags[2], ["max-cover"])
        self.assertEqual(flags[3], ["not-shown"])
        self.assertEqual(flags[4], ["gap"])
        self.assertEqual([m["kind"] for m in lonely], ["ad"])
        self.assertIn("flagged: 5 of 5", text)
        self.assertIn("likely a missed ad", text)
        self.assertIn("5 episodes", text)

    def test_cap_from_the_command_line_wins(self):
        eps = self.rep.episodes(self.rep.read_ticks(self.s))
        self.rep.flag(eps, max_cover_s=0.0)
        self.assertNotIn("max-cover", eps[2]["flags"])

    def test_review_page_uses_only_relative_local_frames(self):
        self.run_report()
        page = self.s / "review.html"
        self.assertTrue(page.exists())

        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.refs = []

            def handle_starttag(self, tag, attrs):
                self.refs += [v for k, v in attrs if k in ("src", "href", "data", "srcset", "action")]
        p = Links()
        text = page.read_text()
        p.feed(text)
        self.assertTrue(p.refs)
        for r in p.refs:
            self.assertRegex(r, r"^frames/\d{13}\.jpg$")
            self.assertTrue((self.s / r).exists())
        self.assertNotRegex(text, r"https?:|//[a-z]|@import|url\(")
        # each episode shows frames around its start and its end
        first = self.rows[100][0]
        self.assertIn(f"frames/{int((first - 5) * 1000)}.jpg", text)
        self.assertIn(f"frames/{int((first + 150 + 5) * 1000)}.jpg", text)


class SessionToGameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Path(self.tmp.name) / "sess"
        t0 = 1_763_400_000.0
        rows = timeline(t0, [(700, GAME, GAME)]) + timeline(t0 + 700 + 120, [(660, GAME, GAME)]) \
            + timeline(t0 + 3000, [(60, GAME, GAME)])
        write_ticks(self.s, rows)
        (self.s / "meta.json").write_text(json.dumps({"url": URL, "watch_id": "AbC"}))
        self.mod = tool("session_to_game")

    def test_split_at_holes_and_leave_out_short_parts(self):
        out = Path(self.tmp.name) / "out"
        made = self.mod.convert(self.s, out, "nfl-test", gap_s=30, min_minutes=10, log=lambda *a: None)
        self.assertEqual([p.name for p in made], ["nfl-test-p1", "nfl-test-p2"])
        self.assertEqual(len(list(made[0].glob("*.jpg"))), 700)
        self.assertEqual(len(list(made[1].glob("*.jpg"))), 660)
        with open(made[0] / "detector.csv") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 700)
        self.assertEqual(json.loads((made[1] / "session_meta.json").read_text())["watch_id"], "AbC")
        with self.assertRaises(FileExistsError):      # never into (or over) an existing game
            self.mod.convert(self.s, out, "nfl-test", log=lambda *a: None)

    def test_refuses_a_repo(self):
        repo = Path(self.tmp.name) / "repo"
        (repo / ".git").mkdir(parents=True)
        with self.assertRaises(SystemExit):
            self.mod.convert(self.s, repo / "games", "x", log=lambda *a: None)
        self.assertFalse((repo / "games").exists())


if __name__ == "__main__":
    unittest.main()
