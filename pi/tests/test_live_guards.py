"""tests for the live-path guards round 2 (docs/live-readiness.md): cover.py respawn, startup to_tv, stale feed,
per-tick exceptions, log volume, --selftest. everything hardware is mocked the way test_live_readiness.py does it."""
import io
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import cec, live, player, selftest
from adswap.guards import (CoverFatal, RateLimiter, RateLimitFilter, RespawningCover, StaleFeedGuard, setup_logging)
from adswap.live import Actuator, Pipeline, run
from adswap.state import BREAK, GAME
from tests.test_detector import AD, GAME as G, frame, make_detector
from tests.test_live_readiness import MainHarness, break_then, cec_cmds

ROOT = Path(__file__).resolve().parents[1]


class Proc:
    def __init__(self, alive=True):
        self.alive = alive

    def poll(self):
        return None if self.alive else 1


class FakeCover:
    """stands in for player.Cover; `proc` dies on demand."""
    made = []

    def __init__(self):
        self.proc = Proc()
        self.calls = []
        FakeCover.made.append(self)

    def to_pi(self):
        self.calls.append("pi")
        return (self.proc.alive, 0.0)

    def to_tv(self):
        self.calls.append("tv")
        return True, 0.0

    def close(self):
        self.calls.append("close")


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class RespawnTests(unittest.TestCase):
    def setUp(self):
        FakeCover.made = []
        self.clock = Clock()
        self.fail_starts = 0

    def factory(self):
        if self.fail_starts:
            self.fail_starts -= 1
            raise RuntimeError("cover.py did not start")
        return FakeCover()

    def rc(self, **kw):
        return RespawningCover(self.factory, clock=self.clock, **kw)

    def test_healthy_cover_is_never_touched(self):
        rc = self.rc()
        self.assertTrue(rc.to_pi()[0])
        rc.watch()
        rc.to_tv()
        self.assertEqual(len(FakeCover.made), 1)
        self.assertEqual(FakeCover.made[0].calls, ["pi", "tv"])

    def test_dead_overlay_is_respawned_when_a_cover_is_wanted(self):
        rc = self.rc()
        rc.cover.proc.alive = False
        with self.assertLogs("adswap.guards", "WARNING"):
            ok, _ = rc.to_pi()
        self.assertTrue(ok)
        self.assertEqual(len(FakeCover.made), 2)
        self.assertEqual(FakeCover.made[1].calls, ["pi"])

    def test_overlay_dying_while_up_is_brought_back_and_shown_again(self):
        rc = self.rc()
        rc.to_pi()
        rc.cover.proc.alive = False
        with self.assertLogs("adswap.guards", "WARNING"):
            rc.watch()
        self.assertEqual(FakeCover.made[1].calls, ["pi"])  # shown again without a state change

    def test_dead_overlay_while_down_is_left_alone_until_needed(self):
        rc = self.rc()
        rc.to_pi()
        rc.to_tv()
        rc.cover.proc.alive = False
        rc.watch()
        self.assertEqual(len(FakeCover.made), 1)
        self.assertTrue(rc.to_tv()[0])   # a dead overlay is already down; the sound still comes back

    def test_failed_start_backs_off_and_does_not_block(self):
        rc = self.rc(max_fails=10)
        rc.cover.proc.alive = False
        self.fail_starts = 2
        with self.assertLogs("adswap.guards", "ERROR"):
            self.assertFalse(rc.to_pi()[0])   # incident 1 (died), start fails: incident 2, wait 2 s
            self.assertFalse(rc.to_pi()[0])   # too early: no start attempted
            self.assertEqual(self.fail_starts, 1)
            self.clock.t += 2.0
            self.assertFalse(rc.to_pi()[0])   # fails again: incident 3, wait 4 s
            self.clock.t += 3.9
            self.assertFalse(rc.to_pi()[0])
            self.clock.t += 0.2
        with self.assertLogs("adswap.guards", "WARNING"):
            self.assertTrue(rc.to_pi()[0])

    def test_gives_up_after_n_incidents(self):
        rc = self.rc(max_fails=3)
        for _ in range(2):
            rc.cover.proc.alive = False
            with self.assertLogs("adswap.guards", "ERROR"):
                rc.to_pi()
        rc.cover.proc.alive = False
        with self.assertLogs("adswap.guards", "ERROR"), self.assertRaises(CoverFatal):
            rc.to_pi()

    def test_stable_cover_clears_the_count(self):
        rc = self.rc(max_fails=3, stable_s=60)
        rc.cover.proc.alive = False
        with self.assertLogs("adswap.guards", "WARNING"):
            rc.to_pi()
        self.assertEqual(rc.fails, 1)
        self.clock.t += 61
        with self.assertLogs("adswap.guards", "INFO"):
            rc.watch()
            rc.ensure()
        self.assertEqual(rc.fails, 0)

    def test_close_delegates_so_the_sound_comes_back(self):
        rc = self.rc()
        rc.close()
        self.assertEqual(rc.cover.calls, ["close"])


