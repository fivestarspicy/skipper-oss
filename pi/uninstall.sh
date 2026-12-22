#!/usr/bin/env bash
# take skipper off this pi: `skipper uninstall`, or ./install.sh --uninstall. works even if the install is broken.
#   --yes          don't ask first
#   --keep-login   keep the YouTube TV sign-in (~/.config/adswap-chromium), for a later re-install
#   --packages     also apt-remove the system packages skipper added (only ones that weren't there before)
#   --dry-run      only list what would be removed
# removes only what install.sh made. your own files, other programs and your usual browser are not touched. a cover
# picture you chose yourself is kept as ~/skipper-picture.jpg.
set -euo pipefail
: "${HOME:?}"

# in a function, called on the last line: this file deletes the folder it is in
main() {
local yes=0 keep_login=0 packages=0 dry=0 force=0
while [ $# -gt 0 ]; do
  case "$1" in
    -y|--yes) yes=1 ;;
    --keep-login) keep_login=1 ;;
    --packages) packages=1 ;;
    --dry-run) dry=1 ;;
    --force) force=1 ;;
    -h|--help) sed -n '2,/^set /{/^#/p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; return 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; return 2 ;;
  esac
  shift
done
[ "$(id -u)" != 0 ] || { echo "run this as the user Skipper was installed for, not with sudo" >&2; return 2; }

local cache here box conf state login units apps src f p u a
here="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
box="${ADSWAP_HOME:-$HOME/adswap-box}"
# run from the installed copy: that folder is the box, wherever it is
if [ -f "$here/VERSION" ] && [ -f "$here/adswap/live.py" ]; then box="$here"; fi
conf="$HOME/.config/skipper"; state="$HOME/.local/state/adswap"; login="$HOME/.config/adswap-chromium"
units="$HOME/.config/systemd/user"; apps="$HOME/.local/share/applications/skipper.desktop"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
cd "$HOME"
local etc="${SKIPPER_ETC:-/etc}"   # only the tests set it: it is looked at, never written to

if [ -e "$etc/skipper-image" ] && [ "$force" = 0 ]; then
  echo "This card was made from the Skipper image, so Skipper is the whole system on it."
  echo "To use the Pi for something else, put a different card in, or flash this one with Raspberry Pi Imager."
  return 1
fi

# only ever delete a folder that is recognisably skipper's, never a git checkout
is_box() { [ "$1" != "$HOME" ] && [ "$1" != / ] && [ -f "$1/adswap/live.py" ] && [ -f "$1/VERSION" ] && [ ! -e "$1/.git" ]; }
is_src() { [ "$1" != "$HOME" ] && [ "$1" != / ] && [ -f "$1/install.sh" ] && [ -f "$1/pi/adswap/live.py" ] && [ ! -e "$1/.git" ]; }
src="$(head -n1 "$conf/src" 2>/dev/null || true)"; src="${src:-$HOME/skipper-src}"

local gone=()
if is_box "$box"; then gone+=("$box"); fi
for f in "$src" "$src.old"; do if is_src "$f"; then gone+=("$f"); fi; done
cache="$HOME/.cache/adswap-chromium"
for f in "$conf" "$state" "$cache" "$apps" "$units"/adswap-*; do if [ -e "$f" ]; then gone+=("$f"); fi; done
if [ "$keep_login" = 0 ] && [ -e "$login" ]; then gone+=("$login"); fi
if [ -L "$HOME/.local/bin/skipper" ]; then gone+=("$HOME/.local/bin/skipper"); fi
# packages skipper added, that are still installed
local added=()
if [ -f "$conf/apt-added" ]; then
  while read -r p; do
    if [ -n "$p" ] && [ "$(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null || true)" = installed ]; then added+=("$p"); fi
  done < "$conf/apt-added"
fi

