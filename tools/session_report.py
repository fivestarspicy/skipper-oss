"""morning-after check of one recorded session (live.py --player --record DIR): which covers went up, which look
wrong, and a page of thumbnails to confirm or reject each one in a few minutes.

  python tools/session_report.py DIR/<session> [--marks ~/.local/state/adswap/marks.jsonl] [--max-cover-s 540]

prints: time span, frames, size, every cover episode (start time, length) and a flagged list of suspicious ones:
  short     shorter than --short-s (8 s): a flicker, rarely a real break
  max-cover reached the --max-cover-s cap (read from the session's meta.json if not given): a stuck feed or a misread game
  gap       ended because the ticks stopped (no frames), not because the detector said game
  mark      within --mark-s (60 s) of an "ad" / "not_ad" tap on the phone remote (control.add_mark)
  not-shown the detector said break but the tv was not covered (adswap switched off / override on the phone)
"ad" marks with no cover anywhere near are listed too: those are likely missed ads.

writes <session>/review.html: per episode, the frames from a few seconds before it starts to a few seconds after,
and the same around its end, as thumbnails pointing at the local jpgs by relative path (frames/<ms>.jpg). plain html,
no external resources; it stays on local disk next to the frames. never commit it (it shows broadcast pictures).
stdlib only.
"""
import argparse
import html
import json
import os
import sys
from datetime import datetime
from pathlib import Path

# the cover-finding part is shared with the phone remote's review list (remote.py --rec-dir): pi/adswap/review.py
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))
from adswap.review import BREAK, covered_at, episodes, flag, frame_times, read_ticks, window  # noqa: E402,F401


def read_marks(path):
    """marks.jsonl lines (ts, kind, ...); broken lines are skipped, and so are the remote's review verdicts (src
    "review": tapped the morning after, so their ts is not when the tv showed it)."""
    out = []
    if not path or not Path(path).exists():
        return out
    with open(path) as f:
        for line in f:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict) and isinstance(m.get("ts"), (int, float)) and m.get("kind") in ("ad", "not_ad") \
                    and m.get("src") != "review":
                out.append(m)
    return out


def clock(wall):
    return datetime.fromtimestamp(wall).strftime("%H:%M:%S")


def mmss(s):
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


CSS = """body{font:14px system-ui,sans-serif;margin:16px;background:#fafafa;color:#222}
h1{font-size:20px}h2{font-size:16px;margin:24px 0 6px}.flag{color:#b00;font-weight:600}
.strip{display:flex;flex-wrap:wrap;gap:4px;margin:4px 0 10px}.th{text-align:center;font-size:11px}
.th img{width:160px;display:block;border:3px solid #ccc}.th.BREAK img{border-color:#c33}.th.GAME img{border-color:#3a3}
.ep{border-top:1px solid #ccc;padding-top:4px}label{margin-right:12px}textarea{width:100%;height:120px}
@media(prefers-color-scheme:dark){body{background:#181818;color:#ddd}.ep{border-color:#444}}"""

JS = """function upd(){const out=[];document.querySelectorAll('.ep').forEach(e=>{const c=e.querySelector('input:checked');
if(c)out.push(JSON.stringify({episode:+e.dataset.n,start:+e.dataset.start,verdict:c.value}))});
document.getElementById('verdicts').value=out.join('\\n')}
document.addEventListener('change',upd);"""


def strip(times, a, b, ref, states):
    cells = []
    for ms in window(times, a, b):
        st = states.get(ms, "")
        cells.append(f'<div class="th {html.escape(st)}"><img loading="lazy" src="frames/{ms}.jpg" alt="">'
                     f'{ms / 1000 - ref:+.0f}s {html.escape(st)}</div>')
    return '<div class="strip">' + ("".join(cells) or "<i>no frames saved here</i>") + "</div>"


def review_html(folder, eps, ticks, times, before=8.0, after=8.0, title="session"):
    """the review page as a string. every image is frames/<ms>.jpg, relative to the session folder."""
    states = covered_at(ticks)
    parts = [f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
             f"<title>review {html.escape(title)}</title><style>{CSS}</style></head><body>",
             f"<h1>covers in {html.escape(title)}</h1><p>{len(eps)} episodes. border: red = covered (BREAK), "
             "green = game. pick a verdict per cover; the box at the bottom collects them to paste into a file.</p>"]
    for e in sorted(eps, key=lambda e: (not e["flags"], e["start"])):
        fl = " ".join(e["flags"])
        parts.append(f'<div class="ep" data-n="{e["n"]}" data-start="{e["start"]:.3f}"><h2>#{e["n"]} '
                     f'{clock(e["start"])} - {clock(e["end"])} ({mmss(e["length"])})'
                     f'{" <span class=flag>" + html.escape(fl) + "</span>" if fl else ""}</h2>')
        for m in e.get("marks", []):
            parts.append(f"<div>tap <b>{html.escape(str(m['kind']))}</b> at {clock(m['ts'])}</div>")
        parts.append("<div>start</div>" + strip(times, e["start"] - before, e["start"] + after, e["start"], states))
        parts.append("<div>end</div>" + strip(times, e["end"] - before, e["end"] + after, e["end"], states))
        for v, lab in (("ok", "right (an ad break)"), ("wrong", "wrong (covered the game)"), ("partly", "partly"),
                       ("unsure", "unsure")):
            parts.append(f'<label><input type="radio" name="v{e["n"]}" value="{v}"> {lab}</label>')
        parts.append("</div>")
    parts.append(f'<h2>verdicts</h2><textarea id="verdicts" readonly></textarea><script>{JS}</script></body></html>')
    return "\n".join(parts)


