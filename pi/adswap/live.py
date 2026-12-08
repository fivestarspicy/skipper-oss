"""the live loop: capture frames, score them, decide GAME/BREAK, flip the tv.

  frame (v4l2, ~1 fps) -> crop? -> 224px -> mobilenet_v3_small (onnxruntime) -> 576-d features
    -> once per second: detector.py (3-class logistic head + causal semi-markov filter, numpy)
    -> hide? -> state.py StateMachine -> on a change: cec to_pi() (BREAK) / to_tv() (GAME)

the filter state lives for the whole session (it is never reset; a dropped camera just means no ticks).
every tick logs one timestamped line; state changes and cec results are logged too.

on the pi (files come from tools/export_model.py):
  python3 -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model.npz
try it on a recording, no camera and no tv (prints decisions, never touches cec):
  python3 -m adswap.live --model ... --detector ... --dry-run game.mp4

opt-in clip fusion (methods/r3_clipfuse.py: mobilenet head + clip ViT-B/32 head, same filter). files from
tools/export_clip.py and tools/export_clipfuse.py; --detector must then be the fused model_clip.npz:
  python3 -m adswap.live --model model/mobilenet_v3_small.onnx --clip-model model/clip_vitb32.onnx --detector model/model_clip.npz
both encoders run on every frame; a `ms mobilenet=.. clip=..` line is logged per frame. without --clip-model
nothing changes.

opt-in game-centroid detector (methods/r5_pi_ctx.py, mobilenet only, no second encoder): model_ctx.npz from tools/export_ctx.py:
  python3 -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model_ctx.npz --ctx
without --ctx nothing changes (a ctx npz given to the plain loader is refused).

cv2 / onnxruntime are imported lazily so the logic and its tests run without them.
"""
import argparse
import logging
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from adswap import cec
from adswap.detector import CLASSES, CtxDetector, Detector, FusedDetector
from adswap.guards import CoverFatal, RateLimiter, RespawningCover, StaleFeedGuard, setup_logging
from adswap.state import BREAK, GAME, Config, Signals, StateMachine

log = logging.getLogger("adswap.live")

SIZE = 224


# ---------- ticks: frames in, one feature vector per second out ----------

