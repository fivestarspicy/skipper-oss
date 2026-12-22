"""preflight: can this machine run a skipper box? read-only, stdlib only, runs on the system python3 before any
install (install.sh runs it first; `./install.sh --check` runs only this).

  PYTHONPATH=pi python3 -m adswap.preflight [--player] [--json]

each check is PASS, WARN (works, but not the tested setup) or FAIL (install would fail or the box would not work).
every WARN / FAIL comes with a `fix`: one line a person or their coding agent can act on. exit 0 = no FAIL.

what it checks: 64-bit userland, raspberry pi model and RAM, the os and python, free disk, sudo without a password
prompt (a coding agent has no terminal to type one into), the network hosts the install downloads from, what else runs here, and for
--player: a wayland desktop session that comes back by itself after a reboot, a connected screen, devtools port free.
nothing here changes the machine. SKIPPER_IMAGE_BUILD=1 (an sd-card image build in a chroot) keeps only the checks
that make sense there: user, 64-bit, os, python, disk, network.
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
MIN_DISK_GB = 1.5        # chromium (if missing) + venv + runtime take ~0.6 GB; the rest is room to spare
MIN_RAM_PLAYER_GB = 3.4  # a "4 GB" pi reports ~3.7-3.9 GiB; chromium + youtube tv + the detector need it
MIN_PY = (3, 11)
HOSTS = ("pypi.org", "files.pythonhosted.org", "github.com")
TESTED_CODENAMES = ("trixie",)
OK_CODENAMES = ("bookworm", "trixie")
# for a pi whose current system can't run skipper. nobody should wipe a working setup for this
SPARE_CARD = ("no need to wipe this Pi: put Skipper on a spare microSD card (https://skipper.ad/#install, \"Start fresh\") and "
              "swap cards when you want to watch. your current card or SSD stays as it is")
# whole-system images that aren't a desktop you can add a program to
APPLIANCES = {"haos": "Home Assistant OS", "hassos": "Home Assistant OS", "libreelec": "LibreELEC", "osmc": "OSMC",
              "recalbox": "Recalbox", "batocera": "Batocera", "volumio": "Volumio", "alpine": "Alpine Linux"}


class Result:
    __slots__ = ("name", "status", "detail", "fix")

    def __init__(self, name, status, detail="", fix=""):
        self.name, self.status, self.detail, self.fix = name, status, detail, fix

    def as_dict(self):
        return {"check": self.name, "result": self.status, "detail": self.detail, "fix": self.fix}


def _read(root, rel):
    try:
        return (Path(root) / rel.lstrip("/")).read_text(errors="replace")
    except OSError:
        return None


def _run(cmd, timeout=5, env=None):
    """(returncode, stdout) or (None, '') if it could not run."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


# ------------------------------------------------------------------ checks (each returns a Result)

def check_user(uid=None):
    uid = os.getuid() if uid is None else uid
    if uid == 0:
        return Result("user", FAIL, "running as root",
                      "run as the desktop user (e.g. pi), not with sudo: the installer asks for sudo itself")
    return Result("user", PASS, os.environ.get("USER") or str(uid))


def check_arch(machine=None, dpkg_arch=None):
    """64-bit kernel AND 64-bit userland. raspberry pi os 32-bit often runs a 64-bit kernel, so uname alone lies."""
    import platform
    machine = machine or platform.machine()
    if dpkg_arch is None:
        rc, out = _run(["dpkg", "--print-architecture"])
        dpkg_arch = out.strip() if rc == 0 else ""
    if dpkg_arch in ("arm64", "amd64") or (not dpkg_arch and machine in ("aarch64", "x86_64")):
        return Result("64-bit os", PASS, f"{machine}" + (f", userland {dpkg_arch}" if dpkg_arch else ""))
    return Result("64-bit os", FAIL, f"kernel {machine}, userland {dpkg_arch or '?'}",
                  "Skipper needs a 64-bit system, and a 32-bit one can't be switched in place. " + SPARE_CARD)


