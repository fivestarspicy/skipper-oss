"""refit the pi's ctx detector (r5_pi_ctx, model_ctx_*.npz) with the phone remote's train-mode taps, gate it on held-out
games, and write a CANDIDATE. never deploys anything.

usage: <venv-ml>/bin/python tools/refit.py --data <adswap-data checkout> --taps <label_features dir> [--taps ...]
           [--marks <copy of marks.jsonl>] [--out model/refit] [--current model/model_ctx_all.npz]
needs: numpy, scikit-learn, scipy (a desktop training venv). zero --taps is allowed: a sanity run of the plain recipe.

what is refit. tools/export_ctx.py runs r5_pi_ctx.Method.fit on the data repo: a 3-class logistic head on every 3rd
labeled second (C .5, balanced classes, scaler folded in), the segment hazards + switch matrix from the label runs,
and the 576x24 lda projection of the centroid term. a tap labels a few seconds of CONTENT, not a segment: it says
nothing about how long breaks last or which game a frame came from, so only the head is refit; hazards, switch
matrix, lda projection and every threshold stay exactly what export_ctx.py makes from the same games.

taps -> rows. each shard (pi/adswap/labelcap.py) is one tap: the vectors of the --window-s seconds before it (<= the
window it was saved with). "ad" -> AD. "not_ad" -> GAME or STUDIO, whichever the old head scored higher on that
second (stored in the shard): the remote has no studio button, and the head is 3-class. undone taps are dropped
(undo.jsonl next to the shards, plus the undo lines of --marks if given), duplicates (same tap ts) are read once,
rows with a non-finite value are dropped.

weights (documented choice; --tap-weight / --confirm-weight / --tap-cap override). one training row of the data repo
has weight 1 (times its balanced class weight, as in r4_core._head). a tapped second from a CORRECTION
(src "remote": the person disagreed with the detector) gets TAP_W = 2: these are the live mistakes the refit is for,
from the real tv rather than recorded games, but they are noisier than the 1-s hand labels (the window can straddle a
break edge, the person reacts late). a CONFIRMATION (src "remote-confirm": agreed with the detector) gets 0.5: the
model already gets those right, they only keep a correction-only set from dragging the head. the taps' total weight
is capped at TAP_CAP = 5% of the data repo's total: ~170k training rows, so ~40 corrections (200 rows, weight 400)
move the head by a nudge, and no long tapping session can outvote 49 hand-labeled games; over the cap all tap weights
are scaled down together.

the gate (refuses to call a candidate accepted unless it holds). an honest comparison needs games neither model saw,
so both gate models are fit WITHOUT the --holdout games (default: the data repo's LOCKBOX, the harness's held-out
games; add more with --holdout): OLD = the plain recipe (= what export_ctx.py --exclude-lockbox makes), NEW = the
same + the taps. each holdout game is played through the pi's own numpy CtxDetector, reset per 20-min chunk as the
harness does, and scored with the harness's own score_game (tolerant metrics: seconds within 5 s of a label change
are not counted). accepted iff
    game seconds covered (NEW) <= OLD + --game-slack-pt (default 0.05 percentage points of the game seconds)  AND
    ad seconds covered   (NEW) >= OLD - --ad-slack-pt   (default 0.10 points of the ad seconds)
why: covering real play is the worse error (README policy), so game-covered may not get worse beyond noise and its
slack is half the ad slack. the taps exist to fix mistakes on the live tv that the holdout games may not even contain,
so the gate cannot demand a holdout gain; it demands no regression on games we know. the slacks are below the labels'
own 10-s granularity (0.05 pt of ~6 h of game is ~10 s). with zero taps NEW == OLD up to the solver's rounding, so the
plain recipe always passes.

then, if accepted, the CANDIDATE is fit on ALL games (+ taps), as model_ctx_all.npz was, written as
<out>/model_ctx_refit-<stamp>.npz (same format live.py --ctx loads; export_ctx.py's port check runs on it) plus a
.json report. rejected: exit 2, only the report (-REJECTED.json), unless --write-rejected. deploying is by hand:
see pi/README ("retraining from the remote's taps").
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from adswap.detector import AD, CLASSES, CtxDetector  # noqa: E402

GAME, STUDIO = CLASSES.index("GAME"), CLASSES.index("STUDIO")
TAP_W, CONFIRM_W, TAP_CAP = 2.0, 0.5, 0.05
GAME_SLACK_PT, AD_SLACK_PT = 0.05, 0.10
UNDO_FILE = "undo.jsonl"


# ---------- taps ----------

class Taps:
    """rows from the shards: X (n, dim) float32, y (n,) class index, w (n,) weight before the cap, plus per-row tap ts / src."""

    def __init__(self, X, y, w, ts, src, n_taps, dropped):
        self.X, self.y, self.w, self.ts, self.src = X, y, w, ts, src
        self.n_taps, self.dropped = n_taps, dropped

    def __len__(self):
        return len(self.y)

    def summary(self):
        if not len(self):
            return f"0 taps ({self.dropped} dropped)"
        c = {CLASSES[k]: int((self.y == k).sum()) for k in range(3)}
        corr = len(set(self.ts[self.src != "remote-confirm"].tolist()))
        return (f"{self.n_taps} taps ({corr} corrections, {self.n_taps - corr} confirmations; {self.dropped} dropped), "
                f"{len(self)} seconds: {c}")


def undone_ts(tap_dirs=(), marks=None):
    """every tap ts that was taken back: undo.jsonl in the shard folders + the undo lines of a marks.jsonl copy."""
    out = set()
    files = [Path(d) / UNDO_FILE for d in tap_dirs] + ([Path(marks)] if marks else [])
    for f in files:
        if not f.exists():
            continue
        for line in f.read_text().splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict) and isinstance(m.get("undo_ts"), (int, float)) and m.get("kind", "undo") == "undo":
                out.add(float(m["undo_ts"]))
    return out


def shard_files(tap_dirs):
    files = []
    for d in tap_dirs:
        d = Path(d)
        if not d.exists():
            print(f"  no such tap folder / shard: {d}")
            continue
        files += sorted(d.rglob("*.npz")) if d.is_dir() else [d]
    return list(dict.fromkeys(f.resolve() for f in files))   # a folder given twice is read once


def load_taps(tap_dirs, marks=None, window_s=None, dim=None, tap_w=TAP_W, confirm_w=CONFIRM_W):
    gone = undone_ts([d for d in tap_dirs if Path(d).is_dir()], marks)
    X, y, w, ts, src = [], [], [], [], []
    seen, dropped, n = set(), 0, 0
    for f in shard_files(tap_dirs):
        try:
            z = np.load(f, allow_pickle=False)
            mts, kind = float(z["mark_ts"]), str(z["kind"])
            s = str(z["src"]) if "src" in z.files else "remote"
            Xi, lag, probs = np.asarray(z["X"], np.float32), np.asarray(z["lag"], np.float64), np.asarray(z["probs"])
        except Exception as e:
            print(f"  skipping {f.name}: {type(e).__name__}: {e}")
            dropped += 1
            continue
        if mts in gone or mts in seen or kind not in ("ad", "not_ad"):
            dropped += mts in gone
            continue
        seen.add(mts)
        keep = np.isfinite(Xi).all(1) & np.isfinite(lag) & (lag >= 0)
        if window_s is not None:
            keep &= lag <= window_s
        if dim is not None and Xi.shape[1] != dim:
            print(f"  skipping {f.name}: {Xi.shape[1]}-d vectors, the head is {dim}-d")
            dropped += 1
            continue
        if not keep.any():
            dropped += 1
            continue
        Xi, probs = Xi[keep], probs[keep]
        if kind == "ad":
            yi = np.full(len(Xi), AD)
        else:
            yi = np.where(probs[:, STUDIO] > probs[:, GAME], STUDIO, GAME)
        X.append(Xi)
        y.append(yi)
        w.append(np.full(len(Xi), confirm_w if s == "remote-confirm" else tap_w))
        ts.append(np.full(len(Xi), mts))
        src.append(np.full(len(Xi), s))
        n += 1
    if not X:
        return Taps(np.zeros((0, dim or 0), np.float32), np.zeros(0, int), np.zeros(0), np.zeros(0), np.zeros(0, str), 0, dropped)
    return Taps(np.concatenate(X), np.concatenate(y).astype(int), np.concatenate(w), np.concatenate(ts),
                np.concatenate(src), n, dropped)


def capped(w_taps, base_total, cap=TAP_CAP):
    """scale the tap weights down together so they sum to at most cap * base_total."""
    tot = float(np.sum(w_taps))
    lim = cap * base_total
    return w_taps * (lim / tot) if tot > lim > 0 else w_taps


# ---------- the head ----------

def base_rows(games, stride):
    """r4_core._head's rows: labeled GAME / STUDIO / AD seconds, every stride-th."""
    X, y = [], []
    for g in games:
        keep = np.isin(g.label, CLASSES) & (np.arange(len(g.label)) % stride == 0)
        X.append(g.feats["mobilenet"][keep])
        y.append(np.array([CLASSES.index(c) for c in g.label[keep]]))
    return np.concatenate(X), np.concatenate(y)


