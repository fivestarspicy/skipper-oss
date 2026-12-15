#!/usr/bin/env bash
# install the skipper runtime on a raspberry pi (64-bit raspberry pi os / debian, python 3.11+).
# copies pi/ to ~/adswap-box (or $ADSWAP_HOME), makes a venv there and installs the python deps.
# usage: ./install.sh --box          the whole box, ready to watch: what almost everyone wants (= --player --systemd --enable)
#        ./install.sh --box --check  only check this pi can run it (changes nothing)
#        ./install.sh [--player] [--cec] [--systemd] [--enable] [--no-auto-update] [--harden] [--heartbeat URL] [--remote-access [KEYFILE]]
#   --box      --player --systemd --enable: installs, starts youtube tv on the tv, and runs the doctor at the end
#   --check    run the preflight checks (pi model, os, ram, disk, sudo, network, desktop, screen) and stop
#   --no-preflight  skip the preflight checks (not recommended; for unusual setups you know work)
#   --enable   with --systemd: enable + start chromium and skipper, make them come back after a reboot
#   --player   also install what "pi as player" needs (gtk layer-shell overlay, websocket client)
#   --cec      also install cec-ctl / v4l2 tools and add you to the video group (capture card + cec route)
#   --systemd  copy the player-mode user units to ~/.config/systemd/user (does not enable them), and turn on
#              nightly automatic updates from the latest github release (adswap-update.timer, see docs/updates.md)
#   --no-auto-update  with --systemd: don't turn on automatic updates
#   --github-token [FILE]  while the repo is private: save a read-only github token for the updater. asks for it
#                     (not shown), or reads it from FILE. never put the token itself on the line.
#   --update   what the auto-updater runs from a new release: no apt/sudo/prompts, copy the runtime, pip install,
#              refresh the user units already installed. not for first installs.
#   --harden   keep logs across reboots (200 MB cap), reboot by itself if the pi hangs, start units without a login
#   --heartbeat URL       send a health ping every minute to URL (only up/down + a status word, never what's on)
#   --remote-access [KEYFILE]  join the tailnet of whoever gave you a tailscale auth key, so they can ssh in to help.
#                     asks for the key (not shown), or reads it from KEYFILE. never put the key itself on the line.
# also, once: builds model/mobilenet_v3_small.onnx (downloads torch into a throwaway venv, a few minutes) and puts a
# default cover picture at assets/nature.jpg. set SKIPPER_SKIP_ONNX=1 to skip the build (then copy the file in yourself).
# safe to re-run: model files are refreshed from the repo; assets/*.jpg, the onnx and .venv in the target are kept.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${ADSWAP_HOME:-$HOME/adswap-box}"
CHECK=0; PREFLIGHT=1; ENABLE=0; PLAYER=0; CEC=0; UNITS=0; HARDEN=0; AUTOUPDATE=1; UPDATE=0; HEARTBEAT=""; TSREMOTE=0; TSKEYFILE=""; TSKEY=""; GHTOK=0; GHTOKFILE=""; GHTOKEN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --box) PLAYER=1; UNITS=1; ENABLE=1 ;;
    --check) CHECK=1 ;;
    --no-preflight) PREFLIGHT=0 ;;
    --enable) ENABLE=1 ;;
    --player) PLAYER=1 ;;
    --cec) CEC=1 ;;
    --systemd) UNITS=1 ;;
    --harden) HARDEN=1 ;;
    --heartbeat) HEARTBEAT="${2:-}"; shift
      case "$HEARTBEAT" in http://*|https://*) ;; *) echo "--heartbeat needs the push url (http:// or https://)" >&2; exit 2 ;; esac ;;
    --remote-access) TSREMOTE=1
      if [ -n "${2:-}" ] && [ "${2#-}" = "$2" ]; then
        case "$2" in
          tskey-*) echo "don't put the tailscale key on the command line: it would stay in your shell history and the sudo log." >&2
                   echo "use --remote-access on its own (you'll be asked for it), or save it to a file and pass the file." >&2; exit 2 ;;
        esac
        TSKEYFILE="$2"; shift
      fi ;;
    --no-auto-update) AUTOUPDATE=0 ;;
    --github-token) GHTOK=1
      if [ -n "${2:-}" ] && [ "${2#-}" = "$2" ]; then
        case "$2" in
          github_pat_*|ghp_*) echo "don't put the github token on the command line: it would stay in your shell history." >&2
                              echo "use --github-token on its own (you'll be asked for it), or save it to a file and pass the file." >&2; exit 2 ;;
        esac
        GHTOKFILE="$2"; shift
      fi ;;
    --update) UPDATE=1 ;;
    -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$UPDATE" = 1 ] && { [ "$PLAYER$CEC$UNITS$HARDEN$TSREMOTE$GHTOK$ENABLE$CHECK" != 00000000 ] || [ -n "$HEARTBEAT" ]; }; then
  echo "--update takes no other options (it keeps whatever the first install set up)" >&2; exit 2