def pi_model(root="/"):
    m = _read(root, "/proc/device-tree/model") or _read(root, "/sys/firmware/devicetree/base/model") or ""
    return m.replace("\x00", "").strip()


def mem_gb(root="/"):
    m = re.search(r"^MemTotal:\s+(\d+)\s*kB", _read(root, "/proc/meminfo") or "", re.M)
    return int(m.group(1)) / 1024 / 1024 if m else None


def check_model(root="/", player=True):
    model = pi_model(root)
    if not model:
        return Result("raspberry pi", WARN if player else PASS, "not a raspberry pi (no device-tree model)",
                      "fine for a detector-only install; the box itself is tested on a Raspberry Pi 5" if player else "")
    if "Raspberry Pi 5" in model or "Compute Module 5" in model:
        return Result("raspberry pi", PASS, model)
    if "Raspberry Pi 4" in model or "Compute Module 4" in model or "Raspberry Pi 400" in model:
        return Result("raspberry pi", WARN, model, "a Pi 4 is the untested minimum; a Pi 5 is recommended")
    if player:
        return Result("raspberry pi", FAIL, model,
                      "player mode needs a Raspberry Pi 5 (or at least a Pi 4 with 4 GB): older Pis can't run "
                      "Chromium, YouTube TV and the detector together")
    return Result("raspberry pi", WARN, model, "older Pis are not supported for the box; detector-only may work")


def check_ram(root="/", player=True):
    gb = mem_gb(root)
    if gb is None:
        return Result("memory", WARN, "unknown (no /proc/meminfo)")
    if player and gb < MIN_RAM_PLAYER_GB:
        return Result("memory", FAIL, f"{gb:.1f} GB",
                      "player mode needs a Pi with 4 GB of RAM or more (8 GB recommended)")
    return Result("memory", PASS, f"{gb:.1f} GB")


def os_release(root="/"):
    out = {}
    for line in (_read(root, "/etc/os-release") or "").splitlines():
        k, _, v = line.partition("=")
        if k:
            out[k.strip()] = v.strip().strip('"')
    return out


def check_os(root="/"):
    r = os_release(root)
    ids = {r.get("ID", "")} | set(r.get("ID_LIKE", "").split())
    name = r.get("PRETTY_NAME") or r.get("ID") or "unknown"
    code = r.get("VERSION_CODENAME", "")
    if r.get("ID", "").lower() in APPLIANCES:
        return Result("os", FAIL, name, f"{APPLIANCES[r['ID'].lower()]} is a complete system of its own, so Skipper can't be "
                      "added to it. " + SPARE_CARD)
    if r.get("ID") not in ("debian", "raspbian"):
        return Result("os", WARN, name, "only Raspberry Pi OS / Debian are tested; apt packages may be named differently"
                      + ("" if ids & {"debian"} else " or missing"))
    if code in TESTED_CODENAMES:
        return Result("os", PASS, name)
    if code in OK_CODENAMES:
        return Result("os", WARN, name, "works, but the tested setup is Raspberry Pi OS based on Debian 13 (trixie)")
    return Result("os", FAIL, name,
                  "this release is too old for the packages Skipper needs. " + SPARE_CARD)


def check_python(version=None):
    v = version or sys.version_info[:3]
    s = ".".join(map(str, v))
    if tuple(v[:2]) < MIN_PY:
        return Result("python", FAIL, s, "python 3.11 or newer is needed: use current Raspberry Pi OS (64-bit)")
    return Result("python", PASS, s)


def check_disk(path, min_gb=MIN_DISK_GB):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    free = shutil.disk_usage(p).free / 1e9
    if free < min_gb:
        return Result("disk space", FAIL, f"{free:.1f} GB free at {p}",
                      f"free at least {min_gb:.0f} GB (sudo apt clean; remove old downloads), or use a bigger SD card / SSD")
    return Result("disk space", PASS, f"{free:.1f} GB free at {p}")


