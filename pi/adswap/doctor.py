"""doctor: is this skipper box installed and working, end to end? and if not, what is the one thing to do next.

  ~/adswap-box/skipper doctor                 the full check (read-only, a few seconds)
  ~/adswap-box/skipper doctor --json          the same, for a coding agent
  ~/adswap-box/skipper doctor --wait-signin   wait (up to 9 min) until youtube tv is signed in on the pi, then check
  ~/adswap-box/skipper doctor --selftest      also flash the cover for half a second (stops adswap-live for ~10 s)

it walks the same path the box does: files and python deps -> the models score a frame -> the desktop and screen ->
the services are enabled and will come back after a reboot -> chromium answers on the devtools port -> youtube tv is
signed in -> something plays -> live.py is running and healthy. every row is

  PASS  fine
  WARN  works, but not the tested setup, or something worth knowing
  WAIT  needs the person at the tv (sign in to youtube tv). nothing is broken
  FAIL  the box will not work until this is fixed; the `fix` line says how

exit 0 = nothing FAILed and nothing WAITs, 2 = only WAITs left (the person's turn), 1 = something FAILed.
privacy: the sign-in check reads cookie NAMES on youtube.com / google.com to tell signed in from signed out, never
their values, and nothing leaves the pi.
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from adswap import control, preflight
from adswap.preflight import FAIL, PASS, WARN, Result

WAIT = "WAIT"
BOX = Path(__file__).resolve().parents[1]                        # ~/adswap-box
UNIT_DIR = Path.home() / ".config/systemd/user"
CORE_UNITS = ("adswap-chromium.service", "adswap-live.service")
STATE_DIR = Path(os.environ.get("ADSWAP_STATE_DIR") or Path.home() / ".local/state/adswap")
AUTOSTART = Path.home() / ".config/labwc/autostart"
AUTOSTART_LINE = "systemctl --user start adswap-live.service &"
CARD_AUTOSTART = "etc/xdg/autostart/skipper-session.desktop"     # sd card boxes: starts setup, then skipper, at every login
# google's session cookies: any of these on youtube.com means a signed-in google account (names only, never values)
SIGNED_IN_COOKIES = {"SID", "__Secure-1PSID", "__Secure-3PSID", "SAPISID", "__Secure-3PAPISID", "LOGIN_INFO"}
COOKIE_URLS = ["https://tv.youtube.com", "https://www.youtube.com", "https://accounts.google.com"]
SIGNIN_HINT = ("on the TV: sign in to YouTube TV in the Chromium window Skipper opened (use the Pi's keyboard and "
               "mouse). Skipper only needs this once; the login is kept in ~/.config/adswap-chromium")


def session_env():
    uid = os.getuid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def sysd(*args, run=subprocess.run):
    """(returncode, stdout stripped) of `systemctl --user ...`; (None, '') if systemctl is missing."""
    try:
        p = run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10, env=session_env())
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""


# ------------------------------------------------------------------ install

def check_files(box=BOX):
    need = {".venv/bin/python": "the venv", "model/model.npz": "the detector", "model/model_ctx.npz": "the detector", "model/model_fast.npz": "the detector",
            "model/mobilenet_v3_small.onnx": "the feature extractor", "assets/nature.jpg": "the cover picture"}
    missing = [f"{rel} ({what})" for rel, what in need.items() if not (Path(box) / rel).exists()]
    if missing:
        fix = "re-run the installer: cd ~/skipper-src && ./install.sh --box"
        if any("onnx" in m for m in missing):
            fix += " (the feature extractor build needs ~3 GB free disk and the network; it prints why it failed)"
        return Result("installed files", FAIL, "missing: " + ", ".join(missing), fix)
    ver = (Path(box) / "VERSION").read_text().split()[0] if (Path(box) / "VERSION").exists() else "unknown"
    return Result("installed files", PASS, f"{box} ({ver})")


def check_deps():
    bad = []
    for mod in ("numpy", "onnxruntime", "cv2", "websocket"):
        try:
            __import__(mod)
        except Exception as e:
            bad.append(f"{mod} ({type(e).__name__})")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell  # noqa: F401
    except Exception as e:
        bad.append(f"gi/GtkLayerShell ({type(e).__name__})")
    if bad:
        return Result("python packages", FAIL, "cannot import " + ", ".join(bad),
                      "cd ~/skipper-src && ./install.sh --box (it re-creates the venv with the system's python3-gi if needed)")
    import onnxruntime
    return Result("python packages", PASS, f"onnxruntime {onnxruntime.__version__}, overlay toolkit ok")


def unit_args(unit="adswap-live.service", unit_dir=UNIT_DIR):
    """the live.py arguments the installed unit runs with (so the model check uses the same files)."""
    try:
        txt = (Path(unit_dir) / unit).read_text()
    except OSError:
        return []
    for line in txt.splitlines():
        if line.startswith("ExecStart="):
            argv = shlex.split(line[len("ExecStart="):].replace("%h", str(Path.home())))
            return argv[argv.index("adswap.live") + 1:] if "adswap.live" in argv else []
    return []


def known_pictures():
    """[(name, picture, is it an ad)]: drawn ones every shipped detector is sure about. they look nothing like tv. they
    show that the two model files fit together and still tell ads from the rest here, not how good the detector is."""
    import numpy as np
    y, x = np.mgrid[0:720, 0:1280]
    card = np.empty((720, 1280, 3), np.uint8)
    card[:] = (160, 80, 20)
    card[180:540, 320:960] = (250, 220, 60)

    def checks(a, b):
        im = np.empty_like(card)
        im[:] = a
        im[(x // 80 + y // 80) % 2 == 0] = b
        return im
    return [("a drawn ad", card, True), ("red and white squares", checks((255, 255, 255), (200, 30, 30)), False),
            ("black and white squares", checks((10, 10, 10), (240, 240, 240)), False)]


def check_models(box=BOX, args=None):
    import numpy as np
    from adswap import live
    args = unit_args() if args is None else args
    opt = lambda k, d: args[args.index(k) + 1] if k in args else d   # noqa: E731
    ctx = "--ctx" in args
    detector = Path(box) / opt("--detector", "model/model_ctx.npz" if ctx else "model/model.npz")
    t0 = time.monotonic()
    det = live.load_detector(str(detector), None, ctx)
    extract = live.Extractor(str(Path(box) / opt("--model", "model/mobilenet_v3_small.onnx")), 2, None)
    feat = np.asarray(extract(np.full((720, 1280, 3), 128, np.uint8)))
    if not np.isfinite(feat).all():
        raise ValueError("the feature extractor gave non-finite numbers")
    det.step(feat)
    ms = 1000 * (time.monotonic() - t0)
    for name, im, is_ad in known_pictures():
        det, feat = live.load_detector(str(detector), None, ctx), np.asarray(extract(im))
        p = [det.step(feat).p_ad for _ in range(5)][-1]
        if (p > 0.5) != is_ad:
            return Result("models", FAIL, f"{detector.name} can't tell ads from the rest: it gives {name} {p:.0%} ad",
                          "cd ~/skipper-src && ./install.sh --box (puts the shipped models back)")
    return Result("models", PASS, f"{detector.name} scores a frame in {ms:.0f} ms (incl. loading) and knows an ad from the rest")


def check_tools():
    need = {"chromium": "plays youtube tv", "wlr-randr": "keeps the tv at 1080p", "wpctl": "mutes the sound during breaks"}
    missing = [f"{t} ({why})" for t, why in need.items() if shutil.which(t) is None]
    if missing:
        return Result("system tools", FAIL, "missing: " + ", ".join(missing),
                      "cd ~/skipper-src && ./install.sh --box (installs chromium, wlr-randr and wireplumber with apt)")
    return Result("system tools", PASS, "chromium, wlr-randr, wpctl")


# ------------------------------------------------------------------ services

def autostart_off():
    """the person chose to open skipper themselves (`skipper autostart off`)."""
    return (Path.home() / ".config/skipper/no-autostart").exists()


def check_units(unit_dir=UNIT_DIR, sd=sysd, by_hand=None):
    by_hand = autostart_off() if by_hand is None else by_hand
    missing = [u for u in CORE_UNITS if not (Path(unit_dir) / u).exists()]
    if missing:
        return Result("services", FAIL, "not installed: " + ", ".join(missing), "cd ~/skipper-src && ./install.sh --box")
    disabled = [] if by_hand else [u for u in CORE_UNITS if sd("is-enabled", u)[1] != "enabled"]
    if disabled:
        return Result("services", FAIL, "not enabled: " + ", ".join(disabled),
                      "systemctl --user enable --now " + " ".join(disabled) + "  (or ./install.sh --box)")
    inactive = [u for u in CORE_UNITS if sd("is-active", u)[1] != "active"]
    if inactive:
        return Result("services", FAIL, ("not running: " if by_hand else "enabled but not running: ") + ", ".join(inactive),
                      "skipper open; if it keeps stopping: journalctl --user -u adswap-live -n 50")
    return Result("services", PASS, "chromium + live running" if by_hand else "chromium + live enabled and running")


def check_reboot(sd=sysd, autostart=AUTOSTART, root="/", by_hand=None):
    """will the box come back on its own after a power cut? desktop auto-login + something that starts the units."""
    if autostart_off() if by_hand is None else by_hand:
        return Result("after a reboot", PASS, "stays closed until you open it (skipper autostart on changes that)")
    who = preflight.autologin_user(root)
    me = os.environ.get("USER") or ""
    target = sd("is-active", "graphical-session.target")[1] == "active"
    card = (Path(root) / CARD_AUTOSTART).exists()
    started = target or card or (autostart.exists() and AUTOSTART_LINE.split(" &")[0] in autostart.read_text())
    if not started:
        return Result("after a reboot", FAIL, "the desktop never starts graphical-session.target and there is no autostart line",
                      f"echo '{AUTOSTART_LINE}' >> ~/.config/labwc/autostart  (./install.sh --box does this)")
    if who != me:
        return Result("after a reboot", WARN, "the desktop does not log in by itself, so Skipper won't start after a reboot",
                      "sudo raspi-config nonint do_boot_behaviour B4  (desktop auto-login)")
    return Result("after a reboot", PASS, "auto-login as " + me + (", units start with the desktop" if target
                                                                     else ", started by the sd card's own autostart" if card else ", started from labwc autostart"))


def check_updates(sd=sysd):
    if Path.home().joinpath(".config/skipper/no-auto-update").exists():
        return Result("automatic updates", WARN, "paused (~/.config/skipper/no-auto-update)", "rm ~/.config/skipper/no-auto-update to resume")
    if sd("is-enabled", "adswap-update.timer")[1] != "enabled":
        return Result("automatic updates", WARN, "off", "systemctl --user enable --now adswap-update.timer")
    return Result("automatic updates", PASS, "nightly, rolls back by itself if a new version doesn't start")


# ------------------------------------------------------------------ the tab

def browser():
    from adswap import player
    return player.Browser(timeout=5.0)


def check_devtools(b):
    try:
        ok = b.eval("1+1") == 2
    except Exception as e:
        return Result("chromium", FAIL, f"no answer on localhost:9222 ({type(e).__name__})",
                      "systemctl --user restart adswap-chromium; if the TV stays black: journalctl --user -u adswap-chromium -n 50 "
                      "(started by hand earlier? close that Chromium first)")
    return Result("chromium", PASS if ok else FAIL, "answers on the devtools port" if ok else "devtools answered oddly")


def signin_state(b):
    """('in' | 'out' | 'signing_in' | 'no_membership', detail). cookie names only, never values."""
    url = b.eval("location.href") or ""
    try:
        names = {c.get("name") for c in b.call("Network.getCookies", urls=COOKIE_URLS).get("cookies", [])}
        cookies = bool(names & SIGNED_IN_COOKIES)
    except Exception:
        cookies = None
    if "accounts.google.com" in url:
        return "signing_in", "the Google sign-in page is open on the TV"
    on_welcome = "tv.youtube.com/welcome" in url or url.rstrip("/").endswith("tv.youtube.com/start")
    if cookies is False or (cookies is None and on_welcome):
        return "out", "YouTube TV is not signed in yet"
    if on_welcome:
        return "no_membership", "signed in to Google, but YouTube TV shows its welcome page"
    if cookies is None and "tv.youtube.com" not in url:
        return "out", f"the tab is on {url[:60] or 'nothing'}"
    return "in", "signed in" + ("" if cookies else " (judged from the page address)")


def check_signin(b, tries=3, sleep=time.sleep):
    # a page that's still loading (just after a start, or a reload) can miss one question: ask again before failing
    for left in reversed(range(tries)):
        try:
            st, detail = signin_state(b)
            break
        except Exception as e:
            if not left:
                return Result("youtube tv sign-in", FAIL, f"could not read the tab ({type(e).__name__})",
                              "systemctl --user restart adswap-chromium")
            sleep(2.0)
    if st == "in":
        return Result("youtube tv sign-in", PASS, detail)
    if st == "no_membership":
        return Result("youtube tv sign-in", WAIT, detail,
                      "this Google account may not have YouTube TV: sign in with the account that does (or start a membership)")
    return Result("youtube tv sign-in", WAIT, detail, SIGNIN_HINT)


def check_playback(b, sleep=time.sleep):
    from adswap import player
    s1 = b.eval(player.STATE_JS) or {}
    if not player.is_watch_url(s1.get("url")):
        return Result("playback", PASS, "nothing playing right now (Skipper starts hiding breaks when you pick a channel)")
    sleep(2.0)
    s2 = b.eval(player.STATE_JS) or {}
    if "t" in s1 and "t" in s2 and s2["t"] > s1["t"] and not s2.get("paused"):
        return Result("playback", PASS, f"video playing ({s2.get('rs', '?')}/4 ready)")
    return Result("playback", WARN, "on a channel, but the video is not moving (paused or loading)",
                  "press play on the TV; if it stays stuck, the self-healer reloads it within a minute")


def check_window(b, look=None):
    """the video can play in a window nobody sees. chromium itself doesn't always know, so this asks the desktop."""
    from adswap import player, toplevel
    try:
        seen = (look or toplevel.look)(b.eval("document.title"), player.session_env())
    except (OSError, LookupError) as e:
        return Result("on the tv", PASS, f"can't tell on this desktop ({str(e)[:80]})")
    if seen == "minimized":
        return Result("on the tv", FAIL, "the browser's window is minimized: the TV shows the desktop",
                      "Skipper brings it back within seconds. if not: systemctl --user restart adswap-chromium")
    return Result("on the tv", PASS, "the browser's window is up" if seen else "can't tell which window is Skipper's")


