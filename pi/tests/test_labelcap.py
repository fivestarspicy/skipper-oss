"""--save-label-features (adswap/labelcap.py): ring buffer, tap -> vectors, undo, and flag off = the loop unchanged.
synthetic vectors and temporary folders only."""
import json
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

from adswap import labelcap
from adswap.live import Pipeline, Tick, make_state_machine
from adswap.state import BREAK, GAME
from tests.test_detector import AD, DIM, GAME as G, frame, make_detector
from tests.test_live_readiness import MainHarness


class Wall:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def tick(t, c=G, state=GAME):
    probs = np.full(3, 0.1)
    probs[c] = 0.8
    return Tick(float(t), probs, 0.9 if c == AD else 0.1, c == AD, state, False, frame(c) + t / 1000)


def mark(d, ts, kind, **kw):
    with open(Path(d) / "marks.jsonl", "a") as f:
        f.write(json.dumps({"ts": ts, "kind": kind, "src": "remote", **kw}) + "\n")


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.wall = Wall()

    def cap(self, **kw):
        c = labelcap.LabelCapture(self.d, wall=self.wall, threaded=False, **kw)
        self.addCleanup(lambda: c._stop.set())
        return c

    def feed(self, cap, classes):
        """one tick per wall second; returns the wall time of the last one."""
        for c in classes:
            self.wall.t += 1
            cap.on_tick(tick(self.wall.t, c))
        return self.wall.t

    def shards(self):
        return sorted((self.d / labelcap.FEATURE_DIR).glob("*.npz"))

    def test_ring_keeps_only_the_last_ring_s_ticks(self):
        cap = self.cap(ring_s=10)
        self.feed(cap, [G] * 50)
        self.assertLessEqual(len(cap.ring), 14)
        self.assertEqual(cap.ring[-1][0], self.wall.t)

    def test_window_is_the_seconds_up_to_the_tap(self):
        cap = self.cap(window_s=5)
        last = self.feed(cap, [G] * 20)
        rows = cap.window(last - 2.5)
        self.assertEqual([r[0] for r in rows], [last - 7, last - 6, last - 5, last - 4, last - 3])

    def test_tap_becomes_a_shard_after_the_grace_time(self):
        cap = self.cap(window_s=5, grace_s=35)
        self.feed(cap, [G] * 20)
        ts = self.feed(cap, [AD] * 8)
        mark(self.d, ts, "ad", p_ad=0.2, url="https://tv.youtube.com/watch/x")
        self.feed(cap, [AD] * 3)          # ticks after the tap are not part of it
        cap.poll()
        self.assertEqual(self.shards(), [])        # held for undo
        self.wall.t = ts + 36
        cap.poll()
        [s] = self.shards()
        z = np.load(s, allow_pickle=False)
        self.assertEqual(z["X"].shape, (6, DIM))   # ts - 5 .. ts inclusive
        self.assertEqual(str(z["kind"]), "ad")
        self.assertEqual(str(z["src"]), "remote")
        self.assertEqual(float(z["mark_ts"]), ts)
        np.testing.assert_allclose(z["lag"], [5, 4, 3, 2, 1, 0])
        np.testing.assert_allclose(z["X"][-1], frame(AD) + ts / 1000, rtol=1e-6)
        self.assertTrue(z["hide"].all())
        self.assertEqual(json.loads(str(z["mark"]))["url"], "https://tv.youtube.com/watch/x")
        self.assertEqual(cap.saved, 1)

    def test_undo_inside_the_grace_time_saves_nothing(self):
        cap = self.cap()
        ts = self.feed(cap, [G] * 10)
        mark(self.d, ts, "not_ad")
        cap.poll()
        mark(self.d, ts + 3, "undo", undo_ts=ts)
        self.wall.t = ts + 100
        cap.poll()
        self.assertEqual(self.shards(), [])
        self.assertEqual(cap.undone, 1)

    def test_undo_after_the_shard_was_written_is_noted(self):
        cap = self.cap(grace_s=0)
        ts = self.feed(cap, [G] * 10)
        mark(self.d, ts, "not_ad")
        cap.poll()
        self.assertEqual(len(self.shards()), 1)
        mark(self.d, ts + 40, "undo", undo_ts=ts)
        cap.poll()
        [line] = (self.d / labelcap.FEATURE_DIR / labelcap.UNDO_FILE).read_text().splitlines()
        self.assertEqual(json.loads(line)["undo_ts"], ts)

    def test_marks_from_before_start_are_ignored_and_half_lines_wait(self):
        mark(self.d, 123.0, "ad")
        cap = self.cap(grace_s=0)
        ts = self.feed(cap, [AD] * 10)
        line = json.dumps({"ts": ts, "kind": "ad"})
        with open(self.d / "marks.jsonl", "a") as f:
            f.write(line[:10])
        cap.poll()
        self.assertEqual(self.shards(), [])
        with open(self.d / "marks.jsonl", "a") as f:
            f.write(line[10:] + "\n")
        cap.poll()
        self.assertEqual(len(self.shards()), 1)

    def test_a_tap_with_no_ticks_before_it_is_dropped(self):
        cap = self.cap(grace_s=0)
        self.feed(cap, [G] * 5)
        with self.assertLogs("adswap.labelcap", "ERROR"):
            mark(self.d, self.wall.t + 60, "ad")
            cap.poll()
        self.assertEqual(self.shards(), [])
        self.assertEqual(cap.missed, 1)

    def test_same_mark_twice_and_unknown_kinds_are_ignored(self):
        cap = self.cap(grace_s=0)
        ts = self.feed(cap, [G] * 6)
        mark(self.d, ts, "ad")
        mark(self.d, ts, "ad")
        mark(self.d, ts, "channel")
        cap.poll()
        self.assertEqual(len(self.shards()), 1)

    def test_tick_without_feat_or_broken_never_raises(self):
        cap = self.cap()
        cap.on_tick(Tick(1.0, np.ones(3) / 3, 0.1, False, GAME, False))   # flag off: no vector
        self.assertEqual(len(cap.ring), 0)
        class Broken:
            feat, t, probs, p_ad, hide, state = frame(G), 1.0, None, "x", False, GAME
        with self.assertLogs("adswap.labelcap", "ERROR"):
            cap.on_tick(Broken())
        cap.on_tick(Broken())   # rate-limited, still no raise
        self.assertEqual(len(cap.ring), 0)

    def test_full_disk_drops_the_tap_without_raising(self):
        cap = self.cap(grace_s=0, min_free_gb=1e9)
        ts = self.feed(cap, [G] * 6)
        mark(self.d, ts, "ad")
        with self.assertLogs("adswap.labelcap", "ERROR"):
            cap.poll()
        self.assertEqual(self.shards(), [])
        self.assertEqual(cap.dropped, 1)

    def test_close_flushes_pending_and_threaded_poll_works(self):
        cap = labelcap.LabelCapture(self.d, poll_s=0.02, grace_s=0)
        for i in range(8):
            cap.on_tick(tick(i, AD))
        mark(self.d, time.time(), "ad")
        t0 = time.time()
        while not self.shards() and time.time() - t0 < 3:
            time.sleep(0.02)
        cap.close()
        self.assertEqual(len(self.shards()), 1)

    def test_from_args_off_or_without_state_dir_is_none(self):
        class A:
            save_label_features = False
            state_dir = None
        pipe = Pipeline(make_detector(), 1.0)
        self.assertIsNone(labelcap.from_args(A(), pipe))
        A.save_label_features = True
        with self.assertLogs("adswap.labelcap", "ERROR"):
            self.assertIsNone(labelcap.from_args(A(), pipe))
        self.assertFalse(pipe.keep_feat)


