# Make it your own

## No code

- **Your own picture:** `skipper picture ~/dog.jpg`. Any size works. It stays through updates.
- **No ad count on the picture:** `skipper count off`.

## Your own words on the cover

Skipper can show up to three lines from a text file on the cover, for example a score or a reminder. Any script can write that file. The lines disappear when the file is more than 3 minutes old, so your script has to keep writing it.

This is an optional extra that gets less testing than the rest. It uses `--fancy-cover`, which also fades the cover in and out:

```
mkdir -p ~/.config/systemd/user/adswap-live.service.d
{ echo "[Service]"
  echo "ExecStart="
  echo "$(grep ^ExecStart= ~/.config/systemd/user/adswap-live.service) --fancy-cover --cover-ticker %h/skipper-lines.txt"
} > ~/.config/systemd/user/adswap-live.service.d/mine.conf
systemctl --user daemon-reload && skipper restart

echo "Trash goes out tonight" > ~/skipper-lines.txt
```

To see it right away, tap **Cover this ad** on the phone remote.

Don't edit `adswap-live.service` itself, because every update replaces it. Your `mine.conf` stays, but it holds a copy of Skipper's start line. After an update, run the block again to pick up new settings. To undo it, delete `mine.conf` and run the `systemctl` line.

## With a coding agent

You can start Claude Code or another agent on the Pi, or in a clone of this repository on your computer. Say what you want to see on the TV, look at it, and say what to change. This is a good start:

> Read AGENTS.md, CONTRIBUTING.md and docs/make-it-yours.md in this repository. I want to change Skipper so that [what you want to see]. Work in a git clone, not in ~/adswap-box. Show me a picture of the result before you put it on the TV, don't restart Skipper while a game is on, and run the tests before you say it's done.

Useful places to start:

| to change | look at |
| --- | --- |
| what the cover looks like | `pi/adswap/cover.py`, `pi/adswap/coverfx.py` |
| the phone remote | `pi/adswap/remote.html`, `pi/adswap/remote.py` |
| when it covers | `pi/adswap/live.py`, `pi/adswap/detector.py`. Try it on a recording with `tools/replay_live.py` first |
| something outside Skipper that reacts to breaks, such as lights | read `~/.local/state/adswap/status.json`. It's written about once a second, and `covered` says if the cover is up. `pi/adswap/control.py` explains the rest |

Three things to keep:

- **What's on the TV stays on the Pi.** Don't send frames or titles anywhere.
- **The limits stay on,** such as the longest cover and the restart after a frozen stream.
- **Turn off automatic updates** if you changed the code, or the next one will replace it: `touch ~/.config/skipper/no-auto-update`.

Made something other people would like? [Send a pull request](../CONTRIBUTING.md). If you share your version, the [license](../LICENSE) says you share its source too.