def fit_head(Xb, yb, taps=None, C=0.5, cap=TAP_CAP):
    """r4_core._head with tap rows added: StandardScaler + LogisticRegression(C, balanced) folded into (W 576x3, b).
    balanced class weights come from the base rows only (taps must not re-balance the classes), taps get their own
    capped weights on top. with no taps this is r4_core._head's fit (class_weight='balanced' is exactly these weights)."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler
    cw = len(yb) / (3 * np.bincount(yb, minlength=3).astype(float))
    wb = cw[yb]
    X, y, sw = Xb, yb, wb
    if taps is not None and len(taps):
        wt = capped(taps.w, wb.sum(), cap) * cw[taps.y]
        X, y, sw = np.concatenate([Xb, taps.X]), np.concatenate([yb, taps.y]), np.concatenate([wb, wt])
    sc = StandardScaler().fit(Xb)   # the scaler stays the data repo's (a handful of tap rows should not move it)
    clf = LogisticRegression(C=C, max_iter=500).fit(sc.transform(X), y, sample_weight=sw)
    o = [list(clf.classes_).index(k) for k in range(3)]
    W = (clf.coef_[o] / sc.scale_).T
    return W.astype(np.float32), (clf.intercept_[o] - (clf.coef_[o] / sc.scale_) @ sc.mean_).astype(np.float32)


def detector_from(m, B, head=None, cthr=None):
    """the pi's CtxDetector built straight from a fitted r5_pi_ctx Method (what export_ctx.save_npz would write)."""
    W, b = head if head is not None else m.heads["mobilenet"]
    mu, P = m.proj["mn_lda"]
    from export_ctx import MIN_MASS
    return CtxDetector(W, b, m.h, m.A, B.BETA, m.ENTER, m.LEAVE, B.D, mu, P, m.CW, m.CS0, m.CTAU, m.CTHR, MIN_MASS)


