"""live-readiness tests: pin down what the live path does TODAY when things go wrong (see docs/live-readiness.md).

plain tests = today's behavior, fine or accepted, kept so a change to it is deliberate.
@unittest.expectedFailure tests = a real bug: the test asserts what SHOULD happen. the fix PR removes the
decorator (an unexpected success makes unittest report it, which is the prompt to remove it).
no camera, no onnx, no cv2 needed: everything is mocked the way test_live.py / test_watchdog.py do it.
"""
import logging
import re
import subprocess
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import cec, live, player
from adswap.detector import Detector
from adswap.live import Actuator, Pipeline, make_state_machine, run
from adswap.state import BREAK, GAME
from tests.test_detector import AD, DIM, D, GAME as G, frame, make_detector
from tests.test_watchdog import Clock, FakeBrowser

ROOT = Path(__file__).resolve().parents[1]


# ---------- cec.py: the tv control channel (camera route) ----------

class CecTests(unittest.TestCase):
    def fake_run(self, *results):
        """subprocess.run stand-in: one returncode per call, then 0."""
        it = iter(results)
        calls = []

        def f(cmd, **kw):
            calls.append((cmd, kw))
            return mock.Mock(returncode=next(it, 0))
        return f, calls

    def test_success_is_one_cec_ctl_call(self):
        f, calls = self.fake_run(0)
        with mock.patch.object(cec.subprocess, "run", f):
            ok, _ = cec.to_pi()
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)

    def test_failure_claims_an_address_and_retries_once_then_gives_up(self):
        f, calls = self.fake_run(1, 0, 1)  # send fails, setup ok, resend fails
        with mock.patch.object(cec.subprocess, "run", f):
            ok, _ = cec.to_tv()
        self.assertFalse(ok)
        self.assertEqual(len(calls), 3)
        self.assertIn("--playback", calls[1][0])  # the middle call is setup()

    def test_cec_ctl_call_has_a_timeout(self):
        # BUG (live-readiness #4): a hung cec-ctl blocks the whole live loop (and the cover) forever.
        f, calls = self.fake_run(0)
        with mock.patch.object(cec.subprocess, "run", f):
            cec.to_pi()
        self.assertIn("timeout", calls[0][1])

    def test_missing_cec_ctl_is_a_failed_call_not_an_exception(self):
        # BUG (live-readiness #5): cec-ctl not installed / no /dev/cec0 raises out of Actuator.apply and kills run().
        with mock.patch.object(cec.subprocess, "run", side_effect=FileNotFoundError("cec-ctl")):
            ok, dt = cec.to_pi()
        self.assertFalse(ok)


# ---------- the detector going bad ----------

