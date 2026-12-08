# live readiness review (no behavior change)

reviewed 2026-11-02 against `main` @ e68e10b. scope: the live decision path, `pi/adswap/{live,player,cover,cec,detector,state}.py`, `pi/systemd/*.service`, `tools/replay_live.py`. the live path has never run on a real game; nothing here was observed on hardware, it is all from reading the code and from the tests in `pi/tests/test_live_readiness.py`. each finding says what happens today, how bad it is, and a proposed fix. **(update: the fixes marked FIXED landed in the `agent/live-fixes` PR; round 2 (`agent/live-fixes2`) closes the open items marked FIXED (round 2). all of round 2 keeps live behavior opt-in or touches error paths only, see the table at the end.)**

two routes exist and they are not equally protected:
- **player route** (`--player`: chromium + overlay + tab mute, the systemd units). has a watchdog, a "no frames for 60 s, take the cover down" guard, a cleanup on exit, and auto-restart.
- **camera + cec route** (capture card, `cec-ctl`). has none of those: no guard, no cleanup, no unit file (the only unit, `adswap-nature.service`, shows the nature image forever). treat it as not live-ready.

how to read severity: **high** = kids can miss the game, or ads get through for the whole session, with nothing noticing. **medium** = bad but self-limiting or needs two things to go wrong. **low** = noisy or cosmetic.

tests: `PYTHONPATH=pi python -m unittest discover -s pi/tests` (or run from `pi/` with `-t .`). the 9 tests marked `expectedFailure` in `pi/tests/test_live_readiness.py` are the bugs below; the fix PR deleted the decorators; no expected failures are left. (`test_collect` needs `cv2`, like before.)

## findings, worst first

### 1. cover process dies: the whole game is muted, or ads leak all session — **high** (player route) — FIXED (round 2)
- **fixed (a, b):** `Cover._set` always attempts the unmute, even if `cover.py` is dead, and a dead overlay counts as 'down' once the sound is back (so `Actuator` stops retrying and the watchdog stops re-muting); `to_pi` with a dead overlay does not mute; `close()` always unmutes. **round 2 (c, d):** `guards.RespawningCover` wraps `player.Cover`. a dead overlay is restarted when a cover is wanted (`to_pi`) and, if it dies while up, on the next tick (`watch()`), so the picture comes back without a state change. every death or failed start is an incident; failed starts back off 2 s, 4 s, ... (cap 30 s) without blocking the loop; a respawn that stays alive 60 s clears the count; at `--cover-respawn-max` (default 5) incidents it raises `CoverFatal`: `main()` takes the overlay down, gives the sound back (`Cover.close()`), logs, and exits **3** so systemd restarts everything. a healthy cover.py is never touched, so normal cover timing is unchanged. residual: `Cover.__init__` still blocks on the 'ready' line if cover.py hangs before printing it (13).
- today: the nature image lives in a separate process (`cover.py`) that `live.py` signals. if it dies (GTK crash, compositor restart), `Cover._set` raises "cover.py exited" *before* it gets to `browser.mute()` (`player.py:453-458`), so `to_tv()` returns failure and the sound is never given back. `Actuator` keeps `tv_shows == BREAK` and retries every 5 s forever (`live.py:109-119`); the watchdog's `muted=` callback is `tv_shows == BREAK` (`live.py:452`), so it keeps re-muting the tab. result: picture visible, **audio muted for the rest of the game**. in the other direction (`to_pi` with a dead cover) nothing covers and nothing mutes: ads play in full. nothing ever restarts `cover.py` (only systemd restarts `live.py`).
- also `Cover.close()` skips `_set(False)` when the process is gone (`player.py:474`), so stop/crash after a cover death leaves the tab muted.
- tests: `CoverDeadTests` (two expected failures, plus a pin that shows the 12 retries per minute).
- fix: (a) in `_set`, always attempt the mute change, whatever the overlay signal did; (b) `close()` always unmutes; (c) if `cover.py` is dead, respawn it (or exit non-zero so systemd restarts everything, after taking the sound back); (d) make "cover failed N times in a row" an exit, not an endless retry.

