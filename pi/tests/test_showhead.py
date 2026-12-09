"""tests for --show-head (adswap/showhead.py: live survivor detection + the map rule tools/skipmap.py shares) and its
wiring in live.py / steer.py / control.py / remote.py. synthetic probabilities, fake encoders and fake tabs only."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import control, live, player, remote, showhead
from adswap.live import Actuator, Tick
from adswap.showhead import ShowDetector, ShowMode, breaks_from, median_filter, pick_mode
from adswap.state import BREAK, GAME
from adswap.steer import Steering
from tests.test_detector import make_detector

URL = "https://tv.youtube.com/watch/Surv1v0r_e1?vpp=2AEA"
URL2 = "https://tv.youtube.com/watch/Surv1v0r_e2?vpp=2AEA"


class Clock:
    def __init__(self, t=1000.0):
        self.now = t

    def __call__(self):
        return self.now


def feed(det, ps, t0=0.0, dt=1.0):
    """step the detector through ps at one frame per dt seconds; the hide flags."""
    return [det.step(t0 + i * dt, p)[1] for i, p in enumerate(ps)]


# ---------- the offline map rule ----------

class MedianTests(unittest.TestCase):
    def test_matches_scipy(self):
        try:
            from scipy.ndimage import median_filter as ref
        except ImportError:
            self.skipTest("no scipy (the pi): the hand cases below still run")
        rng = np.random.default_rng(0)
        for n in (1, 2, 5, 9, 10, 57):
            p = rng.random(n)
            for k in (1, 3, 5, 9):
                with self.subTest(n=n, k=k):
                    np.testing.assert_allclose(median_filter(p, k), ref(p, k))

    def test_hand_cases(self):
        np.testing.assert_allclose(median_filter([0, 0, 1, 0, 0], 3), [0, 0, 0, 0, 0])
        np.testing.assert_allclose(median_filter([1, 1, 0, 1, 1], 3), [1, 1, 1, 1, 1])
        # edges reflect (scipy "reflect" = d c b a | a b c d)
        np.testing.assert_allclose(median_filter([5, 0, 0], 3), [5, 0, 0])
        self.assertEqual(len(median_filter([], 9)), 0)
        with self.assertRaises(ValueError):
            median_filter([1, 2, 3], 4)


class BreaksFromTests(unittest.TestCase):
    def episode(self):
        t = np.arange(0, 1200, 1.0)
        p = np.full(len(t), 0.1)
        p[(t >= 300) & (t < 480)] = 0.9            # a 3-min break
        p[(t >= 700) & (t < 730)] = 0.9            # a 30 s night-vision false run: too short
        p[(t >= 900) & (t < 1020)] = 0.9           # a 2-min break
        p[[100, 101, 1000]] = [0.95, 0.95, 0.05]   # blips the 9 s median eats
        return t, p

    def test_two_breaks_no_false_run(self):
        t, p = self.episode()
        br = breaks_from(p, t, np.zeros(len(t), bool))
        self.assertEqual(br, [[300.0, 479.0], [900.0, 1019.0]])

    def test_edges_snap_to_nearest_black_within_15s(self):
        t, p = self.episode()
        blk = np.zeros(len(t), bool)
        blk[[290, 296, 484, 870]] = True           # 296 is nearer 300 than 290; 870 is 30 s from 900: too far
        br = breaks_from(p, t, blk)
        self.assertEqual(br, [[296.0, 484.0], [900.0, 1019.0]])

    def test_gaps_in_frames_and_min_length(self):
        t = np.array([0, 1, 2, 3, 70, 71, 72, 73], float)  # frames missing (the collector skips seconds)
        p = np.array([0.9] * 8)
        self.assertEqual(breaks_from(p, t, np.zeros(8, bool), smooth=1), [[0.0, 73.0]])
        self.assertEqual(breaks_from(p, t, np.zeros(8, bool), smooth=1, min_break_s=80), [])

    def test_run_to_the_last_frame_counts(self):
        t = np.arange(0, 200, 1.0)
        p = np.where(t >= 100, 0.9, 0.1)
        self.assertEqual(breaks_from(p, t, np.zeros(len(t), bool)), [[100.0, 199.0]])

    def test_head_proba(self):
        w, b = np.zeros(512), 0.0
        w[0] = 4.0
        F = np.zeros((2, 512))
        F[0, 0] = 1.0
        p = showhead.head_proba(F, w, b)
        self.assertAlmostEqual(p[0], 1 / (1 + np.exp(-4)))
        self.assertAlmostEqual(p[1], 0.5)
        self.assertIsInstance(showhead.head_proba(F[0], w, b), float)

    def test_load_head_checks_shape(self):
        with tempfile.TemporaryDirectory() as d:
            good, bad = os.path.join(d, "h.npz"), os.path.join(d, "bad.npz")
            np.savez(good, w=np.ones(512, np.float32), b=np.float32(-1.5))
            np.savez(bad, w=np.ones(576, np.float32), b=np.float32(0))
            w, b = showhead.load_head(good)
            self.assertEqual((w.shape, b), ((512,), -1.5))
            with self.assertRaises(ValueError):
                showhead.load_head(bad)


# ---------- live: causal smoothing + hysteresis ----------

class ShowDetectorTests(unittest.TestCase):
    def test_causal_median_latency(self):
        # median of 5: the cover goes up on the 3rd ad frame and down on the 3rd show frame, never earlier
        det = ShowDetector(median=5, enter=0.8, leave=0.5)
        hide = feed(det, [0.1] * 10 + [0.95] * 20 + [0.1] * 10)
        self.assertEqual(hide.index(True), 12)
        self.assertEqual(hide.index(False, 12), 32)

    def test_only_past_frames_matter(self):
        # same past, different future: identical verdicts up to that point
        a, b = ShowDetector(), ShowDetector()
        ha, hb = feed(a, [0.1, 0.9, 0.9, 0.2]), feed(b, [0.1, 0.9, 0.9, 0.95])
        self.assertEqual(ha[:3], hb[:3])

    def test_single_blips_never_cover(self):
        det = ShowDetector(median=5)
        self.assertFalse(any(feed(det, [0.1, 0.99, 0.1, 0.1, 0.99, 0.1, 0.99, 0.1] * 5)))

    def test_hysteresis_holds_between_thresholds(self):
        det = ShowDetector(median=1, enter=0.8, leave=0.5)
        self.assertEqual(feed(det, [0.6, 0.7, 0.79]), [False] * 3)        # under enter: never on
        self.assertEqual(feed(det, [0.85, 0.6, 0.7, 0.51, 0.55], t0=10), [True] * 5)   # over leave: stays on
        self.assertEqual(feed(det, [0.49], t0=20), [False])

    def test_enter_and_leave_delays(self):
        det = ShowDetector(median=1, enter=0.8, leave=0.5, enter_s=3, leave_s=2)
        hide = feed(det, [0.9] * 6 + [0.1] * 5)
        self.assertEqual(hide, [False, False, False, True, True, True, True, True, False, False, False])
        det = ShowDetector(median=1, enter=0.8, leave=0.5, enter_s=3)
        self.assertFalse(any(feed(det, [0.9, 0.9, 0.9, 0.1] * 4)))       # a run broken before enter_s resets

    def test_gap_or_jump_back_clears_the_window(self):
        det = ShowDetector(median=5)
        feed(det, [0.9] * 10)
        self.assertTrue(det.hide)
        self.assertEqual(det.buf, [0.9] * 5)
        det.step(100.0, 0.1)            # 90 s later (a seek / pause): the old frames are not this scene
        self.assertEqual(det.buf, [0.1])
        self.assertFalse(det.hide)      # median of one show frame < leave
        det.step(50.0, 0.9)             # time went back
        self.assertEqual(det.buf, [0.9])

    def test_a_fresh_window_needs_the_usual_ad_frames(self):
        det = ShowDetector(median=5)
        self.assertEqual(feed(det, [0.99, 0.99, 0.99]), [False, False, True])   # 3 of 5, the same as mid-stream

    def test_reset_and_bad_thresholds(self):
        det = ShowDetector(median=1)
        det.step(0, 0.99)
        det.reset()
        self.assertEqual((det.hide, det.buf, det.p), (False, [], None))
        with self.assertRaises(ValueError):
            ShowDetector(enter=0.4, leave=0.5)

    def test_defaults_are_the_measured_ones(self):
        det = ShowDetector()
        self.assertEqual((det.median, det.enter, det.leave), (5, 0.8, 0.5))


# ---------- live: which detector ----------

class PickModeTests(unittest.TestCase):
    def test_table(self):
        pat = re.compile(showhead.DEFAULT_TITLES, re.I)
        cases = [
            (("auto", "Survivor", pat, False), ("show", "title")),
            (("auto", "SURVIVOR 51", pat, False), ("show", "title")),
            (("auto", "Survivors Remorse", pat, False), ("sports", "default")),   # word boundary
            (("auto", "Seahawks at 49ers", pat, False), ("sports", "default")),
            (("auto", "", pat, False), ("sports", "default")),
            (("sports", "Survivor", pat, False), ("sports", "phone")),
            (("show", "Monday Night Football", pat, False), ("show", "phone")),
            (("show", "Survivor", pat, True), ("map", "skip map")),
            (("auto", "Survivor", pat, True), ("map", "skip map")),
            (("bogus", "Survivor", pat, False), ("show", "title")),
            (("auto", "Survivor", None, False), ("sports", "default")),
        ]
        for args, want in cases:
            with self.subTest(args=args[:2] + (args[3],)):
                self.assertEqual(pick_mode(*args), want)


# ---------- live: the glue ----------

class FakeEncoder:
    """frame -> a 512 vector whose first entry is the frame's mean / 255; with w[0] = 8, b = -4 the head says
    p = sigmoid(8 * mean / 255 - 4): white frames are ads, black frames are the show."""

    def __init__(self):
        self.calls = 0
        self.fail = False

    def __call__(self, x):
        self.calls += 1
        if self.fail:
            raise RuntimeError("onnx went away")
        v = np.zeros((1, 512), np.float32)
        v[0, 0] = float(x.mean())
        return v


def head():
    w = np.zeros(512)
    w[0] = 8.0
    return w, -4.0


class TitleTab:
    def __init__(self, title="Survivor", url=URL):
        self.title, self.url, self.down, self.evals = title, url, False, 0

    def eval(self, js):
        self.evals += 1
        if self.down:
            raise ConnectionError("devtools down")
        if js != showhead.TITLE_JS:   # the healer's / skipper's polls: a tab with no video
            return {"url": self.url}
        return {"title": self.title, "url": self.url}


AD = np.full((360, 640, 3), 250, np.uint8)
SHOW = np.full((360, 640, 3), 5, np.uint8)


def needs_cv2(f):
    try:
        import cv2  # noqa: F401
        return f
    except ImportError:
        return unittest.skip("needs opencv")(f)


def needs_pil(f):  # pillow is only needed for the optional survivor show mode, not in requirements.txt
    try:
        import PIL  # noqa: F401
        return f
    except ImportError:
        return unittest.skip("needs pillow")(f)


class ShowModeTests(unittest.TestCase):
    def make(self, control=None, title="Survivor", **kw):
        self.clock, self.enc, self.tab = Clock(), FakeEncoder(), TitleTab(title)
        self.ctl = control
        self.sm = ShowMode(self.enc, head(), ShowDetector(median=3, enter=0.8, leave=0.5), browser=self.tab,
                           control=(lambda: self.ctl) if control is not None else None, clock=self.clock, **kw)
        self.base = lambda f: np.array([1.0, 2.0])
        self.ex = self.sm.extract(self.base)
        return self.sm

    def frames(self, img, n):
        out = []
        for _ in range(n):
            self.clock.now += 1.0
            self.ex(img)
            out.append(self.sm.decide(GAME))
        return out

    def test_sports_until_the_title_is_read(self):
        sm = self.make()
        self.assertEqual(self.frames(AD, 5), [GAME] * 5)
        self.assertEqual(self.enc.calls, 0)          # clip never runs in sports mode
        self.assertEqual(sm.decide(BREAK), BREAK)    # the sports state passes through untouched

    @needs_cv2
    def test_title_switches_to_show_and_the_head_decides(self):
        sm = self.make()
        sm.idle(0.0, 0.0)
        self.assertEqual((sm.mode, sm.why), ("show", "title"))
        self.assertEqual(self.frames(SHOW, 4), [GAME] * 4)
        self.assertEqual(sm.decide(BREAK), GAME)     # sports says ad, survivor says show: show wins
        self.assertEqual(self.frames(AD, 3), [GAME, BREAK, BREAK])   # median of 3: the 2nd ad frame
        self.assertEqual(self.frames(SHOW, 3), [BREAK, GAME, GAME])
        st = sm.status()["show"]
        self.assertEqual((st["mode"], st["title"], st["hide"]), ("show", "Survivor", False))
        self.assertLess(st["p"], 0.5)

    @needs_cv2
    def test_sports_extract_untouched(self):
        sm = self.make()
        sm.idle(0.0, 0.0)
        np.testing.assert_array_equal(self.ex(AD), [1.0, 2.0])
        self.assertIsNone(getattr(self.ex, "timings"))

    def test_title_poll_is_rate_limited_and_survives_devtools(self):
        sm = self.make()
        sm.idle()
        sm.idle()
        self.assertEqual(self.tab.evals, 1)
        self.clock.now += 6
        self.tab.down = True
        with self.assertLogs("adswap.showhead", "WARNING"):
            sm.idle()
        self.assertEqual(sm.mode, "show")            # the last title stands

    @needs_cv2
    def test_phone_overrides_the_title(self):
        sm = self.make(control={"mode": "sports"})
        sm.idle()
        self.assertEqual((sm.mode, sm.why), ("sports", "phone"))
        self.frames(AD, 4)
        self.assertEqual(self.enc.calls, 0)
        self.ctl = {"mode": "show"}
        self.tab.title = "Monday Night Football"
        self.assertEqual(self.frames(AD, 3), [GAME, BREAK, BREAK])
        self.assertEqual(sm.why, "phone")

    @needs_cv2
    def test_a_skip_map_wins(self):
        sm = self.make()
        mapped = [True]
        sm.mapped = lambda: mapped[0]
        sm.idle()
        self.assertEqual(self.frames(AD, 4), [GAME] * 4)
        self.assertEqual(sm.decide(BREAK), BREAK)    # mode "map": passes through (Steering / skip zero it)
        self.assertEqual(self.enc.calls, 0)
        mapped[0] = False
        self.assertEqual(self.frames(AD, 3), [GAME, BREAK, BREAK])

    @needs_cv2
    def test_new_program_starts_the_smoothing_over(self):
        sm = self.make()
        sm.idle()
        self.frames(AD, 4)
        self.assertTrue(sm.det.hide)
        self.tab.url = URL2
        self.clock.now += 6
        sm.idle()
        self.assertFalse(sm.det.hide)
        self.assertEqual(sm.det.buf, [])

    @needs_cv2
    def test_failing_clip_drops_to_show_after_hold(self):
        sm = self.make(fail_hold_s=3)
        sm.idle()
        self.frames(AD, 4)
        self.enc.fail = True
        with self.assertLogs("adswap.showhead", "ERROR"):
            got = self.frames(AD, 5)
        self.assertEqual(got[:3], [BREAK] * 3)       # the last verdict is held a few seconds...
        self.assertEqual(got[-1], GAME)              # ...then no cover on a broken detector
        self.enc.fail = False
        self.assertEqual(self.frames(AD, 3)[-1], BREAK)

    @needs_cv2
    @needs_pil
    def test_frame_input_matches_the_collected_file(self):
        import cv2
        rng = np.random.default_rng(1)
        img = cv2.resize(rng.integers(0, 256, (18, 32, 3), dtype=np.uint8), (1280, 720), interpolation=cv2.INTER_LINEAR)
        with tempfile.TemporaryDirectory() as d:
            small = cv2.resize(img, (640, 360), interpolation=cv2.INTER_AREA)   # player.Browser.frame
            f = os.path.join(d, "0000001000.jpg")
            cv2.imwrite(f, small, [cv2.IMWRITE_JPEG_QUALITY, 90])               # adswap.collect
            want = showhead.clip_input_file(f)
        got = showhead.frame_input(img)
        self.assertEqual(got.shape, (1, 3, 224, 224))
        self.assertLess(float(np.abs(got - want).max()), 3 / 255)   # PIL vs cv2 jpeg decoders: off by a level or two

    @needs_cv2
    def test_resize_crop_is_open_clips_rule(self):
        x = showhead._resize_crop(np.zeros((360, 640, 3), np.uint8))
        self.assertEqual(x.shape, (1, 3, 224, 224))
        np.testing.assert_array_equal(showhead._resize_crop(np.full((224, 224, 3), 255, np.uint8)), 1.0)


# ---------- wiring ----------

class SteeringTests(unittest.TestCase):
    def test_show_replaces_the_state_and_a_map_wins(self):
        with tempfile.TemporaryDirectory() as d:
            act = Actuator(lambda: (True, 0.0), lambda: (True, 0.0))
            st = Steering(act, d)
            st.show = lambda s: GAME
            k = Tick(1.0, np.zeros(3), 0.9, True, BREAK, True)
            self.assertEqual(st(k), GAME)
            st.show = lambda s: BREAK
            self.assertEqual(st(Tick(2.0, np.zeros(3), 0.1, False, GAME, False)), BREAK)
            st.mapped = lambda: True
            self.assertEqual(st(Tick(3.0, np.zeros(3), 0.1, False, GAME, False)), GAME)
            control.write_control(d, enabled=False)
            st.mapped, st._read_at = None, None
            self.assertEqual(st(Tick(4.0, np.zeros(3), 0.1, False, GAME, False)), GAME)   # off still wins

    def test_idle_only_takes_the_cover_down(self):
        with tempfile.TemporaryDirectory() as d:
            calls = []
            act = Actuator(lambda: (calls.append("pi") or True, 0.0), lambda: (calls.append("tv") or True, 0.0))
            st = Steering(act, d)
            st.show = lambda s: BREAK
            st.idle(GAME, 1.0)
            self.assertEqual(calls, [])
            act.apply(BREAK, 2.0)
            st.show = lambda s: GAME
            st.idle(BREAK, 3.0)
            self.assertEqual(calls, ["pi", "tv"])


class ControlModeTests(unittest.TestCase):
    def test_mode_field(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(control.read_control(d)["mode"], "auto")
            control.write_control(d, mode="show")
            self.assertEqual(control.read_control(d)["mode"], "show")
            with self.assertRaises(ValueError):
                control.write_control(d, mode="survivor")
            Path(d, "control.json").write_text(json.dumps({"mode": 3}))
            self.assertEqual(control.read_control(d)["mode"], "auto")

    def test_remote_actions_and_line(self):
        with tempfile.TemporaryDirectory() as d:
            r = remote.Remote(d, tv=None, open_cdp=lambda: None, spawn=lambda f: None)
            for m in ("show", "sports", "auto"):
                r.act("mode_" + m)
                self.assertEqual(control.read_control(d)["mode"], m)
        self.assertIsNone(remote.show_line(None))
        self.assertIsNone(remote.show_line({"mode": "sports"}))
        self.assertEqual(remote.show_line({"mode": "show", "why": "title", "p": 0.123}), "survivor detector (title): ad 12%")


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def main(self, argv):
        seen = {"load": []}
        tab = TitleTab()

        class Cover:
            def __init__(self, *a, **k):
                pass

            def to_pi(self):
                return True, 0.0

            def to_tv(self):
                return True, 0.0

            def close(self):
                pass

        def frames(*a, **k):
            seen["on_idle"] = k.get("on_idle")
            return iter(())

        def run(frames, extract, *a, **k):
            seen.update(run=k, extract=extract)

        with mock.patch.object(live, "run", run), \
                mock.patch.object(live, "load_detector", lambda *a: seen["load"].append(a) or make_detector()), \
                mock.patch.object(live, "Extractor", lambda *a, **k: (lambda f: np.zeros(3))), \
                mock.patch.object(live, "FusedExtractor", lambda *a, **k: self.fail("no fusion with --show-head")), \
                mock.patch.object(showhead, "ClipEncoder", lambda *a, **k: FakeEncoder()), \
                mock.patch.object(showhead, "load_head", lambda p: head()), \
                mock.patch.object(live.signal, "signal", lambda *a: None), \
                mock.patch.object(live, "setup_logging", lambda *a, **k: None), \
                mock.patch.object(player, "Browser", lambda *a, **k: tab), \
                mock.patch.object(player, "Cover", Cover), \
                mock.patch.object(player, "Watchdog", lambda *a, **k: object()), \
                mock.patch.object(player, "browser_frames", frames), \
                self.assertLogs("adswap", "INFO") as cm:
            live.main(["--model", "m", "--detector", "d"] + argv)
        return seen, cm.output

    def test_player_show_head_no_state_dir(self):
        seen, out = self.main(["--player", "--show-head", "h.npz", "--clip-model", "c.onnx"])
        self.assertEqual(seen["load"][0][1], None)              # no clip fusion for the sports detector
        steer = seen["run"]["steer"]
        self.assertEqual(steer(Tick(1.0, np.zeros(3), 0.9, True, BREAK, True)), BREAK)   # sports mode until a title
        seen["on_idle"](1.0, 0.0)                                # reads the title: Survivor -> show mode
        self.assertEqual(steer(Tick(2.0, np.zeros(3), 0.9, True, BREAK, False)), GAME)
        self.assertTrue(any("show head: on" in line for line in out))

    def test_player_show_head_with_state_dir_and_skip_maps(self):
        seen, _ = self.main(["--player", "--show-head", "h.npz", "--clip-model", "c.onnx", "--state-dir",
                             self.tmp.name, "--skip-maps", self.tmp.name])
        st = seen["run"]["steer"]
        self.assertIsInstance(st, Steering)
        self.assertIsNotNone(st.show)
        seen["on_idle"](1.0, 0.0)
        s = control.read_status(self.tmp.name)
        self.assertIn("show", s)
        self.assertIn("skipmap", s)

    def test_show_head_needs_clip_model(self):
        with self.assertRaises(SystemExit):
            self.main(["--player", "--show-head", "h.npz"])

    def test_without_show_head_nothing_changes(self):
        seen, _ = self.main(["--player"])
        self.assertNotIn("steer", seen["run"])
        self.assertEqual(seen["load"][0], ("d", None, False))


# ---------- nightly helpers ----------

class MapSaneTests(unittest.TestCase):
    def test_bounds(self):
        ep = {"duration": 5464.0, "breaks": [[558, 753], [1398, 1592], [1980, 2252], [3028, 3311], [3781, 3964],
                                             [4398, 4660], [5225, 5371]]}
        self.assertEqual(showhead.map_sane(ep), (True, "7 breaks, 25.6 min of ads"))
        self.assertFalse(showhead.map_sane({**ep, "duration": 900.0})[0])           # a cut-short collection
        self.assertFalse(showhead.map_sane({**ep, "breaks": ep["breaks"][:2]})[0])  # too few
        self.assertFalse(showhead.map_sane({**ep, "breaks": [[0, 5000]] * 3})[0])  # a head that called it all ads
        self.assertFalse(showhead.map_sane({"duration": 5000.0})[0])


class SearchPickTests(unittest.TestCase):
    def test_pick(self):
        from adswap import ytsearch
        rows = [["/watch/eY7rIjx2H9s?vpp=2AEA", "Survivor S51 E10 recorded"],
                ["https://tv.youtube.com/watch/eY7rIjx2H9s", "Survivor again"],          # same id twice
                ["/watch/iAdpzmrnANU", "SURVIVOR S51 E9"],
                ["/watch/abcdefghijk", "The Amazing Race"],
                ["/browse/UCxyz", "Survivor channel"],                                   # not a watch link
                ["/watch/cYh--vTwrgg", "Survivor S51 E4"],
                "junk", [None, "x"]]
        got = ytsearch.pick(rows, "survivor", have={"cYh--vTwrgg"})
        self.assertEqual([r["watch_id"] for r in got], ["eY7rIjx2H9s", "iAdpzmrnANU"])
        self.assertEqual(len(ytsearch.pick(rows)), 4)
        self.assertEqual(ytsearch.pick(None), [])


if __name__ == "__main__":
    unittest.main()
