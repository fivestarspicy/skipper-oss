# Setting up Skipper: instructions for coding agents

You are a coding agent (Claude Code, Codex, or similar) on someone's Raspberry Pi, asked to set up Skipper. Skipper covers TV commercials during live sports: the Pi plays YouTube TV in Chromium and puts a calm picture over the breaks.

**Your goal is that the only thing the person does is sign in to YouTube TV on the TV.** Do everything else yourself, check it with the tools below, and tell them in plain words what is happening. Don't hand them a list of commands.

## Ground rules

- **Stay in these folders:** `~/skipper-src`, `~/adswap-box`, `~/.config/skipper`, `~/.config/systemd/user`, `~/.config/labwc/autostart`, `~/.local/bin/skipper`, `~/.local/share/applications/skipper.desktop`, `~/.local/state/adswap`. The installer's own `sudo apt-get` is expected. Ask before anything else that needs `sudo`, such as `raspi-config`, a reboot, or editing `/etc`. Say why when you ask.
- **Never handle the person's passwords.** Don't type, ask for, or automate their Google or YouTube TV sign-in, not even through DevTools. They sign in on the TV with the Pi's keyboard and mouse.
- **Never put a token or key on a command line.** `--github-token` and `--remote-access` ask for it themselves, or read it from a file.
- **Leave the optional features off unless the person asks:** `--harden`, `--heartbeat`, `--remote-access`, `--cec` and the phone remote (`adswap-remote.service`, which opens port 8080 on the home network). You can mention them once at the end.
- **Don't flash the cover over a game someone is watching.** Run `skipper selftest`, which shows the cover for half a second, only during setup or with their OK.

## The install, step by step

### 1. Look at the Pi (read-only)

```
curl -fsSL https://raw.githubusercontent.com/fivestarspicy/skipper-oss/main/get.sh | bash -s -- --check
```

This downloads Skipper to `~/skipper-src` and runs the preflight, which changes nothing else on the machine. It prints one row per check (PASS, WARN or FAIL), and every WARN or FAIL comes with a `fix:` line. It exits with code 0 if nothing failed and 3 if something did. If Skipper is already downloaded, `cd ~/skipper-src && ./install.sh --box --check` does the same.

Tell the person the Pi model, the RAM and the OS in one line. Then deal with each FAIL, using the table in [When something fails](#when-something-fails). WARNs don't stop the install. Mention a WARN only if it changes something for them, such as "no auto-login: Skipper won't come back by itself after a power cut".

### 2. Install

```
cd ~/skipper-src && ./install.sh --box --yes
```

**Nothing on the Pi is wiped or reinstalled.** Before you run it, tell the person in a line or two what it adds (one program in their home folder, plus the system packages the installer names) and that `skipper uninstall` takes it off. [SECURITY.md](SECURITY.md) has the full list if they ask whether it's safe. If the Pi also does other things on its screen (the preflight's `also on this pi` row names Kodi and the like), ask whether Skipper should open by itself at startup, and add `--no-autostart` if not.

`--yes` skips the installer's own "Go ahead?" question, because you just asked it. `--box` is `--player --systemd --enable`. It installs the apt packages, the Python environment and the models, turns on nightly automatic updates, enables and starts Chromium and Skipper, and adds `skipper` to the PATH. At the end it runs `skipper doctor`.

- **It usually takes a few minutes.** Tell the person before you start. If your tool calls time out after a few minutes, run it in the background (for example `nohup ./install.sh --box --yes > /tmp/skipper-install.out 2>&1 &`) and check the output file now and then.
- **Every run is logged** to `~/.local/state/adswap/install.log`, so you can read back an error even after your output got cut off.
- **It's safe to run again.** A re-run picks up where a failed one stopped. It keeps the venv, the cover picture and the YouTube TV login.
- Ask once, while it runs: "Do you want your own picture over the ads instead of the default lake? Any JPG or PNG works." If they say yes: `skipper picture <file>`.

### 3. Run the doctor

```
skipper doctor --json        # or ~/adswap-box/skipper doctor --json if ~/.local/bin isn't on PATH yet
```