### 2. camera route: stop or crash during a break leaves the tv on the nature image — **high** (cec route) — FIXED (round 2)
- **fixed:** `main()`'s `finally` calls `Actuator.release()` (one best-effort `to_tv()`, only if the tv is on the image) on the cec route. **round 2:** one `to_tv()` is sent at startup on the cec route (`Actuator.reset_tv()`, never raises; opt out with `--no-startup-to-tv`), so a crash that left the tv on the image is undone by the restart. an example unit for this route is `pi/systemd/adswap-live-cec.service.example` (not installed, `.example` so `cp adswap-*.service` skips it): `--selftest` as `ExecStartPre`, `ExecStopPost` to_tv, restart policy plus `StartLimit*`. the route is still untested on hardware.
- today: `main()` only cleans up if there is a `Cover` (`live.py:462-464`). on the cec route a `systemctl stop`, ctrl-c, or any exception during a break leaves the tv on the pi's hdmi input showing nature. nothing is running to bring it back. a restart does not fix it either: `Actuator` assumes the tv is on the game at startup (`live.py:106`) and never sends `to_tv` until a break has come and gone.
- tests: `MainFailSafeTests`, two expected failures (stop, crash). the player-route equivalents pass today (cover comes down in `finally`).
- fix: in `finally`, call `to_tv()` if `actuator.tv_shows == BREAK` (best effort, short timeout). at startup on the cec route send one `to_tv()` so a previous crash is undone. add a systemd unit for this route with the same restart policy as the player one.