class Ticker:
    """the detector is trained and tuned on ONE feature vector per second. at fps > 1 we average the
    frames of each second (floor(t / tick_s)). a tick is emitted as soon as the last expected frame of
    the second arrives (fps 1 and 2: immediately), otherwise when the first frame of the next second does."""

    def __init__(self, fps: float, tick_s: float = 1.0):
        self.tick_s = tick_s
        self.per_tick = max(1, round(fps * tick_s))
        self._bucket: int | None = None
        self._sum: np.ndarray | None = None
        self._n = 0
        self._t = 0.0

    def _flush(self):
        out = (self._t, self._sum / self._n)
        self._sum, self._n, self._bucket = None, 0, None
        return out

    def add(self, t: float, feat) -> list[tuple[float, np.ndarray]]:
        """returns the ticks (0, 1 or 2) completed by this frame: (time of the last frame in it, mean feature)."""
        out = []
        bucket = int(t // self.tick_s)
        if self._bucket is not None and bucket != self._bucket:
            out.append(self._flush())
        self._bucket = bucket
        feat = np.asarray(feat, np.float64)
        self._sum = feat.copy() if self._sum is None else self._sum + feat
        self._n += 1
        self._t = t
        if self._n >= self.per_tick:
            out.append(self._flush())
        return out


# ---------- decision -> state machine -> tv ----------

def to_signals(hide: bool) -> Signals:
    """the detector's verdict, in the state machine's vocabulary (it stands in for the audio/scorebug
    fields until those get fused in)."""
    if hide:
        return Signals(scorebug=False, ad_audio=1.0, game_audio=0.0)
    return Signals(game_audio=1.0)


def make_state_machine(enter_delay: float = 0.0, exit_delay: float = 0.0) -> StateMachine:
    """the detector already has its own hysteresis (enter / leave thresholds + duration priors), so by
    default the state machine adds no delay on top: that's the configuration best.py was scored with.
    raise the delays to trade a little more leak / blocking for fewer flips."""
    return StateMachine(Config(enter_break_s=enter_delay, exit_break_s=exit_delay))


class Actuator:
    """turns state changes into cec calls. if a call fails the tv is out of step with the state,
    so keep retrying (at most every `retry_s`) until it takes."""

    def __init__(self, to_pi=cec.to_pi, to_tv=cec.to_tv, retry_s=5.0):
        self._cmd = {BREAK: to_pi, GAME: to_tv}
        self.retry_s = retry_s
        self.tv_shows = GAME  # we never touch the tv at startup: assume it's on the firestick
        self._failed_at: float | None = None

    def apply(self, state: str, now: float):
        """call once per tick. returns (state, ok, secs) if it sent a command, else None."""
        if state == self.tv_shows:
            return None
        if self._failed_at is not None and now - self._failed_at < self.retry_s:
            return None
        ok, dt = self._cmd[state]()
        self._failed_at = None if ok else now
        if ok:
            self.tv_shows = state
        return state, ok, dt


    def reset_tv(self):
        """cec route, once at startup: send to_tv() whatever we believe, so a crash that left the tv on the pi's image
        cannot outlive the restart. never raises. returns ok."""
        try:
            ok, dt = self._cmd[GAME]()
        except Exception as e:
            log.error("startup to_tv() raised: %s", e)
            return False
        log.log(logging.INFO if ok else logging.ERROR, "startup: tv to the game (undo a crashed cover) %s in %.2fs",
                "ok" if ok else "FAILED", dt)
        if ok:
            self.tv_shows = GAME
        return ok

    def release(self):
        """shutdown / crash: if the tv is on the pi's image, give it back to the game (best effort, one try;
        cec.py has its own short timeout). the cover route does this in Cover.close() instead."""
        if self.tv_shows != BREAK:
            return None
        try:
            ok, dt = self._cmd[GAME]()
        except Exception as e:
            log.error("release: giving the tv back failed: %s", e)
            return False
        log.log(logging.INFO if ok else logging.ERROR, "release: tv back to the game %s", "ok" if ok else "FAILED")
        if ok:
            self.tv_shows = GAME
        return ok


class CoverGuard:
    """never leave the tv on the nature image when there is nothing to judge: if no frame has come for
    `limit_s` while the cover is up (tab gone, devtools down, no video), put the actuator back on GAME.
    when frames return the state machine's next tick puts the cover back if it is still a break."""

    def __init__(self, actuator: Actuator, limit_s: float = 60.0):
        self.actuator, self.limit_s = actuator, limit_s

    def idle(self, now: float, since_frame_s: float):
        if since_frame_s < self.limit_s or self.actuator.tv_shows != BREAK:
            return None
        res = self.actuator.apply(GAME, now)  # retries every retry_s if the call fails
        if res:
            log.error("no frames for %.0fs with the cover up: cover %s", since_frame_s, "DOWN" if res[1] else "down FAILED")
        return res


# ---------- frames -> features ----------

def squash(frame_bgr) -> np.ndarray:
    """the first two steps of every training frame (tools/make_dataset.py): squash to 224x224 (INTER_AREA, no aspect
    crop), then a jpeg round trip at quality 90. BGR uint8 224x224 out. both encoders start from this image."""
    import cv2
    img = frame_bgr
    if img.shape[:2] != (SIZE, SIZE):
        img = cv2.resize(img, (SIZE, SIZE), interpolation=cv2.INTER_AREA)
    return cv2.imdecode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1], cv2.IMREAD_COLOR)


