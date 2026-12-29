# Skipper guides

| I want to | read |
| --- | --- |
| know what to buy | [What to buy](what-to-buy.md) |
| set up a card for a Pi that will only run Skipper | [The SD card image](sd-image.md) |
| add Skipper to the Pi I already use | [Add it to your Pi](../README.md#add-it-to-your-pi) |
| know if it's safe to run | [Security](../SECURITY.md) |
| use it day to day | [Everyday use](everyday.md) |
| fix something | [When something goes wrong](troubleshooting.md) |
| know how it decides, and how often it's wrong | [How it works](how-it-works.md) |
| change it, by hand or with a coding agent | [Make it your own](make-it-yours.md) |
| take it off, or give the Pi away | [Removing Skipper](removing.md) |

For people who look after other people's boxes or work on the code: [friends' boxes](friends-boxes.md), [updates and releases](updates.md), [the runtime](../pi/README.md), [the services](../pi/systemd/README.md), [live-readiness review](live-readiness.md) (an early review, kept as history), [benchmark](pi-bench.md).

## How these stay correct

`python3 tools/check_docs.py` compares the docs with the code: commands, options, button names, ports, limits, file names and links. It runs on every pull request, and it fails when they disagree. A release only gets a warning, so a stale page never holds up a fix. It can't tell if an explanation is still a good one, so if a page misled you, please [open an issue](https://github.com/fivestarspicy/skipper-oss/issues).
