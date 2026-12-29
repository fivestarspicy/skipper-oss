"""the detector: a numpy-only port of methods/best.py (adswap-data repo), no sklearn / no torch.

per second, one 576-d mobilenet_v3_small feature vector in, hide/show out:
  1. 3-class (GAME / STUDIO / AD) linear softmax. the standard scaler is already folded into W and b,
     so this is one 576x3 matmul.
  2. the class posteriors are tempered (** beta, ~0.25: seconds of one scene are strongly
     autocorrelated, so multiplying them in like independent evidence is overconfident).
  3. a causal semi-markov (explicit-duration) forward filter over (class, seconds-in-segment):
     alpha[c, d] = P(in class c, segment is d seconds old | everything seen so far). segment-length
     hazards and the class-switch matrix come from the training games' label runs.
  4. hide when filtered P(AD) >= enter, keep hiding while it stays > leave.
nothing from the future is used, and the state never needs resetting: ages cap at d_max, so the
filter runs for hours (best.py's eval resets per 20-min chunk only because the data is stored that way).

the weights come from tools/export_model.py (model.npz). the math below must stay step-for-step
identical to best.py's Method.step; tools/export_model.py checks that against the real thing.
"""
import logging
from dataclasses import dataclass

import numpy as np

log = logging.getLogger("adswap.detector")

CLASSES = ("GAME", "STUDIO", "AD")
FEATURES = "mobilenet_v3_small"
AD = CLASSES.index("AD")


@dataclass
class Result:
    probs: np.ndarray   # (3,) softmax of this second's frame alone, before any filtering (GAME, STUDIO, AD)
    p_ad: float         # filtered P(AD | past and present)
    hide: bool          # the decision


