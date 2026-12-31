#!/bin/bash
# build the skipper sd card image: the official raspberry pi os (64-bit, desktop) with skipper preinstalled and the
# first-boot setup from image/rootfs. run by .github/workflows/release.yml (and image.yml for test builds) on a native
# arm64 runner; works on any 64-bit arm linux box with root, or on x86 with qemu-user-static (much slower).
#   sudo image/build.sh SKIPPER_TARBALL [OUTDIR]
# writes OUTDIR/skipper-rpi.img.xz and OUTDIR/skipper-rpi.img.xz.sha256 (default OUTDIR: dist).
# base image: BASE_URL (default: raspberry pi's "latest 64-bit desktop" link) checked against BASE_SHA256, or, when
# that's not given, against the .sha256 file raspberry pi publishes next to it. the one used goes in the build log
# and in the image at /etc/skipper-image.
# needs: curl xz-utils parted fdisk e2fsprogs util-linux (losetup), and qemu-user-static + binfmt off arm64.
set -euo pipefail
TARBALL="$(realpath "${1:?usage: sudo image/build.sh SKIPPER_TARBALL [OUTDIR]}")"
OUT="${2:-dist}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
BASE_URL="${BASE_URL:-https://downloads.raspberrypi.com/raspios_arm64_latest}"
BASE_SHA256="${BASE_SHA256:-}"
GROW_MB="${GROW_MB:-4096}"        # room for the build (apt, pip); trimmed off at the end
HEADROOM_MB="${HEADROOM_MB:-768}" # free space left in the image (the pi grows the filesystem to the card on first boot)
NAME=skipper-rpi.img

[ "$(id -u)" = 0 ] || { echo "run as root (sudo): it mounts the image" >&2; exit 1; }
[ -f "$TARBALL" ] || { echo "no such tarball: $TARBALL" >&2; exit 2; }
for c in curl xz parted sfdisk losetup e2fsck resize2fs dumpe2fs chroot; do
  command -v $c >/dev/null || { echo "missing tool: $c" >&2; exit 1; }
done
if [ "$(uname -m)" != aarch64 ] && [ ! -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ]; then
  echo "not an arm64 machine and no qemu-aarch64 binfmt: install qemu-user-static (or build on an arm64 runner)" >&2; exit 1
fi
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
WORK="${WORK:-$OUT/.work}"; mkdir -p "$WORK"
MNT="$WORK/root"; LOOP=""

cleanup() {
  set +e
  if [ -d "$MNT" ]; then
    for m in boot/firmware boot dev/pts dev/shm dev proc sys run tmp; do mountpoint -q "$MNT/$m" && umount -l "$MNT/$m"; done
    mountpoint -q "$MNT" && umount -l "$MNT"
  fi
  [ -n "$LOOP" ] && losetup -d "$LOOP" 2>/dev/null
}
trap cleanup EXIT

echo "== base image"
real_url="$(curl -fsSIL -o /dev/null -w '%{url_effective}' "$BASE_URL")"
echo "url: $real_url"
if [ -z "$BASE_SHA256" ]; then
  BASE_SHA256="$(curl -fsSL "$real_url.sha256" | awk '{print $1}')"
  echo "sha256 (from raspberry pi's $real_url.sha256): $BASE_SHA256"
fi
[[ "$BASE_SHA256" =~ ^[0-9a-f]{64}$ ]] || { echo "no usable sha256 for the base image" >&2; exit 1; }
base="$WORK/$(basename "$real_url")"
if [ ! -f "$base" ]; then
  curl -fL --retry 3 -o "$base.part" "$real_url"
  mv "$base.part" "$base"
fi
echo "$BASE_SHA256  $base" | sha256sum -c -
img="$WORK/$NAME"
case "$base" in
  *.xz) xz -dc -T0 "$base" > "$img" ;;
  *.zip) unzip -p "$base" > "$img" ;;
  *) cp "$base" "$img" ;;
esac
rm -f "$base"     # disk space on the runner

echo "== grow by $GROW_MB MB"
truncate -s +"${GROW_MB}M" "$img"
parted -s "$img" resizepart 2 100%
LOOP="$(losetup -fP --show "$img")"
partprobe "$LOOP" 2>/dev/null || true; sleep 1
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]
resize2fs "${LOOP}p2"

