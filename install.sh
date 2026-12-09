#!/usr/bin/env bash
# install the skipper runtime on a raspberry pi (64-bit raspberry pi os / debian, python 3.11+).
# copies pi/ to ~/adswap-box (or $ADSWAP_HOME), makes a venv there and installs the python deps.
# usage: ./install.sh [--player] [--cec] [--systemd]
#   --player   also install what "pi as player" needs (gtk layer-shell overlay, websocket client)
#   --cec      also install cec-ctl / v4l2 tools and add you to the video group (capture card + cec route)
#   --systemd  copy the player-mode user units to ~/.config/systemd/user (does not enable them)
# safe to re-run: model files are refreshed from the repo; assets/*.jpg and .venv in the target are kept.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${ADSWAP_HOME:-$HOME/adswap-box}"
PLAYER=0; CEC=0; UNITS=0
for a in "$@"; do
  case "$a" in
    --player) PLAYER=1 ;;
    --cec) CEC=1 ;;
    --systemd) UNITS=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

arch="$(uname -m)"
if [ "$arch" != "aarch64" ] && [ "$arch" != "x86_64" ]; then
  echo "warning: $arch: onnxruntime has no wheel for 32-bit arm; use 64-bit raspberry pi os" >&2
fi
command -v python3 >/dev/null || { echo "python3 not found" >&2; exit 1; }

apt_pkgs=(python3-venv)
[ "$PLAYER" = 1 ] && apt_pkgs+=(python3-gi gir1.2-gtklayershell-0.1 chromium)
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
  cp "$DEST"/systemd/adswap-{chromium,live,queue}.service "$HOME/.config/systemd/user/"
  systemctl --user daemon-reload || true
  echo "user units copied; enable them as described in $DEST/systemd/README.md"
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