class Detector:
    def __init__(self, W, b, hazard, trans, beta, enter, leave, d_max, features=FEATURES):
        self.W = np.asarray(W, np.float32)            # (dim, 3), scaler folded in
        self.b = np.asarray(b, np.float32)            # (3,)
        self.h = np.asarray(hazard, np.float64)       # (3, d_max + 1): P(segment ends at age d | alive at d)
        self.A = np.asarray(trans, np.float64)        # (3, 3): where a finished segment hands over to
        self.beta, self.enter, self.leave, self.d_max = float(beta), float(enter), float(leave), int(d_max)
        self.features = str(features)
        _require_finite(W=self.W, b=self.b, hazard=self.h, trans=self.A, beta=self.beta, enter=self.enter, leave=self.leave)
        if self.W.ndim != 2 or self.W.shape[1] != 3 or self.b.shape != (3,):
            raise ValueError(f"expected W (dim, 3) and b (3,), got {self.W.shape} and {self.b.shape}")
        if self.h.shape != (3, self.d_max + 1) or self.A.shape != (3, 3):
            raise ValueError(f"hazard {self.h.shape} / transition {self.A.shape} don't match d_max={self.d_max}")
        if not self.leave < self.enter:
            raise ValueError("leave must be below enter")
        self.dim = self.W.shape[0]
        self.reset()

    @classmethod
    def load(cls, path: str, expect_features: str = FEATURES) -> "Detector":
        z = np.load(path, allow_pickle=False)
        feats = str(z["features"])
        if feats != expect_features:
            raise ValueError(f"model was trained on {feats!r} features, this runtime extracts {expect_features!r}")
        if tuple(str(c) for c in z["classes"]) != CLASSES:
            raise ValueError(f"model classes {list(z['classes'])} != {list(CLASSES)}")
        if "ctx_P" in z.files and cls is Detector:
            raise ValueError("this is a ctx model (tools/export_ctx.py): pass --ctx to live.py / replay_live.py")
        return cls(z["W"], z["b"], z["hazard"], z["trans"], z["beta"], z["enter"], z["leave"], z["d_max"], feats)

    def reset(self):
        """forget everything: all three classes equally likely, a second old. only for a new session."""
        self.alpha = np.zeros((3, self.d_max + 1))
        self.alpha[:, 1] = 1 / 3
        self.first = True
        self.on = False
        self._bad = False  # inside a run of non-finite ticks (so we log once per episode, not per tick)

    def _probs(self, feat) -> np.ndarray:
        """this second's class posteriors from the frame alone (the evidence the filter tempers)."""
        z = np.asarray(feat, np.float32) @ self.W + self.b
        z = z - z.max()
        p = np.exp(z)
        p /= p.sum()
        return p

    def step(self, feat) -> Result:
        """one second of features in, the decision out. a non-finite input (or a non-finite filter state) is
        'no opinion': the current decision is kept, a poisoned filter is reset, and it is logged once per episode,
        so one bad frame can never blind the detector for the rest of the session (live-readiness #6)."""
        f = np.asarray(feat, np.float32)
        if not np.isfinite(f).all():
            self._note_bad("non-finite feature vector, tick ignored")
            return self._no_opinion()
        res = self._step(feat)
        if not np.isfinite(res.p_ad) or not np.isfinite(self.alpha).all():
            self._note_bad("filter state went non-finite, filter reset")
            self.reset()
            self._bad = True
            return self._no_opinion(hide=False)
        self._bad = False
        self._last_probs = res.probs
        return res

    def _note_bad(self, msg):
        if not self._bad:
            log.error("detector: %s (further ones are not logged until a good tick)", msg)
        self._bad = True

    def _no_opinion(self, hide=None) -> Result:
        probs = getattr(self, "_last_probs", None)
        if probs is None:
            probs = np.full(3, 1 / 3)
        p_ad = float(self.alpha[AD].sum())
        if not np.isfinite(p_ad):
            p_ad = 0.0
        return Result(probs, p_ad, self.on if hide is None else hide)

    def _step(self, feat) -> Result:
        p = self._probs(feat)
        e = np.maximum(p, 1e-4) ** self.beta
        a, D = self.alpha, self.d_max
        if not self.first:
            end = a * self.h                                        # mass whose segment ends now
            new = np.zeros_like(a)
            new[:, 2:] = a[:, 1:-1] - end[:, 1:-1]                  # survivors age by one second
            new[:, D] += a[:, D] - end[:, D]                        # (the oldest bucket stays oldest)
            new[:, 1] = end.sum(1) @ self.A                         # ended segments hand over to another class, age 1
            a = new
        self.first = False
        a = a * e[:, None]
        a /= a.sum()
        self.alpha = a
        p_ad = float(a[AD].sum())
        self.on = p_ad >= self.enter if not self.on else p_ad > self.leave
        return Result(p, p_ad, self.on)


def _require_finite(**arrays):
    for name, a in arrays.items():
        if not np.isfinite(np.asarray(a, np.float64)).all():
            raise ValueError(f"model parameter {name} has NaN/inf values: refusing to load a broken model")


FUSED_FEATURES = "mobilenet_v3_small+clip_vitb32_laion2b"


def _logsoftmax(z):
    z = z - z.max()
    return z - np.log(np.exp(z).sum())


