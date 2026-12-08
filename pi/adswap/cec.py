"""switch the tv between the pi (hdmi 2) and the firestick (hdmi 1) over cec.

cec = a tiny control channel inside the hdmi cable. cec-ctl is the linux tool
that sends cec messages; we just shell out to it.

usage: python3 -m adswap.cec setup | to_pi | to_tv
"""
import logging
import subprocess
import sys
import time

log = logging.getLogger("adswap.cec")

DEV = "/dev/cec0"
PI_ADDR = "2.0.0.0"  # physical address = which tv hdmi port the pi is plugged into
TV_ADDR = "1.0.0.0"  # the firestick's port (via the tv's hdmi 1)
TIMEOUT_S = 3.0  # a hung cec-ctl must not freeze the live loop (live-readiness #4)


def _run(*args):
    t0 = time.monotonic()
    try:
        r = subprocess.run(["cec-ctl", "-d", DEV, *args],
                           capture_output=True, text=True, timeout=TIMEOUT_S)
        ok = r.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:  # no cec-ctl / no /dev/cec0 / hung tv: a failed call, never a crash
        log.error("cec-ctl %s failed: %s", " ".join(args), e)
        ok = False
    return ok, time.monotonic() - t0


def setup():
    """claim a cec 'logical address' (our id on the bus). it resets on every
    reboot, and cec-ctl can't send anything until we have one. needs root."""
    return _run("--playback", "--osd-name", "adswap")


def _send(*args):
    ok, dt = _run("--skip-info", *args)
    if not ok:  # most likely no logical address yet: claim one and retry once
        setup()
        ok, dt2 = _run("--skip-info", *args)
        dt += dt2
    return ok, dt


def to_pi():
    """'i'm the active source' broadcast: tv jumps to the pi's input."""
    return _send("--active-source", f"phys-addr={PI_ADDR}")


def to_tv():
    """ask the tv to route to hdmi 1 (the firestick)."""
    return _send("--to", "0", "--set-stream-path", f"phys-addr={TV_ADDR}")


if __name__ == "__main__":
    fn = {"setup": setup, "to_pi": to_pi, "to_tv": to_tv}.get(
        sys.argv[1] if len(sys.argv) > 1 else "")
    if not fn:
        sys.exit(__doc__)
    ok, dt = fn()
    print(f"{'ok' if ok else 'FAILED'} in {dt:.2f}s")
    sys.exit(0 if ok else 1)
