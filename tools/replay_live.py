"""replay the EXACT live decision path offline on a folder of saved frames.

  python tools/replay_live.py <frames> --model model/mobilenet_v3_small.onnx --detector model/model.npz [--clip-model ... | --ctx]
      [--enter X --leave X --enter-delay S --exit-delay S --fps 1] [--out timeline.csv]
  python tools/replay_live.py --compare A.csv B.csv

<frames> is either a collector folder (pi/adswap/collect.py: <name>/<video ms, 10 digits>.jpg, one folder or a folder of
them) or a dataset folder (frames/ + labels.csv with file, video, t_sec, label). frames go through live.Extractor /
FusedExtractor -> live.Pipeline (ticker -> detector.step -> state machine), the same objects live.main builds, with the
same knobs. the filter runs once over the whole folder, never reset (like a live session); chunks are laid end to end.
cover_on = state is BREAK. out csv: t,p_ad,state,cover_on (+ chunk,t_chunk,label). with labels, a summary is printed.
--compare diffs the cover state of two timelines (fp32 vs int8 clip, clip on vs off) as stretches.
needs numpy; opencv + onnxruntime (+ pillow) only to read frames and run the models. the logic imports without them.
"""
import argparse
import csv
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))

from adswap.live import Pipeline, load_detector, make_state_machine  # noqa: E402
from adswap.state import BREAK  # noqa: E402

MIN_WRONG_S = 5.0     # wrongly-covered GAME stretches at least this long are listed
GAP_S = 1.5           # a bigger hole in time ends a stretch
FIELDS = ["t", "p_ad", "state", "cover_on", "chunk", "t_chunk", "label"]


@dataclass
class Frame:
    t: float            # absolute seconds along the concatenated folder
    chunk: str
    t_chunk: float
    path: Path
    label: str = ""


def mmss(s: float) -> str:
    s = int(round(s))
    return f"{s // 60:02d}:{s % 60:02d}" if s < 3600 else f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ---------- input ----------

def _natural(name):
    # "game-c10" after "game-c9", not after "game-c1"
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def _lay_out(chunks: list[tuple[str, list[tuple[float, Path, str]]]]) -> list[Frame]:
    out, offset = [], 0.0
    for name, items in sorted(chunks, key=lambda c: _natural(c[0])):
        items = sorted(items, key=lambda x: x[0])
        for tc, p, lab in items:
            out.append(Frame(offset + tc, name, tc, p, lab))
        if items:
            offset += items[-1][0] + 1.0
    return out


def load_frames(folder) -> list[Frame]:
    d = Path(folder)
    if (d / "labels.csv").exists():
        by: dict[str, list] = {}
        for r in csv.DictReader(open(d / "labels.csv")):
            by.setdefault(r["video"], []).append((float(r["t_sec"]), d / "frames" / r["file"], r["label"]))
        return _lay_out(list(by.items()))
    dirs = [d] if any(d.glob("*.jpg")) else sorted(p for p in d.iterdir() if p.is_dir())
    chunks = [(p.name, [(int(f.stem) / 1000.0, f, "") for f in p.glob("*.jpg") if f.stem.isdigit()]) for p in dirs]
    frames = _lay_out([c for c in chunks if c[1]])
    if not frames:
        raise SystemExit(f"no frames in {d} (want <ms>.jpg files or frames/ + labels.csv)")
    return frames


def read_bgr(path):
    import cv2
    img = cv2.imread(str(path))
    if img is None:
        raise SystemExit(f"cannot read {path}")
    return img


# ---------- replay ----------

def replay(frames, extract, detector, fps=1.0, enter_delay=0.0, exit_delay=0.0, read=read_bgr):
    """frames -> timeline rows (dicts keyed by FIELDS) and ms/frame (extract + pipeline, image decode excluded)."""
    pipe = Pipeline(detector, fps, make_state_machine(enter_delay, exit_delay))
    by_t = {f.t: f for f in frames}
    rows, spent = [], 0.0
    for f in frames:
        img = read(f.path)
        t0 = time.perf_counter()
        ticks = pipe.add(f.t, extract(img))
        spent += time.perf_counter() - t0
        for k in ticks:
            src = by_t.get(k.t, f)
            rows.append({"t": k.t, "p_ad": k.p_ad, "state": k.state, "cover_on": int(k.state == BREAK),
                         "chunk": src.chunk, "t_chunk": src.t_chunk, "label": src.label})
    return rows, 1e3 * spent / max(1, len(frames))


def write_timeline(rows, path):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(FIELDS)
        for r in rows:
            w.writerow([f"{r['t']:.3f}", f"{r['p_ad']:.4f}", r["state"], r["cover_on"], r["chunk"], f"{r['t_chunk']:.3f}", r["label"]])


def read_timeline(path):
    return [{"t": float(r["t"]), "p_ad": float(r["p_ad"]), "state": r["state"], "cover_on": int(r["cover_on"]),
             "chunk": r.get("chunk", ""), "t_chunk": float(r.get("t_chunk") or r["t"]), "label": r.get("label", "")}
            for r in csv.DictReader(open(path))]


# ---------- summary ----------

def stretches(rows, pred):
    """runs of consecutive rows (same chunk, no time hole) where pred(row) holds: [(first_row, last_row)]."""
    out, cur = [], None
    for r in rows:
        if pred(r) and cur and r["chunk"] == cur[1]["chunk"] and r["t"] - cur[1]["t"] <= GAP_S:
            cur[1] = r
        elif pred(r):
            cur = [r, r]
            out.append(cur)
        else:
            cur = None
    return [tuple(c) for c in out]


def length(a, b) -> float:
    return b["t"] - a["t"] + 1.0


