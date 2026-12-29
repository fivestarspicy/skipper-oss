# When something goes wrong

**First, unplug the Pi, wait a few seconds and plug it back in.** With the SD card image, that also brings back the remote's code and, if the Wi-Fi changed, the Wi-Fi setup.

If you can get to a terminal, run `skipper`. It checks everything and prints a `fix:` line for what's wrong.

## Setting up

| you see | try |
| --- | --- |
| Nothing on the TV | Use the HDMI port next to the Pi's power socket, turn the TV on first, and choose the right input. The first start can take a couple of minutes |
| It keeps restarting | Check the power supply. A Pi 5 needs the 27 W one |
| Your phone won't join `Skipper-xxxx` | Type the network name and password shown on the TV. If your phone says there's no internet, stay connected anyway: that network is only for setup |
| Google won't let you sign in from the phone | Plug a USB keyboard and mouse into the Pi and sign in on the TV |
| A small box on the TV that your phone can't tap | Plug in a USB mouse and answer it there |
| "YouTube TV shows its welcome page" | That Google account probably has no YouTube TV subscription. Sign in with the one that does |
| The installer stops with FAIL | Do what its `fix:` line says, then run it again. Running it again is safe |

## Watching

| you see | try |
| --- | --- |
| It covered the game | Tap **Show the game** on the remote. It happens now and then. Without the remote, `skipper off` uncovers it. It also never covers for more than 9 minutes at a time |
| It missed an ad | Tap **Cover this ad**. Some breaks look like the game, for example highlights of other games on NBA TV |
| An ad shows for a few seconds in the middle of a break | That's normal in about 1 break in 3. It [uncovers early](how-it-works.md#how-often-its-wrong) so you don't miss the start of play |
| It covers nothing | Check that **Cover ads** is on in the remote, or run `skipper on`. Then run `skipper demo` to see if the cover works at all |
| The picture froze | Wait a minute, because it tries to fix that by itself. Then tap **Restart** in the remote's **Skipper** sheet |
| Dropped frames, or a blurry picture | Check the power supply and cooling first. `skipper nerd on` shows heat and power problems |
| No sound at all | `skipper restart` turns the sound back on. Then check the TV's own volume and input |

## It suddenly stopped covering ads

YouTube TV can change its website at any time, and that can stop Skipper from seeing the picture. **Skipper doesn't warn you when that happens.** If it misses every break for a whole game:

1. Check that **Cover ads** is on in the remote, or run `skipper on`.
2. Restart the Pi.
3. Run `skipper update`, in case there's already a fix.
4. If it started right after an update, run `skipper update --rollback && touch ~/.config/skipper/no-auto-update`. That goes back and stays there. When a newer version is out, run `rm ~/.config/skipper/no-auto-update` to get updates again.
5. Still nothing? [Open an issue](https://github.com/fivestarspicy/skipper-oss/issues) and say when it last worked. If YouTube TV changed, you won't be the only one.

## The phone remote

| you see | try |
| --- | --- |
| It can't find the TV box | Your phone must be on the same Wi-Fi as the Pi, not on mobile data or a guest network |
| You lost the link | With the SD card image, unplug the Pi and plug it back in. The code is on the TV for two minutes |
| You never had a link | On your own Raspberry Pi OS the remote is off until you [turn it on](everyday.md#the-phone-remote) |
| No channels | Sign in to YouTube TV first. The first list can take a few minutes. Then tap **Update** next to the channel list |
| You need the admin password (SD card image) | In the remote's **Skipper** sheet, use **Show on TV** next to the admin password. Everyone in the room can see it |

More on the SD card image's own screens: [Stuck?](sd-image.md#for-the-person-setting-up-a-box)

## Ask for help

[Open an issue](https://github.com/fivestarspicy/skipper-oss/issues) and say which Pi you have, how you installed Skipper, and what the TV showed. If you can, add what `skipper doctor` prints. Please don't post the log files, because they contain the YouTube TV addresses of what you watched. If you found a security hole, [report it privately](../SECURITY.md#found-a-problem) instead.