### 3. nothing caps how long the cover stays up while frames keep coming — **high** — FIXED, OPT-IN (max cover time only)
- **fixed:** `--max-cover-s N` forces the cover down after N s of continuous BREAK and refuses a new cover for `--max-cover-cooldown` s (default 45), logging an ERROR when it fires. **default is OFF (0)**, so normal behavior is unchanged. **recommended value: `--max-cover-s 540 --max-cover-cooldown 45`** (9 min; owner's call). **still open:** the 'bit-identical frames for 30 s' dead-feed check (see 8).
- today: `CoverGuard` only acts when frames *stop* (`live.py:122-136`). if frames keep arriving and the detector keeps saying ad, the cover stays up: a stuck capture card that repeats one ad frame, a game that looks like an ad for a long stretch (NBA TV highlights, arena promos, see `docs/product-routes.md` 7a), or a misfire. the filter holds AD indefinitely (`detector.py`, the oldest age bucket never ends); a manual check with 5000 s of ad frames was still hiding at the end. real breaks are a few minutes.
- tests: `DetectorFailureTests`: pin that a break is held with ad evidence, plus an expected failure that it is released by 20 minutes (placeholder number, owner decides).
- fix: a hard "max cover time" (suggest 8-10 min, owner's call): force GAME, then refuse to re-enter BREAK for ~30-60 s. also a "same picture" check: if the feature vector is bit-identical for 30 s, treat it as a dead feed (see 8). log loudly when it fires; it is the signal that something is wrong.

### 4. a hung `cec-ctl` freezes the whole loop — **high** (cec route) — PARTLY FIXED
- **fixed:** every `cec-ctl` call has a 3 s timeout (`cec.TIMEOUT_S`), treated as a failure. **still open:** running cec calls in a worker thread; a failed send still does setup + one resend, so a worst-case stall is ~9 s.
- today: `subprocess.run` with no timeout (`cec.py:19`). the call is made from the same thread that reads the capture card, so while it hangs there are no frames, no decisions, and no cover-down. `_send` also does a second `setup()` + resend on any failure (`cec.py:32-35`), doubling the stall; `setup()` needs root, so as a normal user it fails every time.
- tests: `CecTests` (one expected failure for the timeout, pins for the retry shape).
- fix: `timeout=` (2-3 s) on every call, treated as a failure; run cec calls in a worker thread so the loop never waits on the tv.

### 5. missing `cec-ctl` or `/dev/cec0` kills the loop — **medium** (cec route) — FIXED
- `_run` catches `OSError`/`TimeoutExpired`, logs, returns `(False, dt)`.
- today: `subprocess.run` raises `FileNotFoundError` instead of returning `(False, dt)` (`cec.py:19`). nothing catches it in `Actuator.apply` or `run()` (`live.py:347-372`), so the first break after a bad install crashes the process (and see 2: the tv is left covered).
- tests: `CecTests` (expected failure).
- fix: catch `OSError`/`TimeoutExpired` in `_run` and return `(False, dt)`.

### 6. one NaN, or a NaN model, silently turns the detector off for good — **high** (silent) — FIXED
- non-finite weights/parameters are refused at construction (all three detector classes); `step()` treats a non-finite feature vector as 'no opinion' (keeps the current decision, state untouched) and a non-finite filter state as a reset to 'not covering'; both log once per episode. A wrong feature *width* still raises (see 7).
- today: a single NaN feature (bad onnx output, odd frame) makes the filter state NaN; `a /= a.sum()` keeps it NaN (`detector.py:92`), `p_ad >= enter` is False forever, and the state is never reset. the box then "runs" all game, logs `P(AD)=nan`, and hides nothing (checked: 600 s of clear ad frames after one NaN, no hide). `Detector.__init__` checks shapes only, so a NaN-filled `model.npz` loads fine (`detector.py:42-47`). same for `FusedDetector` and `CtxDetector` (the ctx centroid would be poisoned too).
- tests: `DetectorFailureTests` (two expected failures).
- fix: refuse non-finite weights at load; in `step()`, if the input or the new state is non-finite, count it, `reset()` the filter, and treat the tick as "no opinion" (keep current state). log once per episode, not per tick.

### 7. an exception inside the loop ends the program — **medium** (player), **high** (cec, see 2) — FIXED (round 2)
- today: `run()` has no try/except around `extract`, `pipeline.add`, `actuator.apply` (`live.py:351-372`). a bad frame (empty crop after a resolution change, `crop` larger than the frame, onnx error, a `ValueError` from a feature-width mismatch, `cv2.imdecode` returning None) raises out and ends the process. player route: `finally` takes the cover down and systemd restarts in 5 s (`adswap-live.service`: `Restart=on-failure`), so it is fail-safe but loses the filter state and has a 10-20 s hole while chromium reattaches. repeated bad frames = a restart loop.
- **round 2:** `run()` catches `Exception` per frame (not `KeyboardInterrupt`, not `CoverFatal`). the failing tick is skipped and logged (at most one line per 30 s, with a count); the actuator is not touched, i.e. the last decision stays for `--tick-fail-hold-s` (default 5 s) of continuous failures, then the pipeline is set to GAME and the cover comes down (retried while ticks keep failing); when ticks work again the normal logic re-covers if it is still a break. it does not exit after N failures (a broken extractor just means no cover, which is the safe side); exceptions from the frame *source* still end the run as before.
- tests: `RunFailureTests`, `MainFailSafeTests`, `test_live_guards.TickFailureTests`.
- original fix idea: catch per-frame exceptions in `run()`, log once with a counter, skip the frame; exit only after N in a row (so systemd restarts a truly broken box). `Extractor` should return None for an empty or odd frame instead of raising.

### 8. frozen or black capture is not noticed — **medium** (cec route; player route partly covered) — FIXED, OPT-IN (round 2)
- today: `camera_frames` only reacts to `grab()` failing (`live.py:279-286`). a card that keeps sending the last frame, or a "no signal" blue/black screen when the firestick sleeps, looks like a healthy feed. what the detector does with black is untested here (the training data has black frames between spots, so black may well read as AD): a sleeping firestick could cover the tv. a frozen ad frame holds BREAK (finding 3). player route: the watchdog reloads a tab whose video does not advance for 20 s (`player.py:385`) and `CoverGuard` covers "no video" (60 s), so this is mostly handled there.
- **round 2:** `--stale-feed-s N` (default 0 = off; suggested 20): `StaleFeedGuard` compares a coarse grayscale grid of each raw frame (mean abs difference < 0.5/255 = unchanged) and its mean luma (< 8 = black). unchanged or black for N s: ERROR logged once per episode, cover taken down (retried until it takes), pipeline set to GAME, and the detector is **not fed** while stale (its state is left alone). the first live frame logs 'live again' and normal decisions resume. not measured on a real capture card: **a card with sensor noise may never read as 'unchanged'** (then only black is caught); pick the thresholds after replaying a minute of an unplugged capture. a legitimately static picture (pause screen, long still graphic) for N s also counts as stale, which is why it is opt-in. the player route is covered by the watchdog; the flag also works there but is not needed.
- tests: `test_live_guards.StaleGuardTests`, `StaleRunTests`.
- original fix idea: track frame-to-frame difference (or feature identity) and a mean-luma floor in `camera_frames`; frozen or black for 15-30 s = "no feed": cover down, detector state left alone. replay a minute of unplugged capture through `tools/replay_live.py` and write down what it says.

### 9. the detector counts steps, not seconds — **medium/low**
- today: the filter assumes one step per second (its durations come from 1 s labels). a stalled loop (cec hang, throttled pi, devtools backoff up to 15 s, clip at 240 ms stacking with chromium) yields one tick for the whole stall (`Ticker.add`, `live.py:66-79`; test `GapTests`). segment ages then run slow: exits and entries lag more than the ~6 s median measured offline, and a 60 s outage mid-break is "one second" to the filter. `browser_frames` and `camera_frames` do not make catch-up bursts, which is right (`SlowLoopTests`). clip at ~240 ms is fine at 1 fps (24% of the budget) but there is no log line when a loop iteration takes longer than the period, so a slow box is invisible.
- fix: warn when an iteration takes > 1.5 periods (log the rate once a minute); optionally feed the filter a repeat of the last feature for short gaps (<= 3 s) so age keeps up. do not add this until measured on the pi with chromium running.

### 10. logging volume — **low** — PARTLY FIXED (round 2)
- today: one INFO line per tick (~150 bytes, about 13 MB/day if left running 24/7), plus one `ms mobilenet=.. clip=..` line per frame with `--clip`. under systemd it goes to journald, which rotates (default cap 10% of the disk, max 4 GB) so it will not fill the SD card, but it evicts the lines you want after a few days. error paths repeat without dedupe: "cannot open" every 5 s (`live.py:272`; ~17k lines/day while a card is missing), cec/cover FAILED every 5 s (`live.py:371`), and the unit restarts every 5 s on a model-load failure with a full traceback each time (no `StartLimit*`). pi OS journal may be volatile (lost at reboot) unless `/var/log/journal` exists. `collect.py`/`run_queue.sh` logs in `~/collect` are not covered here.
- **round 2:** warning/error lines are rate limited (`--log-rate-s`, default 60 s per logger + message template; the next line through says '[N similar suppressed]'); info lines are never dropped. `--log-file PATH` adds a size-capped `RotatingFileHandler` (`--log-max-mb` 5, `--log-backups` 3, so about 20 MB at most). `--log-tick-s N` (opt-in, default 0 = every tick as before) thins the per-tick line to one per N seconds; state changes are always logged. **not done:** a periodic status line, journald `SystemMaxUse=` / `Storage=persistent` (host config, not code), `StartLimit*` on the existing user units (the cec example has it).
- tests: `RunFailureTests`, `CameraFramesTests`, `test_live_guards.LogVolumeTests`.
- original fix idea: log state changes and a one-line status every 30-60 s; per-tick lines only with `--verbose`. dedupe repeated errors ("same error x N"). set `SystemMaxUse=` in journald.conf, `Storage=persistent`, and `StartLimitBurst/IntervalSec` on the unit.

### 11. open loop: nobody checks that the tv/overlay actually changed — **medium**
- today: `Actuator` believes `ok` from `cec-ctl` exit code or from "signal sent" (`live.py:109-119`); neither proves the screen changed (cec ack is not the tv obeying; a signal can be lost if cover.py is busy). a wrong belief is never corrected, because the actuator only acts on a state *change*. restarts also reset the belief to "game" (`live.py:106`), though the tv or tab may not be.
- fix: re-assert the current state every 30-60 s (idempotent for both overlay and cec); for the player route, ask devtools what is muted and cover.py for its state.

### 12. clock drift — **low**
- decisions use `time.monotonic()` (`live.py:266,278`, `player.py`) and video time in dry-run, never wall time (test `ClockAndUnitTests`); an NTP step or no-RTC boot only affects log timestamps. nothing to do.

### 13. startup and restart — **low/medium** — PARTLY FIXED (round 2: `--selftest`)
- model files and `assets/nature.jpg` are not in the repo (gitignored), so a first run on a fresh box fails at startup with a traceback and restarts every 5 s; the tv is untouched, so it fails safe (no cover) but silently. `Cover.__init__` blocks on `readline()` forever if cover.py hangs before printing "ready" (`player.py:446`), and its stderr goes to `/dev/null`, hiding the reason. the filter restarts "cold" (uniform prior): in a break it takes the usual few seconds to re-detect.
- reboot: the user units are `WantedBy=graphical-session.target`; the install notes already say to check that target is really active. `Restart=on-failure` does not restart a clean exit (0), which `live` never does on its own.
- **round 2:** `python -m adswap.live --model ... --detector ... [--player --cover ...] --selftest` prints a table and exits 0 / 1. checks: models + detector (loads, one grey frame through the extractor, finite features, one `det.step`, so a width mismatch shows), capture device opens and gives a frame (camera route), `cec-ctl` on PATH and `/dev/cec0` (camera route), devtools answers and the cover image decodes (`--player`), and the cover state is written and read back once: on `--player` the overlay goes up for 0.5 s (clamped to 1 s) and comes down in a `finally`, reading the overlay process and the tab's mute state both times; on the cec route only `to_tv()` is sent (a `to_pi()` would cover the tv). SKIP = not used on that route. stop `adswap-live` first. usable as `ExecStartPre=` (see the cec example unit). **not done:** timeout on cover.py's 'ready' line and keeping its stderr (`player.Cover` is left alone because the collector imports `player.py`).

### things that already work (pinned by tests)
player route crash or stop mid-break takes the overlay down and gives sound back (`MainFailSafeTests`); no frames for 60 s with the cover up takes it down (`test_watchdog.CoverSafetyTests`); frozen video reloads the tab; "still watching" prompts are dismissed; devtools drops are retried with backoff; mute is restored after a reload; a failed cec/cover call is retried every 5 s; SIGTERM becomes a clean shutdown; slow inference never causes catch-up bursts.

## before the first live game (checklist)

do these in order; each one is a few minutes.
1. pick the route: **player route only** for the first game. the cec route now has fixes for 2, 4, 5 and an example unit but has never run on hardware.
2. files present: `model/mobilenet_v3_small.onnx`, `model/model.npz`, `assets/nature.jpg`, `.venv` with `websocket-client`, `onnxruntime`, `opencv`. start with plain mobilenet; `--clip` and `--ctx` are not needed for a first run.
3. dry run first: `--dry-run game.mp4` on the pi on a recorded game; check CPU, temperature (`vcgencmd measure_temp`), and the `P(AD)` lines look sane.
4. push the tests: `PYTHONPATH=pi python -m unittest discover -s pi/tests` on the pi, all green.
5. kill test, cover up: during a break run `systemctl --user stop adswap-live` and confirm the image goes away *and* the sound comes back. then `kill -9` the `live` process and confirm the same within ~10 s (systemd should restart it).
6. cover-process test (finding 1): `pkill -f adswap.cover` during a break: expect 'cover.py died (incident 1/5)', 'restarted', picture back within a tick; at the end of the break the sound comes back. `pkill` it 5 times quickly: expect exit 3 with the sound back and systemd restarting the unit. manual recovery stays `systemctl --user restart adswap-live`.
6b. `--selftest` with adswap-live stopped: every line PASS (or SKIP).
7. no-feed test: pause the tab or navigate away with the cover up; the cover should drop within ~60 s.
8. cec/network failure test: unplug the network for a minute during a break (youtube stalls); confirm the cover comes down and returns to the game on its own.
9. have a remote way to unstick it: ssh from your phone, `systemctl --user restart adswap-live`, and the tv remote's input button for the cec route. know that one command before the game starts.
10. logs: `journalctl --user -u adswap-live -f` on a second screen for the first 20 minutes; `journalctl --disk-usage` before and after. consider `Storage=persistent` and `SystemMaxUse=200M`.
11. first game: watch it live at least through the first two breaks. have an adult in the room. set a note of anything that covered the game; the log line with `<-- BREAK` gives the time.
12. after: save the log, check `done:` summary percent-up and the count of `ERROR` lines (`journalctl --user -u adswap-live -p err`).

## round 2: what is new, flags, and what stays off

| change | flag | default | affects normal cover timing? |
| --- | --- | --- | --- |
| cover.py respawn + exit 3 after N incidents | `--cover-respawn-max 5` | on (error path only) | no |
| startup `to_tv()` (cec route) | `--no-startup-to-tv` to skip | on (cec route only; not `--player`, not `--dry-run`) | no (one cec call at startup) |
| frozen / black capture guard | `--stale-feed-s N` | **off (0)** | only when on |
| per-tick exception handling, hold then uncover | `--tick-fail-hold-s 5` | on (error path only; before, the process died) | no |
| warning/error rate limit | `--log-rate-s 60` (0 = off) | on | no (logs only) |
| size-capped log file | `--log-file PATH`, `--log-max-mb`, `--log-backups` | off (stdout only) | no |
| thinner per-tick log line | `--log-tick-s N` | **off (0)** | no (logs only) |
| `--selftest` | `--selftest` | off | n/a (exits) |

new code: `pi/adswap/guards.py` (respawn, stale-feed guard, rate limiter), `pi/adswap/selftest.py`, edits to `pi/adswap/live.py`. none of them is imported by `collect.py`; `player.py` is not edited. tests: `pi/tests/test_live_guards.py`; the three `test_live_readiness.py` tests that pinned the old behaviour (an exception ending `run()`, the camera route's first cec call) were updated.

## suggested fix order (separate PR, flips the expected failures)
1 (cover/mute), 6 (NaN), 3 (max cover time), 2 + 4 + 5 (cec route), 7, then 10-11, 13, 8-9 when there is a real feed to measure.
