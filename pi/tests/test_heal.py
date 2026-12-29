"""self-healing (heal.py), control + status (steer.py) and their wiring in live.py. fake tab, injected clock,
synthetic frames only: no chromium, no youtube tv."""
import configparser
import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import control, heal, live, player
from adswap.heal import DevtoolsGone, Healer, wait_after
from adswap.live import Actuator, CoverGuard, Pipeline, Tick, run
from adswap.state import BREAK, GAME
from adswap.steer import Heartbeat, Hooks, Steering, decide
from tests.test_detector import AD, GAME as G, frame, make_detector
from tests.test_live_readiness import MainHarness, cec_cmds

WATCH = "https://tv.youtube.com/watch/abc"
GUIDE = "https://tv.youtube.com/live"
ROOT = Path(__file__).resolve().parents[1]


class Stop(Exception):
    pass


class Clock:
    def __init__(self, t=1000.0):
        self.now = t

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


class FakeTab:
    """a youtube tv tab: a <video> that advances with the clock, an error page, page loads that take load_s and
    end up playing or on the error page again (`fixes(kind, n)` decides), a devtools link that can drop."""

    def __init__(self, clock, url=WATCH):
        self.clock, self.url = clock, url
        self.t, self._at = 100.0, clock()
        self.has_video, self.paused, self.frozen, self.ended, self.rs = True, False, False, False, 4
        self.error = False
        self.down = False
        self.calls = []
        self.stamps = []              # clock time of each reload / navigate
        self.load_s = 5.0
        self._loading = None          # (done_at, kind)
        self.fixes = lambda kind, n: False

    def _advance(self):
        now = self.clock()
        if self._loading and now >= self._loading[0]:
            kind = self._loading[1]
            self._loading = None
            n = sum(1 for c in self.calls if c[0] == kind)
            ok = self.fixes(kind, n)
            self.has_video, self.error, self.paused, self.frozen, self.t = ok, not ok, False, False, 0.0
        if self.has_video and not (self.frozen or self.paused or self.ended or self._loading):
            self.t += now - self._at
        self._at = now

    def eval(self, js):
        if self.down:
            raise ConnectionError("devtools down")
        self._advance()
        if js == player.STATE_JS:
            if not self.has_video or self._loading:
                return {"url": self.url}
            return {"t": self.t, "paused": self.paused, "ended": self.ended, "rs": self.rs, "muted": False,
                    "url": self.url}
        if "rules.text" in js and "innerText" in js:
            return "an error occurred" if self.error and not self._loading else None
        if "v.play()" in js:
            self.calls.append(("play",))
            if self.has_video:
                self.paused = False
            return self.has_video
        if "prompt_text" in js:
            return None
        if "muted" in js:
            return None
        raise AssertionError(js[:80])

    def call(self, method, **kw):
        if self.down:
            raise ConnectionError("devtools down")
        self._advance()
        if method == "Page.reload":
            self.calls.append(("reload",))
        elif method == "Page.navigate":
            self.calls.append(("navigate", kw["url"]))
            self.url = kw["url"]
        else:
            raise AssertionError(method)
        self.stamps.append(self.clock())
        self._loading = (self.clock() + self.load_s, self.calls[-1][0])
        self.has_video = False

    def mute(self, on):
        if self.down:
            raise ConnectionError("devtools down")

    def frame(self, width=640):
        self.eval(player.STATE_JS)
        return np.zeros((4, 4, 3), np.uint8) if self.has_video and not self._loading else None

    def die(self):
        """what happened twice overnight: the player is replaced by the error page."""
        self.has_video, self.error = False, True

    def actions(self):
        return [c[0] for c in self.calls]


def drive(clock, h, secs, every=1.0):
    end = clock.now + secs
    while clock.now < end:
        clock.sleep(every)
        h.step()


class HealerLadderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.tab = FakeTab(self.clock)
        self.downs = []
        self.ctl = dict(control.DEFAULT_CONTROL)
        self.h = Healer(self.tab, heal_s=45, control=lambda: self.ctl, on_unhealthy=lambda: self.downs.append(self.clock.now),
                        clock=self.clock)

    def test_playing_video_is_never_touched(self):
        drive(self.clock, self.h, 3600)
        self.assertEqual(self.tab.calls, [])
        self.assertEqual(self.h.health, "ok")
        self.assertEqual(self.h.good_url, WATCH)

    def test_error_page_cover_down_reload_renavigate_recovered(self):
        self.tab.fixes = lambda kind, n: kind == "navigate"   # reloads land on the error page again
        drive(self.clock, self.h, 30)
        died = self.clock.now
        self.tab.die()
        with self.assertLogs("adswap.heal", "INFO") as cm:
            drive(self.clock, self.h, 44)
            self.assertEqual((self.downs, self.tab.calls), ([], []))   # not before heal_s
            drive(self.clock, self.h, 4)
            self.assertEqual(len(self.downs), 1)                       # cover down + sound on first
            self.assertTrue(45 <= self.downs[0] - died <= 48)
            self.assertEqual(self.h.health, "reloading")
            drive(self.clock, self.h, 120)
        self.assertEqual(self.tab.actions(), ["reload", "reload", "navigate"])  # no play(): there is no video
        self.assertEqual(self.tab.calls[-1], ("navigate", WATCH))              # the last url where video advanced
        self.assertEqual(self.h.health, "ok")
        self.assertFalse(self.h.healing)
        out = "\n".join(cm.output)
        self.assertIn("error page: 'an error occurred'", out)
        self.assertIn("stream back after", out)
        self.assertEqual(sum("heal #" in m for m in cm.output), 3)   # one line per action
        self.assertEqual(len(self.downs), 1)

    def test_backoff_reaches_the_cap_and_never_stops(self):
        self.tab.die()   # and no load ever fixes it
        with self.assertLogs("adswap.heal", "ERROR"):
            drive(self.clock, self.h, 12 * 3600, every=2.0)
        times = self.tab.stamps
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertEqual(gaps, sorted(gaps))           # never quicker again
        self.assertLessEqual(gaps[0], 20)              # quick at first
        self.assertTrue(all(g <= 302 for g in gaps))   # capped at ~5 min
        self.assertGreater(gaps[-1], 295)
        last_hour = [t for t in times if t > self.clock.now - 3600]
        self.assertTrue(11 <= len(last_hour) <= 13, len(last_hour))   # still trying after 12 h, 12 loads an hour
        self.assertTrue(self.h.healing)

    def test_user_pause_is_left_alone(self):
        self.ctl["user_paused"] = True
        self.tab.paused = True
        drive(self.clock, self.h, 3600)
        self.assertEqual((self.tab.calls, self.downs), ([], []))
        self.assertEqual((self.h.health, self.h.detail), ("ok", "paused by the user"))

    def test_pause_not_by_the_user_is_played_first(self):
        drive(self.clock, self.h, 10)
        self.tab.paused = True
        with self.assertLogs("adswap.heal", "INFO") as cm:
            drive(self.clock, self.h, 60)
        self.assertEqual(self.tab.actions(), ["play"])
        self.assertFalse(self.tab.paused)
        self.assertEqual(self.h.health, "ok")
        self.assertTrue(any("back after" in m for m in cm.output))

    def test_person_changing_the_url_is_progress(self):
        drive(self.clock, self.h, 10)
        self.tab.frozen = True
        drive(self.clock, self.h, 40)
        with self.assertLogs("adswap.heal", "INFO"):
            self.tab.url = "https://tv.youtube.com/watch/other"   # someone switched channel (it is still loading)
            drive(self.clock, self.h, 40)
        self.assertEqual(self.tab.calls, [])     # 80 s frozen in total, but the url change restarted the count
        with self.assertLogs("adswap.heal", "ERROR"):
            drive(self.clock, self.h, 10)
        self.assertEqual(self.tab.actions(), ["reload"])

    def test_leaving_a_channel_takes_the_cover_down_once(self):
        drive(self.clock, self.h, 10)
        before = len(self.downs)
        self.tab.url, self.tab.has_video = GUIDE, False
        drive(self.clock, self.h, 60)
        self.assertEqual(len(self.downs), before + 1)

    def test_non_watch_page_is_left_alone_and_logged_once(self):
        self.tab.url = GUIDE
        self.tab.has_video = False
        with self.assertLogs("adswap.heal", "INFO") as cm:
            drive(self.clock, self.h, 3 * 3600)
        self.assertEqual((self.tab.calls, self.downs), ([], []))
        self.assertEqual(sum("not a watch page" in m for m in cm.output), 1)
        self.assertEqual(self.h.health, "no_video")

    def test_ended_recording_is_not_replayed(self):
        drive(self.clock, self.h, 10)
        self.tab.ended = True
        drive(self.clock, self.h, 600)
        self.assertEqual(self.tab.calls, [])

    def test_reworded_error_page_is_still_healed(self):
        drive(self.clock, self.h, 10)
        self.tab.has_video = False      # no text rule matches: the generic rule must still fire
        with self.assertLogs("adswap.heal", "ERROR"):
            drive(self.clock, self.h, 60)
        self.assertEqual(self.tab.actions(), ["reload"])
        self.assertEqual(len(self.downs), 1)

    def test_devtools_gone_raises_after_gone_s(self):
        drive(self.clock, self.h, 10)
        self.tab.down = True
        with self.assertLogs("adswap.heal", "WARNING"):
            drive(self.clock, self.h, 170)
            with self.assertRaises(DevtoolsGone):
                drive(self.clock, self.h, 20)

    def test_devtools_blip_is_forgiven(self):
        drive(self.clock, self.h, 10)
        self.tab.down = True
        with self.assertLogs("adswap.heal", "INFO") as cm:
            drive(self.clock, self.h, 120)
            self.tab.down = False
            drive(self.clock, self.h, 120)
            self.tab.down = True
            drive(self.clock, self.h, 120)   # the count started over
        self.assertTrue(any("answers again" in m for m in cm.output))

    def test_observe_only_never_acts_or_exits(self):
        h = Healer(self.tab, heal_s=45, act=False, clock=self.clock)
        self.tab.die()
        drive(self.clock, h, 600)
        self.tab.down = True
        with self.assertLogs("adswap.heal", "WARNING"):
            drive(self.clock, h, 600)
        self.assertEqual(self.tab.calls, [])
        self.assertFalse(h.healing)

    def test_backoff_resets_only_after_stable_play(self):
        self.tab.fixes = lambda kind, n: True
        drive(self.clock, self.h, 10)
        self.tab.die()
        with self.assertLogs("adswap.heal", "INFO"):
            drive(self.clock, self.h, 80)
        self.assertEqual(self.h.actions, 1)
        drive(self.clock, self.h, 200)
        self.assertEqual(self.h.actions, 0)


