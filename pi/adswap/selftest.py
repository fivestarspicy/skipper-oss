"""--selftest: pre-flight for the live path. prints a pass/fail table, exit 0 only if nothing FAILed.

checks (SKIP = not used on this route): models load and agree with each other, capture device opens and gives a
frame (camera route), cec-ctl and /dev/cec0 exist (camera route), devtools answers and the cover image decodes
(player route), and the cover state is written and read back once. nothing is covered for more than a second:
the player route puts the overlay up for ~0.5 s and takes it down again; the camera route only sends to_tv()
(the tv back on the game), never to_pi(). stop adswap-live before running it (two overlays would fight).
"""
import logging
import os
import shutil
import time

import numpy as np

from adswap import cec

log = logging.getLogger("adswap.selftest")
MAX_COVER_S = 1.0


class Skip(Exception):
    """the check does not apply to this route."""


def run_checks(checks, out=print) -> int:
    """checks: [(name, fn)]; fn returns a detail string, raises Skip, or raises anything else = FAIL."""
    rows = []
    for name, fn in checks:
        try:
            rows.append((name, "PASS", str(fn() or "")))
        except Skip as e:
            rows.append((name, "SKIP", str(e)))
        except Exception as e:
            rows.append((name, "FAIL", f"{type(e).__name__}: {e}"))
    w = max(len(r[0]) for r in rows)
    out(f"{'check':<{w}}  result  detail")
    for name, status, detail in rows:
        out(f"{name:<{w}}  {status:<6}  {detail}")
    failed = [r[0] for r in rows if r[1] == "FAIL"]
    out(f"selftest: {'FAILED (' + ', '.join(failed) + ')' if failed else 'ok'}")
    return 1 if failed else 0


def build_checks(a, hold_s=0.5, sleep=time.sleep):
    """the checks for parsed live.py args `a`. imports of live / player are lazy and by module attribute, so tests can mock them."""
    from adswap import live, player
    state = {}
    player_route = bool(a.player)

    def models():
        det = live.load_detector(a.detector, a.clip_model, a.ctx)
        extract = live.Extractor(a.model, a.threads, tuple(int(v) for v in a.crop.split(",")) if a.crop else None)
        if a.clip_model:
            extract = live.FusedExtractor(extract, a.clip_model, a.threads)
        feat = np.asarray(extract(np.full((720, 1280, 3), 128, np.uint8)))
        if not np.isfinite(feat).all():
            raise ValueError("non-finite features from the extractor")
        r = det.step(feat)   # a width mismatch between model and detector raises here
        state["det"] = det
        return f"{type(det).__name__}, {feat.shape[0]}-d features, P(AD)={r.p_ad:.3f}"

    def capture():
        if player_route or a.dry_run:
            raise Skip("not the camera route")
        w, h = (int(x) for x in a.res.lower().split("x"))
        cap = live._open_capture(a.source, w, h)
        try:
            if not cap.isOpened():
                raise RuntimeError(f"cannot open {a.source}")
            ok, frame = cap.read()
            if not ok or frame is None:
                raise RuntimeError(f"{a.source} opened but gave no frame")
            return f"{a.source} {frame.shape[1]}x{frame.shape[0]}"
        finally:
            cap.release()

    def cec_ctl():
        if player_route or a.dry_run:
            raise Skip("not the camera route")
        exe = shutil.which("cec-ctl")
        if not exe:
            raise RuntimeError("cec-ctl not on PATH (apt install v4l-utils)")
        if not os.path.exists(cec.DEV):
            raise RuntimeError(f"{cec.DEV} missing")
        return f"{exe}, {cec.DEV}"

    def devtools():
        if not player_route:
            raise Skip("not --player")
        b = player.Browser()
        state["browser"] = b
        if b.eval("1+1") != 2:
            raise RuntimeError("devtools answered, but not to a simple eval")
        return "tab answers on the devtools port"

    def cover_image():
        if not player_route:
            raise Skip("not --player")
        import cv2
        img = cv2.imread(a.cover)
        if img is None:
            raise RuntimeError(f"{a.cover} missing or not an image")
        return f"{a.cover} {img.shape[1]}x{img.shape[0]}"

    def cover_state():
        if a.dry_run:
            raise Skip("--dry-run")
        if not player_route:
            ok, dt = cec.to_tv()   # camera route: the only safe write is 'tv back on the game'
            if not ok:
                raise RuntimeError("cec to_tv() failed")
            return f"cec to_tv ok in {dt:.2f}s (to_pi deliberately not tried: it would cover the tv)"
        browser = state.get("browser") or player.Browser()
        cover = player.Cover(a.cover, browser)
        try:
            ok, _ = cover.to_pi()
            if not ok:
                raise RuntimeError("cover up failed")
            alive = cover.proc.poll() is None
            muted = browser.eval("[...document.querySelectorAll('video')].some(v => v.muted)")
            sleep(min(hold_s, MAX_COVER_S))
        finally:
            ok_down, _ = cover.to_tv()
            cover.close()
        if not ok_down:
            raise RuntimeError("cover down failed")
        unmuted = not browser.eval("[...document.querySelectorAll('video')].some(v => v.muted)")
        if not alive:
            raise RuntimeError("overlay process not alive after cover up")
        if not unmuted:
            raise RuntimeError("tab still muted after cover down")
        return f"up (overlay alive, muted={bool(muted)}) -> down (unmuted)"

    return [("models + detector", models), ("capture device", capture), ("cec-ctl", cec_ctl),
            ("devtools", devtools), ("cover image", cover_image), ("cover state write/read", cover_state)]


def selftest(a, out=print, **kw) -> int:
    return run_checks(build_checks(a, **kw), out)