def mobilenet_input(img_bgr) -> np.ndarray:
    """squashed 224 BGR frame -> 1x3x224x224 float32 RGB in [0, 1] (what preprocess() docs): PIL BILINEAR to 256,
    center crop 224 (torchvision weights.transforms())."""
    import cv2
    rgb = img_bgr[:, :, ::-1]
    try:
        from PIL import Image
        rgb = np.asarray(Image.fromarray(np.ascontiguousarray(rgb)).resize((256, 256), Image.BILINEAR))
    except ImportError:
        rgb = cv2.resize(rgb, (256, 256), interpolation=cv2.INTER_LINEAR)
    x = rgb[16:240, 16:240].astype(np.float32) / 255.0
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def preprocess(frame_bgr) -> np.ndarray:
    """one BGR frame -> 1x3x224x224 float32 RGB in [0, 1], replaying what the training features saw:
    tools/make_dataset.py squashed the frame to 224x224 (INTER_AREA) and saved it as jpeg quality 90, then
    torchvision's weights.transforms() (tools/extract_features.py) resized that to 256 (PIL BILINEAR),
    center-cropped 224. replaying all three steps (jpeg included) gives the training features exactly
    (cosine 1.0000 on real frames; skipping the jpeg or using cv2 bicubic drops to ~0.99 and flips the
    class on ~4% of seconds). pillow if available (exact), else cv2 bilinear (cosine ~0.9997).
    the imagenet mean/std normalization is inside the onnx (tools/export_model.py)."""
    return mobilenet_input(squash(frame_bgr))


def clip_input(img_bgr) -> np.ndarray:
    """open_clip's image transform (what tools/extract_clip_features.py ran on the training frames), numpy/PIL/cv2 only:
    resize the SHORTEST side to 224 with bicubic (PIL), center crop 224x224, RGB, scale to [0, 1]. the clip mean/std
    normalization is inside the onnx (tools/export_clip.py).
    on the training frames this is the identity: they are already 224x224 squashes (squash() above), so there is
    nothing to resize or crop. do NOT run it on the raw 16:9 frame: it would crop away the left and right 44% of the
    picture, which the head never saw. so the pi path is squash() -> clip_input(). pillow if available (exact),
    else cv2 bicubic (differs slightly from PIL's; only matters for non-224 input, which squash() never produces)."""
    import cv2
    h, w = img_bgr.shape[:2]
    rgb = img_bgr[:, :, ::-1]
    if min(h, w) != SIZE:
        nw, nh = (SIZE, max(SIZE, int(SIZE * h / w))) if w <= h else (max(SIZE, int(SIZE * w / h)), SIZE)  # torchvision: int(), not round()
        try:
            from PIL import Image
            rgb = np.asarray(Image.fromarray(np.ascontiguousarray(rgb)).resize((nw, nh), Image.BICUBIC))
        except ImportError:
            rgb = cv2.resize(np.ascontiguousarray(rgb), (nw, nh), interpolation=cv2.INTER_CUBIC)
    h, w = rgb.shape[:2]
    top, left = int(round((h - SIZE) / 2.0)), int(round((w - SIZE) / 2.0))  # torchvision center_crop
    x = rgb[top:top + SIZE, left:left + SIZE].astype(np.float32) / 255.0
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def preprocess_clip(frame_bgr) -> np.ndarray:
    return clip_input(squash(frame_bgr))


class Extractor:
    def __init__(self, onnx_path: str, threads: int = 2, crop=None):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        self.sess = ort.InferenceSession(onnx_path, opts, providers=["CPUExecutionProvider"])
        self.input = self.sess.get_inputs()[0].name
        self.crop = crop  # (x, y, w, h) in source pixels: for window / screen sources with borders

    def __call__(self, frame_bgr) -> np.ndarray:
        if self.crop:
            x, y, w, h = self.crop
            frame_bgr = frame_bgr[y:y + h, x:x + w]
        return self.sess.run(None, {self.input: preprocess(frame_bgr)})[0][0]


class FusedExtractor:
    """mobilenet + clip on every frame -> one [mobilenet 576 | clip 512] vector (FusedDetector's input). the frame is
    squashed once and shared. `timings` = (mobilenet ms, clip ms) of the last frame, each with its own preprocessing."""

    def __init__(self, mobilenet: Extractor, clip_path: str, threads: int = 2):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        self.mob = mobilenet
        self.clip = ort.InferenceSession(clip_path, opts, providers=["CPUExecutionProvider"])
        self.clip_input = self.clip.get_inputs()[0].name
        self.timings = (0.0, 0.0)

    def __call__(self, frame_bgr) -> np.ndarray:
        if self.mob.crop:
            x, y, w, h = self.mob.crop
            frame_bgr = frame_bgr[y:y + h, x:x + w]
        t0 = time.perf_counter()
        img = squash(frame_bgr)
        m = self.mob.sess.run(None, {self.mob.input: mobilenet_input(img)})[0][0]
        t1 = time.perf_counter()
        c = self.clip.run(None, {self.clip_input: clip_input(img)})[0][0]
        t2 = time.perf_counter()
        self.timings = ((t1 - t0) * 1e3, (t2 - t1) * 1e3)
        return np.concatenate([m, c])


