"""unattended training-data collection on the pi: play a youtube tv recording in chromium, save one frame per
second of VIDEO time, stop at the end.

  python3 -m adswap.collect "<tv.youtube.com watch url>" <name> [--rate 1] [--out ~/collect]

frames go to <out>/<name>/<video ms, 10 digits>.jpg (640 px wide, the <video> element only, via the devtools
port), the same layout tools/winrec.sh writes, so tools/frames_to_chunks.py and the rest of the labeling
pipeline on the mac take them unchanged. the tab is muted. it starts from
0:00, and stops when the video ends, the tab navigates away (youtube tv autoplays the next thing), or the
picture stops advancing for --stall seconds, or youtube tv's end/next screen text stays up for 60 s (player.END_RULES), or the picture sits
(near-)identical for --still video seconds (a frozen app menu; only a backstop, the real menu keeps changing). if the player position
jumps back more than 30 s behind the last saved second (an ESPN-family DVR quirk), JumpGuard seeks forward, then reloads and resumes,
before giving up (see its docstring). resumable: rerun with the same name and it seeks to the last
saved second.

chromium must already be running with the devtools port and signed in (player.start_chromium()).
--audio records the sound too (needs --rate 1: at 2x the browser time-squashes it).
--rate > 1 plays faster (fewer wall-clock hours per game); frames are still one per video second, but check
that the stream keeps up (the log prints the achieved video-seconds per wall-second).
"""
import argparse
import csv
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np

from adswap.player import STATE_JS, Browser, EndScreenDetector, Watchdog, session_env, video_js

log = logging.getLogger("adswap.collect")

_STATE_JS = STATE_JS


class StillDetector:
    """spots a picture that stopped changing while the clock keeps running (a frozen youtube tv menu at the end of
    a channel window). each saved frame becomes a 32x18 grayscale thumbnail; the run of frames that all stay within
    `thresh` (mean abs diff, 0-255) of the first frame of the run is "still". a frame that differs, or a gap in
    video time of more than `gap` s (a seek, a reload), starts a new run. feed() returns the run length in video
    seconds. thumbnails are compared to the run's first frame, not the previous one, so a slow fade does not count."""

    def __init__(self, thresh=2.0, gap=5.0):
        self.thresh, self.gap = thresh, gap
        self.ref = self.since = self.last = None

    def feed(self, sec, img):
        thumb = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img, (32, 18),
                           interpolation=cv2.INTER_AREA).astype(np.float32)
        if (self.ref is None or sec - self.last > self.gap
                or float(np.abs(thumb - self.ref).mean()) > self.thresh):
            self.ref, self.since = thumb, sec
        self.last = sec
        return sec - self.since


def seek_ok(t, target, rate=1.0):
    """did a seek to `target` land? allow the second or two it has already played since."""
    return t is not None and target - 1 <= t <= target + 10 * max(1.0, rate)


def resume_playback(b, target, rate, audio, tries=4, ready_s=30.0, sleep=None):
    """after a reload: wait for the player (readyState >= 2 and a finite duration beyond `target`), then seek to
    `target`, set speed / sound and play, and check the seek landed. retries with a growing wait. returns
    (ok, last t seen)."""
    body = f"v.muted = {'false' if audio else 'true'}; v.volume = 1; v.currentTime = {target}; v.playbackRate = {rate}; v.play()"
    t, sleep = None, sleep or time.sleep
    for n in range(tries):
        for _ in range(int(ready_s / 2)):  # a fresh page reports rs 0 / duration NaN for a while
            s = b.eval(_STATE_JS) or {}
            d = s.get("d")
            if s.get("rs", 0) >= 2 and d is not None and d == d and d > target + 1:
                break
            sleep(2)
        b.eval(video_js(body))
        sleep(2)
        s = b.eval(_STATE_JS) or {}
        t = s.get("t")
        if seek_ok(t, target, rate):
            return True, t
        log.warning("resume: seek to %ds landed at t=%s (try %d/%d)", target, t, n + 1, tries)
        sleep(2 * 2 ** n)
    return False, t