def check_live(state_dir=STATE_DIR, now=None):
    s = control.read_status(state_dir, now=now)
    if not s.get("alive"):
        return Result("skipper", FAIL, "live.py is not writing its status (not running, or crashing)",
                      "journalctl --user -u adswap-live -n 50 shows why; then systemctl --user restart adswap-live")
    health = s.get("health", "?")
    if not s.get("enabled", True):
        return Result("skipper", WARN, "running, but switched off from the phone remote", "turn it back on in the remote")
    detail = f"running, health {health}" + (f", state {s['state']}" if s.get("state") else "")
    return Result("skipper", PASS if health in ("ok", "starting", "no_video") else WARN, detail,
                  "" if health in ("ok", "starting", "no_video") else "the self-healer is on it; if it lasts >5 min: journalctl --user -u adswap-live -n 50")


def run_selftest(box=BOX, sd=sysd, run=subprocess.run, echo=None):
    """the cover path, for real: stop live, put the overlay up for 0.5 s and take it down, start live again."""
    args = unit_args()
    if not args:
        return Result("cover selftest", FAIL, "adswap-live.service not installed", "cd ~/skipper-src && ./install.sh --box")
    was = sd("is-active", "adswap-live.service")[1] == "active"
    if was:
        sd("stop", "adswap-live.service")
    try:
        p = run([str(Path(box) / ".venv/bin/python"), "-m", "adswap.live", *args, "--selftest"], cwd=str(box),
                capture_output=True, text=True, timeout=120, env={**session_env(), "WAYLAND_DISPLAY": "wayland-0"})
    finally:
        if was:
            sd("start", "adswap-live.service")
    lines = [ln for ln in (p.stdout + p.stderr).splitlines() if ln.strip()]
    if echo:
        for ln in lines:
            echo(ln)
    tail = next((ln for ln in reversed(lines) if ln.startswith("selftest:")), lines[-1] if lines else "no output")
    if p.returncode == 0:
        return Result("cover selftest", PASS, "overlay went up and down, tab muted and unmuted")
    return Result("cover selftest", FAIL, tail[:160], "run it by hand to see the table: ~/adswap-box/skipper selftest")


