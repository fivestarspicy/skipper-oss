"""the phone remote's "Get help": a short report about this box, for the person to read and post on github themselves.

  python -m adswap.helpreport        print it

nothing is sent from here. the page shows the text first; github gets it only when the person opens the form.

everyone can read a github issue, so this doesn't take a log and try to clean it. it can only say two kinds of things:

  facts    version, pi model, how hot it is ... each one has to match its own strict pattern (FACTS), or it's left out
  errors   a log line is looked up among the messages written in skipper's own source, and the *source's* text is what
           goes in, with "…" where the values were. from a crash: the kind of error, and where in skipper's code. a line
           that isn't in the source is only counted

so a channel, an address, an account, a wi-fi name or a token can't get in: there is no path from a value in a log to
the report. tests/test_helpreport.py tries.
"""
import ast
import builtins
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode

from adswap import control as ctl
from adswap import nerd, preflight

log = logging.getLogger("adswap.helpreport")

BOX = Path(__file__).resolve().parents[1]
CARD_DIR = Path("/run/skipper")          # there on the sd card image (skipper_setup.py)
NEW_ISSUE = "https://github.com/fivestarspicy/skipper-oss/issues/new"
FORM = "get-help.yml"                    # .github/ISSUE_TEMPLATE; its fields are filled in by id
UNITS = ("adswap-live.service", "adswap-chromium.service", "adswap-remote.service", "adswap-update.service")
LOG_UNITS = ("adswap-live.service", "adswap-remote.service", "adswap-update.service")   # not chromium's: that log has addresses
SINCE_S = 24 * 3600
MAX_ERRORS = 8
TAIL_BYTES = 2_000_000

# what each fact may look like. anything else becomes "unknown": a value nobody thought of is not worth a leak
FACTS = {
    "Skipper": r"v?\d{1,3}\.\d{1,3}\.\d{1,3}(-\d{1,5}-g[0-9a-f]{7,40})?(-dirty)?|main-[0-9a-f]{7,40}|[0-9a-f]{7,40}(-dirty)?",
    "Pi": r"Raspberry Pi (\d{1,3}|Compute Module \d|Zero 2 W)( Model [AB]( Plus)?| Plus| Lite)?( Rev \d\.\d)?(, \d{1,3} GB)?|not a Raspberry Pi",
    "System": r"(Debian|Raspberry Pi OS) \d{1,2}|Ubuntu \d\d\.\d\d|another Linux",
    "Installed": r"SD card image|added to a Pi",
    "Screen": r"connected|none connected",
    "Heat and power": r"\d{1,3} °C(, (low voltage|clock capped|throttled|too hot)( earlier)?)*",
    "Free disk": r"\d{1,5} GB",
    "Skipper is": r"(running|not running)(, switched off)?(, (ok|starting|no video|hidden|stalled|error page|reloading))?",
    "YouTube TV": r"signed in|not signed in|not open|Chromium isn't answering",
    "Last update": r"(up to date|updated|rolled back|failed|skipped|interrupted)(, (today|yesterday|\d{1,4} days ago))?",
}
WAITING = "waiting until nothing is playing"     # the nightly update exits with 75 then, and systemd tries again
_UNIT = WAITING + r"|(active|inactive|failed|activating|deactivating)(, restarts: \d{1,6})?(, (exit-code|signal|timeout|watchdog|core-dump|oom-kill|start-limit-hit|resources))?"


def fact(name, value):
    value = str(value) if value is not None else ""
    return value if re.fullmatch(FACTS[name], value) else "unknown"


# ------------------------------------------------------------------ errors

KNOWN_EXC = {n for n, v in vars(builtins).items() if isinstance(v, type) and issubclass(v, BaseException)
             and n not in ("Exception", "BaseException") and not n.endswith("Warning")} | {
    "TimeoutExpired", "CalledProcessError", "JSONDecodeError", "URLError", "HTTPError", "RemoteDisconnected",
    "IncompleteRead", "WebSocketException", "WebSocketTimeoutException", "WebSocketConnectionClosedException",
    "WebSocketBadStatusException", "WebSocketAddressException", "gaierror", "SSLError", "SSLCertVerificationError",
    "BadZipFile", "TarError", "ReadError"}
