#!/usr/bin/env python3
"""skipper first-time setup, on the prebuilt sd card image, and the way back in afterwards. runs as root
(skipper-setup.service).

what the person sees, with nothing but a tv, a phone and the box:

  1. the tv shows "join Skipper-ab12" with a wi-fi qr code. the phone joins that hotspot (password on the tv) and the
     captive portal pops up with this box's setup page: pick the home wi-fi, type its password.
     (a network cable, or wi-fi set up in raspberry pi imager, skips this step.)
  2. the box leaves the hotspot and joins the home wi-fi. the tv says so, or says what went wrong and brings the
     hotspot back so the phone can try again.
  3. the tv shows a second qr code: the phone (now on the home wi-fi) opens the sign-in helper. the phone is the tv's
     mouse (tvpointer.py): drag to move the pointer, tap to click. click in a box, and the phone's keyboard comes up:
     what they type shows up on the tv letter by letter. or, if they'd rather, they pick the letters on a keyboard on
     the tv (tvkeys.py), and it's never on the phone. or tap a live picture of the tv. a usb keyboard and mouse work too.
  4. once youtube tv is signed in, setup is done: skipper's own units are enabled and this server goes away.

after that, nobody should need a keyboard, or a link they lost (class Care, on every start):

  - a small card on the tv shows the phone remote's qr code for two minutes. so "unplug it and plug it back in" always
    brings the remote back, on any phone.
  - no network for 3 minutes after a start (new router, new wi-fi password, moved house): step 1 comes back on the tv.
    the saved wi-fi is tried again every few minutes, in case the router was only slow.
  - youtube tv is signed out: the card shows the sign-in helper's qr code (step 3) until it's signed in again.
port 80 only answers during those last two.

no shared secrets: the hotspot password and the sign-in link's code are made fresh on every start, the box's login
password and ssh host keys by the first-boot script (firstboot). only three kinds of client get in:

  - the tv itself (127.0.0.1): the tv page, which shows the hotspot password and the sign-in qr code
  - phones on the hotspot (10.42.0.0/24): they needed the password from the tv to get there
  - phones on the home network that opened the link from the tv's qr code. the link ends in a random code after a #,
    which browsers never send over the network; the page and the box both make their keys from it (class Seal), and
    everything between them is encrypted: what's typed, the picture of the tv, the admin password.

stdlib only, plus python3-qrcode (qr codes), python3-websocket (chromium devtools for the sign-in helper) and
python3-nacl (the encryption; the phone's half is web/nacl.js).
  python3 skipper_setup.py [--port 80] [--state /var/lib/skipper]
"""
import argparse
import base64
import binascii
import hashlib
import http.server
import ipaddress
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from tvpointer import Pointer

log = logging.getLogger("skipper-setup")

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
USER = "skipper"
HOTSPOT_CON = "skipper-setup-hotspot"
HOTSPOT_IP = "10.42.0.1"
HOTSPOT_NET = ipaddress.ip_network("10.42.0.0/24")
DEVTOOLS = "http://127.0.0.1:9222"
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i: read off a tv, typed on a phone
BOOT_WAIT_S = 40          # how long to give an existing connection (cable, imager wi-fi) to come up
ONLINE_WAIT_S = 30        # after joining a wi-fi, how long to wait for a route + dns
SIGNIN_TIMEOUT_S = 3 * 3600
LINGER_S = 30 * 60        # after setup, keep serving the "you're done" page and the helper this long
TV_GRACE_S = 120          # after a start, how long the tv page gets to show up before the plain-text fallback
TV_SEEN_S = 30            # the tv page asks for /api/tv every second; quiet for this long = it isn't up
TV_TEXT_EVERY_S = 15      # rewrite the text this often: a login screen that keeps restarting clears it
RESCUE_WAIT_S = 180       # after a start, how long the saved network gets before the tv offers the wi-fi step again
RETRY_SAVED_S = 300       # while it does, and no phone is using the page: try the saved wi-fi again this often
CARE_EVERY_S = 5
ASKING_S = 300            # signed in, but youtube tv shows something else than its home: go on anyway after this long
SIGNED_OUT_S = 60         # the tv has to sit on the signed-out page this long before we say so
CARD_S = 120              # how long the remote's qr code stays on the tv after a start
WIDEVINE_S = 120          # how long a fresh chromium gets to download its copy protection module
CARD_MIN_S = 20           # at first setup it stays at least this long, even if a channel is on already
TOLD_S = 10               # "you're all set", once a channel is on
PHONE_QUIET_S = 20        # the phone page asks every 1.5 s; quiet for this long = nobody has it open
KEYS_QUIET_S = 5          # the keyboard on the tv asks twice a second; quiet for this long = it isn't running
PASSWORD_S = 60           # the admin password on the tv, after someone asks for it on the remote
CARD_FILE = "/run/skipper/card.json"   # RuntimeDirectory= of skipper-setup.service
REMOTE_PORT = 8080
# the remote (user skipper) touches this to ask for the password on the tv. root only ever looks at its date.
ASK_FILE = f"/home/{USER}/.local/state/adswap/show-password"
PHASES = ("starting", "no-network", "wifi", "connecting", "online", "signin", "done")
USER_UNITS = ("adswap-chromium.service", "adswap-live.service", "adswap-remote.service")


def code(groups=3, n=4, rand=secrets.choice):
    """'k7mp-3xqz-9tdw': ~59 bits for 3 groups, easy to read off a tv and type on a phone."""
    return "-".join("".join(rand(ALPHABET) for _ in range(n)) for _ in range(groups))


# ---------------------------------------------------------------- nmcli