class FusedDetector(Detector):
    """port of methods/r3_clipfuse.py: late fusion of a mobilenet head and a clip ViT-B/32 head, same filter as above.
    per second: p = softmax((1 - w) * log p_mobilenet + w * log p_clip), w = fuse_w (0.5), then the tempered filter.
    the feature vector is the two encoders' outputs concatenated, [mobilenet 576 | clip 512 (L2-normalized)] = 1088-d,
    so Ticker / Pipeline need no changes. weights come from tools/export_clipfuse.py (model_clip.npz).
    step-for-step identical to r3_clipfuse.Method.step (pi/tests/test_fused.py checks that)."""

    def __init__(self, Wm, bm, Wc, bc, fuse_w, hazard, trans, beta, enter, leave, d_max, features=FUSED_FEATURES):
        super().__init__(Wm, bm, hazard, trans, beta, enter, leave, d_max, features)
        self.Wc = np.asarray(Wc, np.float32)          # (clip dim, 3), scaler folded in
        self.bc = np.asarray(bc, np.float32)
        self.fuse_w = float(fuse_w)
        _require_finite(Wc=self.Wc, bc=self.bc, fuse_w=self.fuse_w)
        if self.Wc.ndim != 2 or self.Wc.shape[1] != 3 or self.bc.shape != (3,):
            raise ValueError(f"expected clip Wc (dim, 3) and bc (3,), got {self.Wc.shape} and {self.bc.shape}")
        if not 0.0 <= self.fuse_w <= 1.0:
            raise ValueError("fuse_w must be in [0, 1]")
        self.dim_m, self.dim = self.dim, self.dim + self.Wc.shape[0]

    @classmethod
    def load(cls, path: str, expect_features: str = FUSED_FEATURES) -> "FusedDetector":
        z = np.load(path, allow_pickle=False)
        feats = str(z["features"])
        if feats != expect_features:
            raise ValueError(f"model was trained on {feats!r} features, --clip-model runtime extracts {expect_features!r} "
                             f"(pass model_clip.npz from tools/export_clipfuse.py as --detector)")
        if tuple(str(c) for c in z["classes"]) != CLASSES:
            raise ValueError(f"model classes {list(z['classes'])} != {list(CLASSES)}")
        return cls(z["Wm"], z["bm"], z["Wc"], z["bc"], z["fuse_w"], z["hazard"], z["trans"], z["beta"], z["enter"],
                   z["leave"], z["d_max"], feats)

    def _probs(self, feat) -> np.ndarray:
        feat = np.asarray(feat, np.float32)
        if feat.shape != (self.dim,):
            raise ValueError(f"expected a {self.dim}-d [mobilenet | clip] vector, got {feat.shape}")
        w = self.fuse_w
        z = (1 - w) * _logsoftmax(feat[:self.dim_m] @ self.W + self.b) + w * _logsoftmax(feat[self.dim_m:] @ self.Wc + self.bc)
        p = np.exp(z - z.max())
        p /= p.sum()
        return p


