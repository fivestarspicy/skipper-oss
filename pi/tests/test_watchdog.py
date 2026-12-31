import configparser
import io
import json
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

import numpy as np

from adswap import player
from adswap.live import Actuator, CoverGuard
from adswap.player import STATE_JS, Backoff, Watchdog, browser_frames, dismiss_prompt
from adswap.state import BREAK, GAME


class Stop(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


class FakeBrowser:
    """stands in for player.Browser: a <video> that advances with the fake clock unless frozen, a prompt that
    can pop up, and a connection that can drop. records what the watchdog did."""

    def __init__(self, clock):
        self.clock = clock
        self.t = 0.0
        self._at = 0.0
        self.frozen = False
        self.paused = False
        self.muted = False
        self.has_video = True
        self.rs = 4
        self.prompt = None          # {"seen": ..., "clicked": ...} while a prompt is up
        self.prompt_pauses = True
        self.down = False           # devtools connection dropped
        self.url = "https://tv.youtube.com/watch/x"
        self.calls = []             # ("reload",) ("play",) ("click", label) ("mute", on)
        self.reload_delay = 5.0
        self._reloaded_at = None

    def _advance(self):
        now = self.clock()
        if self._reloaded_at is not None:
            if now - self._reloaded_at >= self.reload_delay:
                self._reloaded_at, self.frozen, self.paused, self.muted, self.has_video, self.t = None, False, True, False, True, 0.0
            else:
                self.has_video = False
        if self.has_video and not self.frozen and not self.paused:
            self.t += now - self._at
        self._at = now

    def _check(self):
        if self.down:
            raise ConnectionError("devtools down")
        self._advance()

    def eval(self, js):
        self._check()
        if js == STATE_JS:
            if not self.has_video:
                return {"url": self.url}
            return {"t": self.t, "paused": self.paused, "ended": False, "rs": self.rs, "muted": self.muted, "url": self.url}
        if "v.play()" in js:
            self.calls.append(("play",))
            self.paused = False
            return True
        if "rules" in js or "norm" in js:  # the prompt scan
            if self.prompt is None:
                return None
            if self.prompt.get("clicked"):
                self.calls.append(("click", self.prompt["clicked"]))
                if self.prompt_pauses:
                    self.paused = True
                label, self.prompt = self.prompt["clicked"], None
                return {"seen": "are you still watching?", "clicked": label}
            return {"seen": self.prompt["seen"]}
        raise AssertionError(js[:60])

    def call(self, method, **params):
        self._check()
        assert method == "Page.reload"
        self.calls.append(("reload",))
        self._reloaded_at = self.clock()

    def mute(self, on):
        self._check()
        self.calls.append(("mute", on))
        self.muted = on

    def frame(self, width=640):
        self._check()
        return np.zeros((4, 4, 3), np.uint8) if self.has_video else None


def run_for(clock, dog, secs, every=2.0):
    events = []
    end = clock.now + secs
    while clock.now < end:
        clock.sleep(every)
        events += dog.step()
    return events


class FrozenTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.b = FakeBrowser(self.clock)
        self.dog = Watchdog(self.b, frozen_s=20, clock=self.clock)

    def test_playing_video_is_left_alone(self):
        self.assertEqual(run_for(self.clock, self.dog, 120), [])
        self.assertEqual(self.b.calls, [])

    def test_frozen_video_reloads_then_restarts_playback(self):
        run_for(self.clock, self.dog, 10)
        self.b.frozen = True
        ev = run_for(self.clock, self.dog, 60)
        self.assertEqual(ev.count("reload"), 1)
        self.assertEqual(ev.count("ready"), 1)
        self.assertEqual(self.b.calls.count(("reload",)), 1)
        self.assertFalse(self.b.paused)  # play() was pressed on the fresh video
        self.assertFalse(self.dog.recovering)

    def test_frozen_but_not_before_the_limit(self):
        self.b.frozen = True
        run_for(self.clock, self.dog, 16)
        self.assertNotIn(("reload",), self.b.calls)

    def test_paused_video_is_not_frozen(self):
        self.b.paused = True
        self.assertEqual(run_for(self.clock, self.dog, 300), [])
        self.assertEqual(self.b.calls, [])

    def test_unpausing_restarts_the_clock(self):
        self.b.paused = True
        run_for(self.clock, self.dog, 100)
        self.b.paused, self.b.frozen = False, True
        run_for(self.clock, self.dog, 10)
        self.assertNotIn(("reload",), self.b.calls)

    def test_no_video_is_not_frozen(self):
        self.b.has_video = False
        self.assertEqual(run_for(self.clock, self.dog, 300), [])

    def test_still_frozen_after_reload_backs_off(self):
        self.b.frozen = True
        reloads_at = []
        for _ in range(200):
            self.clock.sleep(2)
            if "reload" in self.dog.step():
                reloads_at.append(self.clock.now)
                self.b.frozen = True  # the fresh page freezes again
                self.b._reloaded_at = None  # ...without the fake dropping the freeze on reload
                self.b.has_video = True
            if len(reloads_at) == 3:
                break
        gaps = [b - a for a, b in zip(reloads_at, reloads_at[1:])]
        self.assertGreater(gaps[1], gaps[0])  # the wait grows

    def test_mute_is_restored_after_a_reload_while_the_cover_is_up(self):
        want = {"muted": True}
        dog = Watchdog(self.b, frozen_s=20, muted=lambda: want["muted"], clock=self.clock)
        run_for(self.clock, dog, 4)
        self.assertIn(("mute", True), self.b.calls)
        self.b.frozen = True
        run_for(self.clock, dog, 60)  # reload makes a fresh unmuted video
        self.assertTrue(self.b.muted)

    def test_resume_paused_presses_play(self):
        dog = Watchdog(self.b, resume_paused_s=2.0, clock=self.clock)
        self.b.paused = True
        ev = run_for(self.clock, dog, 10)
        self.assertIn("resume", ev)
        self.assertFalse(self.b.paused)

    def test_on_ready_is_called_after_reload(self):
        seen = []
        dog = Watchdog(self.b, frozen_s=20, on_ready=lambda b: seen.append(b), clock=self.clock)
        self.b.frozen = True
        run_for(self.clock, dog, 60)
        self.assertEqual(seen, [self.b])


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.b = FakeBrowser(self.clock)
        self.dog = Watchdog(self.b, clock=self.clock)

    def test_prompt_is_dismissed_and_playback_resumes(self):
        run_for(self.clock, self.dog, 6)
        self.b.prompt = {"seen": "are you still watching?", "clicked": "yes"}
        ev = run_for(self.clock, self.dog, 6)
        self.assertIn("prompt:yes", ev)
        self.assertEqual(self.b.calls.count(("click", "yes")), 1)
        self.assertFalse(self.b.paused)

    def test_prompt_without_an_allowed_button_is_not_clicked(self):
        self.b.prompt = {"seen": "still watching? [no] [cancel]"}
        self.assertEqual(run_for(self.clock, self.dog, 20), [])
        self.assertEqual([c for c in self.b.calls if c[0] == "click"], [])

    def test_rules_are_data_in_the_js(self):
        seen = {}

        class B:
            def eval(self, js):
                seen["js"] = js
                return {"seen": "still watching?", "clicked": "continue watching"}

        rules = dict(player.PROMPT_RULES, allow=["continue watching"])
        self.assertEqual(dismiss_prompt(B(), rules), "continue watching")
        self.assertIn(json.dumps(rules), seen["js"])
        self.assertIn('"continue watching"', seen["js"])

    def test_dry_run_flag_reaches_the_js(self):
        seen = []

        class B:
            def eval(self, js):
                seen.append(js)

        dismiss_prompt(B(), dry=True)
        dismiss_prompt(B(), dry=False)
        self.assertTrue(seen[0].rstrip().endswith(", true)"))
        self.assertTrue(seen[1].rstrip().endswith(", false)"))

    def test_default_allow_list_is_small_and_has_no_negatives(self):
        allow = player.PROMPT_RULES["allow"]
        self.assertLessEqual(len(allow), 5)
        for bad in ("no", "cancel", "ok", "dismiss", "close"):
            self.assertNotIn(bad, allow)


class BackoffTests(unittest.TestCase):
    def test_grows_to_the_cap_and_resets(self):
        b = Backoff(1, 15)
        self.assertEqual([b.fail() for _ in range(6)], [1, 2, 4, 8, 15, 15])
        b.ok()
        self.assertEqual(b.fail(), 1)


class ReconnectTests(unittest.TestCase):
    def test_frames_resume_after_the_connection_drops(self):
        clock = Clock()
        b = FakeBrowser(clock)
        got = []

        def sleep(s):
            clock.sleep(s)
            if clock.now > 40:  # the connection comes back 40 s in
                b.down = False

        b.down = True
        for t, img in browser_frames(b, 1.0, watchdog=Watchdog(b, clock=clock), clock=clock, sleep=sleep):
            got.append(t)
            if len(got) == 3:
                break
        self.assertGreater(got[0], 30)  # it kept retrying, with growing naps, instead of giving up
        self.assertEqual(len(got), 3)

    def test_waits_grow_while_down(self):
        clock = Clock()
        b = FakeBrowser(clock)
        b.down = True
        naps = []

        def sleep(s):
            naps.append(s)
            clock.sleep(s)
            if clock.now > 60:
                raise Stop

        with self.assertRaises(Stop):
            next(browser_frames(b, 1.0, clock=clock, sleep=sleep))
        # slices of <= 1 s; total slept in each retry grows 1, 2, 4, 8, 15
        self.assertTrue(all(n <= 1.0 for n in naps))
        self.assertGreater(sum(naps), 55)


class ChromiumStartsTests(unittest.TestCase):
    """a real Browser against a real port: refused, then no tab, then a tab."""

    def first_try_after(self, back_at, no_tab_s=0.0):
        clock, tabs = Clock(), [{"type": "page", "url": "https://tv.youtube.com/watch/x", "webSocketDebuggerUrl": "ws://x"}]
        up = back_at + no_tab_s

        def urlopen(url, timeout=None):
            if clock.now < back_at:
                raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
            return io.StringIO(json.dumps(tabs if clock.now >= up else []))

        b = player.Browser()

        def frame(width):
            if b._ws is None:
                b._connect()
            return np.zeros((36, 64, 3), np.uint8)
        with mock.patch.object(player.urllib.request, "urlopen", urlopen), mock.patch.object(b, "frame", frame), \
                mock.patch.dict("sys.modules", websocket=mock.Mock()), self.assertLogs("adswap", "INFO"):
            t, _ = next(browser_frames(b, 1.0, clock=clock, sleep=clock.sleep))
        return t - up

    def test_attaches_within_a_second_or_so_however_long_it_took(self):
        for back_at in (0.5, 3.2, 8.0, 20.7, 45.0, 300.0):
            self.assertLessEqual(self.first_try_after(back_at), 1.5, back_at)
            self.assertLessEqual(self.first_try_after(back_at, no_tab_s=2.3), 1.5, back_at)

    def test_other_failures_still_wait_longer_each_time(self):
        self.assertFalse(player.not_up_yet(ConnectionError("devtools down")))
        self.assertFalse(player.not_up_yet(TimeoutError("timed out")))
        self.assertTrue(player.not_up_yet(ConnectionRefusedError()))


class CoverSafetyTests(unittest.TestCase):
    def make(self, limit=60.0):
        calls = []
        act = Actuator(lambda: (calls.append("up") or True, 0.0), lambda: (calls.append("down") or True, 0.0))
        act.tv_shows = BREAK
        return act, CoverGuard(act, limit), calls

    def test_cover_stays_up_while_frames_are_recent(self):
        act, guard, calls = self.make()
        for s in range(0, 60):
            guard.idle(float(s), float(s))
        self.assertEqual(act.tv_shows, BREAK)
        self.assertEqual(calls, [])

    def test_cover_comes_down_after_the_limit(self):
        act, guard, calls = self.make()
        self.assertIsNone(guard.idle(59.9, 59.9))
        res = guard.idle(60.1, 60.1)
        self.assertEqual(res[:2], (GAME, True))
        self.assertEqual((act.tv_shows, calls), (GAME, ["down"]))

    def test_does_nothing_when_the_cover_is_down(self):
        act, guard, calls = self.make()
        act.tv_shows = GAME
        self.assertIsNone(guard.idle(500.0, 500.0))
        self.assertEqual(calls, [])

    def test_failed_takedown_is_retried(self):
        n = []
        act = Actuator(lambda: (True, 0.0), lambda: (len(n.append(1) or n) > 2, 0.0), retry_s=5.0)
        act.tv_shows = BREAK
        guard = CoverGuard(act, 60)
        outcomes = [guard.idle(float(t), float(t)) for t in range(61, 80)]
        self.assertEqual(act.tv_shows, GAME)
        self.assertEqual(len(n), 3)  # failed twice, spaced by retry_s, then took

    def test_cover_goes_back_up_if_the_break_continues_when_frames_return(self):
        act, guard, calls = self.make()
        guard.idle(70.0, 70.0)
        self.assertEqual(act.tv_shows, GAME)
        act.apply(BREAK, 71.0)  # the next tick says BREAK again
        self.assertEqual(calls, ["down", "up"])

    def test_end_to_end_with_no_video_in_the_tab(self):
        clock = Clock()
        b = FakeBrowser(clock)
        b.has_video = False
        act, guard, calls = self.make(60)
        downs = []

        def idle(t, since):
            guard.idle(t, since)
            if calls and not downs:
                downs.append(t)
            if clock.now > 200:
                raise Stop

        with self.assertRaises(Stop):
            next(browser_frames(b, 1.0, on_idle=idle, clock=clock, sleep=clock.sleep))
        self.assertTrue(60 <= downs[0] <= 63, downs)
        self.assertEqual(calls, ["down"])

    def test_end_to_end_with_devtools_down(self):
        clock = Clock()
        b = FakeBrowser(clock)
        b.down = True
        act, guard, calls = self.make(60)

        def idle(t, since):
            guard.idle(t, since)
            if clock.now > 200:
                raise Stop

        with self.assertRaises(Stop):
            next(browser_frames(b, 1.0, on_idle=idle, clock=clock, sleep=clock.sleep))
        self.assertEqual(act.tv_shows, GAME)


class UnitFileTests(unittest.TestCase):
    D = Path(__file__).resolve().parents[1] / "systemd"

    def unit(self, name):
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read(self.D / name)
        return cp

    def test_live_and_queue_conflict_both_ways(self):
        self.assertIn("adswap-queue.service", self.unit("adswap-live.service")["Unit"]["Conflicts"])
        self.assertIn("adswap-live.service", self.unit("adswap-queue.service")["Unit"]["Conflicts"])

    def test_ordering_and_install(self):
        for n in ("adswap-live.service", "adswap-queue.service"):
            u = self.unit(n)
            self.assertIn("adswap-chromium.service", u["Unit"]["After"])
        for n in ("adswap-chromium.service", "adswap-live.service", "adswap-queue.service"):
            u = self.unit(n)
            self.assertEqual(u["Install"]["WantedBy"], "graphical-session.target")
            self.assertIn("graphical-session.target", u["Unit"]["After"])

    def test_chromium_restarts_on_failure_with_the_session_env(self):
        s = self.unit("adswap-chromium.service")["Service"]
        self.assertEqual(s["Restart"], "on-failure")
        env = (self.D / "adswap-chromium.service").read_text()
        for k in ("WAYLAND_DISPLAY=wayland-0", "XDG_RUNTIME_DIR=/run/user/1000",
                  "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus"):
            self.assertIn(k, env)

    def test_old_cec_unit_is_still_there(self):
        self.assertTrue((self.D / "adswap-nature.service").exists())


if __name__ == "__main__":
    unittest.main()


def test_ended_video_is_never_restarted():
    # an ended <video> also reports paused; resuming it would replay the recording from 0:00
    from adswap.player import Watchdog
    calls = []

    class B:
        def eval(self, js):
            calls.append(js)
            return None

        def mute(self, on):
            pass

    now = [0.0]
    dog = Watchdog(B(), frozen_s=5, resume_paused_s=1.0, clock=lambda: now[0], prompt_every=1e9)
    for _ in range(10):
        dog.step({"t": 100.0, "paused": True, "ended": True, "rs": 4, "url": "u"})
        now[0] += 1.0
    assert not any("play()" in c for c in calls)


def test_stuck_paused_video_gets_reloaded():
    # play() keeps failing (error screen): after a minute of trying, reload the tab
    from adswap.player import Watchdog
    calls = []

    class B:
        def eval(self, js):
            calls.append(js)
            return None

        def call(self, method, **kw):
            calls.append(method)
            return {}

        def mute(self, on):
            pass

    now = [0.0]
    dog = Watchdog(B(), frozen_s=20, resume_paused_s=2.0, clock=lambda: now[0], prompt_every=1e9)
    events = []
    for _ in range(80):
        events += dog.step({"t": 50.0, "paused": True, "ended": False, "rs": 4, "url": "u"})
        now[0] += 1.0
    assert "resume" in events and any(e.startswith("reload") for e in events)


class OsMuteTest(unittest.TestCase):
    def _cover(self, os_mute):
        from adswap import player
        calls = []
        c = player.Cover.__new__(player.Cover)
        c.browser, c.os_mute, c.sink = None, os_mute, calls.append
        c.proc = mock.Mock()
        c.proc.poll.return_value = None
        return c, calls

    def test_sink_follows_cover(self):
        c, calls = self._cover(True)
        c.to_pi(); c.to_tv()
        self.assertEqual(calls, [True, False])

    def test_off_by_default(self):
        c, calls = self._cover(False)
        c.to_pi(); c.to_tv()
        self.assertEqual(calls, [])

    def test_unmute_even_if_overlay_died(self):
        c, calls = self._cover(True)
        c.proc.poll.return_value = 1
        c.to_tv()
        self.assertEqual(calls, [False])

    def test_sink_mute_command(self):
        from adswap import player
        run = mock.Mock()
        player.sink_mute(True, run=run)
        self.assertEqual(run.call_args[0][0], ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"])
