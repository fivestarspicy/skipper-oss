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
#   --yes, -y  don't ask "go ahead?" first (coding agents, scripts)
#   --no-autostart  with --enable: don't open skipper by itself when the pi starts (open it with `skipper open` or the menu)
#   --uninstall  take skipper off this pi again (the same as `skipper uninstall`)
# sudo is used for one thing: `apt-get install` of packages that are missing (--cec, --harden and --remote-access say what
# else they need). nothing here removes other software, or touches files outside the folders it names.
# safe to re-run: model files are refreshed from the repo; assets/*.jpg and .venv in the target are kept.
set -euo pipefail

export ORT_DISABLE_TELEMETRY=1   # onnxruntime reports to microsoft by default. not here (see pi/adswap/__init__.py)
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="${ADSWAP_HOME:-$HOME/adswap-box}"
CHECK=0; PREFLIGHT=1; ENABLE=0; PLAYER=0; CEC=0; UNITS=0; HARDEN=0; AUTOUPDATE=1; UPDATE=0; YES=0; AUTOSTART=1; HEARTBEAT=""; TSREMOTE=0; TSKEYFILE=""; TSKEY=""; GHTOK=0; GHTOKFILE=""; GHTOKEN=""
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
    -y|--yes) YES=1 ;;
    --no-autostart) AUTOSTART=0 ;;
    --uninstall) shift; exec bash "$SRC/pi/uninstall.sh" "$@" ;;
    -h|--help) sed -n '2,/^set /{/^#/p}' "$0"; exit 0 ;;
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
  [ "$CHECK" = 1 ] || pf+=(--brief)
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

# the apt packages this needs, and which of them this pi doesn't have yet: only those are installed, and sudo is only
# used when there are any. raspberry pi os with desktop has most of them.
apt_pkgs=(python3-venv)
[ "$PLAYER" = 1 ] && apt_pkgs+=(python3-gi gir1.2-gtklayershell-0.1 chromium wlr-randr wireplumber)
[ "$CEC" = 1 ] && apt_pkgs+=(v4l-utils mpv)
apt_missing=()
if command -v dpkg-query >/dev/null; then
  for p in "${apt_pkgs[@]}"; do
    [ "$(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null)" = installed ] || apt_missing+=("$p")
  done
else
  apt_missing=("${apt_pkgs[@]}")
fi

CONF="$HOME/.config/skipper"
have_tty() { { : </dev/tty; } 2>/dev/null; }
# ask QUESTION: yes / no from the terminal (not stdin: that's the script itself under `curl | bash`). enter = yes,
# no answer within 5 minutes = no (2, so it can be told from a real no)
ask() {
  local a
  printf '%s [Y/n] ' "$1" >/dev/tty
  if ! read -r -t 300 a </dev/tty; then echo >/dev/tty; return 2; fi
  case "$a" in ""|y|Y|yes|Yes|YES) return 0 ;; *) return 1 ;; esac
}

# say what is about to happen, before anything does. asks only the first time, and only when someone is there to answer
if [ "$ENABLE" = 1 ]; then
  echo "This adds one program, Skipper, to the system you already have."
  echo
  echo "  adds            $DEST (the program), its settings in ~/.config, and a Skipper entry in the menu"
  if [ "${#apt_missing[@]}" -gt 0 ]; then
    echo "  adds with apt   ${apt_missing[*]}  (the only step that uses sudo, so it may ask for your password)"
  else
    echo "  adds with apt   nothing: this Pi already has what it needs (no sudo)"
  fi
  echo "  leaves alone    your files, your other programs and their settings, your usual browser. nothing is erased"
  echo "  on the TV       YouTube TV opens full screen. 'skipper quit' closes it"
  if [ "$AUTOUPDATE" = 1 ]; then
    echo "  updates         checks GitHub for a new version every night (--no-auto-update leaves that off)"
  fi
  echo "  undo            skipper uninstall"
  echo
  if [ "$YES" = 0 ] && [ ! -f "$DEST/VERSION" ] && have_tty; then
    said=0; ask "Go ahead?" || said=$?
    if [ "$said" = 2 ]; then echo "no answer, so nothing was installed. run it again, or add --yes to skip the question" >&2; exit 4; fi
    if [ "$said" != 0 ]; then echo "OK, nothing was installed. (the download is in $SRC: read it, or delete it)"; exit 0; fi
    if [ "$AUTOSTART" = 1 ] && ! ask "Open Skipper by itself every time this Pi starts? (say no if the Pi also does other things on this screen)"; then
      AUTOSTART=0
    fi
    echo
  fi
fi

# every first install / re-install is logged, so a failure can be read back later (an agent's output gets cut off)
if [ "$UPDATE" = 0 ]; then
  LOG="$HOME/.local/state/adswap/install.log"
  mkdir -p "$(dirname "$LOG")"
  echo "== install $(date -Is) $*" >> "$LOG"
  exec > >(tee -a "$LOG") 2>&1
fi

