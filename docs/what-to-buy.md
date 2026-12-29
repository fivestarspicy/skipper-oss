# What to buy

You need a TV with an HDMI port, Wi-Fi or a network cable, a [YouTube TV](https://tv.youtube.com) subscription, and these:

| part | get | why |
| --- | --- | --- |
| Raspberry Pi | **Raspberry Pi 5**, 4 GB or more | The only model Skipper has been tested on |
| Power supply | The official 27 W USB-C supply for the Pi 5 | A phone charger often can't give a Pi 5 enough power |
| Video cable | **micro-HDMI to HDMI** | The Pi 5 has the small micro-HDMI socket. An ordinary HDMI cable doesn't fit, and neither does mini-HDMI |
| microSD card | 32 GB from a known brand | The SD card image needs at least 16 GB. Raspberry Pi recommends 32 GB for its desktop system |
| Cooling | A case with a fan, or the official Active Cooler | It plays video for hours at a time |

You also need a computer that can write a microSD card, and a phone for the setup.

A USB keyboard and mouse are optional with the SD card image, because your phone does that job. Adding Skipper to a Pi you already use needs them once, for the YouTube TV sign-in.

Plug the TV into the port marked **HDMI0**, the one next to the power socket.

## Will the Pi I have work?

| Pi | |
| --- | --- |
| Pi 5, 4 GB or more | Yes |
| Pi 5, 2 GB | No. The installer stops, because there isn't enough memory for YouTube TV and the detector together |
| Pi 4, 4 GB or more | Nobody has tested it. The installer lets you try. If you do, [tell us how it went](https://github.com/fivestarspicy/skipper-oss/issues) |
| Pi 3, Zero and older | No |

## What it doesn't work with

- **Other streaming services.** Skipper plays YouTube TV and nothing else.
- **Your cable box, Fire TV, Roku or Apple TV.** Skipper covers what the Pi plays, not what other boxes play. There's an unfinished capture card route for those, described [in the README](../README.md#two-ways-to-run-it).
