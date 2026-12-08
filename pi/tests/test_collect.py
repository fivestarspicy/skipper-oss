import tempfile
import unittest
from unittest import mock

import numpy as np

from adswap import collect
from adswap.player import Watchdog
from adswap.collect import DevToolsLost, JumpGuard, ResilientBrowser, StillDetector, resume_playback, seek_ok


class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, s):
        self.now += s

    def __call__(self):
        return self.now


def noise(seed, shape=(72, 128, 3)):
    return np.random.default_rng(seed).integers(0, 256, shape, dtype=np.uint8)


class StillTests(unittest.TestCase):
    def run_frames(self, frames):
        det, n = StillDetector(), 0.0
        for sec, img in frames:
            n = det.feed(sec, img)
        return n

    def test_identical_menu_counts_up(self):
        menu = noise(1)
        self.assertEqual(self.run_frames((s, menu) for s in range(1000, 1301)), 300)

    def test_tiny_jitter_still_counts(self):  # compression noise / a blinking cursor
        menu = noise(1).astype(int)
        frames = [(s, np.clip(menu + (s % 2), 0, 255).astype(np.uint8)) for s in range(300)]
        self.assertEqual(self.run_frames(frames), 299)

    def test_moving_video_never_counts(self):
        self.assertEqual(self.run_frames((s, noise(s)) for s in range(600)), 0)

    def test_short_static_graphic_is_not_enough(self):  # a 20 s still graphic, then play: far below 300
        frames = [(s, noise(0)) for s in range(20)] + [(s, noise(s + 5)) for s in range(20, 100)]
        self.assertEqual(self.run_frames(frames), 0)

    def test_black_frames_between_ads(self):
        black = np.zeros((72, 128, 3), np.uint8)
        frames = [(s, black) for s in range(10)] + [(s, noise(s)) for s in range(10, 30)]
        self.assertEqual(self.run_frames(frames), 0)

    def test_seek_gap_restarts_the_run(self):  # video time jumps after a reload + seek
        menu = noise(1)
        det = StillDetector()
        for s in range(100):
            det.feed(s, menu)
        self.assertEqual(det.feed(500, menu), 0)
        self.assertEqual(det.feed(501, menu), 1)

    def test_paused_then_resumed_stays_below_limit(self):  # same frame for 60 s of video, then motion
        frames = [(s, noise(0)) for s in range(60)] + [(s, noise(s + 9)) for s in range(60, 70)]
        self.assertEqual(self.run_frames(frames), 0)

    def test_grayscale_input(self):
        g = noise(1)[:, :, 0]
        self.assertEqual(self.run_frames((s, g) for s in range(5)), 4)

    def test_slow_fade_does_not_count(self):  # drifts away from the first frame of the run
        base = np.full((72, 128), 10, np.uint8)
        self.assertLess(self.run_frames((s, base + s // 2) for s in range(40)), 10)


class FakePlayer:
    """a reloaded <video>: not ready until `ready_after` s on the clock, then a seek lands where `landings` says
    (None = ignored, stays at t=0; "ok" or empty = at the target). eval() sees the js strings collect.py sends."""

    def __init__(self, clock, ready_after=0, landings=None, d=22000.0):
        self.clock, self.ready_after, self.landings, self.dur = clock, ready_after, list(landings or []), d
        self.t, self.seeks = 0.0, []

    def eval(self, js):
        if "currentTime =" in js:
            target = float(js.split("currentTime = ")[1].split(";")[0])
            self.seeks.append((self.clock.now, target))
            land = self.landings.pop(0) if self.landings else "ok"
            self.t = target + 1.0 if land == "ok" else (land or 0.0)
            return True
        ready = self.clock.now >= self.ready_after
        return {"t": self.t, "rs": 4 if ready else 0, "d": self.dur if ready else float("nan"),
                "paused": False, "ended": False, "url": "u"}


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def resume(self, p, target=9000, **kw):
        return resume_playback(p, target, 2.0, False, sleep=self.clock.sleep, **kw)

    def test_seek_ok_window(self):
        self.assertTrue(seek_ok(9001, 9000))
        self.assertTrue(seek_ok(9015, 9000, 2.0))
        self.assertFalse(seek_ok(0, 9000))
        self.assertFalse(seek_ok(None, 9000))
        self.assertFalse(seek_ok(8000, 9000))

    def test_lands_first_time(self):
        p = FakePlayer(self.clock)
        self.assertEqual(self.resume(p), (True, 9001.0))
        self.assertEqual([s[1] for s in p.seeks], [9000])

    def test_waits_for_ready_before_seeking(self):  # rs 0 and duration NaN for the first 10 s
        p = FakePlayer(self.clock, ready_after=10)
        self.assertTrue(self.resume(p)[0])
        self.assertEqual(len(p.seeks), 1)
        self.assertGreaterEqual(p.seeks[0][0], 10)

    def test_duration_too_short_to_hold_target_is_not_ready(self):  # placeholder 30 s duration first
        p = FakePlayer(self.clock, d=30.0)
        self.resume(p, ready_s=6)
        self.assertGreaterEqual(p.seeks[0][0], 6)  # waited out the whole ready window before trying anyway

    def test_retries_when_seek_lands_at_zero(self):
        p = FakePlayer(self.clock, landings=[None, None, "ok"])
        self.assertTrue(self.resume(p)[0])
        self.assertEqual(len(p.seeks), 3)
        waits = [b[0] - a[0] for a, b in zip(p.seeks, p.seeks[1:])]
        self.assertLess(waits[0], waits[1])  # backoff grows

    def test_gives_up_when_stream_never_leaves_zero(self):
        p = FakePlayer(self.clock, landings=[None] * 10)
        ok, t = self.resume(p, tries=3)
        self.assertFalse(ok)
        self.assertEqual(t, 0.0)
        self.assertEqual(len(p.seeks), 3)


class FakeTab:
    """collect.main()'s browser: video time advances 1 s per eval of the state; frames come from `frame_fn(sec)`.
    `stall_at` freezes the clock there (the watchdog then reloads) and the reloaded tab sits at t=0 for good."""

    def __init__(self, frame_fn, stall_at=None, duration=7 * 3600):
        self.frame_fn, self.stall_at, self.dur = frame_fn, stall_at, duration
        self.t, self.reloaded, self.paused = 100.0, False, False

    def __call__(self, match=None):
        return self

    def call(self, method, **kw):
        if method == "Page.reload":
            self.reloaded, self.t = True, 0.0

    def eval(self, js):
        if js != collect.STATE_JS:
            if "currentTime =" in js and not self.reloaded:
                self.t = float(js.split("currentTime = ")[1].split(";")[0])
            return None if ("rules" in js or "norm" in js) else True
        if not self.reloaded and (self.stall_at is None or self.t < self.stall_at):
            self.t += 1.0
        return {"t": self.t, "d": self.dur, "rs": 4, "paused": False, "ended": False, "muted": True, "rate": 1.0,
                "url": "https://tv.youtube.com/watch/x?vpp=6gE"}

    def frame(self, width=640):
        return self.frame_fn(int(self.t))


class MainTests(unittest.TestCase):
    def run_main(self, tab, *extra):
        clock = Clock()
        with tempfile.TemporaryDirectory() as out, mock.patch.object(collect, "Browser", tab), \
                mock.patch.object(collect.time, "sleep", clock.sleep), \
                mock.patch.object(collect.time, "monotonic", lambda: clock.now), \
                mock.patch.object(collect, "Watchdog", lambda *a, **k: Watchdog(*a, clock=clock.__call__, **k)), \
                mock.patch.object(collect.cv2, "imwrite", lambda *a, **k: True), \
                self.assertLogs("adswap.collect", "INFO") as lg:
            collect.main(["https://tv.youtube.com/watch/x?vpp=6gE", "t", "--out", out, "--rate", "1", *extra])
        return "\n".join(lg.output)

    def test_frozen_menu_stops_with_done_line(self):
        menu = noise(3)
        text = self.run_main(FakeTab(lambda sec: noise(sec) if sec < 400 else menu))
        self.assertIn("video ended: done", text)
        self.assertIn("since stream t=400s", text)

    def test_normal_video_is_not_cut_by_still_rule(self):
        text = self.run_main(FakeTab(lambda sec: noise(sec)), "--window-max", "900")
        self.assertIn("window limit", text)
        self.assertNotIn("picture unchanged", text)

    def test_reload_stuck_at_zero_ends_with_partial_line(self):
        text = self.run_main(FakeTab(lambda sec: noise(sec), stall_at=500), "--still", "0")
        self.assertIn("stream stuck: could not resume", text)
        self.assertIn("kept frames up to stream t=", text)
        self.assertNotIn("video ended: done", text)


class GuardTests(unittest.TestCase):
    def test_normal_playback_never_acts(self):
        g = JumpGuard()
        for i in range(500):
            self.assertIsNone(g.check(float(i), 100.0 + i, 99 + i))

    def test_small_step_back_is_ignored(self):  # a 10 s rewind / rebuffer is not a jump
        g = JumpGuard()
        for i in range(60):
            self.assertIsNone(g.check(float(i), 990.0, 1000))

    def test_blip_shorter_than_settle_does_nothing(self):
        g = JumpGuard()
        self.assertIsNone(g.check(0.0, 240.0, 800))
        self.assertIsNone(g.check(1.0, 240.0, 800))
        self.assertIsNone(g.check(2.0, 805.0, 800))  # back before settle_s
        self.assertEqual(g.stage, 0)
        self.assertIsNone(g.check(10.0, 240.0, 800))  # a later blip starts a fresh count

    def test_escalates_seek_then_reload_then_giveup(self):
        g = JumpGuard(max_failed=2)
        self.assertIsNone(g.check(0.0, 240.0, 800))
        self.assertEqual(g.check(3.0, 240.0, 800), "seek")
        self.assertIsNone(g.check(10.0, 240.0, 800))
        self.assertEqual(g.check(23.0, 240.0, 800), "reload")
        self.assertIsNone(g.reload_result(False, 30.0))  # episode 1 failed
        self.assertIsNone(g.check(31.0, 240.0, 800))
        self.assertEqual(g.check(34.0, 240.0, 800), "seek")
        self.assertEqual(g.check(54.0, 240.0, 800), "reload")
        self.assertEqual(g.reload_result(False, 60.0), "giveup")

    def test_seek_that_works_ends_the_episode(self):
        g = JumpGuard()
        g.check(0.0, 240.0, 800)
        self.assertEqual(g.check(3.0, 240.0, 800), "seek")
        self.assertEqual(g.check(4.0, 802.5, 800), "recovered")
        self.assertIsNone(g.check(5.0, 803.5, 801))
        self.assertEqual(g.failed, 0)

    def test_reload_that_lands_but_does_not_hold_counts_as_failed(self):
        g = JumpGuard(max_failed=1)
        g.check(0.0, 240.0, 800)
        g.check(3.0, 240.0, 800)
        self.assertEqual(g.check(23.0, 240.0, 800), "reload")
        self.assertIsNone(g.reload_result(True, 30.0))
        self.assertIsNone(g.check(40.0, 240.0, 800))
        self.assertEqual(g.check(50.0, 240.0, 800), "giveup")

    def test_total_episodes_are_capped(self):
        g = JumpGuard(max_total=2)
        acts = []
        for ep in range(3):
            g.check(100.0 * ep, 240.0, 800)
            acts.append(g.check(100.0 * ep + 3, 240.0, 800))
            g.check(100.0 * ep + 4, 803.0, 800)  # each one recovered
        self.assertEqual(acts, ["seek", "seek", "giveup"])

    def test_no_saved_frames_yet_or_no_position_is_ignored(self):
        g = JumpGuard()
        self.assertIsNone(g.check(0.0, 5.0, -1))
        self.assertIsNone(g.check(99.0, None, 800))


class JumpTab:
    """FakeTab that plays 1 video s per state read, then at `jump_at` the player resets to `jump_to` and stalls
    (position wobbles by 0.2 s, so the watchdog's frozen rule never fires, like the real log). `fix`:
    "seek" = a seek lands, "reload" = only a Page.reload (then a seek) gets it moving, "never" = nothing works."""

    def __init__(self, fix, jump_at=500, jump_to=240.0, duration=7 * 3600, start=100.0):
        self.fix, self.jump_at, self.jump_to, self.dur = fix, jump_at, jump_to, duration
        self.t, self.stuck, self.jumped, self.reloaded, self.n = start, False, False, False, 0
        self.seeks, self.reloads, self.rates = [], 0, []

    def __call__(self, match=None):
        return self

    def call(self, method, **kw):
        if method == "Page.reload":
            self.reloads += 1
            self.reloaded = True
            if self.fix == "reload":
                self.stuck = False
            self.t = 0.0

    def eval(self, js):
        if js != collect.STATE_JS:
            if "currentTime =" in js:
                target = float(js.split("currentTime = ")[1].split(";")[0])
                self.seeks.append(target)
                if self.fix == "seek" or (self.fix == "reload" and self.reloaded) or not self.stuck:
                    self.t, self.stuck = target, False
            if "playbackRate =" in js:
                self.rates.append(float(js.split("playbackRate = ")[1].split(";")[0]))
            return None if ("rules" in js or "norm" in js) else True
        self.n += 1
        if self.stuck:
            self.t = self.jump_to + 0.2 * (self.n % 2)
        else:
            self.t += 1.0
            if not self.jumped and self.t >= self.jump_at:
                self.jumped = self.stuck = True
                self.t = self.jump_to
        return {"t": self.t, "d": self.dur, "rs": 4, "paused": False, "ended": False, "muted": True, "rate": 1.0,
                "url": "https://tv.youtube.com/watch/x?vpp=6gE"}

    def frame(self, width=640):
        return noise(int(self.t))


class JumpMainTests(unittest.TestCase):
    def run_main(self, tab, *extra):
        clock = Clock()
        written = []
        with tempfile.TemporaryDirectory() as out, mock.patch.object(collect, "Browser", tab), \
                mock.patch.object(collect.time, "sleep", clock.sleep), \
                mock.patch.object(collect.time, "monotonic", lambda: clock.now), \
                mock.patch.object(collect, "Watchdog", lambda *a, **k: Watchdog(*a, clock=clock.__call__, **k)), \
                mock.patch.object(collect.cv2, "imwrite", lambda path, *a, **k: written.append(path) or True), \
                self.assertLogs("adswap.collect", "INFO") as lg:
            collect.main(["https://tv.youtube.com/watch/x?vpp=6gE", "t", "--out", out, "--rate", "1", "--still", "0",
                          "--window-max", "900", *extra])
        return "\n".join(lg.output), [int(p.rsplit("/", 1)[1][:10]) // 1000 for p in written]

    def assert_clean_frames(self, secs):
        self.assertEqual(secs, sorted(set(secs)), "frames must be unique and increasing")

    def test_seek_recovers(self):
        tab = JumpTab("seek")
        text, secs = self.run_main(tab)
        self.assertIn("playback jumped back to t=240s", text)
        self.assertIn("playback recovered", text)
        self.assertIn("window limit", text)
        self.assertNotIn("no progress", text)
        self.assertEqual(tab.reloads, 0)
        self.assertIn(1.0, tab.rates)
        self.assert_clean_frames(secs)
        self.assertGreater(max(secs), 520)

    def test_reload_recovers_when_seek_does_not(self):
        tab = JumpTab("reload")
        text, secs = self.run_main(tab)
        self.assertEqual(tab.reloads, 1)
        self.assertIn("reloading the tab and resuming", text)
        self.assertIn("reload after the jump: resumed", text)
        self.assertNotIn("no progress", text)
        self.assert_clean_frames(secs)
        self.assertGreater(max(secs), 520)

    def test_gives_up_after_bounded_attempts_with_todays_stop(self):
        tab = JumpTab("never")
        text, secs = self.run_main(tab)
        self.assertIn("no progress: playback jumped back", text)
        self.assertIn("3 recoveries failed", text)
        self.assertEqual(tab.reloads, 3)
        self.assertNotIn("stream stuck: could not resume", text)  # run_queue.sh must see FAILED, not PARTIAL
        self.assertNotIn("video ended: done", text)
        self.assert_clean_frames(secs)
        self.assertLessEqual(max(secs), 500)

    def test_resumed_run_does_not_overwrite_saved_frames(self):
        clock, written = Clock(), []
        tab = JumpTab("seek", jump_at=10**6, start=100.0)
        with tempfile.TemporaryDirectory() as out:
            from pathlib import Path
            d = Path(out) / "t"
            d.mkdir()
            for sec in (50, 51, 52, 130, 131):  # a gap: 130/131 already saved, 53..129 are not
                (d / f"{sec * 1000:010d}.jpg").write_bytes(b"old")
            with mock.patch.object(collect, "Browser", tab), mock.patch.object(collect.time, "sleep", clock.sleep), \
                    mock.patch.object(collect.time, "monotonic", lambda: clock.now), \
                    mock.patch.object(collect, "Watchdog", lambda *a, **k: Watchdog(*a, clock=clock.__call__, **k)), \
                    mock.patch.object(collect.cv2, "imwrite", lambda path, *a, **k: written.append(path) or True), \
                    self.assertLogs("adswap.collect", "INFO"):
                collect.main(["https://tv.youtube.com/watch/x?vpp=6gE", "t", "--out", out, "--rate", "1", "--still", "0",
                              "--window-max", "300"])
        names = {p.rsplit("/", 1)[1] for p in written}
        self.assertFalse(names & {f"{s * 1000:010d}.jpg" for s in (50, 51, 52, 130, 131)})
        self.assertTrue(written)

    def test_normal_run_never_triggers_recovery(self):
        tab = JumpTab("never", jump_at=10**6)
        text, secs = self.run_main(tab)
        self.assertIn("window limit", text)
        self.assertNotIn("jumped back", text)
        self.assertEqual(tab.reloads, 0)
        self.assert_clean_frames(secs)


try:
    from websocket import WebSocketTimeoutException as WsTimeout
except ImportError:  # websocket-client is only on the pi
    WsTimeout = TimeoutError


class FlakyTab(JumpTab):
    """a normal game (no jump) whose devtools socket times out: `fail(kind, n)` says whether the n-th call of `kind`
    ("frame" / "state" = the STATE_JS eval) raises, like Browser.call does after its recv timed out."""

    def __init__(self, fail, **kw):
        super().__init__("never", jump_at=10**6, **kw)
        self.fail, self.counts, self.closes = fail, {}, 0

    def _maybe(self, kind):
        n = self.counts[kind] = self.counts.get(kind, 0) + 1
        if self.fail(kind, n):
            raise WsTimeout("Connection timed out")

    def close(self):
        self.closes += 1

    def eval(self, js):
        if js == collect.STATE_JS:
            self._maybe("state")
        return super().eval(js)

    def frame(self, width=640):
        self._maybe("frame")
        return super().frame(width)


class WsTimeoutTests(JumpMainTests):
    test_seek_recovers = test_reload_recovers_when_seek_does_not = None
    test_gives_up_after_bounded_attempts_with_todays_stop = test_resumed_run_does_not_overwrite_saved_frames = None
    test_normal_run_never_triggers_recovery = None

    def test_one_slow_call_is_retried_once(self):
        tab = FlakyTab(lambda k, n: k == "frame" and n == 50)
        text, secs = self.run_main(tab)
        self.assertIn("retrying once", text)
        self.assertNotIn("reconnecting", text)
        self.assertNotIn("devtools reconnect", text)
        self.assertIn("window limit", text)
        self.assertEqual(tab.seeks, [])
        self.assert_clean_frames(secs)
        self.assertGreater(max(secs), 800)

    def test_retry_fails_too_then_reconnect_and_resume(self):
        tab = FlakyTab(lambda k, n: k == "frame" and n in (50, 51))
        text, secs = self.run_main(tab)
        self.assertIn("reconnecting", text)
        self.assertIn("devtools reconnect 1: resuming playback at stream t=", text)
        self.assertEqual(tab.closes, 1)
        self.assertEqual(len(tab.seeks), 1)  # resume_playback seeked to last saved + 1
        self.assertIn("window limit", text)
        self.assertNotIn("devtools lost", text)
        self.assert_clean_frames(secs)
        self.assertGreater(max(secs), 800)

    def test_timeout_in_the_state_read_is_recovered_too(self):
        tab = FlakyTab(lambda k, n: k == "state" and n in (60, 61))
        text, secs = self.run_main(tab)
        self.assertIn("devtools reconnect 1", text)
        self.assertIn("window limit", text)
        self.assert_clean_frames(secs)

    def test_resume_seeks_to_the_second_after_the_last_saved(self):
        tab = FlakyTab(lambda k, n: k == "frame" and n in (50, 51))
        text, secs = self.run_main(tab)
        self.assertEqual(tab.seeks[0], max(s for s in secs if s < tab.seeks[0]) + 1)

    def test_gives_up_after_three_reconnects_with_a_clear_line(self):
        tab = FlakyTab(lambda k, n: k == "frame" and n >= 50)
        text, secs = self.run_main(tab)  # returns normally: no uncaught traceback
        self.assertIn("devtools lost: 3 reconnects", text)
        self.assertIn("last saved stream t=", text)
        self.assertEqual(tab.closes, 3)
        self.assertNotIn("window limit", text)
        self.assertNotIn("video ended: done", text)
        self.assertNotIn("stream stuck: could not resume", text)
        self.assert_clean_frames(secs)

    def test_reconnect_budget_is_per_game_not_per_call(self):
        # three separate outages, each needing a reconnect: all recovered; a fourth would stop the game
        bad = {50, 51, 120, 121, 200, 201}
        tab = FlakyTab(lambda k, n: k == "frame" and n in bad)
        text, secs = self.run_main(tab)
        self.assertEqual(text.count("devtools reconnect"), 3)
        self.assertIn("window limit", text)
        bad |= {300, 301}
        text, secs = self.run_main(FlakyTab(lambda k, n: k == "frame" and n in bad))
        self.assertIn("devtools lost: 3 reconnects", text)

    def test_normal_run_has_no_devtools_noise(self):
        tab = FlakyTab(lambda k, n: False)
        text, secs = self.run_main(tab)
        self.assertNotIn("devtools", text)
        self.assertEqual((tab.seeks, tab.closes), ([], 0))
        self.assertIn("window limit", text)


class ResilientUnitTests(unittest.TestCase):
    class Raw:
        def __init__(self, errors):
            self.errors, self.calls, self.closed = list(errors), 0, 0

        def eval(self, js):
            self.calls += 1
            if self.errors:
                raise self.errors.pop(0)
            return "ok"

        def close(self):
            self.closed += 1

    def test_protocol_errors_pass_through(self):
        rb = ResilientBrowser(self.Raw([RuntimeError("Runtime.evaluate: {...}")]), lambda *a: None, sleep=lambda s: None)
        with self.assertRaises(RuntimeError):
            rb.eval("x")

    def test_recover_failure_counts_and_budget_is_enforced(self):
        raw = self.Raw([TimeoutError()] * 20)
        n = []
        rb = ResilientBrowser(raw, lambda r, i: n.append(i), max_reconnects=2, sleep=lambda s: None)
        with self.assertRaises(DevToolsLost):
            rb.eval("x")
        self.assertEqual(n, [1, 2])
        self.assertEqual(raw.closed, 2)


if __name__ == "__main__":
    unittest.main()