_SPEC = re.compile(r"%(?:%|[-+ #0]*\d*(?:\.\d+)?[sdrfgxi])")
_HEAD = re.compile(r"(?:\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[.,]\d{3} )?(WARNING|ERROR|CRITICAL|INFO|DEBUG) (?:adswap\.\w+ )?(.*)", re.S)
_FRAME = re.compile(r'\s+File "[^"]*/adswap/(\w+)\.py", line (\d{1,6}), in (\w+|<module>)')
_RAISED = re.compile(r"(?:\w+\.)*(\w+)(?::.*)?", re.S)


def _fits(fixed, text):
    """text = the fixed parts in order, with anything between them. no regex: a long odd line can't make it slow."""
    if len(fixed) == 1:
        return text == fixed[0]
    if len(text) < len(fixed[0]) + len(fixed[-1]) or not text.startswith(fixed[0]) or not text.endswith(fixed[-1]):
        return False
    at, end = len(fixed[0]), len(text) - len(fixed[-1])
    for part in fixed[1:-1]:
        i = text.find(part, at, end)
        if i < 0:
            return False
        at = i + len(part)
    return True


class Source:
    """the messages, and the functions, written in skipper's own code."""

    def __init__(self, folder=None):
        self.messages, self.reasons, self.places = [], set(), {}
        for p in sorted(Path(folder or Path(__file__).parent).glob("*.py")):
            try:
                text = p.read_text()
                tree = ast.parse(text)
            except (OSError, ValueError, SyntaxError):
                continue
            names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            self.places[p.stem] = (len(text.splitlines()), names | {"<module>"})
            for call in ast.walk(tree):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.args
                        and call.func.attr in ("warning", "error", "exception", "critical")
                        and isinstance(call.func.value, ast.Name) and call.func.value.id == "log"):
                    self._add(call.args[0])
            for x in ast.walk(tree):                  # raise RuntimeError("the guide came back empty"): says why
                if isinstance(x, ast.Raise) and isinstance(x.exc, ast.Call) and x.exc.args:
                    a = x.exc.args[0]
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and len(a.value) >= 12:
                        self.reasons.add(a.value)
        self.messages.sort(key=lambda m: -m[0])       # the most of our own words first, so "%s failed" can't win early

    def _add(self, arg):
        if isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Mod):    # log.error("..." % (...))
            arg = arg.left
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return
        parts, specs = _SPEC.split(arg.value), _SPEC.findall(arg.value)
        ours = sum(len(re.findall(r"[A-Za-z]", p)) for p in parts)
        if ours < 8:                                  # "%s" would match everything and say nothing
            return
        fixed = [parts[0]]                            # the text between the values
        for spec, part in zip(specs, parts[1:]):
            if spec == "%%":
                fixed[-1] += "%" + part
            else:
                fixed.append(part)
        self.messages.append((ours, fixed, "…".join(fixed).strip()))

    def message(self, text):
        text = re.sub(r" \[\d+ similar suppressed\]$", "", text)
        return next((shown for _, fixed, shown in self.messages if _fits(fixed, text)), None)

    def reason(self, text):
        return next((r for r in sorted(self.reasons, key=len, reverse=True) if r in text), None)

    def place(self, module, line, func):
        n, names = self.places.get(module, (0, ()))
        return f"{module}.py line {int(line)}, {func}" if 0 < int(line) <= n and func in names else None


def kinds(text):
    """the kinds of error named in a line: words from KNOWN_EXC, nothing else."""
    out = []
    for w in re.findall(r"(?<![\w@/.-])[A-Za-z]+(?![\w@/-])", text):
        if w in KNOWN_EXC and w not in out:
            out.append(w)
    return out[:2]