def split_terse(line):
    """one line of `nmcli -t` output: fields split on ':', with '\\:' and '\\\\' escaped."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def parse_scan(text, skip_prefix="Skipper-"):
    """`nmcli -t -f SSID,SIGNAL,SECURITY dev wifi list` -> one entry per name, strongest first."""
    best = {}
    for line in text.splitlines():
        f = split_terse(line)
        if len(f) < 3:
            continue
        ssid, sig, sec = f[0], f[1], f[2].strip()
        if not ssid or (skip_prefix and ssid.startswith(skip_prefix)):
            continue
        try:
            sig = int(sig)
        except ValueError:
            sig = 0
        sec = "" if sec in ("", "--") else sec
        net = {"ssid": ssid, "signal": sig, "secure": bool(sec), "security": sec,
               "enterprise": "802.1X" in sec}
        if ssid not in best or sig > best[ssid]["signal"]:
            best[ssid] = net
    return sorted(best.values(), key=lambda n: (-n["signal"], n["ssid"].lower()))


def key_mgmt(security, has_password):
    """the keyfile key-mgmt for a scanned network ('WPA2', 'WPA1 WPA2', 'WPA3', '' ...). None = open."""
    sec = security or ""
    if not sec:
        return "wpa-psk" if has_password else None   # hidden network typed by hand: trust the password field
    if "WPA3" in sec and "WPA2" not in sec and "WPA1" not in sec:
        return "sae"
    return "wpa-psk"


def keyfile_escape(s):
    """a value for a glib key file (networkmanager's keyfile format)."""
    s = s.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    if s.startswith(" "):
        s = "\\s" + s[1:]
    return s


def wifi_keyfile(ssid, password, security, hidden, dev, con_uuid):
    """a networkmanager keyfile for the home wi-fi. written straight to disk (root, 0600), so the password never
    shows up on a command line (ps) and stays saved for the next boot."""
    km = key_mgmt(security, bool(password))
    lines = ["[connection]", f"id={keyfile_escape(ssid)}", f"uuid={con_uuid}", "type=wifi", "autoconnect=true",
             "autoconnect-priority=10", f"interface-name={dev}", "",
             "[wifi]", "mode=infrastructure",
             # the ssid as bytes: any name round-trips, whatever characters it has
             "ssid=" + "".join(f"{b};" for b in ssid.encode("utf-8"))]
    if hidden:
        lines.append("hidden=true")
    if km:
        lines += ["", "[wifi-security]", f"key-mgmt={km}", f"psk={keyfile_escape(password)}"]
    lines += ["", "[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""]
    return "\n".join(lines)


def friendly_error(ssid, err):
    e = (err or "").lower()
    if "secrets were required" in e or "802-1x" in e or "psk" in e or "password" in e or "auth" in e:
        return f"That password didn't work for “{ssid}”. Check it and try again."
    if "no network with ssid" in e or "not found" in e or "timeout" in e or "timed out" in e:
        return f"Couldn't reach “{ssid}”. Is the box close enough to your router?"
    if "no internet" in e:
        return f"Joined “{ssid}”, but it has no internet right now."
    return f"Couldn't connect to “{ssid}”. Try again, or pick another network."


def run_cmd(argv, timeout=60):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as e:
        return 127, "", str(e)


class Net:
    """networkmanager, through nmcli. `run` is swappable for tests."""

    def __init__(self, run=run_cmd, conn_dir="/etc/NetworkManager/system-connections", resolve=socket.getaddrinfo):
        self.run = run
        self.conn_dir = Path(conn_dir)
        self.resolve = resolve

    def nm(self, *args, timeout=60):
        return self.run(["nmcli", *args], timeout=timeout)

    def wifi_dev(self):
        self.nm("radio", "wifi", "on", timeout=10)
        _, out, _ = self.nm("-t", "-f", "DEVICE,TYPE", "device", timeout=10)
        for line in out.splitlines():
            f = split_terse(line)
            if len(f) >= 2 and f[1] == "wifi":
                return f[0]
        return None

    def online(self):
        rc, out, _ = self.run(["ip", "-4", "route", "show", "default"], timeout=5)
        if rc != 0 or not out.strip():
            return False
        try:
            self.resolve("tv.youtube.com", 443)
            return True
        except OSError:
            return False

    def link(self):
        """on some network, even if the internet behind it is down (then the wi-fi settings aren't the problem)."""
        rc, out, _ = self.run(["ip", "-4", "route", "show", "default"], timeout=5)
        return rc == 0 and bool(out.strip())

    def wait_link(self, secs):
        return self.wait_online(secs, check=self.link)

    def reconnect(self, dev):
        """try the saved wi-fi now. networkmanager gives up on a network after a few tries by itself."""
        self.nm("--wait", "45", "device", "connect", dev, timeout=60)

    def wait_online(self, secs, sleep=time.sleep, clock=time.monotonic, check=None):
        end = clock() + secs
        while True:
            if (check or self.online)():
                return True
            if clock() >= end:
                return False
            sleep(2)

    def lan_ip(self):
        _, out, _ = self.run(["ip", "-4", "route", "get", "1.1.1.1"], timeout=5)
        m = re.search(r"\bsrc (\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else ""

    def connection(self):
        """what the box is online through: ('wifi', 'Home') / ('ethernet', '') / ('', '')."""
        _, out, _ = self.nm("-t", "-f", "NAME,TYPE", "connection", "show", "--active", timeout=10)
        kind, name = "", ""
        for line in out.splitlines():
            f = split_terse(line)
            if len(f) < 2 or f[0] == HOTSPOT_CON:
                continue
            if f[1] in ("802-3-ethernet", "ethernet"):
                return "ethernet", ""
            if f[1] in ("802-11-wireless", "wifi") and not kind:
                kind, name = "wifi", f[0]
        return kind, name

    def scan(self, dev):
        _, out, _ = self.nm("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev,
                            "--rescan", "yes", timeout=40)
        return parse_scan(out)

    def hotspot_up(self, dev, ssid, psk):
        self.nm("connection", "delete", HOTSPOT_CON, timeout=15)
        rc, _, err = self.nm(
            "connection", "add", "type", "wifi", "ifname", dev, "con-name", HOTSPOT_CON, "autoconnect", "no",
            "ssid", ssid, "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg", "802-11-wireless.channel", "6",
            "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_IP}/24", "ipv6.method", "disabled",
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp",
            "wifi-sec.group", "ccmp", "wifi-sec.pmf", "disable", "wifi-sec.psk", psk, timeout=20)
        if rc != 0:
            return False, err
        rc, _, err = self.nm("connection", "up", HOTSPOT_CON, timeout=40)
        return rc == 0, err

    def hotspot_down(self):
        self.nm("connection", "down", HOTSPOT_CON, timeout=20)
        self.nm("connection", "delete", HOTSPOT_CON, timeout=15)

    def connect(self, dev, ssid, password, security, hidden):
        """join a wi-fi. (ok, error text). on failure the profile is removed again."""
        con_uuid = str(uuid.uuid4())
        path = self.conn_dir / f"skipper-{con_uuid}.nmconnection"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(wifi_keyfile(ssid, password, security, hidden, dev, con_uuid))
        self.nm("connection", "load", str(path), timeout=15)
        rc, _, err = self.nm("--wait", "45", "connection", "up", "uuid", con_uuid, timeout=60)
        if rc == 0:
            self.forget_older(path)
            return True, ""
        self.nm("connection", "delete", "uuid", con_uuid, timeout=15)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return False, err or "failed"

    def forget_older(self, keep):
        """the same wi-fi saved earlier, with a password that no longer works: it would be tried first some day."""
        def ssid(p):
            return next((line for line in p.read_text().splitlines() if line.startswith("ssid=")), None)
        for p in self.conn_dir.glob("skipper-*.nmconnection"):
            if p != keep and ssid(p) == ssid(keep):
                self.nm("connection", "delete", "uuid", p.stem.removeprefix("skipper-"), timeout=15)
                p.unlink(missing_ok=True)


# ---------------------------------------------------------------- the skipper user's systemd units

class Units:
    def __init__(self, run=run_cmd, user=USER):
        self.run = run
        self.user = user

    def user_ctl(self, *args):
        rc, _, err = self.run(["systemctl", "--user", "-M", f"{self.user}@", "--no-block", *args], timeout=30)
        if rc != 0:
            log.warning("systemctl --user %s: %s", " ".join(args), err.strip())
        return rc == 0

    def to_signin(self):
        """take the setup screen down and start the real thing: chromium on youtube tv (where they sign in), skipper
        and the phone remote. enabled from now on, so they come back after a reboot."""
        self.user_ctl("stop", "skipper-setup-screen.service")
        self.user_ctl("enable", *USER_UNITS)
        self.user_ctl("start", *USER_UNITS)

    def to_setup_screen(self):
        """the other way round, until the next to_signin: the setup screen instead of a youtube tv that can't load."""
        self.user_ctl("stop", *USER_UNITS)
        self.user_ctl("start", "skipper-setup-screen.service")

    def restart_browser(self):
        self.user_ctl("restart", "adswap-chromium.service")

    def card(self, on):
        self.user_ctl("restart" if on else "stop", "skipper-card.service")

    def tv_keyboard(self):
        """it leaves by itself when the sign-in is over."""
        self.user_ctl("start", "skipper-keys.service")


class Card:
    """the small card with a qr code in the corner of the tv: card.py draws what's in this file. only the box's own
    user can read it, because the sign-in link in it carries the code."""

    def __init__(self, units, path=CARD_FILE, user=USER):
        self.units, self.path, self.user = units, Path(path), user
        self.now = None

    def show(self, what):
        """what: {"title", "lines", "url", maybe "step"}, or None for no card. only acts on a change."""
        if what == self.now:
            return
        try:
            if what:
                tmp = self.path.with_suffix(".tmp")
                tmp.unlink(missing_ok=True)
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(what, f)
                if os.geteuid() == 0:
                    shutil.chown(tmp, self.user)
                os.replace(tmp, self.path)
            else:
                self.path.unlink(missing_ok=True)
        except (OSError, LookupError) as e:       # a missing card is no reason to stop looking after the box
            log.warning("card: %s", e)
            return
        self.now = what
        self.units.card(bool(what))


def remote_up():
    try:
        socket.create_connection(("127.0.0.1", REMOTE_PORT), timeout=1).close()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- the tv's chromium, for the sign-in helper

def signed_in(url):
    u = urllib.parse.urlsplit(url or "")
    return u.hostname == "tv.youtube.com" and not u.path.startswith("/welcome") and "adswap-scratch" not in url


def watching_url(url):
    return (url or "").startswith("https://tv.youtube.com/watch")


def signed_out(url):
    """only the pages that say so: a tab that is loading, crashed or elsewhere is not a signed-out one."""
    u = urllib.parse.urlsplit(url or "")
    return u.hostname == "accounts.google.com" or (u.hostname == "tv.youtube.com" and u.path.startswith("/welcome"))


def pick_target(targets):
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
             and "adswap-scratch" not in t.get("url", "")]
    for want in ("accounts.google.com", "tv.youtube.com", "youtube.com", "google.com"):
        for t in pages:
            if want in t.get("url", ""):
                return t
    return pages[0] if pages else None


KEYS = {   # name -> (key, code, windows virtual key code, text)
    "Enter": ("Enter", "Enter", 13, "\r"), "Tab": ("Tab", "Tab", 9, ""), "Backspace": ("Backspace", "Backspace", 8, ""),
    "Escape": ("Escape", "Escape", 27, ""), "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""), "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""), " ": (" ", "Space", 32, " "),
}


class Tv:
    """chromium's devtools on localhost:9222 (adswap-chromium.service). one short connection per call."""

    def __init__(self, base=DEVTOOLS, fetch=None, connect=None):
        self.base = base
        self.fetch = fetch or (lambda url: json.loads(urllib.request.urlopen(url, timeout=3).read()))
        self.connect = connect

    def target(self):
        try:
            return pick_target(self.fetch(self.base + "/json/list"))
        except (OSError, ValueError):
            return None

    def url(self):
        t = self.target()
        return t.get("url", "") if t else ""

    def call(self, method, **params):
        t = self.target()
        if not t:
            raise RuntimeError("the tv's browser isn't up yet")
        connect = self.connect
        if connect is None:
            import websocket
            connect = lambda u: websocket.create_connection(u, timeout=8, suppress_origin=True)   # noqa: E731
        ws = connect(t["webSocketDebuggerUrl"])
        try:
            ws.send(json.dumps({"id": 1, "method": method, "params": params}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "devtools error"))
                    return msg.get("result", {})
        finally:
            ws.close()

    def viewport(self):
        r = self.call("Runtime.evaluate", expression="[innerWidth, innerHeight]", returnByValue=True)
        w, h = r["result"]["value"]
        return max(1, int(w)), max(1, int(h))

    def screenshot(self):
        # never a scaled clip: chromium shrinks the page on the tv while it takes one, and two at once (a phone and a
        # laptop both open) leave it stuck at half size. the phone scales the picture down instead.
        r = self.call("Page.captureScreenshot", format="jpeg", quality=50, captureBeyondViewport=False)
        return base64.b64decode(r["data"])

    def tap(self, fx, fy):
        w, h = self.viewport()
        x, y = max(0.0, min(1.0, fx)) * w, max(0.0, min(1.0, fy)) * h
        self.call("Page.bringToFront")
        self.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        self.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)

    def scroll(self, dy):
        w, h = self.viewport()
        self.call("Input.dispatchMouseEvent", type="mouseWheel", x=w / 2, y=h / 2, deltaX=0, deltaY=dy)

    def type(self, text):
        # chromium drops the text without a word when nothing on the page is being typed in
        r = self.call("Runtime.evaluate", expression=TYPING_JS, returnByValue=True)
        if not r.get("result", {}).get("value"):
            raise NothingToTypeIn("Tap the box on the TV picture you want to type in, then Send again.")
        self.call("Input.insertText", text=text)

    def press_key(self, text="", key=""):
        """from the keyboard on the tv. nothing clicked yet? then it goes in the page's own box, like its cursor would."""
        if not self.call("Runtime.evaluate", expression=TYPING_JS, returnByValue=True).get("result", {}).get("value"):
            self.call("Runtime.evaluate", expression=FOCUS_ANY_JS, returnByValue=True)
        if text:
            self.type(text)
        else:
            self.key(key)

    def page(self):
        """what the tv's page wants next (page_kind). never raises: a browser that isn't up yet is "loading"."""
        try:
            p = self.call("Runtime.evaluate", expression=PAGE_JS, returnByValue=True)["result"].get("value") or {}
        except Exception:
            p = {}
        f = p.get("field") or {}
        return {"kind": page_kind(p), "heading": p.get("heading", ""), "label": f.get("label", ""),
                "type": f.get("type", ""), "said": p.get("said", ""), "at": f.get("at"),
                "spots": p.get("spots") or []}

    def answer(self, text, label, type_, enter=True):
        """put this in the box the phone showed, in place of what's there, and press enter unless they're still typing."""
        js = FOCUS_JS % (json.dumps(label), json.dumps(type_))
        if not self.call("Runtime.evaluate", expression=js, returnByValue=True).get("result", {}).get("value"):
            raise NothingToTypeIn("The TV has moved on. Look at the next step here.")
        if text:
            self.call("Input.insertText", text=text)
        else:
            self.key("Backspace")
        if enter:
            self.key("Enter")

    def at_home(self):
        """True: youtube tv itself is there, a channel or a page with its menu. False: a page of its that asks something
        first (where they are, who's watching). None: not loaded yet. an address says neither: a slow first start sits on
        tv.youtube.com for a while before it is sent on to the signed-out page."""
        try:
            return self.call("Runtime.evaluate", expression=HOME_JS, returnByValue=True)["result"].get("value")
        except Exception:
            return None

    def can_play(self):
        """False if chromium says it can't play protected video (youtube tv: "this video format is not supported").
        None if it can't be asked right now."""
        try:
            return self.call("Runtime.evaluate", expression=CAN_PLAY_JS, awaitPromise=True, returnByValue=True)["result"].get("value")
        except Exception:
            return None

    def press_signin(self):
        at = self.call("Runtime.evaluate", expression=SIGNIN_BUTTON_JS, returnByValue=True).get("result", {}).get("value")
        if not at:
            raise NothingToTypeIn("Tap “Sign in” on the picture of your TV.")
        w, h = self.viewport()
        self.tap(at[0] / w, at[1] / h)

    def key(self, name):
        key, code_, vk, text = KEYS[name]
        down = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": code_, "windowsVirtualKeyCode": vk}
        if text:
            down["text"] = text
        self.call("Input.dispatchKeyEvent", **down)
        self.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code_, windowsVirtualKeyCode=vk)


