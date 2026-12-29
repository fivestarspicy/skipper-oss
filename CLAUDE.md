# CLAUDE.md

Setting up Skipper on a Raspberry Pi? Follow AGENTS.md, which is imported below: preflight, install, doctor, then the YouTube TV sign-in, which is the person's only step.

Working on the code instead:
- Run the tests before you finish, with no hardware needed: `cd pi && python3 -m pytest -q tests`. New behavior gets a test in `pi/tests/`.
- Changed a command, a setting, a button or a file name? Update `docs/` in the same change, then run `python3 tools/check_docs.py`. The guides are listed in `docs/README.md`.
- The runtime is in `pi/adswap/`. It runs on the Pi and must not crash the TV loop: log and carry on.
- Keep `install.sh --player --systemd` working without a terminal, systemd or a desktop. The SD card image build runs it in a chroot with `SKIPPER_IMAGE_BUILD=1`.
- Never add anything that sends what's on the TV off the box.

@AGENTS.md