echo "== mount"
mkdir -p "$MNT"
mount "${LOOP}p2" "$MNT"
boot="$MNT/boot/firmware"; [ -d "$boot" ] || boot="$MNT/boot"
mount "${LOOP}p1" "$boot"
mount --bind /dev "$MNT/dev"; mount --bind /dev/pts "$MNT/dev/pts"; mount -t tmpfs shm "$MNT/dev/shm"
mount -t proc proc "$MNT/proc"; mount -t sysfs sys "$MNT/sys"; mount -t tmpfs run "$MNT/run"
# the image's /tmp may be a small tmpfs on the pi but here it's just a folder

# network for apt and pip inside; nothing starts services inside
mv "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.skipper-orig" 2>/dev/null || true
cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"; chmod 755 "$MNT/usr/sbin/policy-rc.d"
preload=""
if [ -f "$MNT/etc/ld.so.preload" ]; then preload=1; mv "$MNT/etc/ld.so.preload" "$MNT/etc/ld.so.preload.skipper"; fi

echo "== provision"
stage="$MNT/tmp/skipper-image"
rm -rf "$stage"; mkdir -p "$stage/fonts"
cp -a "$HERE/provision.sh" "$HERE/trim.sh" "$HERE/rootfs" "$stage/"
cp "$ROOT"/site/fonts/*.woff2 "$ROOT"/site/fonts/LICENSE-*.txt "$stage/fonts/"
cp "$TARBALL" "$stage/skipper.tar.gz"
chroot "$MNT" /bin/bash /tmp/skipper-image/provision.sh

version="$(head -n1 "$MNT/home/skipper/adswap-box/VERSION")"
{ echo "skipper $version"; echo "built $(date -u +%Y-%m-%dT%H:%M:%SZ)"; echo "base $real_url"; echo "base_sha256 $BASE_SHA256"; } \
  > "$MNT/etc/skipper-image"
cat "$MNT/etc/skipper-image"

echo "== unmount"
rm -rf "$stage" "$MNT/usr/sbin/policy-rc.d"
rm -f "$MNT/etc/resolv.conf"
mv "$MNT/etc/resolv.conf.skipper-orig" "$MNT/etc/resolv.conf" 2>/dev/null || true
[ -n "$preload" ] && mv "$MNT/etc/ld.so.preload.skipper" "$MNT/etc/ld.so.preload"
fstrim -v "$MNT" 2>/dev/null || true
cleanup; LOOP=""

echo "== shrink to the files + $HEADROOM_MB MB"
LOOP="$(losetup -fP --show "$img")"; partprobe "$LOOP" 2>/dev/null || true; sleep 1
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]
resize2fs -M "${LOOP}p2"
bs="$(dumpe2fs -h "${LOOP}p2" 2>/dev/null | awk -F: '/^Block size/ {gsub(/ /,"",$2); print $2}')"
blocks="$(dumpe2fs -h "${LOOP}p2" 2>/dev/null | awk -F: '/^Block count/ {gsub(/ /,"",$2); print $2}')"
want_k=$(( blocks * bs / 1024 + HEADROOM_MB * 1024 ))
resize2fs "${LOOP}p2" "${want_k}K"
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]
losetup -d "$LOOP"; LOOP=""
start="$(partx -g -o START -n 2 "$img" | tr -d ' ')"
[[ "$start" =~ ^[0-9]+$ ]] || { echo "can't read where partition 2 starts" >&2; exit 1; }
sectors=$(( (want_k * 1024 + 511) / 512 + 2048 ))     # + 1 MB slack
echo ",$sectors" | sfdisk -N 2 --no-reread -q "$img"
truncate -s $(( (start + sectors) * 512 )) "$img"
echo "image: $(du -h --apparent-size "$img" | cut -f1)"

echo "== compress"
# -9: about 7% smaller than -6 (measured), the same setting raspberry pi uses for its own images
xz -T0 -9 -f -c "$img" > "$OUT/$NAME.xz"
rm -f "$img"
(cd "$OUT" && sha256sum "$NAME.xz" > "$NAME.xz.sha256")
size=$(stat -c %s "$OUT/$NAME.xz")
echo "built $OUT/$NAME.xz ($(( size / 1024 / 1024 )) MB), skipper $version"
cat "$OUT/$NAME.xz.sha256"
# a github release asset can't be over 2 GiB
[ "$size" -lt $(( 2 * 1024 * 1024 * 1024 - 1024 * 1024 )) ] || { echo "image is over github's 2 GiB asset limit" >&2; exit 1; }
