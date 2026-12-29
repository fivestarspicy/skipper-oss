"""FastDetector: two-stage detector (novelty-weighted filter + small tree model), numpy only. synthetic inputs plus the shipped model file."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap.detector import CtxDetector, FastDetector
from adswap.live import load_detector

MODEL = Path(__file__).resolve().parents[1] / "model" / "model_fast.npz"
CTX = MODEL.with_name("model_ctx.npz")
IN = {n: i for i, n in enumerate(FastDetector.NAMES)}


def stump(name, thr, lo, hi):
    """one tree: input <= thr -> lo, else hi"""
    return (np.array([[IN[name], -1, -1]]), np.array([[thr, 0, 0]], float), np.array([[[1, 2], [1, 1], [2, 2]]]), np.array([[0, lo, hi]], float))


def make(trees):
    rng = np.random.default_rng(0)
    W = np.zeros((576, 3), np.float32)
    W[:10, 0], W[10:20, 2] = 1, 1                       # first ten inputs = game, next ten = ad
    h = np.full((3, 241), 1 / 200.0)
    h[:, 0], h[:, 240] = 0, .5
    A = np.array([[0, .5, .5], [.5, 0, .5], [.9, .1, 0]])
    return FastDetector(W, np.zeros(3, np.float32), h, A, np.zeros(576, np.float32), rng.normal(0, .1, (576, 24)).astype(np.float32), trees)


def frames(kind, n, seed=0):
    x = np.random.default_rng(seed).normal(0, .02, (n, 576)).astype(np.float32)
    x[:, slice(0, 10) if kind == "game" else slice(10, 20)] += 1
    return x


class FastTests(unittest.TestCase):
    def test_tree_walk(self):
        d = make(stump("ad1", 0.0, -3.0, 3.0))
        x = np.zeros(len(IN), np.float32)
        x[IN["ad1"]] = 1
        self.assertAlmostEqual(d.score(x), 1 / (1 + np.exp(-3)))
        x[IN["ad1"]] = 0                                # exactly on the threshold goes left, like lightgbm
        self.assertAlmostEqual(d.score(x), 1 / (1 + np.exp(3)))

    def test_covers_and_uncovers(self):
        d = make(stump("ad1", 0.0, -3.0, 3.0))
        hide = [d.step(f).hide for f in np.concatenate([frames("game", 60), frames("ad", 60), frames("game", 60)])]
        self.assertFalse(any(hide[:60]))
        self.assertTrue(all(hide[60:120]))
        self.assertFalse(any(hide[120:]))

    def test_new_shot_counts_more_than_a_repeat(self):
        d = make(None)
        game, ad = frames("game", 30), frames("ad", 1)
        for f in game:
            last = d.features_now(f)
        first_ad = d.features_now(ad[0])
        self.assertLess(last[IN["nov"]], .05)
        self.assertGreater(first_ad[IN["nov"]], .5)
        self.assertGreater(first_ad[IN["pf"]] - last[IN["pf"]], first_ad[IN["pb"]] - last[IN["pb"]])

    def test_bad_frame_is_ignored(self):
        d = make(stump("ad1", 0.0, -3.0, 3.0))
        for f in frames("ad", 20):
            d.step(f)
        with self.assertLogs("adswap.detector", "ERROR"):
            self.assertTrue(d.step(np.full(576, np.nan, np.float32)).hide)
        self.assertFalse([d.step(f) for f in frames("game", 5)][-1].hide)

    def test_reset_forgets(self):
        d = make(None)
        a = [d.features_now(f) for f in frames("ad", 80)]
        d.reset()
        b = [d.features_now(f) for f in frames("ad", 80)]
        np.testing.assert_array_equal(a, b)

    def test_history_is_bounded(self):
        d = make(None)
        for f in frames("ad", 200):
            d.features_now(f)
        self.assertEqual(len(d.hist), 60)

    def test_refuses_broken_trees(self):
        f, t, n, v = stump("ad1", 0.0, -3.0, 3.0)
        for bad in ((f + 99, t, n, v), (f, t * np.nan, n, v), (f, t, n + 5, v), (f, t[:, :2], n, v)):
            with self.assertRaises(ValueError):
                make(bad)


class ShippedModelTests(unittest.TestCase):
    def test_ctx_flag_picks_the_class_from_the_file(self):
        self.assertIs(type(load_detector(str(MODEL), ctx=True)), FastDetector)
        self.assertIs(type(load_detector(str(CTX), ctx=True)), CtxDetector)

    def test_runs_and_stays_finite(self):
        d = FastDetector.load(str(MODEL))
        for f in np.abs(np.random.default_rng(1).normal(.3, .4, (400, 576))).astype(np.float32):
            r = d.step(f)
            self.assertTrue(0 <= r.p_ad <= 1 and np.isfinite(r.probs).all())

    def test_refuses_a_model_with_other_inputs(self):
        z = dict(np.load(MODEL))
        z["fast_names"] = z["fast_names"][::-1]
        with tempfile.TemporaryDirectory() as t:
            np.savez(Path(t) / "m.npz", **z)
            with self.assertRaises(ValueError):
                FastDetector.load(str(Path(t) / "m.npz"))


if __name__ == "__main__":
    unittest.main()
