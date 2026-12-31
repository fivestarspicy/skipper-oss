"""self-update: install the latest github release of skipper on this box, safely.

run by adswap-update.timer once a night (04:00 + up to an hour, so a fleet doesn't all restart at once). one run:

  1. asks github for the latest release. not newer than what is installed = nothing to do.
  2. downloads the release tarball and its SHA256SUMS, checks the hash, checks the tarball holds only plain files
     under one folder and that its VERSION matches the release tag. any mismatch = stop, nothing changed.
  3. snapshots the installed code (everything install.sh replaces, plus the user units it copied) to
     ~/adswap-box/.updates/rollback-<old version>.tar.gz. the venv, model/*.onnx and your cover pictures are kept as-is.
  4. runs the NEW release's `install.sh --update` (no apt, no sudo, no prompts): copies the runtime, pip installs
     requirements, refreshes the user units that are already installed.
  5. checks the new code imports, restarts the skipper units that were running, waits, and checks they stay up.
  6. if 4 or 5 fails: puts the snapshot back, reinstalls the old requirements, restarts the units again.
  7. if the power goes out during 4-6: .updates/in-progress.json is still there on the next run, which puts the
     snapshot back first (VERSION alone can't tell: it is copied before the packages are) and then tries again.

the result goes to ~/.local/state/adswap/update.json and the journal (journalctl --user -u adswap-update).

  python -m adswap.update --check      what's installed, what's out, would it update
  python -m adswap.update              update now if there is something newer (what the timer runs)
  python -m adswap.update --rollback   put the previous version back by hand. the version you left is skipped from then
                                       on (.updates/skip.json); the next newer one is installed as usual
  python -m adswap.update --recover    undo an update that was cut off, nothing else (what the unit runs first)
  python -m adswap.update --force      install the latest release even if it isn't newer, or was rolled back before

stop automatic updates: touch ~/.config/skipper/no-auto-update (or systemctl --user disable --now adswap-update.timer).
a private repo: put a read-only github token (fine-grained, contents: read on that repo) in
~/.config/skipper/github.token. it is only ever sent to api.github.com, never to the download mirror.
"""
import argparse
import fcntl
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("adswap.update")

REPO = "fivestarspicy/skipper-oss"
API = "https://api.github.com"
BOX = Path(__file__).resolve().parents[1]                       # ~/adswap-box
CONF = Path.home() / ".config/skipper"
STATE = Path.home() / ".local/state/adswap"
UNIT_DIR = Path.home() / ".config/systemd/user"
UNITS = ("adswap-chromium.service", "adswap-live.service", "adswap-queue.service", "adswap-remote.service")
KEEP = (".venv", ".updates", ".onnx-build", "assets", "model/mobilenet_v3_small.onnx")  # never snapshot/replace
SETTLE_S = 45.0          # how long the restarted units must stay up
KEEP_SNAPSHOTS = 2
MAX_DOWNLOAD = 200 * 1024 * 1024


# ---------------------------------------------------------------- versions

_VER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(\d+)-g[0-9a-f]+)?(-dirty)?$")


def parse_version(s):
    """'v1.2.3' -> (1, 2, 3, 0). 'v1.2.3-4-gabc' (4 commits past the tag) -> (1, 2, 3, 4). else None."""
    m = _VER.match((s or "").strip())
    if not m:
        return None
    return (int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0))


def installed_version(box=BOX):
    try:
        return (Path(box) / "VERSION").read_text().split()[0]
    except (OSError, IndexError):
        return "unknown"


def should_update(installed, latest):
    """(yes/no, why). a box built from a git checkout with local edits ('-dirty') is never touched."""
    lv = parse_version(latest)
    if lv is None:
        return False, f"latest release tag {latest!r} is not vX.Y.Z"
    if (installed or "").endswith("-dirty"):
        return False, f"installed {installed} has local changes; not overwriting them"
    iv = parse_version(installed)
    if iv is None:
        return True, f"installed version {installed!r} is not a release; moving to {latest}"
    if lv[:3] > iv[:3]:
        return True, f"{installed} -> {latest}"
    return False, f"up to date ({installed}, latest {latest})"


