"""MemoryDetector: FastDetector plus small recurrent networks, numpy only."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap.detector import FastDetector, MemoryDetector
from adswap.live import load_detector
from adswap.nerd import brain
from adswap.live import Pipeline

MODEL = Path(__file__).resolve().parents[1] / "model" / "model_memory.npz"


def feats(n, seed=1):
    return np.abs(np.random.default_rng(seed).normal(.3, .4, (n, 576))).astype(np.float32)


def slow_gru(g, i, feat, x, h):
    """network i, one second, written out gate by gate (torch's documented equations)."""
    s = lambda v: 1 / (1 + np.exp(-v))   # noqa: E731
    a = np.concatenate([np.tanh(g["p_weight"][i] @ ((feat - g["x_mu"][i]) / g["x_sd"][i]) + g["p_bias"][i]), (x - g["z_mu"][i]) / g["z_sd"][i]])
    wi, wh = np.split(g["g_weight_ih_l0"][i], 3), np.split(g["g_weight_hh_l0"][i], 3)
    bi, bh = np.split(g["g_bias_ih_l0"][i], 3), np.split(g["g_bias_hh_l0"][i], 3)
    r = s(wi[0] @ a + bi[0] + wh[0] @ h + bh[0])
    z = s(wi[1] @ a + bi[1] + wh[1] @ h + bh[1])
    n = np.tanh(wi[2] @ a + bi[2] + r * (wh[2] @ h + bh[2]))
    h = (1 - z) * n + z * h
    o = g["o_weight"][i] @ np.concatenate([h, a]) + g["o_bias"][i]
    return np.exp(o[2]) / np.exp(o).sum(), h


class MemoryTests(unittest.TestCase):
    def test_ctx_flag_picks_the_class_from_the_file(self):
        self.assertIs(type(load_detector(str(MODEL), ctx=True)), MemoryDetector)

    def test_matches_the_equations_written_out(self):
        d, f = MemoryDetector.load(str(MODEL)), FastDetector.load(str(MODEL))
        hs = [np.zeros(d.n_h[1]) for _ in range(d.n_h[0])]
        for v in feats(40):
            x = f.features_now(v)
            ps = []
            for i in range(d.n_h[0]):
                p, hs[i] = slow_gru(d.gru, i, v, x, hs[i])
                ps.append(p)
            z = [np.log(p / (1 - p)) for p in np.clip([f.score(x), np.mean(ps)], 1e-4, 1 - 1e-4)]
            self.assertAlmostEqual(d.step(v).p_ad, 1 / (1 + np.exp(-np.mean(z))), places=4)

    def test_reset_forgets(self):
        d = MemoryDetector.load(str(MODEL))
        a = [d.step(v).p_ad for v in feats(30)]
        d.reset()
        self.assertEqual(a, [d.step(v).p_ad for v in feats(30)])

    def test_bad_frame_leaves_the_memory_clean(self):
        d = MemoryDetector.load(str(MODEL))
        for v in feats(5):
            d.step(v)
        with self.assertLogs("adswap.detector", "ERROR"):
            d.step(np.full(576, np.nan, np.float32))
        self.assertTrue(np.isfinite(d.mem).all())
        self.assertTrue(np.isfinite(d.step(feats(1)[0]).p_ad))

    def test_nerd_mode_can_read_it(self):
        d = MemoryDetector.load(str(MODEL))
        pipe = Pipeline(d, 1.0)
        pipe.add(0.0, feats(1)[0])
        self.assertEqual(brain(pipe)["debug"]["kind"], "MemoryDetector")

    def test_refuses_broken_networks(self):
        z = dict(np.load(MODEL))
        for k, v in (("mem_o_bias", z["mem_o_bias"][:, :2]), ("mem_p_bias", z["mem_p_bias"] * np.nan)):
            with tempfile.TemporaryDirectory() as t:
                np.savez(Path(t) / "m.npz", **{**z, k: v})
                with self.assertRaises(ValueError):
                    MemoryDetector.load(str(Path(t) / "m.npz"))


if __name__ == "__main__":
    unittest.main()