class DetectorFailureTests(unittest.TestCase):
    def test_one_nan_feature_must_not_blind_the_detector_for_good(self):
        # BUG (live-readiness #6): a single NaN (bad onnx output, bad frame) makes alpha NaN; `a /= a.sum()` keeps it
        # NaN, `p_ad >= enter` is always False, and the filter is never reset: ads are never hidden again this session.
        d = make_detector()
        for _ in range(30):
            d.step(frame(G))
        d.step(np.full(DIM, np.nan, np.float32))
        hid = [d.step(frame(AD)).hide for _ in range(300)]
        self.assertTrue(any(hid))

    def test_non_finite_weights_are_refused_at_load(self):
        # BUG (live-readiness #6): Detector.__init__ checks shapes only; a NaN model file loads and hides nothing.
        W = np.zeros((DIM, 3))
        W[0, 0] = np.nan
        with self.assertRaises(ValueError):
            make_detector(W=W)

    def test_wrong_feature_width_raises(self):
        # today a width mismatch is an exception (and run() has no handler for it, see RunFailureTests)
        with self.assertRaises(ValueError):
            make_detector().step(np.zeros(DIM + 1, np.float32))

    def test_a_break_is_held_for_minutes_with_ad_evidence(self):
        d = make_detector()
        res = [d.step(frame(AD)) for _ in range(300)]
        self.assertTrue(res[-1].hide)

    def test_cover_is_not_held_forever_on_one_unchanging_picture(self):
        # live-readiness #3, FIXED behind --max-cover-s (opt-in, default off): a frozen capture (same frame forever)
        # or a misread game used to hold BREAK for hours. with the cap, no continuous BREAK run exceeds it.
        pipe = Pipeline(make_detector(), 1.0, max_cover_s=540.0, cooldown_s=45.0)
        states = []
        for t in range(20 * 60 + 60):
            states += [k.state for k in pipe.add(float(t), frame(AD))]
        run_len = longest = 0
        for st in states:
            run_len = run_len + 1 if st == BREAK else 0
            longest = max(longest, run_len)
        self.assertIn(GAME, states[60:])
        self.assertLessEqual(longest, 541)

    def test_max_cover_leaves_the_enter_delay_running(self):
        """with both set the cap restarted the delay on every tick, so nothing was ever covered."""
        def states(hides, **kw):
            pipe = Pipeline(make_detector(), 1.0, make_state_machine(3.0, 0.0), **kw)
            pipe.detector.step = lambda f: types.SimpleNamespace(hide=f, probs=None, p_ad=None)
            pipe.ticker.add = lambda t, f: [(t, f)]
            return [pipe.add(float(i), h)[0].state for i, h in enumerate(hides)]
        got = states([1] * 35, max_cover_s=180.0)
        self.assertEqual(got, [GAME] * 3 + [BREAK] * 32)
        self.assertEqual(got, states([1] * 35))
        self.assertEqual(states([1, 1, 0, 1, 1, 1, 1], max_cover_s=180.0), [GAME] * 6 + [BREAK])   # a broken streak starts over
        capped = states([1] * 40, max_cover_s=10.0, cooldown_s=5.0)
        self.assertEqual((capped[3], capped[12], capped[13], capped[17]), (BREAK, BREAK, GAME, GAME))
        self.assertIn(BREAK, capped[18:24])

    def test_max_cover_is_off_by_default(self):
        pipe = Pipeline(make_detector(), 1.0)
        states = []
        for t in range(3 * 3600):
            states += [k.state for k in pipe.add(float(t), frame(AD))]
        self.assertEqual(states[-1], BREAK)
        self.assertEqual(states.count(GAME), states[:states.index(BREAK)].count(GAME))  # GAME only before the first BREAK

    def test_max_cover_does_not_touch_a_normal_break(self):
        base, capped = Pipeline(make_detector(), 1.0), Pipeline(make_detector(), 1.0, max_cover_s=540.0)
        seq = [G] * 60 + [AD] * 200 + [G] * 100
        a = [k.state for t, c in enumerate(seq) for k in base.add(float(t), frame(c))]
        b = [k.state for t, c in enumerate(seq) for k in capped.add(float(t), frame(c))]
        self.assertEqual(a, b)

    def test_max_cover_flag_defaults_off_and_is_wired(self):
        seen = {}

        class P(Pipeline):
            def __init__(self, *a, **k):
                seen.update(k)
                super().__init__(*a, **k)
        for argv, want in (([], None), (["--max-cover-s", "540"], 540.0)):
            seen.clear()
            h = MainHarness()
            h.addCleanup, h.assertLogs = self.addCleanup, self.assertLogs
            with mock.patch.object(live, "Pipeline", P):
                h.run_main(argv, break_then(KeyboardInterrupt()))
            self.assertEqual(seen["max_cover_s"], want)


# ---------- ticks / gaps / slow loops ----------

class GapTests(unittest.TestCase):
    def test_a_gap_makes_one_tick_not_one_per_missing_second(self):
        # the filter counts steps, not seconds: a 8 s stall ages its segments by 1 s. accepted (live-readiness #9).
        pipe = Pipeline(make_detector(), 1.0)
        ticks = []
        for t in (0.0, 1.0, 2.0, 10.0, 11.0):
            ticks += pipe.add(t, frame(G))
        self.assertEqual([k.t for k in ticks], [0.0, 1.0, 2.0, 10.0, 11.0])

    def test_state_survives_a_long_gap_unchanged(self):
        pipe = Pipeline(make_detector(), 1.0)
        for t in range(60):
            pipe.add(float(t), frame(AD))
        self.assertEqual(pipe.state, BREAK)
        self.assertEqual(pipe.add(600.0, frame(AD))[0].state, BREAK)  # 9 minutes of nothing, still BREAK