The doctor checks the installed files, the Python packages, that the models score a frame, the system tools, the desktop session and screen, that the services are enabled and running, that they'll come back after a reboot, automatic updates, Chromium's DevTools port, the YouTube TV sign-in, playback, and Skipper's own status. It never reads cookie values, and nothing leaves the Pi. Each row has a `result`: `PASS`, `WARN`, `WAIT` (waiting on the person) or `FAIL`, plus a `fix`. The JSON also has `exit` and `next`, which is one sentence saying what to do next.

| exit | means | you |
| --- | --- | --- |
| 0 | everything works | go to step 5 |
| 2 | only WAITs are left: YouTube TV isn't signed in yet | go to step 4 |
| 1 | something FAILed | fix the first FAIL using its `fix` and the table below, then run the doctor again |

### 4. Hand over to the person: the one thing only they can do

Say something like this, in your own words:

> Skipper is installed and YouTube TV is open on your TV. Please sign in there with the Pi's keyboard and mouse, using the Google account that has YouTube TV. You only need to do this once. I'll notice when you're done.

Then wait for them:

```
skipper signin --json        # polls every 5 s for up to 9 minutes, then runs the full doctor
```

If it times out and the result is still `WAIT`, ask them how it's going and run it again. Things they might run into:
- **A "where are you watching" or location check, or a home-area prompt:** that's normal YouTube TV. Tell them to follow it on the TV.
- **"Signed in to Google, but YouTube TV shows its welcome page":** this account probably doesn't have YouTube TV. Tell them that.
- **They can't see the window or there's no keyboard on the Pi:** a USB keyboard and mouse are the easiest fix. If they don't have one, they can sign in through Chromium's remote debugging from a laptop: `ssh -L 9222:localhost:9222 <user>@<pi>`, then open `chrome://inspect` on the laptop. Offer this only if it's needed, and they still type the password themselves.

### 5. Check it end to end, then report

Once the doctor exits 0, run the cover check once. It stops Skipper for about 10 seconds and shows the cover for half a second:

```
skipper selftest
skipper doctor
```

Then report back in a few short lines:
- **What works:** for example "Skipper 0.1.0 is running on your Pi 5. It starts by itself after a reboot and updates itself at night."
- **What to do now:** pick a game on the TV, and the breaks get covered.
- **Anything you couldn't fix**, with the doctor's `fix` line.
- **Three everyday commands:** `skipper quit` / `skipper open` to get the screen back and open it again, and `skipper uninstall` if they change their mind. `skipper help` lists the rest.
- **Optional extras**, mentioned once: the phone remote, a health ping if a friend looks after the box, and `--harden`. See [docs/friends-boxes.md](docs/friends-boxes.md) and [pi/systemd/README.md](pi/systemd/README.md).

## When something fails

Start with the `fix:` line the preflight or doctor printed. It is the most specific advice. This table covers the common cases and what to do when the fix line isn't enough.