fi
if [ "$UPDATE" = 1 ] && [ ! -x "$DEST/.venv/bin/python" ]; then
  echo "--update: nothing installed at $DEST yet; run ./install.sh first" >&2; exit 2
fi
if [ "${SKIPPER_IMAGE_BUILD:-0}" = 1 ] && [ "$ENABLE" = 1 ]; then
  echo "SKIPPER_IMAGE_BUILD=1: not enabling or starting anything (no desktop in an image build); first boot does that" >&2
  ENABLE=0
fi
if [ "$ENABLE" = 1 ] && [ "$UNITS" = 0 ]; then
  echo "--enable needs --systemd (or use --box)" >&2; exit 2
fi

# preflight: everything we can check before touching the machine. a FAIL stops here with a fix line for each problem
# (adswap/preflight.py, stdlib only, read-only). --check stops after it either way.
if [ "$UPDATE" = 0 ] && { [ "$PREFLIGHT" = 1 ] || [ "$CHECK" = 1 ]; }; then
  echo "== checking this pi can run skipper"
  pf=(); [ "$PLAYER" = 1 ] && pf+=(--player)
  if ! command -v python3 >/dev/null; then
    echo "python3 not found: use Raspberry Pi OS (64-bit), which has it" >&2; exit 3
  fi
  if ! ADSWAP_HOME="$DEST" PYTHONPATH="$SRC/pi" python3 -m adswap.preflight "${pf[@]}"; then
    echo >&2
    echo "stopped before changing anything: fix the FAIL lines above, then run the same command again." >&2
    echo "(your coding agent can do most of these; --no-preflight skips the checks if you know better)" >&2
    exit 3
  fi
  [ "$CHECK" = 1 ] && exit 0
  echo
fi

# every first install / re-install is logged, so a failure can be read back later (an agent's output gets cut off)
if [ "$UPDATE" = 0 ]; then
  LOG="$HOME/.local/state/adswap/install.log"
  mkdir -p "$(dirname "$LOG")"
  echo "== install $(date -Is) $*" >> "$LOG"
  exec > >(tee -a "$LOG") 2>&1
fi

# the github token (private repo), read before the long install like the tailscale key; written to a 600 file below
if [ "$GHTOK" = 1 ]; then
  if [ -n "$GHTOKFILE" ]; then
    [ -r "$GHTOKFILE" ] || { echo "cannot read $GHTOKFILE" >&2; exit 2; }
    GHTOKEN="$(head -n1 "$GHTOKFILE" | tr -d '[:space:]')"
  elif { exec 3</dev/tty; } 2>/dev/null; then
    read -rsp "read-only github token for updates (github_pat_..., not shown): " GHTOKEN <&3 || true; echo
    exec 3<&-
  else
    echo "--github-token needs a terminal to ask for the token, or a file: --github-token FILE" >&2; exit 2
  fi
  case "$GHTOKEN" in github_pat_*|ghp_*) ;; *) echo "that doesn't look like a github token (github_pat_... or ghp_...)" >&2; exit 2 ;; esac
  mkdir -p "$HOME/.config/skipper"
  (umask 077; printf '%s\n' "$GHTOKEN" > "$HOME/.config/skipper/github.token"); GHTOKEN=""
  echo "github token saved to ~/.config/skipper/github.token (only you can read it)"
  if [ -n "$GHTOKFILE" ]; then echo "you can delete $GHTOKFILE now"; fi
