#!/bin/bash
# runs INSIDE the raspberry pi os root filesystem (chroot, as root), called by image/build.sh. turns the official
# desktop image into a skipper box: user `skipper` with desktop autologin, skipper installed by its own install.sh
# (player mode + nightly automatic updates), and the first-boot setup (image/rootfs/) in place.
# expects: /tmp/skipper-image/ = the image/ folder, /tmp/skipper-image/skipper.tar.gz = the release tarball.
# nothing secret is created here: no password (the account is locked until first boot), no ssh host keys, no tokens.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 LANG=C.UTF-8
IMG=/tmp/skipper-image
U=skipper
H=/home/$U

say() { printf '\n== %s\n' "$*"; }

say "base image"
. /etc/os-release && echo "$PRETTY_NAME"; uname -m
echo "users: $(getent passwd | awk -F: '$3>=1000 && $3<60000 {printf "%s(%s) ", $1, $3}')"
# what the base does on its own first boot (for the build log: raspberry pi changes this between releases)
boot=/boot/firmware; [ -d $boot ] || boot=/boot
echo "cmdline: $(cat $boot/cmdline.txt 2>/dev/null)"
# shellcheck disable=SC2010
echo "boot files: $(ls "$boot" 2>/dev/null | grep -vE '\.(dtb|dat|elf|bin)$|^overlays$' | tr '\n' ' ')"
echo "autostart: $(ls /etc/xdg/autostart | tr '\n' ' ')"
for f in $boot/user-data $boot/network-config $boot/meta-data /etc/cloud/cloud.cfg /etc/cloud/cloud.cfg.d/*.cfg; do
  [ -f "$f" ] && { echo "--- $f"; grep -vE '^\s*(#|$)' "$f" | head -60 || true; }
done
dpkg -l piwiz userconf-pi cloud-init rpi-cloud-init-mods 2>/dev/null | awk '/^ii/ {print "pkg: " $2 " " $3}'
systemctl list-unit-files --state=enabled 2>/dev/null | grep -iE 'cloud|userconf|first|resize|regenerate|wizard' || true

say "user $U (uid 1000), no first-boot wizard"
# the desktop image asks for a user, a password and wi-fi on first boot (piwiz, as rpi-first-boot-wizard).
# skipper's own setup replaces all of that, without a keyboard.
if id rpi-first-boot-wizard >/dev/null 2>&1; then userdel -r -f rpi-first-boot-wizard 2>/dev/null || true; fi
rm -f /etc/sudoers.d/*wiz* /etc/xdg/autostart/piwiz.desktop
apt-get purge -y piwiz >/dev/null 2>&1 || true
systemctl disable userconfig.service >/dev/null 2>&1 || true
rm -f /etc/systemd/system/multi-user.target.wants/userconfig.service
existing="$(getent passwd 1000 | cut -d: -f1 || true)"
if [ -n "$existing" ] && [ "$existing" != "$U" ]; then
  usermod -l "$U" -d "$H" -m -c Skipper "$existing"
  groupmod -n "$U" "$(id -gn "$U")" 2>/dev/null || true
elif [ -z "$existing" ]; then
  useradd -m -u 1000 -U -s /bin/bash -c Skipper "$U"
fi
# raspberry pi os ships its placeholder user with /usr/sbin/nologin as the shell (its first-boot wizard, removed here,
# is what sets a real one). with nologin, lightdm's pam rules refuse the desktop autologin and the tv stays on a
# blinking cursor; ssh is refused too.
usermod -s /bin/bash "$U"
passwd -l "$U" >/dev/null       # no password at all until first boot makes this box's own
for g in adm dialout cdrom sudo audio video plugdev games users input render netdev gpio i2c spi lpadmin bluetooth; do
  getent group "$g" >/dev/null && usermod -aG "$g" "$U"
done
# raspberry pi os (trixie) also runs cloud-init on first boot: it would make a passwordless-sudo user `pi` again
# (system_info.default_user) and reset the hostname on every boot (preserve_hostname: false). skipper's first boot
# does the hostname, password and ssh keys itself, so cloud-init stays off. (raspberry pi imager's "os
# customisation" is cloud-init too: on this image, skip it.)
# the wizard's ssh leftovers: a banner that says "SSH may not work until a valid user has been set up"
rm -f /etc/ssh/sshd_config.d/rename_user.conf
if [ -d /etc/cloud ]; then touch /etc/cloud/cloud-init.disabled; echo "cloud-init: off"; fi
# raspberry pi os lets the first user sudo without a password. here sudo asks for this box's own password.
rm -f /etc/sudoers.d/010_pi-nopasswd

say "packages"
apt-get update
# player mode (what install.sh --player installs too), the setup page's qr codes and devtools client, the tv card's font,
# networkmanager's hotspot (dnsmasq-base), mdns (skipper-xxxx.local), ssh
apt-get install -y --no-install-recommends \
  python3-venv python3-gi gir1.2-gtklayershell-0.1 fonts-inter chromium wlr-randr wireplumber \
  python3-qrcode python3-websocket python3-nacl network-manager dnsmasq-base avahi-daemon openssh-server rfkill iw

say "skipper ($(tar -xzOf $IMG/skipper.tar.gz --wildcards '*/VERSION' 2>/dev/null || echo 'no VERSION file'))"
install -d -o $U -g $U "$H/skipper-src"
tar -xzf $IMG/skipper.tar.gz -C "$H/skipper-src" --strip-components=1
chown -R $U:$U "$H/skipper-src"
# install.sh asks sudo for its apt step: allowed without a password for this build only
echo "$U ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/zz-skipper-image-build
chmod 440 /etc/sudoers.d/zz-skipper-image-build
# SKIPPER_IMAGE_BUILD=1: install.sh's preflight skips what only a running box has (desktop session, pi model, tty)
runuser -u $U -- env -i HOME="$H" USER=$U LOGNAME=$U PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
  SKIPPER_IMAGE_BUILD=1 bash -c 'cd ~/skipper-src && ./install.sh --player --systemd'