class MainRespawnTests(MainHarness, unittest.TestCase):
    def test_cover_fatal_restores_sound_and_exits_3(self):
        def frames():
            for i, c in enumerate([G] * 40 + [AD] * 80):
                yield float(i), frame(c)
            raise CoverFatal("cover.py failed 5 times in a row")
        with self.assertRaises(SystemExit) as cm, self.assertLogs("adswap.live", "ERROR"):
            self.run_main(["--player"], frames, player_mode=True)
        self.assertEqual(cm.exception.code, 3)
        self.assertTrue(self.cover_closed)

    def test_player_route_wraps_the_cover_in_the_respawner(self):
        self.run_main(["--player"], break_then(KeyboardInterrupt()), player_mode=True)
        self.assertIn("pi", self.calls)
        self.assertTrue(self.cover_closed)


class StartupTvTests(MainHarness, unittest.TestCase):
    def test_cec_route_sends_one_to_tv_before_anything_else(self):
        self.run_main([], break_then(KeyboardInterrupt()))
        self.assertEqual(self.calls[0], "tv")

    def test_opt_out_flag(self):
        self.run_main(["--no-startup-to-tv"], break_then(KeyboardInterrupt()))
        self.assertEqual(self.calls[0], "pi")

    def test_player_route_never_does_it(self):
        self.run_main(["--player"], break_then(KeyboardInterrupt()), player_mode=True)
        self.assertEqual(self.calls[0], "pi")

    def test_dry_run_never_does_it(self):
        with mock.patch.object(live, "video_frames", lambda *a: break_then(KeyboardInterrupt())()):
            self.run_main(["--dry-run", "x.mp4"], None)
        self.assertEqual(self.calls, [])

    def test_failing_or_raising_to_tv_does_not_stop_startup(self):
        def boom():
            raise OSError("no cec")
        act = Actuator(lambda: (True, 0), boom)
        with self.assertLogs("adswap.live", "ERROR"):
            self.assertFalse(act.reset_tv())
        act = Actuator(lambda: (True, 0), lambda: (False, 0.1))
        with self.assertLogs("adswap.live", "ERROR"):
            self.assertFalse(act.reset_tv())

    def test_systemd_example_for_the_cec_route(self):
        text = (ROOT / "systemd" / "adswap-live-cec.service.example").read_text()
        self.assertIn("Restart=on-failure", text)
        self.assertNotIn("--player", text.replace("not --player", ""))
        self.assertIn("cec", text)
        self.assertFalse(list((ROOT / "systemd").glob("adswap-live-cec.service")))  # the example is not installable as is


def raw(t, kind):
    """a fake 36x64 capture frame: 'live' changes every call, 'still' never does, 'black' is dark noise."""
    rng = np.random.default_rng(int(t * 10) if kind == "live" else 0)
    if kind == "black":
        return rng.integers(0, 3, (36, 64, 3)).astype(np.uint8)
    return rng.integers(0, 255, (36, 64, 3)).astype(np.uint8)


