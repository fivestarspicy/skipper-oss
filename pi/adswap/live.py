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

opt-in dvr ad skipping (--player only): skip maps from tools/skipmap.py in a folder, <watch_id>.json each. when the tab
plays a recording that has a map, its ad breaks are seeked over (adswap/skip.py); the detector keeps running as the
fallback. without --skip-maps nothing changes:
  python3 -m adswap.live --player ... --skip-maps ~/.local/state/adswap/skipmaps

opt-in live survivor (any show a clip "show head" was fit on, adswap/showhead.py): --show-head head.npz (tools/skipmap.py
fit) + --clip-model clip_vitb32.onnx. while the tab plays a show whose title matches --show-titles (or control.json
"mode" is "show", set from the phone), clip + the head score each frame, a causal median + hysteresis decides, and that
verdict covers / mutes instead of the sports detector (which keeps running). a skip map still wins. with --show-head,
--clip-model feeds the show head only (no clip fusion for the sports detector). without --show-head nothing changes:
  python3 -m adswap.live --player ... --show-head model/head_e4.npz --clip-model model/clip_vitb32.onnx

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
from adswap.heal import EXIT_DEVTOOLS, DevtoolsGone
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
        if self._failed_at is not None and 0 <= now - self._failed_at < self.retry_s:  # a clock mix-up never blocks a retry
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


def ort_session(onnx_path, threads):
    """an onnxruntime session that sleeps between frames. by default its threads busy-wait for more work after every
    run (measured: ~33 ms of cpu each second for a 2 ms model, on some builds). same numbers out either way."""
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])


class Extractor:
    def __init__(self, onnx_path: str, threads: int = 2, crop=None):
        self.sess = ort_session(onnx_path, threads)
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
        self.mob = mobilenet
        self.clip = ort_session(clip_path, threads)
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
    feat: np.ndarray | None = None   # the vector the detector scored; only kept with --save-label-features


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
        self.keep_feat = False   # --save-label-features: hand each tick's vector on (Tick.feat)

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
            out.append(Tick(tt, r.probs, r.p_ad, r.hide, state, state != before,
                            mean_feat if self.keep_feat else None))
        return out


def run(frames, extract, pipeline, actuator, dry_run, stale=None, on_tick=None, hold_s=5.0, log_tick_s=0.0,
        err_log_s=30.0, steer=None, on_result=None):
    """the live loop. stale: a StaleFeedGuard (opt-in); on_tick(t): per-frame hook (cover respawn watch);
    hold_s: after this many seconds of failing ticks the cover is dropped; log_tick_s: >0 = per-tick lines at most
    that often (state changes always logged); default 0 = one line per tick as before. steer(tick) -> the state to
    show (opt-in, steer.Steering: control.json + healer); only good ticks ask it, the cover-down paths never do.
    on_result(tick): opt-in, called with each Tick after the actuator (the --record recorder)."""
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
            t0 = time.perf_counter()
            feat = extract(frame)
            t1 = time.perf_counter()
            if getattr(extract, "timings", None):
                log.info("t=%8.2f ms mobilenet=%.0f clip=%.0f", t, *extract.timings)
            ticks = pipeline.add(t, feat)
            pipeline.step_ms = (1000 * (t1 - t0), 1000 * (time.perf_counter() - t1))   # nerd mode (adswap/nerd.py)
            for k in ticks:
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
                    res = actuator.apply(steer(k) if steer is not None else k.state, k.t)
                    if res:
                        log_cec(*res)
                if on_result is not None:
                    on_result(k)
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


def _then(first, second):
    """on_idle chain: first(t, since) as before, then second(t, since)."""
    def run(t, since):
        if first is not None:
            first(t, since)
        second(t, since)
    return run


def make_hooks(a, pipe, actuator, cover=None, browser=None):
    """--heal-s / --state-dir (steer.Hooks). both off: a no-op that hands everything back unchanged."""
    from adswap.steer import Hooks
    return Hooks(getattr(a, "heal_s", 0.0), getattr(a, "state_dir", None), pipe, actuator, cover=cover, browser=browser)