if [ "${#gone[@]}" = 0 ]; then echo "Skipper isn't installed here: nothing to remove."; return 0; fi
echo "This removes Skipper, and only Skipper:"
for f in "${gone[@]}"; do echo "  $f"; done
if [ "$keep_login" = 0 ] && [ -e "$login" ]; then echo "(that includes the YouTube TV sign-in on this Pi. --keep-login keeps it)"; fi
if [ -e "$src/.git" ]; then echo "Your git checkout in $src stays."; fi
if [ "$dry" = 1 ]; then echo "(dry run: nothing was removed)"; return 0; fi
if [ "$yes" = 0 ]; then
  if ! { : </dev/tty; } 2>/dev/null; then echo "add --yes to go ahead (there is no terminal to ask on)" >&2; return 2; fi
  printf 'Go ahead? [y/N] ' >/dev/tty
  read -r a </dev/tty || a=""
  case "$a" in y|Y|yes|Yes|YES) ;; *) echo "OK, nothing was removed."; return 0 ;; esac
fi

# live before chromium: it takes the cover down and turns the sound back on when it stops
for u in adswap-update.timer adswap-heartbeat.timer adswap-live.service adswap-queue.service adswap-remote.service \
         adswap-update.service adswap-heartbeat.service adswap-chromium.service; do
  if [ -e "$units/$u" ]; then systemctl --user disable --now "$u" >/dev/null 2>&1 || true; fi
done
# still running (it would not stop)? then don't pull the files out from under it
for u in adswap-live.service adswap-chromium.service; do
  if systemctl --user is-active --quiet "$u" 2>/dev/null; then
    echo "$u is still running and would not stop: nothing was removed. Restart the Pi and try again." >&2; return 1
  fi
done
rm -f -- "${units:?}"/adswap-*.service "${units:?}"/adswap-*.timer
rm -f -- "${HOME:?}"/.local/share/systemd/timers/stamp-adswap-*.timer
systemctl --user daemon-reload >/dev/null 2>&1 || true
systemctl --user reset-failed 'adswap-*' >/dev/null 2>&1 || true
f="$HOME/.config/labwc/autostart"
if grep -qsxF 'systemctl --user start adswap-live.service &' "$f"; then
  # only our own line goes. an empty file left behind was made by skipper
  sed -i '\#^systemctl --user start adswap-live\.service &$#d' "$f"
  if [ ! -s "$f" ]; then rm -f -- "${f:?}"; fi
fi

if is_box "$box"; then
  if [ -f "$box/assets/default-cover.jpg" ] && [ -f "$box/assets/nature.jpg" ] && [ ! -e "$HOME/skipper-picture.jpg" ] \
     && ! cmp -s "$box/assets/nature.jpg" "$box/assets/default-cover.jpg"; then
    cp "$box/assets/nature.jpg" "$HOME/skipper-picture.jpg" && echo "your cover picture is now at ~/skipper-picture.jpg"
  fi
  rm -rf -- "${box:?}"
fi
if is_src "$src"; then rm -rf -- "${src:?}"; fi
if is_src "$src.old"; then rm -rf -- "${src:?}.old"; fi
rm -rf -- "${conf:?}" "${state:?}" "${cache:?}"
if [ "$keep_login" = 0 ]; then rm -rf -- "${login:?}"; fi
rm -f -- "${apps:?}"
if [ -L "$HOME/.local/bin/skipper" ]; then rm -f -- "${HOME:?}/.local/bin/skipper"; fi

echo
echo "Skipper is gone."
if [ "${#added[@]}" -gt 0 ]; then
  if [ "$packages" = 1 ]; then
    sudo apt-get remove "${added[@]}"
  else
    echo "These system packages were added for Skipper. They're harmless, and other programs may use them by now."
    echo "To remove them too: sudo apt remove ${added[*]}"
  fi
fi
for f in "$etc/systemd/journald.conf.d/skipper.conf" "$etc/systemd/system.conf.d/skipper-watchdog.conf"; do
  if [ -e "$f" ]; then echo "One system setting from Skipper is still there. To remove it: sudo rm $f"; fi
done
if command -v tailscale >/dev/null; then echo "Tailscale is still installed. If you only had it for Skipper: sudo tailscale logout, then sudo apt remove tailscale"; fi
echo "If the screen's resolution looks different, restart the Pi: Skipper ran it at 1080p."
}

main "$@"
