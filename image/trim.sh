#!/bin/bash
# take the desktop apps a tv box never opens off the image (about 260 MB of the download): the pdf guide, wallpapers, the
# card writer, a speech model, vlc, the printer and programming tools, and two remote desktops nobody turned on.
# runs inside the image, called by provision.sh. never takes anything skipper or the desktop needs: if apt would remove
# one package that isn't on this list, nothing is removed and the build goes on with a bigger image.
set -euo pipefail
DROP="rpi-userguide rpd-wallpaper rpd-wallpaper-trixie rpi-imager pocketsphinx-en-us
  vlc vlc-l10n vlc-plugin-base realvnc-vnc-server rpi-connect rpi-firefox-mods
  hplip hplip-data openocd geany geany-common thonny mypy python3-mypy mkvtoolnix gdb"

have=()
for p in $DROP; do
  dpkg-query -W -f='${db:Status-Abbrev}' "$p" 2>/dev/null | grep -q '^ii' && have+=("$p")
done
[ ${#have[@]} -gt 0 ] || { echo "nothing to trim"; exit 0; }
plan="$(apt-get -s purge "${have[@]}" | awk '/^(Purg|Remv) / {sub(/:.*/, "", $2); print $2}')" \
  || { echo "warning: apt can't plan the trim; keeping every package" >&2; exit 0; }
more="$(grep -vxF -f <(printf '%s\n' "${have[@]}") <<< "$plan" || true)"
if [ -z "$plan" ] || [ -n "$more" ]; then
  echo "warning: trimming would also remove: $(echo $more). keeping every package" >&2; exit 0
fi
before="$(df --output=used -k / | tail -1)"
apt-get purge -y "${have[@]}" >/dev/null      # no autoremove: that could take parts of the desktop with it
echo "trimmed ${#have[@]} packages, $(( (before - $(df --output=used -k / | tail -1)) / 1024 )) MB: ${have[*]}"