class NothingToTypeIn(Exception):
    pass


# what the tv's page is asking for, in the page's own words. no values: what someone typed never leaves the page.
# FIELD_JS finds the box to type in; google keeps hidden decoys next to the real one.
FIELD_JS = """
  const seen = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 20 && r.height > 8 && s.visibility !== "hidden" && s.opacity !== "0" && !e.closest('[aria-hidden="true"]'); };
  const words = e => (e ? e.innerText || e.textContent || "" : "").replace(/\\s+/g, " ").trim();
  const boxes = [...document.querySelectorAll("input")].filter(e => /^(email|password|tel|text|number)$/.test(e.type)
    && !e.disabled && !e.readOnly && e.tabIndex >= 0 && seen(e));
  const field = boxes.find(e => !e.value) || boxes[0];      // a captcha turns up under an email that's already there
  const label = field ? (field.getAttribute("aria-label") || words(field.labels && field.labels[0]) || field.placeholder || "").slice(0, 80) : "";
"""
PAGE_JS = "(() => {" + FIELD_JS + """
  // what google says about the answer: text tied to the box, a live region in the same form, or an alert. never a menu:
  // the language list at the bottom of its page is a live region too, and says "English (United States)"
  const menu = '[role="listbox"], [role="combobox"], [role="option"], [role="menu"], select';
  const said = !field || field.getAttribute("aria-invalid") === "false" ? "" :
    [...(field.getAttribute("aria-describedby") || "").split(" ").map(i => i && document.getElementById(i)),
     ...(field.form ? field.form.querySelectorAll('[aria-live="assertive"], [aria-live="polite"]') : []), ...document.querySelectorAll('[role="alert"]')]
    .filter(e => e && seen(e) && !e.closest(menu) && !e.querySelector(menu)).map(words).find(t => t) || "";
  // where the box is on the tv, 0 to 1, so the phone knows when the pointer is on it. anything above the page is the browser's
  const top = outerHeight - innerHeight, spot = e => { const r = e.getBoundingClientRect();
    return [r.left / outerWidth, (r.top + top) / outerHeight, r.right / outerWidth, (r.bottom + top) / outerHeight].map(v => +v.toFixed(4)); };
  const at = field && spot(field);
  // what can be clicked: the phone buzzes when the pointer gets there
  const spots = [...document.querySelectorAll('a[href], button, [role="button"], [role="link"]')].filter(seen).slice(0, 40).map(spot);
  return {url: location.origin + location.pathname, ready: document.readyState === "complete",
          heading: words([...document.querySelectorAll("h1")].find(seen)).slice(0, 120),
          field: field ? {label, type: field.type, at} : null, spots, said: said.slice(0, 200)};
})()"""
# put the cursor in the box, with what was in it selected, but only if it's still the box the phone showed: an answer
# that comes late must not land in the next page's box.
FOCUS_JS = "((want, type) => {" + FIELD_JS + """
  if (!field || label !== want || field.type !== type) return false;
  field.focus(); field.select(); return document.activeElement === field; })(%s, %s)"""