fi

# read the tailscale key now, before the long install, so a typo fails fast. it stays in memory only.
if [ "$TSREMOTE" = 1 ]; then
  if [ -n "$TSKEYFILE" ]; then
    [ -r "$TSKEYFILE" ] || { echo "cannot read $TSKEYFILE" >&2; exit 2; }
    TSKEY="$(head -n1 "$TSKEYFILE" | tr -d '[:space:]')"
  elif { exec 3</dev/tty; } 2>/dev/null; then
    read -rsp "tailscale auth key from whoever looks after your box (tskey-..., not shown): " TSKEY <&3 || true; echo
    exec 3<&-
  else
    echo "--remote-access needs a terminal to ask for the key, or a key file: --remote-access FILE" >&2; exit 2
  fi
  case "$TSKEY" in tskey-*) ;; *) echo "that doesn't look like a tailscale auth key (tskey-...)" >&2; exit 2 ;; esac
fi

arch="$(uname -m)"
if [ "$arch" != "aarch64" ] && [ "$arch" != "x86_64" ]; then
  echo "warning: $arch: onnxruntime has no wheel for 32-bit arm; use 64-bit raspberry pi os" >&2
fi
command -v python3 >/dev/null || { echo "python3 not found" >&2; exit 1; }

apt_pkgs=(python3-venv)
[ "$PLAYER" = 1 ] && apt_pkgs+=(python3-gi gir1.2-gtklayershell-0.1 chromium wlr-randr wireplumber v4l-utils)
[ "$CEC" = 1 ] && apt_pkgs+=(v4l-utils mpv)
if [ "$UPDATE" = 1 ]; then
  :   # unattended: no sudo. a release that needs a new apt package says so in its notes
elif command -v apt-get >/dev/null; then
  echo "== apt: ${apt_pkgs[*]}"
  sudo apt-get install -y "${apt_pkgs[@]}"
  if [ "$PLAYER" = 1 ]; then
    # the tv remote's keys arrive over hdmi-cec. the kernel also turns them into keyboard keys (vc4-hdmi-*) that the
    # desktop hands to chromium, so one press would act twice. adswap-cec-keys owns them: the desktop ignores the device.
    echo 'ACTION=="add|change", KERNEL=="event*", ATTRS{name}=="vc4-hdmi*", ENV{LIBINPUT_IGNORE_DEVICE}="1"' \
      | sudo tee /etc/udev/rules.d/90-skipper-cec-keys.rules >/dev/null
    sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=input || true
  fi
else
  echo "no apt-get: install these yourself if needed: ${apt_pkgs[*]}" >&2
fi

echo "== copying runtime to $DEST"
mkdir -p "$DEST/model" "$DEST/assets"
# pi/ contents become the box layout the systemd units expect (adswap/, scripts/, systemd/, run_queue.sh ...)
(cd "$SRC/pi" && tar --exclude='__pycache__' --exclude='assets/*.jpg' -cf - .) | (cd "$DEST" && tar -xf -)
cp "$SRC/requirements.txt" "$DEST/"
# the installed version (the health ping reports it, the updater compares it): a release tarball carries a VERSION
# file; a git checkout uses git describe (v1.2.3, or v1.2.3-4-gabc1234 past a tag, -dirty with local edits)
if [ -f "$SRC/VERSION" ]; then
  head -n1 "$SRC/VERSION" > "$DEST/VERSION"
