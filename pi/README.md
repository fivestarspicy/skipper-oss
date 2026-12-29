# pi runtime

what runs on the box: `adswap/live.py` reads frames from the capture card, scores them with mobilenet_v3_small (onnxruntime) and the numpy detector (`adswap/detector.py`, a port of `methods/best.py` in the private adswap-data repo; opt-in variants: `FusedDetector`, `CtxDetector`), runs the result through `adswap/state.py`, and calls `cec.to_pi()` / `cec.to_tv()` when the state changes. runtime dependencies: numpy, opencv, onnxruntime. no torch, no sklearn, no gpu.

## 1. model files
the trained files are in `model/` (`install.sh` puts them in `~/adswap-box/model/`): `model.npz` (default detector), `model_ctx.npz` (`--ctx` variant), `model_fast.npz` (`--ctx`, what the box runs), `model_memory.npz` (`--ctx`, opt-in) and `mobilenet_v3_small.onnx` (feature extractor, used by all). `install.sh` builds the onnx once with `tools/export_onnx.py` (see the top-level README).

## 2. install on the pi 5 (debian 13 trixie, python 3.13, aarch64)
debian's python is "externally managed", so use a venv. onnxruntime and opencv publish aarch64 wheels (manylinux, cp313), so no compiling:
```
cd ~/adswap-box
python3 -m venv .venv
.venv/bin/pip install numpy onnxruntime opencv-python-headless
.venv/bin/python -c "import onnxruntime, cv2, numpy; print(onnxruntime.__version__, cv2.__version__)"
```
if `pip` says "no matching distribution" for onnxruntime, check `python3 --version` and `uname -m` (must be `aarch64`, i.e. 64-bit raspberry pi os); 32-bit os has no wheel. `apt install python3-opencv python3-numpy` is an alternative for those two, but onnxruntime is pip-only.

the capture card shows up as `/dev/video0`; your user needs the `video` group (`sudo usermod -aG video $USER`, then log in again). `v4l2-ctl --list-devices` (apt `v4l-utils`) shows which node is the card; usb cards often expose two nodes and only the first one streams. cec needs `cec-ctl` (apt `v4l-utils`) and `python3 -m adswap.cec setup` as root after each boot, as before.

## 3. run
try it on a recording first. nothing touches the tv in dry-run, and it reads frames as fast as it can decode:
```
cd ~/adswap-box
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model.npz --dry-run ~/game.mp4
```
live, with the card on `/dev/video0` (stop with ctrl-c):
```
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model.npz
```
one line per second, with timestamps:
```
2026-10-30T15:50:29.013 INFO t=  412.00 frame GAME=0.11 STUDIO=0.07 AD=0.82  P(AD)=0.464 hide=1 state=BREAK  <-- BREAK
2026-10-30T15:50:29.250 INFO cec to_pi ok in 0.21s
```
`frame ...` is that second's classifier output alone, `P(AD)` is the filtered probability the decision uses, `t` is seconds since start (video time in dry-run).

useful flags: `--fps 1|2` (default 1, which is what the model was tuned on; 2 averages the two frames of each second), `--source /dev/video2` (or a device index like `0` on a mac), `--res 1280x720`, `--crop x,y,w,h` (cut a window's borders off before scoring, for screen/window sources), `--enter` / `--leave` (override the model's 0.4 / 0.3), `--enter-delay` / `--exit-delay` (extra seconds in the state machine, default 0), `--threads 2`.

### opt-in: clip fusion (mobilenet + clip ViT-B/32, `methods/r3_clipfuse.py`)
round 3 found this hides less game (dev 98.3% ads / 0.9% game vs 97.9% / 1.4%). costs a second encoder per frame (~240 ms on the pi 5, fits the 1 frame/s budget). off by default: without `--clip-model` nothing changes.

