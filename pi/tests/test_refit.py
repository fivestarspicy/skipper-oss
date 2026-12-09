"""tools/refit.py on synthetic data: the gate rule, tap loading (labels, weights, undo, window), the weight cap, scoring
a detector over games, and (with scikit-learn) the weighted head. no data repo needed."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap import labelcap
from adswap.live import Tick
from adswap.state import GAME
from tests.test_detector import AD, DIM, GAME as G, STUDIO as S, frame, make_detector

TOOLS = Path(__file__).resolve().parents[2] / "tools"
spec = importlib.util.spec_from_file_location("refit", TOOLS / "refit.py")
refit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refit)

try:
    import sklearn  # noqa: F401
    HAVE_SK = True
except ImportError:
    HAVE_SK = False


def scores(ad_hidden, ad_sec, game_hidden, game_sec):
    return {"ad_hidden_tol": ad_hidden, "ad_sec_tol": ad_sec, "game_hidden_tol": game_hidden, "game_sec_tol": game_sec}


class GateTests(unittest.TestCase):
    def test_equal_passes(self):
        ok, why = refit.gate(scores(950, 1000, 100, 10000), scores(950, 1000, 100, 10000))
        self.assertTrue(ok, why)

    def test_more_game_covered_fails(self):
        ok, why = refit.gate(scores(950, 1000, 100, 10000), scores(990, 1000, 110, 10000))   # +0.1 pt game
        self.assertFalse(ok)
        self.assertIn("game covered went UP", why[0])

    def test_fewer_ads_covered_fails(self):
        ok, why = refit.gate(scores(950, 1000, 100, 10000), scores(940, 1000, 90, 10000))     # -1 pt ads
        self.assertFalse(ok)
        self.assertIn("ad covered went DOWN", why[1])

    def test_inside_the_slack_passes_and_better_passes(self):
        self.assertTrue(refit.gate(scores(950, 1000, 100, 10000), scores(949, 1000, 104, 10000))[0])   # -.1 / +.04 pt
        self.assertTrue(refit.gate(scores(950, 1000, 100, 10000), scores(970, 1000, 80, 10000))[0])

    def test_slack_is_settable(self):
        self.assertFalse(refit.gate(scores(950, 1000, 100, 10000), scores(950, 1000, 101, 10000), game_slack_pt=0)[0])

    def test_no_seconds_to_judge_fails(self):
        self.assertFalse(refit.gate(scores(0, 0, 0, 0), scores(0, 0, 0, 0))[0])


class Game:
    def __init__(self, gid, classes, chunk=600):
        self.id = gid
        self.label = np.array([("GAME", "STUDIO", "AD")[c] for c in classes])
        self.video = np.array([f"c{i // chunk}" for i in range(len(classes))])
        self.t = np.array([i % chunk for i in range(len(classes))], np.float32)
        self.feats = {"mobilenet": np.stack([frame(c) for c in classes])}

    def chunks(self):
        for v in sorted(set(self.video)):
            idx = np.where(self.video == v)[0]
            yield v, idx[np.argsort(self.t[idx])]


def toy_score(game, hidden):
    ad, gm = game.label == "AD", game.label == "GAME"
    r = {}
    for k in ("tol", "strict"):
        r.update({f"ad_sec_{k}": int(ad.sum()), f"ad_hidden_{k}": int((hidden & ad).sum()),
                  f"game_sec_{k}": int(gm.sum()), f"game_hidden_{k}": int((hidden & gm).sum())})
    return r


class ScoreTests(unittest.TestCase):
    def test_a_head_that_covers_game_is_rejected(self):
        games = [Game("a", [G] * 300 + [AD] * 120 + [G] * 300), Game("b", [G] * 200 + [AD] * 90 + [S] * 30 + [G] * 400)]
        old = refit.score(make_detector(), games, toy_score)
        self.assertGreater(old["ad_hidden_tol"], 0.8 * old["ad_sec_tol"])
        self.assertEqual(set(old["per_game"]), {"a", "b"})
        bad = make_detector()
        bad.b = np.array([0, 0, 3.0], np.float32)   # every frame leans AD
        new = refit.score(bad, games, toy_score)
        self.assertGreater(new["game_hidden_tol"], old["game_hidden_tol"])
        self.assertFalse(refit.gate(old, new)[0])
        self.assertTrue(refit.gate(old, refit.score(make_detector(), games, toy_score))[0])
        print_ = refit.table([("OLD", old), ("NEW", new)])
        self.assertIn("game seconds covered", print_)

    def test_play_resets_per_chunk(self):
        det = make_detector()
        resets = []
        real = det.reset
        det.reset = lambda: resets.append(1) or real()
        refit.play(det, Game("a", [G] * 1500, chunk=600))
        self.assertEqual(len(resets), 3)


def write_taps(d, taps, window_s=5.0):
    """taps: [(ts, kind, src, class shown in the window)] -> shards via the pi's own LabelCapture."""
    state = Path(d)
    clock = {"t": 0.0}
    cap = labelcap.LabelCapture(state, window_s=window_s, grace_s=0, wall=lambda: clock["t"], threaded=False)
    for ts, kind, src, c in taps:
        for k in range(10):
            clock["t"] = ts - 9 + k
            probs = np.array([.1, .1, .1])
            probs[c] = .8
            cap.on_tick(Tick(clock["t"], probs, .5, False, GAME, False, frame(c)))
        with open(state / "marks.jsonl", "a") as f:
            f.write(json.dumps({"ts": ts, "kind": kind, "src": src}) + "\n")
        cap.poll()
    return state / labelcap.FEATURE_DIR


