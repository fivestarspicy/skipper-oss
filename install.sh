#!/usr/bin/env bash
# install the skipper runtime on a raspberry pi (64-bit raspberry pi os / debian, python 3.11+).
# copies pi/ to ~/adswap-box (or $ADSWAP_HOME), makes a venv there and installs the python deps.
# usage: ./install.sh [--player] [--cec] [--systemd] [--harden] [--heartbeat URL] [--remote-access KEY]
#   --player   also install what "pi as player" needs (gtk layer-shell overlay, websocket client)
#   --cec      also install cec-ctl / v4l2 tools and add you to the video group (capture card + cec route)
#   --systemd  copy the player-mode user units to ~/.config/systemd/user (does not enable them)
#   --harden   keep logs across reboots (200 MB cap), reboot by itself if the pi hangs, start units without a login
#   --heartbeat URL       send a health ping every minute to URL (only up/down + a status word, never what's on)
#   --remote-access KEY   join the tailnet of whoever gave you KEY (tailscale), so they can ssh in to help
# safe to re-run: model files are refreshed from the repo; assets/*.jpg and .venv in the target are kept.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${ADSWAP_HOME:-$HOME/adswap-box}"
PLAYER=0; CEC=0; UNITS=0; HARDEN=0; HEARTBEAT=""; TSKEY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --player) PLAYER=1 ;;
    --cec) CEC=1 ;;
    --systemd) UNITS=1 ;;
    --harden) HARDEN=1 ;;
    --heartbeat) HEARTBEAT="${2:-}"; shift
      case "$HEARTBEAT" in http://*|https://*) ;; *) echo "--heartbeat needs the push url (http:// or https://)" >&2; exit 2 ;; esac ;;
    --remote-access) TSKEY="${2:-}"; shift
      case "$TSKEY" in tskey-*) ;; *) echo "--remote-access needs the tailscale auth key (tskey-...)" >&2; exit 2 ;; esac ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

arch="$(uname -m)"
if [ "$arch" != "aarch64" ] && [ "$arch" != "x86_64" ]; then
  echo "warning: $arch: onnxruntime has no wheel for 32-bit arm; use 64-bit raspberry pi os" >&2
fi
command -v python3 >/dev/null || { echo "python3 not found" >&2; exit 1; }

apt_pkgs=(python3-venv)
[ "$PLAYER" = 1 ] && apt_pkgs+=(python3-gi gir1.2-gtklayershell-0.1 chromium wlr-randr wireplumber)
[ "$CEC" = 1 ] && apt_pkgs+=(v4l-utils mpv)
if command -v apt-get >/dev/null; then
  echo "== apt: ${apt_pkgs[*]}"
  sudo apt-get install -y "${apt_pkgs[@]}"
else
  echo "no apt-get: install these yourself if needed: ${apt_pkgs[*]}" >&2
fi

echo "== copying runtime to $DEST"
mkdir -p "$DEST/model" "$DEST/assets"
# pi/ contents become the box layout the systemd units expect (adswap/, scripts/, systemd/, run_queue.sh ...)
(cd "$SRC/pi" && tar --exclude='__pycache__' --exclude='assets/*.jpg' -cf - .) | (cd "$DEST" && tar -xf -)
cp "$SRC/requirements.txt" "$DEST/"
# the version the health ping reports (a commit id, nothing else)
(git -C "$SRC" describe --tags --always --dirty 2>/dev/null || echo unknown) > "$DEST/VERSION"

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

if [ "$CEC" = 1 ]; then
  sudo usermod -aG video "$USER"
  # system units ship with user `pi` and /home/pi: point them at this user and folder
  for u in "$DEST/systemd/adswap-nature.service" "$DEST/systemd/adswap-live-cec.service.example"; do
    sed -i "s|/home/pi/adswap-box|$DEST|g; s|^User=pi$|User=$USER|" "$u"
  done
  echo "added $USER to the video group: log out and back in for it to take effect"
fi

if [ "$UNITS" = 1 ]; then
  mkdir -p "$HOME/.config/systemd/user"
  cp "$DEST"/systemd/adswap-{chromium,live,queue,remote}.service "$HOME/.config/systemd/user/"
  systemctl --user daemon-reload || true
  echo "user units copied; enable them as described in $DEST/systemd/README.md"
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

if [ -n "$TSKEY" ]; then
  echo "== remote access (tailscale)"
  command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
  # --ssh: the tailnet owner can open a shell here to fix things, nobody else can. undo: sudo tailscale logout
  sudo tailscale up --auth-key="$TSKEY" --ssh --hostname="skipper-$(hostname -s)"
  echo "connected as $(tailscale status --self --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"])' 2>/dev/null || echo '?')"
fi

missing=()
[ -f "$DEST/model/model.npz" ] || missing+=("model/model.npz")
[ -f "$DEST/model/mobilenet_v3_small.onnx" ] || missing+=("model/mobilenet_v3_small.onnx")
[ -f "$DEST/assets/nature.jpg" ] || missing+=("assets/nature.jpg")
echo
echo "installed to $DEST"
if [ "${#missing[@]}" -gt 0 ]; then
  echo "still needed before it can run (see README):"
  for m in "${missing[@]}"; do echo "  $DEST/$m"; done
fi
[ -f "$DEST/model/mobilenet_v3_small.onnx" ] || echo "make the onnx with tools/export_onnx.py (see its docstring), then re-run ./install.sh"
echo "next: a dry run on a recording, see pi/README.md section 3"
