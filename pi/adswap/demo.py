"""skipper demo: what a commercial break looks like now, on the tv, for a few seconds.

puts up its own copy of the cover, then takes it down. the running skipper isn't stopped or told anything, so this is
safe any time, and the sound is left alone. the cover also goes away if this is interrupted.
"""
import argparse
import sys
import time

from adswap import player


def run(image, seconds, cover=player.Cover, sleep=time.sleep, out=print):
    out("Look at the TV: this is a commercial break now.")
    c = cover(image)
    try:
        ok, _ = c.to_pi()
        if not ok:
            raise RuntimeError("the cover did not go up")
        sleep(seconds)
    finally:
        c.close()
    out("And back to the game. In a real break the sound goes off too.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="skipper demo", description="show the cover for a few seconds")
    ap.add_argument("seconds", nargs="?", type=float, default=6.0)
    a = ap.parse_args(argv)
    try:
        run("assets/nature.jpg", min(max(a.seconds, 1.0), 60.0))
    except KeyboardInterrupt:
        return 130
    except (RuntimeError, OSError) as e:
        print(f"could not show the cover ({e}). try: skipper doctor", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