def errors(entries, source):
    """entries: [(when, unit, line)], oldest first -> ([[count, last when, sentence]] newest first, lines not known)."""
    seen, unknown, crash = {}, 0, {}

    def add(when, sentence):
        e = seen.setdefault(sentence, [0, when, sentence])
        e[0], e[1] = e[0] + 1, max(e[1], when)

    for when, unit, line in entries:
        if line.startswith("Traceback (most recent call last)"):
            crash[unit] = []
            continue
        if unit in crash:
            m = _FRAME.match(line)
            if m:
                crash[unit].append(source.place(*m.groups()))
                continue
            if not line.strip() or line[0] in " \t":
                continue
            m, where = _RAISED.fullmatch(line), [p for p in crash.pop(unit) if p]
            kind, why = m.group(1) if m and m.group(1) in KNOWN_EXC else "An error", source.reason(line)
            add(when, "crash: " + kind + (" at " + where[-1] if where else " outside Skipper's own code") + (f": {why}" if why else ""))
            if m and not _HEAD.fullmatch(line):
                continue
        m = _HEAD.fullmatch(line)
        if not m or m.group(1) in ("INFO", "DEBUG"):
            continue
        said = source.message(m.group(2))
        if said is None:
            unknown += 1
            continue
        why = source.reason(m.group(2))
        k = kinds(m.group(2)) + ([why] if why and why not in said else [])
        add(when, said + (f" ({', '.join(k)})" if k else ""))
    return sorted(seen.values(), key=lambda e: -e[1]), unknown