class CtxDetector(Detector):
    """port of methods/r5_pi_ctx.py (adswap-data): mobilenet only, no clip. same head + filter as Detector, plus a game-centroid term.
    per second: q = unit((x - mu) @ P), P = 576x24 lda projection ('which broadcast is this', fit on GAME frames of different games).
    a first filter (stage 1) runs on the plain evidence; seconds where its P(AD) < ctx_thr feed a running centroid of q
    (c = exp(-1/tau) * c + q, mass cw likewise). once cw > ctx_min_mass, sim = cos(q, c) shifts the AD log-prob by ctx_w * (ctx_s0 - sim)
    (both signs: unlike this game's own frames pushes toward AD, like them pushes toward GAME), and the second filter on that
    adjusted evidence makes the decision. no per-network bias, no gate, no fast exit (r5_pi_ctx runs with those off).
    the centroid starts empty at reset() and is never otherwise reset, like the filter. weights come from tools/export_ctx.py (model_ctx.npz);
    step-for-step equal to r5_pi_ctx.Method.step (pi/tests/test_ctx.py checks that). cost: one extra 576x24 matmul + a second filter."""

    def __init__(self, W, b, hazard, trans, beta, enter, leave, d_max, mu, P, ctx_w=3.0, ctx_s0=0.4, ctx_tau=600.0,
                 ctx_thr=0.1, ctx_min_mass=5.0, features=FEATURES):
        self.mu = np.asarray(mu, np.float32)           # (dim,) mean of the lda training frames
        self.P = np.asarray(P, np.float32)             # (dim, k)
        self.ctx_w, self.ctx_s0, self.ctx_tau = float(ctx_w), float(ctx_s0), float(ctx_tau)
        self.ctx_thr, self.ctx_min_mass = float(ctx_thr), float(ctx_min_mass)
        _require_finite(mu=self.mu, P=self.P, ctx_w=self.ctx_w, ctx_s0=self.ctx_s0, ctx_tau=self.ctx_tau,
                        ctx_thr=self.ctx_thr, ctx_min_mass=self.ctx_min_mass)
        if self.P.ndim != 2 or self.mu.shape != (self.P.shape[0],):
            raise ValueError(f"expected mu (dim,) and P (dim, k), got {self.mu.shape} and {self.P.shape}")
        if self.ctx_tau <= 0:
            raise ValueError("ctx_tau must be positive")
        super().__init__(W, b, hazard, trans, beta, enter, leave, d_max, features)
        if self.P.shape[0] != self.dim:
            raise ValueError(f"projection is {self.P.shape[0]}-d, head is {self.dim}-d")

    @classmethod
    def load(cls, path: str, expect_features: str = FEATURES) -> "CtxDetector":
        z = np.load(path, allow_pickle=False)
        if "fast_feat" in z.files and cls is CtxDetector:   # model_fast.npz / model_memory.npz: same inputs, so --ctx takes them too
            return (MemoryDetector if "mem_x_mu" in z.files else FastDetector).load(path, expect_features)
        if "ctx_P" not in z.files:
            raise ValueError("not a ctx model (no ctx_P): make one with tools/export_ctx.py, or drop --ctx")
        feats = str(z["features"])
        if feats != expect_features:
            raise ValueError(f"model was trained on {feats!r} features, this runtime extracts {expect_features!r}")
        if tuple(str(c) for c in z["classes"]) != CLASSES:
            raise ValueError(f"model classes {list(z['classes'])} != {list(CLASSES)}")
        return cls(z["W"], z["b"], z["hazard"], z["trans"], z["beta"], z["enter"], z["leave"], z["d_max"], z["ctx_mu"],
                   z["ctx_P"], z["ctx_w"], z["ctx_s0"], z["ctx_tau"], z["ctx_thr"], z["ctx_min_mass"], feats)

    def reset(self):
        super().reset()
        self.alpha1 = self.alpha.copy()      # stage-1 filter (plain evidence), only decides what feeds the centroid
        self.first1 = True
        self.c = None
        self.cw = 0.0

    def _filt(self, a, e, first):
        D = self.d_max
        if not first:
            end = a * self.h
            new = np.zeros_like(a)
            new[:, 2:] = a[:, 1:-1] - end[:, 1:-1]
            new[:, D] += a[:, D] - end[:, D]
            new[:, 1] = end.sum(1) @ self.A
            a = new
        a = a * e[:, None]
        return a / a.sum()

    def _step(self, feat) -> Result:
        feat = np.asarray(feat, np.float32)
        lp = _logsoftmax(feat @ self.W + self.b)
        probs = np.exp(lp)
        self.alpha1 = self._filt(self.alpha1, np.maximum(probs, 1e-4) ** self.beta, self.first1)
        self.first1 = False
        v = (feat - self.mu) @ self.P
        q = v / (np.linalg.norm(v) + 1e-9)
        if self.c is not None and self.cw > self.ctx_min_mass:
            sim = float(q @ self.c / (np.linalg.norm(self.c) + 1e-9))
            lp = lp.copy()
            lp[AD] += self.ctx_w * (self.ctx_s0 - sim)
            lp = _logsoftmax(lp)
        if self.alpha1[AD].sum() < self.ctx_thr:
            k = float(np.exp(-1 / self.ctx_tau))
            self.c = q.astype(np.float64) if self.c is None else k * self.c + q
            self.cw = k * self.cw + 1
        self.alpha = self._filt(self.alpha, np.maximum(np.exp(lp), 1e-4) ** self.beta, self.first)
        self.first = False
        p_ad = float(self.alpha[AD].sum())
        self.on = p_ad >= self.enter if not self.on else p_ad > self.leave
        return Result(probs, p_ad, self.on)