# put the cursor in the box, after what's there already
FOCUS_ANY_JS = "(() => {" + FIELD_JS + """
  if (field) field.focus(); })()"""
# the middle of youtube tv's own "sign in" button
SIGNIN_BUTTON_JS = "(() => {" + FIELD_JS + """
  const b = [...document.querySelectorAll('a, button, [role="button"]')].find(e => /^sign in$/i.test(words(e)) && seen(e));
  if (!b) return null;
  b.scrollIntoView({block: "center"});
  const r = b.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()"""


HOME_JS = "(() => {" + FIELD_JS + """
  if (location.origin !== "https://tv.youtube.com" || document.readyState !== "complete") return null;
  if (location.pathname.startsWith("/watch")) return true;
  if ([...document.querySelectorAll('[role="dialog"], [aria-modal="true"]')].some(seen)) return false;
  // its top bar and guide, as they were on 2026-12-29. any visible link to its guide or library, for when they change
  if (document.querySelector('ytu-epg-row, ytu-nav-bar a[href="live"]')) return true;
  return [...document.querySelectorAll("a[href]")].some(a => seen(a) && a.origin === "https://tv.youtube.com" &&
    /^\\/(live|library)\\/?$/.test(a.pathname)); })()"""


CAN_PLAY_JS = """location.protocol !== "https:" ? null : !navigator.requestMediaKeySystemAccess ? false :
  navigator.requestMediaKeySystemAccess("com.widevine.alpha", [{initDataTypes: ["cenc"],
    videoCapabilities: [{contentType: 'video/mp4; codecs="avc1.42E01E"'}]}]).then(() => true, () => false)"""


def page_kind(p):
    """what the phone should show for a PAGE_JS answer:
    loading   nothing on the tv yet
    welcome   youtube tv's signed-out page, with its "sign in" button
    field     google wants something typed: "secret" (a password), "code" (the second step), "ask" (something else it
              checks, like the recovery email) or "text" (the account)
    almost    signed in, and on a page of youtube tv: its home, or something it asks first
    approve   google asked their phone, or wants to
    captcha   the letters in a picture
    blocked   google won't let this browser sign in
    passkey   the browser on the tv shows a code for the phone's camera (needs bluetooth), or "try another way"
    picture   anything else: they tap the picture of the tv
    """
    u = urllib.parse.urlsplit(p.get("url") or "")
    if u.hostname == "tv.youtube.com":
        return "loading" if not p.get("ready") else "welcome" if u.path.startswith("/welcome") else "almost"
    if u.hostname != "accounts.google.com":     # google's "add a recovery phone" and the like live elsewhere: show them
        return "picture" if u.scheme == "https" and p.get("ready") else "loading"
    f, second = p.get("field"), re.search(r"/challenge/(\w+)", u.path)
    if "/rejected" in u.path or "/deniedsigninrejected" in u.path:
        return "blocked"
    if f and re.search(r"text you (hear|see)|captcha", f.get("label", ""), re.I):
        return "captcha"
    if f:
        if f["type"] == "password":
            return "secret"
        if not second:
            return "text"
        # not every question here is a code: it may be the recovery email or the phone number
        said = f.get("label", "") + " " + (p.get("heading") or "")
        return "code" if re.search(r"\bcode\b", said, re.I) or second.group(1) in ("totp", "ootp", "bc") else "ask"
    if not second:
        return "picture" if p.get("ready") else "loading"
    return {"dp": "approve", "az": "approve", "pk": "passkey"}.get(second.group(1), "picture")


# true when the tv's page has a text box in use. an iframe counts: we can't see into another site's.
TYPING_JS = """(() => {
  let e = document.activeElement;
  while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
  if (!e) return false;
  if (e.isContentEditable || e.tagName === "IFRAME" || e.tagName === "TEXTAREA") return true;
  return e.tagName === "INPUT" && !/^(button|submit|reset|checkbox|radio|file|image|range|color|hidden)$/.test(e.type);
})()"""


# ---------------------------------------------------------------- qr codes

def qr_svg(data):
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return ""
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, border=0, box_size=10)
    out = img.to_string()
    return out.decode() if isinstance(out, bytes) else out


def wifi_qr_text(ssid, psk):
    esc = lambda s: re.sub(r'([\\;,:"])', r"\\\1", s)   # noqa: E731
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(psk)};;"


# ---------------------------------------------------------------- the setup itself

def box_suffix(cpuinfo="/proc/cpuinfo"):
    try:
        m = re.search(r"^Serial\s*:\s*([0-9a-fA-F]+)", Path(cpuinfo).read_text(), re.M)
        if m and int(m.group(1), 16):
            return m.group(1)[-4:].lower()
    except (OSError, ValueError):
        pass
    return "".join(secrets.choice("0123456789abcdef") for _ in range(4))


