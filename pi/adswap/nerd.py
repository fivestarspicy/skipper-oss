"""nerd mode: a read-only debug page on the phone remote (http://<pi>:8080/nerd), off until someone turns it on.

on / off is one empty file, <state dir>/nerd-on: `skipper nerd on`, or the switch in the remote's settings.

  live.py side   brain() adds a small "debug" dict to status.json (what the filter believes, ms per step). numbers the
                 loop already has, read through a try: if it breaks, the field is missing and nothing else changes.
  remote side    Nerd keeps the last 15 minutes of status.json samples in memory and a list of what changed. the pi's
                 own numbers (cpu, heat, memory) are only read while somebody has the page open.
  privacy        nothing here says what is on: no url, title or channel, and nothing leaves the home network. so the
                 page's "save" file can go in a bug report as it is.
"""
import glob
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

FLAG = "nerd-on"
PAGE = Path(__file__).with_name("nerd.html")
KEEP_S = 900.0
COLS = ("ts", "p_ad", "game", "studio", "ad", "covered", "grab_ms", "model_ms", "decide_ms", "temp_c")
# status.json fields the page may show: a list of what is allowed, so a new field never leaks what's on
SAFE = ("ts", "pid", "alive", "health", "detail", "state", "p_ad", "covered", "enabled", "override", "video_t", "paused",
        "why", "heal_actions", "p_frame", "enter", "leave", "debug")
THROTTLE = ((0, "low voltage"), (1, "clock capped"), (2, "throttled"), (3, "too hot"))


# ---------- live.py side ----------

def brain(pipeline, browser=None):
    """what the detector believes right now, in numbers it already has. {} if anything about it is unexpected."""
    try:
        det, out = pipeline.detector, {}
        out["kind"] = type(det).__name__
        a = getattr(det, "alpha", None)
        if a is not None:
            by_class = a.sum(axis=1)
            out["belief"] = [round(float(x), 4) for x in by_class]         # GAME, STUDIO, AD after the filter
            i = int(by_class.argmax())
            out["stretch_s"] = round(float((a[i] * range(a.shape[1])).sum() / max(float(by_class[i]), 1e-9)))
        for k in ("beta", "d_max"):
            if hasattr(det, k):
                out[k] = round(float(getattr(det, k)), 3)
        if hasattr(det, "cw"):
            out["memory_s"] = round(float(det.cw))                         # ctx: how much of this game it has learned
        ms = [getattr(browser, "grab_ms", None), *(getattr(pipeline, "step_ms", None) or (None, None))]
        out["ms"] = [None if m is None else round(float(m), 1) for m in ms]   # grab, model, decide
        return {"debug": out}
    except Exception:
        return {}


# ---------- the pi's own numbers ----------

def _read(path):
    try:
        return Path(path).read_text().strip()
    except (OSError, ValueError):
        return None


def _num(path, scale=1.0):
    try:
        return float(_read(path)) / scale
    except (TypeError, ValueError):
        return None


def temp_c(sysfs="/sys"):
    t = _num(f"{sysfs}/class/thermal/thermal_zone0/temp", 1000)
    return None if t is None else round(t, 1)