else
  (git -C "$SRC" describe --tags --always --dirty 2>/dev/null || echo unknown) > "$DEST/VERSION"
fi

# player mode needs the venv to see the system's python3-gi (the overlay). a venv made by an earlier detector-only
# install can't: make it again (only the venv; models, pictures and settings stay)
if [ "$PLAYER" = 1 ] && [ -f "$DEST/.venv/pyvenv.cfg" ] && ! grep -qi '^include-system-site-packages *= *true' "$DEST/.venv/pyvenv.cfg"; then
  echo "== re-creating the venv so the overlay can use the system's gtk"
  rm -rf "$DEST/.venv"
fi
if [ ! -x "$DEST/.venv/bin/python" ]; then
  echo "== creating venv"
  if [ "$PLAYER" = 1 ]; then
    python3 -m venv --system-site-packages "$DEST/.venv"   # cover.py uses the apt python3-gi
  else
    python3 -m venv "$DEST/.venv"
  fi
fi
"$DEST/.venv/bin/pip" install --upgrade pip >/dev/null
"$DEST/.venv/bin/pip" install -r "$DEST/requirements.txt"
"$DEST/.venv/bin/python" -c "import numpy, onnxruntime, cv2; print('deps ok: onnxruntime', onnxruntime.__version__, 'opencv', cv2.__version__)"

# the picture shown during breaks: a default one unless you already put your own there.
# an older default (listed by sha256) counts as "not your own" and is upgraded to the current one.
OLD_DEFAULT_COVERS="515d901a7a8efd88aa6c14f169e0808151e6e59d213307c11554f016680e2cc5"
cover_sum=""
[ -f "$DEST/assets/nature.jpg" ] && cover_sum="$(sha256sum "$DEST/assets/nature.jpg" | cut -d' ' -f1)"
if [ -z "$cover_sum" ] || [[ " $OLD_DEFAULT_COVERS " == *" $cover_sum "* ]]; then
  cp "$SRC/pi/assets/default-cover.jpg" "$DEST/assets/nature.jpg"
  echo "default cover picture at $DEST/assets/nature.jpg (replace it with any 1920x1080 jpg you like)"
fi

# the feature extractor both detectors need. not shipped as a file: built once from torchvision's published
# MobileNetV3-Small weights (BSD-3) by tools/export_onnx.py, which checks onnx and torch agree. torch only lives in a
# throwaway venv under the target (not /tmp, which is a small ram disk on raspberry pi os) and is deleted after.
ONNX="$DEST/model/mobilenet_v3_small.onnx"
if [ ! -f "$ONNX" ] && [ "$UPDATE" = 1 ]; then
  echo "note: $ONNX is missing; run ./install.sh by hand to build it" >&2
elif [ ! -f "$ONNX" ] && [ "${SKIPPER_SKIP_ONNX:-0}" != 1 ]; then
  echo "== building $ONNX (one time: downloads about 1 GB of torch, takes a few minutes)"
  build="$DEST/.onnx-build"
  rm -rf "$build"; python3 -m venv "$build/venv"
  if "$build/venv/bin/pip" install --no-cache-dir -q torch torchvision onnx onnxruntime numpy \
       --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple \
     && TORCH_HOME="$build/torch" "$build/venv/bin/python" "$SRC/tools/export_onnx.py" --out "$ONNX"; then
    echo "feature extractor ok"
  else
    rm -f "$ONNX"
    echo "could not build the feature extractor (network or disk?). re-run ./install.sh to try again, or make it" >&2
    echo "on another machine with tools/export_onnx.py and copy it to $ONNX" >&2
  fi
  rm -rf "$build"
fi

if [ "$CEC" = 1 ]; then
  sudo usermod -aG video "$USER"
  # system units ship with user `pi` and /home/pi: point them at this user and folder
  for u in "$DEST/systemd/adswap-nature.service" "$DEST/systemd/adswap-live-cec.service.example"; do
    sed -i "s|/home/pi/adswap-box|$DEST|g; s|^User=pi$|User=$USER|" "$u"
  done
  echo "added $USER to the video group: log out and back in for it to take effect"
