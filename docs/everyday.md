# Everyday use

Pick a game and watch. When a break starts, a picture covers it and the sound goes off. Both come back with the game. Use your TV's own remote for the volume.

## The phone remote

The remote is a web page on your home network, so there's no app to install.

- **SD card image:** it's on already. After every start, the TV shows its code for two minutes. Scan it, then add the page to your home screen.
- **Your own Raspberry Pi OS:** it's off until you turn it on with `systemctl --user enable --now adswap-remote.service`. Then open `http://<your Pi's name>.local:8080` on your phone. Anyone on your Wi-Fi can use it, unless you [set a private link](../pi/systemd/README.md#optional-phone-remote).

| to | do this |
| --- | --- |
| cover an ad it missed | tap **Cover this ad** |
| get the game back when it covered by mistake | tap **Show the game** |
| change the channel | tap **Channels** |
| stop covering ads for a while | tap **Skipper**, then turn off **Cover ads** |
| fix a frozen picture | tap **Skipper**, then tap **Restart** |

## Commands

On your own Raspberry Pi OS, open a terminal. On the SD card image, connect with `ssh skipper@skipper-xxxx.local`, using the name and admin password from the setup.

| command | does |
| --- | --- |
| `skipper` | checks everything and says what to do next (same as `skipper doctor`) |
| `skipper status` | what it sees right now |
| `skipper demo` | shows a pretend break for a few seconds |
| `skipper picture ~/dog.jpg` | puts your own picture over the ads. `skipper picture default` brings the lake back |
| `skipper off`, `skipper on` | stops and starts covering ads. YouTube TV keeps playing |
| `skipper quit`, `skipper open` | closes Skipper and YouTube TV, and opens them again |
| `skipper autostart off` | only opens when you ask. `skipper autostart on` opens it with the Pi |
| `skipper count` | how many ads it has covered. `skipper count off` takes the number off the picture |
| `skipper nerd on` | a live page of what the detector thinks, at `http://<your Pi's name>.local:8080/nerd` |
| `skipper signin` | waits for the YouTube TV sign-in, then checks everything |
| `skipper restart`, `skipper stop`, `skipper start` | only the part that covers ads |
| `skipper selftest` | puts the cover up for half a second, to test it |
| `skipper logs` | the log, live. Ctrl-C stops it |
| `skipper update` | installs the newest version now |
| `skipper version` | which version you have |
| `skipper uninstall` | [takes it off again](removing.md) |

## Updates

Skipper looks for a new version every night, some time between 4 and 5 am. If the new version doesn't start, it goes back to the one you had. To go back yourself, run `skipper update --rollback && touch ~/.config/skipper/no-auto-update`. Without the second part, the next nightly check installs the same version again. When a newer version is out, turn updates back on with `rm ~/.config/skipper/no-auto-update`.

To decide when to update, run `touch ~/.config/skipper/no-auto-update`, and use `skipper update` when you want one. The details are in [updates](updates.md).

On the SD card image, updates change Skipper but not the first-time setup screens or Raspberry Pi OS itself. For new setup screens, flash the newest image.