class FastDetector(CtxDetector):
    """two stages: quicker into a break and quicker back to the game than CtxDetector, same mobilenet features, no second encoder.
    1. the ctx head + filter as above, with one change: a second's evidence counts by how NEW the picture is. a new camera shot is a fresh
       opinion (beta up to nov_hi), the tenth second of the same shot is mostly a repeat (beta down to nov_lo). the plain filter counts both the same (.25).
    2. a small gradient-boosted tree model (fast_* arrays, numpy only) reads causal summaries of stage 1 (NAMES below) and gives P(ad).
    p_ad is stage 2's; the cover rule is still enter / leave on it. the service runs it at enter .6 / leave .4 with --exit-delay 0.
    weights come from adswap-data research/speed/sp09_export.py (model_fast.npz). training calls features_now() itself, so the two cannot drift apart."""
    WIN = (1, 2, 3, 5, 8, 15, 30, 60)
    NAMES = ("nov", "nov3", "nov8", "nov30", *(f"ad{w}" for w in WIN), "st1", "st5", "st30", "mx5", "mn5", "sim", "pf", "pb", "since", "on")
    NOV_LO, NOV_HI, NOV_FULL, NOV_TAU = 0.05, 0.70, 0.35, 3.0

    def __init__(self, W, b, hazard, trans, mu, P, trees, beta=0.25, enter=0.5, leave=0.15, d_max=240, features=FEATURES):
        self.trees = trees                             # (feature, threshold, next, value), each (n_trees, n_nodes[, 2]); None while training
        if trees is not None:
            f, t, nx, v = trees
            if f.ndim != 2 or t.shape != f.shape or v.shape != f.shape or nx.shape != f.shape + (2,):
                raise ValueError("tree arrays do not match each other")
            if f.max() >= len(self.NAMES) or nx.min() < 0 or nx.max() >= f.shape[1]:
                raise ValueError("tree arrays point outside the model")
            _require_finite(fast_thr=t, fast_val=v)
            self._root = np.zeros(len(f), np.intp)
            self._row = np.arange(len(f))
        super().__init__(W, b, hazard, trans, beta, enter, leave, d_max, mu, P, features=features)

    @classmethod
    def load(cls, path: str, expect_features: str = FEATURES) -> "FastDetector":
        z = np.load(path, allow_pickle=False)
        if "fast_feat" not in z.files:
            raise ValueError("not a fast model (no fast_feat)")
        if str(z["features"]) != expect_features:
            raise ValueError(f"model was trained on {str(z['features'])!r} features, this runtime extracts {expect_features!r}")
        if tuple(str(c) for c in z["classes"]) != CLASSES or tuple(str(n) for n in z["fast_names"]) != cls.NAMES:
            raise ValueError("model classes or inputs do not match this version of the detector")
        trees = (z["fast_feat"].astype(np.intp), z["fast_thr"], z["fast_next"].astype(np.intp), z["fast_val"])
        return cls(z["W"], z["b"], z["hazard"], z["trans"], z["ctx_mu"], z["ctx_P"], trees, z["beta"], z["enter"], z["leave"], z["d_max"])

    def reset(self):
        super().reset()
        self.alpha_b = self.alpha.copy()               # third filter: the plain .25 evidence, a slower second opinion
        self.shot = None                               # short running mean of unit feature vectors: "this shot"
        self.hist = []                                 # last 60 s of (novelty, ad log-odds, studio log-odds)
        self.since, self.run = 300, 0                  # seconds since / inside stage 1's own idea of a break, capped at 300

    @staticmethod
    def _odds(p):
        return float(np.log((p + 1e-4) / (1 - p + 1e-4)))

    def features_now(self, feat) -> np.ndarray:
        """one second in, stage 2's inputs out (advances the state)."""
        feat = np.asarray(feat, np.float32)
        first = self.first
        self.first = False
        u = feat / (np.linalg.norm(feat) + 1e-9)
        nov = 1.0
        if self.shot is None:
            self.shot = u.astype(np.float64)
        else:
            nov = 1 - float(u @ self.shot) / (float(np.linalg.norm(self.shot)) + 1e-9)
            self.shot = float(np.exp(-1 / self.NOV_TAU)) * self.shot + u
        beta = self.NOV_LO + (self.NOV_HI - self.NOV_LO) * min(max(nov / self.NOV_FULL, 0.0), 1.0)
        lp = _logsoftmax((feat @ self.W + self.b).astype(np.float64))
        self._frame_probs = np.exp(lp)
        self.alpha1 = self._filt(self.alpha1, np.maximum(np.exp(lp), 1e-4) ** beta, first)
        v = (feat - self.mu) @ self.P
        q = v / (np.linalg.norm(v) + 1e-9)
        l2 = lp
        if self.c is not None and self.cw > self.ctx_min_mass:
            l2 = lp.copy()
            l2[AD] += self.ctx_w * (self.ctx_s0 - float(q @ self.c / (np.linalg.norm(self.c) + 1e-9)))
            l2 = _logsoftmax(l2)
        if self.alpha1[AD].sum() < self.ctx_thr:
            k = float(np.exp(-1 / self.ctx_tau))
            self.c = q.astype(np.float64) if self.c is None else k * self.c + q
            self.cw = k * self.cw + 1
        e = np.maximum(np.exp(l2), 1e-4)
        self.alpha = self._filt(self.alpha, e ** beta, first)
        self.alpha_b = self._filt(self.alpha_b, e ** self.beta, first)
        pf, pb = float(self.alpha[AD].sum()), float(self.alpha_b[AD].sum())
        if pf > 0.5:
            self.since, self.run = 0, min(self.run + 1, 300)
        else:
            self.since, self.run = min(self.since + 1, 300), 0
        ad = float(np.clip(lp[2] - np.logaddexp(lp[0], lp[1]), -8, 8))
        self.hist.append((nov, ad, float(np.clip(lp[1] - lp[0], -8, 8))))
        del self.hist[:-60]
        a = np.array(self.hist)
        m = lambda col, w: a[-w:, col].mean()
        return np.array([nov, m(0, 3), m(0, 8), m(0, 30), *(m(1, w) for w in self.WIN), m(2, 1), m(2, 5), m(2, 30), a[-5:, 1].max(), a[-5:, 1].min(),
                         (l2[2] - l2[0]) - (lp[2] - lp[0]), self._odds(pf), self._odds(pb), self.since, self.run], np.float32)

    def score(self, x) -> float:
        """the tree model: walk every tree at once until all have reached a leaf (leaves point at themselves)."""
        f, t, nx, v = self.trees
        at = self._root
        while True:
            fa = f[self._row, at]
            to = nx[self._row, at, (x[fa].astype(np.float64) > t[self._row, at]).astype(np.intp)]
            if (to == at).all():
                return float(1 / (1 + np.exp(-v[self._row, at].sum())))
            at = to

    def _step(self, feat) -> Result:
        p_ad = self.score(self.features_now(feat))
        self.on = p_ad >= self.enter if not self.on else p_ad > self.leave
        return Result(self._frame_probs, p_ad, self.on)


