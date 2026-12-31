"""the three small files live.py, the phone remote and the recorder share. one folder, plain json, stdlib only.

  status.json   written by live.py about once a second: what it sees and does right now (read by the remote)
  control.json  written by the remote: what the person wants (read by live.py every tick)
  marks.jsonl   appended by the remote: "that was an ad" / "that was not an ad" taps (read later as labels).
                src "remote" / "remote-confirm" = about what was on just then; src "review" = a morning-after verdict on
                a recorded cover (remote --rec-dir): its ts is the tap, the cover's own time is in start / end
  label_features/   written by live.py --save-label-features only: the feature vectors behind each tap, for
                tools/refit.py (format in adswap/labelcap.py)
  tally.json   written by live.py: how long the cover has hidden ads, today and in total (adswap/tally.py)

folder: --state-dir, else $ADSWAP_STATE_DIR, else ~/.local/state/adswap. writes are atomic (tmp file + rename) so
a reader never sees half a file; readers never raise: a missing or broken file reads as the defaults.

control.json
  enabled      false = adswap off: tv shown and unmuted, nothing covered. scoring, logging and recording go on.
  override     null, or {"show": "tv" | "cover", "until": <epoch s>}: force that until the time passes, then back
               to the detector. read_control() drops an expired one.
  user_paused  true = the person paused on purpose (set by the remote on pause, cleared on play or channel change):
               self-healing must leave a paused video alone.
  mode         which detector covers (only with live.py --show-head): "auto" (a show whose title matches
               --show-titles, e.g. survivor, gets the clip show head; everything else the sports detector),
               "sports" or "show" (force one). a skip map, when one exists, always wins. adswap/showhead.py

status.json (live.py may add fields; readers must ignore ones they do not know)
  ts, pid      when it was written (epoch s) and by which process; read_status() adds alive = (ts is fresh)
  health       "starting" | "ok" | "no_video" | "stalled" | "error_page" | "reloading"
               | "hidden" (the browser's window is minimized: the tv shows the desktop)
  state        "GAME" | "BREAK" (the state machine), p_ad (filtered, 0-1), covered (is the cover up right now)
  enabled, override   the control values live.py is acting on
  url, video_t, paused   the playing tab
"""
import json
import os
import time
from pathlib import Path

SHOWS = ("tv", "cover")
DEFAULT_CONTROL = {"enabled": True, "override": None, "user_paused": False, "train": False, "mode": "auto"}
MODES = ("auto", "sports", "show")
STALE_S = 10.0   # a status.json older than this means live.py is not running (or is stuck)


def state_dir(path=None) -> Path:
    d = Path(path or os.environ.get("ADSWAP_STATE_DIR") or Path.home() / ".local/state/adswap")
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json(path, obj):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        v = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default
    return v if isinstance(v, dict) else default


def read_control(d, now=None) -> dict:
    """always a full, valid control dict: unknown or broken values fall back to the defaults (= adswap on)."""
    raw = read_json(Path(d) / "control.json") or {}
    now = time.time() if now is None else now
    c = dict(DEFAULT_CONTROL)
    c["enabled"] = raw.get("enabled") is not False
    c["user_paused"] = raw.get("user_paused") is True
    c["train"] = raw.get("train") is True   # train mode: the cover shows a small live peek of the tv
    c["mode"] = raw.get("mode") if raw.get("mode") in MODES else "auto"
    o = raw.get("override")
    if isinstance(o, dict) and o.get("show") in SHOWS and isinstance(o.get("until"), (int, float)) and o["until"] > now:
        c["override"] = {"show": o["show"], "until": float(o["until"])}
    return c


def write_control(d, now=None, **changes) -> dict:
    """read, change the given keys, write. override: None, or ("tv" | "cover", seconds from now)."""
    now = time.time() if now is None else now
    c = read_control(d, now)
    for k, v in changes.items():
        if k not in DEFAULT_CONTROL:
            raise KeyError(k)
        if k == "override" and v is not None:
            show, secs = v
            if show not in SHOWS:
                raise ValueError(show)
            v = {"show": show, "until": now + float(secs)}
        if k == "mode" and v not in MODES:
            raise ValueError(v)
        c[k] = v
    write_json(Path(d) / "control.json", {**c, "ts": now})
    return c


def write_status(d, now=None, **fields):
    write_json(Path(d) / "status.json", {**fields, "ts": time.time() if now is None else now, "pid": os.getpid()})


def read_status(d, now=None, stale_s=STALE_S) -> dict:
    s = read_json(Path(d) / "status.json") or {}
    now = time.time() if now is None else now
    ts = s.get("ts")
    s["alive"] = isinstance(ts, (int, float)) and 0 <= now - ts <= stale_s
    return s


def add_mark(d, kind, now=None, **fields):
    """one line per tap. kind: "ad" | "not_ad". fields: whatever is known (url, video_t, state, p_ad)."""
    if kind not in ("ad", "not_ad", "undo"):   # undo: cancels the mark whose ts is fields["undo_ts"]
        raise ValueError(kind)
    with open(Path(d) / "marks.jsonl", "a") as f:
        f.write(json.dumps({"ts": time.time() if now is None else now, "kind": kind, **fields}) + "\n")