rm -f /etc/sudoers.d/zz-skipper-image-build
for f in model/model.npz model/model_ctx.npz model/model_fast.npz model/mobilenet_v3_small.onnx assets/nature.jpg .venv/bin/python VERSION; do
  [ -e "$H/adswap-box/$f" ] || { echo "install.sh left out ~/adswap-box/$f" >&2; exit 1; }
done
runuser -u $U -- "$H/adswap-box/.venv/bin/python" -c "import numpy, onnxruntime, cv2, websocket, gi; print('runtime imports ok')"

say "units: automatic updates on now; skipper itself once setup is done"
# systemctl --user can't run in a chroot: link what it would. adswap-chromium/live/remote are enabled by the setup
# when the wi-fi works (skipper_setup.py, Units.to_signin), so the tv shows the setup screen until then.
UD="$H/.config/systemd/user"
for u in adswap-update.timer adswap-chromium.service adswap-live.service adswap-remote.service; do
  [ -f "$UD/$u" ] || { echo "install.sh --systemd didn't copy $u" >&2; exit 1; }
done
install -d -o $U -g $U "$UD/timers.target.wants"
ln -sf ../adswap-update.timer "$UD/timers.target.wants/adswap-update.timer"
chown -h $U:$U "$UD/timers.target.wants/adswap-update.timer"

say "hardening (what install.sh --harden does, without the live-system calls)"
mkdir -p /var/log/journal /etc/systemd/journald.conf.d /etc/systemd/system.conf.d /var/lib/systemd/linger
printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\n' > /etc/systemd/journald.conf.d/skipper.conf
printf '[Manager]\nRuntimeWatchdogSec=15\nRebootWatchdogSec=2min\n' > /etc/systemd/system.conf.d/skipper-watchdog.conf
touch /var/lib/systemd/linger/$U        # = loginctl enable-linger: the user units run without anyone logging in