class StaleGuardTests(unittest.TestCase):
    def test_a_changing_picture_is_never_stale(self):
        g = StaleFeedGuard(10)
        self.assertTrue(all(g.update(t, raw(t, "live")) is None for t in range(0, 200)))

    def test_frozen_after_the_limit(self):
        g = StaleFeedGuard(10)
        res = [g.update(t, raw(t, "still")) for t in range(0, 30)]
        self.assertIsNone(res[9])
        self.assertEqual(res[10], "frozen")

    def test_black_after_the_limit_even_with_sensor_noise(self):
        g = StaleFeedGuard(10)
        res = [g.update(t, raw(t + 1000 * (t % 2), "black")) for t in range(0, 30)]
        self.assertIsNone(res[9])
        self.assertEqual(res[10], "black")

    def test_recovers_at_once_when_the_picture_moves(self):
        g = StaleFeedGuard(5)
        for t in range(10):
            g.update(t, raw(t, "still"))
        self.assertIsNone(g.update(10, raw(10, "live")))

    def test_size_change_counts_as_change(self):
        g = StaleFeedGuard(5)
        for t in range(4):
            g.update(t, np.zeros((36, 64, 3), np.uint8) + 100)
        self.assertIsNone(g.update(10, np.zeros((72, 128, 3), np.uint8) + 100))


class StaleRunTests(unittest.TestCase):
    def go(self, kinds, stale, cls=AD, t_of=lambda i: float(i)):
        calls = []
        act = Actuator(*cec_cmds(calls))
        frames = [(t_of(i), raw(i, k)) for i, k in enumerate(kinds)]
        pipe = Pipeline(make_detector(), 1.0)
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(frames, lambda f: frame(cls), pipe, act, False, stale=stale)
        return calls, act, cm.output

    def test_frozen_ad_frame_does_not_hold_the_cover(self):
        calls, act, out = self.go(["live"] * 40 + ["still"] * 60, StaleFeedGuard(15))
        self.assertEqual(calls, ["pi", "tv"])   # covered while live ad frames came, uncovered once frozen for 15 s
        self.assertEqual(act.tv_shows, GAME)
        self.assertTrue(any(m.startswith("ERROR") and "capture is frozen" in m for m in out))

    def test_frozen_feed_does_not_keep_the_cover_off_silently(self):
        # frozen game frame: nothing is covered, and the log says why
        calls, act, out = self.go(["still"] * 60, StaleFeedGuard(15), cls=G)
        self.assertEqual(calls, [])
        self.assertEqual(sum("capture is frozen" in m for m in out), 1)   # once per episode, not per frame

    def test_covers_again_when_the_picture_is_live_and_still_an_ad(self):
        calls, act, out = self.go(["live"] * 40 + ["still"] * 20 + ["live"] * 40, StaleFeedGuard(10))
        self.assertEqual(calls, ["pi", "tv", "pi"])
        self.assertTrue(any("live again" in m for m in out))

    def test_default_off_is_unchanged(self):
        calls, act, _ = self.go(["live"] * 40 + ["still"] * 100, None)
        self.assertEqual(calls, ["pi"])  # frozen ad frame holds the cover, as before

    def test_flag_defaults_off(self):
        for argv, want in (([], None), (["--stale-feed-s", "20"], 20.0)):
            seen = {}
            with mock.patch.object(live, "run", lambda *a, **k: seen.update(k)), \
                    mock.patch.object(live, "load_detector", lambda *a: make_detector()), \
                    mock.patch.object(live, "Extractor", lambda *a, **k: None), \
                    mock.patch.object(live, "camera_frames", lambda *a: iter(())), \
                    mock.patch.object(live, "Actuator", lambda *a, **k: mock.Mock(release=lambda: None, reset_tv=lambda: None)), \
                    mock.patch.object(live.signal, "signal", lambda *a: None), \
                    mock.patch.object(live, "setup_logging", lambda *a, **k: None), \
                    self.assertLogs("adswap.live", "INFO"):
                live.main(["--model", "m", "--detector", "d"] + argv)
            self.assertEqual(getattr(seen["stale"], "limit_s", None), want)