def summarize(rows, ms_per_frame=None) -> str:
    lines = []
    ad = [r for r in rows if r["label"] == "AD"]
    game = [r for r in rows if r["label"] == "GAME"]
    pct = lambda xs: f"{100 * sum(r['cover_on'] for r in xs) / len(xs):.1f}% of {len(xs)}s" if xs else "n/a (no such seconds)"
    flips = sum(1 for a, b in zip(rows, rows[1:]) if a["cover_on"] != b["cover_on"])
    wrong = stretches(rows, lambda r: r["label"] == "GAME" and r["cover_on"])
    lines.append(f"AD seconds covered:   {pct(ad)}")
    lines.append(f"GAME seconds covered: {pct(game)}")
    lines.append(f"cover flips: {flips}")
    lines.append(f"longest wrongly-covered GAME stretch: {max((length(a, b) for a, b in wrong), default=0):.0f}s")
    big = [(a, b) for a, b in wrong if length(a, b) >= MIN_WRONG_S]
    lines.append(f"wrongly-covered GAME stretches >= {MIN_WRONG_S:.0f}s: {len(big)}")
    for a, b in big:
        lines.append(f"  {a['chunk']} {mmss(a['t_chunk'])}-{mmss(b['t_chunk'] + 1)}  (abs {mmss(a['t'])}-{mmss(b['t'] + 1)}, {length(a, b):.0f}s)")
    if ms_per_frame is not None:
        lines.append(f"ms/frame (models + filter): {ms_per_frame:.1f}")
    return "\n".join(lines)


# ---------- compare ----------

def compare(a_rows, b_rows) -> str:
    key = lambda r: round(r["t"], 3)
    A, B = {key(r): r for r in a_rows}, {key(r): r for r in b_rows}
    common = sorted(A.keys() & B.keys())
    diff = [A[k] | {"b": B[k]["cover_on"]} for k in common if A[k]["cover_on"] != B[k]["cover_on"]]
    lines = [f"seconds compared: {len(common)} (only in A: {len(A.keys() - B.keys())}, only in B: {len(B.keys() - A.keys())})",
             f"cover state differs: {len(diff)}s ({100 * len(diff) / len(common):.2f}%)" if common else "no common seconds"]
    onA = sum(1 for r in diff if r["cover_on"])
    lines.append(f"  A covers, B does not: {onA}s   B covers, A does not: {len(diff) - onA}s")
    for a, b in stretches(diff, lambda r: True):
        who = "A covers, B shows" if a["cover_on"] else "B covers, A shows"
        lines.append(f"  {a['chunk']} {mmss(a['t_chunk'])}-{mmss(b['t_chunk'] + 1)}  (abs {mmss(a['t'])}-{mmss(b['t'] + 1)}, "
                     f"{length(a, b):.0f}s) {who}  label={a['label'] or '-'}")
    return "\n".join(lines)


# ---------- main ----------

def build_detector(a):
    """same overrides as live.main."""
    if a.ctx and a.clip_model:
        sys.exit("--ctx is mobilenet-only, drop --clip-model")
    det = load_detector(a.detector, a.clip_model, a.ctx)
    if a.enter is not None or a.leave is not None:
        det.enter = a.enter if a.enter is not None else det.enter
        det.leave = a.leave if a.leave is not None else det.leave
        if not det.leave < det.enter:
            sys.exit("--leave must be below --enter")
    return det


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("frames", nargs="?", help="collector folder (ms-named jpgs) or dataset folder (frames/ + labels.csv)")
    ap.add_argument("--compare", nargs=2, metavar=("A.csv", "B.csv"), help="diff two timelines instead of replaying")
    ap.add_argument("--model", help="mobilenet_v3_small .onnx")
    ap.add_argument("--detector", help="model.npz (with --clip-model: model_clip.npz)")
    ap.add_argument("--clip-model", help="clip_vitb32.onnx (fp32 or int8): opt-in fusion, as in live")
    ap.add_argument("--ctx", action="store_true", help="opt-in game-centroid detector: --detector is model_ctx.npz, as in live")
    ap.add_argument("--crop", help="x,y,w,h, as in live")
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--enter", type=float)
    ap.add_argument("--leave", type=float)
    ap.add_argument("--enter-delay", type=float, default=0.0)
    ap.add_argument("--exit-delay", type=float, default=0.0)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--out", help="write the per-second timeline csv here")
    a = ap.parse_args(argv)
    if a.compare:
        print(compare(read_timeline(a.compare[0]), read_timeline(a.compare[1])))
        return
    if not (a.frames and a.model and a.detector):
        ap.error("need <frames> --model --detector (or --compare A.csv B.csv)")
    from adswap.live import Extractor, FusedExtractor
    det = build_detector(a)
    extract = Extractor(a.model, a.threads, tuple(int(v) for v in a.crop.split(",")) if a.crop else None)
    if a.clip_model:
        extract = FusedExtractor(extract, a.clip_model, a.threads)
    frames = load_frames(a.frames)
    rows, ms = replay(frames, extract, det, a.fps, a.enter_delay, a.exit_delay)
    if a.out:
        write_timeline(rows, a.out)
    print(f"{len(frames)} frames, {len(rows)} seconds, {len({f.chunk for f in frames})} chunk(s)")
    print(summarize(rows, ms) if any(r["label"] for r in rows) else
          f"no labels: cover flips {sum(1 for x, y in zip(rows, rows[1:]) if x['cover_on'] != y['cover_on'])}, "
          f"covered {sum(r['cover_on'] for r in rows)}s of {len(rows)}s, {ms:.1f} ms/frame")


if __name__ == "__main__":
    main()