try:
    from websocket import WebSocketException
    WS_ERRORS = (WebSocketException, OSError)  # OSError: socket timeouts, resets, broken pipes, refused connections
except ImportError:  # the pi has websocket-client; keep this module importable without it
    WS_ERRORS = (OSError,)


class DevToolsLost(Exception):
    """the DevTools connection could not be brought back within the reconnect budget."""


class ResilientBrowser:
    """wraps player.Browser for the collect loop. a DevTools call that fails with a websocket timeout / connection
    error is retried once (Browser.call has already dropped the socket, so the retry re-attaches to the tab on :9222
    exactly like startup). if that fails too, `recover()` is asked to reconnect and resume playback (at most
    `max_reconnects` times per game, then DevToolsLost), and the call is tried one last time. protocol-level errors
    (RuntimeError from a devtools "error" reply) are not touched. when nothing fails this is a pass-through."""

    def __init__(self, browser, recover, max_reconnects=3, sleep=None):
        self.raw, self.recover, self.max_reconnects = browser, recover, max_reconnects
        self.reconnects = 0
        self.sleep = sleep or time.sleep

    def _try(self, name, *a, **kw):
        try:
            return getattr(self.raw, name)(*a, **kw)
        except WS_ERRORS as e:
            log.warning("devtools: %s failed (%s: %s): retrying once", name, type(e).__name__, e)
            first = e
        self.sleep(1)
        try:
            return getattr(self.raw, name)(*a, **kw)
        except WS_ERRORS as e:
            log.warning("devtools: retry of %s failed too (%s: %s): reconnecting", name, type(e).__name__, e)
        while self.reconnects < self.max_reconnects:
            self.reconnects += 1
            try:
                self.raw.close()
            except Exception:
                pass
            self.sleep(2 * self.reconnects)
            try:
                self.recover(self.raw, self.reconnects)
                return getattr(self.raw, name)(*a, **kw)
            except WS_ERRORS as e:
                log.warning("devtools: reconnect %d/%d failed (%s: %s)", self.reconnects, self.max_reconnects,
                            type(e).__name__, e)
        raise DevToolsLost(f"{type(first).__name__}: {first}") from first

    def call(self, method, **params):
        return self._try("call", method, **params)

    def eval(self, js):
        return self._try("eval", js)

    def frame(self, width=640):
        return self._try("frame", width)

    def mute(self, on):
        return self._try("mute", on)

    def close(self):
        return self.raw.close()


