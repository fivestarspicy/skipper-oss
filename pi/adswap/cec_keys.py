"""the tv remote you already hold: hdmi-cec key presses from the tv -> phone-remote actions.

  python -m adswap.cec_keys [--port 8080] [--state-dir DIR]

when the pi is the tv's input, most tvs forward the remote's arrows, ok, back and play/pause to it over hdmi-cec
(samsung anynet+, lg simplink, sony bravia sync, hisense "cec function"). this listens with
`cec-ctl --wait-for-msgs` (no root needed) on the adapter the tv is on (a pi 5 has one per hdmi port) and sends the
matching action to the phone remote's own api on loopback (remote.py trusts the box itself), so the tv remote and
the phones do exactly the same things.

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

DEV = None           # the adapter the tv is on: found by find_dev() (a pi 5 has two, one per hdmi port)
REPEAT_S = 0.45      # a held key repeats with no release in between; quick taps each end in a release
RELEASE = -1         # Parser.feed's answer for USER_CONTROL_RELEASED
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
RELEASED = re.compile(r"USER_CONTROL_RELEASED")
UICMD = re.compile(r"ui-cmd:\s*([^()]*?)\s*\(0x([0-9a-fA-F]{1,2})\)")
FROM_TV = re.compile(r"Received from TV\b|\(0 to ")


class Parser:
    """feed cec-ctl --monitor lines; returns the ui command code of each key press from the tv, else None.
    the ui-cmd is on the same line or the next one, depending on the cec-ctl version."""

    def __init__(self):
        self.waiting = False

    def feed(self, line):
        if RELEASED.search(line) and "Received" in line:
            self.waiting = False
            return RELEASE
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


def reply_for(line, phys):
    """what a playback device must answer so the tv treats it as the one being watched (many tvs, hisense among them,
    only forward their remote after this). only ever answers the tv's own questions: never takes the input on its own.
    returns cec-ctl args, or None."""
    if "Received" not in line:
        return None
    if "SET_STREAM_PATH" in line or "ROUTING_CHANGE" in line or "REQUEST_ACTIVE_SOURCE" in line:
        return ("stream", phys)          # resolved by the caller: answer only if the tv picked our port
    if "MENU_REQUEST" in line:
        return ["--to", "0", "--menu-status", "menu-state=activated"]
    if "GIVE_DEVICE_POWER_STATUS" in line:
        return ["--to", "0", "--report-power-status", "pwr-state=on"]
    return None


PHYS = re.compile(r"phys-addr:\s*([0-9a-f.]+)|new-phys-addr:\s*([0-9a-f.]+)")


class Keys:
    """debounce held keys, count what the tv sends, map to actions."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.last, self.counts = clock, (None, -1e9), {}

    def release(self):
        """the key came up: the next press is a new one, however soon (quick taps on fast-forward)."""
        self.last = (None, -1e9)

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


def find_dev(devs=None, run_=None):
    """the /dev/cec* whose port has a real physical address (a tv on the other end), else the first one, else None.
    a pi 5 has /dev/cec0 and /dev/cec1, one per hdmi port; the unused port reports f.f.f.f."""
    import glob
    devs = sorted(devs if devs is not None else glob.glob("/dev/cec[0-9]*"))
    run_ = run_ or (lambda d: subprocess.run(["cec-ctl", "-d", d], capture_output=True, text=True, timeout=5).stdout)
    for d in devs:
        try:
            out = run_(d)
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", out)
        if m and m.group(1) != "f.f.f.f":
            return d
    return devs[0] if devs else None


def run(args, timeout=5):
    try:
        r = subprocess.run(["cec-ctl", "-d", DEV, *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, r.stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("cec-ctl %s: %s", " ".join(args), e)
        return False, ""


def my_phys():
    ok, out = run([])
    m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", out)
    return m.group(1) if m else None


def probe():
    """(device, tv, vendor): is there a cec adapter, does a tv answer on it, and whose (many tvs never say)."""
    global DEV
    DEV = find_dev()
    if DEV is None:
        return False, False, None
    ok, _ = run(["--playback", "--osd-name", "Skipper"])
    if not ok:
        return True, False, None
    # a tv that answers anything is there; hisense, for one, ignores the vendor query but reports its power state
    _, out = run(["--to", "0", "--give-device-power-status"])
    tv = "Received" in out or "REPORT_POWER_STATUS" in out
    _, out = run(["--to", "0", "--give-device-vendor-id"])
    m = re.search(r"vendor-id:\s*\S+\s*\(([^)]+)\)", out)
    return True, tv or bool(m), (m.group(1) if m else None)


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
        # --wait-for-msgs: the messages sent to our own logical address, as a normal user. (--monitor sees all
        # traffic but needs root / CAP_NET_ADMIN, which this unit does not have.)
        p = subprocess.Popen(["cec-ctl", "-d", DEV, "--wait-for-msgs"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
        parser = Parser()
        phys = my_phys()
        pending = None   # a SET_STREAM_PATH whose address is on the next line
        try:
            for line in p.stdout:
                if pending is not None:
                    m = PHYS.search(line)
                    if m:
                        if (m.group(1) or m.group(2)) == phys:
                            run(["--to", "0", "--active-source", f"phys-addr={phys}"])
                            run(["--to", "0", "--menu-status", "menu-state=activated"])
                            log.info("the tv picked our input: answered as the active source")
                        pending = None
                    elif line.strip() and not line.startswith((" ", "\t")):
                        pending = None
                r = reply_for(line, phys)
                if isinstance(r, tuple):
                    if "REQUEST_ACTIVE_SOURCE" in line:
                        pass   # only the device on screen answers; we answer through SET_STREAM_PATH instead
                    else:
                        pending = r
                elif r:
                    run(r)
                code = parser.feed(line)
                if code == RELEASE:
                    keys.release()
                    continue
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