# ---------- frame sources: (t_seconds, frame) ----------

def _open_capture(source, width, height):
    import cv2
    if source.isdigit():  # a device index: opencv's native backend (avfoundation on a mac, which also lists screens)
        cap = cv2.VideoCapture(int(source))
    else:
        cap = cv2.VideoCapture(source, cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))  # usb cards: mjpg gives full rate at 720p
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


def camera_frames(source, fps, width, height):
    """sample ~fps frames/s from a capture device, forever. we grab() every frame the card produces
    (cheap, keeps the buffer fresh even while a slow cec call blocks us) but only decode the ones
    we sample. if the card goes away, reopen it every few seconds."""
    period, t0, cap = 1.0 / fps, time.monotonic(), None
    next_t, last_fail = 0.0, 0.0
    while True:
        if cap is None:
            cap = _open_capture(source, width, height)
            if not cap.isOpened():
                log.error("cannot open %s, retrying in 5s", source)
                cap.release()
                cap = None
                time.sleep(5)
                continue
            log.info("opened %s at %dx%d", source, cap.get(3), cap.get(4))
        t = time.monotonic() - t0
        if not cap.grab():
            if t - last_fail > 5:
                log.error("capture read failed, reopening %s", source)
                last_fail = t
            cap.release()
            cap = None
            time.sleep(1)
            continue
        if t >= next_t:
            ok, frame = cap.retrieve()
            next_t = max(next_t + period, t + period / 2)  # no catch-up bursts after a stall
            if ok:
                yield t, frame


def video_frames(path, fps):
    """sample ~fps frames per second of VIDEO time from a file, as fast as we can decode."""
    import cv2
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        sys.exit(f"cannot open video {path}")
    native = cap.get(cv2.CAP_PROP_FPS) or 30.0
    period, next_t, i = 1.0 / fps, 0.0, 0
    while cap.grab():
        t = i / native
        i += 1
        if t + 1e-9 >= next_t:
            ok, frame = cap.retrieve()
            next_t = max(next_t + period, t + period / 2)
            if ok:
                yield t, frame
    cap.release()


# ---------- main ----------

@dataclass
class Tick:
    t: float
    probs: np.ndarray   # this second's frame alone: GAME, STUDIO, AD
    p_ad: float         # filtered
    hide: bool          # detector verdict
    state: str          # state machine output
    changed: bool


class Pipeline:
    """features in, state out; everything except the camera, the model and the tv (so tests can drive it)."""

    def __init__(self, detector: Detector, fps: float, machine: StateMachine | None = None,
                 max_cover_s: float | None = None, cooldown_s: float = 45.0):
        self.detector = detector
        self.ticker = Ticker(fps)
        self.sm = machine or make_state_machine()
        # opt-in (live-readiness #3): None = never force anything (the default, unchanged behavior)
        self.max_cover_s, self.cooldown_s = max_cover_s, cooldown_s
        self._break_since: float | None = None
        self._lockout_until = -1.0

    @property
    def state(self) -> str:
        return self.sm.state

    def _cap(self, state: str, tt: float) -> str:
        """max cover time: after max_cover_s of continuous BREAK force GAME and refuse BREAK for cooldown_s."""
        if state == BREAK and tt < self._lockout_until:
            state = GAME
        elif state == BREAK:
            if self._break_since is None:
                self._break_since = tt
            elif tt - self._break_since >= self.max_cover_s:
                log.error("cover has been up %.0fs: forcing it DOWN (max-cover-s); no new cover for %.0fs. "
                          "a stuck feed or a misread game?", tt - self._break_since, self.cooldown_s)
                state, self._lockout_until = GAME, tt + self.cooldown_s
        if state == GAME:
            self._break_since = None
            self.sm.state, self.sm._since = GAME, None
        return state

    def force_game(self):
        """drop to GAME now (stale feed / failing ticks): the filter itself is left alone."""
        self._break_since = None
        self.sm.state, self.sm._since = GAME, None

    def add(self, t: float, feat) -> list[Tick]:
        out = []
        for tt, mean_feat in self.ticker.add(t, feat):
            before = self.sm.state
            r = self.detector.step(mean_feat)
            state = self.sm.update(to_signals(r.hide), tt)
            if self.max_cover_s:
                state = self._cap(state, tt)
            out.append(Tick(tt, r.probs, r.p_ad, r.hide, state, state != before))
        return out