def write_console(text, console="/dev/tty0"):
    """replace what's on the tv's text console (whichever one is in front). invisible while a desktop is up."""
    with open(console, "w", encoding="ascii", errors="replace") as f:
        f.write("\033[2J\033[H" + text.replace("\n", "\r\n"))


class Seal:
    """encrypts what goes between the box and a phone on the home network (nacl secretbox), with keys made from the
    code in the tv's qr code. the setup page is plain http (a box on a home network can't have a certificate phones
    trust), so this is what keeps a password typed on the phone from being read by other devices on the wi-fi."""

    def __init__(self, secret):
        import nacl.secret
        k = hashlib.sha512(b"skipper-setup\n" + secret.encode()).digest()
        self._in, self._out = nacl.secret.SecretBox(k[:32]), nacl.secret.SecretBox(k[32:])   # one key per direction
        self._lock = threading.Lock()
        self._used = {}      # phone's random id -> message numbers seen lately: a recorded message can't be replayed

    def open(self, text):
        """a phone's request -> (path, body), or None if it isn't from a phone that has the code, or is a repeat."""
        import nacl.exceptions
        try:
            m = json.loads(self._in.decrypt(base64.b64decode(text, validate=True)))
            path, who, n, body = str(m["p"]), str(m["c"]), int(m["n"]), m.get("b") or {}
        except (nacl.exceptions.CryptoError, binascii.Error, ValueError, KeyError, TypeError):
            return None
        with self._lock:
            used = self._used.setdefault(who, set())
            top = max(used, default=n)
            if n in used or n <= top - 1000:
                return None
            used.add(n)
            if len(used) > 2000:
                self._used[who] = {x for x in used if x > max(top, n) - 1000}
        return path, body if isinstance(body, dict) else {}

    def close(self, data):
        return bytes(self._out.encrypt(data))