def make_skip(folder, browser, actuator, pipe, hooks, clock=time.monotonic, show=None):
    """--skip-maps: the skip.SkipPlayback hook, wired into what --state-dir / --heal-s already set up. returns
    (skipper, wrap_idle, run_kwargs): wrap_idle(on_idle) runs the skipper after the existing on_idle chain;
    run_kwargs replaces hooks.run_kwargs() (a steer that keeps the cover up while a skip lands)."""
    from adswap import skip
    st = hooks.steering
    skipper = skip.SkipPlayback(
        skip.SkipDecider(skip.MapStore(folder, clock=clock)), browser, actuator, clock=clock,
        show=None if st is not None else (lambda: GAME if skipper.mapped() else pipe.state),       # steering takes it down itself after the pin
        allowed=None if st is None else (lambda: (st.refresh() or {}).get("enabled") is not False),
        cover_ok=None if st is None else st.would_cover)
    if st is not None:
        st.pin, st.mapped = skipper.holding, skipper.mapped
        kw = hooks.run_kwargs()
    else:
        kw = {"steer": lambda k: BREAK if skipper.holding() else GAME if skipper.mapped() else
              (show.decide(k.state) if show is not None else k.state)}
    prev = hooks.extra_status   # --show-head may have added its own fields first
    hooks.extra_status = lambda: {**(prev() if prev is not None else {}), "skipmap": skipper.status()}

    def wrap_idle(first):
        def on_idle(t, since):
            if first is not None:
                first(t, since)
            skipper.idle(t, since)
        return on_idle
    log.info("skip maps: on, from %s", skipper.decider.maps.dir)
    return skipper, wrap_idle, kw