# ------------------------------------------------------------------ the whole walk

def safe(name, fn, *a):
    try:
        return fn(*a)
    except Exception as e:
        return Result(name, FAIL, f"{type(e).__name__}: {str(e)[:140]}", "cd ~/skipper-src && ./install.sh --box, then run the doctor again")


def run_all(selftest=False):
    files = safe("installed files", check_files)
    rows = [files, safe("python packages", check_deps)]
    if files.status == PASS:   # a missing model file already says what to do; don't repeat it as a load error
        rows.append(safe("models", check_models))
    rows += [safe("system tools", check_tools), preflight.check_desktop(), preflight.check_screen(),
            safe("services", check_units), safe("after a reboot", check_reboot), safe("automatic updates", check_updates)]
    b = browser()
    dev = safe("chromium", check_devtools, b)
    rows.append(dev)
    if dev.status == PASS:
        rows.append(safe("on the tv", check_window, b))
        rows.append(safe("youtube tv sign-in", check_signin, b))
        rows.append(safe("playback", check_playback, b))
    rows.append(safe("skipper", check_live))
    if selftest:
        b.close()
        rows.append(safe("cover selftest", run_selftest))
    b.close()
    return rows


def verdict(rows):
    """(exit code, one sentence: the next thing to do)."""
    fails = [r for r in rows if r.status == FAIL]
    waits = [r for r in rows if r.status == WAIT]
    if fails:
        return 1, f"fix first: {fails[0].name}: {fails[0].fix or fails[0].detail}"
    if waits:
        return 2, f"your turn: {waits[0].fix}"
    return 0, "all good: Skipper is installed, signed in and running. pick a game on the TV."


