"""the tv remote you already hold: hdmi-cec key presses from the tv -> phone-remote actions.

  python -m adswap.cec_keys [--port 8080] [--state-dir DIR]

when the pi is the tv's input, most tvs forward the remote's arrows, ok, back and play/pause to it over hdmi-cec
(samsung anynet+, lg simplink, sony bravia sync, hisense "cec function"). this listens with `cec-ctl --monitor` and
sends the matching action to the phone remote's own api on loopback (remote.py trusts the box itself), so the tv
remote and the phones do exactly the same things.

which keys arrive differs by tv, and many tvs have cec off out of the box. so it writes what it found to
<state dir>/cec.json ({"device", "tv", "vendor", "keys": {name: count}, "ts"}): the phone shows it in plain words
("your tv remote works with skipper" / "turn on cec in the tv's settings"), and the phone always does everything the
tv remote does. no cec at all = this sits idle and says so; nothing else changes.

it never makes the pi the active source and never sends standby: the tv's input stays the person's choice.
"""
import argparse
import json
import logging
import re
import subprocess
import sys
import time
import urllib.request

from adswap import control as ctl

log = logging.getLogger("adswap.cec_keys")

DEV = "/dev/cec0"
REPEAT_S = 0.45      # a held key repeats; the same key again within this is the same press
# cec ui command codes (hdmi-cec 1.4 table 27) -> remote action. codes, not names: cec-ctl's names vary by version.
KEYMAP = {
    0x00: ("ok", "playpause"),
    0x01: ("up", "now_bar"),
    0x02: ("down", "now_bar"),
    0x03: ("left", "prev_channel"),
    0x04: ("right", "next_channel"),
    0x0D: ("back", "back10"),        # "exit": most tvs send this for their Back key
    0x30: ("channel up", "next_channel"),
    0x31: ("channel down", "prev_channel"),
    0x35: ("info", "now_bar"),
    0x44: ("play", "play"),
    0x45: ("stop", "pause"),
    0x46: ("pause", "pause"),
    0x48: ("rewind", "back10"),
    0x49: ("fast forward", "forward"),
    0x4C: ("skip back", "back10"),
    0x61: ("play/pause", "playpause"),
}
PRESSED = re.compile(r"USER_CONTROL_PRESSED")
UICMD = re.compile(r"ui-cmd:\s*([^()]*?)\s*\(0x([0-9a-fA-F]{1,2})\)")
FROM_TV = re.compile(r"Received from TV\b|\(0 to ")


class Parser:
    """feed cec-ctl --monitor lines; returns the ui command code of each key press from the tv, else None.
    the ui-cmd is on the same line or the next one, depending on the cec-ctl version."""

    def __init__(self):
        self.waiting = False

    def feed(self, line):
        if PRESSED.search(line):
            self.waiting = bool(FROM_TV.search(line)) or "Received" in line
            m = UICMD.search(line)
            if m and self.waiting:
                self.waiting = False
                return int(m.group(2), 16)
            return None
        if self.waiting:
            m = UICMD.search(line)
            if m:
                self.waiting = False
                return int(m.group(2), 16)
            if line.strip() and not line.startswith((" ", "\t")):
                self.waiting = False   # some other message came first
        return None


class Keys:
    """debounce held keys, count what the tv sends, map to actions."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.last, self.counts = clock, (None, -1e9), {}

    def press(self, code):
        """the action for this key press, or None (unknown key, or a repeat of a held key)."""
        now = self.clock()
        name, action = KEYMAP.get(code, (f"key 0x{code:02x}", None))
        repeat = self.last[0] == code and now - self.last[1] < REPEAT_S
        self.last = (code, now)
        if repeat:
            return None
        self.counts[name] = self.counts.get(name, 0) + 1
        return action


def send(action, port, timeout=5):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/action", data=json.dumps({"action": action}).encode(),
                                 headers={"Content-Type": "application/json", "X-Adswap": "1",
                                          "Host": f"localhost:{port}"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def run(args, timeout=5):
    try:
        r = subprocess.run(["cec-ctl", "-d", DEV, *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, r.stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("cec-ctl %s: %s", " ".join(args), e)
        return False, ""


def probe():
    """(device, tv, vendor): is there a cec adapter, does a tv answer on it, and whose."""
    from pathlib import Path
    if not Path(DEV).exists():
        return False, False, None
    ok, _ = run(["--playback", "--osd-name", "Skipper"])
    if not ok:
        return True, False, None
    ok, out = run(["--to", "0", "--give-device-vendor-id"])
    m = re.search(r"vendor-id:\s*\S+\s*\(([^)]+)\)", out)
    return True, ok and "Received" in out, (m.group(1) if m else None)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8080, help="the phone remote's port")
    ap.add_argument("--state-dir")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
    d = ctl.state_dir(a.state_dir)
    keys = Keys()

    def save(device, tv, vendor):
        ctl.write_json(d / "cec.json", {"device": device, "tv": tv, "vendor": vendor, "keys": keys.counts,
                                        "ts": time.time()})

    while True:
        device, tv, vendor = probe()
        save(device, tv, vendor)
        log.info("cec: device=%s tv=%s vendor=%s", device, tv, vendor)
        if not device:
            time.sleep(300)   # no adapter: check again now and then (a different hdmi port, a new cable)
            continue
        p = subprocess.Popen(["cec-ctl", "-d", DEV, "--monitor"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1)
        parser = Parser()
        try:
            for line in p.stdout:
                code = parser.feed(line)
                if code is None:
                    continue
                action = keys.press(code)
                save(device, True, vendor)
                if action is None:
                    continue
                try:
                    r = send(action, a.port)
                    log.info("key 0x%02x -> %s: %s", code, action, r.get("msg") or r.get("error"))
                except Exception as e:   # the remote may be restarting; the next key tries again
                    log.warning("key 0x%02x -> %s failed: %s", code, action, e)
        finally:
            p.kill()
        log.warning("cec-ctl --monitor ended; starting again in 10 s")
        time.sleep(10)


if __name__ == "__main__":
    main()
