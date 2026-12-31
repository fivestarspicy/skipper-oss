"""may the tv be interrupted now? asked by anything that is about to restart chromium or skipper by itself.

  python -m adswap.idle       exit 0 = go ahead, 75 = someone may be watching, try again later

it reads live.py's status.json (adswap/control.py). a tab on a channel or a recording counts as watched, also while it
is paused or being healed. it can't tell whether the tv itself is on, so a box left on a channel looks watched all
night: from 2 to 4 am pacific (5 to 7 eastern) the answer is always yes, which is when the updater runs anyway. that is
a fixed zone and not the box's own, because skipper cards came with their clock on london time: 4 am there is prime
time here, and an update can't change a box's time zone. youtube tv is only in the us.
"""
import argparse
import sys
import time
from datetime import datetime, timedelta, timezone

from adswap import control

NIGHT = (2, 4)       # hours, pacific: from 2:00 until 4:00
BUSY = 75            # EX_TEMPFAIL. adswap-update.service starts again later on this exit code
FREE_DETAILS = ("not on a watch page", "ended")


def pacific_hour(now):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:      # no time zone data on this box: winter time is close enough
        tz = timezone(timedelta(hours=-8))
    return datetime.fromtimestamp(now, tz).hour


def may_interrupt(state_dir, now=None, hour=None):
    """(yes/no, why). when it isn't sure, the answer is no: waiting costs less than a lost game."""
    now = time.time() if now is None else now
    hour = pacific_hour(now) if hour is None else hour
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