class SlowLoopTests(unittest.TestCase):
    def test_slow_inference_never_makes_catch_up_bursts(self):
        # inference taking 2.5 s per frame at 1 fps: frames come every ~2.5 s, never faster than the period.
        clock, browser = Clock(), None
        browser = FakeBrowser(clock)
        gen = player.browser_frames(browser, 1.0, clock=clock, sleep=clock.sleep)
        ts = []
        for _ in range(6):
            t, _img = next(gen)
            ts.append(t)
            clock.sleep(2.5)  # "inference"
        gaps = np.diff(ts)
        self.assertTrue((gaps >= 2.5).all(), gaps)
        self.assertTrue((gaps < 4.0).all(), gaps)


# ---------- camera source: drops and reopen ----------

class CameraFramesTests(unittest.TestCase):
    class Cap:
        def __init__(self, grabs, opened=True):
            self.grabs, self.opened = list(grabs), opened

        def isOpened(self):
            return self.opened

        def get(self, _):
            return 1280

        def grab(self):
            return self.grabs.pop(0) if self.grabs else False

        def retrieve(self):
            return True, np.zeros((4, 4, 3), np.uint8)

        def release(self):
            pass

        def set(self, *a):
            pass

    def run_cam(self, caps, n):
        clock = Clock()
        caps = iter(caps)
        with mock.patch.object(live, "_open_capture", lambda *a: next(caps)), \
                mock.patch.object(live.time, "monotonic", clock), mock.patch.object(live.time, "sleep", clock.sleep):
            gen = live.camera_frames("/dev/video0", 1.0, 1280, 720)
            out = []
            for _ in range(n):
                t, _f = next(gen)
                out.append(t)
                clock.sleep(1.0)
            return out

    def test_card_drop_reopens_and_time_keeps_running(self):
        with self.assertLogs("adswap.live", "ERROR") as cm:
            ts = self.run_cam([self.Cap([True] * 8), self.Cap([True] * 5)], 12)
        self.assertEqual(sorted(ts), ts)
        self.assertTrue(any("capture read failed" in m for m in cm.output))

    def test_cannot_open_is_logged_every_retry_with_no_backoff(self):
        # every 5 s forever, one line each (~17k lines/day while the card is missing); accepted, see live-readiness #10.
        with self.assertLogs("adswap.live", "ERROR") as cm:
            self.run_cam([self.Cap([], opened=False), self.Cap([], opened=False), self.Cap([], opened=False),
                          self.Cap([True] * 2)], 1)
        self.assertEqual(sum("cannot open" in m for m in cm.output), 3)


# ---------- run(): exceptions, log volume, cec failures ----------

def cec_cmds(calls, results=None):
    it = iter(results or [])

    def mk(name):
        return lambda: calls.append(name) or next(it, (True, 0.1))
    return mk("pi"), mk("tv")


class RunFailureTests(unittest.TestCase):
    def frames(self, seq):
        return [(float(i), c) for i, c in enumerate(seq)]

    def test_an_exception_in_extract_no_longer_ends_run(self):
        # was: the exception ended run() (live-readiness #7). now one bad tick is logged and skipped
        # (details in test_live_guards.TickFailureTests).
        calls = []
        act = Actuator(*cec_cmds(calls))
        boom = {"n": 0}

        def extract(c):
            boom["n"] += 1
            if boom["n"] == 100:
                raise RuntimeError("onnx blew up")
            return frame(c)
        with self.assertLogs("adswap.live", "INFO"):
            run(self.frames([G] * 40 + [AD] * 80), extract, Pipeline(make_detector(), 1.0), act, dry_run=False)
        self.assertEqual(calls, ["pi"])      # the cover stays up through one bad tick

    def test_one_info_line_per_tick_when_all_is_well(self):
        calls = []
        act = Actuator(*cec_cmds(calls))
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(self.frames([G] * 600), frame, Pipeline(make_detector(), 1.0), act, dry_run=False)
        self.assertEqual(sum("frame GAME=" in m for m in cm.output), 600)
        self.assertLess(len(cm.output), 610)  # ~150 bytes/s => ~13 MB/day, see live-readiness #10

    def test_failing_cec_logs_an_error_every_retry_not_every_tick(self):
        calls = []
        act = Actuator(*cec_cmds(calls, [(False, 0.1)] * 1000), retry_s=5.0)
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(self.frames([G] * 40 + [AD] * 100), frame, Pipeline(make_detector(), 1.0), act, dry_run=False)
        errors = [m for m in cm.output if "FAILED" in m]
        self.assertGreater(len(errors), 5)
        self.assertLess(len(errors), 25)  # 100 break-seconds / 5 s retry
        self.assertEqual(act.tv_shows, GAME)  # the tv never moved, and the actuator knows it