class JumpGuard:
    """playback jumped back: the position is more than `jump_s` behind the last saved stream second (youtube tv
    sometimes resets an ESPN-family DVR recording to ~t=240 and then loops / stalls). check() is polled with the
    current time `now`, the player position `t` and the last saved second; it returns the next action for the
    caller to perform, escalating per episode:
      None      nothing to do (normal playback, or waiting for the last action to take effect)
      "seek"    the position has been behind for `settle_s`: seek to last_saved + 2 and re-apply the rate
      "reload"  still behind `seek_wait_s` after the seek: reload the page and resume at last_saved (the caller
                reports how it went with reload_result(ok))
      "giveup"  `max_failed` episodes failed (or `max_total` episodes in one run): stop, like a plain stall
    the episode ends as soon as the position is back within 2 s of the last saved second. frames are named by
    stream time and only a second beyond the last saved one is ever written, so recovery cannot overwrite a frame."""

    def __init__(self, jump_s=30.0, settle_s=3.0, seek_wait_s=20.0, max_failed=3, max_total=20):
        self.jump_s, self.settle_s, self.seek_wait_s = jump_s, settle_s, seek_wait_s
        self.max_failed, self.max_total = max_failed, max_total
        self.stage = 0          # 0 = not in an episode, 1 = seek sent, 2 = reload requested
        self.behind_since = self.stage_at = None
        self.failed = self.total = 0

    def _end_episode(self):
        self.stage, self.behind_since, self.stage_at = 0, None, None

    def check(self, now, t, last_sec):
        if t is None or last_sec < 0:
            return None
        if t >= last_sec - 2:  # at (or past) where we were: normal playback / the recovery worked
            recovered = self.stage > 0
            self._end_episode()
            return "recovered" if recovered else None
        if self.stage == 0:
            if t >= last_sec - self.jump_s:  # a small step back (a short rewind / buffering): not a jump
                self.behind_since = None
                return None
            if self.behind_since is None:
                self.behind_since = now
            if now - self.behind_since < self.settle_s:
                return None
            if self.total >= self.max_total:
                return "giveup"
            self.total += 1
            self.stage, self.stage_at = 1, now
            return "seek"
        if self.stage == 1 and now - self.stage_at >= self.seek_wait_s:
            self.stage, self.stage_at = 2, now
            return "reload"
        if self.stage == 2 and now - self.stage_at >= self.seek_wait_s:  # reload "landed" but did not hold
            return self._fail()
        return None

    def _fail(self):
        self.failed += 1
        self._end_episode()
        return "giveup" if self.failed >= self.max_failed else None

    def reload_result(self, ok, now):
        """the caller's reload + resume finished. a landed resume ends the episode at the next check();
        otherwise this episode failed."""
        if ok:
            self.stage_at = now
            return None
        return self._fail()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("url")
    ap.add_argument("name")
    ap.add_argument("--out", default="~/collect")
    ap.add_argument("--rate", type=float, default=1.0)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--stall", type=float, default=120.0, help="give up after this many seconds without progress")
    ap.add_argument("--window-max", type=float, default=4.5 * 3600,
                    help="channel-window recordings (duration > 6 h) never end at the game: stop after this many video s")
    ap.add_argument("--still", type=float, default=300.0,
                    help="stop when the picture has been (near-)identical for this many video s (0 = never): a frozen "
                         "app menu at the end of a channel window. a game never sits still that long; an ad slate or pause is < 3 min")
    ap.add_argument("--still-diff", type=float, default=2.0,
                    help="mean abs pixel diff (0-255) of 32x18 grayscale thumbnails below which frames count as identical")
    ap.add_argument("--no-end-screen", dest="end_screen", action="store_false",
                    help="do not stop on youtube tv's end/next screen text (JUST WATCHED / MORE TO WATCH / WATCH AGAIN "
                         "visible for 60 s, see player.END_RULES)")
    ap.add_argument("--frozen", type=float, default=30.0,
                    help="reload the tab if the video has not advanced for this many seconds (resumes where it left off)")
    ap.add_argument("--audio", action="store_true",
                    help="also record the tab's sound (16 khz mono wav) + a wall-clock/video-time timeline; use --rate 1")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    # never collect the same game twice: pi/collected.csv lists every
    # game we have, with the youtube tv watch id for pi-collected ones. resuming our own run is allowed.
    reg = Path(__file__).resolve().parents[1] / "collected.csv"
    if reg.exists():
        wid = a.url.split("/watch/")[-1].split("?")[0]
        # a channel-window recording (vpp=6gE...) shares its watch id with every recording of that channel:
        # only the name tells those apart
        window = "vpp=6gE" in a.url
        for row in csv.DictReader(open(reg)):
            same = row["name"] == a.name or (row["watch_id"] == wid and not window)
            if same and not (row["name"] == a.name and row["status"] in ("queued", "collecting")):
                sys.exit(f"already collected: {row['name']} ({row['matchup']}, {row['network']}); see {reg}")
    out = Path(os.path.expanduser(a.out)) / a.name
    out.mkdir(parents=True, exist_ok=True)
    done = sorted(int(f.stem) for f in out.glob("*.jpg"))
    # resuming: seek to the last saved second. fresh: seek to 0:00, because youtube tv reopens a recording where
    # the account last stopped watching (a near-finished game would be collected from its last minutes). an
    # nfl network style channel window (a multi-hour stream, duration > 6 h) already opens at the recording's
    # start, so leave those alone. frame names are stream time; frames_to_chunks.py only uses differences.
    start = done[-1] / 1000 + 1 if done else None

    b = Browser(match="tv.youtube.com")
    b.call("Page.navigate", url=a.url)
    time.sleep(10)
    watch_path = a.url.split("?")[0].split("tv.youtube.com")[-1]
    for _ in range(30):
        s = b.eval(_STATE_JS) or {}
        if s.get("rs", 0) >= 2:
            break
        time.sleep(2)
    else:
        sys.exit(f"no playable video at {a.url} (state {s})")
    window = (s.get("d") or 0) >= 6 * 3600
    if start is None and not window:
        start = 0.0
    seek = f"v.currentTime = {start}; " if start is not None else ""
    rec = timeline = None
    if a.audio:
        # chromium plays into pipewire's sink (a dummy output on this pi: nothing reaches the tv), and we record
        # that sink's monitor. timeline.csv maps the recorder's clock to video time for alignment.
        run = time.strftime("%Y%m%d_%H%M%S")
        rec = subprocess.Popen(["pw-record", "-P", "{ stream.capture.sink=true }", "--rate", "16000", "--channels", "1",
                                "--format", "s16", str(out / f"audio_{run}.wav")], env=session_env())
        rec_t0 = time.monotonic()
        timeline = open(out / f"timeline_{run}.csv", "w", buffering=1)  # line-buffered: survives a crash
        timeline.write("wall_s,video_t\n")
    b.eval(video_js(f"v.muted = {'false' if a.audio else 'true'}; v.volume = 1; {seek}v.playbackRate = {a.rate}; v.play()"))
    time.sleep(2)
    start = (b.eval(_STATE_JS) or {}).get("t", 0.0)
    log.info("collecting %s from stream t=%.0fs at %.1fx into %s", a.name, start, a.rate, out)
    first_t = done[0] / 1000 if done else start  # window limit counts from the first frame, across resumes

    last_sec, last_progress, saved = int(start) - 1, time.monotonic(), 0
    last_rate_fix = 0.0

    resume_failed = []
    have = set(done)  # frame names (ms) already on disk: never written again
    guard = JumpGuard()

    def after_reload(browser):  # a reloaded tab opens at the recording's start: seek back, speed, sound, play
        nonlocal last_progress
        if last_sec < 0:
            browser.eval(video_js(f"v.muted = {'false' if a.audio else 'true'}; v.volume = 1; v.playbackRate = {a.rate}; v.play()"))
            return
        ok, t = resume_playback(browser, last_sec + 1, a.rate, a.audio)
        last_progress = time.monotonic()  # the wait above is not a stall
        if ok:
            log.info("tab reloaded: resumed at stream t=%ds", last_sec + 1)
        else:
            resume_failed.append(t)

    def ws_recover(raw, n):  # ResilientBrowser: the socket was lost; re-attach (raw's next call does) and resume playback
        nonlocal last_progress
        log.warning("devtools reconnect %d: resuming playback at stream t=%ds", n, last_sec + 1)
        if last_sec < 0:
            raw.eval(video_js(f"v.muted = {'false' if a.audio else 'true'}; v.volume = 1; v.playbackRate = {a.rate}; v.play()"))
        else:
            ok, t = resume_playback(raw, last_sec + 1, a.rate, a.audio)
            if not ok:
                raise ConnectionError(f"reconnected, but the seek to {last_sec + 1}s landed at t={t}")
        last_progress = time.monotonic()  # the wait above is not a stall

    b = ResilientBrowser(b, ws_recover)
    dog = Watchdog(b, frozen_s=a.frozen, resume_paused_s=2.0, muted=lambda: not a.audio, on_ready=after_reload)
    t_wall0, t_vid0 = time.monotonic(), start
    still = StillDetector(a.still_diff) if a.still > 0 else None
    end_screen = EndScreenDetector(b) if a.end_screen else None
    try:
        while True:
            s = b.eval(_STATE_JS) or {}
            for e in dog.step(s):  # "still watching?" prompts, frozen video, paused video
                log.info("watchdog: %s", e)
            if resume_failed:  # reloaded, but the stream will not get back to where we were (it sits at t=0 / will not seek)
                log.error("stream stuck: could not resume after the reload (player at t=%s). partial game: kept frames up to "
                          "stream t=%ds, %d saved this run", resume_failed[0], last_sec, saved)
                break
            if dog.recovering:  # reloading: the url / video are not settled yet
                time.sleep(1)
                continue
            if watch_path not in s.get("url", ""):
                log.info("tab left the recording (%s): done", s.get("url", "?")[:80])
                break
            if s.get("ended"):
                log.info("video ended: done")
                break
            if s.get("rate") and abs(s["rate"] - a.rate) > 0.01 and time.monotonic() - last_rate_fix > 30:
                # youtube tv sometimes drops back to 1x mid-game
                b.eval(video_js(f"v.playbackRate = {a.rate}"))
                log.info("playback rate was %.2f: set back to %.1f", s["rate"], a.rate)
                last_rate_fix = time.monotonic()
            if end_screen and (hit := end_screen.check()):  # read-only: nothing on the screen is ever clicked
                log.info("youtube tv end/next screen (%r) up for %.0fs: video ended: done", hit[0], hit[1])
                break
            if window and (s.get("t") or 0) - first_t > a.window_max:
                log.info("window limit (%.0f video s from a channel window), treating as video ended: done", a.window_max)
                break
            t = s.get("t")
            if t is None:
                time.sleep(1)
                continue
            if timeline:
                timeline.write(f"{time.monotonic() - rec_t0:.3f},{t:.3f}\n")
            act = guard.check(time.monotonic(), t, last_sec)
            if act == "recovered":
                log.info("playback recovered: stream t=%.0fs (last saved %ds)", t, last_sec)
            elif act == "seek":
                log.warning("playback jumped back to t=%.0fs (last saved stream t=%ds): seeking to %ds and re-applying %.1fx",
                            t, last_sec, last_sec + 2, a.rate)
                b.eval(video_js(f"v.currentTime = {last_sec + 2}; v.playbackRate = {a.rate}; v.play()"))
                last_progress = time.monotonic()  # the recovery wait is not a stall
            elif act == "reload":
                log.warning("still at t=%.0fs after the seek (last saved stream t=%ds): reloading the tab and resuming", t, last_sec)
                b.call("Page.reload")
                time.sleep(5)  # let the old page go away before waiting for the new player
                ok, t2 = resume_playback(b, last_sec + 2, a.rate, a.audio)
                last_progress = time.monotonic()
                if ok:
                    log.info("reload after the jump: resumed at stream t=%ds", last_sec + 2)
                else:
                    log.warning("reload after the jump: seek to %ds landed at t=%s", last_sec + 2, t2)
                act = guard.reload_result(ok, time.monotonic())
            if act == "giveup":
                log.error("no progress: playback jumped back to t=%.0f and %d recoveries failed: stopping (last saved stream t=%ds)",
                          t, guard.failed, last_sec)
                break
            sec = int(t)
            if sec > last_sec:
                img = b.frame(a.width)
                if img is not None and sec * 1000 not in have:
                    have.add(sec * 1000)
                    cv2.imwrite(str(out / f"{sec * 1000:010d}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
                    saved += 1
                    if still and (n := still.feed(sec, img)) >= a.still:
                        log.info("picture unchanged for %.0f video s (since stream t=%ds): video ended: done", n, sec - n)
                        break
                last_sec, last_progress = sec, time.monotonic()
                if saved % 300 == 0 and saved:
                    speed = (t - t_vid0) / max(1e-6, time.monotonic() - t_wall0)
                    log.info("t=%5.0fs saved %d frames, %.2f video s per wall s", t, saved, speed)
            if time.monotonic() - last_progress > a.stall:
                log.error("no progress for %.0fs at t=%.0f: stopping (last saved stream t=%ds)", a.stall, t, last_sec)
                break
            time.sleep(max(0.05, 0.5 / a.rate))
    except DevToolsLost as e:
        log.error("devtools lost: %d reconnects did not bring the connection back (%s): stopping (last saved stream t=%ds, "
                  "%d saved this run)", b.reconnects, e, last_sec, saved)
    if rec is not None:
        rec.send_signal(signal.SIGINT)  # lets pw-record finish the wav header
        rec.wait(timeout=10)
        timeline.close()
    log.info("saved %d frames this run (%d total) in %s", saved, len(list(out.glob('*.jpg'))), out)


if __name__ == "__main__":
    main()
