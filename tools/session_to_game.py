"""turn one recorded session (live.py --player --record DIR) into an unlabeled game, ready for the labeling pipeline.

  python tools/session_to_game.py DIR/<session> <out_dir> <name> [--gap-s 30] [--min-minutes 10]

the data repo (adswap-data) only defines the FINISHED game: data/<game>.npz with per-second labels + mobilenet /
clip / overlay features (see its README). there is no "unlabeled game" layout there: labels and the clip features
are made on the mac. so this writes the layout that pipeline starts from, the pi collector's folder
(adswap/collect.py, tools/winrec.sh): <out_dir>/<name>/<epoch ms>.jpg, 640 px wide, ~1 frame per second, the
same names tools/winrec.sh writes into a winframes/<name>/ (sync_collect.sh's input). from there,
unchanged, on the mac:
  python tools/frames_to_chunks.py <out_dir>/<name> <name>     # 20-min 1 fps chunks (cropped)
  python tools/contact_sheet.py <chunk.mp4> <sheets dir> 10    # 10 s contact sheets -> labeling (labeling/prompt.md)
  bash tools/build_game.sh <name>                              # dataset/<name>: frames, labels.csv, features
  python tools/export_data.py <data repo> <name>               # -> data/<name>.npz (features + labels only, reviewed)

what is different from a collector folder (the frames are wall-clock seconds, not video seconds):
  - frames_to_chunks.py fills every whole second between the first and last frame with the nearest frame, so a
    long hole (no video, channel menu, pi restart) would become minutes of one repeated picture. the session is
    therefore split at holes longer than --gap-s into parts <name>-p1, <name>-p2, ... (one part = no split suffix).
  - a pause or a rewind on the phone remote is NOT visible here: those seconds are the paused / replayed picture.
  - the frames are jpeg q80 (the collector writes q90); the dataset squashes them to 224 px and q90 anyway.
next to the frames: detector.csv (this session's ticks for that part: the box's own guesses, a hint for the
labeler, NEVER labels), session_meta.json (url, models, args). the out folder must be outside any git work tree;
existing files are never overwritten. stdlib only.
"""
import argparse
import csv
import json
import shutil
import sys
from pathlib import Path


def git_work_tree(path):
    p = Path(path).expanduser().resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def frame_times(session):
    d = Path(session) / "frames"
    return sorted(int(p.stem) for p in d.glob("*.jpg") if p.stem.isdigit()) if d.is_dir() else []


def split_parts(times, gap_s=30.0):
    """lists of frame ms, split where two frames are more than gap_s apart."""
    parts, cur = [], []
    for ms in times:
        if cur and ms - cur[-1] > gap_s * 1000:
            parts.append(cur)
            cur = []
        cur.append(ms)
    if cur:
        parts.append(cur)
    return parts


def convert(session, out_dir, name, gap_s=30.0, min_minutes=10.0, log=print):
    """returns the folders written."""
    session, out_dir = Path(session), Path(out_dir).expanduser()
    repo = git_work_tree(out_dir)
    if repo is not None:
        raise SystemExit(f"{out_dir} is inside the git work tree {repo}: frames must never go near a repo")
    times = frame_times(session)
    if not times:
        raise SystemExit(f"{session}: no frames")
    parts = [p for p in split_parts(times, gap_s) if (p[-1] - p[0]) / 60000 >= min_minutes]
    skipped = len(split_parts(times, gap_s)) - len(parts)
    if not parts:
        raise SystemExit(f"{session}: no stretch of {min_minutes:g}+ min without a {gap_s:g} s hole")
    ticks = []
    if (session / "ticks.csv").exists():
        with open(session / "ticks.csv", newline="") as f:
            ticks = list(csv.DictReader(f))
    meta = {}
    try:
        meta = json.loads((session / "meta.json").read_text())
    except (OSError, ValueError):
        pass
    written = []
    for i, part in enumerate(parts, 1):
        dest = out_dir / (name if len(parts) == 1 else f"{name}-p{i}")
        dest.mkdir(parents=True, exist_ok=False)   # never mix into (or overwrite) an existing game
        for ms in part:
            shutil.copy2(session / "frames" / f"{ms}.jpg", dest / f"{ms}.jpg")
        lo, hi = part[0] / 1000 - 1, part[-1] / 1000 + 1
        rows = [r for r in ticks if _f(r.get("wall")) is not None and lo <= _f(r["wall"]) <= hi]
        with open(dest / "detector.csv", "x", newline="") as f:
            if rows:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
        with open(dest / "session_meta.json", "x") as f:
            json.dump({"session": session.name, "part": i, "parts": len(parts), "first_ms": part[0],
                       "last_ms": part[-1], "frames": len(part), **{k: meta.get(k) for k in ("url", "watch_id", "models",
                                                                                                "git", "args")}}, f, indent=1)
        log(f"{dest}: {len(part)} frames, {(part[-1] - part[0]) / 60000:.1f} min")
        written.append(dest)
    if skipped:
        log(f"left out {skipped} stretch(es) shorter than {min_minutes:g} min")
    return written


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("session", help="a session folder written by live.py --record DIR")
    ap.add_argument("out_dir", help="where the game folder goes (e.g. a winframes/ folder); never inside a repo")
    ap.add_argument("name", help="game name as the pipeline uses it, e.g. nfl-kc-sea-nbc")
    ap.add_argument("--gap-s", type=float, default=30.0, help="split the session at holes longer than this")
    ap.add_argument("--min-minutes", type=float, default=10.0, help="leave out parts shorter than this")
    a = ap.parse_args(argv)
    convert(a.session, a.out_dir, a.name, a.gap_s, a.min_minutes)
    print("next (mac): tools/frames_to_chunks.py <folder> <name>, contact sheets, labeling, tools/build_game.sh")


if __name__ == "__main__":
    sys.exit(main())