class Setup:
    again = False             # True once first-time setup is behind them (class Care): the pages say so

    def __init__(self, net, units, tv, state_dir="/var/lib/skipper", hostname=None, clock=time.time,
                 console=write_console, card=None, remote_up=remote_up,
                 ask_file=ASK_FILE, pointer=None):
        self.net, self.units, self.tv = net, units, tv
        self.state_dir = Path(state_dir)
        self.clock = clock
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.hostname = hostname or socket.gethostname()
        suffix = self.hostname.rsplit("-", 1)[-1] if "-" in self.hostname else box_suffix()
        self.hotspot_ssid = f"Skipper-{suffix}"
        self.hotspot_psk = code(2)        # fresh every start; only ever shown on the tv
        self.secret = code(4)             # ~79 bits, in the tv's link after the #
        self.seal = Seal(self.secret)
        self.phase = "starting"
        self.error = ""
        self.networks = []
        self.dev = None
        self.target_ssid = ""
        self.via = ("", "")
        self.ip = ""
        self.signin_since = 0.0
        self.done_at = 0.0
        self._streak = 0
        self.console = console
        self.card = card
        self.remote_up = remote_up
        self.ask_file = Path(ask_file)
        self.pointer = pointer or Pointer()
        self.on_tv = False        # they're using the phone as the tv's mouse
        self.tv_keys = False      # they'd rather pick the letters on the tv than type on the phone
        self.box = None           # the box on the tv's page that wants something typed, None = no keyboard needed
        self.ticks = 0            # the pointer got to another key of the keyboard on the tv: counts up, the phone buzzes
        self.keys_asked = 0       # "show me the keyboard again": counts up
        self.keys_seen = self.keys_started = float("-inf")
        self.remote_card = "off"  # "due" -> the clock when it went up -> "off"
        self.phone_seen = float("-inf")
        self.plays = False        # chromium has said it can play youtube tv, or was restarted because it couldn't
        self.out_since = None     # how long the tv has been on the signed-out page
        self.asking_since = None  # how long youtube tv has shown a page that isn't its home yet
        self.told_at = None       # when the tv said "you're all set"
        self.tv_seen = self.clock() + TV_GRACE_S - TV_SEEN_S   # last time the tv page asked for its state
        self.text_at = 0.0
        self.stop = threading.Event()

    # -------- state
    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            phase = self.phase
        if "phase" in kw:
            log.info("phase: %s%s", phase, f" ({self.error})" if self.error else "")
            self.save_phase(phase)

    def save_phase(self, phase):
        # world-readable on purpose: the desktop session's start script reads it to know what to show
        p = self.state_dir / "phase"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(phase + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)

    def saved_phase(self):
        try:
            return (self.state_dir / "phase").read_text().strip()
        except OSError:
            return ""

    def password(self):
        try:
            return (self.state_dir / "private" / "password").read_text().strip()
        except OSError:
            return ""

    def setup_url(self):
        host = self.ip or f"{self.hostname}.local"
        return f"http://{host}/#{self.secret}"

    # -------- the flow (one worker thread runs every network step in order)
    def run(self):
        if (self.state_dir / "setup.done").exists():
            return
        was = self.saved_phase()
        if was == "done":
            self.finish("rebooted during setup")
            return
        if was == "signin":
            # rebooted while signing in: same step again, with a new code. no network any more: the care part knows how
            if not self.net.wait_online(BOOT_WAIT_S):
                self.finish("rebooted during sign-in, and offline")
                return
            self.dev = self.net.wifi_dev()
            self.set(phase="signin", error="", via=self.net.connection(), ip=self.net.lan_ip(), signin_since=self.clock())
            self.units.to_signin()
            self.work()
            return
        self.set(phase="starting")
        self.dev = self.net.wifi_dev()
        if self.net.wait_online(BOOT_WAIT_S):
            self.went_online()
        elif self.dev:
            self.networks = self.net.scan(self.dev)
            self.start_hotspot()
        else:
            self.set(phase="no-network", error="")
            while not self.stop.is_set() and not self.net.wait_online(30):
                pass
            self.went_online()
        self.work()

    def work(self):
        while not self.stop.is_set():
            try:
                job = self.jobs.get(timeout=3)
            except queue.Empty:
                self.tick()
                continue
            try:
                job()
            except Exception:                      # never leave the tv on a dead screen
                log.exception("setup step failed")
                if self.phase == "connecting":
                    self.start_hotspot(error="Something went wrong. Try again.")

    def tick(self):
        self.text_fallback()
        self.update_card()
        if self.phase == "signin":
            self.check_signed_in()
        elif self.phase == "done" and self.clock() - self.done_at > LINGER_S:
            self.stop.set()
        elif self.phase == "done":
            self.check_plays()
            self.check_still_in()

    def tv_text(self):
        """the tv page as plain text, for when the graphical one didn't start. "" = nothing to show."""
        v = self.tv_view()
        if v["phase"] == "wifi":
            lines = ["Skipper setup", "", "1. On your phone, join this Wi-Fi network:", "",
                     f"     network:   {v['hotspot']}", f"     password:  {v['psk']}", "",
                     f"2. Open  http://{HOTSPOT_IP}  on the phone and pick your home Wi-Fi."]
        elif v["phase"] == "online":
            lines = ["Skipper setup", "", "The box is online. On a phone or computer on the same network, open:", "",
                     f"     {v['url']}", "", f"Box name: {v['hostname']}    admin password: {v['password']}"]
        else:
            return ""
        if v["error"]:
            lines += ["", v["error"]]
        return "\n".join([*lines, "", "(The normal setup screen didn't start, so this is the plain version.)", ""])

    def text_fallback(self):
        now = self.clock()
        if now - self.tv_seen < TV_SEEN_S or now - self.text_at < TV_TEXT_EVERY_S:
            return
        text = self.tv_text()
        if not text:
            return
        if not self.text_at:
            log.warning("the tv page isn't up: showing setup as text on the console")
        self.text_at = now
        try:
            self.console(text)
        except OSError as e:
            log.warning("console: %s", e)

    def start_hotspot(self, error=""):
        ok, err = self.net.hotspot_up(self.dev, self.hotspot_ssid, self.hotspot_psk)
        if not ok:
            log.error("hotspot: %s", err.strip())
            error = error or "The box couldn't start its own Wi-Fi. Plug in a network cable, or restart it."
        self.set(phase="wifi", error=error, target_ssid="")

    def went_online(self):
        self.set(phase="online", error="", via=self.net.connection(), ip=self.net.lan_ip())

    def join(self, ssid, password, hidden):
        sec = next((n["security"] for n in self.networks if n["ssid"] == ssid), "")
        self.set(phase="connecting", error="", target_ssid=ssid)
        time.sleep(2)                          # let the phone get its answer before its wi-fi goes away
        self.net.hotspot_down()
        ok, err = self.net.connect(self.dev, ssid, password, sec, hidden)
        if ok and not self.net.wait_online(ONLINE_WAIT_S):
            ok, err = False, "no internet"
        if ok:
            self.went_online()
            return
        log.warning("joining %r failed: %s", ssid, err.strip())
        self.networks = self.net.scan(self.dev) or self.networks
        self.start_hotspot(error=friendly_error(ssid, err))

    def start_signin(self):
        if self.phase not in ("online", "signin"):
            return False
        if self.phase == "online":
            self.set(phase="signin", signin_since=self.clock())
            self.units.to_signin()
        return True

    # -------- the phone as the tv's mouse, and the keyboard on the tv
    def pad(self, dx, dy, scroll, click):
        at = self.pointer.move(dx, dy, scroll, click)
        self.on_tv = True
        self.want_keys()
        return at

    def keyboard(self, on):
        self.on_tv, self.tv_keys = True, on
        self.keys_asked += 1               # they may have hidden it, and want it back
        self.want_keys()

    def want_keys(self):
        if not self.tv_keys:
            return
        now = self.clock()
        if now - max(self.keys_seen, self.keys_started) > KEYS_QUIET_S:
            self.keys_started = now
            self.units.tv_keyboard()

    def saw_page(self, page):
        """only which box it is, never what's in it."""
        typed = page["kind"] in ("text", "secret", "code", "ask", "captcha")
        self.box = f"{page['kind']}|{page['label']}" if typed else None

    def keys_view(self, over=False):
        """for tvkeys.py: which box to show the keyboard for. "over" = the sign-in is done, so is the keyboard."""
        self.keys_seen = self.clock()
        self.ticks += bool(over)
        if self.phase != "signin":
            return {"over": True}
        return {"for": f"{self.box}|{self.keys_asked}" if self.tv_keys and self.box else None}

    def off_tv(self):
        self.on_tv, self.tv_keys, self.box = False, False, None
        self.pointer.park()

    def check_plays(self):
        """chromium can download its copy protection module after it started, and only load it at the next start (see
        find_widevine in adswap/player.py). then every channel is an error until someone restarts it: do that, once."""
        if self.plays or self.clock() - self.signin_since < WIDEVINE_S:
            return
        can = self.tv.can_play()
        if can is None:
            return
        self.plays = True
        if not can:
            log.warning("chromium can't play youtube tv yet: restarting it once")
            self.units.restart_browser()

    def check_signed_in(self):
        if self.clock() - self.signin_since > SIGNIN_TIMEOUT_S:
            self.finish("sign-in timed out")
            return
        if self.clock() - self.signin_since < 20:
            return
        if self.in_youtube_tv():
            self.finish("signed in to youtube tv")

    def in_youtube_tv(self):
        """three looks in a row. a page that only looks like a question gets ASKING_S: its menu may have changed, and
        nobody should be stuck here because of that (the phone has a button for it too)."""
        here = self.tv.at_home() if signed_in(self.tv.url()) else None
        self._streak = self._streak + 1 if here else 0
        self.asking_since = (self.asking_since or self.clock()) if here is False else None
        return self._streak >= 3 or bool(self.asking_since and self.clock() - self.asking_since >= ASKING_S)

    def check_still_in(self):
        """not signed in after all ("i'm already signed in" by mistake, or signed out again): back to that step."""
        now = self.clock()
        self.out_since = (self.out_since or now) if signed_out(self.tv.url()) else None
        if self.out_since and now - self.out_since >= SIGNED_OUT_S:
            log.info("setup: the tv is on the signed-out page: back to the sign-in step")
            self.out_since, self._streak, self.told_at = None, 0, None
            self.set(phase="signin", signin_since=now)

    def finish(self, why):
        log.info("setup done: %s", why)
        (self.state_dir / "setup.done").write_text(why + "\n")
        self.remote_card = "due"
        self.off_tv()
        self.set(phase="done", done_at=self.clock())

    # -------- the card in the corner of the tv
    def remote_url(self, host=None):
        return f"http://{host or self.ip or self.hostname + '.local'}:{REMOTE_PORT}/"

    def password_wanted(self):
        try:
            return 0 <= self.clock() - self.ask_file.lstat().st_mtime < PASSWORD_S
        except OSError:
            return False

    def card_now(self):
        now = self.clock()
        if self.phase in ("signin", "done") and self.password_wanted():
            # on the tv only: the remote is plain http, so the password itself never goes to a phone
            return {"title": "Admin password", "url": "",
                    "lines": [self.password() or "not on this box any more", f"for: ssh {USER}@{self.hostname}.local",
                              "This goes away in a minute."]}
        step = {} if self.again else {"step": 2}
        if self.phase == "signin" and now - self.phone_seen <= PHONE_QUIET_S:
            return None if self.again or self.on_tv else {"title": "Follow your phone", "url": "", "lines": [], **step}
        if self.phase == "signin":
            return {"title": "Sign in to YouTube TV", "url": self.setup_url(), **step,
                    "lines": ["Scan this, and type on your phone.", "It has to be on " + self.wifi_name() + "."]}
        if self.phase == "done" and not self.again:
            return self.first_time_card(now)
        if self.phase == "done" and self.remote_card != "off":
            if self.remote_card == "due" and self.remote_up():
                self.remote_card = now
            if self.remote_card != "due":
                if now - self.remote_card < CARD_S:
                    return {"title": "Your phone is the remote", "url": self.remote_url(),
                            "lines": ["Scan this, or open on your phone:", f"{self.hostname}.local:{REMOTE_PORT}",
                                      "Lost it later? Unplug Skipper and plug",
                                      "it back in, and this comes back."]}
                self.remote_card = "off"
        return None

    def first_time_card(self, now):
        """after the first sign-in: get the remote, then pick a game, then what the lake is."""
        if self.remote_card == "due":
            if not self.remote_up():
                return None
            self.remote_card = now
        if self.remote_card != "off" and now - self.remote_card < CARD_MIN_S:
            watching = False                   # youtube tv may open on a channel: the remote's code still comes first
        else:
            watching = watching_url(self.tv.url())
        if watching or self.told_at:
            self.told_at = self.told_at or now
            if now - self.told_at >= TOLD_S:
                return None
            return {"title": "You're all set", "url": "",
                    "lines": ["Skipper covers the ads from here."]}
        if self.remote_card != "off" and now - self.remote_card < CARD_S:
            return {"title": "Save your remote", "url": self.remote_url(), "step": 3,
                    "lines": ["Scan this, or open on your phone:", f"{self.hostname}.local:{REMOTE_PORT}"]}
        return {"title": "Pick a game", "url": self.remote_url(), "step": 4,
                "lines": ["Tap one on your phone.", "No remote there yet? Scan this."]}

    def wifi_name(self):
        return f"the Wi-Fi “{self.via[1]}”" if self.via[0] == "wifi" and self.via[1] else "your home Wi-Fi"

    def update_card(self):
        if self.card:
            self.card.show(self.card_now())

    # -------- what the pages get
    def tv_view(self):
        with self.lock:
            v = {"phase": self.phase, "error": self.error, "hostname": self.hostname, "ssid": self.via[1],
                 "via": self.via[0], "target": self.target_ssid, "hotspot": self.hotspot_ssid, "again": self.again}
            phase = self.phase
        if phase == "wifi":
            v["psk"] = self.hotspot_psk
            v["wifi_qr"] = qr_svg(wifi_qr_text(self.hotspot_ssid, self.hotspot_psk))
        if phase == "online":
            v["url"] = self.setup_url()
            v["url_short"] = self.setup_url().split("/#")[0]
            v["setup_qr"] = qr_svg(self.setup_url())
            v["password"] = self.password()
        return v

    def phone_view(self):
        self.phone_seen = self.clock()
        with self.lock:
            v = {"phase": self.phase, "error": self.error, "hostname": self.hostname, "ssid": self.via[1],
                 "via": self.via[0], "target": self.target_ssid, "networks": self.networks, "again": self.again}
            phase = self.phase
        if phase in ("signin", "done"):
            v["remote"] = self.remote_url()
            if not self.again:       # shown once, at first setup: later codes on the tv may be scanned by a guest
                v["password"] = self.password()
                v["ssh"] = f"ssh {USER}@{self.hostname}.local"
        return v