class Pi:
    """cpu, memory, heat, power, disk. cpu needs two readings, so the first answer has none. one reading per
    every_s however many pages are open."""

    def __init__(self, folder, proc="/proc", sysfs="/sys", clock=time.monotonic, every_s=1.8, vcgencmd=None):
        self.folder, self.proc, self.sys, self.clock, self.every_s = Path(folder), proc, sysfs, clock, every_s
        self.vcgencmd = shutil.which("vcgencmd") if vcgencmd is None else vcgencmd
        self.lock, self._at, self._last = threading.Lock(), None, {}
        self._cpu, self._procs, self._power, self._power_at = {}, {}, None, None

    def read(self, live_pid=None):
        with self.lock:
            now = self.clock()
            if self._at is None or now - self._at >= self.every_s:
                self._last = self._take(now, live_pid)
                self._at = now
            return self._last

    def _take(self, now, live_pid):
        out = {}
        for name, f in (("cpu", self._cores), ("mem", self._mem), ("temp_c", lambda: temp_c(self.sys)), ("mhz", self._mhz),
                        ("power", lambda: self._throttled(now)), ("disk_free_gb", self._disk), ("up_s", self._up),
                        ("load", lambda: [float(x) for x in _read(f"{self.proc}/loadavg").split()[:3]]),
                        ("model", lambda: (_read(f"{self.proc}/device-tree/model") or "").strip("\0") or None),
                        ("procs", lambda: self._groups(now, live_pid))):
            try:
                out[name] = f()
            except Exception:   # not a pi, or a kernel that says it differently: that number is just missing
                out[name] = None
        return out

    def _cores(self):
        new = {}
        for line in _read(f"{self.proc}/stat").splitlines():
            w = line.split()
            if re.fullmatch(r"cpu\d+", w[0]):
                v = [int(x) for x in w[1:9]]
                new[w[0]] = (sum(v), v[3] + v[4])
        old, self._cpu = self._cpu, new
        if set(old) != set(new):
            return None
        return [round(100 * (1 - (new[c][1] - old[c][1]) / max(new[c][0] - old[c][0], 1))) for c in new]

    def _mem(self):
        kb = {k: int(v.split()[0]) for k, v in (x.split(":") for x in _read(f"{self.proc}/meminfo").splitlines())}
        return {"used_mb": (kb["MemTotal"] - kb["MemAvailable"]) // 1024, "total_mb": kb["MemTotal"] // 1024,
                "swap_mb": (kb.get("SwapTotal", 0) - kb.get("SwapFree", 0)) // 1024}

    def _mhz(self):
        v = _num(f"{self.sys}/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", 1000)
        return None if v is None else round(v)

    def _disk(self):
        return round(shutil.disk_usage(self.folder).free / 1e9, 1)

    def _up(self):
        return round(float(_read(f"{self.proc}/uptime").split()[0]))

    def _throttled(self, now):
        """{"now": [...], "since_boot": [...]}, or None when this machine can't say. asked every 10 s."""
        if self._power_at is not None and now - self._power_at < 10:
            return self._power
        self._power_at, self._power = now, None
        raw = next((_read(p) for p in glob.glob(f"{self.sys}/devices/platform/*/*/get_throttled")), None)
        if raw is None and self.vcgencmd:
            r = subprocess.run([self.vcgencmd, "get_throttled"], capture_output=True, text=True, timeout=2)
            raw = r.stdout.strip().split("=")[-1] if r.returncode == 0 else None
        if raw:
            bits = int(raw, 16)
            self._power = {"now": [t for b, t in THROTTLE if bits >> b & 1],
                           "since_boot": [t for b, t in THROTTLE if bits >> (b + 16) & 1]}
        return self._power

    def _groups(self, now, live_pid):
        """[name, % of one core, MB of its own]: the detector (with its cover), the browser, this remote."""
        tick, page, me = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE"), os.getpid()
        used, mem, new = {}, {}, {}
        for d in os.listdir(self.proc):
            if not d.isdigit():
                continue
            raw = _read(f"{self.proc}/{d}/stat")
            if not raw:
                continue
            comm, rest = raw[raw.index("(") + 1:raw.rindex(")")], raw[raw.rindex(")") + 2:].split()
            pid, parent = int(d), int(rest[1])
            name = ("detector and cover" if live_pid and live_pid in (pid, parent) else "this remote" if pid == me
                    else "browser" if comm.startswith(("chrom", "headless_shell")) else None)
            if name is None:
                continue
            key = (pid, rest[19])                               # + start time: a reused pid is a new process
            new[key] = int(rest[11]) + int(rest[12])
            if key in self._procs.get("t", {}):
                used[name] = used.get(name, 0) + new[key] - self._procs["t"][key]
            sm = (_read(f"{self.proc}/{d}/statm") or "0 0 0").split()
            mem[name] = mem.get(name, 0) + (int(sm[1]) - int(sm[2])) * page / 1e6
        dt = now - self._procs["at"] if self._procs else None
        self._procs = {"at": now, "t": new}
        return [[n, round(100 * used.get(n, 0) / tick / dt) if dt else None, round(mem[n])]
                for n in ("detector and cover", "browser", "this remote") if n in mem]


# ---------- the remote's side ----------

def _no_urls(v):
    return re.sub(r"\w+://\S+", "(link)", v) if isinstance(v, str) else v


def safe(status):
    return {k: _no_urls(status[k]) for k in SAFE if k in status}


class Nerd:
    def __init__(self, state_dir, clock=time.time, pi=None, keep_s=KEEP_S, version=None):
        self.dir, self.clock, self.keep_s = Path(state_dir), clock, keep_s
        self.pi = pi or Pi(self.dir)
        self.version = version or _read(Path(__file__).resolve().parents[1] / "VERSION") or "unknown"
        self.lock = threading.Lock()
        self.rows, self.events, self._prev = deque(), deque(maxlen=60), None

    def on(self):
        return (self.dir / FLAG).exists()

    def set(self, on):
        if on:
            (self.dir / FLAG).touch()
        else:
            (self.dir / FLAG).unlink(missing_ok=True)

    def add(self, s):
        """one status.json sample, about once a second. off = forget everything."""
        with self.lock:
            if not self.on():
                self.rows.clear()
                self.events.clear()
                self._prev = None
                return
            self._note(s)
            ts = s.get("ts")
            if not s.get("alive") or (self.rows and ts <= self.rows[-1][0]):
                return
            frame = s.get("p_frame") or (None, None, None)
            ms = (s.get("debug") or {}).get("ms") or (None, None, None)
            self.rows.append((round(ts, 1), s.get("p_ad"), *frame, bool(s.get("covered")), *ms, temp_c(self.pi.sys)))
            while ts - self.rows[0][0] > self.keep_s:
                self.rows.popleft()

    def _note(self, s):
        alive = bool(s.get("alive"))
        new = {"alive": alive}
        if alive:
            new.update(pid=s.get("pid"), covered=bool(s.get("covered")), health=s.get("health"),
                       enabled=s.get("enabled") is not False)
        old, self._prev = self._prev, {**(self._prev or {}), **new}
        if old is None:
            return
        say = lambda text: self.events.append((round(s["ts"] if alive else self.clock(), 1), text))  # noqa: E731
        if old["alive"] != alive:
            say("Skipper is reporting again" if alive else "Skipper stopped reporting")
        if not alive:
            return
        if old.get("pid") not in (None, new["pid"]):
            say("Skipper restarted")
        if old.get("health") not in (None, new["health"]):
            say(f"Stream: {old['health']} to {new['health']}")
        if old.get("enabled") not in (None, new["enabled"]):
            say("Ad covering switched " + ("on" if new["enabled"] else "off"))
        if old.get("covered") not in (None, new["covered"]):
            p = s.get("p_ad")
            say(("Cover up" if new["covered"] else "Cover down") + f", {s.get('why') or 'detector'}"
                + (f", P(ad) {p:.2f}" if isinstance(p, (int, float)) else ""))

    def view(self, status, since=0.0, labels=None):
        with self.lock:
            rows, events = [r for r in self.rows if r[0] > since], list(self.events)
        return {"now": round(self.clock(), 1), "keep_s": self.keep_s, "cols": COLS, "rows": rows, "events": events,
                "status": safe(status), "pi": self.pi.read(status.get("pid") if status.get("alive") else None),
                "labels": labels, "version": self.version}
