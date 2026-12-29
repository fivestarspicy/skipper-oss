# Is Skipper safe to install?

You're right to ask before pasting a command from a stranger into your Pi. This page says what Skipper does to your system, where each claim can be checked, and what we can't promise.

## Look before you run it

The install command downloads the latest release, checks it against the release's published SHA-256, and runs `install.sh` from it. You can do those steps yourself and read everything in between:

```
curl -fsSLO https://github.com/fivestarspicy/skipper-oss/releases/latest/download/skipper.tar.gz
curl -fsSLO https://github.com/fivestarspicy/skipper-oss/releases/latest/download/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
mkdir -p ~/skipper-src && tar -xzf skipper.tar.gz -C ~/skipper-src --strip-components=1
cd ~/skipper-src
less install.sh                # what it's going to do
./install.sh --box --check     # only looks at your Pi, changes nothing
./install.sh --box             # says what it will add, then asks before it does
```

Releases made after v0.2.0 also carry a build record signed by GitHub. It shows that the file was built by this repository's public workflow, from the commit it names, and not on someone's laptop:

```
gh attestation verify skipper.tar.gz --repo fivestarspicy/skipper-oss
```

## What it adds to your Pi

It's one program next to the ones you have. It doesn't erase or reinstall anything.

| what | where |
| --- | --- |
| the program and its Python packages | `~/adswap-box` |
| the download it was installed from | `~/skipper-src` |
| settings, logs, the ad count | `~/.config/skipper`, `~/.local/state/adswap` |
| its own browser profile, with your YouTube TV sign-in | `~/.config/adswap-chromium`, `~/.cache/adswap-chromium` |
| services that run as you, not as root | `~/.config/systemd/user/adswap-*` |
| the `skipper` command and a menu entry | `~/.local/bin/skipper`, `~/.local/share/applications/skipper.desktop` |
| one line that starts it with the desktop, if you say yes to that | `~/.config/labwc/autostart` |
| system packages, only ones you don't have | `chromium`, `gir1.2-gtklayershell-0.1`, `python3-gi`, `python3-venv`, `wireplumber`, `wlr-randr`, from your Pi's own package sources |

**sudo** is used for that last row and nothing else. If the packages are already there, it isn't used at all. The optional flags `--cec`, `--harden` and `--remote-access` do need it for more, and `./install.sh --help` says what for.

**While it runs**, it plays YouTube TV full screen, sets the screen to 1080p, and mutes the Pi's sound during breaks. `skipper quit` closes it.

## Taking it off

`skipper uninstall` lists what it will remove, asks, and removes everything in the table except the system packages. It prints the command for those, since other programs may use them by now. `skipper uninstall --dry-run` only shows the list.

## What leaves your Pi

Skipper looks at the picture on the Pi itself. We have no server, so there's nowhere for it to go. These are the connections it does make:

| to | when | why |
| --- | --- | --- |
| Google and YouTube | while it's open | it's a normal Chromium window playing YouTube TV, and Google sees what you watch, as on any device |
| GitHub | once a night | to look for a new version. Turn it off with `touch ~/.config/skipper/no-auto-update` |
| GitHub, from your phone | only if you tap "Get help" in the phone remote and open the form | a short report: version, Pi model, services and recent errors. You read it first, and it's only posted if you post it. Errors are shown in the words of Skipper's own code with the values taken out, so channels, accounts, addresses and Wi-Fi names can't be in it ([`helpreport.py`](pi/adswap/helpreport.py)) |
| PyPI | when installing or updating | to download the Python packages |

**Fixed after v0.2.0:** ONNX Runtime, the Microsoft library that runs Skipper's image model, sends usage events and a random device ID to Microsoft by default. v0.2.0 left that on without us noticing. Newer versions turn it off everywhere ([`pi/adswap/__init__.py`](pi/adswap/__init__.py)), and a test fails if that's ever undone. Microsoft describes what it collects in [ONNX Runtime's privacy notes](https://github.com/microsoft/onnxruntime/blob/main/docs/Privacy.md).

## What it opens on your network

Installed on your own Raspberry Pi OS: **nothing**. Chromium's control port (9222) only answers on the Pi itself.

The SD card image is a whole system, so it has more on: SSH, with a password each box makes for itself on its first start, the phone remote on port 8080, and a setup page on port 80 that closes after setup. The page only opens again when the Pi has no network or YouTube TV is signed out, with a new code on the TV.

**Setting up from your phone (SD card image only) is encrypted between your phone and the Pi.** During setup, your phone can act as the TV's keyboard. What you type, your taps, the picture of the TV and the Pi's admin password are all encrypted, with a key made from a code in the QR link on your TV. That code never crosses the network, and your phone shows no certificate warnings.

What that doesn't stop: the setup page itself loads over plain HTTP, so someone on the same Wi-Fi who actively takes over your phone's connection could swap the page for their own before it loads. If you share your Wi-Fi with people or gadgets you don't trust, plug a USB keyboard and mouse into the Pi and sign in on the TV. The phone remote (port 8080) is still plain HTTP. It can ask for the admin password to be shown, but only on the TV, for a minute: the password isn't sent to the phone.

On your own Raspberry Pi OS, the phone remote is off unless you turn it on. It only answers devices on your home network, but by default it has no password, so anyone on your Wi-Fi can change the channel. Nerd mode, a debug page on the same port, is off until you turn it on. It shows how the detector and the Pi are doing, not what you watch.

## Updates

Every night it looks for a new release. It installs one only if the SHA-256 matches, goes back to the old version if the new one doesn't start, and never uses sudo. Python packages are pinned to exact versions and checksums in [`requirements.lock`](requirements.lock). Details: [docs/updates.md](docs/updates.md).

## What we can't promise

- **You're trusting this GitHub account.** The checksum comes from the same place as the download, so it catches a broken or altered file, not a hijacked account. With automatic updates on, that trust continues every night. If you'd rather decide yourself, install with `--no-auto-update`.
- **Programs on your Pi can reach Skipper's browser.** Anything running on the Pi could use port 9222 to control that window, which is signed in to your Google account. That matters if other people have accounts on the Pi, or you run software there you don't trust.
- **Nobody outside the project has audited it.** The code is all here. Please look.

## Found a problem?

[Open an issue](https://github.com/fivestarspicy/skipper-oss/issues). If the details would help someone attack other people's boxes, leave them out and say you have more, and we'll find a private way to talk.
