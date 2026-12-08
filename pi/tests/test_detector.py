import os
import tempfile
import unittest

import numpy as np

from adswap.detector import CLASSES, Detector

DIM, D = 6, 240
GAME, STUDIO, AD = 0, 1, 2


def make_detector(**kw):
    """tiny synthetic model: feature i lights up class i. constant segment hazards (mean game 10 min, studio 1 min,
    ad 2 min), a finished ad hands over to GAME 90% of the time."""
    W = np.zeros((DIM, 3))
    W[:3, :3] = 4 * np.eye(3)
    mean_len = np.array([600.0, 60.0, 120.0])
    h = np.tile((1 / mean_len)[:, None], (1, D + 1))
    h[:, 0], h[:, D] = 0.0, 0.5  # same edge conventions as best.py
    A = np.array([[0, .5, .5], [.5, 0, .5], [.9, .1, 0]])
    args = dict(W=W, b=np.zeros(3), hazard=h, trans=A, beta=0.25, enter=0.4, leave=0.3, d_max=D)
    args.update(kw)
    return Detector(**args)


def frame(c):
    x = np.zeros(DIM, np.float32)
    x[c] = 1.0
    return x


def feed(det, classes):
    return [det.step(frame(c)) for c in classes]


def first(results, pred=lambda r: r.hide):
    return next((i for i, r in enumerate(results) if pred(r)), None)


class DetectorTests(unittest.TestCase):
    def test_starts_showing_the_game(self):
        rs = feed(make_detector(), [GAME] * 30)
        self.assertFalse(any(r.hide for r in rs))
        self.assertLess(max(r.p_ad for r in rs[10:]), 0.05)  # (the very first second starts from a 1/3 prior)

    def test_hides_a_few_seconds_into_a_break_and_unhides_a_few_seconds_after(self):
        rs = feed(make_detector(), [GAME] * 60 + [AD] * 60 + [GAME] * 60)
        on = first(rs[60:])
        self.assertIsNotNone(on)
        self.assertTrue(2 <= on <= 10, f"hid {on}s into the break")
        self.assertTrue(all(r.hide for r in rs[60 + on:120]))
        off = first(rs[120:], lambda r: not r.hide)
        self.assertIsNotNone(off)
        self.assertTrue(1 <= off <= 10, f"un-hid {off}s after the game came back")
        self.assertFalse(any(r.hide for r in rs[120 + off:]))

    def test_short_ad_looking_blip_in_the_game_is_ignored(self):
        rs = feed(make_detector(), [GAME] * 60 + [AD] * 2 + [GAME] * 60)
        self.assertFalse(any(r.hide for r in rs))

    def test_short_game_looking_dip_inside_a_break_does_not_unhide(self):
        rs = feed(make_detector(), [GAME] * 60 + [AD] * 30 + [GAME] * 3 + [AD] * 30)
        self.assertTrue(all(r.hide for r in rs[60 + 10:]))

    def test_studio_is_its_own_class_and_is_not_hidden(self):
        rs = feed(make_detector(), [GAME] * 60 + [STUDIO] * 60)
        self.assertFalse(any(r.hide for r in rs))

    def test_probs_are_the_frames_own_softmax(self):
        r = make_detector().step(frame(AD))
        self.assertAlmostEqual(float(r.probs.sum()), 1.0, places=5)
        self.assertEqual(int(np.argmax(r.probs)), AD)

    def test_uses_only_the_past(self):
        prefix = [GAME] * 40 + [AD] * 20
        a = feed(make_detector(), prefix + [AD] * 40)
        b = feed(make_detector(), prefix + [GAME] * 40)
        self.assertEqual([(r.p_ad, r.hide) for r in a[:len(prefix)]], [(r.p_ad, r.hide) for r in b[:len(prefix)]])

    def test_runs_for_hours_without_a_reset(self):
        rng = np.random.default_rng(0)
        det = make_detector()
        seq, hide_for = [], []
        for _ in range(60):  # ~5h: long game stretches, ~3 minute breaks, a studio visit now and then
            n = int(rng.integers(300, 900))
            seq += [GAME] * n
            hide_for += [False] * n
            n = int(rng.integers(120, 240))
            seq += [AD] * n
            hide_for += [True] * n
            seq += [STUDIO] * int(rng.integers(0, 60))
            hide_for += [False] * (len(seq) - len(hide_for))
        rs = feed(det, seq)
        self.assertEqual(det.alpha.shape, (3, D + 1))
        self.assertAlmostEqual(float(det.alpha.sum()), 1.0)
        self.assertTrue(np.isfinite(det.alpha).all())
        agree = np.mean([r.hide == h for r, h in zip(rs, hide_for)])
        self.assertGreater(agree, 0.97)  # the few seconds around each edge are the only disagreements

    def test_ages_cap_at_d_max_so_long_sessions_stay_stable(self):
        det = make_detector()
        feed(det, [GAME] * (3 * D))
        self.assertTrue(np.isfinite(det.alpha).all())
        self.assertGreater(det.alpha[GAME].sum(), 0.99)
        self.assertLess(det.step(frame(AD)).p_ad, 0.4)  # and one odd frame still doesn't flip it

    def test_reset_forgets(self):
        det = make_detector()
        feed(det, [AD] * 60)
        self.assertTrue(det.on)
        det.reset()
        self.assertFalse(det.on)
        self.assertFalse(det.step(frame(GAME)).hide)

    def test_float16_features_are_fine(self):
        a, b = make_detector(), make_detector()
        x = np.random.default_rng(1).normal(size=DIM)
        np.testing.assert_allclose(a.step(x.astype(np.float16)).probs, b.step(x.astype(np.float16).astype(np.float32)).probs)


class LoadTests(unittest.TestCase):
    def save(self, path, det, **over):
        fields = dict(W=det.W, b=det.b, hazard=det.h, trans=det.A, beta=det.beta, enter=det.enter, leave=det.leave,
                      d_max=det.d_max, classes=np.array(CLASSES), features=np.array("mobilenet_v3_small"))
        fields.update(over)
        np.savez(path, **fields)

    def test_roundtrip_gives_identical_decisions(self):
        det = make_detector()
        seq = [GAME] * 30 + [AD] * 40 + [GAME] * 30
        want = [(r.p_ad, r.hide) for r in feed(det, seq)]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "model.npz")
            self.save(p, make_detector())
            got = Detector.load(p, expect_features="mobilenet_v3_small")
            self.assertEqual([(r.p_ad, r.hide) for r in feed(got, seq)], want)

    def test_rejects_wrong_features_classes_and_shapes(self):
        det = make_detector()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.npz")
            self.save(p, det, features=np.array("resnet18"))
            with self.assertRaises(ValueError):
                Detector.load(p)
            self.save(p, det, classes=np.array(["GAME", "AD", "STUDIO"]))
            with self.assertRaises(ValueError):
                Detector.load(p)
            self.save(p, det, d_max=D - 1)
            with self.assertRaises(ValueError):
                Detector.load(p)

    def test_rejects_inverted_thresholds(self):
        with self.assertRaises(ValueError):
            make_detector(enter=0.3, leave=0.4)


if __name__ == "__main__":
    unittest.main()