class MemoryDetector(FastDetector):
    """FastDetector plus a second opinion that remembers: three small recurrent networks (GRUs, 64 numbers of state each) read the same
    mobilenet vector and the same stage 2 inputs, one second at a time. p_ad is the average of the trees and the networks, in log-odds.
    the two make different mistakes, so fewer graphics, interviews and studio desks get covered. no extra encoder, numpy only.
    weights come from adswap-data research/wrongcovers/wc06_train.py (model_memory.npz)."""
    GRU = ("x_mu", "x_sd", "z_mu", "z_sd", "p_weight", "p_bias", "g_weight_ih_l0", "g_weight_hh_l0", "g_bias_ih_l0", "g_bias_hh_l0",
           "o_weight", "o_bias")

    def __init__(self, *args, gru, **kw):
        self.gru = {k: np.asarray(gru[k], np.float32) for k in self.GRU}   # each (networks, ...), torch's layout
        _require_finite(**self.gru)
        n, h = self.gru["g_weight_hh_l0"].shape[0], self.gru["g_weight_hh_l0"].shape[2]
        pr, nz = self.gru["p_weight"].shape[1], len(self.NAMES)
        want = {"x_mu": (n, 576), "x_sd": (n, 576), "z_mu": (n, nz), "z_sd": (n, nz), "p_weight": (n, pr, 576), "p_bias": (n, pr),
                "g_weight_ih_l0": (n, 3 * h, pr + nz), "g_weight_hh_l0": (n, 3 * h, h), "g_bias_ih_l0": (n, 3 * h), "g_bias_hh_l0": (n, 3 * h),
                "o_weight": (n, 3, h + pr + nz), "o_bias": (n, 3)}
        bad = {k: self.gru[k].shape for k, w in want.items() if self.gru[k].shape != w}
        if bad:
            raise ValueError(f"recurrent arrays do not match each other: {bad}")
        self.n_h = (n, h)
        super().__init__(*args, **kw)

    @classmethod
    def load(cls, path: str, expect_features: str = FEATURES) -> "MemoryDetector":
        z = np.load(path, allow_pickle=False)
        if any("mem_" + k not in z.files for k in cls.GRU):
            raise ValueError("not a memory model (no mem_ arrays)")
        f = FastDetector.load(path, expect_features)   # checks everything the two share
        return cls(f.W, f.b, f.h, f.A, f.mu, f.P, f.trees, f.beta, f.enter, f.leave, f.d_max, gru={k: z["mem_" + k] for k in cls.GRU})

    def reset(self):
        super().reset()
        self.mem = np.zeros(self.n_h, np.float32)

    def remember(self, feat, x) -> float:
        """one second through the recurrent networks -> their average P(ad)."""
        g, h = self.gru, self.n_h[1]
        m = lambda w, v: np.einsum("nij,nj->ni", w, v)   # noqa: E731
        a = np.tanh(m(g["p_weight"], (np.asarray(feat, np.float32) - g["x_mu"]) / g["x_sd"]) + g["p_bias"])
        a = np.concatenate([a, (x - g["z_mu"]) / g["z_sd"]], 1)
        i = m(g["g_weight_ih_l0"], a) + g["g_bias_ih_l0"]
        s = m(g["g_weight_hh_l0"], self.mem) + g["g_bias_hh_l0"]
        reset, keep = (1 / (1 + np.exp(-(i[:, c * h:(c + 1) * h] + s[:, c * h:(c + 1) * h]))) for c in (0, 1))
        self.mem = (1 - keep) * np.tanh(i[:, 2 * h:] + reset * s[:, 2 * h:]) + keep * self.mem
        out = m(g["o_weight"], np.concatenate([self.mem, a], 1)) + g["o_bias"]
        out = np.exp(out - out.max(1, keepdims=True))
        return float((out[:, AD] / out.sum(1)).mean())

    def score_now(self, feat) -> float:
        x = self.features_now(feat)
        z = [float(np.log(p / (1 - p))) for p in (min(max(p, 1e-4), 1 - 1e-4) for p in (self.score(x), self.remember(feat, x)))]
        return 1 / (1 + float(np.exp(-sum(z) / 2)))

    def _step(self, feat) -> Result:
        p_ad = self.score_now(feat)
        self.on = p_ad >= self.enter if not self.on else p_ad > self.leave
        return Result(self._frame_probs, p_ad, self.on)