the export tools for `clip_vitb32.onnx` and `model_clip.npz` are not in this repo yet (they train on the private data).
the pi side needs nothing new (numpy, opencv, onnxruntime, pillow if present):
```
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --clip-model model/clip_vitb32.onnx --detector model/model_clip.npz --dry-run ~/game.mp4
```
`--detector` must be `model_clip.npz` when `--clip-model` is given (the plain `model.npz` is refused, and vice versa). add `--player` / drop `--dry-run` as in the other modes. each frame logs an extra line `ms mobilenet=.. clip=..` (each encoder with its own preprocessing; the squash + jpeg is counted in the mobilenet number). use `--fps 1`: at 2 the two frames' clip vectors are averaged without re-normalizing, which the head never saw.

clip preprocessing (open_clip's transform: bicubic resize of the shortest side to 224, center crop 224, /255, clip mean/std inside the onnx): the training frames were already squashed to 224x224 jpeg q90, so on them resize + crop is the identity. the pi therefore does `squash()` (same as mobilenet) then `clip_input()` (the general resize + crop, equal to open_clip on any size, but a no-op here). do not feed the raw 16:9 frame to the crop.

### opt-in: game-centroid detector (mobilenet only, `methods/r5_pi_ctx.py`)
same mobilenet, no second encoder. on top of the usual head + filter it keeps a running centroid of "this game's own frames" in a 24-d lda space of the mobilenet vector, and frames that look unlike it push the filter toward AD (like it, toward GAME). research numbers (REPORT5, section 4/5): dev 96.2% ads / 0.9% game hidden vs 96.0% / 0.9% for the best.py replica, lockbox 98.3 / 1.7 vs 98.0 / 2.0, one fresh game 97.7 / 1.0 vs 97.4 / 1.4. a small gain (+0.3 pt at equal game hidden), mostly at low game budgets; hockey and ESPN did slightly worse on dev. cost: one extra 576x24 matmul and a second small filter per second (~0.1 ms). off by default: without `--ctx` nothing changes, and the plain loader refuses a ctx file (and the other way round).

the export tool for `model_ctx.npz` is not in this repo yet (it trains on the private data).

check it on a recorded game before the tv (same flags as live, `--ctx` and `model_ctx.npz`; compare with the plain model on the same frames):
```
python tools/replay_live.py ~/datasets/<game> --model model/mobilenet_v3_small.onnx --detector model/model.npz --out /tmp/base.csv
python tools/replay_live.py ~/datasets/<game> --model model/mobilenet_v3_small.onnx --detector model/model_ctx.npz --ctx --out /tmp/ctx.csv
python tools/replay_live.py --compare /tmp/base.csv /tmp/ctx.csv
```
look at: AD % covered, GAME % covered, wrongly-covered stretches, and ms/frame (on the pi, with frames from the collector). the plain `model.npz` thresholds are .4 / .3, the ctx ones .8 / .6: they are tuned together, so do not compare the two at a mixed threshold. pick a game that was NOT in the training set if you want an honest number (`--exclude-lockbox`, then replay a lockbox game).

enable on the pi (dry-run first, then live; add `--player` as usual):
```
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model_ctx.npz --ctx --dry-run ~/game.mp4
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model_ctx.npz --ctx
```
the start line logs `ctx detector on`. `--ctx` cannot be combined with `--clip-model`. the centroid starts empty at every program start and needs ~5 s of confident game frames before it does anything; it is never reset while running. to go back, drop `--ctx` and point `--detector` at `model.npz`. systemd units: add `--ctx` and the new `--detector` to the `ExecStart` line yourself; the shipped units still run the plain detector.

### fast detector (what the box runs)
`model_fast.npz` is the ctx detector plus two steps: a new camera shot counts for more than another second of the same shot, and a small tree model reads the result. it needs no second encoder and adds a fraction of a millisecond per second on a desktop cpu. it is what `adswap-live.service` uses, and it has run on one pi 5 at 1 check a second.

on 43 recorded games, each scored by a model that never saw it: the typical break is covered 1 s after it starts (`model_ctx.npz`: 3 s; average 3.2 s vs 4.7 s), the game is typically back 1 s after the break instead of 8 s (average 4.3 s vs 10.4 s), and the cover goes up over play by mistake 1.8 times per hour of play instead of 2.1. `--leave 0.4` gives the game back sooner than the model file's own 0.18; the cost is a peek at an ad, typically 4 s, in about 1 break in 3. about 1 break in 10 is still more than 10 s late.

its flags (keep `--ctx`; the file itself says which detector it is):
```
--ctx --detector model/model_fast.npz --enter 0.6 --leave 0.4 --exit-delay 0
```
to go back to the older one, put `--detector model/model_ctx.npz --enter 0.6 --leave 0.3 --exit-delay 3` on the `adswap-live` `ExecStart` line, then `systemctl --user daemon-reload && skipper restart`.

### opt-in: detector with memory (same mobilenet)
`model_memory.npz` is the fast detector plus three small recurrent networks that read the same numbers and remember the last stretch of the broadcast. the two opinions are averaged. it covers fewer things that are neither play nor ads: graphics, interviews, studio desks. no second encoder. **it has not run on a pi or a live tv yet.**

on 43 recorded games, each scored by a model that never saw it, at the same `--enter 0.6 --leave 0.4`: wrong covers over play 1.6 -> 1.0 per hour, over studio pictures 19 -> 10 per hour of them, ad time hidden 94.5 -> 94.8%, average delay into a break of 20 s or more 3.0 -> 3.1 s. long studio stretches (5 minutes or more) barely improve: 9.9 -> 9.1% of them is covered. the tests are game broadcasts, not studio shows.

to try it, change only the file on the `adswap-live` `ExecStart` line: `--detector model/model_memory.npz`.

### pi as player (no capture card, no cec)
the pi plays youtube tv itself in chromium; live.py reads the `<video>` element over chromium's devtools port (localhost:9222) and hides breaks with a full-screen overlay (`adswap/cover.py`, wayland layer-shell) plus muting the tab. the video keeps playing under the overlay, so the detector keeps seeing it. extra installs:
```
sudo apt install gir1.2-gtklayershell-0.1
python3 -m venv --system-site-packages .venv    # system-site-packages: cover.py uses the apt python3-gi
.venv/bin/pip install onnxruntime websocket-client
```
once, at the pi: start chromium with `--player --start-chromium` (or `python3 -c "from adswap import player; player.start_chromium()"`) and sign into tv.youtube.com; the login stays in `~/.config/adswap-chromium`. then:
```
.venv/bin/python -m adswap.live --model model/mobilenet_v3_small.onnx --detector model/model.npz --player --cover assets/nature.jpg
```
gotchas: started over ssh, chromium hangs on every page unless `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus` is set (`player.session_env()` does it). `pgrep -f`/`pkill -f` patterns that appear in your own ssh command line match (and kill) that shell. verified 2026-10-30 on the pi 5: widevine 1080p plays, grabs are real pixels and keep coming under the overlay, mobilenet + preprocessing 20 ms per frame, stop (ctrl-c / SIGTERM) brings the overlay down and unmutes.

#### unattended: systemd units + watchdog
`systemd/` has user units that start chromium, then `live --player` (or the collect queue, never both) after the desktop login, and restart them on failure; install and log commands are in [systemd/README.md](systemd/README.md). in player mode `live.py` also runs a watchdog (`player.Watchdog`, same one `adswap.collect` uses):
- video not advancing for `--frozen` s (default 20) while not paused: reload the tab, press play again, re-mute if the cover is up; repeated reloads wait longer each time.
- "are you still watching" prompt: clicks only a button whose whole label is `yes` / `continue watching` / `i'm still watching` inside a visible container whose text looks like that prompt (`player.PROMPT_RULES`), and logs what it clicked. `python -m adswap.player prompt` shows what it would click right now.
- devtools gone (chromium restarting): reconnect with waits of 1, 2, 4 ... 15 s.
- no frame for `--cover-timeout` s (default 60) while the cover is up: the cover comes down and the tab is unmuted. it goes back up on the next frame if the detector still says break.

#### watching the live tab from another machine (e.g. a mac on the same network)

the devtools port (`localhost:9222`) is bound to localhost on the pi only, same as `live.py` itself connects to it — so a laptop on the same wifi can't hit it directly. tunnel it over ssh first, then point a desktop chrome at the tunnel:
```
ssh -L 9222:localhost:9222 <user>@<pi-host>
```
then on the laptop, open `chrome://inspect` in chrome, add `localhost:9222` under "discover network targets", and the adswap chromium tab shows up with a live screencast (devtools' remote-debugging viewer, not full video quality — it's for inspecting, not for watching the game). simpler alternative if you just want to see the game, not the pi's actual tab: open `https://tv.youtube.com` yourself, signed into the same account, in your own browser.

things to know:
- the filter is never reset while the program runs; it keeps its sense of "how long has this segment lasted" across hours. restart the program and it starts from a blank prior.
- a failed cec call is retried every 5 s until it takes. nothing is sent at startup (it assumes the tv is on the firestick).
- if the capture card disappears, the program keeps reopening it and the tv stays in whatever state it was in (there is no card-missing watchdog yet).
- the first run on the pi should be a dry-run on a recording, then live with the tv on a quiet channel; none of this has been run on the pi yet.

## replay a recorded game offline (`tools/replay_live.py`)
runs the exact live path (`live.Extractor`/`FusedExtractor` -> `Pipeline`: ticker, detector, state machine) over saved frames, so a change (clip on/off, int8 clip, `--enter`/`--leave`, delays) can be judged on a whole game before it goes near the tv. same flags as `adswap.live`. the filter runs once through the folder, never reset, chunks laid end to end.
input: a collector folder (`<name>/<ms>.jpg`, one or many) or a dataset folder (`frames/` + `labels.csv`). cover_on = state is BREAK. with labels it prints % of AD / GAME seconds covered, cover flips, the longest wrongly-covered GAME stretch, every such stretch >= 5 s (mm:ss in the chunk and absolute) and ms/frame.
```
# laptop / desktop (from the repo root; a venv with onnxruntime + opencv)
python tools/replay_live.py ~/datasets/cfb_tamu_bama --model model/mobilenet_v3_small.onnx --detector model/model.npz --out /tmp/base.csv
python tools/replay_live.py ~/datasets/cfb_tamu_bama --model model/mobilenet_v3_small.onnx --clip-model model/clip_vitb32.onnx --detector model/model_clip.npz --out /tmp/clip.csv
python tools/replay_live.py ~/datasets/cfb_tamu_bama --model ... --clip-model model/clip_vitb32_int8.onnx --detector model/model_clip.npz --out /tmp/clip_int8.csv
# pi (frames the collector saved; ms/frame here is the real number)
cd ~/adswap && python3 tools/replay_live.py ~/collect/<name> --model model/mobilenet_v3_small.onnx --detector model/model.npz --out base.csv
# diff two timelines: seconds where the cover differs, as stretches
python tools/replay_live.py --compare /tmp/clip.csv /tmp/clip_int8.csv
```
timeline csv: `t,p_ad,state,cover_on` (+ `chunk,t_chunk,label`). the dataset frames are already 224 squashes, the preprocessing replays them as live would (squash is a no-op on size, jpeg q90 round trip included).

## tests
```
cd pi && python3 -m unittest discover -s tests -t .      # or: python3 -m pytest -q tests
```
synthetic inputs only (the watchdog tests use a fake browser, no chromium). needs numpy; the opencv tests skip themselves if cv2 is missing.
