"""opt-in recorder for live.py --player (--record DIR): keeps the frames the detector scored and what it decided, so a
real night of viewing can be checked, scored and labeled afterwards (tools/session_report.py, tools/session_to_game.py).

  DIR/<local start time>_<watch id>/      one folder per channel sitting (new one at process start and on a watch url change)
    frames/<epoch ms>.jpg   the frame exactly as captured and scored (jpeg ~q80, 640 px wide); same naming as tools/winrec.sh
    ticks.csv               one row per detector tick: wall, t, game, studio, ad, p_ad, hide, state, shown, frame
    events.jsonl            start / stop, url changes, recording on / off, disk limits, errors
    meta.json               written once when the folder is made: args, model files + sha1, git revision, settings

the rule that beats everything else: the recorder must never hurt the tv. so
  - it never opens a capture of its own: live.py hands it the same frames generator the detector reads (wrap()),
    because a second Page.captureScreenshot session shrinks the tv picture.
  - every error inside it is caught, logged once and turns recording off; the cover / mute loop goes on untouched.
  - the loop thread only copies the frame and puts it on a queue; jpeg encoding and file writes happen on a writer
    thread. no fsync, no network. a full queue drops the frame (counted), it never waits.
  - disk: --record-max-gb (size of DIR) or --record-min-free-gb (free space left) stop the frames, ticks.csv goes on.
    nothing is ever deleted or overwritten (files are created with exclusive mode).
  - it refuses to start inside a git work tree: frames are broadcast pictures and must never get near a repo.
set_enabled() switches it at runtime (for a remote-control toggle later; not wired yet).
"""
import atexit
import csv
import hashlib
import json
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from adswap.guards import RateLimiter

log = logging.getLogger("adswap.recorder")

GB = 1e9
TICK_FIELDS = ["wall", "t", "game", "studio", "ad", "p_ad", "hide", "state", "shown", "frame"]


# ---------- small helpers (injected in tests) ----------

def git_work_tree(path):
    """the git work tree that contains `path` (a .git dir or file in it or any parent), else None. pure python:
    no git needed, and it works for a folder that does not exist yet."""
    p = Path(path).expanduser().resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


def dir_size(path):
    """bytes under `path` (files only). walked once per process start, then kept up to date by the recorder."""
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def free_bytes(path):
    return shutil.disk_usage(path).free