class BackoffScheduleTests(unittest.TestCase):
    def test_schedule(self):
        self.assertEqual([wait_after(n) for n in range(8)], [15, 30, 60, 120, 240, 300, 300, 300])


class DecideTests(unittest.TestCase):
    def test_no_control_follows_the_detector(self):
        self.assertEqual(decide(BREAK, None, 0)[0], BREAK)
        self.assertEqual(decide(GAME, None, 0)[0], GAME)

    def test_off_never_covers(self):
        self.assertEqual(decide(BREAK, {"enabled": False, "override": None}, 0), (GAME, "off"))

    def test_override_both_ways_until_it_expires(self):
        tv = {"enabled": True, "override": {"show": "tv", "until": 100.0}}
        cover = {"enabled": True, "override": {"show": "cover", "until": 100.0}}
        self.assertEqual(decide(BREAK, tv, 99.0), (GAME, "override tv"))
        self.assertEqual(decide(GAME, cover, 99.0), (BREAK, "override cover"))
        self.assertEqual(decide(BREAK, tv, 100.0), (BREAK, "detector"))     # expired: the detector's own state
        self.assertEqual(decide(GAME, cover, 100.0), (GAME, "detector"))

    def test_off_beats_an_override_and_healing_beats_everything(self):
        cover = {"enabled": False, "override": {"show": "cover", "until": 100.0}}
        self.assertEqual(decide(GAME, cover, 0)[0], GAME)
        on = {"enabled": True, "override": {"show": "cover", "until": 100.0}}
        self.assertEqual(decide(BREAK, on, 0, healing=True), (GAME, "healing"))

    def test_junk_override_is_ignored(self):
        self.assertEqual(decide(GAME, {"enabled": True, "override": {"show": "x", "until": 1e12}}, 0)[0], GAME)