fi

# the units point at the desktop session's runtime dir, which is /run/user/<your uid>
fix_uid() { uid="$(id -u)"; [ "$uid" = 1000 ] || sed -i "s|/run/user/1000|/run/user/$uid|g" "$@"; }

if [ "$UNITS" = 1 ]; then
  mkdir -p "$HOME/.config/systemd/user"
  cp "$DEST"/systemd/adswap-{chromium,live,queue,remote,tvui,cec-keys}.service "$HOME/.config/systemd/user/"
  fix_uid "$HOME"/.config/systemd/user/adswap-{chromium,live,queue,remote,tvui,cec-keys}.service
  systemctl --user daemon-reload || true
  echo "user units copied; enable them as described in $DEST/systemd/README.md"
  if [ "$AUTOUPDATE" = 1 ]; then
    cp "$DEST"/systemd/adswap-update.{service,timer} "$HOME/.config/systemd/user/"
    systemctl --user daemon-reload || true
    if systemctl --user enable --now adswap-update.timer; then
      echo "automatic updates on: checks for a new release nightly around 4 am (turn off: touch ~/.config/skipper/no-auto-update)"
    else
      echo "could not enable automatic updates: run 'systemctl --user enable --now adswap-update.timer' from the desktop" >&2
    fi
  fi
fi

# --enable: chromium + skipper on now and after every reboot. the desktop must activate graphical-session.target
# for WantedBy= to start them; raspberry pi os' labwc session may not, so then labwc's autostart starts them instead.
if [ "$ENABLE" = 1 ]; then
  echo "== turning skipper on (chromium on youtube tv + the break hider)"
  systemctl --user enable adswap-chromium.service adswap-live.service \
    || echo "could not enable the services (no desktop session for this user?): 'skipper doctor' says what to do" >&2
  sudo loginctl enable-linger "$USER" || echo "could not enable linger (fine on a desktop that logs in by itself)" >&2
  if [ "$(systemctl --user is-active graphical-session.target 2>/dev/null)" != active ]; then
    as="$HOME/.config/labwc/autostart"
    mkdir -p "$(dirname "$as")"
    if ! grep -qs 'systemctl --user start adswap-live.service' "$as"; then
      echo 'systemctl --user start adswap-live.service &' >> "$as"
      echo "the desktop doesn't start graphical-session.target: added a start line to $as"
    fi
  fi
  if systemctl --user restart adswap-live.service; then   # pulls in chromium (Wants=)
    echo "started: the TV should show YouTube TV in a few seconds"
  else
    echo "could not start skipper yet: 'skipper doctor' says why" >&2
  fi
  # `skipper` on the PATH (~/.local/bin is on raspberry pi os' PATH once it exists, from the next login)
  mkdir -p "$HOME/.local/bin"
  ln -sf "$DEST/skipper" "$HOME/.local/bin/skipper"
fi

if [ "$UPDATE" = 1 ] && [ -d "$HOME/.config/systemd/user" ]; then
  # refresh the units this box already has (a release may change their flags). units it doesn't have stay off.
  for u in "$HOME"/.config/systemd/user/adswap-*.service "$HOME"/.config/systemd/user/adswap-*.timer; do
    [ -f "$u" ] && [ -f "$DEST/systemd/$(basename "$u")" ] || continue
    cp "$DEST/systemd/$(basename "$u")" "$u"; fix_uid "$u"
  done
  systemctl --user daemon-reload || true
fi