class Care(Setup):
    """from the first start after setup, for good: the remote's qr code on the tv, a way to change the wi-fi, and a way
    to sign in again, all without a keyboard. `web` is the setup page's server: open only while one of them needs it."""
    again = True

    def __init__(self, *a, web, **kw):
        super().__init__(*a, **kw)
        self.web = web

    def run(self, just_started=True):
        was = self.saved_phase()
        self.dev = self.net.wifi_dev()
        if not self.net.wait_link(RESCUE_WAIT_S):
            self.rescue()
        elif was in ("wifi", "connecting", "no-network"):
            self.units.to_signin()          # restarted in the middle of a rescue: the setup screen may still be up
        self.settle(just_started)
        while not self.stop.wait(CARE_EVERY_S):
            self.tick()

    def settle(self, show_remote=True):
        self.remote_card = "due" if show_remote else "off"
        self.set(phase="done", error="", ip=self.net.lan_ip(), via=self.net.connection(), done_at=self.clock())

    # -------- no network
    def rescue(self):
        log.warning("no network %d s after the start: showing the wi-fi step on the tv", RESCUE_WAIT_S)
        self.web.open(self)
        self.tv_seen = self.clock() + TV_GRACE_S - TV_SEEN_S
        self.units.to_setup_screen()
        if not self.dev:
            self.set(phase="no-network", error="")
            while not self.stop.is_set() and not self.net.wait_link(30):
                self.text_fallback()
            self.went_online()
            return
        self.networks = self.net.scan(self.dev)
        self.start_hotspot()
        tried = self.clock()
        while self.phase != "done" and not self.stop.is_set():
            try:
                self.jobs.get(timeout=3)()
                continue
            except queue.Empty:
                pass
            except Exception:                  # never leave the tv on a dead screen
                log.exception("wi-fi step failed")
                self.start_hotspot(error="Something went wrong. Try again.")
            self.text_fallback()
            if self.net.link():      # someone plugged in a cable
                self.net.hotspot_down()
                self.went_online()
            elif self.clock() - max(tried, self.phone_seen) > RETRY_SAVED_S:
                self.retry_saved()
                tried = self.clock()

    def retry_saved(self):
        self.set(phase="connecting", target_ssid="your Wi-Fi")
        self.net.hotspot_down()
        self.net.reconnect(self.dev)
        if self.net.wait_link(15):
            self.went_online()
        else:
            self.networks = self.net.scan(self.dev) or self.networks
            self.start_hotspot()

    def went_online(self):
        self.units.to_signin()
        self.settle()

    # -------- signed out
    def tick(self):
        now = self.clock()
        if self.phase == "done":
            self.out_since = (self.out_since or now) if signed_out(self.tv.url()) else None
            if self.out_since and now - self.out_since >= SIGNED_OUT_S:
                self.ask_to_sign_in()
            elif self.web.is_open and now - self.done_at > LINGER_S:
                self.web.close()
        elif self.phase == "signin":
            if self.in_youtube_tv():
                self.finish("signed in to youtube tv again")
        self.update_card()

    def ask_to_sign_in(self):
        log.info("youtube tv is signed out: showing the sign-in code on the tv")
        self.out_since, self._streak = None, 0
        if not self.web.is_open:             # a phone that still has the page open keeps its code
            self.secret = code(4)
            self.seal = Seal(self.secret)
            self.web.open(self)
        self.set(phase="signin", ip=self.net.lan_ip(), via=self.net.connection(), signin_since=self.clock())


# ---------------------------------------------------------------- http

PLAIN_PHASES = ("starting", "no-network", "wifi", "connecting")   # the hotspot is up: its wpa2 password protects these