def run(frames, extract, pipeline, actuator, dry_run, stale=None, on_tick=None, hold_s=5.0, log_tick_s=0.0,
        err_log_s=30.0):
    """the live loop. stale: a StaleFeedGuard (opt-in); on_tick(t): per-frame hook (cover respawn watch);
    hold_s: after this many seconds of failing ticks the cover is dropped; log_tick_s: >0 = per-tick lines at most
    that often (state changes always logged); default 0 = one line per tick as before."""
    t_first = t_last = None
    hid = 0.0
    switches = 0
    stale_on = False
    err_since, err_n, err_total, fell_back = None, 0, 0, False
    err_lim = RateLimiter(err_log_s)
    last_tick_log = None

    def to_game(t):
        pipeline.force_game()
        if not dry_run:
            res = actuator.apply(GAME, t)
            if res:
                log_cec(*res)

    def log_cec(state, ok, dt):
        log.log(logging.INFO if ok else logging.ERROR, "cec %s %s in %.2fs",
                "to_pi" if state == BREAK else "to_tv", "ok" if ok else "FAILED", dt)

    for t, frame in frames:
        try:
            if on_tick is not None:
                on_tick(t)
            if stale is not None:
                why = stale.update(t, frame)
                if why:
                    if not stale_on:
                        stale_on = True
                        log.error("capture is %s for %.0fs: cover DOWN, detector paused until the picture is live "
                                  "again (stale-feed-s)", why, stale.limit_s)
                    to_game(t)   # also retries a failed uncover
                    continue
                if stale_on:
                    stale_on = False
                    log.info("capture is live again: detector resumed")
            feat = extract(frame)
            if getattr(extract, "timings", None):
                log.info("t=%8.2f ms mobilenet=%.0f clip=%.0f", t, *extract.timings)
            for k in pipeline.add(t, feat):
                if t_last is not None and k.state == BREAK:
                    hid += k.t - t_last
                t_first = k.t if t_first is None else t_first
                t_last = k.t
                g, s, a = k.probs
                if k.changed or not log_tick_s or last_tick_log is None or k.t - last_tick_log >= log_tick_s:
                    last_tick_log = k.t
                    log.info("t=%8.2f frame GAME=%.2f STUDIO=%.2f AD=%.2f  P(AD)=%.3f hide=%d state=%s%s", k.t, g, s, a,
                             k.p_ad, k.hide, k.state, f"  <-- {k.state}" if k.changed else "")
                if k.changed:
                    switches += 1
                    if dry_run:
                        log.info("DRY RUN: would %s", "to_pi() (show nature)" if k.state == BREAK else "to_tv() (back to game)")
                if not dry_run:
                    res = actuator.apply(k.state, k.t)
                    if res:
                        log_cec(*res)
            if err_since is not None:
                log.info("ticks are working again after %d failures", err_n)
            err_since, err_n, fell_back = None, 0, False
        except CoverFatal:
            raise
        except Exception as e:   # one bad tick must not end the run (live-readiness #7); KeyboardInterrupt still does
            err_since = t if err_since is None else err_since
            err_n += 1
            err_total += 1
            skipped = err_lim.allow("tick")
            if skipped is not None:
                log.error("tick at t=%.2f failed (%s: %s); %d in a row, %d total%s", t, type(e).__name__, e, err_n,
                          err_total, f", {skipped} log lines suppressed" if skipped else "")
            if t - err_since >= hold_s:   # the last decision was kept for hold_s; past that, do not cover
                if not fell_back:
                    fell_back = True
                    log.error("ticks failing for %.0fs: falling back to NOT covering until they work again", t - err_since)
                try:
                    to_game(t)
                except CoverFatal:
                    raise
                except Exception as e2:
                    if err_lim.allow("fallback") is not None:
                        log.error("fallback to GAME failed: %s", e2)
    if t_first is not None:
        span = t_last - t_first
        log.info("done: %.0fs of video, %d state changes, nature image up %.0fs (%.1f%%)",
                 span, switches, hid, 100 * hid / span if span else 0)