class TickFailureTests(unittest.TestCase):
    def run_it(self, bad, n=120, **kw):
        calls = []
        act = Actuator(*cec_cmds(calls))
        pipe = Pipeline(make_detector(), 1.0)

        def extract(c):
            if c[0] in bad:
                raise ValueError("bad frame")
            return frame(AD)
        frames = [(float(i), (i, None)) for i in range(n)]
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(frames, extract, pipe, act, False, **kw)
        return calls, act, cm.output

    def test_a_few_bad_ticks_keep_the_last_decision(self):
        calls, act, out = self.run_it(set(range(60, 63)))
        self.assertEqual(calls, ["pi"])   # cover went up at ~40 and stayed through the 3 bad ticks
        self.assertEqual(act.tv_shows, BREAK)

    def test_after_hold_s_the_cover_comes_down(self):
        calls, act, out = self.run_it(set(range(60, 75)), hold_s=5.0)
        self.assertEqual(calls[:2], ["pi", "tv"])
        self.assertTrue(any("falling back to NOT covering" in m for m in out))
        # when ticks work again the (still ad-like) picture covers again
        self.assertEqual(calls[-1], "pi")

    def test_bad_ticks_log_is_rate_limited(self):
        calls, act, out = self.run_it(set(range(30, 110)), err_log_s=30.0)
        self.assertLessEqual(sum("failed (ValueError" in m for m in out), 4)

    def test_never_blocks_a_working_tick_after_recovery(self):
        calls, act, out = self.run_it({10})
        self.assertTrue(any("ticks are working again" in m for m in out))

    def test_cover_fatal_is_not_swallowed(self):
        act = Actuator(*cec_cmds([]))
        with self.assertRaises(CoverFatal):
            run([(0.0, 1)], lambda f: (_ for _ in ()).throw(CoverFatal("x")), Pipeline(make_detector(), 1.0), act, False)

    def test_ctrl_c_still_stops(self):
        act = Actuator(*cec_cmds([]))
        with self.assertRaises(KeyboardInterrupt):
            run([(0.0, 1)], lambda f: (_ for _ in ()).throw(KeyboardInterrupt()), Pipeline(make_detector(), 1.0), act, False)

    def test_a_failing_on_tick_hook_does_not_end_the_loop(self):
        calls = []
        act = Actuator(*cec_cmds(calls))
        hook = mock.Mock(side_effect=RuntimeError("hook"))
        with self.assertLogs("adswap.live", "INFO"):
            run([(float(i), frame(G)) for i in range(5)], lambda f: f, Pipeline(make_detector(), 1.0), act, False, on_tick=hook)
        self.assertEqual(hook.call_count, 5)