def report(rows, out=print):
    w = max(len(r.name) for r in rows)
    out(f"{'check':<{w}}  result  detail")
    for r in rows:
        out(f"{r.name:<{w}}  {r.status:<6}  {r.detail}")
        if r.fix and r.status != PASS:
            out(f"{'':<{w}}          fix: {r.fix}")
    code, nxt = verdict(rows)
    out("")
    out(f"doctor: {nxt}")
    return code


def wait_signin(timeout_s, out=print, sleep=time.sleep, clock=time.monotonic, make_browser=browser):
    """poll the sign-in every 5 s until it is done (True) or timeout_s passes (False). a line every 30 s."""
    t0, last = clock(), -1e9
    while True:
        b = make_browser()
        try:
            st, detail = signin_state(b)
        except Exception as e:
            st, detail = "error", f"chromium not answering ({type(e).__name__})"
        finally:
            b.close()
        if st == "in":
            out("signed in to YouTube TV")
            return True
        if clock() - last >= 30:
            left = max(0, timeout_s - (clock() - t0))
            out(f"waiting for the YouTube TV sign-in on the TV ({detail}); {left / 60:.0f} min left")
            last = clock()
        if clock() - t0 >= timeout_s:
            return False
        sleep(5.0)


def main(argv=None):
    ap = argparse.ArgumentParser(description="is this skipper box installed and working? (read-only unless --selftest)")
    ap.add_argument("--json", action="store_true", help="print {rows, exit, next} as json (for a coding agent)")
    ap.add_argument("--selftest", action="store_true", help="also put the cover up for 0.5 s (stops adswap-live ~10 s)")
    ap.add_argument("--wait-signin", nargs="?", type=float, const=540.0, metavar="SECS",
                    help="first wait until youtube tv is signed in (default 540 s, under a coding agent's 10 min tool limit)")
    ap.add_argument("--selftest-only", action="store_true", help=argparse.SUPPRESS)   # `skipper selftest`: just the table
    ap.add_argument("--models-only", action="store_true", help=argparse.SUPPRESS)     # install.sh --update asks this
    a = ap.parse_args(argv)
    if a.models_only:
        r = safe("models", check_models)
        print(f"{r.status}: {r.detail}")
        return 0 if r.status == PASS else 1
    if a.selftest_only:
        r = run_selftest(echo=print)
        print(f"{r.status}: {r.detail}" + (f"\nfix: {r.fix}" if r.fix and r.status != PASS else ""))
        return 0 if r.status == PASS else 1
    if a.wait_signin is not None:
        if not wait_signin(a.wait_signin, out=(lambda s: print(s, file=sys.stderr)) if a.json else print):
            if not a.json:
                print("still not signed in: run this again to keep waiting")
    rows = run_all(selftest=a.selftest)
    if a.json:
        code, nxt = verdict(rows)
        print(json.dumps({"rows": [r.as_dict() for r in rows], "exit": code, "next": nxt}, indent=1))
        return code
    return report(rows)


if __name__ == "__main__":
    raise SystemExit(main())