def journal(run=subprocess.run, since_s=SINCE_S):
    """warnings and errors of the last day: [(when, unit, line)], or None if the journal can't be read."""
    match = [x for u in LOG_UNITS for x in (f"_SYSTEMD_USER_UNIT={u}", "+")][:-1]
    try:
        # by field, not --user: with a journal kept in memory (raspberry pi os) there are no per-user files
        p = run(["journalctl", "-q", "--no-pager", "-o", "json", "--output-fields=MESSAGE,_SYSTEMD_USER_UNIT",
                 "--since", f"-{int(since_s)}s", "-r", "-n", "3000", "-g",
                 r'^(\S+ (\S+ )?)?(WARNING|ERROR|CRITICAL) |^Traceback|^\s+File "|^[\w.]+(:|$)', *match],
                capture_output=True, text=True, errors="replace", timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    out = []
    for row in p.stdout.splitlines():
        try:
            j = json.loads(row)
            if isinstance(j["MESSAGE"], str):
                out.append((int(j["__REALTIME_TIMESTAMP"]) / 1e6, str(j.get("_SYSTEMD_USER_UNIT")), j["MESSAGE"]))
        except (ValueError, KeyError, TypeError):
            continue
    return out[::-1] or None       # -r: newest first, always. without it, whether -g with -n turns it round depends on the version


def live_log(state_dir, now, since_s=SINCE_S):
    """the end of live.log, for when there is no journal. None if it isn't there."""
    try:
        with open(Path(state_dir) / "live.log", "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    out, when = [], 0.0
    for line in lines:
        m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.\d{3} ", line)
        if m:
            try:
                when = time.mktime(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OverflowError):
                pass
        if now - when <= since_s:
            out.append((when, "live.log", line))
    return out


def ago(s):
    return "in the last 10 minutes" if s < 600 else "in the last hour" if s < 3600 else "in the last day"


# ------------------------------------------------------------------ facts

def _pi(root):
    model, gb = preflight.pi_model(root), preflight.mem_gb(root)
    if not model:
        return "not a Raspberry Pi"
    sizes = (1, 2, 4, 8, 16, 32)                       # the kernel keeps some: 7.9 is an 8 GB pi
    return model + (f", {next((s for s in sizes if gb <= s), 64)} GB" if gb else "")


def _system(root):
    r = preflight.os_release(root)
    name = {"debian": "Debian", "raspbian": "Raspberry Pi OS", "ubuntu": "Ubuntu"}.get(r.get("ID", ""))
    return f"{name} {r.get('VERSION_ID', '')}" if name else "another Linux"


def _heat(stats):
    s = stats.read()
    if s.get("temp_c") is None:
        return None
    power = s.get("power") or {}
    now = power.get("now") or []
    return ", ".join([f"{round(s['temp_c'])} °C", *now, *(p + " earlier" for p in power.get("since_boot") or [] if p not in now)])


def _skipper(state_dir, now=None):      # the clock when it reads: a status written after the report began is fresh
    s, c = ctl.read_status(state_dir, now=now), ctl.read_control(state_dir, now=now)
    return (("running" if s["alive"] else "not running") + ("" if c["enabled"] else ", switched off")
            + (f", {str(s.get('health')).replace('_', ' ')}" if s["alive"] and s.get("health") else ""))


def _youtube(playing):
    page, err = playing()
    if err:
        return "Chromium isn't answering" if "chromium running" in err else "not open"
    url = str((page or {}).get("url") or "")
    if url.startswith(("https://tv.youtube.com/welcome", "https://accounts.google.com/")):
        return "not signed in"
    return "signed in" if url.startswith("https://tv.youtube.com/") else "not open"


def _update(state_dir, now):
    u = ctl.read_json(Path(state_dir) / "update.json") or {}
    ts = u.get("ts")
    days = int((now - ts) // 86400) if isinstance(ts, (int, float)) and 0 <= now - ts else None
    when = "" if days is None else ", " + {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")
    return str(u.get("result")).replace("_", " ") + when


def units(run=subprocess.run):
    """[(short name, how it is)] for skipper's own services."""
    out = []
    for u in UNITS:
        p = run(["systemctl", "--user", "show", u, "-p", "ActiveState,NRestarts,Result,ExecMainStatus"], capture_output=True, text=True, timeout=5)
        d = dict(ln.split("=", 1) for ln in p.stdout.splitlines() if "=" in ln)
        s = d.get("ActiveState", "")
        if d.get("NRestarts", "0") != "0":
            s += f", restarts: {d['NRestarts']}"
        if d.get("Result", "success") != "success":
            s += f", {d['Result']}"
        if u == "adswap-update.service" and d.get("ExecMainStatus") == "75":
            s = WAITING
        out.append((u[len("adswap-"):-len(".service")], s if re.fullmatch(_UNIT, s) else "unknown"))
    return out


def build(state_dir, playing=None, now=None, run=subprocess.run, root="/", box=BOX, card=None, stats=None, source=None):
    """the report. never raises: a part that fails is "unknown", because this is for when things are broken."""
    fixed, now = now, time.time() if now is None else now      # fixed: tests
    stats = stats or nerd.Pi(state_dir)

    def ask(fn, *a):
        try:
            return fn(*a)
        except Exception as e:
            log.info("help report: %s", type(e).__name__)
            return None

    answers = {
        "Skipper": ask(lambda: (Path(box) / "VERSION").read_text().split()[0]),
        "Pi": ask(_pi, root),
        "System": ask(_system, root),
        "Installed": "SD card image" if (CARD_DIR.is_dir() if card is None else card) else "added to a Pi",
        "Screen": ask(lambda: "connected" if preflight.connected_screens(root) else "none connected"),
        "Heat and power": ask(_heat, stats),
        "Free disk": ask(lambda: f"{int(stats.read()['disk_free_gb'])} GB"),
        "Skipper is": ask(_skipper, state_dir, fixed),
        "YouTube TV": ask(_youtube, playing) if playing else None,
        "Last update": ask(_update, state_dir, now),
    }
    lines = [f"{k}: {fact(k, v)}" for k, v in answers.items()]
    lines += ["", "Services"] + ["  " + n + ": " + s for n, s in ask(units, run) or [("all", "unknown")]]
    lines += ["", "Errors in the last day"]
    entries = ask(journal, run)
    if entries is None:
        entries = ask(live_log, state_dir, now)
    found = ask(errors, entries, source or Source()) if entries is not None else None
    if found is None:
        lines.append("  Skipper's log couldn't be read")
    else:
        rows, unknown = found
        for n, when, said in rows[:MAX_ERRORS]:
            lines.append(f"  {n}x, {ago(now - when)}: {said[:220]}")
        more = len(rows) - MAX_ERRORS
        if more > 0:
            lines.append(f"  and {more} other kinds")
        if unknown:
            lines.append(f"  {unknown} lines this version doesn't know")
        if not rows and not unknown:
            lines.append("  none")
    return "\n".join(lines)


def issue_url(text):
    """github's form with the report filled in. opening it shows the form; only the person can post it."""
    return NEW_ISSUE + "?" + urlencode({"template": FORM, "report": text})


if __name__ == "__main__":
    print(build(ctl.state_dir()))