if [ "$HARDEN" = 1 ]; then
  echo "== hardening: persistent capped journal, hardware watchdog, units start without a login"
  sudo mkdir -p /var/log/journal /etc/systemd/journald.conf.d /etc/systemd/system.conf.d
  printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/skipper.conf >/dev/null
  # the pi's watchdog chip reboots the box if systemd stops answering for 15 s (a hard hang, not a slow game)
  printf '[Manager]\nRuntimeWatchdogSec=15\nRebootWatchdogSec=2min\n' | sudo tee /etc/systemd/system.conf.d/skipper-watchdog.conf >/dev/null
  sudo loginctl enable-linger "$USER"
  sudo systemctl restart systemd-journald || true
  sudo systemctl daemon-reexec || true
fi

if [ -n "$HEARTBEAT" ]; then
  echo "== health ping every minute (adswap-heartbeat.timer)"
  mkdir -p "$HOME/.config/skipper" "$HOME/.config/systemd/user"
  (umask 077; printf '%s\n' "$HEARTBEAT" > "$HOME/.config/skipper/heartbeat.url")
  cp "$DEST"/systemd/adswap-heartbeat.{service,timer} "$HOME/.config/systemd/user/"
  systemctl --user daemon-reload || true
  systemctl --user enable --now adswap-heartbeat.timer || echo "could not enable the timer: run 'systemctl --user enable --now adswap-heartbeat.timer' from the desktop" >&2
  "$DEST/.venv/bin/python" -m adswap.heartbeat --dry-run | sed 's|/api/push/[^?]*|/api/push/<hidden>|' || true
fi

if [ "$TSREMOTE" = 1 ]; then
  echo "== remote access (tailscale)"
  if ! command -v tailscale >/dev/null; then
    echo "installing tailscale with its official script (https://tailscale.com/install.sh, runs as root)"
    curl -fsSL https://tailscale.com/install.sh | sh
  fi
  # the key goes to tailscale through a private temp file, never on a command line (ps, sudo log, history)
  keyfile="$(mktemp)"; chmod 600 "$keyfile"
  trap 'rm -f "$keyfile"' EXIT
  printf '%s' "$TSKEY" > "$keyfile"; TSKEY=""
  # --ssh: the tailnet owner can open a shell here to fix things, nobody else can. undo: sudo tailscale logout
  sudo tailscale up --auth-key="file:$keyfile" --ssh --hostname="skipper-$(hostname -s)"
  rm -f "$keyfile"
  if [ -n "$TSKEYFILE" ]; then echo "connected: you can delete $TSKEYFILE now"; fi
  echo "connected as $(tailscale status --self --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"])' 2>/dev/null || echo '?')"
fi

missing=()
[ -f "$DEST/model/model.npz" ] || missing+=("model/model.npz")
[ -f "$DEST/model/mobilenet_v3_small.onnx" ] || missing+=("model/mobilenet_v3_small.onnx")
[ -f "$DEST/assets/nature.jpg" ] || missing+=("assets/nature.jpg")
echo
echo "installed to $DEST ($(cat "$DEST/VERSION"))"
if [ "${#missing[@]}" -gt 0 ]; then
  echo "still needed before it can run (see README):"
  for m in "${missing[@]}"; do echo "  $DEST/$m"; done
fi
if [ "$ENABLE" = 1 ]; then
  # the end-to-end check: says what works, and the one thing left (almost always: sign in to youtube tv on the tv)
  sleep 8   # let chromium open its window and live.py write its first status
  echo
  echo "== checking the box end to end (skipper doctor)"
  set +e; "$DEST/skipper" doctor; rc=$?; set -e
  echo
  case "$rc" in
    0) echo "done. Skipper is running: pick a game on the TV." ;;
    2) echo "almost done: sign in to YouTube TV on the TV (once). then run: skipper doctor" ;;
    *) echo "installed, but something needs fixing: see the fix lines above, then run: skipper doctor" ;;
  esac
  echo "everyday commands: skipper help   (full path: $DEST/skipper)"
  exit 0   # the install itself worked; the doctor's verdict is for the next step
elif [ "$UPDATE" = 0 ]; then
  echo "next: a dry run on a recording, see pi/README.md section 3"
fi