class SteeredRunTests(unittest.TestCase):
    """run() with a Steering reading a real control.json in a temp folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = control.state_dir(Path(self.tmp.name))
        self.wall = Clock(1_000_000.0)

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, seq, at=None, **kw):
        """seq of classes, one per second; at = {second: fn} run before that frame (to change control.json)."""
        calls = []
        act = Actuator(*cec_cmds(calls))
        st = Steering(act, self.d, clock=self.wall, wall=self.wall, every=0.0)

        def frames():
            for i, c in enumerate(seq):
                self.wall.now = 1_000_000.0 + i
                if at and i in at:
                    at[i]()
                yield float(i), frame(c)
        with self.assertLogs("adswap", "INFO") as cm:
            run(frames(), lambda f: f, Pipeline(make_detector(), 1.0), act, False, steer=st, **kw)
        return calls, act, cm.output

    def test_enabled_false_keeps_the_cover_down_and_still_logs_ticks(self):
        control.write_control(self.d, enabled=False)
        calls, act, out = self.go([G] * 40 + [AD] * 60 + [G] * 30)
        self.assertEqual(calls, [])
        self.assertEqual(act.tv_shows, GAME)
        self.assertEqual(sum("frame GAME=" in m for m in out), 130)        # every tick still scored and logged
        self.assertTrue(any("<-- BREAK" in m for m in out))                 # with what the detector decided
        self.assertTrue(any("off: would cover (BREAK), not doing it" in m for m in out))
        self.assertTrue(any("adswap OFF" in m for m in out))

    def test_turning_off_mid_break_uncovers_and_back_on_recovers(self):
        calls, act, _ = self.go([G] * 40 + [AD] * 80, at={
            70: lambda: control.write_control(self.d, enabled=False),
            90: lambda: control.write_control(self.d, enabled=True)})
        self.assertEqual(calls, ["pi", "tv", "pi"])

    def test_override_tv_during_a_break_then_expiry(self):
        calls, act, out = self.go([G] * 40 + [AD] * 80, at={
            60: lambda: control.write_control(self.d, now=self.wall.now, override=("tv", 20))})
        self.assertEqual(calls, ["pi", "tv", "pi"])   # covered, shown for the override, covered again when it ends
        self.assertTrue(any("back to the detector (it says BREAK)" in m for m in out))

    def test_override_cover_during_play_then_expiry(self):
        calls, act, _ = self.go([G] * 60, at={10: lambda: control.write_control(self.d, now=self.wall.now,
                                                                                 override=("cover", 15))})
        self.assertEqual(calls, ["pi", "tv"])
        self.assertEqual(act.tv_shows, GAME)

    def test_override_ending_in_agreement_does_not_glitch(self):
        # override "cover" ends while the detector itself says BREAK: no down-up blink
        calls, act, _ = self.go([G] * 20 + [AD] * 80, at={5: lambda: control.write_control(self.d, now=self.wall.now,
                                                                                          override=("cover", 60))})
        self.assertEqual(calls, ["pi"])

    def test_safety_paths_beat_an_override(self):
        # a failing tick past hold_s takes the cover down even with override cover
        control.write_control(self.d, now=self.wall.now, override=("cover", 10_000))
        calls = []
        act = Actuator(*cec_cmds(calls))
        st = Steering(act, self.d, clock=self.wall, wall=self.wall, every=0.0)

        def extract(f):
            if f == "bad":
                raise ValueError("bad frame")
            return frame(G)
        frames = [(float(i), "ok" if i < 5 or i >= 30 else "bad") for i in range(40)]
        with self.assertLogs("adswap", "INFO"):
            run(frames, extract, Pipeline(make_detector(), 1.0), act, False, steer=st)
        self.assertEqual(calls, ["pi", "tv", "pi"])   # down while ticks fail, back up when they work

    def test_cover_guard_beats_an_override(self):
        control.write_control(self.d, now=self.wall.now, override=("cover", 10_000))
        calls = []
        act = Actuator(*cec_cmds(calls))
        act.tv_shows = BREAK
        st = Steering(act, self.d, clock=self.wall, wall=self.wall, every=0.0)
        guard = CoverGuard(act, 60)
        with self.assertLogs("adswap.live", "ERROR"):
            for s in range(0, 120):
                guard.idle(float(s), float(s))
                st.idle(GAME)      # idle never puts a cover up
        self.assertEqual(calls, ["tv"])


class HeartbeatTests(unittest.TestCase):
    def test_failed_write_never_raises_and_is_rate_limited(self):
        clock = Clock()

        def boom(d, **f):
            raise OSError("disk full")
        hb = Heartbeat("/nope", lambda: {}, clock=clock, write=boom)
        with self.assertLogs("adswap.steer", "ERROR") as cm:
            for _ in range(300):
                clock.sleep(1)
                hb.beat()
        self.assertEqual(hb.failures, 300)
        self.assertLessEqual(len(cm.output), 5)

    def test_broken_fields_never_raise(self):
        hb = Heartbeat("/nope", lambda: 1 / 0, write=lambda d, **f: None)
        with self.assertLogs("adswap.steer", "ERROR"):
            self.assertFalse(hb.beat())

    def test_about_once_a_second(self):
        clock, n = Clock(), []
        hb = Heartbeat("d", lambda: {}, clock=clock, write=lambda d, **f: n.append(1))
        for _ in range(100):
            clock.sleep(0.25)
            hb.beat()
        self.assertEqual(len(n), 25)


class Fakes:
    """a player-route rig: FakeTab + a fake overlay behind a real Actuator, wired by steer.Hooks."""

    def rig(self, heal_s=45.0, state_dir=None):
        self.clock = Clock()
        self.tab = FakeTab(self.clock)
        self.cmds = []
        self.act = Actuator(lambda: (self.cmds.append("pi") or True, 0.0), lambda: (self.cmds.append("tv") or True, 0.0))
        cover = mock.Mock()
        cover.to_tv.side_effect = lambda: self.cmds.append("tv(sound)") or (True, 0.0)
        self.pipe = Pipeline(make_detector(), 1.0)
        self.hooks = Hooks(heal_s, state_dir, self.pipe, self.act, cover=cover, browser=self.tab, clock=self.clock,
                           wall=self.clock)
        self.guard = CoverGuard(self.act, 60)
        return self.hooks

    def frames(self, until):
        dog = player.Watchdog(self.tab, frozen_s=20, clock=self.clock, muted=lambda: self.act.tv_shows == BREAK)

        def sleep(s):
            self.clock.sleep(s)
            if self.clock.now >= until:
                raise Stop
        return player.browser_frames(self.tab, 1.0, watchdog=self.hooks.watchdog(dog),
                                     on_idle=self.hooks.on_idle(self.guard.idle), clock=self.clock, sleep=sleep)


class EndToEndTests(Fakes, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_overnight_error_page_with_the_cover_up(self):
        """the real bug: the stream dies during a break. cover comes down within heal_s, the tab is healed, and the
        loop is not silent."""
        self.rig(state_dir=self.d)
        self.tab.fixes = lambda kind, n: kind == "navigate"
        start = self.clock.now
        self.act.apply(BREAK, 0.0)
        got = []
        with self.assertLogs("adswap", "INFO") as cm:
            try:
                for t, img in self.frames(start + 600):
                    got.append(self.clock.now)
                    if self.clock.now - start > 20 and not self.tab.error and self.tab.actions() == []:
                        self.tab.die()
            except Stop:
                pass
        self.assertEqual(self.cmds[:2], ["pi", "tv"])
        self.assertEqual(self.tab.actions(), ["reload", "reload", "navigate"])
        self.assertGreater(got[-1], start + 500)              # frames flow again
        s = control.read_status(self.d)
        self.assertTrue(s["alive"])
        self.assertEqual(s["health"], "ok")
        self.assertTrue(any("stream back after" in m for m in cm.output))

    def test_watchdog_sits_out_while_healing(self):
        self.rig()
        dog = mock.Mock()
        dog.step.return_value = []
        g = self.hooks.watchdog(dog)
        g.step()
        self.hooks.healer.healing = True
        g.step()
        self.assertEqual(dog.step.call_count, 1)

    def test_status_is_written_with_no_frames(self):
        self.rig(heal_s=0.0, state_dir=self.d)
        self.tab.url, self.tab.has_video = GUIDE, False
        n = 0
        with self.assertLogs("adswap", "INFO"):
            try:
                for _ in self.frames(self.clock.now + 30):
                    n += 1
            except Stop:
                pass
        self.assertEqual(n, 0)
        s = control.read_status(self.d)
        self.assertTrue(s["alive"])
        for k in ("health", "state", "p_ad", "covered", "enabled", "override", "url", "video_t", "paused"):
            self.assertIn(k, s)
        self.assertEqual((s["health"], s["url"], s["covered"], s["state"]), ("no_video", GUIDE, False, GAME))
        self.assertEqual(self.tab.calls, [])     # heal off: watch only

    def test_status_follows_ticks(self):
        self.rig(heal_s=0.0, state_dir=self.d)
        st = self.hooks.steering
        st(Tick(1.0, np.array([0.1, 0.2, 0.7]), 0.83, True, BREAK, True))
        self.clock.sleep(2)
        self.hooks.heartbeat.beat()
        s = json.loads((self.d / "status.json").read_text())
        self.assertEqual((s["p_ad"], s["p_frame"]), (0.83, [0.1, 0.2, 0.7]))   # train mode: this frame's own mix

    def test_control_off_takes_a_cover_down_between_ticks(self):
        self.rig(heal_s=0.0, state_dir=self.d)
        self.act.apply(BREAK, 0.0)
        control.write_control(self.d, now=self.clock.now, enabled=False)
        self.clock.sleep(2)
        with self.assertLogs("adswap.steer", "INFO"):
            self.hooks.on_idle(None)()
        self.assertEqual(self.cmds, ["pi", "tv"])

    def test_a_failed_cover_down_between_ticks_does_not_block_the_loops_retry(self):
        """the hooks hand the actuator the loop's time, not the monotonic clock: a failed cover-down stamped hours
        ahead of the loop would make every later retry look too soon and leave the cover up."""
        self.rig(heal_s=0.0, state_dir=self.d)
        ok = [False]
        self.act._cmd[GAME] = lambda: (self.cmds.append("tv") or ok[0], 0.0)
        self.act.apply(BREAK, 0.0)
        control.write_control(self.d, now=self.clock.now, enabled=False)
        with self.assertLogs("adswap.steer", "INFO"):
            self.hooks.on_idle(self.guard.idle)(5.0, 0.0)       # loop time 5 s, monotonic clock at 1000 s
        self.assertEqual((self.cmds, self.act.tv_shows), (["pi", "tv"], BREAK))
        ok[0] = True
        self.assertIsNone(self.act.apply(GAME, 7.0))            # too soon, as before
        self.assertEqual(self.act.apply(GAME, 11.0)[:2], (GAME, True))
        self.assertEqual(self.act.tv_shows, GAME)

    def test_actuator_retries_when_the_failure_stamp_is_ahead_of_now(self):
        act = Actuator(lambda: (True, 0.0), lambda: (False, 0.0))
        act.apply(BREAK, 0.0)
        act.apply(GAME, 5000.0)
        self.assertIsNotNone(act.apply(GAME, 12.0))

    def test_devtools_gone_ends_the_frame_loop(self):
        self.rig()
        self.tab.down = True
        with self.assertLogs("adswap", "WARNING"), self.assertRaises(DevtoolsGone):
            for _ in self.frames(self.clock.now + 3600):
                pass
        self.assertLess(self.clock.now, 1000 + 200)


class FlagsOffTests(unittest.TestCase):
    def test_hooks_off_hand_everything_back(self):
        h = Hooks(0.0, None, object(), object(), browser=object())
        dog, idle, tick = object(), object(), object()
        self.assertIs(h.watchdog(dog), dog)
        self.assertIs(h.on_idle(idle), idle)
        self.assertIs(h.on_tick(tick), tick)
        self.assertEqual(h.run_kwargs(), {})
        self.assertIsNone(h.healer)

    def test_main_without_the_flags_passes_nothing_new(self):
        for argv, want in (([], set()), (["--state-dir", "X"], {"steer"})):
            seen = {}
            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(live, "run", lambda *a, **k: seen.update(k)), \
                    mock.patch.object(live, "load_detector", lambda *a: make_detector()), \
                    mock.patch.object(live, "Extractor", lambda *a, **k: None), \
                    mock.patch.object(live, "camera_frames", lambda *a: iter(())), \
                    mock.patch.object(live, "Actuator", lambda *a, **k: mock.Mock(release=lambda: None, reset_tv=lambda: None)), \
                    mock.patch.object(live.signal, "signal", lambda *a: None), \
                    mock.patch.object(live, "setup_logging", lambda *a, **k: None), \
                    self.assertLogs("adswap", "INFO"):
                live.main(["--model", "m", "--detector", "d"] + [x.replace("X", d) for x in argv])
            self.assertEqual(set(seen) - {"stale", "on_tick", "hold_s", "log_tick_s"}, want)


class MainExitTests(MainHarness, unittest.TestCase):
    def test_devtools_gone_restores_sound_and_exits_4(self):
        def frames():
            yield 0.0, frame(G)
            raise DevtoolsGone("devtools unreachable for 180s")
        with self.assertRaises(SystemExit) as cm:
            self.run_main(["--player", "--heal-s", "45"], frames, player_mode=True)
        self.assertEqual(cm.exception.code, heal.EXIT_DEVTOOLS)
        self.assertEqual(heal.EXIT_DEVTOOLS, 4)
        self.assertTrue(self.cover_closed)


class UnitFileTests(unittest.TestCase):
    def unit(self):
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read(ROOT / "systemd" / "adswap-live.service")
        return cp

    def test_runs_todays_command_plus_heal_and_state_dir(self):
        s = self.unit()["Service"]
        argv = shlex.split(s["ExecStart"])
        self.assertEqual(argv[1:3], ["-m", "adswap.live"])
        want = ("--player --ctx --model model/mobilenet_v3_small.onnx --detector model/model_fast.npz --enter 0.6 "
                "--leave 0.18 --exit-delay 0 --max-cover-s 540 --os-mute --cover assets/nature.jpg --pin-output 1920x1080@60 --heal-s 45 "
                "--state-dir %h/.local/state/adswap --log-file %h/.local/state/adswap/live.log --log-max-mb 50 "
                "--log-backups 2").split()
        self.assertEqual(argv[3:], want)
        self.assertIn("mkdir -p %h/.local/state/adswap", s["ExecStartPre"])

    def test_restarts_on_failure_only(self):
        u = self.unit()
        self.assertEqual(u["Service"]["Restart"], "on-failure")   # exit 3 / 4 / a crash restart; a clean stop does not
        self.assertGreaterEqual(float(u["Service"]["RestartSec"]), 3)  # 5 starts never fit in systemd's default 10 s
        self.assertNotIn("StartLimitIntervalSec", u["Unit"])           # ...so it never stops retrying for good

    def test_flags_parse(self):
        seen = {}
        argv = shlex.split(self.unit()["Service"]["ExecStart"].replace("%h", "/home/x"))[3:]
        with mock.patch.object(live, "setup_logging", lambda *a, **k: seen.update(ok=True) or (_ for _ in ()).throw(Stop())):
            with self.assertRaises(Stop):
                live.main(argv)
        self.assertTrue(seen["ok"])


if __name__ == "__main__":
    unittest.main()
