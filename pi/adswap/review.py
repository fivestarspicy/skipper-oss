"""covers in the recorder's session folders (live.py --record DIR), for the morning-after check: the shared, pure part of
tools/session_report.py (review.html on the mac) and the phone remote's review list (remote.py --rec-dir DIR).

  DIR/<YYYYmmdd-HHMMSS>_<watch id>/ticks.csv     one row per detector tick (recorder.TICK_FIELDS)
  DIR/<session>/frames/<epoch ms>.jpg            the frame each tick scored (ticks.csv `frame`)
  DIR/<session>/meta.json                        url, watch_id, args (max_cover_s)

a cover ("episode") is a run of state BREAK ticks; see episodes(). stdlib only, read-only: nothing here writes into DIR.
CoverIndex is what the remote uses: it lists covers newest first a page at a time, parses each session's ticks.csv once
(cached until the file changes, one parse at a time so the pi stays light, frames found from ticks.csv instead of
listing the frames folder), and resolves thumbnail paths only inside DIR.
"""
import bisect
import csv
import json
import os
import re
import threading
from pathlib import Path

BREAK = "BREAK"
SESSION_RE = re.compile(r"\d{8}-\d{6}_[A-Za-z0-9_-]{1,40}")   # recorder.session_name()
FRAME_RE = re.compile(r"\d{10,14}")                            # epoch ms


def iter_ticks(folder):
    """ticks.csv rows in file order with wall / t / p_ad as floats; broken rows (a half-written last line) skipped."""
    try:
        f = open(Path(folder) / "ticks.csv", newline="")
    except OSError:
        return
    with f:
        for r in csv.DictReader(f):
            try:
                r["wall"], r["t"], r["p_ad"] = float(r["wall"]), float(r["t"]), float(r["p_ad"])
            except (KeyError, TypeError, ValueError):
                continue
            yield r


def read_ticks(folder):
    """ticks.csv rows with wall / t / p_ad as floats, sorted by wall."""
    return sorted(iter_ticks(folder), key=lambda r: r["wall"])


def frame_times(folder):
    """sorted epoch ms of the saved frames (file names)."""
    out = []
    d = Path(folder) / "frames"
    if d.is_dir():
        for e in os.scandir(d):
            if e.name.endswith(".jpg") and e.name[:-4].isdigit():
                out.append(int(e.name[:-4]))
    out.sort()
    return out


def episodes(ticks, gap_s=10.0):
    """runs of state BREAK, from any iterable of ticks in time order (read once). start = wall of the first BREAK
    tick; end = wall of the first tick after it that is not BREAK, or (the ticks stopped for more than gap_s / the
    session ended) the last BREAK tick + 1 s. each episode also gets t_end (live.py's clock at the end) and frames
    (epoch ms of the frames its BREAK ticks scored, from ticks.csv `frame`)."""
    eps, cur, prev = [], None, None

    def close(end, t_end, why):
        cur["end"], cur["t_end"], cur["ended_by"] = end, t_end, why
        cur["length"] = end - cur["start"]
        eps.append(cur)

    for r in ticks:
        if cur is not None and prev is not None and r["wall"] - prev["wall"] > gap_s:
            close(prev["wall"] + 1.0, prev["t"] + 1.0, "gap")
            cur = None
        if r.get("state") == BREAK:
            if cur is None:
                cur = {"start": r["wall"], "t_start": r["t"], "p_max": r["p_ad"], "shown": False, "ticks": 0, "frames": []}
            cur["p_max"] = max(cur["p_max"], r["p_ad"])
            cur["ticks"] += 1
            cur["shown"] = cur["shown"] or r.get("shown") in ("", None, BREAK)   # old rows without `shown`: assume shown
            fr = r.get("frame")
            if fr and fr.isdigit():
                cur["frames"].append(int(fr))
        elif cur is not None:
            close(r["wall"], r["t"], "game")
            cur = None
        prev = r
    if cur is not None:
        close(prev["wall"] + 1.0, prev["t"] + 1.0, "end")
    for i, e in enumerate(eps, 1):
        e["n"] = i
    return eps


def flag(eps, marks=(), short_s=8.0, max_cover_s=0.0, mark_s=60.0):
    """adds e["flags"] (list of str) to each episode; returns the marks that are near no episode."""
    lonely = []
    for e in eps:
        f = []
        if e["length"] < short_s:
            f.append("short")
        if max_cover_s and e["length"] >= max_cover_s - 2.0:
            f.append("max-cover")
        if e["ended_by"] == "gap":
            f.append("gap")
        if not e["shown"]:
            f.append("not-shown")
        e["marks"] = [m for m in marks if e["start"] - mark_s <= m["ts"] <= e["end"] + mark_s]
        for kind in sorted({m["kind"] for m in e["marks"]}):
            f.append(f"mark:{kind}")
        e["flags"] = f
    for m in marks:
        if not any(e["start"] - mark_s <= m["ts"] <= e["end"] + mark_s for e in eps):
            lonely.append(m)
    return lonely


