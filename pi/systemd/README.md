# systemd units

## old: `adswap-nature.service` (system unit, cec setup)
shows the nature image on hdmi 2 through mpv for the capture-card + cec route. untouched; installed with `sudo cp` into `/etc/systemd/system/` as before.

## pi as player: user units
three `systemd --user` units (the pi's chromium + overlay need the desktop session, so these are not system units). they assume the layout in [pi/README](../README.md): repo `pi/` contents at `~/adswap-box`, venv at `~/adswap-box/.venv`, model files in `~/adswap-box/model`, image at `~/adswap-box/assets/nature.jpg`, a desktop user with uid 1000.

| unit | runs |
| --- | --- |
| `adswap-chromium.service` | chromium on tv.youtube.com with devtools on :9222 (`python -m adswap.player chromium`, i.e. `player.start_chromium`). restarts on failure |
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