# ---------- scoring + gate ----------

def play(det, game):
    """the pi's detector over one game, reset per chunk like the harness: hide decisions aligned with game rows."""
    hidden = np.zeros(len(game.label), bool)
    for _, idx in game.chunks():
        det.reset()
        for i in idx:
            hidden[i] = det.step(game.feats["mobilenet"][i]).hide
    return hidden


def score(det, games, score_game):
    """summed tolerant + strict seconds over the games (harness.score_game keys), plus per game."""
    tot, per = {}, {}
    for g in games:
        r = score_game(g, play(det, g))
        per[g.id] = {k: v for k, v in r.items() if k != "latency"}
        for k, v in per[g.id].items():
            tot[k] = tot.get(k, 0) + v
    tot["per_game"] = per
    return tot


def pct(a, b):
    return 100.0 * a / b if b else float("nan")


def gate(old, new, game_slack_pt=GAME_SLACK_PT, ad_slack_pt=AD_SLACK_PT, kind="tol"):
    """(accepted, reasons). old / new: score() dicts. see the module docstring for the rule and why."""
    og, ng = pct(old[f"game_hidden_{kind}"], old[f"game_sec_{kind}"]), pct(new[f"game_hidden_{kind}"], new[f"game_sec_{kind}"])
    oa, na = pct(old[f"ad_hidden_{kind}"], old[f"ad_sec_{kind}"]), pct(new[f"ad_hidden_{kind}"], new[f"ad_sec_{kind}"])
    why, ok = [], True
    if not (np.isfinite(og) and np.isfinite(ng) and np.isfinite(oa) and np.isfinite(na)):
        return False, ["no game or no ad seconds in the holdout games: nothing to judge"]
    if ng > og + game_slack_pt:
        ok = False
        why.append(f"game covered went UP {og:.2f}% -> {ng:.2f}% (more than the {game_slack_pt:g} pt slack)")
    else:
        why.append(f"game covered {og:.2f}% -> {ng:.2f}% ok (slack +{game_slack_pt:g} pt)")
    if na < oa - ad_slack_pt:
        ok = False
        why.append(f"ad covered went DOWN {oa:.2f}% -> {na:.2f}% (more than the {ad_slack_pt:g} pt slack)")
    else:
        why.append(f"ad covered {oa:.2f}% -> {na:.2f}% ok (slack -{ad_slack_pt:g} pt)")
    return ok, why


