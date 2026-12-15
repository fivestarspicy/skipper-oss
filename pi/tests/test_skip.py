"""tests for --skip-maps (adswap/skip.py and its wiring in live.py / steer.py / remote.py / recorder.py). synthetic maps
and fake tabs only: no broadcast anything."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from adswap import control, live, player, recorder, remote
from adswap.live import Actuator, Pipeline, Tick
from adswap.skip import MapStore, SkipDecider, SkipPlayback, parse_map, status_line
from adswap.state import BREAK, GAME
from adswap.steer import Hooks, decide
from tests.test_detector import make_detector

WID = "AbC123xyz"
URL = f"https://tv.youtube.com/watch/{WID}?vpp=0gEEdHRXZg%3D%3D"
OTHER = "https://tv.youtube.com/watch/Other_Chan-9"
MAP = {"watch_id": WID, "duration": 3600.0, "breaks": [[600.0, 780.0], [1500.0, 1680.0]], "method": "test"}


class Maps(dict):
    """stands in for MapStore: get(wid)."""


def decider(m=MAP):
    return SkipDecider(Maps({m["watch_id"]: parse_map(m)}))


class Clock:
    def __init__(self, t=1000.0):
        self.now = t

    def __call__(self):
        return self.now


# ---------- the pure decision ----------

class DeciderTests(unittest.TestCase):
    def test_no_map_no_seek(self):
        d = decider()
        self.assertIsNone(d.step(OTHER, 700.0, False, 0.0))
        self.assertIsNone(d.step("https://tv.youtube.com/guide", 700.0, False, 1.0))
        self.assertIsNone(d.step(None, 700.0, False, 2.0))
        self.assertIsNone(d.status())

    def test_window_edges(self):
        cases = [(599.4, None), (599.5, 780.5), (600.0, 780.5), (778.4, 780.5), (778.5, None), (781.0, None),
                 (1499.6, 1680.5), (1600.0, 1680.5)]
        for t, want in cases:
            with self.subTest(t=t):
                self.assertEqual(decider().step(URL, t, False, 0.0), want)

    def test_no_video_time_or_paused_no_seek(self):
        d = decider()
        self.assertIsNone(d.step(URL, None, False, 0.0))
        self.assertIsNone(d.step(URL, 650.0, True, 1.0))
        self.assertEqual(d.step(URL, 651.0, False, 2.0), 780.5)   # play pressed inside the break: skip then

    def test_debounce(self):
        d = decider()
        self.assertEqual(d.step(URL, 600.0, False, 10.0), 780.5)
        self.assertIsNone(d.step(URL, 600.5, False, 10.5))      # the seek has not landed yet
        self.assertIsNone(d.step(URL, 601.0, False, 12.9))
        self.assertEqual(d.step(URL, 601.5, False, 13.1), 780.5)  # it never landed: try again
        self.assertEqual(d.status(), {"breaks": 2, "skipped": 1})

    def test_debounce_is_per_break(self):
        d = decider()
        self.assertEqual(d.step(URL, 600.0, False, 0.0), 780.5)
        self.assertEqual(d.step(URL, 1500.0, False, 1.0), 1680.5)   # user jumped ahead into the next one
        self.assertEqual(d.status(), {"breaks": 2, "skipped": 2})

    def test_backward_seek_into_a_break_is_respected_until_it_is_left(self):
        d = decider()
        self.assertIsNone(d.step(URL, 800.0, False, 0.0))
        self.assertIsNone(d.step(URL, 700.0, False, 1.0))        # rewound into the ad on purpose
        for i, t in enumerate(np.arange(701.0, 780.0, 1.0)):     # watches it through, no skip
            self.assertIsNone(d.step(URL, float(t), False, 2.0 + i))
        self.assertIsNone(d.step(URL, 790.0, False, 100.0))      # left it
        self.assertIsNone(d.step(URL, 590.0, False, 101.0))      # rewound to before it
        self.assertEqual(d.step(URL, 600.0, False, 102.0), 780.5)   # plays into it again: skipped again

    def test_backward_seek_out_of_and_back_into_a_break(self):
        d = decider()
        self.assertIsNone(d.step(URL, 1600.0, True, 0.0))        # paused in break 2
        self.assertIsNone(d.step(URL, 700.0, False, 1.0))        # back to break 1: respected
        self.assertIsNone(d.step(URL, 701.0, False, 2.0))
        self.assertEqual(d.step(URL, 1550.0, False, 3.0), 1680.5)   # forward into break 2: skipped

    def test_small_backward_jitter_is_not_a_user_seek(self):
        d = decider()
        self.assertIsNone(d.step(URL, 599.0, False, 0.0))
        self.assertEqual(d.step(URL, 599.6, False, 1.0), 780.5)
        d2 = decider()
        d2.step(URL, 601.0, True, 0.0)
        self.assertEqual(d2.step(URL, 600.5, False, 1.0), 780.5)   # 0.5 s back: a seek landing, not a person

    def test_duration_clamp(self):
        m = {"watch_id": WID, "duration": 3600.0, "breaks": [[3400.0, 3600.0]]}
        d = decider(m)
        self.assertEqual(d.step(URL, 3400.0, False, 0.0), 3598.0)
        self.assertIsNone(d.step(URL, 3401.0, False, 10.0))       # clamped into the break: once, then left alone
        d = decider(m)
        self.assertEqual(d.step(URL, 3400.0, False, 0.0, duration=3590.0), 3588.0)   # the video is shorter
        d = decider(m)
        self.assertEqual(d.step(URL, 3400.0, False, 0.0, duration=float("nan")), 3598.0)
        self.assertEqual(decider(m).step(URL, 3400.0, False, 0.0, duration=float("inf")), 3598.0)

    def test_target_not_ahead_no_seek(self):
        m = {"watch_id": WID, "duration": 3600.0, "breaks": [[3590.0, 3700.0]]}
        self.assertIsNone(decider(m).step(URL, 3598.4, False, 0.0))

    def test_new_watch_id_starts_over(self):
        m2 = dict(MAP, watch_id="Other_Chan-9", breaks=[[10.0, 100.0]])
        d = SkipDecider(Maps({WID: parse_map(MAP), "Other_Chan-9": parse_map(m2)}))
        d.step(URL, 600.0, False, 0.0)
        self.assertEqual(d.status(), {"breaks": 2, "skipped": 1})
        self.assertEqual(d.step(OTHER, 20.0, False, 1.0), 100.5)
        self.assertEqual(d.status(), {"breaks": 1, "skipped": 1})
        self.assertIsNone(d.step(URL, 300.0, False, 2.0))
        self.assertEqual(d.status(), {"breaks": 2, "skipped": 0})

    def test_status_line(self):
        self.assertIsNone(status_line(None))
        self.assertIsNone(status_line({"breaks": 0, "skipped": 0}))
        self.assertEqual(status_line({"breaks": 6, "skipped": 0}), "recording: 6 ad breaks will be skipped")
        self.assertEqual(status_line({"breaks": 1, "skipped": 0}), "recording: 1 ad break will be skipped")
        self.assertEqual(status_line({"breaks": 6, "skipped": 3}), "skipped 3 of 6 ad breaks")


class ParseMapTests(unittest.TestCase):
    def test_sorts_and_merges_close_breaks(self):
        m = parse_map(dict(MAP, breaks=[[1500, 1680], [600, 700], [701, 780]]))
        self.assertEqual(m["breaks"], [(600.0, 780.0), (1500.0, 1680.0)])

    def test_bad_maps(self):
        for bad in ([], {"duration": 1, "breaks": []}, dict(MAP, duration=0), dict(MAP, duration="1"),
                    dict(MAP, duration=True), dict(MAP, breaks=None), dict(MAP, breaks=[[5, 3]]),
                    dict(MAP, breaks=[[1, 2, 3]]), dict(MAP, breaks=[["a", 2]]), dict(MAP, breaks=[[-1, 2]])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_map(bad)

    def test_what_skipmap_py_writes_parses(self):
        # tools/skipmap.py make_map's exact fields
        m = {"watch_id": WID, "duration": 2580.5, "breaks": [[402.0, 571.5], [1100.0, 1290.0]],
             "made": "2026-11-19T10:00:00", "method": "clip-vitb32 logreg + black-snap", "head": "head.npz"}
        self.assertEqual(parse_map(m)["breaks"], [(402.0, 571.5), (1100.0, 1290.0)])


# ---------- map loading ----------

class MapStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.clock = Clock()

    def write(self, name, obj, mtime=None):
        p = self.d / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_loads_and_ignores_malformed_files_once(self):
        self.write(f"{WID}.json", MAP)
        self.write("broken.json", "{not json")
        self.write("nobreaks.json", {"watch_id": "x", "duration": 5})
        self.write("notes.txt", "ignored")
        s = MapStore(self.d, clock=self.clock)
        with self.assertLogs("adswap.skip", "WARNING") as cm:
            self.assertEqual(s.get(WID)["breaks"], [(600.0, 780.0), (1500.0, 1680.0)])
        self.assertEqual(len([o for o in cm.output if "ignoring" in o]), 2)
        self.assertIsNone(s.get("x"))
        self.clock.now += 31   # the periodic re-read does not log the same bad files again
        with self.assertNoLogs("adswap.skip", "WARNING"):
            s.get(WID)

    def test_a_map_dropped_in_mid_episode_is_picked_up(self):
        s = MapStore(self.d, clock=self.clock)
        self.assertIsNone(s.get(WID))
        self.write(f"{WID}.json", MAP)
        self.clock.now += 1.0
        self.assertIsNone(s.get(WID))           # stat checked at most every 2 s
        self.clock.now += 1.5
        self.assertIsNotNone(s.get(WID))

    def test_changed_and_removed_files(self):
        p = self.write(f"{WID}.json", MAP, mtime=1_700_000_000)
        s = MapStore(self.d, clock=self.clock)
        self.assertEqual(len(s.get(WID)["breaks"]), 2)
        self.write(f"{WID}.json", dict(MAP, breaks=[[10, 100]]), mtime=1_700_000_100)
        self.clock.now += 3
        self.assertEqual(len(s.get(WID)["breaks"]), 1)
        p.unlink()
        self.clock.now += 3
        self.assertIsNone(s.get(WID))

    def test_rereads_every_30s_even_with_no_change(self):
        self.write(f"{WID}.json", MAP)
        s = MapStore(self.d, clock=self.clock)
        with mock.patch.object(s, "_load", wraps=s._load) as load:
            s.get(WID)
            self.clock.now += 10
            s.get(WID)
            self.assertEqual(load.call_count, 1)
            self.clock.now += 25
            s.get(WID)
            self.assertEqual(load.call_count, 2)

    def test_missing_dir_never_raises(self):
        s = MapStore(self.d / "nope", clock=self.clock)
        with self.assertLogs("adswap.skip", "WARNING"):
            self.assertIsNone(s.get(WID))

    def test_watch_id_comes_from_the_file_not_its_name(self):
        self.write("whatever.json", MAP)
        self.assertIsNotNone(MapStore(self.d, clock=self.clock).get(WID))


# ---------- the glue ----------

class Tab:
    """the tv tab as SkipPlayback sees it: STATE_JS answers, seeks land at once."""

    def __init__(self, t=100.0, url=URL, paused=False, d=3600.0):
        self.t, self.url, self.paused, self.d = t, url, paused, d
        self.seeks, self.down = [], False

    def eval(self, js):
        if self.down:
            raise ConnectionError("devtools down")
        if js == player.STATE_JS:
            return {"t": self.t, "d": self.d, "paused": self.paused, "url": self.url}
        m = re.search(r"v\.currentTime = ([0-9.]+)", js)
        if m:
            self.seeks.append(float(m.group(1)))
            self.t = float(m.group(1))
            return True
        raise AssertionError(js[:80])


class PlaybackBase(unittest.TestCase):
    def make(self, show=lambda: GAME, **kw):
        self.clock = Clock()
        self.tab = Tab()
        self.cmds = []
        self.act = Actuator(lambda: (self.cmds.append("pi") or True, 0.0), lambda: (self.cmds.append("tv") or True, 0.0))
        self.sp = SkipPlayback(decider(), self.tab, self.act, show=show, clock=self.clock, **kw)
        return self.sp

    def run_for(self, secs, step=0.25, play=True):
        """the loop: on_idle about every `step` s while the video plays."""
        end = self.clock.now + secs
        while self.clock.now < end:
            self.clock.now += step
            if play:
                self.tab.t += step
            self.sp.idle(self.clock.now - 1000.0, 0.0)


class PlaybackTests(PlaybackBase):
    def test_skip_covers_seeks_holds_then_lets_go(self):
        sp = self.make()
        self.tab.t = 599.0
        with self.assertLogs("adswap.skip", "INFO") as cm:
            self.run_for(1.0)
        self.assertEqual(self.tab.seeks, [780.5])
        self.assertEqual(self.cmds, ["pi"])
        self.assertTrue(sp.holding())
        self.assertIn("skip: ad break 9:59 at AbC123xyz -> seek to 13:00 (skipped 1 of 2)", cm.output[-1])
        self.run_for(1.0)
        self.assertEqual(self.cmds, ["pi"])          # still held (1.5 s)
        self.run_for(1.0)
        self.assertEqual(self.cmds, ["pi", "tv"])    # the detector says GAME: down
        self.assertFalse(sp.holding())
        self.run_for(10.0)
        self.assertEqual(self.tab.seeks, [780.5])
        self.assertEqual(sp.status(), {"breaks": 2, "skipped": 1})

    def test_a_cover_the_detector_put_up_stays_up(self):
        self.make(show=lambda: BREAK)
        self.act.apply(BREAK, 0.0)
        self.tab.t = 650.0
        with self.assertLogs("adswap.skip", "INFO"):
            self.run_for(5.0)
        self.assertEqual(self.tab.seeks, [780.5])
        self.assertEqual(self.cmds, ["pi"])          # never down: the detector still wants it
        self.assertEqual(self.act.tv_shows, BREAK)

    def test_no_show_callable_leaves_the_drop_to_the_loop(self):
        self.make(show=None)
        self.tab.t = 650.0
        with self.assertLogs("adswap.skip", "INFO"):
            self.run_for(5.0)
        self.assertEqual(self.cmds, ["pi"])

    def test_switched_off_no_skip(self):
        self.make(allowed=lambda: False)
        self.tab.t = 650.0
        self.run_for(5.0)
        self.assertEqual((self.tab.seeks, self.cmds), ([], []))

    def test_override_tv_seeks_without_the_cover(self):
        self.make(cover_ok=lambda: False)
        self.tab.t = 650.0
        with self.assertLogs("adswap.skip", "INFO"):
            self.run_for(5.0)
        self.assertEqual((self.tab.seeks, self.cmds), ([780.5], []))

    def test_polls_at_most_twice_a_second(self):
        self.make()
        n = []
        orig = self.tab.eval
        self.tab.eval = lambda js: n.append(1) or orig(js)
        self.run_for(10.0, step=0.1)
        self.assertLessEqual(len(n), 21)

    def test_devtools_errors_never_reach_the_loop_and_back_off(self):
        self.make()
        self.tab.down = True
        n = []
        orig = self.tab.eval
        self.tab.eval = lambda js: n.append(1) or orig(js)
        with self.assertLogs("adswap.skip", "WARNING") as cm:
            self.run_for(10.0)
        self.assertEqual(len(cm.output), 1)          # rate-limited
        self.assertLessEqual(len(n), 3)              # one try per 5 s, not every half second

    def test_events(self):
        ev = []
        self.make(on_event=lambda kind, **f: ev.append((kind, f)))
        self.tab.t = 1499.0
        with self.assertLogs("adswap.skip", "INFO"):
            self.run_for(1.0)
        self.assertEqual(ev, [("skip", {"watch_id": WID, "video_t": 1499.75, "to": 1680.5, "ok": True, "skipped": 1,
                                        "breaks": 2})])

    def test_a_failing_event_hook_is_swallowed(self):
        self.make(on_event=lambda kind, **f: 1 / 0)
        self.tab.t = 650.0
        with self.assertLogs("adswap.skip", "INFO") as cm:
            self.run_for(1.0)
        self.assertEqual(self.tab.seeks, [780.5])
        self.assertTrue(any("event failed" in o for o in cm.output))

    def test_user_rewinds_into_the_ad(self):
        self.make()
        self.tab.t = 790.0
        self.run_for(2.0)
        self.tab.t = 700.0                             # 15 s back, a few times, from the phone remote
        self.run_for(30.0)
        self.assertEqual((self.tab.seeks, self.cmds), ([], []))


# ---------- wiring: steer.py, live.py, remote.py, recorder.py ----------

class SteerPinTests(unittest.TestCase):
    def test_decide_pinned(self):
        self.assertEqual(decide(GAME, None, 0.0, pinned=True), (BREAK, "skip"))
        self.assertEqual(decide(GAME, {"enabled": True}, 0.0, pinned=True), (BREAK, "skip"))
        self.assertEqual(decide(GAME, {"enabled": True}, 0.0, healing=True, pinned=True), (GAME, "healing"))
        self.assertEqual(decide(GAME, {"enabled": False}, 0.0, pinned=True), (GAME, "off"))
        o = {"enabled": True, "override": {"show": "tv", "until": 10.0}}
        self.assertEqual(decide(BREAK, o, 0.0, pinned=True), (GAME, "override tv"))
        self.assertEqual(decide(GAME, {"enabled": True}, 0.0), (GAME, "detector"))   # unpinned: unchanged


def tick(t, state=GAME):
    return Tick(t, np.array([0.8, 0.1, 0.1]), 0.1, state == BREAK, state, False)


class LiveWiringTests(PlaybackBase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.maps = Path(self.tmp.name) / "maps"
        self.maps.mkdir()
        (self.maps / f"{WID}.json").write_text(json.dumps(MAP))
        self.clock = Clock()
        self.tab = Tab()
        self.cmds = []
        self.act = Actuator(lambda: (self.cmds.append("pi") or True, 0.0), lambda: (self.cmds.append("tv") or True, 0.0))
        self.pipe = Pipeline(make_detector(), 1.0)

    def wire(self, state_dir=None):
        hooks = Hooks(0.0, state_dir, self.pipe, self.act, browser=None, clock=self.clock, wall=self.clock)
        with self.assertLogs("adswap", "INFO"):
            self.sp, wrap, kw = live.make_skip(str(self.maps), self.tab, self.act, self.pipe, hooks, clock=self.clock)
        return hooks, wrap, kw

    def test_without_state_dir_the_steer_holds_the_cover(self):
        hooks, wrap, kw = self.wire()
        self.assertIsNone(hooks.steering)
        steer = kw["steer"]
        self.assertEqual(steer(tick(1.0)), GAME)
        first = []
        on_idle = wrap(lambda t, s: first.append(t))
        self.tab.t = 650.0
        with self.assertLogs("adswap.skip", "INFO"):
            on_idle(5.0, 0.0)
        self.assertEqual(first, [5.0])                 # the old chain still runs, first
        self.assertEqual((self.tab.seeks, self.cmds), ([780.5], ["pi"]))
        self.assertEqual(steer(tick(6.0)), BREAK)     # a tick during the hold: the detector's GAME is overruled
        self.clock.now += 2.0
        self.assertEqual(steer(tick(7.0)), GAME)      # hold over: the detector decides again
        on_idle(8.0, 0.0)
        self.assertEqual(self.cmds, ["pi", "tv"])

    def test_with_state_dir_steering_is_pinned_and_status_has_the_map(self):
        d = Path(self.tmp.name) / "state"
        hooks, wrap, kw = self.wire(d)
        self.assertEqual(kw, {"steer": hooks.steering})
        on_idle = wrap(hooks.on_idle(lambda t, s: None))
        self.tab.t = 650.0
        with self.assertLogs("adswap", "INFO"):
            on_idle(5.0, 0.0)
        self.assertEqual((self.tab.seeks, self.cmds), ([780.5], ["pi"]))
        self.clock.now += 0.5
        on_idle(5.5, 0.0)                              # steering's idle would take a GAME cover down: pinned, it doesn't
        self.assertEqual(self.cmds, ["pi"])
        self.assertEqual(hooks.steering(tick(6.0)), BREAK)
        self.clock.now += 1.5
        self.tab.t += 2.0
        on_idle(7.5, 0.0)
        self.assertEqual(self.cmds, ["pi", "tv"])     # pin gone: steering takes it down
        self.clock.now += 1.5
        on_idle(9.0, 0.0)
        s = control.read_status(d, now=self.clock())
        self.assertEqual(s["skipmap"], {"breaks": 2, "skipped": 1})

    def test_switched_off_from_the_phone_no_skip(self):
        d = Path(self.tmp.name) / "state"
        hooks, wrap, kw = self.wire(d)
        control.write_control(d, enabled=False)
        on_idle = wrap(hooks.on_idle(lambda t, s: None))
        self.tab.t = 650.0
        with self.assertLogs("adswap", "INFO"):
            on_idle(5.0, 0.0)
            self.clock.now += 1.0
            on_idle(6.0, 0.0)
        self.assertEqual((self.tab.seeks, self.cmds), ([], []))

    def test_a_mapped_recording_ignores_the_detectors_break(self):
        # the sports detector calls survivor itself an ad (seen live 11-19): with a map, the map owns the ads
        for state_dir in (None, Path(self.tmp.name) / "state"):
            hooks, wrap, kw = self.wire(state_dir)
            steer = kw["steer"]
            on_idle = wrap(hooks.on_idle(lambda t, s: None) if state_dir else None)
            self.assertEqual(steer(tick(1.0, BREAK)), BREAK)      # no poll yet: nothing known about a map
            self.tab.t = 100.0                                    # show content, outside the breaks
            on_idle(2.0, 0.0)
            self.assertEqual(steer(tick(3.0, BREAK)), GAME)
            self.tab.url = OTHER                                  # no map: the detector decides again
            self.clock.now += 1.0
            on_idle(4.0, 0.0)
            self.assertEqual(steer(tick(5.0, BREAK)), BREAK)
            self.tab.url = Tab().url

    def test_status_null_without_a_map(self):
        d = Path(self.tmp.name) / "state"
        hooks, wrap, kw = self.wire(d)
        self.tab.url = OTHER
        on_idle = wrap(hooks.on_idle(lambda t, s: None))
        on_idle(5.0, 0.0)
        self.assertIn("skipmap", control.read_status(d, now=self.clock()))
        self.assertIsNone(control.read_status(d, now=self.clock())["skipmap"])


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def main(self, argv):
        seen = {}
        tab = Tab()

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
        made = []
        real = live.make_skip
        with mock.patch.object(live, "run", lambda *a, **k: seen.update(run=k)), \
                mock.patch.object(live, "load_detector", lambda *a: make_detector()), \
                mock.patch.object(live, "Extractor", lambda *a, **k: None), \
                mock.patch.object(live, "camera_frames", lambda *a: iter(())), \
                mock.patch.object(live, "make_skip", lambda *a: made.append(real(*a)) or made[-1]), \
                mock.patch.object(live.signal, "signal", lambda *a: None), \
                mock.patch.object(live, "setup_logging", lambda *a, **k: None), \
                mock.patch.object(player, "Browser", lambda *a, **k: tab), \
                mock.patch.object(player, "Cover", Cover), \
                mock.patch.object(player, "Watchdog", lambda *a, **k: object()), \
                mock.patch.object(player, "browser_frames", frames), \
                self.assertLogs("adswap", "INFO") as cm:
            live.main(["--model", "m", "--detector", "d"] + argv)
        return seen, made, cm.output

    def test_player_with_skip_maps(self):
        seen, made, _ = self.main(["--player", "--skip-maps", self.tmp.name])
        self.assertEqual(len(made), 1)
        self.assertIn("steer", seen["run"])
        self.assertIsNotNone(seen["on_idle"])

    def test_player_without_skip_maps_is_unchanged(self):
        seen, made, _ = self.main(["--player"])
        self.assertEqual(made, [])
        self.assertNotIn("steer", seen["run"])

    def test_skip_maps_without_player_is_ignored(self):
        seen, made, out = self.main(["--skip-maps", self.tmp.name])
        self.assertEqual(made, [])
        self.assertNotIn("steer", seen["run"])
        self.assertTrue(any("only works with --player" in o for o in out))

    def test_record_gets_the_skip_events(self):
        rec_dir = Path(self.tmp.name) / "rec"
        seen, made, _ = self.main(["--player", "--skip-maps", self.tmp.name, "--record", str(rec_dir)])
        sp = made[0][0]
        self.assertEqual(sp.on_event.__func__, recorder.Recorder.event)
        sp.on_event.__self__.close()


class RecorderEventTests(unittest.TestCase):
    def test_event_lands_in_the_session(self):
        with tempfile.TemporaryDirectory() as d:
            rec = recorder.Recorder(Path(d) / "rec", url=lambda: URL, threaded=False, rev_fn=lambda: "x",
                                    size_fn=lambda p: 0, free_fn=lambda p: 500e9)
            self.assertTrue(rec.start())
            rec.event("skip", to=780.5)                        # no session yet: dropped, no error
            rec.on_frame(0.0, np.zeros((4, 4, 3), np.uint8))
            rec.event("skip", to=780.5, video_t=600.0)
            rec.close()
            ev = [json.loads(x) for x in next((Path(d) / "rec").iterdir()).joinpath("events.jsonl").read_text().splitlines()]
            skips = [e for e in ev if e["event"] == "skip"]
            self.assertEqual([(e["to"], e["video_t"]) for e in skips], [(780.5, 600.0)])
            self.assertTrue(rec.enabled is False)


class RemoteLineTests(unittest.TestCase):
    def test_state_shows_the_skip_line(self):
        with tempfile.TemporaryDirectory() as d:
            r = remote.Remote(d, tv=mock.Mock(eval=mock.Mock(return_value={})), open_cdp=None)
            control.write_status(d, health="ok", covered=False, enabled=True, why="detector",
                                 skipmap={"breaks": 6, "skipped": 3})
            self.assertEqual(r.state()["adswap"]["skipmap"], "skipped 3 of 6 ad breaks")
            control.write_status(d, health="ok", covered=False, enabled=True, why="detector")
            self.assertIsNone(r.state()["adswap"]["skipmap"])

    def test_page_shows_it(self):
        html = remote.CLASSIC.read_text()   # the maintainer page (/classic)
        self.assertIn('id="skipLine"', html)
        self.assertIn("a.skipmap", html)


if __name__ == "__main__":
    unittest.main()
