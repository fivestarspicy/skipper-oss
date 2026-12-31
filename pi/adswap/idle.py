"""may the tv be interrupted now? asked by anything that is about to restart chromium or skipper by itself.

  python -m adswap.idle       exit 0 = go ahead, 75 = someone may be watching, try again later

it reads live.py's status.json (adswap/control.py). a tab on a channel or a recording counts as watched, also while it
is paused or being healed. it can't tell whether the tv itself is on, so a box left on a channel looks watched all
night: from 3 to 6 am local time the answer is always yes, which is when the updater runs anyway.
"""
import argparse
import sys
import time

from adswap import control

NIGHT = (3, 6)       # hours, local time: from 3:00 until 6:00
BUSY = 75            # EX_TEMPFAIL. adswap-update.service starts again later on this exit code
FREE_DETAILS = ("not on a watch page", "ended")


def may_interrupt(state_dir, now=None, hour=None):
    """(yes/no, why). when it isn't sure, the answer is no: waiting costs less than a lost game."""
    now = time.time() if now is None else now
    hour = time.localtime(now).tm_hour if hour is None else hour
    if NIGHT[0] <= hour < NIGHT[1]:
        return True, "it's the middle of the night"
    s = control.read_status(state_dir, now=now)
    if not s["alive"]:
        return True, "skipper isn't running"
    if s.get("detail") in FREE_DETAILS:
        return True, "nothing is playing"
    return False, "something is playing"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--state-dir", help="where status.json is (default: $ADSWAP_STATE_DIR or ~/.local/state/adswap)")
    a = ap.parse_args(argv)
    ok, why = may_interrupt(control.state_dir(a.state_dir))
    print(("go ahead: " if ok else "not now: ") + why)
    return 0 if ok else BUSY


if __name__ == "__main__":
    sys.exit(main())