say "first-boot setup"
chown -R root:root $IMG/rootfs     # cp -a keeps owners, and the checkout belongs to the build machine's user
cp -a $IMG/rootfs/. /
install -d /usr/local/lib/skipper-setup/web/fonts
for f in Inter-Regular Inter-Medium Inter-SemiBold Inter-Bold InterDisplay-ExtraBold JetBrainsMono-Regular JetBrainsMono-SemiBold; do
  cp "$IMG/fonts/$f.woff2" /usr/local/lib/skipper-setup/web/fonts/    # the site's fonts (OFL), staged by build.sh
done
cp "$IMG"/fonts/LICENSE-*.txt /usr/local/lib/skipper-setup/web/fonts/
chown -R root:root /usr/local/lib/skipper-setup /etc/systemd/system/skipper-*.service /etc/systemd/user/skipper-*.service \
  /etc/xdg/autostart/skipper-session.desktop /etc/NetworkManager/dnsmasq-shared.d/skipper-captive.conf
systemctl enable skipper-firstboot.service skipper-setup.service ssh.service NetworkManager.service avahi-daemon.service
systemctl set-default graphical.target
python3 -c "import qrcode, websocket, nacl.secret; print('setup deps ok')"
python3 -m py_compile /usr/local/lib/skipper-setup/skipper_setup.py /usr/local/lib/skipper-setup/card.py \
  /usr/local/lib/skipper-setup/tvkeys.py /usr/local/lib/skipper-setup/tvpointer.py
python3 -c "import gi; gi.require_version('GtkLayerShell', '0.1')"   # the tv card draws with the system python

say "desktop: log in as $U by itself, wi-fi country US, no screen blanking"
SUDO_USER=$U USER=$U raspi-config nonint do_boot_behaviour B4 >/dev/null 2>&1 || true
if [ -f /etc/lightdm/lightdm.conf ]; then
  if grep -qE '^#?autologin-user=' /etc/lightdm/lightdm.conf; then
    sed -i -E "s/^#?autologin-user=.*/autologin-user=$U/" /etc/lightdm/lightdm.conf
  else
    sed -i "/^\[Seat:\*\]/a autologin-user=$U" /etc/lightdm/lightdm.conf
  fi
  grep -E '^(autologin-user|autologin-session|user-session)=' /etc/lightdm/lightdm.conf || true
else
  echo "warning: no /etc/lightdm/lightdm.conf; desktop autologin not configured" >&2
fi
# the setup screen needs this login: stop the build rather than ship an image that boots to a blinking cursor
shell="$(getent passwd "$U" | cut -d: -f7)"
[ "$shell" = /bin/bash ] || { echo "user $U has login shell '$shell': the desktop autologin would be refused" >&2; exit 1; }
raspi-config nonint do_wifi_country US >/dev/null 2>&1 || true
raspi-config nonint do_blanking 1 >/dev/null 2>&1 || true

say "clean up: nothing from the build machine, nothing shared between boxes"
rm -f /etc/ssh/ssh_host_*                       # made on each box at first boot (firstboot)
: > /etc/machine-id; rm -f /var/lib/dbus/machine-id /var/lib/systemd/random-seed
rm -rf "$H/.cache" /root/.cache "$H/adswap-box/.onnx-build" "$H/.bash_history" /root/.bash_history
rm -f "$H/.config/skipper/github.token"         # public repo: the updater needs no token
rm -rf "$H/.local/state/adswap"                 # the install log of the build
rm -rf /var/lib/skipper
apt-get clean
rm -rf /var/lib/apt/lists/* /var/tmp/*
find /tmp -mindepth 1 -maxdepth 1 ! -name skipper-image -exec rm -rf {} +   # build.sh removes skipper-image
chown -R $U:$U "$H"

say "done"
echo "skipper $(cat "$H/adswap-box/VERSION") on $(. /etc/os-release && echo "$PRETTY_NAME")"
du -sh "$H/adswap-box" 2>/dev/null || true
