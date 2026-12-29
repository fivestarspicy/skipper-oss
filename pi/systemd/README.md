# systemd units

## old: `adswap-nature.service` (system unit, cec setup)
shows the nature image on hdmi 2 through mpv for the capture-card + cec route. untouched; installed with `sudo cp` into `/etc/systemd/system/` as before.

## pi as player: user units
three `systemd --user` units (the pi's chromium + overlay need the desktop session, so these are not system units). they assume the layout in [pi/README](../README.md): repo `pi/` contents at `~/adswap-box`, venv at `~/adswap-box/.venv`, model files in `~/adswap-box/model`, image at `~/adswap-box/assets/nature.jpg`, a desktop user with uid 1000.

| unit | runs |
| --- | --- |
| `adswap-chromium.service` | chromium on tv.youtube.com with devtools on :9222 (`python -m adswap.player chromium`, i.e. `player.start_chromium`). restarts on failure. 25 s after each start it parks the mouse pointer off-screen (`park_pointer.py`, labwc's virtual pointer, no root) |
| `adswap-live.service` | `adswap.live --player` (hides breaks). wants + starts after chromium |
| `adswap-queue.service` | `run_queue.sh` (collects training frames). wants + starts after chromium |

all three are `WantedBy=graphical-session.target`. live and queue `Conflicts=` each other: starting one stops the other. enable only one of them (enabling both makes systemd drop one at login, you don't get to pick which).

### install
```
mkdir -p ~/.config/systemd/user
cp ~/adswap-box/systemd/adswap-{chromium,live,queue}.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable adswap-chromium.service adswap-live.service      # or adswap-queue.service instead of live
sudo loginctl enable-linger $USER                                        # keep the user manager up when nobody is logged in on a tty/ssh
systemctl --user start adswap-live.service                               # pulls in chromium; or: start adswap-queue
```
check that the desktop really activates the target: `systemctl --user is-active graphical-session.target` must say `active` while the desktop is up. if it says `inactive` (labwc not started through a session manager), enable still succeeds but nothing auto-starts; instead add this line to `~/.config/labwc/autostart` (the units work the same when started by hand):
```
systemctl --user start adswap-live.service &
```

### everyday
```
systemctl --user status adswap-chromium adswap-live        # state
systemctl --user restart adswap-live                       # after changing the model files
systemctl --user stop adswap-live                          # overlay comes down, sound back, then it exits
systemctl --user start adswap-queue                        # switch to collecting: this stops adswap-live (Conflicts=)
systemctl --user disable --now adswap-live adswap-queue adswap-chromium
journalctl --user -u adswap-live -f                        # logs (also: -u adswap-chromium, -u adswap-queue)
journalctl --user -u adswap-live --since "1 hour ago"
```
`systemctl --user stop adswap-chromium` also stops nothing else (live just waits for devtools and reconnects); stop live first if you want the tab gone for good.

notes
- if you already have a chromium open on `~/.config/adswap-chromium` (by hand), the unit's chromium hands off to it and exits 0, so systemd will not restart it. close the hand-started one first.
- the unit environment is the same one `player.session_env()` sets (`WAYLAND_DISPLAY=wayland-0`, `XDG_RUNTIME_DIR=/run/user/1000`, `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus`); on a different user or uid, edit the three `Environment=` lines and `%h` paths.
- `run_queue.sh` still writes its per-game logs in `~/collect/`; the journal only has its own status lines.

## automatic updates: `adswap-update.timer`
`install.sh --systemd` copies `adswap-update.{service,timer}` and enables the timer (leave it off with `--no-auto-update`). once a night it installs the newest github release if there is one, verified, and rolls back if the units don't come back up. details: [docs/updates.md](../../docs/updates.md).
```
systemctl --user list-timers adswap-update.timer           # next run
journalctl --user -u adswap-update                         # what it did
touch ~/.config/skipper/no-auto-update                     # pause automatic updates
```

## hardened defaults (player mode)

`adswap-live.service` now runs with the fixes from the maintainer's own box turned on:

| flag | what it fixes |
| --- | --- |
| `--heal-s 45` | youtube tv sometimes swaps the stream for an error page overnight; without this the box sits there until someone restarts it. the healer presses play, reloads, then goes back to the last channel that was playing, backing off up to one try per 5 min. devtools gone for minutes = exit 4, systemd restarts it |
| `--os-mute` | mutes the pi's audio output (pipewire, `wpctl`) while covered. youtube tv gives each new ad an unmuted video, so the tab mute alone leaked 1-3 s blips of ad sound |
| `--pin-output 1920x1080@60` | the tv re-sending its EDID can flip the pi to 4k mid-game: frames drop, youtube tv lowers the quality and the cover fills a quarter of the screen. every 5 s this puts the output back (needs `wlr-randr`), refits chromium and rebuilds the cover. use your tv's mode if it is not 1080p60 |
| `--max-cover-s 540` | the cover never stays up more than 9 min in one go |
| `--state-dir`, `--log-file` | `~/.local/state/adswap/status.json` (health, about once a second) and a size-capped log that survives a reboot |

frames are captured at full size and scaled in python (chromium's own rescale made the tv flicker), and live.py never attaches to the phone remote's hidden guide tab.

## optional: nerd mode

a live debug page, served by the phone remote at `http://<pi>:8080/nerd`: what the detector thinks of each frame and what it believes after the filter, when and why the cover moved, milliseconds per frame, and the pi's cpu, memory, heat and power. off by default. turn it on with `skipper nerd on` or in the remote's settings, and off the same way. it only reads, it uses the remote's own checks (home network, `--token`), and it keeps 15 minutes in memory. it never shows what's on tv, so the "Export JSON" file can go in a bug report. code: `adswap/nerd.py`.

## optional: phone remote

`adswap-remote.service` serves a remote control page on `http://<pi>:8080/` on the home network (channels, play/pause, skipper on/off, "that's not an ad"). copy it with the others and `systemctl --user enable --now adswap-remote.service` if you want it. only devices on the home network (private / loopback addresses) can use it; on a shared network add `--token SOME-LONG-RANDOM-STRING` to its `ExecStart` and open `http://<pi>:8080/?token=...` once on each phone. the channel list starts with national sports channels: add your local stations with `--favorites "ESPN,FS1,<your local CBS>,..."` (names as the youtube tv guide spells them).

"get help" in its settings shows a short report about the box (version, pi model, services, errors of the last day) and opens github's bug form with it filled in. `python -m adswap.helpreport` prints the same. the pi sends nothing itself. code: `adswap/helpreport.py`.