def has_terminal():
    """is there a terminal to type a password in? sudo reads /dev/tty, not stdin: under `curl ... | bash` stdin is the
    script itself, and the terminal is still there. (raspberry pi os asks for a sudo password since april 2026.)"""
    try:
        os.close(os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY))
        return True
    except OSError:
        return False


def missing_packages(player=True, run=_run):
    """the apt packages install.sh would add (keep in step with apt_pkgs there). none = it doesn't use sudo at all."""
    want = ["python3-venv"] + (["python3-gi", "gir1.2-gtklayershell-0.1", "chromium", "wlr-randr", "wireplumber"] if player else [])
    return [p for p in want if run(["dpkg-query", "-W", "-f=${db:Status-Status}", p]) != (0, "installed")]


def check_sudo(tty=None, run=_run, missing=None):
    """the installer needs apt, if a package is missing. a coding agent's shell has no terminal, so a sudo password prompt would hang or fail."""
    if missing == []:
        return Result("sudo", PASS, "not needed: every system package is already here")
    if shutil.which("sudo") is None:
        return Result("sudo", FAIL, "sudo not installed", "install sudo and give this user sudo rights")
    rc, _ = run(["sudo", "-n", "true"])
    if rc == 0:
        return Result("sudo", PASS, "works without a password prompt")
    tty = has_terminal() if tty is None else tty
    if tty:
        return Result("sudo", PASS, "will ask for your password if a system package is missing")
    return Result("sudo", FAIL, "needs a password and there is no terminal to type it in",
                  "in your own terminal on the Pi run `sudo -v` (good for about 5 minutes), then run this again right away; "
                  "or run ./install.sh yourself")


def _https_reachable(host, timeout=8.0):
    """any http answer at all (even 404) = reachable. urllib honors https_proxy, like pip and curl do."""
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://{host}/", method="HEAD",
                                                      headers={"User-Agent": "skipper-preflight"}), timeout=timeout).close()
    except urllib.error.HTTPError:
        pass


def check_network(hosts=HOSTS, timeout=8.0, connect=None):
    connect = connect or (lambda h: _https_reachable(h, timeout))
    bad = []
    for h in hosts:
        try:
            connect(h)
        except OSError as e:
            bad.append(f"{h} ({type(e).__name__})")
    if bad:
        return Result("network", FAIL, "cannot reach " + ", ".join(bad),
                      "connect the Pi to the internet (check Wi-Fi / cable, DNS, any firewall or proxy) and retry")
    return Result("network", PASS, "reaches " + ", ".join(hosts))


def wayland_sockets(runtime_dir):
    try:
        return sorted(p.name for p in Path(runtime_dir).iterdir() if re.fullmatch(r"wayland-\d+", p.name))
    except OSError:
        return []


def desktop_installed(root="/"):
    """any wayland or x11 session a login screen could start."""
    return any(next(Path(root, d).glob("*.desktop"), None) for d in ("usr/share/wayland-sessions", "usr/share/xsessions"))


# other things people run on a pi, by process name: what to know when skipper joins them. nothing here blocks an install
FULLSCREEN_APPS = {"kodi.bin": "Kodi", "kodi": "Kodi", "kodi-wayland": "Kodi", "emulationstatio": "EmulationStation",
                   "steamlink": "Steam Link", "moonlight-qt": "Moonlight"}
SERVICES = {"pihole-FTL": "Pi-hole", "hass": "Home Assistant", "dockerd": "Docker", "Plex Media Serv": "Plex",
            "jellyfin": "Jellyfin", "smbd": "file sharing", "octoprint": "OctoPrint", "homebridge": "Homebridge",
            "mosquitto": "Mosquitto", "node-red": "Node-RED"}


def check_neighbours(procs=None):
    """what else this pi does. skipper opens no ports by default, so services aren't in its way; a second full-screen
    program is."""
    procs = running_procs() if procs is None else procs
    full = sorted({n for p, n in FULLSCREEN_APPS.items() if p in procs})
    svc = sorted({n for p, n in SERVICES.items() if p in procs})
    if full:
        return Result("also on this pi", WARN, ", ".join(full + svc),
                      f"{full[0]} and Skipper both want the whole screen. say no when it asks about opening by itself, or run "
                      "`skipper autostart off`, and open Skipper when you want it")
    return Result("also on this pi", PASS, (", ".join(svc) + ": can stay, Skipper doesn't touch it") if svc else "nothing that gets in the way")