class LogVolumeTests(unittest.TestCase):
    def test_rate_limiter_counts_what_it_skipped(self):
        clock = Clock()
        rl = RateLimiter(60, clock)
        self.assertEqual(rl.allow("k"), 0)
        self.assertIsNone(rl.allow("k"))
        self.assertIsNone(rl.allow("k"))
        self.assertEqual(rl.allow("other"), 0)
        clock.t += 61
        self.assertEqual(rl.allow("k"), 2)

    def logger(self, clock):
        lg = logging.getLogger(f"adswap.test.{id(clock)}")
        lg.propagate, lg.level = False, logging.DEBUG
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        h.addFilter(RateLimitFilter(60, clock))
        lg.addHandler(h)
        return lg, buf

    def test_repeated_errors_are_dropped_and_then_summarised(self):
        clock = Clock()
        lg, buf = self.logger(clock)
        for i in range(500):
            lg.error("cannot open %s, retrying in 5s", "/dev/video0")
        self.assertEqual(buf.getvalue().count("cannot open"), 1)
        clock.t += 61
        lg.error("cannot open %s, retrying in 5s", "/dev/video0")
        self.assertIn("[499 similar suppressed]", buf.getvalue())

    def test_info_lines_are_never_dropped(self):
        lg, buf = self.logger(Clock())
        for i in range(100):
            lg.info("t=%d frame", i)
        self.assertEqual(buf.getvalue().count("frame"), 100)

    def test_log_file_is_size_capped(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "live.log")
            root = logging.getLogger()
            old = root.handlers[:]
            try:
                handlers = setup_logging(logging.Formatter("%(message)s"), 0, path, max_bytes=2000, backups=2, stream=io.StringIO())
                lg = logging.getLogger("adswap.test.size")
                for i in range(2000):
                    lg.info("line %05d %s", i, "x" * 50)
                for h in handlers:
                    h.close()
            finally:
                root.handlers[:] = old
            sizes = [os.path.getsize(os.path.join(d, f)) for f in os.listdir(d)]
            self.assertEqual(len(sizes), 3)          # live.log + 2 backups, no more
            self.assertLessEqual(max(sizes), 2000)

    def test_per_tick_lines_default_unchanged_and_throttled_on_request(self):
        def count(**kw):
            act = Actuator(*cec_cmds([]))
            with self.assertLogs("adswap.live", "INFO") as cm:
                run([(float(i), frame(G)) for i in range(600)], lambda f: f, Pipeline(make_detector(), 1.0), act, False, **kw)
            return sum("frame GAME=" in m for m in cm.output)
        self.assertEqual(count(), 600)
        self.assertEqual(count(log_tick_s=30), 20)

    def test_state_changes_are_logged_even_when_throttled(self):
        act = Actuator(*cec_cmds([]))
        with self.assertLogs("adswap.live", "INFO") as cm:
            run([(float(i), frame(c)) for i, c in enumerate([G] * 40 + [AD] * 60)], lambda f: f,
                Pipeline(make_detector(), 1.0), act, False, log_tick_s=1000)
        self.assertTrue(any("<-- BREAK" in m for m in cm.output))


