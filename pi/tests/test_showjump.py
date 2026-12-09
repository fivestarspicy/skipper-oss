"""showhead.Jumper (--show-jump-s): jump through a survivor break when watching on a delay."""
import unittest

import numpy as np

from adswap.showhead import Jumper, ShowDetector, ShowMode
from adswap.state import BREAK, GAME


class FakeVideo:
    """a 'video' at time pos; ad between [a0, a1). seek_by moves it (clamped at edge)."""

    def __init__(self, pos, a0, a1, edge=1e9):
        self.pos, self.a0, self.a1, self.edge, self.seeks = pos, a0, a1, edge, []

    def seek_by(self, d):
        b = self.pos
        self.pos = min(self.edge, max(0.0, b + d))
        self.seeks.append(d)
        return (b, self.pos)

    def p(self):
        return 0.95 if self.a0 <= self.pos < self.a1 else 0.05


def drive(j, v, t0=0.0, n=400):
    """1 frame/s; video plays 1 s per frame. returns ('landed', t) or ('busy', t)."""
    t = t0
    r = j.start(t)
    while r == "busy" and n:
        t += 1.0
        v.pos += 1.0
        r = j.feed(t, v.p())
        n -= 1
    return r, t


class TestJumper(unittest.TestCase):
    def test_off_when_inactive(self):
        j = Jumper(lambda d: (0, d))
        self.assertIsNone(j.feed(1.0, 0.9))

    def test_jumps_through_and_lands_just_past_the_break(self):
        v = FakeVideo(pos=15, a0=0, a1=200)   # cover went up 15 s into a 200 s break
        j = Jumper(v.seek_by, jump_s=20, back_s=10, settle_s=2.5, check_n=3)
        r, _ = drive(j, v)
        self.assertEqual(r, "landed")
        self.assertFalse(j.active)
        self.assertLess(v.seeks[-1], -10)
        self.assertLessEqual(v.pos, v.a1)                  # back at or inside the break end: no show skipped
        self.assertGreater(v.pos, v.a1 - 25)               # at most one jump (+ the check) of break left
        self.assertLessEqual(j.total, 12)

    def test_live_edge_stops_without_seeking_back(self):
        v = FakeVideo(pos=15, a0=0, a1=200, edge=16)
        j = Jumper(v.seek_by, jump_s=20)
        self.assertEqual(j.start(0.0), "landed")
        self.assertFalse(any(d < 0 for d in v.seeks))

    def test_no_video(self):
        j = Jumper(lambda d: None, jump_s=20)
        self.assertEqual(j.start(0.0), "landed")

    def test_seek_raises(self):
        def boom(d):
            raise RuntimeError("cdp gone")
        self.assertEqual(Jumper(boom).start(0.0), "landed")

    def test_max_jumps(self):
        v = FakeVideo(pos=0, a0=0, a1=1e6)
        j = Jumper(v.seek_by, jump_s=20, max_jumps=3)
        r, _ = drive(j, v)
        self.assertEqual(r, "landed")
        self.assertEqual(j.total, 3)
        self.assertFalse(any(d < 0 for d in v.seeks))

    def test_settle_frames_ignored(self):
        v = FakeVideo(pos=15, a0=0, a1=1000)
        j = Jumper(v.seek_by, jump_s=20, settle_s=2.5, check_n=3)
        j.start(0.0)
        # stale show-looking frames during the settle must not land it
        self.assertEqual(j.feed(1.0, 0.0), "busy")
        self.assertEqual(j.feed(2.0, 0.0), "busy")
        self.assertEqual(j._ps, [])


class FakeEnc:
    def __call__(self, x):
        return np.zeros((1, 2), np.float32)