class TapTests(unittest.TestCase):
    def test_labels_weights_and_window(self):
        with tempfile.TemporaryDirectory() as d:
            out = write_taps(d, [(1000.0, "ad", "remote", AD), (2000.0, "not_ad", "remote", S),
                                 (3000.0, "not_ad", "remote-confirm", G)])
            t = refit.load_taps([out])
            self.assertEqual(t.n_taps, 3)
            self.assertEqual(len(t), 18)      # 6 ticks each: ts - 5 .. ts
            by = {ts: (set(t.y[t.ts == ts].tolist()), set(t.w[t.ts == ts].tolist())) for ts in (1000.0, 2000.0, 3000.0)}
            self.assertEqual(by[1000.0], ({AD}, {refit.TAP_W}))
            self.assertEqual(by[2000.0], ({S}, {refit.TAP_W}))       # not_ad -> the old head's pick of GAME / STUDIO
            self.assertEqual(by[3000.0], ({G}, {refit.CONFIRM_W}))
            self.assertEqual(len(refit.load_taps([out], window_s=2)), 9)
            self.assertIn("1 confirmations", t.summary())

    def test_undo_from_the_pi_note_or_marks_and_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            out = write_taps(d, [(1000.0, "ad", "remote", AD), (2000.0, "ad", "remote", AD), (3000.0, "ad", "remote", AD)])
            (out / labelcap.UNDO_FILE).write_text(json.dumps({"undo_ts": 1000.0}) + "\n")
            marks = Path(d) / "marks.jsonl"
            with open(marks, "a") as f:
                f.write(json.dumps({"ts": 3010.0, "kind": "undo", "undo_ts": 3000.0}) + "\n")
            t = refit.load_taps([out, out], marks=marks)      # the same folder twice: read once
            self.assertEqual(sorted(set(t.ts.tolist())), [2000.0])
            self.assertEqual(t.dropped, 2)

    def test_non_finite_rows_and_no_taps(self):
        with tempfile.TemporaryDirectory() as d:
            out = write_taps(d, [(1000.0, "ad", "remote", AD)])
            [s] = list(out.glob("*.npz"))
            z = dict(np.load(s))
            z["X"][0, 0] = np.nan
            np.savez(s, **z)
            self.assertEqual(len(refit.load_taps([out])), 5)
            empty = refit.load_taps([Path(d) / "nothing"])
            self.assertEqual((len(empty), empty.n_taps), (0, 0))

    def test_cap_scales_all_tap_weights_together(self):
        w = np.array([2.0, 2.0, 0.5])
        np.testing.assert_allclose(refit.capped(w, 1000.0, 0.05), w)
        c = refit.capped(w, 40.0, 0.05)   # limit 2.0 of a total 4.5
        self.assertAlmostEqual(c.sum(), 2.0)
        np.testing.assert_allclose(c / c[0], w / w[0])


@unittest.skipUnless(HAVE_SK, "needs scikit-learn")
class HeadTests(unittest.TestCase):
    def data(self, n=600, seed=0):
        rng = np.random.default_rng(seed)
        y = rng.integers(0, 3, n)
        X = np.stack([frame(c) for c in y]) * 2 + rng.normal(0, 1, (n, DIM))
        return X.astype(np.float32), y

    def test_no_taps_is_the_balanced_recipe(self):
        from sklearn.linear_model import LogisticRegression
        from sklearn.preprocessing import StandardScaler
        X, y = self.data()
        W, b = refit.fit_head(X, y, None)
        sc = StandardScaler().fit(X)
        clf = LogisticRegression(C=0.5, max_iter=500, class_weight="balanced").fit(sc.transform(X), y)
        W2 = (clf.coef_ / sc.scale_).T
        np.testing.assert_allclose(W, W2, atol=1e-3)

    def test_taps_move_the_head_toward_their_label(self):
        X, y = self.data()
        odd = np.zeros(DIM, np.float32)
        odd[4] = 3.0                                        # a look the training data calls nothing in particular
        taps = refit.Taps(np.tile(odd, (30, 1)), np.full(30, AD), np.full(30, refit.TAP_W), np.full(30, 1.0),
                          np.full(30, "remote"), 6, 0)
        before = refit.fit_head(X, y, None)
        after = refit.fit_head(X, y, taps, cap=1.0)
        p = lambda h: (odd @ h[0] + h[1])                    # noqa: E731
        self.assertGreater(p(after)[AD] - p(after).max(), p(before)[AD] - p(before).max())


if __name__ == "__main__":
    unittest.main()
