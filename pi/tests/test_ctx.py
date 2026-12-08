"""CtxDetector (numpy) must reproduce methods/r5_pi_ctx.py Method.step (adswap-data repo) step for step.
needs scikit-learn + scipy and a checkout of adswap-data (env ADSWAP_DATA, default ../adswap-data next to this repo); the parity tests
are skipped without them. the research method is built from hand-made fixtures (heads, duration model, projection), no fit, no data files.
the real-features test additionally needs data/<game>.npz there."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap.detector import CLASSES, FEATURES, CtxDetector, Detector

DATA = Path(os.environ.get("ADSWAP_DATA", Path(__file__).resolve().parents[3] / "adswap-data"))
DIM, K, D = 576, 24, 240


def load_method():
    path = DATA / "methods" / "r5_pi_ctx.py"
    if not path.exists():
        raise unittest.SkipTest(f"no adswap-data checkout at {DATA} (set ADSWAP_DATA)")
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("r5_pi_ctx_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except ImportError as e:
        raise unittest.SkipTest(f"cannot import r5_pi_ctx: {e}")
    finally:
        sys.path.remove(str(path.parent))
    return mod



def fixtures(rng):
    W = rng.normal(0, 0.15, (DIM, 3)).astype(np.float32)
    b = rng.normal(0, 0.3, 3).astype(np.float32)
    mean_len = np.array([600.0, 60.0, 120.0])
    h = np.tile((1 / mean_len)[:, None], (1, D + 1)) * rng.uniform(0.8, 1.2, (3, D + 1))
    h[:, 0], h[:, D] = 0.0, 0.5
    A = np.array([[0, .5, .5], [.5, 0, .5], [.9, .1, 0]])
    mu = rng.normal(0, 0.3, DIM).astype(np.float32)
    P = rng.normal(0, 0.2, (DIM, K)).astype(np.float32)
    return W, b, h, A, mu, P


def build(mod, rng, **knobs):
    """the research Method with hand-set state + a CtxDetector with the same numbers. knobs: CW / CS0 / CTAU / CTHR / ENTER / LEAVE overrides on both."""
    W, b, h, A, mu, P = fixtures(rng)
    m = mod.Method(**knobs)
    m.heads, m.h, m.A, m.cal, m.proj = {"mobilenet": (W, b)}, h, A, {}, {"mn_lda": (mu, P)}
    B = mod.r5_gate.B
    det = CtxDetector(W, b, h, A, B.BETA, m.ENTER, m.LEAVE, B.D, mu, P, m.CW, m.CS0, m.CTAU, m.CTHR, 5.0)
    return m, det


def replay(m, det, feats):
    m.reset({})
    det.reset()
    hides, pads = [], []
    for x in feats:
        want = m.step({"mobilenet": x})
        got = det.step(x)
        assert want == got.hide, f"decisions differ at step {len(hides)}: method {want}, detector {got.hide}"
        np.testing.assert_allclose(det.alpha, m.alpha, rtol=0, atol=1e-5)
        np.testing.assert_allclose(det.alpha1, m.alpha1, rtol=0, atol=1e-5)
        assert abs(got.p_ad - float(m.alpha[2].sum())) < 1e-5
        hides.append(want)
        pads.append(got.p_ad)
    return np.array(hides), np.array(pads)


def broadcast(rng, n_games=2, seconds=1800):
    """game frames cluster around a per-broadcast centre; ads around other centres. returns features and the class sequence."""
    game_c = rng.normal(0, 1, (n_games, DIM))
    ad_c = rng.normal(0, 1, (3, DIM))
    studio_c = rng.normal(0, 1, DIM)
    seq, t = [], 0
    while t < seconds:
        for kind, n in (("g", rng.integers(150, 400)), ("a", rng.integers(40, 120)), ("g", rng.integers(100, 300)), ("s", 25)):
            seq += [kind] * int(n)
            t += int(n)
    seq = seq[:seconds]
    centre = {"g": game_c[0], "s": studio_c}
    x = np.stack([(centre.get(k) if k != "a" else ad_c[rng.integers(3)]) + rng.normal(0, 0.6, DIM) for k in seq])
    return x.astype(np.float32), seq


class CtxEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_method()
        assert cls.mod.r5_gate.B.D == D, "test assumes the default D=240 (unset the D env var)"

    def test_synthetic_broadcast_identical_and_the_filter_flips(self):
        rng = np.random.default_rng(0)
        m, det = build(self.mod, rng)
        x, _ = broadcast(rng)
        hides, _ = replay(m, det, x)
        self.assertTrue(hides.any() and not hides.all(), "test sequence should make the filter flip")
        self.assertGreater(det.cw, 5)     # the centroid was active

    def test_centroid_term_actually_matters(self):
        """same fixtures with the term off (CW=0) give different filter output, so the parity test above is not vacuous."""
        rng = np.random.default_rng(0)
        m, det = build(self.mod, rng)
        x, _ = broadcast(rng)
        _, pad = replay(m, det, x)
        rng = np.random.default_rng(0)
        m0, det0 = build(self.mod, rng, CW=0.0)
        _, pad0 = replay(m0, det0, x)
        self.assertGreater(float(np.abs(pad - pad0).max()), 0.05)

    def test_knobs_are_respected(self):
        for knobs in (dict(CW=6.0, CS0=0.7), dict(CTAU=120.0, CTHR=0.3), dict(ENTER=0.5, LEAVE=0.4, CS0=0.2)):
            rng = np.random.default_rng(5)
            m, det = build(self.mod, rng, **knobs)
            x, _ = broadcast(rng, seconds=900)
            replay(m, det, x)

    def test_random_noise_features_identical(self):
        rng = np.random.default_rng(1)
        m, det = build(self.mod, rng)
        replay(m, det, rng.normal(0, 1, (1500, DIM)).astype(np.float32))

    def test_reset_midway_is_identical_and_forgets_the_centroid(self):
        rng = np.random.default_rng(2)
        m, det = build(self.mod, rng)
        x, _ = broadcast(rng, seconds=600)
        replay(m, det, x)
        self.assertIsNotNone(det.c)
        det.reset()
        self.assertIsNone(det.c)
        self.assertEqual(det.cw, 0.0)
        replay(m, det, x[:200])

    def test_real_features_identical_decisions(self):
        files = sorted((DATA / "data").glob("*.npz")) if (DATA / "data").is_dir() else []
        if not files:
            self.skipTest("no data/*.npz in the adswap-data checkout")
        feats = np.load(files[0], allow_pickle=False)["mobilenet"][:3000].astype(np.float32)
        rng = np.random.default_rng(3)
        m, det = build(self.mod, rng)
        sd = feats.std(0) + 1e-6
        W = (rng.normal(0, 1, (DIM, 3)) / sd[:, None] / np.sqrt(DIM) * 3).astype(np.float32)
        b = (-(feats.mean(0) / sd) @ (W * sd[:, None])).astype(np.float32)
        m.heads = {"mobilenet": (W, b)}
        det.W, det.b = W, b
        m.proj = {"mn_lda": (feats.mean(0), (rng.normal(0, 1, (DIM, K)) / sd[:, None]).astype(np.float32))}
        det.mu, det.P = m.proj["mn_lda"]
        hides, _ = replay(m, det, feats)
        self.assertTrue(hides.any(), "random heads on real features should hide something")


class CtxDetectorBasicsTests(unittest.TestCase):
    def make(self):
        W, b, h, A, mu, P = fixtures(np.random.default_rng(0))
        return CtxDetector(W, b, h, A, 0.25, 0.8, 0.6, D, mu, P), (W, b, h, A, mu, P)

    def save(self, d, W, b, h, A, mu, P, ctx=True):
        p = os.path.join(d, "m.npz")
        extra = dict(ctx_mu=mu, ctx_P=P, ctx_w=3.0, ctx_s0=0.4, ctx_tau=600.0, ctx_thr=0.1, ctx_min_mass=5.0) if ctx else {}
        np.savez(p, W=W, b=b, hazard=h, trans=A, beta=0.25, enter=0.8, leave=0.6, d_max=D, classes=np.array(CLASSES),
                 features=np.array(FEATURES), **extra)
        return p

    def test_load_roundtrip_and_the_two_loaders_refuse_each_others_files(self):
        det, parts = self.make()
        with tempfile.TemporaryDirectory() as d:
            p = self.save(d, *parts)
            got = CtxDetector.load(p)
            xs = np.random.default_rng(1).normal(0, 1, (30, DIM)).astype(np.float32)
            for x in xs:
                self.assertEqual(got.step(x).p_ad, det.step(x).p_ad)
            with self.assertRaises(ValueError):
                Detector.load(p)
            with tempfile.TemporaryDirectory() as d2:
                plain = self.save(d2, *parts, ctx=False)
                with self.assertRaises(ValueError):
                    CtxDetector.load(plain)
                Detector.load(plain)    # the plain loader still takes plain files

    def test_weight_zero_is_the_plain_detector(self):
        """with the centroid term off the ctx detector's filter is the plain Detector's, and the plain one has no ctx state."""
        det, (W, b, h, A, mu, P) = self.make()
        det0 = CtxDetector(W, b, h, A, 0.25, 0.8, 0.6, D, mu, P, ctx_w=0.0)
        plain = Detector(W, b, h, A, 0.25, 0.8, 0.6, D)
        for x in np.random.default_rng(2).normal(0, 1, (300, DIM)).astype(np.float32):
            self.assertAlmostEqual(det0.step(x).p_ad, plain.step(x).p_ad, places=5)
        self.assertFalse(hasattr(plain, "c"))

    def test_bad_shapes(self):
        det, (W, b, h, A, mu, P) = self.make()
        with self.assertRaises(ValueError):
            CtxDetector(W, b, h, A, 0.25, 0.8, 0.6, D, mu[:10], P)
        with self.assertRaises(ValueError):
            CtxDetector(W[:100], b, h, A, 0.25, 0.8, 0.6, D, mu, P)


class FlagTests(unittest.TestCase):
    """--ctx picks CtxDetector in live.load_detector and replay_live.build_detector; no flag keeps the plain one; ctx + clip is refused."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
        self.tmp = tempfile.TemporaryDirectory()
        W, b, h, A, mu, P = fixtures(np.random.default_rng(0))
        self.ctx = os.path.join(self.tmp.name, "ctx.npz")
        self.plain = os.path.join(self.tmp.name, "plain.npz")
        common = dict(W=W, b=b, hazard=h, trans=A, beta=0.25, enter=0.8, leave=0.6, d_max=D, classes=np.array(CLASSES),
                      features=np.array(FEATURES))
        np.savez(self.ctx, ctx_mu=mu, ctx_P=P, ctx_w=3.0, ctx_s0=0.4, ctx_tau=600.0, ctx_thr=0.1, ctx_min_mass=5.0, **common)
        np.savez(self.plain, **common)

    def tearDown(self):
        self.tmp.cleanup()
        sys.path.pop(0)

    def test_live_load_detector(self):
        from adswap.live import load_detector
        self.assertIs(type(load_detector(self.ctx, ctx=True)), CtxDetector)
        self.assertIs(type(load_detector(self.plain)), Detector)
        with self.assertRaises(ValueError):
            load_detector(self.ctx)

    def test_replay_build_detector_and_overrides(self):
        import argparse
        import replay_live
        a = argparse.Namespace(detector=self.ctx, clip_model=None, ctx=True, enter=0.7, leave=0.5)
        det = replay_live.build_detector(a)
        self.assertIs(type(det), CtxDetector)
        self.assertEqual((det.enter, det.leave), (0.7, 0.5))
        with self.assertRaises(SystemExit):
            replay_live.build_detector(argparse.Namespace(detector=self.ctx, clip_model="x.onnx", ctx=True, enter=None, leave=None))
