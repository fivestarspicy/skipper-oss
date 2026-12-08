"""FusedDetector (numpy) must reproduce methods/r3_clipfuse.py Method.step (adswap-data repo) decision for decision.
needs scikit-learn and a checkout of adswap-data (env ADSWAP_DATA, default ../adswap-data next to this repo); skipped without them.
the real-features test additionally needs data/<game>.npz there."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap.detector import CLASSES, FUSED_FEATURES, FusedDetector

DATA = Path(os.environ.get("ADSWAP_DATA", Path(__file__).resolve().parents[3] / "adswap-data"))
DM, DC, D = 576, 512, 240


def load_method():
    path = DATA / "methods" / "r3_clipfuse.py"
    if not path.exists():
        raise unittest.SkipTest(f"no adswap-data checkout at {DATA} (set ADSWAP_DATA)")
    try:
        spec = importlib.util.spec_from_file_location("r3_clipfuse_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except ImportError as e:
        raise unittest.SkipTest(f"cannot import r3_clipfuse: {e}")
    return mod


def heads(rng):
    """random-ish heads that actually separate three feature clusters (so the filter flips)."""
    def head(dim, scale):
        W = rng.normal(0, scale, (dim, 3)).astype(np.float32)
        return W, rng.normal(0, 0.3, 3).astype(np.float32)
    return head(DM, 0.15), head(DC, 0.4)


def duration_model(rng):
    mean_len = np.array([600.0, 60.0, 120.0])
    h = np.tile((1 / mean_len)[:, None], (1, D + 1)) * rng.uniform(0.8, 1.2, (3, D + 1))
    h[:, 0], h[:, D] = 0.0, 0.5
    A = np.array([[0, .5, .5], [.5, 0, .5], [.9, .1, 0]])
    return h, A


def build(mod, rng):
    (Wm, bm), (Wc, bc) = heads(rng)
    h, A = duration_model(rng)
    m = mod.Method()
    m.Wm, m.bm, m.Wc, m.bc, m.h, m.A = Wm, bm, Wc, bc, h, A
    det = FusedDetector(Wm, bm, Wc, bc, mod.FUSE_W, h, A, mod.B.BETA, mod.B.ENTER, mod.B.LEAVE, mod.B.D)
    return m, det


def replay(m, det, mob, clip):
    m.reset({})
    det.reset()
    hides = []
    for x, c in zip(mob, clip):
        want = m.step({"mobilenet": x, "clip": c})
        got = det.step(np.concatenate([x, c]))
        assert want == got.hide, f"decisions differ at step {len(hides)}: method {want}, detector {got.hide}"
        np.testing.assert_allclose(det.alpha, m.alpha, rtol=0, atol=1e-12)
        hides.append(want)
    return np.array(hides)


class FusedEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_method()
        assert cls.mod.B.D == D, "test assumes the default D=240 (unset the D env var)"

    def test_synthetic_clusters_identical_decisions_and_the_filter_flips(self):
        rng = np.random.default_rng(0)
        m, det = build(self.mod, rng)
        proto_m = rng.normal(0, 1, (3, DM)).astype(np.float32)
        proto_c = rng.normal(0, 1, (3, DC)).astype(np.float32)
        proto_c /= np.linalg.norm(proto_c, axis=1, keepdims=True)
        # game 90 s, ad 60 s, game 90 s, studio 30 s, ad 40 s, game 60 s
        seq = [0] * 90 + [2] * 60 + [0] * 90 + [1] * 30 + [2] * 40 + [0] * 60
        mob = np.stack([proto_m[c] + rng.normal(0, 0.5, DM) for c in seq]).astype(np.float32)
        clip = np.stack([proto_c[c] + rng.normal(0, 0.02, DC) for c in seq]).astype(np.float32)
        hides = replay(m, det, mob, clip)
        self.assertTrue(hides.any() and not hides.all(), "test sequence should make the filter flip")

    def test_random_noise_features_identical_decisions(self):
        rng = np.random.default_rng(1)
        m, det = build(self.mod, rng)
        mob = rng.normal(0, 1, (1500, DM)).astype(np.float32)
        clip = rng.normal(0, 1, (1500, DC)).astype(np.float32)
        replay(m, det, mob, clip)

    def test_fuse_weight_is_respected(self):
        rng = np.random.default_rng(2)
        m, det = build(self.mod, rng)
        mob = rng.normal(0, 1, (200, DM)).astype(np.float32)
        clip = rng.normal(0, 1, (200, DC)).astype(np.float32)
        old = self.mod.FUSE_W
        try:
            self.mod.FUSE_W = 0.8
            det.fuse_w = 0.8
            replay(m, det, mob, clip)
        finally:
            self.mod.FUSE_W = old

    def test_real_features_identical_decisions(self):
        files = sorted((DATA / "data").glob("*.npz")) if (DATA / "data").is_dir() else []
        if not files:
            self.skipTest("no data/*.npz in the adswap-data checkout")
        z = np.load(files[0], allow_pickle=False)
        if "clip" not in z.files:
            self.skipTest(f"{files[0].name} has no clip features")
        n = 3000
        mob, clip = z["mobilenet"][:n].astype(np.float32), z["clip"][:n].astype(np.float32)
        rng = np.random.default_rng(3)
        m, det = build(self.mod, rng)
        # heads that respond to real feature scale: random projections of centered features
        mu_m, sd_m = mob.mean(0), mob.std(0) + 1e-6
        mu_c, sd_c = clip.mean(0), clip.std(0) + 1e-6
        m.Wm = det.W = (rng.normal(0, 1, (DM, 3)) / sd_m[:, None] / np.sqrt(DM) * 3).astype(np.float32)
        m.bm = det.b = (-(mu_m / sd_m) @ (m.Wm * sd_m[:, None])).astype(np.float32)
        m.Wc = det.Wc = (rng.normal(0, 1, (DC, 3)) / sd_c[:, None] / np.sqrt(DC) * 3).astype(np.float32)
        m.bc = det.bc = (-(mu_c / sd_c) @ (m.Wc * sd_c[:, None])).astype(np.float32)
        hides = replay(m, det, mob, clip)
        self.assertTrue(hides.any(), "random heads on real features should hide something")


class FusedDetectorBasicsTests(unittest.TestCase):
    def make(self):
        rng = np.random.default_rng(0)
        (Wm, bm), (Wc, bc) = heads(rng)
        h, A = duration_model(rng)
        return FusedDetector(Wm, bm, Wc, bc, 0.5, h, A, 0.25, 0.4, 0.3, D), (Wm, bm, Wc, bc, h, A)

    def test_wrong_feature_length_is_an_error(self):
        det, _ = self.make()
        self.assertEqual(det.dim, DM + DC)
        with self.assertRaises(ValueError):
            det.step(np.zeros(DM))

    def test_load_roundtrip_and_refuses_the_plain_model(self):
        det, (Wm, bm, Wc, bc, h, A) = self.make()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "model_clip.npz")
            np.savez(p, Wm=Wm, bm=bm, Wc=Wc, bc=bc, fuse_w=0.5, hazard=h, trans=A, beta=0.25, enter=0.4, leave=0.3,
                     d_max=D, classes=np.array(CLASSES), features=np.array(FUSED_FEATURES))
            got = FusedDetector.load(p)
            x = np.random.default_rng(1).normal(0, 1, DM + DC).astype(np.float32)
            self.assertEqual(got.step(x).p_ad, det.step(x).p_ad)
            q = os.path.join(d, "model.npz")
            np.savez(q, W=Wm, b=bm, hazard=h, trans=A, beta=0.25, enter=0.4, leave=0.3, d_max=D,
                     classes=np.array(CLASSES), features=np.array("mobilenet_v3_small"))
            with self.assertRaises(ValueError):
                FusedDetector.load(q)
            from adswap.detector import Detector
            with self.assertRaises(ValueError):
                Detector.load(p)