# ---------------------------------------------------------------- github

def read_token(path=None):
    p = Path(path) if path else CONF / "github.token"
    try:
        t = p.read_text().splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return t or None


class _DropAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """github answers asset downloads with a redirect to a signed storage url. urllib would carry our token along;
    drop it when the host changes, so the token only ever goes to api.github.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            for h in ("Authorization", "authorization"):
                new.headers.pop(h, None)
                new.unredirected_hdrs.pop(h, None)
        return new


_opener = urllib.request.build_opener(_DropAuthOnRedirect)


def http_get(url, token=None, accept="application/vnd.github+json", limit=MAX_DOWNLOAD, timeout=60.0):
    headers = {"User-Agent": "skipper-update", "Accept": accept}
    if token and urllib.parse.urlsplit(url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    with _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{url}: bigger than {limit} bytes")
    return data


def latest_release(repo=REPO, token=None, get=http_get):
    """{'tag': 'v1.2.3', 'assets': {name: api url}} for the newest published (non-draft, non-prerelease) release."""
    try:
        rel = json.loads(get(f"{API}/repos/{repo}/releases/latest", token=token, limit=1 << 20))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(f"no release found for {repo} (none published yet, or the repo is private and "
                               f"{CONF / 'github.token'} is missing)") from None
        raise
    return {"tag": rel["tag_name"], "assets": {a["name"]: a["url"] for a in rel.get("assets", [])}}


def tarball_name(tag):
    return f"skipper-{tag}.tar.gz"


# ---------------------------------------------------------------- verify + unpack

def check_sha256(data, sums_text, name):
    want = None
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            want = parts[0].lower()
    if want is None:
        raise ValueError(f"SHA256SUMS has no line for {name}")
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise ValueError(f"{name}: sha256 {got} does not match the release's {want}")


def safe_extract(data, dest, tag):
    """unpack the release tarball into dest. only regular files and folders, all under one top folder, no '..',
    no absolute paths, no links, no devices. returns the top folder. checks VERSION == tag."""
    dest = Path(dest)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        members = tf.getmembers()
        tops = set()
        for m in members:
            p = Path(m.name)
            if m.name.startswith("/") or ".." in p.parts or not (m.isfile() or m.isdir()):
                raise ValueError(f"refusing tarball entry {m.name!r}")
            if p.parts and p.parts[0] not in ("", "."):
                tops.add(p.parts[0])
        if len(tops) != 1:
            raise ValueError(f"tarball should hold one top folder, has {sorted(tops)}")
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(dest, members=members, **kw)
    top = dest / tops.pop()
    v = installed_version(top)
    if v != tag:
        raise ValueError(f"tarball VERSION says {v!r}, release tag is {tag!r}")
    for need in ("install.sh", "pi/adswap/update.py", "requirements.txt"):
        if not (top / need).is_file():
            raise ValueError(f"tarball is missing {need}")
    return top


# ---------------------------------------------------------------- snapshot / rollback

def _kept(rel):
    return any(rel == k or rel.startswith(k + "/") for k in KEEP)


def code_files(box):
    """every file under the box that an install replaces (not the venv, the onnx, cover pictures, snapshots)."""
    box = Path(box)
    out = []
    for p in sorted(box.rglob("*")):
        rel = p.relative_to(box).as_posix()
        if p.is_file() and not p.is_symlink() and not _kept(rel) and "__pycache__" not in p.parts:
            out.append(rel)
    return out


def snapshot(box, unit_dir, out_path):
    """tar.gz of the installed code + the adswap-* user units. returns the list of code files in it."""
    files = code_files(box)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".part")
    with tarfile.open(tmp, "w:gz") as tf:
        for rel in files:
            tf.add(Path(box) / rel, arcname=f"box/{rel}", recursive=False)
        for u in sorted(Path(unit_dir).glob("adswap-*")) if Path(unit_dir).is_dir() else []:
            if u.is_file():
                tf.add(u, arcname=f"units/{u.name}", recursive=False)
    os.replace(tmp, out_path)
    return files


def restore(box, unit_dir, snap_path):
    """put a snapshot back: code files as they were, files the newer version added removed, units as they were."""
    box, unit_dir = Path(box), Path(unit_dir)
    (box / ".updates").mkdir(parents=True, exist_ok=True)
    with tarfile.open(snap_path, "r:gz") as tf:
        members = tf.getmembers()
        old_code = {m.name[4:] for m in members if m.name.startswith("box/")}
        for rel in code_files(box):
            if rel not in old_code:
                (box / rel).unlink()
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        with tempfile.TemporaryDirectory(dir=box / ".updates") as t:
            tf.extractall(t, members=members, **kw)
            for rel in old_code:
                dst = box / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(t) / "box" / rel, dst)
            units = Path(t) / "units"
            if units.is_dir():
                unit_dir.mkdir(parents=True, exist_ok=True)
                for u in units.iterdir():
                    shutil.copy2(u, unit_dir / u.name)


def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _marker(box):
    return Path(box) / ".updates" / "in-progress.json"


def begin(box, snap, units, current, tag, **more):
    """note on disk that the box is about to change, and which snapshot puts version `current` back. both are on the card before the
    first file is touched, so a power cut at any later point is seen by recover()."""
    m = _marker(box)
    tmp = m.with_suffix(".tmp")
    tmp.write_text(json.dumps({"from": current, "to": tag, "snapshot": snap.name, "units": list(units), **more}))
    keep = m.parent / "update.py"       # this updater, out of the new release's way: --recover runs from here
    if Path(__file__).resolve() != keep.resolve():
        shutil.copyfile(__file__, keep)
    for p in (snap, keep, tmp):
        _fsync(p)
    os.replace(tmp, m)
    _fsync(m.parent)


def finish(box):
    """the box is whole again (updated or rolled back): get it all onto the card, then drop the note."""
    os.sync()
    _marker(box).unlink(missing_ok=True)
    _fsync(_marker(box).parent)


def _skip_file(box):
    return Path(box) / ".updates" / "skip.json"


def write_skip(box, version, by, detail=""):
    """don't install `version`, or anything older than it, again by itself: someone went back from it (by="you"), or it
    didn't start here (by="failed"). after going back twice it's still the newest one left. on the card before it returns."""
    old = _read_json(_skip_file(box))
    ov, nv = parse_version(str(old.get("version"))), parse_version(version)
    if nv is None or (ov and ov > nv):
        return
    f = _skip_file(box)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": version, "by": by, "detail": detail[:300]}))
    _fsync(tmp)
    os.replace(tmp, f)
    _fsync(f.parent)


def skipping(box, state_dir=STATE):
    """{"version", "by", "detail"} while this box is staying behind a version on purpose, else None."""
    s = _read_json(_skip_file(box))
    if not s:                       # noted by an older updater, which only had update.json
        last = _read_json(Path(state_dir) / "update.json")
        if last.get("result") == "rolled_back":
            s = {"version": last.get("latest"), "by": "failed", "detail": last.get("detail", "")}
    sv, iv = parse_version(str(s.get("version"))), parse_version(installed_version(box))
    return s if sv and (iv is None or iv < sv) else None


def why_skipping(s, installed):
    left = (f"you went back from {s['version']}" if s.get("by") == "you" else f"{s['version']} didn't work here")
    return f"staying on {installed}: {left}, so that one is skipped. the next newer version is installed as usual"


GET_IT_ANYWAY = "to install it anyway: skipper update --force"


def held_back(box, tag, state_dir=STATE):
    """the skipping() note, if it covers the release `tag`."""
    s, tv = skipping(box, state_dir), parse_version(tag)
    return s if s and tv and tv[:3] <= parse_version(s["version"])[:3] else None


def prune(updates_dir, keep=KEEP_SNAPSHOTS):
    snaps = sorted(Path(updates_dir).glob("rollback-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in snaps[keep:]:
        p.unlink(missing_ok=True)


# ---------------------------------------------------------------- units

def systemctl(*args, run=subprocess.run):
    try:
        return run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def active_units(run=subprocess.run):
    return [u for u in UNITS if systemctl("is-active", u, run=run).stdout.strip() == "active"]


def n_restarts(unit, run=subprocess.run):
    out = systemctl("show", "-p", "NRestarts", "--value", unit, run=run).stdout.strip()
    return int(out) if out.isdigit() else 0


def restart_and_settle(units, settle_s=SETTLE_S, run=subprocess.run, sleep=time.sleep):
    """restart units, wait, and say which ones are not up (or crashed and were restarted by systemd meanwhile)."""
    if not units:
        return []
    systemctl("daemon-reload", run=run)
    systemctl("restart", *units, run=run)
    before = {u: n_restarts(u, run) for u in units}
    sleep(settle_s)
    bad = []
    for u in units:
        if systemctl("is-active", u, run=run).stdout.strip() != "active" or n_restarts(u, run) > before[u]:
            bad.append(u)
    return bad


# ---------------------------------------------------------------- the update

def smoke_test(box, run=subprocess.run):
    """the new code imports with the venv it will run in."""
    py = Path(box) / ".venv/bin/python"
    r = run([str(py), "-c", "import adswap.live, adswap.heartbeat, adswap.update, adswap.remote"],
            cwd=box, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("new version does not import: " + (r.stderr.strip().splitlines() or ["?"])[-1])


def run_install(src, box, run=subprocess.run):
    env = dict(os.environ, ADSWAP_HOME=str(box))
    r = run(["bash", str(Path(src) / "install.sh"), "--update"], cwd=src, env=env,
            capture_output=True, text=True, timeout=1800)
    for line in (r.stdout + r.stderr).splitlines()[-30:]:
        log.info("install: %s", line)
    if r.returncode != 0:
        raise RuntimeError(f"install.sh --update failed (exit {r.returncode})")


def pip_reinstall(box, run=subprocess.run):
    """True if the packages in the box's requirements.txt are all in."""
    r = run([str(Path(box) / ".venv/bin/pip"), "install", "-q", "-r", str(Path(box) / "requirements.txt")],
            capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        log.error("pip could not put the old packages back: %s", (r.stderr.strip().splitlines() or ["?"])[-1])
    return r.returncode == 0


def _snap_name(version):
    return f"rollback-{re.sub(r'[^A-Za-z0-9._-]', '_', version)}.tar.gz"


def _read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return {}


def write_result(state_dir, **fields):
    try:
        d = Path(state_dir)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "update.json.tmp"
        tmp.write_text(json.dumps({"ts": time.time(), **fields}, indent=1))
        os.replace(tmp, d / "update.json")
    except OSError as e:
        log.warning("cannot write update.json: %s", e)


def rollback(box, unit_dir, snap, units, run=subprocess.run, sleep=time.sleep, settle_s=SETTLE_S):
    log.warning("rolling back to %s", snap.name)
    restore(box, unit_dir, snap)
    if pip_reinstall(box, run):
        finish(box)      # else keep the note, if there is one: no network now, so the next run does this again
    bad = restart_and_settle(units, settle_s, run, sleep)
    if bad:
        log.error("after rollback these units are still not up: %s", " ".join(bad))
    return bad


def recover(box=BOX, unit_dir=UNIT_DIR, state_dir=STATE, run=subprocess.run, sleep=time.sleep, settle_s=SETTLE_S):
    """an earlier update that never finished (power cut, killed): put the version before it back. returns its note
    ({"from", "to", "units", "restored", "back"}), or None if there was nothing to do."""
    if not _marker(box).exists():
        return None
    note = _read_json(_marker(box))
    updates = Path(box) / ".updates"
    for p in updates.glob("tmp*"):      # the half-used unpack folder
        shutil.rmtree(p, ignore_errors=True)
    units = [u for u in note.get("units") or [] if u in UNITS]
    snap = updates / Path(str(note.get("snapshot") or "missing")).name
    back = bool(note.get("back"))       # it was cut off while someone was going back: finish that
    if back:
        log.warning("going back from %s to %s was cut off; finishing it", note.get("to", "?"), note.get("from", "?"))
    else:
        log.warning("the update %s -> %s was cut off", note.get("from", "?"), note.get("to", "?"))
    try:
        rollback(box, unit_dir, snap, units, run, sleep, settle_s)
        restored = True
    except (OSError, EOFError, tarfile.TarError) as e:
        log.error("cannot put %s back (%s); installing the latest release over it", snap.name, e)
        restored = False
    last = _read_json(Path(state_dir) / "update.json")
    if last.get("result") != "rolled_back" or last.get("latest") != note.get("to"):   # a bad release stays marked bad
        write_result(state_dir, result="interrupted", installed=installed_version(box), latest=note.get("to"),
                     detail="cut off partway" + ("; the version before it is back" if restored else ""))
    return {"from": note.get("from"), "to": note.get("to"), "units": units, "restored": restored, "back": back}


def update(box=BOX, repo=REPO, token=None, unit_dir=UNIT_DIR, state_dir=STATE, force=False,
           get=http_get, run=subprocess.run, sleep=time.sleep, settle_s=SETTLE_S):
    """one update attempt. returns a short result word: up_to_date, updated, rolled_back, failed, skipped."""
    box = Path(box)
    cut = recover(box, unit_dir, state_dir, run, sleep, settle_s)
    current = installed_version(box)
    rel = latest_release(repo, token, get)
    tag = rel["tag"]
    yes, why = should_update(current, tag)
    if force and not yes and parse_version(tag) and not current.endswith("-dirty"):
        yes, why = True, f"forced: {current} -> {tag}"
    if cut and not cut["restored"] and parse_version(tag):
        yes, why = True, f"a cut-off update left this box half {cut['to']}: installing {tag} again"
    last = _read_json(Path(state_dir) / "update.json")
    held = held_back(box, tag, state_dir) if yes and not force and not (cut and not cut["restored"]) else None
    if held:
        log.info("%s. %s", why_skipping(held, current), GET_IT_ANYWAY)
        if last.get("result") != "rolled_back" or last.get("latest") != held["version"]:   # older updaters read this one
            write_result(state_dir, result="rolled_back", installed=current, latest=held["version"], detail=held.get("detail", ""))
        return "skipped"
    log.info(why)
    if not yes:
        write_result(state_dir, result="up_to_date", installed=current, latest=tag, detail=why)
        return "up_to_date"

    name = tarball_name(tag)
    if name not in rel["assets"] or "SHA256SUMS" not in rel["assets"]:
        write_result(state_dir, result="failed", installed=current, latest=tag, detail=f"release lacks {name}/SHA256SUMS")
        raise RuntimeError(f"release {tag} has no {name} or SHA256SUMS")
    data = get(rel["assets"][name], token=token, accept="application/octet-stream")
    sums = get(rel["assets"]["SHA256SUMS"], token=token, accept="application/octet-stream", limit=1 << 16)
    check_sha256(data, sums.decode("utf-8", "replace"), name)
    log.info("downloaded %s (%d KB), sha256 ok", name, len(data) // 1024)

    updates = box / ".updates"
    updates.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=updates) as work:
        src = safe_extract(data, work, tag)
        snap = updates / _snap_name(current)
        snapshot(box, unit_dir, snap)
        units = active_units(run)
        units += [u for u in (cut or {}).get("units", []) if u not in units]   # may have been down since the cut
        begin(box, snap, units, current, tag)
        log.info("snapshot %s; running units: %s", snap.name, " ".join(units) or "none")
        try:
            run_install(src, box, run)
            smoke_test(box, run)
        except Exception as e:
            log.error("%s", e)
            write_skip(box, tag, "failed", str(e))
            rollback(box, unit_dir, snap, units, run, sleep, settle_s)
            write_result(state_dir, result="rolled_back", installed=current, latest=tag, detail=str(e)[:300])
            return "rolled_back"
    bad = restart_and_settle(units, settle_s, run, sleep)
    if bad:
        detail = f"units not staying up on {tag}: {' '.join(bad)}"
        log.error(detail)
        write_skip(box, tag, "failed", detail)
        rollback(box, unit_dir, snap, units, run, sleep, settle_s)
        write_result(state_dir, result="rolled_back", installed=current, latest=tag, detail=detail)
        return "rolled_back"
    finish(box)
    prune(updates)
    log.info("updated %s -> %s", current, tag)
    write_result(state_dir, result="updated", installed=tag, previous=current, latest=tag)
    return "updated"


def _older_snapshots(box, now):
    """newest first. never a version newer than this one: going back twice must not land on the one just left."""
    out, nv = [], parse_version(now)
    for p in (Path(box) / ".updates").glob("rollback-*.tar.gz"):
        v = parse_version(p.name[len("rollback-"):-len(".tar.gz")])
        if p.name != _snap_name(now) and (v is None or nv is None or v < nv):
            out.append(p)
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def manual_rollback(box=BOX, unit_dir=UNIT_DIR, state_dir=STATE, run=subprocess.run, sleep=time.sleep, settle_s=SETTLE_S):
    cut = recover(box, unit_dir, state_dir, run, sleep, settle_s)
    if cut and cut["restored"]:
        what = f"going back from {cut['to']}" if cut["back"] else f"the update to {cut['to']}"
        print(f"{what} was cut off; back on {installed_version(box)}")
        return 0
    now = installed_version(box)
    snaps = _older_snapshots(box, now)
    if not snaps:
        print("no earlier version to roll back to", file=sys.stderr)
        return 1
    snap = snaps[0]
    target = snap.name[len("rollback-"):-len(".tar.gz")]
    units = active_units(run)
    # all of this before the first file changes. the version that comes back brings its own, older updater, which knows
    # update.json and the note but not skip.json: "rolled_back" there is what makes it skip the version being left
    write_skip(box, now, "you", "you went back by hand")
    left = _read_json(_skip_file(box)).get("version") or now
    write_result(state_dir, result="rolled_back", by="you", installed=target, previous=now, latest=left, detail="you went back by hand")
    os.sync()
    begin(box, snap, units, target, left, back=True)
    bad = rollback(box, unit_dir, snap, units, run, sleep, settle_s)
    print(f"went back from {now} to {installed_version(box)}" + (f" (still down: {' '.join(bad)})" if bad else ""))
    if parse_version(now):
        print(f"{left} won't be installed again by itself; the next newer version will. {GET_IT_ANYWAY}")
    if _marker(box).exists():
        print("its python packages couldn't be fetched just now (no internet?). skipper tries again tonight, or run: skipper update")
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="only say what is installed and what is out")
    ap.add_argument("--auto", action="store_true", help="timer run: do nothing if ~/.config/skipper/no-auto-update exists")
    ap.add_argument("--force", action="store_true", help="reinstall the latest release even if it is not newer")
    ap.add_argument("--rollback", action="store_true", help="put the version before the last update back")
    ap.add_argument("--recover", action="store_true", help="only undo an update that was cut off, if there is one")
    ap.add_argument("--repo", default=os.environ.get("SKIPPER_REPO", REPO))
    ap.add_argument("--box", default=str(BOX))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    box = Path(a.box)

    token = read_token()
    if a.check:
        rel = latest_release(a.repo, token)
        cur = installed_version(box)
        yes, why = should_update(cur, rel["tag"])
        held = held_back(box, rel["tag"]) if yes else None
        if held:
            yes, why = False, f"{why_skipping(held, cur)}. {GET_IT_ANYWAY}"
        print(f"installed {cur}\nlatest    {rel['tag']}\n{'would update' if yes else 'no update'}: {why}")
        return 0
    if a.auto and (CONF / "no-auto-update").exists():
        log.info("automatic updates are off (%s exists)", CONF / "no-auto-update")
        return 0
    lock_path = box / ".updates" / "lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another update is running" + (": try again in a few minutes" if a.rollback else ""))
            return 1 if a.rollback else 0
        if a.rollback:
            return manual_rollback(box)
        if a.recover:
            recover(box)
            return 0
        try:
            res = update(box, a.repo, token, force=a.force)
        except Exception as e:
            # network down, github hiccup, bad download: nothing was changed, the next run tries again
            log.error("update not applied: %s", e)
            write_result(STATE, result="failed", installed=installed_version(box), detail=str(e)[:300])
            return 0 if a.auto else 1
    return 1 if res == "rolled_back" else 0


if __name__ == "__main__":
    sys.exit(main())