def check_desktop(runtime_dir=None, procs=None, root="/"):
    """the overlay is a wayland layer-shell surface: it needs a wlroots desktop (labwc, raspberry pi os' default)."""
    runtime_dir = runtime_dir or f"/run/user/{os.getuid()}"
    socks = wayland_sockets(runtime_dir)
    procs = running_procs() if procs is None else procs
    comp = next((c for c in ("labwc", "wayfire", "sway") if c in procs), None)
    if not socks:
        x11 = "Xorg" in procs
        if not x11 and not desktop_installed(root):
            return Result("desktop session", FAIL, "this Pi has no desktop (Raspberry Pi OS Lite, or a server setup)",
                          "Skipper plays YouTube TV on a screen, so it needs one. " + SPARE_CARD)
        return Result("desktop session", FAIL, "no wayland desktop running for this user" + (" (X11 is running)" if x11 else ""),
                      "this changes how the Pi starts, so check that suits what else it does: boot to the desktop with auto-login on Wayland: `sudo raspi-config nonint do_boot_behaviour B4` and "
                      "`sudo raspi-config nonint do_wayland W3` (labwc), then `sudo reboot`. if another user is logged in on the "
                      "desktop, install as that user")
    if "wayland-0" not in socks:
        return Result("desktop session", WARN, f"wayland socket is {socks[0]}, the units expect wayland-0",
                      f"edit WAYLAND_DISPLAY in ~/.config/systemd/user/adswap-*.service to {socks[0]}")
    if comp is None:
        return Result("desktop session", WARN, "wayland is up but the compositor is not labwc",
                      "tested on labwc (Raspberry Pi OS default): `sudo raspi-config nonint do_wayland W3`, then reboot")
    return Result("desktop session", PASS, f"{comp} on wayland-0")


def running_procs(root="/"):
    names = set()
    try:
        for p in Path(root, "proc").iterdir():
            if p.name.isdigit():
                try:
                    names.add((p / "comm").read_text().strip())
                except OSError:
                    pass
    except OSError:
        pass
    return names


def autologin_user(root="/"):
    """the user lightdm logs in by itself at boot (raspberry pi os' desktop autologin), or None."""
    confs = [Path(root, "etc/lightdm/lightdm.conf"), *sorted(Path(root, "etc/lightdm/lightdm.conf.d").glob("*.conf"))]
    for p in confs:
        try:
            txt = p.read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r"^\s*autologin-user\s*=\s*(\S+)", txt, re.M)
        if m:
            return m.group(1)
    for rel in ("/etc/gdm3/daemon.conf", "/etc/gdm3/custom.conf"):
        txt = _read(root, rel) or ""
        if re.search(r"^\s*AutomaticLoginEnable\s*=\s*true", txt, re.M | re.I):
            m = re.search(r"^\s*AutomaticLogin\s*=\s*(\S+)", txt, re.M)
            if m:
                return m.group(1)
    return None


def check_autologin(root="/", user=None):
    user = user or os.environ.get("USER") or ""
    who = autologin_user(root)
    if who and who == user:
        return Result("desktop auto-login", PASS, f"logs in as {who} at boot")
    if who:
        return Result("desktop auto-login", WARN, f"auto-logs in as {who}, not {user}",
                      f"install as {who}, or switch auto-login to {user} in raspi-config (System Options > Auto Login)")
    return Result("desktop auto-login", WARN, "the desktop waits for a login after a reboot (Skipper opens after someone logs in)",
                  "fine if you like it that way. to skip the login: `sudo raspi-config nonint do_boot_behaviour B4` (desktop, auto-login)")


def connected_screens(root="/"):
    out = []
    for st in sorted(Path(root, "sys/class/drm").glob("card*-*/status")):
        try:
            if st.read_text().strip() == "connected":
                out.append(st.parent.name.split("-", 1)[1])
        except OSError:
            pass
    return out