def load_detector(path, clip_model=None, ctx=False):
    """the detector class the flags ask for (plain unless opted in); replay_live uses this too."""
    return FusedDetector.load(path) if clip_model else CtxDetector.load(path) if ctx else Detector.load(path)


class _Fmt(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", required=True, help="mobilenet_v3_small .onnx from tools/export_model.py")
    ap.add_argument("--detector", required=True,
                    help="model.npz from tools/export_model.py (with --clip-model: model_clip.npz from tools/export_clipfuse.py)")
    ap.add_argument("--clip-model", help="opt-in clip fusion: clip_vitb32.onnx from tools/export_clip.py; runs both encoders per frame")
    ap.add_argument("--ctx", action="store_true",
                    help="opt-in game-centroid detector (methods/r5_pi_ctx.py): --detector is model_ctx.npz from tools/export_ctx.py; mobilenet only")
    ap.add_argument("--source", default="/dev/video0", help="v4l2 device path, or a device index (e.g. 0 on a mac)")
    ap.add_argument("--res", default="1280x720", help="capture size WxH")
    ap.add_argument("--crop", help="x,y,w,h in source pixels, cut out before scoring (window/screen sources with borders)")
    ap.add_argument("--fps", type=float, default=1.0, help="frames scored per second (1-2; >1 averages within each second)")
    ap.add_argument("--enter", type=float, help="override the model's hide-on threshold on filtered P(AD)")
    ap.add_argument("--leave", type=float, help="override the model's hide-off threshold")
    ap.add_argument("--enter-delay", type=float, default=0.0, help="extra seconds the state machine waits before BREAK")
    ap.add_argument("--exit-delay", type=float, default=0.0, help="extra seconds the state machine waits before GAME")
    ap.add_argument("--threads", type=int, default=2, help="onnxruntime threads")
    ap.add_argument("--dry-run", metavar="VIDEO", help="read this video file instead of the camera; no cec")
    ap.add_argument("--player", action="store_true",
                    help="pi as player: read the youtube tv tab over chromium's devtools port, hide with an overlay + mute (no cec)")
    ap.add_argument("--cover", default="assets/nature.jpg", help="--player: the image shown during breaks")
    ap.add_argument("--cover-timeout", type=float, default=60.0,
                    help="--player: take the cover down if no frame arrives for this many seconds")
    ap.add_argument("--frozen", type=float, default=20.0,
                    help="--player: reload the tab if the playing video has not advanced for this many seconds")
    ap.add_argument("--max-cover-s", type=float, default=0.0,
                    help="opt-in (default 0 = off): force the cover down after this many seconds of continuous BREAK. "
                         "recommended 540 (9 min), see docs/live-readiness.md")
    ap.add_argument("--max-cover-cooldown", type=float, default=45.0,
                    help="with --max-cover-s: seconds the cover may not go back up after being forced down")
    ap.add_argument("--stale-feed-s", type=float, default=0.0,
                    help="opt-in (default 0 = off): if the captured picture is frozen or black for this many seconds, take the "
                         "cover down, pause the detector and log an ERROR (a stuck capture card can neither hold nor block the cover)")
    ap.add_argument("--tick-fail-hold-s", type=float, default=5.0,
                    help="a failing tick keeps the last decision for at most this many seconds, then the cover comes down")
    ap.add_argument("--cover-respawn-max", type=int, default=5,
                    help="--player: restart cover.py when it dies; after this many failures in a row, take the sound back and exit 3")
    ap.add_argument("--no-startup-to-tv", action="store_true",
                    help="camera + cec route: skip the one to_tv() sent at startup (it undoes a crash that left the tv on the image)")
    ap.add_argument("--log-file", help="also log to this file, size-capped (rotating)")
    ap.add_argument("--log-max-mb", type=float, default=5.0, help="--log-file: size of one file; --log-backups old files are kept")
    ap.add_argument("--log-backups", type=int, default=3)
    ap.add_argument("--log-rate-s", type=float, default=60.0,
                    help="the same warning/error line is logged at most once per this many seconds (0 = off); it says how many it skipped")
    ap.add_argument("--log-tick-s", type=float, default=0.0,
                    help="opt-in: per-tick lines at most every N seconds (state changes always logged); default 0 = every tick")
    ap.add_argument("--selftest", action="store_true",
                    help="pre-flight: load models, check capture / cec-ctl / devtools, write+read the cover state once, "
                         "print a pass/fail table and exit (stop adswap-live first)")
    ap.add_argument("--start-chromium", action="store_true", help="--player: launch chromium on tv.youtube.com first")
    a = ap.parse_args(argv)

    setup_logging(_Fmt("%(asctime)s %(levelname)s %(message)s"), a.log_rate_s, a.log_file,
                  int(a.log_max_mb * 1e6), a.log_backups)
    if a.selftest:
        from adswap import selftest
        sys.exit(selftest.selftest(a))

    if a.ctx and a.clip_model:
        sys.exit("--ctx is mobilenet-only, drop --clip-model")
    det = load_detector(a.detector, a.clip_model, a.ctx)
    if a.enter is not None or a.leave is not None:
        det.enter = a.enter if a.enter is not None else det.enter
        det.leave = a.leave if a.leave is not None else det.leave
        if not det.leave < det.enter:
            sys.exit("--leave must be below --enter")
    crop = tuple(int(v) for v in a.crop.split(",")) if a.crop else None
    extract = Extractor(a.model, a.threads, crop)
    if a.clip_model:
        extract = FusedExtractor(extract, a.clip_model, a.threads)
        log.info("clip fusion on: %s, fuse_w=%g", a.clip_model, det.fuse_w)
    if a.ctx:
        log.info("ctx detector on: %d-d centroid space, w=%g s0=%g tau=%gs", det.P.shape[1], det.ctx_w, det.ctx_s0, det.ctx_tau)
    pipe = Pipeline(det, a.fps, make_state_machine(a.enter_delay, a.exit_delay),
                    max_cover_s=a.max_cover_s or None, cooldown_s=a.max_cover_cooldown)
    log.info("start: classes=%s beta=%g enter=%g leave=%g d_max=%d fps=%g state-delays=%g/%g %s", list(CLASSES), det.beta,
             det.enter, det.leave, det.d_max, a.fps, a.enter_delay, a.exit_delay, "DRY RUN" if a.dry_run else "LIVE")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))  # systemd stop: clean up below
    cover, on_tick, code = None, None, 0
    actuator = Actuator()
    if a.dry_run:
        frames = video_frames(a.dry_run, a.fps)
    elif a.player:
        from adswap import player
        if a.start_chromium:
            player.start_chromium()
            time.sleep(10)
        browser = player.Browser()
        cover = RespawningCover(lambda: player.Cover(a.cover, browser), max_fails=a.cover_respawn_max)
        on_tick = lambda t: cover.watch()  # noqa: E731
        actuator = Actuator(cover.to_pi, cover.to_tv)
        dog = player.Watchdog(browser, frozen_s=a.frozen, muted=lambda: actuator.tv_shows == BREAK)
        guard = CoverGuard(actuator, a.cover_timeout)
        frames = player.browser_frames(browser, a.fps, watchdog=dog, on_idle=guard.idle)
    else:
        w, hh = (int(x) for x in a.res.lower().split("x"))
        if not a.no_startup_to_tv:
            actuator.reset_tv()
        frames = camera_frames(a.source, a.fps, w, hh)
    try:
        stale = StaleFeedGuard(a.stale_feed_s) if a.stale_feed_s > 0 else None
        run(frames, extract, pipe, actuator, bool(a.dry_run), stale=stale, on_tick=on_tick, hold_s=a.tick_fail_hold_s,
            log_tick_s=a.log_tick_s)
    except KeyboardInterrupt:
        log.info("stopped")
    except CoverFatal as e:
        log.error("giving up: %s; the sound is restored below and the process exits 3 (systemd restarts it)", e)
        code = 3
    finally:
        if cover is not None:
            cover.close()
        elif not a.dry_run:
            actuator.release()  # cec route: never leave the tv on the nature image (live-readiness #2)
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