class SelftestTests(unittest.TestCase):
    def args(self, **kw):
        ns = dict(detector="d", model="m", clip_model=None, ctx=False, threads=1, crop=None, player=False, dry_run=None,
                  res="1280x720", source="/dev/video0", cover="assets/nature.jpg")
        ns.update(kw)
        return type("A", (), ns)()

    def test_table_and_exit_code(self):
        def ok():
            return "fine"

        def bad():
            raise RuntimeError("nope")

        def na():
            raise selftest.Skip("not here")
        lines = []
        self.assertEqual(selftest.run_checks([("a", ok), ("b", na)], lines.append), 0)
        self.assertEqual(selftest.run_checks([("a", ok), ("bb", bad), ("c", na)], lines.append), 1)
        text = "\n".join(lines)
        self.assertIn("FAIL", text)
        self.assertIn("RuntimeError: nope", text)
        self.assertIn("SKIP", text)
        self.assertIn("selftest: FAILED (bb)", text)

    def patches(self, covers, **extra):
        det = make_detector()
        extract = lambda f: frame(G)  # noqa: E731
        ps = [mock.patch.object(live, "load_detector", lambda *a: det),
              mock.patch.object(live, "Extractor", lambda *a, **k: extract)]
        return ps

    def run_with(self, a, ps, **kw):
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        lines = []
        rc = selftest.selftest(a, out=lines.append, sleep=lambda s: None, **kw)
        return rc, "\n".join(lines)

    def test_camera_route_all_pass(self):
        cap = mock.Mock()
        cap.isOpened.return_value = True
        cap.read.return_value = (True, np.zeros((720, 1280, 3), np.uint8))
        calls = []
        ps = self.patches(None) + [mock.patch.object(live, "_open_capture", lambda *a: cap),
                                   mock.patch.object(selftest.shutil, "which", lambda n: "/usr/bin/cec-ctl"),
                                   mock.patch.object(selftest.os.path, "exists", lambda p: True),
                                   mock.patch.object(selftest.cec, "to_tv", lambda: calls.append("tv") or (True, 0.1))]
        rc, text = self.run_with(self.args(), ps)
        self.assertEqual(rc, 0, text)
        self.assertEqual(calls, ["tv"])             # never to_pi(): nothing is covered
        self.assertIn("devtools", text)
        self.assertEqual(text.count("SKIP"), 2)     # devtools, cover image
        cap.release.assert_called()

    def test_camera_route_reports_each_missing_piece(self):
        cap = mock.Mock()
        cap.isOpened.return_value = False
        ps = self.patches(None) + [mock.patch.object(live, "_open_capture", lambda *a: cap),
                                   mock.patch.object(selftest.shutil, "which", lambda n: None),
                                   mock.patch.object(selftest.cec, "to_tv", lambda: (False, 0.1))]
        rc, text = self.run_with(self.args(), ps)
        self.assertEqual(rc, 1)
        self.assertEqual(text.count("FAIL"), 4)  # capture, cec-ctl, cover state (+ the summary line)
        self.assertIn("cannot open /dev/video0", text)
        self.assertIn("cec-ctl not on PATH", text)

    def test_model_width_mismatch_fails_the_models_check(self):
        ps = [mock.patch.object(live, "load_detector", lambda *a: make_detector()),
              mock.patch.object(live, "Extractor", lambda *a, **k: (lambda f: np.zeros(99, np.float32)))]
        rc, text = self.run_with(self.args(player=True), ps + [mock.patch.object(player, "Browser", lambda: mock.Mock(eval=lambda js: 2))])
        self.assertRegex(text, r"models \+ detector\s+FAIL")

    def test_player_route_puts_the_cover_up_for_under_a_second_and_takes_it_down(self):
        events = []
        state = {"muted": False}

        class Browser:
            def eval(self, js):
                if js == "1+1":
                    return 2
                return state["muted"]

        class Cover:
            def __init__(self, image, browser):
                self.proc = Proc()
                events.append("start")

            def to_pi(self):
                state["muted"] = True
                events.append("up")
                return True, 0.0

            def to_tv(self):
                state["muted"] = False
                events.append("down")
                return True, 0.0

            def close(self):
                events.append("close")
        slept = []
        img = np.zeros((10, 20, 3), np.uint8)
        import cv2
        ps = self.patches(None) + [mock.patch.object(player, "Browser", Browser), mock.patch.object(player, "Cover", Cover),
                                   mock.patch.object(cv2, "imread", lambda p: img)]
        a = self.args(player=True)
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        lines = []
        rc = selftest.selftest(a, out=lines.append, hold_s=5.0, sleep=slept.append)
        self.assertEqual(rc, 0, "\n".join(lines))
        self.assertEqual(events, ["start", "up", "down", "close"])
        self.assertLessEqual(slept[0], 1.0)   # hold_s=5 is clamped
        self.assertIn("SKIP", "\n".join(lines))  # capture device + cec-ctl

    def test_player_route_still_takes_the_cover_down_if_a_check_fails(self):
        events = []

        class Cover:
            proc = Proc()

            def __init__(self, *a):
                pass

            def to_pi(self):
                events.append("up")
                return True, 0.0

            def to_tv(self):
                events.append("down")
                return True, 0.0

            def close(self):
                events.append("close")
        b = mock.Mock()
        b.eval.side_effect = lambda js: 2 if js == "1+1" else (_ for _ in ()).throw(ConnectionError("devtools gone"))
        import cv2
        ps = self.patches(None) + [mock.patch.object(player, "Browser", lambda: b), mock.patch.object(player, "Cover", Cover),
                                   mock.patch.object(cv2, "imread", lambda p: np.zeros((2, 2, 3)))]
        rc, text = self.run_with(self.args(player=True), ps)
        self.assertEqual(rc, 1)
        self.assertEqual(events[-2:], ["down", "close"])

    def test_flag_runs_selftest_and_exits_with_its_code(self):
        with mock.patch.object(selftest, "selftest", lambda a, **k: 1), \
                mock.patch.object(live, "setup_logging", lambda *a, **k: None), \
                self.assertRaises(SystemExit) as cm:
            live.main(["--model", "m", "--detector", "d", "--selftest"])
        self.assertEqual(cm.exception.code, 1)


class CollectorUnaffectedTests(unittest.TestCase):
    def test_collector_does_not_import_the_new_modules_or_live(self):
        text = (ROOT / "adswap" / "collect.py").read_text()
        for name in ("guards", "selftest", "adswap.live", "RespawningCover"):
            self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
