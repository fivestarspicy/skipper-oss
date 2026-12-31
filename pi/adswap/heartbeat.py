"""opt-in health ping: tells a monitor you run (an uptime kuma "push" monitor) that this box is alive and healthy.

run once a minute by adswap-heartbeat.timer. it reads live.py's status.json and sends ONE request:

  <push url>?status=up|down&msg=<code> v<version> <temp>C&ping=

and nothing else. the message is built only from the fixed words below, the installed version and the cpu
temperature. it never sends the url, the channel, the title, the video time, the detector's numbers, pictures or
anything else from status.json: whoever runs the monitor learns "box up / healthy or not", never what is on.

codes (status):
  ok           (up)   live.py is running and the stream plays, or the tab is idle on purpose (guide, paused, ended)
  healing      (up)   the stream stalled or errored and the healer is on it, for less than --bad-s
  unhealthy    (down) it has been stalled / errored / without video on a watch page for --bad-s or more
  not_running  (down) live.py is not writing status.json (stopped, crashed, restarting for over --bad-s)
  hot          (up/down as above, appended) the cpu is at 80 C or more, or the pi reports throttling

config: the push url is the first line of ~/.config/skipper/heartbeat.url (install.sh --heartbeat URL writes it),
or --url. no url = do nothing, exit 0. a failed send logs one line and exits 0 (the next minute tries again).
"""
import argparse
import json
import logging
import os
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

from adswap import control

log = logging.getLogger("adswap.heartbeat")

URL_FILE = Path.home() / ".config/skipper/heartbeat.url"
BAD_S = 300.0          # unhealthy this long before the ping says down (the healer fixes most stalls in a minute or two)
HOT_C = 80.0
IDLE_DETAILS = ("not on a watch page", "paused by the user", "ended")
BAD_HEALTH = ("no_video", "stalled", "error_page", "reloading", "hidden")


def classify(status, now, bad_since, bad_s=BAD_S):
    """(status, code, new bad_since) from a read_status() dict. bad_since = when it first looked bad, or None."""
    if not status.get("alive"):
        code = "not_running"
    else:
        health, detail = status.get("health"), status.get("detail") or ""
        if health in BAD_HEALTH and detail not in IDLE_DETAILS:
            code = "unhealthy"
        else:
            return "up", "ok", None
    bad_since = now if bad_since is None else bad_since
    if now - bad_since < bad_s:
        return "up", ("healing" if code == "unhealthy" else "ok"), bad_since
    return "down", code, bad_since


def cpu_temp_c(path="/sys/class/thermal/thermal_zone0/temp"):
    try:
        return int(Path(path).read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def throttled(run=subprocess.run):
    """True if `vcgencmd get_throttled` reports throttling now (bit 2) or under-voltage now (bit 0)."""
    try:
        out = run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3).stdout
        return bool(int(out.strip().split("=")[1], 16) & 0b101)
    except Exception:
        return False


def version(box=None):
    p = Path(box or Path(__file__).resolve().parents[1]) / "VERSION"
    try:
        v = p.read_text().split()[0]
    except (OSError, IndexError):
        return "unknown"
    return "".join(c for c in v if c.isalnum() or c in ".-_")[:40] or "unknown"


def build_url(push_url, status, code, ver, temp, hot):
    """the push url with only our fields. any query the monitor put in the url is replaced, not kept."""
    msg = f"{code}{' hot' if hot else ''} v{ver}" + (f" {temp:.0f}C" if temp is not None else "")
    u = urllib.parse.urlsplit(push_url)
    q = urllib.parse.urlencode({"status": status, "msg": msg, "ping": ""})
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, q, ""))


def read_url(arg=None, path=None):
    path = URL_FILE if path is None else path
    if arg:
        url = arg
    else:
        try:
            url = Path(path).read_text().splitlines()[0].strip()
        except (OSError, IndexError):
            return None
    if not url.startswith(("https://", "http://")):
        log.error("heartbeat url must start with http:// or https:// (got %r)", url[:20])
        return None
    return url


def once(push_url, state_dir, now=None, bad_s=BAD_S, send=None, temp=None, hot=None, ver=None):
    """one ping. returns the url it sent (for tests and --dry-run), or None if there was nothing to do."""
    now = time.time() if now is None else now
    d = Path(state_dir)
    mem_path = d / "heartbeat.json"
    mem = control.read_json(mem_path, {}) or {}
    st, code, bad_since = classify(control.read_status(d, now=now), now, mem.get("bad_since"), bad_s)
    try:
        d.mkdir(parents=True, exist_ok=True)
        control.write_json(mem_path, {"bad_since": bad_since})
    except OSError as e:
        log.warning("cannot remember health between pings: %s", e)
    temp = cpu_temp_c() if temp is None else temp
    hot = (throttled() or (temp is not None and temp >= HOT_C)) if hot is None else hot
    url = build_url(push_url, st, code, ver or version(), temp, hot)
    if send is not None:
        send(url)
    return url


def http_get(url, timeout=10.0):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "skipper-heartbeat"}),
                                timeout=timeout) as r:
        r.read(256)


def main(argv=None):
    ap = argparse.ArgumentParser(description="send one health ping (see the module docstring for what is sent)")
    ap.add_argument("--url", help=f"push url (default: first line of {URL_FILE})")
    ap.add_argument("--state-dir", default=os.environ.get("ADSWAP_STATE_DIR") or str(Path.home() / ".local/state/adswap"))
    ap.add_argument("--bad-s", type=float, default=BAD_S, help="seconds unhealthy before reporting down")
    ap.add_argument("--dry-run", action="store_true", help="print the request instead of sending it")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    url = read_url(a.url)
    if url is None:
        return 0
    try:
        sent = once(url, a.state_dir, bad_s=a.bad_s, send=None if a.dry_run else http_get)
    except Exception as e:   # never fail the unit for a network blip: the next minute tries again
        log.warning("health ping failed: %s: %s", type(e).__name__, str(e)[:120])
        return 0
    if a.dry_run:
        print(sent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