def make_show(a, hooks, browser=None):
    """--show-head: the showhead.ShowMode, wired into steering (or not: then the caller makes run()'s steer from
    show.decide) and status.json. the caller adds show.idle to on_idle and wraps the extractor with show.extract."""
    from adswap import showhead
    det = showhead.ShowDetector(a.show_median, a.show_enter, a.show_leave)
    st = hooks.steering
    jump_s = getattr(a, "show_jump_s", 0) or 0
    jumper = (showhead.Jumper(showhead.browser_seek_by(browser), jump_s, getattr(a, "show_jump_back_s", None))
              if jump_s > 0 and browser is not None else None)
    show = showhead.ShowMode(showhead.ClipEncoder(a.clip_model, getattr(a, "show_threads", None) or a.threads), showhead.load_head(a.show_head), det,
                             a.show_titles, browser=browser, control=st.refresh if st is not None else None,
                             jumper=jumper, skip_sports=bool(getattr(a, "show_skip_sports", False)))
    if jumper is not None:
        log.info("show head: jumping through breaks, +%gs at a time, back %gs on landing", jump_s, jumper.back_s)
    if st is not None:
        st.show = show.decide
    prev = hooks.extra_status
    hooks.extra_status = lambda: {**(prev() if prev is not None else {}), **show.status()}
    log.info("show head: on, %s + %s, titles /%s/, median %d enter %g leave %g", a.show_head, a.clip_model,
             a.show_titles, det.median, det.enter, det.leave)
    return show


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
                    help="opt-in game-centroid detector (methods/r5_pi_ctx.py): --detector is model_ctx.npz from tools/export_ctx.py, or model_fast.npz; mobilenet only")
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
    ap.add_argument("--pin-output", metavar="WxH[@HZ]",
                    help="--player, opt-in: keep the tv output at this mode (e.g. 1920x1080@60). checks every "
                         "--pin-output-every s; when the tv has flipped the pi to another mode (4k after an EDID "
                         "change) it sets it back, refits chromium's window and rebuilds the cover. see adswap/display.py")
    ap.add_argument("--pin-output-name", metavar="NAME", help="with --pin-output: the wlr-randr output (default: the first "
                    "enabled HDMI one)")
    ap.add_argument("--pin-output-every", type=float, default=5.0, help="with --pin-output: seconds between checks")
    ap.add_argument("--cover-ticker", metavar="TXT",
                    help="with --fancy-cover: show this file's lines top-left on the cover while it is < 3 min old")
    ap.add_argument("--fancy-cover", action="store_true",
                    help="--player, opt-in: fade the cover in/out, --cover may be a folder of images (one per break), "
                         "a break clock, and in train mode (remote) a small live peek of the tv in a corner")
    ap.add_argument("--peek", metavar="JPG",
                    help="--player, opt-in: write the latest frame here each second for the train-mode peek "
                         "(cover + phone remote). use a tmpfs, e.g. $XDG_RUNTIME_DIR/adswap-peek.jpg")
    ap.add_argument("--os-mute", action="store_true",
                    help="--player, opt-in: also mute the pi's audio output (wpctl) while covered; the tab mute alone leaks "
                         "~1-3 s at the start of many ads. unmuted at startup and on exit")
    ap.add_argument("--fade-in-s", type=float, default=0.0,
                    help="--player, opt-in (default 0 = unmute at once): when the cover comes down, ramp the tab's volume "
                         "from 0 back to the person's own level over this many seconds (e.g. 1.0). muting stays instant")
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
    ap.add_argument("--heal-s", type=float, default=0.0,
                    help="--player, opt-in (default 0 = off): if the tab is on a watch page and no video has advanced for this "
                         "many seconds (error page, stuck, paused but not by the user), cover down + sound on, then play / "
                         "reload / re-navigate with backoff, forever; devtools gone for minutes = exit 4. see adswap/heal.py")
    ap.add_argument("--state-dir", help="opt-in: write status.json about once a second and obey control.json (the phone "
                                        "remote) in this folder. omitted = neither")
    ap.add_argument("--start-chromium", action="store_true", help="--player: launch chromium on tv.youtube.com first")
    ap.add_argument("--record", metavar="DIR", help="--player, opt-in: also save every scored frame + each tick's decision "
                                                    "under DIR (adswap/recorder.py; refused inside a git work tree). omitted = nothing saved")
    ap.add_argument("--skip-maps", metavar="DIR",
                    help="--player, opt-in: skip maps (<watch_id>.json from tools/skipmap.py) in DIR; a dvr recording with a "
                         "map gets its ad breaks seeked over (the detector stays on as the fallback). omitted = no seeking")
    ap.add_argument("--save-label-features", action="store_true",
                    help="opt-in, needs --state-dir: keep the detector's feature vectors from the --label-window-s seconds "
                         "before each phone-remote ad / not-ad tap in <state-dir>/label_features/ (numbers only, no "
                         "frames) for tools/refit.py. omitted = nothing kept")
    ap.add_argument("--label-window-s", type=float, default=5.0,
                    help="--save-label-features: seconds of ticks before a tap that get its label")
    ap.add_argument("--show-head", metavar="NPZ",
                    help="opt-in, needs --clip-model: a clip show head (tools/skipmap.py fit, e.g. survivor's head_e4.npz). "
                         "shows matching --show-titles (or control.json mode=show) are covered by its verdict instead of "
                         "the sports detector's. omitted = nothing changes")
    ap.add_argument("--show-titles", default=r"\bsurvivor\b",
                    help="--show-head: regex (case-insensitive) on the playing title that switches to the show head")
    ap.add_argument("--show-median", type=int, default=5, help="--show-head: causal running median over this many frames")
    ap.add_argument("--show-enter", type=float, default=0.8, help="--show-head: cover when the smoothed P(ad) >= this")
    ap.add_argument("--show-skip-sports", action="store_true",
                    help="--show-head, opt-in: in show mode skip the sports model (its verdict is unused there; saves cpu)")
    ap.add_argument("--show-threads", type=int, help="--show-head: onnxruntime threads for clip (default --threads)")
    ap.add_argument("--capture-quality", type=int, default=95,
                    help="--player: jpeg quality of the per-second screen grab (lower = cheaper for chromium)")
    ap.add_argument("--light-capture", action="store_true",
                    help="--player, opt-in: while no cover is up, take the per-second picture small from chromium's "
                         "compositor instead of a full-size screenshot (fewer dropped frames on a 60 fps game). under "
                         "a cover, or if it fails, the full-size one is used")
    ap.add_argument("--show-jump-s", type=float, default=0.0,
                    help="--show-head, opt-in (0 = off): watching on a delay, once the show head covers a break "
                         "jump ahead this many seconds at a time until the show is back (then back --show-jump-back-s)")
    ap.add_argument("--show-jump-back-s", type=float, default=None,
                    help="--show-jump-s: on landing in the show, seek back this far before the last jump's target "
                         "(plus what played while checking). default = --show-jump-s: back to the last ad spot, "
                         "the rest of the break plays covered, nothing of the show is skipped")
    ap.add_argument("--show-leave", type=float, default=0.5, help="--show-head: uncover when the smoothed P(ad) < this")
    ap.add_argument("--record-max-gb", type=float, default=20.0, help="--record: stop saving frames once DIR holds this many GB")
    ap.add_argument("--record-min-free-gb", type=float, default=10.0,
                    help="--record: stop saving frames when the disk has less than this many GB free (ticks go on)")
    a = ap.parse_args(argv)

    setup_logging(_Fmt("%(asctime)s %(levelname)s %(message)s"), a.log_rate_s, a.log_file,
                  int(a.log_max_mb * 1e6), a.log_backups)
    if a.selftest:
        from adswap import selftest
        sys.exit(selftest.selftest(a))

    show_head = getattr(a, "show_head", None)
    if show_head and not a.clip_model:
        sys.exit("--show-head needs --clip-model (the clip onnx it scores frames with)")
    fuse_clip = None if show_head else a.clip_model   # with --show-head, clip feeds the show head only
    if a.ctx and fuse_clip:
        sys.exit("--ctx is mobilenet-only, drop --clip-model")
    det = load_detector(a.detector, fuse_clip, a.ctx)
    if a.enter is not None or a.leave is not None:
        det.enter = a.enter if a.enter is not None else det.enter
        det.leave = a.leave if a.leave is not None else det.leave
        if not det.leave < det.enter:
            sys.exit("--leave must be below --enter")
    crop = tuple(int(v) for v in a.crop.split(",")) if a.crop else None
    extract = Extractor(a.model, a.threads, crop)
    if fuse_clip:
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
    rec = None   # --record (player route)
    skip_kw = None   # --skip-maps (player route): run()'s steer
    show = None      # --show-head
    actuator = Actuator()
    if a.dry_run:
        frames = video_frames(a.dry_run, a.fps)
    elif a.player:
        from adswap import player
        if a.start_chromium:
            player.start_chromium()
            time.sleep(10)
        browser = player.Browser()
        if (getattr(a, "capture_quality", 95) or 95) != 95:   # tests pass fake browsers: only touch it when set
            browser.capture_quality = a.capture_quality
        if getattr(a, "peek", None):
            browser.peek = a.peek
        if (getattr(a, "fade_in_s", 0) or 0) > 0:   # opt-in: gentle sound return (player.mute_js)
            browser.fade_in_s = a.fade_in_s
            log.info("sound fades back in over %g s when the cover comes down", a.fade_in_s)
        if getattr(a, "os_mute", False):
            try:
                player.sink_mute(False)  # a killed run may have left the output muted
            except Exception as e:   # no sound output yet (tv off, pipewire still starting): not a reason to not start
                log.warning("could not unmute the pi's output at start: %s", e)
        extra = {"os_mute": True} if getattr(a, "os_mute", False) else {}
        if getattr(a, "fancy_cover", False):   # opt-in: fades, an image folder, train-mode peek (cover.py --fx)
            extra["cover_args"] = ["--fx"] + (["--peek", a.peek] if getattr(a, "peek", None) else []) + \
                (["--state-dir", a.state_dir] if getattr(a, "state_dir", None) else []) + \
                (["--ticker", a.cover_ticker] if getattr(a, "cover_ticker", None) else [])
        if getattr(a, "state_dir", None):   # the ad count, one quiet line on the cover (adswap/tally.py)
            extra["cover_args"] = extra.get("cover_args", []) + ["--tally", a.state_dir]
        cover = RespawningCover(lambda: player.Cover(a.cover, browser, **extra), max_fails=a.cover_respawn_max)
        on_tick = lambda t: cover.watch()  # noqa: E731
        actuator = Actuator(cover.to_pi, cover.to_tv)
        if getattr(a, "light_capture", False):
            browser.light_capture, browser.covered = True, lambda: actuator.tv_shows == BREAK
            log.info("light capture: small pictures while no cover is up")
        dog = player.Watchdog(browser, frozen_s=a.frozen, muted=lambda: actuator.tv_shows == BREAK)
        guard = CoverGuard(actuator, a.cover_timeout)
        hooks = make_hooks(a, pipe, actuator, cover, browser)
        on_idle = hooks.on_idle(guard.idle)
        if show_head:
            show = make_show(a, hooks, browser)
        if getattr(a, "skip_maps", None):
            skipper, wrap_idle, skip_kw = make_skip(a.skip_maps, browser, actuator, pipe, hooks,
                                                    **({"show": show} if show is not None else {}))
            on_idle = wrap_idle(on_idle)
            if show is not None:
                show.mapped = skipper.mapped
        if show is not None:
            on_idle = _then(on_idle, show.idle)
        if getattr(a, "pin_output", None):   # opt-in: the tv flipping the pi to 4k (adswap/display.py)
            from adswap.display import DisplayGuard, park_pointer
            dguard = DisplayGuard(a.pin_output, output=a.pin_output_name, browser=browser, cover=cover,
                                  every=a.pin_output_every, env=player.session_env(), park=park_pointer)
            dguard.idle()   # at startup too, not only after the first frame
            on_idle = _then(on_idle, dguard.idle)
            log.info("display: pinning the tv output to %s", a.pin_output)
        frames = player.browser_frames(browser, a.fps, watchdog=hooks.watchdog(dog), on_idle=on_idle)
        if getattr(a, "record", None):   # same frames the detector scores, never a second capture
            from adswap import recorder
            rec = recorder.from_args(a, url=lambda: browser.eval("location.href"), shown=lambda: actuator.tv_shows)
            frames = rec.wrap(frames) if rec else frames
            if rec and skip_kw is not None:
                skipper.on_event = rec.event
    else:
        w, hh = (int(x) for x in a.res.lower().split("x"))
        if not a.no_startup_to_tv:
            actuator.reset_tv()
        frames = camera_frames(a.source, a.fps, w, hh)
    if getattr(a, "skip_maps", None) and (not a.player or a.dry_run):
        log.warning("--skip-maps only works with --player; ignored")
    if not a.player or a.dry_run:
        hooks = make_hooks(a, pipe, actuator)
        if show_head:   # no tab, no title: show mode only via control.json mode=show (needs --state-dir)
            show = make_show(a, hooks)
        on_tick = hooks.on_tick(on_tick)
    if show is not None:
        extract = show.extract(extract)
    labels = None
    if getattr(a, "save_label_features", False):   # opt-in: vectors behind the remote's taps (adswap/labelcap.py)
        from adswap import labelcap
        labels = labelcap.from_args(a, pipe)
    run_kw = skip_kw if skip_kw is not None else hooks.run_kwargs()
    if show is not None and "steer" not in run_kw:
        run_kw = {"steer": lambda k: show.decide(k.state)}
    results = [f for f in (rec.on_tick if rec else None, labels.on_tick if labels else None) if f is not None]
    try:
        stale = StaleFeedGuard(a.stale_feed_s) if a.stale_feed_s > 0 else None
        run(frames, extract, pipe, actuator, bool(a.dry_run), stale=stale, on_tick=on_tick, hold_s=a.tick_fail_hold_s,
            log_tick_s=a.log_tick_s, **({"on_result": results[0] if len(results) == 1 else
                                         (lambda k: [f(k) for f in results])} if results else {}),
            **run_kw)
    except KeyboardInterrupt:
        log.info("stopped")
    except CoverFatal as e:
        log.error("giving up: %s; the sound is restored below and the process exits 3 (systemd restarts it)", e)
        code = 3
    except DevtoolsGone as e:
        log.error("giving up: %s; the sound is restored below and the process exits %d (systemd restarts it)", e,
                  EXIT_DEVTOOLS)
        code = EXIT_DEVTOOLS
    finally:
        if cover is not None:
            cover.close()
        elif not a.dry_run:
            actuator.release()  # cec route: never leave the tv on the nature image (live-readiness #2)
        if labels is not None:   # after the tv is given back: this may wait a few seconds for its thread
            labels.close()
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