def check_screen(root="/"):
    scr = connected_screens(root)
    if scr:
        return Result("screen", PASS, ", ".join(scr))
    return Result("screen", WARN, "no screen connected on HDMI right now",
                  "plug the TV into the Pi's HDMI port (HDMI 0, next to the power socket on a Pi 5) and turn it on; you'll "
                  "need it to sign in to YouTube TV")


def check_port(port=9222, owner=None):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
    except OSError:
        return Result("devtools port", PASS, f"{port} free")
    # something answers: fine if it is skipper's own chromium (a re-install)
    try:
        import urllib.request
        v = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2))
        return Result("devtools port", PASS, f"{port} in use by {v.get('Browser', 'a browser')} (skipper's chromium?)")
    except Exception:
        return Result("devtools port", WARN, f"something else listens on localhost:{port}",
                      f"stop whatever uses port {port} (`ss -ltnp | grep {port}`): skipper's chromium needs it")


def image_build():
    """SKIPPER_IMAGE_BUILD=1: install.sh runs inside an sd-card image build (an arm64 chroot: no desktop, no systemd,
    no tty, the build host's hardware). only the checks that still mean something there run."""
    return os.environ.get("SKIPPER_IMAGE_BUILD") == "1"


def run_all(player=True, dest=None, net=True, root="/", image=None):
    dest = dest or os.environ.get("ADSWAP_HOME") or str(Path.home() / "adswap-box")
    image = image_build() if image is None else image
    if image:
        rows = [check_user(), check_arch(), check_os(root), check_python(), check_disk(dest)]
        return rows + ([check_network()] if net else [])
    rows = [check_user(), check_arch(), check_model(root, player), check_ram(root, player), check_os(root),
            check_python(), check_disk(dest), check_sudo(missing=missing_packages(player))]
    if net:
        rows.append(check_network())
    if player:
        rows += [check_desktop(root=root), check_autologin(root), check_screen(root), check_port(), check_neighbours()]
    return rows


def report(rows, out=print, title="preflight", brief=False):
    """brief (the installer): the rows that need reading, and one line for the rest."""
    if brief:
        ok = [r for r in rows if r.status == PASS]
        rows = [r for r in rows if r.status != PASS]
        out(f"  ok   {len(ok)} checks passed" + ("" if rows else ", nothing to fix"))
        for r in rows:
            out(f"  {r.status:<4} {r.name}: {r.detail}")
            if r.fix:
                out(f"       {'fix' if r.status == FAIL else 'note'}: {r.fix}")
        return 1 if any(r.status == FAIL for r in rows) else 0
    w = max(len(r.name) for r in rows)
    out(f"{'check':<{w}}  result  detail")
    for r in rows:
        out(f"{r.name:<{w}}  {r.status:<6}  {r.detail}")
        if r.fix and r.status != PASS:
            out(f"{'':<{w}}          fix: {r.fix}")
    failed = [r.name for r in rows if r.status == FAIL]
    warned = [r.name for r in rows if r.status == WARN]
    out(f"{title}: " + (f"FAILED ({', '.join(failed)})" if failed else "ok" + (f" with warnings ({', '.join(warned)})" if warned else "")))
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="can this machine run a skipper box? (read-only)")
    ap.add_argument("--player", action="store_true", help="also check what player mode needs (desktop, screen, ram)")
    ap.add_argument("--no-network", action="store_true", help="skip the network check")
    ap.add_argument("--json", action="store_true", help="print a json list instead of the table")
    ap.add_argument("--brief", action="store_true", help="one line for everything that passed")
    a = ap.parse_args(argv)
    rows = run_all(player=a.player, net=not a.no_network)
    if a.json:
        print(json.dumps([r.as_dict() for r in rows], indent=1))
        return 1 if any(r.status == FAIL for r in rows) else 0
    return report(rows, brief=a.brief)


if __name__ == "__main__":
    raise SystemExit(main())