def file_sha1(path, chunk=1 << 20):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def git_rev(code_dir=Path(__file__).resolve().parent):
    """git revision of the running code, when it is a checkout (on the pi it usually is a plain copy: None)."""
    try:
        r = subprocess.run(["git", "-C", str(code_dir), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=3)
        rev = r.stdout.strip()
        if r.returncode or not rev:
            return None
        dirty = subprocess.run(["git", "-C", str(code_dir), "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, timeout=3).stdout.strip()
        return rev + ("-dirty" if dirty else "")
    except Exception:
        return None


def watch_id(url):
    """the channel / program id of a tv.youtube.com watch url (/watch/<id> or /watch?v=<id>), else None. only the
    id decides when a new session starts: query strings come and go while the same channel plays."""
    if not isinstance(url, str):
        return None
    u = urlparse(url)
    if "youtube.com" not in u.netloc or not u.path.startswith("/watch"):
        return None
    rest = u.path[len("/watch"):].strip("/")
    vid = rest.split("/")[0] if rest else (parse_qs(u.query).get("v") or [""])[0]
    vid = re.sub(r"[^A-Za-z0-9_-]", "", vid)[:40]
    return vid or None


def session_name(wall, wid):
    return datetime.fromtimestamp(wall).strftime("%Y%m%d-%H%M%S") + "_" + (wid or "nowatch")


class _Session:
    """one open session folder. lives on the writer thread only."""

    def __init__(self, folder: Path, ticks_fh, events_fh):
        self.folder, self.frames_dir = folder, folder / "frames"
        self.ticks_fh, self.events_fh = ticks_fh, events_fh
        self.ticks = csv.writer(ticks_fh)
        self.n_frames = self.n_ticks = self.bytes = 0
        self.last_frame = ""

    def event(self, wall, kind, **fields):
        self.events_fh.write(json.dumps({"ts": round(wall, 3), "event": kind, **fields}) + "\n")
        self.events_fh.flush()

    def close(self):
        for fh in (self.ticks_fh, self.events_fh):
            try:
                fh.close()
            except Exception:
                pass


class Recorder:
    """see the module docstring. main thread: wrap() / on_frame(), on_tick(), set_enabled(), close(). everything that
    touches the disk runs in _handle(), on the writer thread (threaded=True) or inline (tests)."""

    def __init__(self, root, url=None, shown=None, args=None, models=(), max_gb=20.0, min_free_gb=10.0, quality=80,
                 url_every_s=5.0, check_s=30.0, queue_max=30, threaded=True, clock=time.time, size_fn=dir_size,
                 free_fn=free_bytes, rev_fn=git_rev, log_s=60.0):
        self.root = Path(root).expanduser()
        self.url_fn, self.shown_fn = url, shown
        self.args, self.models = dict(args or {}), [str(m) for m in models if m]
        self.max_bytes, self.min_free = max_gb * GB, min_free_gb * GB
        self.quality, self.url_every_s, self.check_s = int(quality), url_every_s, check_s
        self.clock, self.size_fn, self.free_fn, self.rev_fn = clock, size_fn, free_fn, rev_fn
        self.threaded, self.queue_max = threaded, queue_max
        self.limiter = RateLimiter(log_s)
        # main-thread state
        self.enabled = False        # recording on (frames and ticks); off after any error inside the recorder
        self.started = False
        self._url = self._wid = None
        self._url_at = None
        self._want_new = True       # the next frame opens a new session (process start, re-enabled, url change)
        self._closed = False
        self.dropped = 0
        # writer-thread state
        self.session: _Session | None = None
        self.frames_off = None      # why frames stopped (disk limits), sticky for the process; ticks go on
        self._used = None           # bytes under root: walked once, then counted up as we write
        self._checked_at = None
        self._static = None         # meta that does not change between sessions (sha1s, git), computed once, lazily
        self._q: queue.Queue | None = None
        self._thread = None

    # ---------- main thread ----------

    def start(self) -> bool:
        """check DIR, start the writer. False (and an error line) = not recording; live.py runs on without it."""
        try:
            repo = git_work_tree(self.root)
            if repo is not None:
                log.error("record: %s is inside the git work tree %s; refusing to record there (frames are broadcast "
                          "pictures and must never get near a repo). live goes on without recording", self.root, repo)
                return False
            self.root.mkdir(parents=True, exist_ok=True)
            if self.threaded:
                self._q = queue.Queue(maxsize=self.queue_max)
                self._thread = threading.Thread(target=self._writer, name="adswap-recorder", daemon=True)
                self._thread.start()
            self.started = self.enabled = True
            atexit.register(self.close)
            log.info("record: saving frames + ticks under %s (max %.0f GB in it, keep %.0f GB free)", self.root,
                     self.max_bytes / GB, self.min_free / GB)
            return True
        except Exception as e:
            log.error("record: cannot start (%s: %s); live goes on without recording", type(e).__name__, e)
            return False

    def wrap(self, frames):
        """the frames generator live.py already has, with every frame also handed to the recorder. the frame object is
        the one the detector gets next, so what is saved is exactly what was scored."""
        for t, img in frames:
            self.on_frame(t, img)
            yield t, img

    def on_frame(self, t, img):
        if not self.enabled:
            return
        try:
            wall = self.clock()
            self._poll_url(wall)
            if self._want_new:
                self._want_new = False
                self._put(("session", wall, self._url, self._wid))
            self._put(("frame", wall, t, img.copy()))
        except Exception as e:
            self._fail("frame", e)

    def on_tick(self, k):
        """live.run()'s per-tick callback (after the actuator). k: live.Tick."""
        if not self.enabled:
            return
        try:
            shown = None
            if self.shown_fn is not None:
                try:
                    shown = self.shown_fn()
                except Exception:
                    shown = None
            g, s, a = (float(x) for x in k.probs)
            self._put(("tick", self.clock(), float(k.t), g, s, a, float(k.p_ad), int(bool(k.hide)), k.state, shown))
        except Exception as e:
            self._fail("tick", e)

    def event(self, kind, **fields):
        """one line in the session's events.jsonl (e.g. a --skip-maps seek). dropped if no session is open yet."""
        if not self.enabled:
            return
        try:
            self._put(("event", self.clock(), kind, fields))
        except Exception as e:
            self._fail("event", e)

    def set_enabled(self, on: bool):
        """runtime switch. turning it back on after an error tries again, in a new session folder."""
        on = bool(on)
        if not self.started or self._closed or on == self.enabled:
            return
        try:
            if on:
                self.enabled, self._want_new = True, True
                log.info("record: on")
            else:
                self._put(("event", self.clock(), "recording_off", {}))
                self._put(("end",))
                self.enabled = False
                log.info("record: off")
        except Exception as e:
            self._fail("set_enabled", e)

    def close(self, timeout=5.0):
        """stop event, close the files. idempotent; also runs at exit."""
        if self._closed or not self.started:
            return
        self._closed = True
        try:
            if self.threaded and self._thread is not None:
                try:
                    self._q.put(("close", self.clock()), timeout=timeout)
                except queue.Full:
                    pass
                self._thread.join(timeout)
            else:
                self._handle(("close", self.clock()))
        except Exception as e:
            self._fail("close", e)
        self.enabled = False

    def _poll_url(self, wall):
        """the url is read at most every url_every_s (a devtools eval on the loop thread, ~ms). a failed read keeps the
        last url and is not an error of the recorder."""
        if self.url_fn is None or (self._url_at is not None and wall - self._url_at < self.url_every_s):
            return
        self._url_at = wall
        try:
            url = self.url_fn()
        except Exception as e:
            if self.limiter.allow("url") is not None:
                log.warning("record: could not read the tab url (%s: %s); keeping the last one", type(e).__name__, e)
            return
        if not isinstance(url, str) or not url or url == self._url:
            return
        wid = watch_id(url)
        self._put(("event", wall, "url", {"url": url, "watch_id": wid}))
        if wid is not None and wid != self._wid and self._wid is not None:
            self._want_new = True     # another channel: a new sitting
        self._url = url
        if wid is not None:
            self._wid = wid

    def _put(self, item):
        if not self.threaded:
            self._handle(item)
            return
        if self._thread is not None and not self._thread.is_alive():
            raise RuntimeError("writer thread is gone")
        try:
            self._q.put_nowait(item)
        except queue.Full:
            self.dropped += 1
            n = self.limiter.allow("full")
            if n is not None:
                log.warning("record: writer is behind (slow disk?): %s dropped (%d in all)", item[0], self.dropped)

    def _fail(self, where, e):
        """any error inside the recorder: log (rate-limited), recording off. never raises."""
        self.enabled = False
        try:
            n = self.limiter.allow("fail")
            if n is not None:
                log.error("record: %s failed (%s: %s); recording is OFF, the tv is not affected", where,
                          type(e).__name__, e)
        except Exception:
            pass

    # ---------- writer thread ----------

    def _writer(self):
        while True:
            item = self._q.get()
            if item[0] == "close" or self.enabled or item[0] in ("end", "event"):
                self._handle(item)   # off (error / switched off): the rest is drained without touching the disk
            if item[0] == "close":
                return

    def _handle(self, item):
        try:
            kind = item[0]
            if kind == "session":
                self._open(*item[1:])
            elif kind == "frame":
                self._frame(*item[1:])
            elif kind == "tick":
                self._tick(*item[1:])
            elif kind == "event":
                if self.session is not None:
                    self.session.event(item[1], item[2], **item[3])
            elif kind in ("end", "close"):
                self._end(item[1] if len(item) > 1 else self.clock(), "close" if kind == "close" else "off")
        except Exception as e:
            self._fail(item[0], e)
            try:
                if self.session is not None:
                    self.session.event(self.clock(), "error", where=item[0], error=f"{type(e).__name__}: {e}")
            except Exception:
                pass
            try:
                self._end(self.clock(), "error", quiet=True)
            except Exception:
                pass

    def _static_meta(self):
        if self._static is None:
            models = []
            for m in self.models:
                try:
                    models.append({"path": m, "name": Path(m).name, "sha1": file_sha1(m)})
                except Exception as e:
                    models.append({"path": m, "name": Path(m).name, "sha1": None, "error": str(e)})
            try:
                rev = self.rev_fn()
            except Exception:
                rev = None
            self._static = {"models": models, "git": rev, "host": platform.node()}
        return self._static

    def _open(self, wall, url, wid):
        self._end(wall, "new session", quiet=True)
        base = session_name(wall, wid)
        folder, n = self.root / base, 1
        while True:
            try:
                folder.mkdir(parents=True)
                break
            except FileExistsError:   # never reuse (or overwrite) a folder
                n += 1
                folder = self.root / f"{base}-{n}"
        (folder / "frames").mkdir()
        st = self._static_meta()
        meta = {"version": 1, "started": round(wall, 3), "started_local": datetime.fromtimestamp(wall).isoformat(),
                "url": url, "watch_id": wid, "jpeg_quality": self.quality, "args": self.args,
                "max_gb": self.max_bytes / GB, "min_free_gb": self.min_free / GB, "pid": os.getpid(), **st}
        with open(folder / "meta.json", "x") as f:
            json.dump(meta, f, indent=1, default=str)
        ticks_fh = open(folder / "ticks.csv", "x", newline="", buffering=1)
        ticks_fh.write(",".join(TICK_FIELDS) + "\n")
        events_fh = open(folder / "events.jsonl", "x", buffering=1)
        self.session = _Session(folder, ticks_fh, events_fh)
        self.session.event(wall, "start", url=url, watch_id=wid, args=self.args, models=st["models"], git=st["git"],
                           frames_off=self.frames_off)
        log.info("record: new session %s", folder)

    def _end(self, wall, why, quiet=False):
        s, self.session = self.session, None
        if s is None:
            return
        try:
            s.event(wall, "stop", why=why, frames=s.n_frames, ticks=s.n_ticks, bytes=s.bytes, dropped=self.dropped,
                    frames_off=self.frames_off)
        finally:
            s.close()
        if not quiet:
            log.info("record: closed %s (%d frames, %.0f MB, %d ticks)", s.folder, s.n_frames, s.bytes / 1e6, s.n_ticks)

    def _disk_ok(self, wall):
        """False once either limit tripped (sticky: frames stay off for this process, ticks go on). DIR's size is
        walked once, then counted up; free space is re-read every check_s."""
        if self.frames_off:
            return False
        if self._used is None:
            self._used = self.size_fn(self.root)
        why = None
        if self._used >= self.max_bytes:
            why = f"{self.root} holds {self._used / GB:.1f} GB (--record-max-gb {self.max_bytes / GB:g})"
        elif self._checked_at is None or wall - self._checked_at >= self.check_s:
            self._checked_at = wall
            free = self.free_fn(self.root)
            if free < self.min_free:
                why = f"only {free / GB:.1f} GB free on the disk (--record-min-free-gb {self.min_free / GB:g})"
        if why:
            self.frames_off = why
            log.error("record: %s: no more frames are saved; ticks.csv goes on", why)
            if self.session is not None:
                self.session.event(wall, "frames_off", why=why)
            return False
        return True

    def _frame(self, wall, t, img):
        s = self.session
        if s is None or not self._disk_ok(wall):
            return
        import cv2
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
        if not ok:
            raise RuntimeError("jpeg encode failed")
        data = buf.tobytes()
        ms = int(round(wall * 1000))
        for _ in range(10):   # same ms twice (clock step): next ms, never overwrite
            path = s.frames_dir / f"{ms}.jpg"
            try:
                with open(path, "xb") as f:
                    f.write(data)
                break
            except FileExistsError:
                ms += 1
        else:
            raise RuntimeError("no free frame name")
        s.n_frames += 1
        s.bytes += len(data)
        self._used = (self._used or 0) + len(data)
        s.last_frame = str(ms)

    def _tick(self, wall, t, g, st, a, p_ad, hide, state, shown):
        s = self.session
        if s is None:
            return
        s.ticks.writerow([f"{wall:.3f}", f"{t:.2f}", f"{g:.4f}", f"{st:.4f}", f"{a:.4f}", f"{p_ad:.4f}", hide, state,
                          shown or "", s.last_frame])
        s.n_ticks += 1


def from_args(a, url=None, shown=None, **kw):
    """the recorder live.py's flags ask for, started; None if --record is off or it could not start."""
    root = getattr(a, "record", None)
    if not root:
        return None
    rec = Recorder(root, url=url, shown=shown, args=vars(a),
                   models=[getattr(a, k, None) for k in ("model", "detector", "clip_model")],
                   max_gb=getattr(a, "record_max_gb", 20.0), min_free_gb=getattr(a, "record_min_free_gb", 10.0), **kw)
    return rec if rec.start() else None
