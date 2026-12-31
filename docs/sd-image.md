# the sd card image

the easiest way to get a skipper box: no terminal, no keyboard, no ssh. you need a raspberry pi 5 (a 4 GB pi 4 might
work), a 16 GB or bigger microsd card, a tv with hdmi, a phone, and a youtube tv account.

## for the person setting up a box

1. **download** `skipper-rpi.img.xz` from the [latest release](https://github.com/fivestarspicy/skipper-oss/releases/latest)
   (about 1.5 GB). optional: check it against `skipper-rpi.img.xz.sha256` next to it.
2. **flash it** with [raspberry pi imager](https://www.raspberrypi.com/software/): choose device → your pi, choose os →
   **use custom** → the file you downloaded, choose storage → the card. when it asks about os customisation,
   say **no**: skipper sets up the wi-fi, the user and the password itself. (balenaetcher works too.)
3. **plug it in**: card in the pi, pi into the tv (the hdmi port next to the power on a pi 5), then power. the first
   start takes a minute or two (it grows the card's filesystem and restarts once).
4. **follow the tv and your phone.** four steps, and both screens say which one you're on:
   1. *wi-fi.* scan the code on the tv with your phone's camera. the phone joins `Skipper-xxxx`, the box's own temporary
      wi-fi, and a setup page opens. pick your home wi-fi and type its password. wrong password? the tv says so, and you
      can try again. (a network cable instead of wi-fi skips this step.)
   2. *sign in.* with your phone back on your home wi-fi, scan the second code. google's page is on the tv, and your
      phone is the mouse: drag to move the pointer, tap to click. click in a box and your phone's keyboard comes up, and
      what you type shows on the tv as you go, encrypted on its way to the pi. rather not type a password on the phone?
      "pick letters on the tv" puts a keyboard there. if your google account has a passkey, "try another way" on the tv may let you use that, and then
      nobody types a password at all (the pi's bluetooth has to be on). a usb keyboard and mouse work too.
   3. *remote.* your phone is the remote. add it to your home screen, so it's one tap away.
   4. *pick a game.* the remote lists sports that are on now, or the sports channels when it doesn't spot a game. the
      first list can take a few minutes, and "refresh" reads it again.

that's it: skipper starts with the pi, covers the breaks, and installs new versions overnight (rolling back by
itself if one doesn't start). see [updates.md](updates.md).

**the admin password** (`xxxx-xxxx-xxxx`) is made by the box on its first start and is shown on the tv during
setup and on your phone at the end. you don't need it to watch. it's the password for user `skipper` over ssh
(`ssh skipper@skipper-xxxx.local`) and for `sudo`. lost it? the remote can put it on the tv again, see below. (if you changed it with `passwd`, the tv
still shows the first one.)

**stuck? unplug the pi and plug it back in.** that one move, or the remote, is the way back from all of these, with no keyboard:

| what happened | what the tv does |
| --- | --- |
| lost the remote's link, or a new phone | after every start, a card in the corner shows the remote's qr code and address (`skipper-xxxx.local:8080`) for two minutes |
| new router, new wi-fi password, moved house | after 3 minutes without a network, the wi-fi step from setup comes back. the saved wi-fi is still tried every 5 minutes, so a router that was only slow fixes itself |
| lost the admin password | at the bottom of the remote, tap "show admin password on the tv" twice: it's on the tv for a minute, never on the phone (the remote isn't encrypted) |
| youtube tv is signed out | no restart needed: after a minute the card shows the sign-in code, and your phone is the tv's keyboard again |

two boxes in one house: each has its own name (`skipper-xxxx`), on its card and at the bottom of its remote. a saved link
moves from the box's number to its name when your phone can reach it that way, so it survives the router handing out new
numbers. cards flashed with v0.2.0 or older don't have any of this: updates don't touch the setup part, so flash the new
image to get it.

**start over:** flash the card again. or, to redo only the wi-fi and sign-in steps: `sudo rm /var/lib/skipper/setup.done
/var/lib/skipper/phase && sudo reboot`.

## what's on the image

the official raspberry pi os (64-bit, with desktop) at build time, plus:

- user `skipper` (uid 1000) that logs in to the desktop by itself. no password until the first boot makes one.
  raspberry pi os's own first-boot wizard (piwiz) is removed: it needs a keyboard. cloud-init is off
  (`/etc/cloud/cloud-init.disabled`): on raspberry pi os it would make a passwordless-sudo user `pi` again and reset
  the hostname on every boot. that's also why imager's os customisation (which is cloud-init) has no effect here.
- skipper, installed by its own `./install.sh --player --systemd` from the release tarball (so `~/adswap-box/VERSION`
  is the release tag and the updater knows what it has), the
  `--harden` settings (persistent capped journal, hardware watchdog, units start without a login), nightly updates on.
- `/usr/local/lib/skipper-setup/`: the first-boot script and the setup server. `/etc/skipper-image` says which skipper
  and which raspberry pi os the image was built from.
- wi-fi country set to US (youtube tv is us-only). ssh on, with the box's own password. screen blanking off.

### first boot, in order

| step | what | where |
| --- | --- | --- |
| 1 | new ssh host keys, a random login password for `skipper`, the name `skipper-<last 4 of the pi's serial>` | `skipper-firstboot.service` → `firstboot` |
| 2 | the setup server on port 80: waits up to 40 s for a network (cable, or wi-fi from imager), else scans and starts the hotspot | `skipper-setup.service` → `skipper_setup.py` |
| 3 | the desktop logs in; a kiosk chromium shows the setup page on the tv | `/etc/xdg/autostart/skipper-session.desktop` → `session-start` → `skipper-setup-screen.service` (user) |
| | if that page isn't up after 2 minutes, the setup server writes the same thing as plain text on the tv: the hotspot's name and password, then the setup link | `Setup.text_fallback` |
| 4 | after the wi-fi works and someone starts the sign-in: the setup screen goes, `adswap-chromium`, `adswap-live` and `adswap-remote` are enabled and started | `Units.to_signin` |
| 5 | youtube tv is signed in (the tab stays on tv.youtube.com, off /welcome), they tap "I'm signed in", 3 hours pass, or the box restarts: `/var/lib/skipper/setup.done`. the server keeps the "done" page up 30 more minutes, then closes port 80 | `Setup.finish` |
| later | on every start, the same service (`Care`) puts the remote's code on the tv, and opens port 80 again only while there is no network or youtube tv is signed out. `skipper-card.service` (user) draws the card | `Care`, `card.py` |
| signing in | the phone moves a virtual mouse on the tv, and `skipper-keys.service` (user) draws the keyboard it clicks on, until the sign-in is over | `tvpointer.py`, `tvkeys.py` |

### no shared secrets

nothing secret is the same on two boxes, or known to whoever built the image:

- the image has **no** password (the account is locked), **no** ssh host keys and an empty machine id. the build
  checks for leftovers and removes them.
- each box makes its own login password and ssh host keys on its first start, from its own randomness.
- the hotspot is WPA2 with a fresh random password every time the setup server starts, shown only on the tv.
- the phone pages answer only to: the tv itself (localhost), phones on the hotspot (they needed the tv's password),
  and phones on the home network that opened the tv's qr code (it carries a fresh random code). requests with a
  foreign `Host:` header are refused (dns rebinding), and every change is a json post with a custom header (no
  cross-site requests).
- the home wi-fi password is written straight to networkmanager's keyfile (root only), never put on a command line.
- the sign-in helper forwards taps and typing to chromium's devtools port, which stays on localhost. it only works
  during setup or while youtube tv is signed out, and closes 30 minutes after.
- what goes between the phone and the box is encrypted, though the page itself is plain http (phones would warn about
  any certificate a box could make for itself). the tv's qr code ends in `#` and a random code. browsers never send that
  part over the network, so only the phone and the box have it, and both make their keys from it (nacl secretbox:
  python3-nacl on the box, tweetnacl-js on the phone). what's typed, the picture of the tv and the admin password can't
  be read by another device on the wi-fi, and it can't send or replay taps and typing. what this doesn't stop: a device
  that actively takes over the phone's connection (arp spoofing) can swap the page itself before it loads. a usb
  keyboard on the pi avoids that too. the hotspot part of setup is protected by its own wpa2 password instead.
- the phone remote (port 8080) is separate, and still plain http.

## for the maintainer: building it

every release builds the image: `.github/workflows/release.yml`'s `image` job runs after the tarball is published, on
a native arm64 runner (free for public repos), and attaches `skipper-rpi.img.xz` and `skipper-rpi.img.xz.sha256` to
the release (about 30 to 45 minutes after the tag). the site's download button points at
`releases/latest/download/skipper-rpi.img.xz`. if the image build fails, the release and the box updates are not
affected; fix it and re-run the job from the actions tab.

pull requests that touch `image/`, `install.sh`, `requirements.txt` or the units test-build an image
(`.github/workflows/image.yml`), kept as a workflow artifact for 3 days: download it from the run's summary page and
flash it to try a change on real hardware.

by hand, on an arm64 linux machine (or x86 with `qemu-user-static`, much slower):

```
tools/build_release.sh v0.1.0 dist               # or any tarball laid out like a release
sudo image/build.sh dist/skipper-v0.1.0.tar.gz out
```

the base image is raspberry pi's "latest 64-bit desktop" link, checked against the `.sha256` raspberry pi publishes
next to it. to pin one: `BASE_URL=https://downloads.raspberrypi.com/raspios_arm64/images/.../....img.xz BASE_SHA256=...`.

| file | does |
| --- | --- |
| `image/build.sh` | download + verify the base image, grow it, mount it, run `provision.sh` in a chroot, shrink it to the files + 768 MB (the pi grows it to the card on first boot), xz, sha256 |
| `image/provision.sh` | inside the image: the user, apt packages, skipper's `install.sh`, the setup files, autologin, clean-up |
| `image/rootfs/` | copied over the image as is: the setup server and pages, first-boot script, units |
| `image/tests/` | the setup server's tests (no root, nmcli or chromium needed): `python -m pytest -q image/tests` |

the setup files are not part of the auto-update: they only matter for the first boot. a fix to them reaches new
images, not boxes already set up.