def window(times, a, b):
    """frame ms in [a, b] (epoch seconds)."""
    lo, hi = bisect.bisect_left(times, int(a * 1000)), bisect.bisect_right(times, int(b * 1000))
    return times[lo:hi]


def covered_at(ticks):
    """frame ms -> state of the tick that scored it (ticks.csv `frame` column)."""
    out = {}
    for r in ticks:
        fr = r.get("frame")
        if fr and fr.isdigit():
            out[int(fr)] = r.get("state")
    return out


def spread(seq, n):
    """n items of seq, evenly spaced, first and last included (all of it if it is short)."""
    seq = list(seq)
    if n <= 0 or not seq:
        return []
    if len(seq) <= n:
        return seq
    if n == 1:
        return [seq[len(seq) // 2]]
    return [seq[round(i * (len(seq) - 1) / (n - 1))] for i in range(n)]


def read_meta(folder):
    try:
        m = json.loads((Path(folder) / "meta.json").read_text())
    except (OSError, ValueError):
        return {}
    return m if isinstance(m, dict) else {}


def cover_id(session, start):
    return f"{session}/{int(round(start * 1000))}"


def parse_cover_id(cid):
    """(session, start ms) of a cover id, or None if it is not one."""
    if not isinstance(cid, str) or cid.count("/") != 1:
        return None
    s, ms = cid.split("/")
    if not SESSION_RE.fullmatch(s) or not FRAME_RE.fullmatch(ms):
        return None
    return s, int(ms)


class CoverIndex:
    """the covers under a recorder DIR, newest first. read-only. thread-safe (the remote serves from threads)."""

    def __init__(self, root, thumbs=4, gap_s=10.0, short_s=8.0, max_sessions=60):
        self.root = Path(root).expanduser()
        self.thumbs, self.gap_s, self.short_s, self.max_sessions = thumbs, gap_s, short_s, max_sessions
        self._cache = {}               # session -> ((size, mtime_ns), [cover, ...])
        self._lock = threading.Lock()  # one parse at a time
        self.parses = 0                # for tests: how many ticks.csv were read

    def sessions(self):
        """session folder names, newest first (the name starts with the local start time)."""
        try:
            names = [e.name for e in os.scandir(self.root) if SESSION_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
        except OSError:
            return []
        return sorted(names, reverse=True)[: self.max_sessions]

    def covers_of(self, session):
        """the covers of one session, newest first. cached until its ticks.csv changes size or mtime."""
        folder = self.root / session
        try:
            st = (folder / "ticks.csv").stat()
        except OSError:
            return []
        key = (st.st_size, st.st_mtime_ns)
        with self._lock:
            hit = self._cache.get(session)
            if hit and hit[0] == key:
                return hit[1]
            self.parses += 1
            meta = read_meta(folder)
            eps = episodes(iter_ticks(folder), self.gap_s)
            max_cover_s = float((meta.get("args") or {}).get("max_cover_s") or 0.0)
            flag(eps, (), self.short_s, max_cover_s)
            out = []
            for e in reversed(eps):
                fr = e["frames"]
                out.append({"id": cover_id(session, e["start"]), "session": session,
                            "start": round(e["start"], 3), "end": round(e["end"], 3), "length": round(e["length"], 1),
                            "t_start": round(e["t_start"], 2), "t_end": round(e["t_end"], 2),
                            "frames": [fr[0], fr[-1]] if fr else None, "n_frames": len(fr),
                            "thumbs": spread(fr[1:-1] if len(fr) > 2 else fr, self.thumbs),
                            "ended_by": e["ended_by"], "p_max": round(e["p_max"], 3), "shown": e["shown"],
                            "flags": e["flags"], "url": meta.get("url"), "watch_id": meta.get("watch_id")})
            self._cache[session] = (key, out)
            return out

    def page(self, offset=0, limit=10):
        """(covers[offset:offset+limit] over all sessions newest first, more?). parses only as many sessions as the
        page needs."""
        got, seen = [], 0
        for s in self.sessions():
            cs = self.covers_of(s)
            if seen + len(cs) > offset:
                got.extend(cs[max(0, offset - seen):])
            seen += len(cs)
            if len(got) > limit:
                break
        return got[:limit], len(got) > limit

    def find(self, cid):
        """the cover with this id, else None (only a real, current cover can be labeled)."""
        p = parse_cover_id(cid)
        if p is None or not (self.root / p[0]).is_dir():
            return None
        return next((c for c in self.covers_of(p[0]) if c["id"] == cid), None)

    def thumb_path(self, session, frame):
        """the frame's path if it is a saved frame of a session inside root, else None. names are checked against
        fixed patterns and the resolved path must stay inside root (no traversal, no symlink out)."""
        if not isinstance(session, str) or not isinstance(frame, str):
            return None
        if not SESSION_RE.fullmatch(session) or not FRAME_RE.fullmatch(frame):
            return None
        try:
            root = self.root.resolve(strict=True)
            p = (root / session / "frames" / f"{frame}.jpg").resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if p.parent != root / session / "frames" or not p.is_file():
            return None
        return p