# step LABEL CMD...: run a noisy command with its output in the log only, and one line on the screen. if it fails, show
# the end of what it said. updates and image builds have no one watching: they keep the full output.
step() {
  local label="$1" t0=$SECONDS out rc=0; shift
  if [ "$UPDATE" = 1 ] || [ "${SKIPPER_IMAGE_BUILD:-0}" = 1 ]; then echo "== $label"; "$@"; return; fi
  echo "  ...  $label"
  out="$(mktemp)"
  "$@" >"$out" 2>&1 || rc=$?
  cat "$out" >> "$LOG"
  if [ "$rc" = 0 ]; then
    echo "  ok   $label ($((SECONDS - t0)) s)"
  else
    tail -n 25 "$out" | sed 's/^/       /'
    echo "  FAIL $label. the whole output is in $LOG" >&2
  fi
  rm -f "$out"
  return "$rc"
}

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

if [ "$UPDATE" = 1 ]; then
  :   # unattended: no sudo. a release that needs a new apt package says so in its notes
elif [ "${#apt_missing[@]}" = 0 ]; then
  echo "  ok   system packages: all here already, no sudo needed"
elif command -v apt-get >/dev/null; then
  echo "  ...  adding with sudo apt-get install: ${apt_missing[*]}"
  # the password question first, on its own line, so it can't get lost in apt's output
  sudo -n true 2>/dev/null || sudo -v
  # --no-remove: never takes someone's other software out to make room
  if ! step "system packages" sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove "${apt_missing[@]}"; then
    echo "  the package lists may be out of date: refreshing them and trying once more"
    step "package lists" sudo apt-get update
    step "system packages" sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove "${apt_missing[@]}"
  fi
  # what skipper added, so uninstall can offer to take out exactly that
  mkdir -p "$CONF"
  printf '%s\n' "${apt_missing[@]}" >> "$CONF/apt-added"
  sort -u -o "$CONF/apt-added" "$CONF/apt-added"
else
  echo "no apt-get: install these yourself if needed: ${apt_missing[*]}" >&2
fi

echo "  ok   copying Skipper to $DEST"
mkdir -p "$DEST/model" "$DEST/assets" "$CONF"
printf '%s\n' "$SRC" > "$CONF/src"   # so uninstall can find the download
# the units as this box got them last time, to tell what someone changed in theirs from what we change (put_units). boxes
# from before that was kept: their copies are about to be replaced, so keep them now
if [ -d "$DEST/systemd" ] && [ ! -d "$DEST/systemd/.installed" ]; then
  mkdir "$DEST/systemd/.installed"
  cp "$DEST"/systemd/adswap-*.service "$DEST"/systemd/adswap-*.timer "$DEST/systemd/.installed/" 2>/dev/null || true
fi
# pi/ contents become the box layout the systemd units expect (adswap/, scripts/, systemd/, run_queue.sh ...)
(cd "$SRC/pi" && tar --exclude='__pycache__' --exclude='assets/*.jpg' -cf - .) | (cd "$DEST" && tar -xf -)
# the box gets the locked list: exact versions, and pip refuses a file whose sha256 differs
cp "$SRC/requirements.lock" "$DEST/requirements.txt"
cp "$SRC/LICENSE" "$SRC/THIRD_PARTY.md" "$DEST/"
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
  if [ "$PLAYER" = 1 ]; then
    python3 -m venv --system-site-packages "$DEST/.venv"   # cover.py uses the apt python3-gi
  else
    python3 -m venv "$DEST/.venv"
  fi
fi
step "Python packages (exact versions, checksums verified)" \
  "$DEST/.venv/bin/pip" install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary :all: -r "$DEST/requirements.txt"
"$DEST/.venv/bin/python" -c "import numpy, onnxruntime, cv2"

# the picture shown during breaks: a default one unless you already put your own there.
# an older default (listed by sha256) counts as "not your own" and is upgraded to the current one.
cp "$SRC/pi/assets/default-cover.jpg" "$DEST/assets/default-cover.jpg"
OLD_DEFAULT_COVERS="515d901a7a8efd88aa6c14f169e0808151e6e59d213307c11554f016680e2cc5"
cover_sum=""
[ -f "$DEST/assets/nature.jpg" ] && cover_sum="$(sha256sum "$DEST/assets/nature.jpg" | cut -d' ' -f1)"
if [ -z "$cover_sum" ] || [[ " $OLD_DEFAULT_COVERS " == *" $cover_sum "* ]]; then
  cp "$SRC/pi/assets/default-cover.jpg" "$DEST/assets/nature.jpg"
fi

if [ "$CEC" = 1 ]; then
  sudo usermod -aG video "$USER"
  # system units ship with user `pi` and /home/pi: point them at this user and folder
  for u in "$DEST/systemd/adswap-nature.service" "$DEST/systemd/adswap-live-cec.service.example"; do
    sed -i "s|/home/pi/adswap-box|$DEST|g; s|^User=pi$|User=$USER|" "$u"
  done
  echo "added $USER to the video group: log out and back in for it to take effect"
fi