| symptom | cause | do |
| --- | --- | --- |
| preflight `64-bit os` FAIL | 32-bit Raspberry Pi OS (often a 64-bit kernel on a 32-bit userland) | Can't be fixed in place. Don't suggest wiping a Pi that does other things: offer the SD card image on a **spare** card ([docs/sd-image.md](docs/sd-image.md)), and swap cards to watch |
| preflight `raspberry pi` or `memory` FAIL | Pi 3 or older, or under 4 GB of RAM | Not supported for the box. Tell them they need a Pi 5 (or at least a Pi 4 with 4 GB) |
| preflight `os` FAIL | Older OS (bullseye) | Same: a spare card. Don't try a dist-upgrade |
| preflight `sudo` FAIL | sudo wants a password and your shell has no terminal | Ask the person to run `sudo -v` in their own terminal on the Pi (it works for about 5 minutes), then retry right away. Or they can run `./install.sh --box` themselves |
| preflight `network` FAIL | No internet, or DNS or a proxy problem | Check `ping -c1 pypi.org`. Fix Wi-Fi or DNS, or ask the person |
| preflight `desktop session` FAIL | The Pi boots to a console, uses X11, or the desktop belongs to another user | No desktop at all (Pi OS Lite, a Pi-hole or Home Assistant server): offer a spare card. Otherwise this changes how the Pi starts, so ask first, then run `sudo raspi-config nonint do_boot_behaviour B4` (desktop with auto-login), `sudo raspi-config nonint do_wayland W3` (labwc) and `sudo reboot`. After the reboot, continue from step 1. If another user owns the desktop, install as that user |
| `desktop auto-login` WARN | The desktop waits for a login after a reboot | Offer to run `sudo raspi-config nonint do_boot_behaviour B4`. Without it, Skipper only starts after someone logs in |
| `screen` WARN | The TV is off or on the wrong HDMI port | Ask them to plug into HDMI 0 (next to the power socket on a Pi 5) and turn the TV on |
| install stops at `apt` | Package lists are out of date, or another apt is running | `sudo apt-get update`, wait for any unattended upgrade to finish (`pgrep -a apt`), then re-run |
| doctor `python packages` FAIL on gi/GtkLayerShell | The venv was made without system packages, or the apt package is missing | Re-run `./install.sh --box`. It recreates the venv when needed |
| doctor `services` FAIL: not running | Skipper or Chromium crashed at start | `journalctl --user -u adswap-live -n 50` and `journalctl --user -u adswap-chromium -n 50`. Fix what they say, then `skipper restart` |
| doctor `after a reboot` FAIL | labwc doesn't start `graphical-session.target` and there's no autostart line | `echo 'systemctl --user start adswap-live.service &' >> ~/.config/labwc/autostart` (`--box` does this) |
| doctor `chromium` FAIL | Chromium isn't running, or a Chromium started by hand holds the profile | Close any Chromium you started by hand, then `systemctl --user restart adswap-chromium`. Over SSH, the `skipper` command sets the session variables for you |
| `systemctl --user` says "Failed to connect to bus" | Your SSH shell doesn't have the desktop user's session variables | `export XDG_RUNTIME_DIR=/run/user/$(id -u) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u)/bus`. Make sure you're the user that's logged in on the desktop |
| doctor `skipper` FAIL | live.py isn't writing its status | `journalctl --user -u adswap-live -n 50`. Exit code 3 means the overlay keeps dying (check the desktop session). Exit code 4 means DevTools has been gone for minutes (check Chromium) |
| The TV shows the picture in a quarter of the screen, or at 4K | The TV switched the Pi to 4K | Already handled by `--pin-output 1920x1080@60` in the unit. For a TV that isn't 1080p60, change that flag in `~/.config/systemd/user/adswap-live.service`, then `systemctl --user daemon-reload && skipper restart`. Updates keep that change |
| doctor `on the tv` FAIL, or the TV shows the desktop while Skipper runs | Chromium's window got minimized, usually by a stray mouse click | Skipper brings it back within seconds, and restarts Chromium if that keeps failing. If it's still gone after a minute: `systemctl --user restart adswap-chromium`. The sign-in stays |
| You're still stuck | | Collect `skipper doctor --json`, `journalctl --user -u adswap-live -n 100` and `~/.local/state/adswap/install.log`, then offer to open an issue on fivestarspicy/skipper-oss with them. Leave out anything personal |

Never "fix" a failure by turning off a safety feature, such as the cover time cap, the self-healer or the mute.

## If you had to work around something

If the docs were wrong, a check gave bad advice, or you got a setup working that isn't covered here (a different Pi, OS or TV), offer to open a pull request against `fivestarspicy/skipper-oss` that fixes the docs or the check. That way the next person doesn't hit the same problem. Keep it small, and say what hardware you tested on. Show the person the terms in [CONTRIBUTING.md](CONTRIBUTING.md) first, and tick the box in the pull request only if they agree.

## Reference

- `./install.sh --help` lists all installer flags. [docs/updates.md](docs/updates.md) covers updates and rollback. [pi/systemd/README.md](pi/systemd/README.md) covers the services and the hardened flags. [pi/README.md](pi/README.md) covers the runtime.
- The tests run without hardware: `cd ~/skipper-src && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest && cd pi && ../.venv/bin/python -m pytest -q tests`.
- Internal names: the Python package is `adswap`, the install folder is `~/adswap-box`, and the services are `adswap-*.service`.