def client_kind(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if a.is_loopback:
        return "tv"
    if a in HOTSPOT_NET:
        return "hotspot"
    return "lan"


class Handler(http.server.BaseHTTPRequestHandler):
    app: Setup = None
    server_version = "skipper-setup"
    sys_version = ""

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    # -------- helpers
    def send(self, code_, body=b"", ctype="text/plain; charset=utf-8", headers=()):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code_)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code_=200):
        self.send(code_, json.dumps(obj), "application/json")

    def redirect(self, where, headers=()):
        self.send(302, "", headers=(("Location", where), *headers))

    def host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        s = self.app
        return host in {"localhost", "127.0.0.1", "::1", HOTSPOT_IP, s.ip, s.hostname.lower(),
                        f"{s.hostname.lower()}.local"} - {""}

    def plain_ok(self):
        """may this client use the api without encryption? only the tv itself, and a phone on the hotspot."""
        kind = client_kind(self.client_address[0])
        return kind == "tv" or (kind == "hotspot" and self.app.phase in PLAIN_PHASES)

    def body_json(self):
        n = min(int(self.headers.get("Content-Length") or 0), 8192)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def static(self, name, ctype):
        p = WEB / name
        if not p.is_file():
            return self.send(404, "not found")
        self.send(200, p.read_bytes(), ctype)

    # -------- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.partition("?")[0]
        kind = client_kind(self.client_address[0])
        if not self.host_ok():
            # a phone on the hotspot asking for any other site (its captive-portal check included): send it here
            if kind == "hotspot":
                return self.redirect(f"http://{HOTSPOT_IP}/")
            return self.send(421, "wrong host")
        if path.startswith("/fonts/") and re.fullmatch(r"/fonts/[A-Za-z0-9-]+\.woff2", path):
            return self.static(path[1:], "font/woff2")
        if path == "/nacl.js":
            return self.static("nacl.js", "text/javascript; charset=utf-8")
        if path == "/setup.css":
            return self.static("setup.css", "text/css")
        if path == "/tv":
            return self.static("tv.html", "text/html; charset=utf-8") if kind == "tv" else self.send(403, "tv only")
        if path == "/api/tv":
            if kind == "tv":
                self.app.tv_seen = self.app.clock()
            return self.json(self.app.tv_view()) if kind == "tv" else self.send(403, "tv only")
        if path == "/":
            return self.static("phone.html", "text/html; charset=utf-8")   # the page alone holds nothing secret
        if path in ("/api/state", "/api/screen"):
            if not self.plain_ok():
                return self.send(403, "scan the code on your tv first")
            return self.send(*self.api(path, {}))
        return self.send(404, "not found")

    # -------- POST
    def do_POST(self):
        # json + a custom header: a page on another site can't make a browser send this (no simple request)
        if (not self.host_ok() or self.headers.get("X-Skipper") != "1"
                or not (self.headers.get("Content-Type") or "").startswith("application/json")):
            return self.send(403, "no")
        path, b = self.path.partition("?")[0], self.body_json()
        if path in ("/api/keys", "/api/tvkey"):       # the keyboard on the tv: only from this box itself
            if client_kind(self.client_address[0]) != "tv":
                return self.send(403, "tv only")
            return self.send(*(self.app_json(self.app.keys_view(b.get("over") is True)) if path == "/api/keys" else self.tv_key(b)))
        if path == "/api/sealed":
            m = self.app.seal.open(str(b.get("s", "")))
            if m is None:
                return self.send(403, "scan the code on your tv again")
            status, body, _ = self.api(*m)
            return self.send(status, self.app.seal.close(body), "application/octet-stream")
        if not self.plain_ok():
            return self.send(403, "scan the code on your tv first")
        return self.send(*self.api(path, b))

    @staticmethod
    def app_json(obj, status=200):
        return status, json.dumps(obj).encode(), "application/json"

    def tv_key(self, b):
        s, text_, key = self.app, str(b.get("text", ""))[:8], str(b.get("key", ""))
        if s.phase != "signin":
            return self.app_json({"ok": False, "error": "not signing in"}, 409)
        if not text_ and key not in KEYS:
            return self.app_json({"ok": False, "error": "unknown key"}, 400)
        try:
            s.tv.press_key(text_, key)
        except Exception as e:
            return self.app_json({"ok": False, "error": str(e)}, 503)
        return self.app_json({"ok": True})

    # -------- the api, the same for plain and encrypted requests: (status, body, content type)
    def api(self, path, b):
        def js(obj, status=200):
            return status, json.dumps(obj).encode(), "application/json"
        s = self.app
        if path == "/api/state":
            return js(s.phone_view())
        if path == "/api/page":
            if s.phase != "signin":
                return js({"kind": "loading"})
            page = s.tv.page()
            s.saw_page(page)
            return js(page)
        if path in ("/api/pad", "/api/keyboard", "/api/onphone"):
            if s.phase != "signin":
                return js({"ok": False, "error": "not signing in"}, 409)
            if path == "/api/keyboard":
                s.keyboard(b.get("on") is True)
            elif path == "/api/onphone":       # they'd rather tap a picture of the tv
                s.off_tv()
            else:
                def num(k, most):
                    v = float(b.get(k, 0))
                    return max(-most, min(most, v)) if v == v else 0.0
                try:
                    at = s.pad(num("x", 2000), num("y", 2000), num("s", 2000), b.get("click") is True)
                    return js({"ok": True, "at": at, "tick": s.ticks})
                except (TypeError, ValueError):
                    return js({"ok": False, "error": "bad move"}, 400)
                except OSError as e:
                    log.warning("pointer: %s", e)
                    return js({"ok": False, "error": "The TV's pointer isn't working. Type on your phone instead."}, 503)
            return js({"ok": True})
        if path == "/api/screen":
            if s.phase not in ("signin", "done"):
                return js({"ok": False, "error": "not signing in"}, 409)
            try:
                return 200, s.tv.screenshot(), "image/jpeg"
            except Exception as e:
                return js({"ok": False, "error": str(e)}, 503)
        if path == "/api/wifi":
            ssid, pw, hidden = str(b.get("ssid", ""))[:32], str(b.get("password", ""))[:63], bool(b.get("hidden"))
            if s.phase != "wifi":
                return js({"ok": False, "error": "not now"}, 409)
            if not ssid or len(ssid.encode()) > 32:
                return js({"ok": False, "error": "Pick a network first."}, 400)
            if pw and len(pw) < 8:
                return js({"ok": False, "error": "Wi-Fi passwords are at least 8 characters."}, 400)
            s.jobs.put(lambda: s.join(ssid, pw, hidden))
            return js({"ok": True})
        if path == "/api/signin":
            return js({"ok": s.start_signin()})
        if path == "/api/finish":
            if s.phase == "signin":
                s.finish("they said they're signed in")
            return js({"ok": True})
        if path in ("/api/tap", "/api/type", "/api/key", "/api/scroll", "/api/answer", "/api/press"):
            if s.phase not in ("signin", "done"):
                return js({"ok": False, "error": "not signing in"}, 409)
            try:
                if path == "/api/tap":
                    s.tv.tap(float(b.get("x", 0)), float(b.get("y", 0)))
                elif path == "/api/type":
                    s.tv.type(str(b.get("text", ""))[:512])
                elif path == "/api/answer":
                    s.tv.answer(str(b.get("text", ""))[:512], str(b.get("label", "")), str(b.get("type", "")),
                                b.get("enter") is not False)
                elif path == "/api/press":
                    s.tv.press_signin()
                elif path == "/api/scroll":
                    s.tv.scroll(max(-2000, min(2000, int(b.get("dy", 0)))))
                else:
                    k = str(b.get("key", ""))
                    if k not in KEYS:
                        return js({"ok": False, "error": "unknown key"}, 400)
                    s.tv.key(k)
            except NothingToTypeIn as e:
                return js({"ok": False, "error": str(e)}, 409)
            except Exception as e:
                return js({"ok": False, "error": str(e)}, 503)
            return js({"ok": True})
        return js({"ok": False, "error": "not found"}, 404)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)   # v4 and v6 on one socket
        super().server_bind()


class Server4(http.server.ThreadingHTTPServer):
    daemon_threads = True


class Web:
    """the setup page's server. only there while something needs it."""

    def __init__(self, port):
        self.port, self.srv = port, None

    @property
    def is_open(self):
        return self.srv is not None

    def open(self, app):
        Handler.app = app
        if self.srv is None:
            try:
                self.srv = Server(("::", self.port), Handler)
            except OSError:                  # ipv6 switched off on this box
                self.srv = Server4(("", self.port), Handler)
            threading.Thread(target=self.srv.serve_forever, daemon=True).start()
            log.info("serving on :%d", self.port)

    def close(self):
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None
            log.info("setup page closed")


def main(argv=None):
    ap = argparse.ArgumentParser(description="skipper first-time setup (wi-fi + youtube tv sign-in)")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--state", default="/var/lib/skipper")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    state = Path(a.state)
    state.mkdir(parents=True, exist_ok=True)
    units, web = Units(), Web(a.port)
    card = Card(units)
    first_time = not (state / "setup.done").exists()
    app, just_started = None, True
    try:
        if first_time:
            app = Setup(Net(), units, Tv(), state, card=card)
            web.open(app)
            app.run()
            web.close()
            just_started = time.time() - app.done_at < 60    # not after the half hour the "all set" page stays up
        app = Care(Net(), units, Tv(), state, card=card, web=web)
        app.run(just_started)
    finally:
        web.close()
        card.show(None)
        if app and app.phase == "wifi":
            app.net.hotspot_down()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