# copy units into place. flags and settings someone changed in theirs stay (adswap/units.py). it also points them at the
# desktop session's runtime dir, which is /run/user/<your uid>
put_units() { PYTHONPATH="$SRC/pi" python3 -m adswap.units --box "$DEST" --uid "$(id -u)" "$@"; }

if [ "$UNITS" = 1 ]; then
  put_units adswap-{chromium,live,queue,remote}.service
  systemctl --user daemon-reload || true
  [ "$ENABLE" = 1 ] || echo "user units copied; enable them as described in $DEST/systemd/README.md"
  if [ "$AUTOUPDATE" = 1 ]; then
    put_units adswap-update.{service,timer}
    systemctl --user daemon-reload || true
    if systemctl --user enable --now adswap-update.timer 2>/dev/null; then
      echo "  ok   automatic updates, around 2 am Pacific / 5 am Eastern (turn off: touch ~/.config/skipper/no-auto-update)"
    else
      echo "could not enable automatic updates: run 'systemctl --user enable --now adswap-update.timer' from the desktop" >&2
    fi
  fi
fi

# --enable: chromium + skipper on now and (unless --no-autostart) every time the desktop starts
if [ "$ENABLE" = 1 ]; then
  # a choice made earlier (`skipper autostart off`) survives a re-install
  [ -e "$CONF/no-autostart" ] && AUTOSTART=0
  if [ "$AUTOSTART" = 1 ]; then a=on; else a=off; fi
  "$DEST/skipper" autostart "$a" | sed 's/^/  ok   /' \
    || echo "could not set up starting by itself (no desktop session for this user?): 'skipper doctor' says what to do" >&2
  if systemctl --user restart adswap-live.service; then   # pulls in chromium (Wants=)
    echo "  ok   started: the TV should show YouTube TV in a few seconds"
  else
    echo "could not start skipper yet: 'skipper doctor' says why" >&2
  fi
  # `skipper` on the PATH (~/.local/bin is on raspberry pi os' PATH once it exists, from the next login)
  mkdir -p "$HOME/.local/bin"
  ln -sf "$DEST/skipper" "$HOME/.local/bin/skipper"
  # and in the desktop's menu, so opening and closing it needs no terminal
  mkdir -p "$HOME/.local/share/applications"
  cat > "$HOME/.local/share/applications/skipper.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Skipper
Comment=YouTube TV with the commercial breaks covered
Exec="$DEST/skipper" open
Icon=$DEST/assets/skipper.svg
Categories=AudioVideo;Video;TV;
Actions=quit;

[Desktop Action quit]
Name=Close Skipper
Exec="$DEST/skipper" quit
EOF
fi

if [ "$UPDATE" = 1 ] && [ -d "$HOME/.config/systemd/user" ]; then
  # refresh the units this box already has (a release may change their flags). units it doesn't have stay off.
  put_units --present
  systemctl --user daemon-reload || true
  systemctl --user try-restart adswap-update.timer || true    # a changed hour counts from tonight
fi
if [ "$UPDATE" = 1 ]; then
  # with the flags this box runs: do the new models still tell an ad from the rest? if not, the updater rolls back
  PYTHONPATH="$DEST" "$DEST/.venv/bin/python" -m adswap.doctor --models-only || { echo "the new version doesn't recognize ads on this box" >&2; exit 1; }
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
  mkdir -p "$HOME/.config/skipper"
  (umask 077; printf '%s\n' "$HEARTBEAT" > "$HOME/.config/skipper/heartbeat.url")
  put_units adswap-heartbeat.{service,timer}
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
  echo "== checking everything end to end (skipper doctor)"
  set +e; "$DEST/skipper" doctor; rc=$?
  echo
  if [ "$rc" = 2 ] && [ "$YES" = 0 ] && have_tty; then
    # someone is here: wait with them, then show them what they just got
    echo "Your turn: sign in to YouTube TV on the TV, with this Pi's keyboard and mouse. You do this once."
    echo "I'll notice when you're done. (ctrl-c is fine too: Skipper is installed, and works as soon as you've signed in.)"
    echo
    "$DEST/skipper" signin; rc=$?
    echo
    [ "$rc" = 0 ] && "$DEST/skipper" demo
  fi
  set -e
  case "$rc" in
    0) echo "Done. Pick a game on the TV, and Skipper takes it from there." ;;
    2) echo "Almost done: sign in to YouTube TV on the TV (once). Then run: skipper demo" ;;
    *) echo "Installed, but something needs fixing: see the fix lines above, then run: skipper doctor" ;;
  esac
  echo
  echo "  skipper demo            see what a commercial break looks like now"
  echo "  skipper picture FILE    your own picture over the ads"
  echo "  skipper quit | open     close it when you want the screen back, and open it again"
  echo "  skipper uninstall       take it off this Pi"
  echo "  skipper help            everything else"
  command -v skipper >/dev/null || echo "  (a new terminal finds the skipper command. in this one: $DEST/skipper)"
  exit 0   # the install itself worked; the doctor's verdict is for the next step
elif [ "$UPDATE" = 0 ]; then
  echo "next: a dry run on a recording, see pi/README.md section 3"
fi
