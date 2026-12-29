# Skipper

<p align="center">
  <img src="docs/assets/living-room.webp" alt="A real TV in a living room. A football game is on, a commercial starts, and about 2.5 seconds later a crackling fire covers it." width="640">
</p>

**Skipper is a Raspberry Pi that covers the commercials when you watch live sports.** The picture gets covered, the sound goes off, and both come back with the game.

<sub>That's my living room. The fire and the fantasy scores are extras I'm still working on. Yours comes with a mountain lake, or use your own picture.</sub>

## Get it

You need a Raspberry Pi 5, a TV and a YouTube TV subscription, plus a computer with a microSD card reader or a USB keyboard and mouse for the Pi, depending on which way you go.

- **No terminal:** put the [SD card image](https://github.com/fivestarspicy/skipper-oss/releases/latest/download/skipper-rpi.img.xz) on a spare microSD card with [Raspberry Pi Imager](https://www.raspberrypi.com/software/) ("Use custom", at the bottom of the OS list; no need to unzip it). Put the card in the Pi and follow the TV.
- **On the Raspberry Pi OS you already have:**

  ```
  curl -fsSL https://raw.githubusercontent.com/fivestarspicy/skipper-oss/main/get.sh | bash
  ```

It's free and open source. The details are under [Install](#install), and if you get stuck, [open an issue](https://github.com/fivestarspicy/skipper-oss/issues). There's more at [skipper.ad](https://skipper.ad).

## What you get

- **It works by itself.** Pick a game and watch. It covers every kind of ad, gambling ones included.
- **A phone remote.** Cover an ad it missed, get the game back early, or change the channel. It's a web page on your own Wi-Fi, so there's no app. It's already on with the SD card. On your own Pi, turn it on with `systemctl --user enable --now adswap-remote`, then open `http://<your pi's name>.local:8080` on your phone.
- **Nerd mode.** A live page of what the detector thinks of each frame, when and why the cover moved, and how hot the Pi is getting. Turn it on with `skipper nerd on`.
- **Privacy.** What's on your TV never leaves the Pi.

<p align="center">
  <img src="site/img/remote.webp" alt="The phone remote: one tap covers an ad, and the channel list slides up." width="240">
</p>

## How it works

<p align="center">
  <img src="docs/assets/skipper.webp" alt="A drawn TV showing a 16-bit football game. A betting ad cuts in, a picture of a mountain lake slides up over it, then the game comes back." width="640">
</p>

Once a second, a small image model (MobileNetV3-Small, ONNX) looks at the picture. A tiny classifier calls it GAME, STUDIO or AD, and a duration-aware filter smooths those calls over time, so one odd frame doesn't flip the screen. All of it runs on the Pi.

It's a working prototype, not a finished product. The detector is well tested on recordings, and the maintainer's Pi 5 has used it for live games every weekend since November 2026.

## How well it works

In tests on recordings of 44 live games (NFL, college football, NBA, WNBA, MLB and NHL), using versions of the detector that hadn't seen the game being scored:

- it hid about **92% of ad time** and covered about **1.5% of the game** by mistake, counting every second;
- the typical break was covered **1 second** after it started;
- basketball is the weakest sport, and NBA TV is the hardest network (it fills breaks with highlights of other games);
- an older model, in its first real-time run on a Pi 5 (3.2 h game replay): 95.5% of ad seconds covered, 2.1% of game covered, the same as the offline replay of the same frames.

Built and tested on live games. Studio shows, like pregame and highlights, will get more wrong covers.

**Fixed:** in player mode, YouTube TV gives each new ad an unmuted video element, which used to leak 1-3 s of ad sound. The systemd unit now also mutes the Pi's audio output while covered (`--os-mute`). It also heals a stream that died overnight, pins the TV output to 1080p, and caps a cover at 9 minutes: see [pi/systemd/README.md](pi/systemd/README.md).

## Two ways to run it

1. **Pi as the player (recommended).** The Pi plays YouTube TV in Chromium, reads the video frames over Chromium's local DevTools port, and puts a full-screen overlay plus a tab mute over the breaks. No capture card needed.
2. **Capture card + HDMI-CEC.** A capture card feeds a copy of your streaming stick's output to the Pi; during breaks the Pi switches the TV's input to its own HDMI output (a still image) over CEC. This route works in principle, but cheap USB capture cards were unreliable in testing and it is not live-ready.

## Hardware

- Raspberry Pi 5 (4 GB+) recommended; a Pi 4 with 4 GB is the untested minimum. A Pi 3 is not supported: with 1 GB of RAM it cannot run Chromium, YouTube TV and the detector together (the Pi 5 already drops a frame per screen grab)
- 64-bit Raspberry Pi OS / Debian 13, desktop session (Wayland/labwc, PipeWire) for player mode
- A TV on HDMI; for the CEC route, a CEC-capable TV and a working HDMI capture card

## Install

**You don't have to wipe your Pi.** Skipper is one program that installs next to whatever is already on it.

| your Pi today | do this |
| --- | --- |
| Raspberry Pi OS (64-bit) with the desktop | [Add Skipper to it](#add-it-to-your-pi). One command, nothing is erased |
| Pi-hole, Home Assistant OS, Kodi/LibreELEC, Pi OS Lite, or 32-bit | [Use a spare microSD card](#on-an-sd-card-of-its-own) and swap cards to watch. Your setup stays on its own card or SSD |
| New, or yours to wipe | [Use the SD card image](#on-an-sd-card-of-its-own). No terminal needed |

Wondering if it's safe to run? [SECURITY.md](SECURITY.md) lists everything it adds, what leaves your Pi, and how to check before you run anything.

### Add it to your Pi

As your normal desktop user, in a terminal:

```
curl -fsSL https://raw.githubusercontent.com/fivestarspicy/skipper-oss/main/get.sh | bash
```

1. **It looks first.** Pi model, memory, OS, desktop, screen, disk and network. If something won't work, it stops and tells you how to fix it. To run only this part: `... | bash -s -- --check`.
2. **It says what it will add, and asks.** It also asks if Skipper should open by itself when the Pi starts. Say no if the Pi does other things on that screen.
3. **It installs**, usually in a few minutes. sudo is only used to add system packages you don't have.
4. **You sign in to YouTube TV** on the TV, once, with the Pi's keyboard and mouse. It notices, then shows you what a commercial break looks like from now on.

| | |
| --- | --- |
| `skipper demo` | see a commercial break, any time |
| `skipper picture ~/dog.jpg` | your own picture over the ads |
| `skipper quit` / `skipper open` | get the screen back, and open it again (also in the menu) |
| `skipper autostart off` | only open it when you want it |
| `skipper` | is everything OK? |
| `skipper uninstall` | take it off again |

### On an SD card of its own

Flash `skipper-rpi.img.xz` from the [latest release](https://github.com/fivestarspicy/skipper-oss/releases/latest) to a microSD card with Raspberry Pi Imager ("Use custom", at the bottom of the OS list; if it offers customisation, skip it), plug the Pi into the TV, and follow the screen: a QR code puts it on your Wi-Fi, a second one makes your phone the TV's keyboard for the YouTube TV sign-in. Details: [docs/sd-image.md](docs/sd-image.md).

Flashing erases that card and nothing else. If your Pi starts from an SSD, you can leave it plugged in: a Pi 5 tries the card first unless you changed its boot order. Take the card out to go back.

### Other ways

**With a coding agent:** start Claude Code (or another agent) on the Pi and give it the prompt from the website. It follows [AGENTS.md](AGENTS.md): preflight, install, doctor, then it tells you when it's your turn to sign in. It never asks for your password.

**By hand:** `git clone https://github.com/fivestarspicy/skipper-oss ~/skipper-src && cd ~/skipper-src && ./install.sh --box`. `./install.sh --help` lists the separate flags (`--player`, `--systemd`, `--enable`, `--check`, ...). Leave them all out for a detector-only install.

**Updates:** with `--box` (or `--systemd`) the box **updates itself**. Every night around 4 am it installs the newest release if there is one, checks the download's SHA-256, and goes back to the version it had if the new one doesn't start. Add `--no-auto-update` to leave this off. How it works, how to ship a release (`./release.sh`) and how to stop or roll back an update: [docs/updates.md](docs/updates.md).

[pi/README.md](pi/README.md) covers running it by hand, including a dry run on a recording. [pi/systemd/README.md](pi/systemd/README.md) covers the services. If you look after a friend's box (a health ping that never says what's on, optional remote access, `--harden`), see [docs/friends-boxes.md](docs/friends-boxes.md).

### The ad count

The cover shows one small line in the corner: "14 ads skipped tonight · 312 in total". Skipper times how long ads were hidden and counts 30 seconds as one ad, so the numbers are estimates. They're kept in a file on the Pi and never sent anywhere.

- `skipper count` shows today and the total, in ads and minutes.
- `skipper count off` hides the line, `skipper count on` brings it back.

## Model files

The trained detector ships in `pi/model/` (trained on 49 games' worth of per-second labels; no video or frames are included):

- `model.npz` (15 KB): the default detector, a GAME/STUDIO/AD head plus a duration-aware filter.
- `model_ctx.npz` (73 KB): the "game-centroid" variant, slightly better at equal game hidden and the one used in the real-time test. Run it with `--ctx --detector model/model_ctx.npz`.
- `model_fast.npz` (about 120 KB): the one the installed box runs. The game-centroid detector plus two small steps, so it covers breaks sooner and gives the game back sooner. See [pi/README.md](pi/README.md#fast-detector-what-the-box-runs).
- `mobilenet_v3_small.onnx` (3.7 MB): the ImageNet MobileNetV3-Small feature extractor (torchvision weights, BSD-3) with the normalization built in. Both detectors need it. `tools/export_onnx.py` makes it from torchvision's published weights and checks that the ONNX and torch outputs agree, if you'd rather build your own. The one here is the file GitHub's workflow built for the v0.2.0 SD card image.

`install.sh` copies them to `~/adswap-box/model/`. `pi/adswap/detector.py` documents what's inside the `.npz` files.

## Repo layout

- `SECURITY.md`: what it adds, what leaves the Pi, how to check; `requirements.lock`: the exact Python packages the Pi installs (`tools/lock_requirements.sh`)
- `get.sh`: the one-command install; `AGENTS.md`: the install playbook for coding agents
- `image/`: the SD card image builder and its first-boot setup (Wi-Fi hotspot, phone sign-in helper)
- `pi/adswap/`: the runtime (`live.py` main loop, `preflight.py` / `doctor.py` install checks, `detector.py`, `state.py` state machine, `player.py` Chromium/DevTools, `cover.py` overlay, `cec.py`, `guards.py` fail-safes, `collect.py` frame collector)
- `pi/tests/`: unit tests (synthetic inputs; no hardware needed)
- `pi/systemd/`: service units for unattended use
- `tools/export_onnx.py`: makes `mobilenet_v3_small.onnx`
- `tools/replay_live.py`: run the exact live decision path over saved frames to judge a change before it goes near the TV
- `tools/pi_bench.py`: CPU / temperature / memory benchmark on the Pi
- `docs/`: live-readiness review and benchmark notes

## Tests

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
cd pi && ../.venv/bin/python -m pytest -q tests
```

## Legal and terms of service

This project only mutes and covers a stream you are already watching. It never decrypts anything, and by default it does not record, copy or skip ahead. Two options change that, and both are off unless you turn them on: `--record` saves the frames the detector looked at, and `--skip-maps` jumps past breaks in a DVR recording. Automating a streaming service's web player may still go against that service's terms of service, so check before you use it, and get legal advice before selling anything built on it. Provided as-is, without warranty (see LICENSE).

## Names

Skipper started life as "adswap", and the code still uses that name internally: the Python package is `adswap`, the install folder is `~/adswap-box`, and the services are `adswap-*.service`.

## License

Copyright (c) 2026 [fivestarspicy](https://github.com/fivestarspicy). Skipper is open source under the [GNU Affero General Public License, version 3](LICENSE) (AGPL-3.0-only).

You can use it, change it and share it, for anything, including at work. If you pass on a copy, or let other people use your changed version over a network, you have to give them the source code under the same license. If that doesn't work for what you're building, open an issue to ask about a separate license.

Versions up to v0.2.0 came out under PolyForm Noncommercial 1.0.0.

The feature extractor, the default photo and the fonts are other people's work, under their own terms: see [THIRD_PARTY.md](THIRD_PARTY.md).

Want to help? See [CONTRIBUTING.md](CONTRIBUTING.md).

## Website

`site/` is the launch page (plain HTML/CSS/JS, no build step). See [site/README.md](site/README.md) to run it locally or deploy it to Cloudflare Pages.