# ---------- main(): what happens to the cover when the process dies ----------

class MainHarness:
    """runs live.main() with everything hardware mocked. `frames` is a generator function of the fake source."""

    def run_main(self, argv, frames, extract=None, player_mode=False):
        self.calls = []                       # cec/cover commands, in order
        self.cover_closed = False
        self.handlers = {}
        pi, tv = cec_cmds(self.calls)
        act = Actuator(pi, tv)
        patches = [
            mock.patch.object(live, "load_detector", lambda *a: make_detector()),
            mock.patch.object(live, "Extractor", lambda *a, **k: extract or (lambda f: f)),
            mock.patch.object(live, "camera_frames", lambda *a: frames()),
            mock.patch.object(live, "Actuator", lambda *a, **k: act if not a else Actuator(*a)),
            mock.patch.object(live.signal, "signal", lambda s, h: self.handlers.__setitem__(s, h)),
            mock.patch.object(live.logging, "basicConfig", lambda **k: None),
        ]
        if player_mode:
            harness = self

            class Cover:
                def __init__(self, *a):
                    pass

                def to_pi(self):
                    harness.calls.append("pi")
                    return True, 0.0

                def to_tv(self):
                    harness.calls.append("tv")
                    return True, 0.0

                def close(self):
                    harness.cover_closed = True
                    harness.calls.append("close")
            patches += [
                mock.patch.object(player, "Browser", lambda *a, **k: object()),
                mock.patch.object(player, "Cover", Cover),
                mock.patch.object(player, "Watchdog", lambda *a, **k: object()),
                mock.patch.object(player, "browser_frames", lambda *a, **k: frames()),
            ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with self.assertLogs("adswap.live", "INFO"):
            live.main(["--model", "m", "--detector", "d"] + argv)


def break_then(exc):
    def frames():
        for i, c in enumerate([G] * 40 + [AD] * 80):
            yield float(i), frame(c)
        raise exc
    return frames


class MainFailSafeTests(MainHarness, unittest.TestCase):
    def test_sigterm_handler_raises_keyboardinterrupt_so_cleanup_runs(self):
        self.run_main([], break_then(KeyboardInterrupt()))
        import signal
        with self.assertRaises(KeyboardInterrupt):
            self.handlers[signal.SIGTERM]()

    def test_player_mode_crash_mid_break_takes_the_cover_down(self):
        # fail-safe today: finally -> cover.close() (overlay down, sound back); systemd restarts after 5 s.
        with self.assertRaises(RuntimeError):
            self.run_main(["--player"], break_then(RuntimeError("devtools exploded")), player_mode=True)
        self.assertTrue(self.cover_closed)

    def test_player_mode_stop_mid_break_takes_the_cover_down(self):
        self.run_main(["--player"], break_then(KeyboardInterrupt()), player_mode=True)
        self.assertTrue(self.cover_closed)

    def test_camera_mode_stop_mid_break_puts_the_tv_back_on_the_game(self):
        # BUG (live-readiness #2): no cleanup on the cec route. `systemctl stop` / ctrl-c during a break leaves the
        # tv on the pi's input (the nature image) with nothing running to bring it back.
        self.run_main([], break_then(KeyboardInterrupt()))
        self.assertEqual(self.calls, ["tv", "pi", "tv"])  # first tv = the one-off startup to_tv() (live-readiness #2)

    def test_camera_mode_crash_mid_break_puts_the_tv_back_on_the_game(self):
        # BUG (live-readiness #2): same, for an exception (bad frame, onnx error, missing cec-ctl).
        with self.assertRaises(RuntimeError):
            self.run_main([], break_then(RuntimeError("camera exploded")))
        self.assertEqual(self.calls, ["tv", "pi", "tv"])

    def test_missing_model_file_exits_before_anything_touches_the_tv(self):
        with mock.patch.object(live, "load_detector", side_effect=FileNotFoundError("model.npz")), \
                mock.patch.object(live, "Actuator", side_effect=AssertionError("must not get this far")), \
                mock.patch.object(live.logging, "basicConfig", lambda **k: None):
            with self.assertRaises(FileNotFoundError):
                live.main(["--model", "m", "--detector", "nope.npz"])

    def test_corrupt_detector_file_is_refused_not_half_loaded(self):
        with self.assertRaises(Exception):
            Detector.load("/definitely/not/here.npz")


# ---------- player.Cover with cover.py dead ----------

class DeadProc:
    def poll(self):
        return 139  # segfault

    def send_signal(self, *_):
        raise AssertionError("must not signal a dead process")

    def terminate(self):
        raise AssertionError("must not terminate a dead process")


class RecordingBrowser:
    def __init__(self, fail=False):
        self.mutes, self.fail = [], fail

    def mute(self, on):
        if self.fail:
            raise ConnectionError("devtools down")
        self.mutes.append(on)


def cover_with(proc, browser):
    c = player.Cover.__new__(player.Cover)  # skip __init__: it would start cover.py
    c.proc, c.browser = proc, browser
    return c


class CoverDeadTests(unittest.TestCase):
    def test_signalling_a_dead_cover_reports_failure(self):
        with self.assertLogs("adswap.player", "ERROR"):
            ok, _ = cover_with(DeadProc(), RecordingBrowser()).to_pi()
        self.assertFalse(ok)

    def test_failed_mute_does_not_fail_the_cover(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        with self.assertLogs("adswap.player", "WARNING"):
            ok, _ = cover_with(proc, RecordingBrowser(fail=True)).to_pi()
        self.assertTrue(ok)

    def test_unmute_is_still_attempted_when_the_overlay_process_is_dead(self):
        # BUG (live-readiness #1, the worst one): _set(False) raises before browser.mute(False) when cover.py has died.
        # Actuator then believes the cover is still up (tv_shows stays BREAK), the watchdog's muted() callable keeps
        # saying "muted", and the whole game plays on mute (with the picture visible) until live.py is restarted.
        b = RecordingBrowser()
        with self.assertLogs("adswap.player", "ERROR"):
            cover_with(DeadProc(), b).to_tv()
        self.assertEqual(b.mutes, [False])

    def test_close_unmutes_even_if_the_overlay_process_already_died(self):
        # BUG (live-readiness #1): close() skips _set(False) when cover.py is gone, so a stop/crash leaves the tab muted.
        b = RecordingBrowser()
        cover_with(DeadProc(), b).close()
        self.assertEqual(b.mutes, [False])

    def test_dead_cover_is_retried_forever_every_retry_s_and_never_restarted(self):
        calls = []
        c = cover_with(DeadProc(), RecordingBrowser())
        act = Actuator(lambda: calls.append("up") or c._set(True), lambda: calls.append("down") or c._set(False), retry_s=5.0)
        with self.assertLogs("adswap.player", "ERROR"):
            for t in range(0, 60):
                act.apply(BREAK, float(t))
        self.assertEqual(len(calls), 12)
        self.assertEqual(act.tv_shows, GAME)  # break never covered: ads leak for the rest of the session


class FixedFailSafeExtras(unittest.TestCase):
    """tests for the extra edges of the fixes (tests above are the ones the readiness PR wrote)."""

    def test_cec_timeout_is_a_failed_call(self):
        with mock.patch.object(cec.subprocess, "run", side_effect=subprocess.TimeoutExpired("cec-ctl", 3)):
            ok, dt = cec.to_tv()
        self.assertFalse(ok)

    def test_nan_logged_once_per_episode_and_decision_kept(self):
        d = make_detector()
        for _ in range(100):
            d.step(frame(AD))
        self.assertTrue(d.on)
        with self.assertLogs("adswap.detector", "ERROR") as cm:
            res = [d.step(np.full(DIM, np.nan, np.float32)) for _ in range(5)]
        self.assertEqual(len(cm.output), 1)
        self.assertTrue(all(r.hide for r in res))  # no opinion keeps the current decision

    def test_poisoned_filter_state_is_reset(self):
        d = make_detector()
        d.step(frame(G))
        d.alpha[:] = np.nan
        with self.assertLogs("adswap.detector", "ERROR"):
            r = d.step(frame(G))
        self.assertFalse(r.hide)
        self.assertTrue(np.isfinite(d.alpha).all())
        self.assertTrue(any(d.step(frame(AD)).hide for _ in range(200)))

    def test_inf_weights_refused(self):
        b = np.zeros(3)
        b[1] = np.inf
        with self.assertRaises(ValueError):
            make_detector(b=b)

    def test_release_is_a_noop_unless_the_tv_is_on_the_image(self):
        calls = []
        act = Actuator(*cec_cmds(calls))
        self.assertIsNone(act.release())
        self.assertEqual(calls, [])

    def test_release_survives_a_raising_command(self):
        def boom():
            raise FileNotFoundError("cec-ctl")
        act = Actuator(lambda: (True, 0.0), boom)
        act.apply(BREAK, 0.0)
        self.assertFalse(act.release())

    def test_cover_close_unmutes_and_terminates_a_live_process(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        b = RecordingBrowser()
        cover_with(proc, b).close()
        self.assertEqual(b.mutes, [False])
        proc.terminate.assert_called_once()

    def test_dead_cover_to_pi_does_not_mute(self):
        b = RecordingBrowser()
        with self.assertLogs("adswap.player", "ERROR"):
            ok, _ = cover_with(DeadProc(), b).to_pi()
        self.assertFalse(ok)
        self.assertEqual(b.mutes, [])

    def test_dead_cover_to_tv_counts_as_down_once_sound_is_back(self):
        b = RecordingBrowser()
        with self.assertLogs("adswap.player", "ERROR"):
            ok, _ = cover_with(DeadProc(), b).to_tv()
        self.assertTrue(ok)
        self.assertEqual(b.mutes, [False])


class CollectorUnaffectedTests(unittest.TestCase):
    """the collector (collect.py, run_queue.sh) runs unattended every day: the live fixes must not reach it."""

    def test_collector_imports_nothing_that_was_changed_except_player_which_it_uses_without_cover(self):
        import ast
        import inspect
        tree = ast.parse((ROOT / "adswap" / "collect.py").read_text())
        mods, names = set(), set()
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("adswap"):
                mods.add(n.module)
                names |= {a.name for a in n.names}
            elif isinstance(n, ast.Import):
                mods |= {a.name for a in n.names if a.name.startswith("adswap")}
        self.assertEqual(mods, {"adswap.player"})  # not cec, detector, live, cover
        self.assertNotIn("Cover", names)
        for name in names:  # and none of the imported objects reach Cover (the only class changed in player.py)
            obj = getattr(player, name)
            self.assertNotIn("Cover", obj if isinstance(obj, str) else inspect.getsource(obj), name)
        self.assertNotIn("run_queue", "".join(mods))
        self.assertNotRegex((ROOT / "run_queue.sh").read_text(), r"adswap\.(live|cec|detector|cover)")

    def test_cover_is_not_referenced_by_the_collector_at_all(self):
        self.assertNotIn("Cover", (ROOT / "adswap" / "collect.py").read_text())


# ---------- clock / unit file ----------

class ClockAndUnitTests(unittest.TestCase):
    def test_decisions_use_the_monotonic_clock_not_wall_time(self):
        for name in ("live", "player", "cec", "state", "detector"):
            src = (ROOT / "adswap" / f"{name}.py").read_text()
            self.assertIsNone(re.search(r"time\.time\(\)|datetime\.now\(", src), name)

    def test_live_unit_restarts_on_failure_and_is_given_time_to_clean_up(self):
        text = (ROOT / "systemd" / "adswap-live.service").read_text()
        self.assertIn("Restart=on-failure", text)
        self.assertRegex(text, r"TimeoutStopSec=\d+")
        self.assertNotIn("StartLimit", text)  # a missing model file means a restart every 5 s forever, quietly


if __name__ == "__main__":
    unittest.main()