class PipelineFeatTests(unittest.TestCase):
    def ticks(self, keep):
        pipe = Pipeline(make_detector(), 1.0, make_state_machine())
        pipe.keep_feat = keep
        out = []
        for i, c in enumerate([G] * 40 + [AD] * 60 + [G] * 30):
            out += pipe.add(float(i), frame(c))
        return out

    def test_keep_feat_only_adds_the_vector(self):
        off, on = self.ticks(False), self.ticks(True)
        self.assertTrue(all(k.feat is None for k in off))
        for a, b in zip(off, on):
            self.assertEqual((a.t, a.p_ad, a.hide, a.state, a.changed), (b.t, b.p_ad, b.hide, b.state, b.changed))
            np.testing.assert_array_equal(a.probs, b.probs)
        np.testing.assert_allclose(on[50].feat, frame(AD))


class MainLabelTests(MainHarness, unittest.TestCase):
    """live.main with the hardware mocked: the flag leaves every cover call as it was and saves the tapped vectors."""

    def frames_with_tap(self, d):
        def frames():
            for i, c in enumerate([G] * 30 + [AD] * 60 + [G] * 40):
                if i == 70 and d is not None:
                    mark(d, time.time(), "ad")
                yield float(i), frame(c)
        return frames

    def test_flag_off_and_on_give_the_same_cover_calls(self):
        with tempfile.TemporaryDirectory() as d:
            self.run_main(["--state-dir", d], self.frames_with_tap(None))
            plain = list(self.calls)
            self.assertIn("pi", plain)
            self.assertFalse((Path(d) / labelcap.FEATURE_DIR).exists())
            self.run_main(["--state-dir", d, "--save-label-features"], self.frames_with_tap(d))
            self.assertEqual(self.calls, plain)
            [s] = list((Path(d) / labelcap.FEATURE_DIR).glob("*.npz"))
            z = np.load(s)
            self.assertEqual(z["X"].shape[1], DIM)
            self.assertGreater(len(z["X"]), 0)

    def test_flag_without_state_dir_runs_on(self):
        self.run_main([], self.frames_with_tap(None))
        plain = list(self.calls)
        with self.assertLogs("adswap.labelcap", "ERROR"):
            self.run_main(["--save-label-features"], self.frames_with_tap(None))
        self.assertEqual(self.calls, plain)


if __name__ == "__main__":
    unittest.main()