def table(rows):
    """rows: [(name, score dict)] -> printable comparison, tolerant (the gate) and strict."""
    out = [f"{'':<26}{'ad seconds covered':>26}{'game seconds covered':>28}{'strict ad / game':>22}"]
    for name, r in rows:
        out.append(f"{name:<26}{r['ad_hidden_tol']:>7} of {r['ad_sec_tol']:<6} {pct(r['ad_hidden_tol'], r['ad_sec_tol']):6.2f}%"
                   f"{r['game_hidden_tol']:>9} of {r['game_sec_tol']:<6} {pct(r['game_hidden_tol'], r['game_sec_tol']):6.2f}%"
                   f"   {pct(r['ad_hidden_strict'], r['ad_sec_strict']):6.2f}% / {pct(r['game_hidden_strict'], r['game_sec_strict']):5.2f}%")
    return "\n".join(out)


def tap_agreement(heads, taps):
    """share of tap seconds whose frame-alone argmax matches the tap (AD vs not AD). in-sample for a head fit on them."""
    if not len(taps):
        return {}
    out = {}
    for name, (W, b) in heads.items():
        pad = np.argmax(taps.X @ W + b, 1) == AD
        out[name] = round(float(np.mean(pad == (taps.y == AD))), 4)
    return out


# ---------- main ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", required=True, type=Path, help="checkout of the adswap-data repo")
    ap.add_argument("--taps", action="append", default=[], type=Path,
                    help="a label_features folder (or one shard) copied off the pi; repeatable; none = sanity run")
    ap.add_argument("--marks", type=Path, help="a copy of the pi's marks.jsonl: its undo lines are applied too")
    ap.add_argument("--out", type=Path, default=Path("model/refit"), help="where the candidate + report go")
    ap.add_argument("--current", type=Path, help="the deployed model_ctx_*.npz: also scored (in-sample, it saw every game) "
                                                 "and its parameters diffed against the plain refit")
    ap.add_argument("--holdout", action="append", default=[], help="extra game id held out of the gate fits (the lockbox always is)")
    ap.add_argument("--window-s", type=float, help="only tap seconds at most this long before the tap (default: the saved window)")
    ap.add_argument("--tap-weight", type=float, default=TAP_W)
    ap.add_argument("--confirm-weight", type=float, default=CONFIRM_W)
    ap.add_argument("--tap-cap", type=float, default=TAP_CAP, help="taps' total weight at most this share of the data repo's")
    ap.add_argument("--game-slack-pt", type=float, default=GAME_SLACK_PT)
    ap.add_argument("--ad-slack-pt", type=float, default=AD_SLACK_PT)
    ap.add_argument("--write-rejected", action="store_true", help="also write a rejected candidate (named -REJECTED)")
    a = ap.parse_args(argv)

    from export_model import load_module
    import export_ctx
    harness = load_module(a.data / "eval" / "harness.py", "adswap_harness")
    taps = load_taps(a.taps, a.marks, a.window_s, dim=None, tap_w=a.tap_weight, confirm_w=a.confirm_weight)
    print(f"taps: {taps.summary()}", flush=True)
    hold = list(harness.LOCKBOX) + [h for h in a.holdout if h not in harness.LOCKBOX]

    # 1. gate: OLD vs NEW, both fit without the holdout games, scored on them
    t0 = time.time()
    ctx, m_dev, dev = export_ctx.train(a.data, False, exclude=hold)
    B = ctx.r5_gate.B
    Xb, yb = base_rows(dev, m_dev.STRIDE)
    if len(taps) and taps.X.shape[1] != Xb.shape[1]:
        sys.exit(f"taps are {taps.X.shape[1]}-d, the data repo's mobilenet features are {Xb.shape[1]}-d")
    old_head = m_dev.heads["mobilenet"]
    new_head = fit_head(Xb, yb, taps, B.C, a.tap_cap)
    games = harness.load_games()
    held = [games[h] for h in hold]
    print(f"gate fits done in {time.time() - t0:.0f} s; max |W new - W old| = {np.abs(new_head[0] - old_head[0]).max():.2e}; "
          f"scoring on {', '.join(hold)}", flush=True)
    old = score(detector_from(m_dev, B, old_head), held, harness.score_game)
    new = score(detector_from(m_dev, B, new_head), held, harness.score_game)
    rows = [("OLD (plain recipe)", old), ("NEW (+ taps)", new)]
    ok, why = gate(old, new, a.game_slack_pt, a.ad_slack_pt)

    report = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "taps": taps.summary(), "holdout": hold,
              "weights": {"tap": a.tap_weight, "confirm": a.confirm_weight, "cap": a.tap_cap, "window_s": a.window_s},
              "slack_pt": {"game": a.game_slack_pt, "ad": a.ad_slack_pt},
              "old": {k: v for k, v in old.items()}, "new": {k: v for k, v in new.items()},
              "tap_agreement": tap_agreement({"old": old_head, "new_in_sample": new_head}, taps),
              "accepted": ok, "why": why}
    if a.current:
        cur = CtxDetector.load(str(a.current))
        rows.append((f"{a.current.name} (in-sample)", score(cur, held, harness.score_game)))
    print("\nheld-out games, seconds (tolerant: within 5 s of a label change not counted):")
    print(table(rows))
    print("\ngate: " + ("ACCEPTED" if ok else "REJECTED"))
    for w in why:
        print("  " + w)
    if report["tap_agreement"]:
        print(f"tap seconds the frame-alone head gets right (AD vs not): {report['tap_agreement']}")

    a.out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    base = a.out / f"model_ctx_refit-{stamp}{'' if ok else '-REJECTED'}"
    if not ok and not a.write_rejected:
        Path(f"{base}.json").write_text(json.dumps(report, indent=1, default=str))
        print(f"\nnothing written but {base}.json. not deployed.")
        sys.exit(2)

    # 2. the candidate: ALL games (+ taps), the way model_ctx_all.npz was made
    ctx, m_all, every = export_ctx.train(a.data, False)
    Xa, ya = base_rows(every, m_all.STRIDE)
    plain = m_all.heads["mobilenet"]
    m_all.heads["mobilenet"] = fit_head(Xa, ya, taps, B.C, a.tap_cap)
    npz = Path(f"{base}.npz")
    export_ctx.save_npz(npz, ctx, m_all)
    export_ctx.check_port(m_all, every, npz)
    report["candidate"] = {"file": npz.name, "games": len(every),
                           "max_abs_W_vs_plain_all_games": float(np.abs(m_all.heads["mobilenet"][0] - plain[0]).max())}
    if a.current:
        z, c = np.load(a.current), np.load(npz)
        report["candidate"]["max_abs_diff_vs_current"] = {k: float(np.abs(z[k] - c[k]).max())
                                                         for k in ("W", "b", "hazard", "trans", "ctx_mu", "ctx_P")
                                                         if k in z.files and z[k].shape == c[k].shape}
        print(f"candidate vs {a.current.name}, max |diff|: {report['candidate']['max_abs_diff_vs_current']}")
    Path(f"{base}.json").write_text(json.dumps(report, indent=1, default=str))
    print(f"\nwrote {npz} + .json. {'CANDIDATE, not deployed' if ok else 'REJECTED, for inspection only'}: "
          f"to try it, see pi/README (retraining from the remote's taps).")
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