def folder_bytes(folder):
    total = 0
    for root, _, files in os.walk(folder):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def report(folder, marks_path=None, max_cover_s=None, short_s=8.0, mark_s=60.0, gap_s=10.0, before=8.0, after=8.0,
           out=sys.stdout):
    folder = Path(folder)
    meta = {}
    try:
        meta = json.loads((folder / "meta.json").read_text())
    except (OSError, ValueError):
        pass
    if max_cover_s is None:
        max_cover_s = float((meta.get("args") or {}).get("max_cover_s") or 0.0)
    ticks = read_ticks(folder)
    times = frame_times(folder)
    marks = read_marks(marks_path)
    if ticks:
        lo, hi = ticks[0]["wall"] - mark_s, ticks[-1]["wall"] + mark_s
        marks = [m for m in marks if lo <= m["ts"] <= hi]
    eps = episodes(ticks, gap_s)
    lonely = flag(eps, marks, short_s, max_cover_s, mark_s)

    p = lambda *a: print(*a, file=out)  # noqa: E731
    p(f"session {folder.name}  url {meta.get('url') or '?'}")
    if ticks:
        span = ticks[-1]["wall"] - ticks[0]["wall"]
        covered = sum(e["length"] for e in eps)
        p(f"time    {datetime.fromtimestamp(ticks[0]['wall']):%Y-%m-%d %H:%M:%S} -> {clock(ticks[-1]['wall'])} "
          f"({span / 3600:.2f} h), {len(ticks)} ticks")
        p(f"covered {len(eps)} episodes, {covered / 60:.1f} min ({100 * covered / span if span else 0:.1f}% of the time)")
    else:
        p("no ticks")
    size = folder_bytes(folder)
    p(f"frames  {len(times)}, folder {size / 1e6:.0f} MB"
      + (f" ({size / 1e6 / (len(times) / 3600):.0f} MB per hour of frames)" if len(times) > 60 else ""))
    p(f"rules   short < {short_s:g} s, max-cover {max_cover_s:g} s{' (off)' if not max_cover_s else ''}, "
      f"marks within {mark_s:g} s ({len(marks)} marks)")
    p("")
    p(" #  start     length  ended  p_max  flags")
    for e in eps:
        p(f"{e['n']:2d}  {clock(e['start'])}  {mmss(e['length']):>6}  {e['ended_by']:5s}  {e['p_max']:.2f}   "
          f"{' '.join(e['flags'])}")
    flagged = [e for e in eps if e["flags"]]
    p("")
    p(f"flagged: {len(flagged)} of {len(eps)}")
    for e in flagged:
        p(f"  #{e['n']} {clock(e['start'])} {mmss(e['length'])}: {', '.join(e['flags'])}")
    if lonely:
        p("")
        p("taps with no cover within %g s:" % mark_s)
        for m in lonely:
            p(f"  {clock(m['ts'])} {m['kind']}{'  <- likely a missed ad' if m['kind'] == 'ad' else ''}")
    page = folder / "review.html"
    page.write_text(review_html(folder, eps, ticks, times, before, after, folder.name))
    p("")
    p(f"review page: {page}")
    return eps, lonely


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("session", help="one session folder (DIR/<start>_<watch id>) written by live.py --record DIR")
    ap.add_argument("--marks", help="marks.jsonl from the phone remote (--state-dir of live.py / remote.py)")
    ap.add_argument("--max-cover-s", type=float, help="the cap live.py ran with (default: from the session's meta.json)")
    ap.add_argument("--short-s", type=float, default=8.0, help="covers shorter than this are flagged")
    ap.add_argument("--mark-s", type=float, default=60.0, help="a tap this close to a cover flags it")
    ap.add_argument("--gap-s", type=float, default=10.0, help="ticks further apart than this end a cover (no frames)")
    ap.add_argument("--before", type=float, default=8.0, help="review.html: seconds of frames before each edge")
    ap.add_argument("--after", type=float, default=8.0, help="review.html: seconds of frames after each edge")
    a = ap.parse_args(argv)
    if not (Path(a.session) / "ticks.csv").exists():
        sys.exit(f"{a.session}: no ticks.csv (not a session folder?)")
    report(a.session, a.marks, a.max_cover_s, a.short_s, a.mark_s, a.gap_s, a.before, a.after)


if __name__ == "__main__":
    main()