class TestShowModeJump(unittest.TestCase):
    def make(self, v):
        j = Jumper(v.seek_by, jump_s=20, back_s=10, settle_s=2.5, check_n=3)
        sm = ShowMode(FakeEnc(), (np.zeros(2), 0.0), ShowDetector(), jumper=j)
        sm.mode = "show"
        return sm, j

    def run_frames(self, sm, v, n, t=0.0):
        import adswap.showhead as sh
        out = []
        orig = sh.head_proba
        sh.head_proba = lambda f, w, b: v.p()
        sh_frame = sh.frame_input
        sh.frame_input = lambda fr: fr
        try:
            for _ in range(n):
                t += 1.0
                v.pos += 1.0
                sm.score(t, None)
                out.append((t, v.pos, sm.decide(GAME)))
        finally:
            sh.head_proba, sh.frame_input = orig, sh_frame
        return out, t

    def test_cover_stays_up_through_jumps_then_uncovers_after_break(self):
        v = FakeVideo(pos=100, a0=130, a1=330)
        sm, j = self.make(v)
        out, _ = self.run_frames(sm, v, 120)
        states = [s for _, _, s in out]
        self.assertIn(BREAK, states)
        first = states.index(BREAK)
        last = len(states) - 1 - states[::-1].index(BREAK)
        self.assertNotIn(GAME, states[first:last + 1])     # never a flash of ad mid-jumping
        self.assertGreaterEqual(j.total, 5)
        self.assertEqual(states[-1], GAME)
        # wall time spent covered is far less than the 200 s break
        self.assertLess(last - first, 80)
        # the video is past the break, and uncovered there
        self.assertGreater(v.pos, v.a1)

    def test_no_show_frame_skipped(self):
        """every show second after the break is either seen uncovered or never jumped over."""
        v = FakeVideo(pos=100, a0=130, a1=330)
        sm, j = self.make(v)
        out, _ = self.run_frames(sm, v, 200)
        seen_show = sorted(pos for _, pos, s in out if s == GAME and pos >= v.a1)
        self.assertTrue(seen_show)
        self.assertLessEqual(seen_show[0] - v.a1, 4)   # the show is back within the uncover latency

    def test_no_jumper_unchanged(self):
        v = FakeVideo(pos=100, a0=130, a1=330)
        sm = ShowMode(FakeEnc(), (np.zeros(2), 0.0), ShowDetector())
        sm.mode = "show"
        out, _ = self.run_frames(sm, v, 60)
        self.assertEqual(v.seeks, [])
        self.assertIsNone(sm.status()["show"]["jump"])

    def test_status_has_jump(self):
        v = FakeVideo(pos=0, a0=1e6, a1=2e6)
        sm, j = self.make(v)
        self.assertEqual(sm.status()["show"]["jump"], {"active": False, "jumps": 0, "total": 0})


if __name__ == "__main__":
    unittest.main()


class TestSkipSports(unittest.TestCase):
    def test_sports_model_skipped_in_show_mode_after_first_frame(self):
        import adswap.showhead as sh
        calls = []

        def base(fr):
            calls.append(1)
            return np.ones(3)
        for skip, want in ((True, 1), (False, 4)):
            calls.clear()
            sm = ShowMode(FakeEnc(), (np.zeros(2), 0.0), ShowDetector(), skip_sports=skip)
            sm.control = lambda: {"mode": "show"}
            orig, of = sh.head_proba, sh.frame_input
            sh.head_proba, sh.frame_input = (lambda f, w, b: 0.0), (lambda fr: fr)
            try:
                run = sm.extract(base)
                out = [run(None, t=float(i)) for i in range(4)]
            finally:
                sh.head_proba, sh.frame_input = orig, of
            self.assertEqual(len(calls), want)
            self.assertTrue(all(o is not None for o in out))

    def test_sports_mode_always_runs_base(self):
        calls = []
        sm = ShowMode(FakeEnc(), (np.zeros(2), 0.0), ShowDetector(), skip_sports=True)
        sm.control = lambda: {"mode": "sports"}
        run = sm.extract(lambda fr: calls.append(1) or np.ones(3))
        for i in range(3):
            run(None, t=float(i))
        self.assertEqual(len(calls), 3)
