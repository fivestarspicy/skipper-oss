#!/usr/bin/env bash
# skipper in one command, on the raspberry pi (as your normal desktop user, not root):
#
#   curl -fsSL https://raw.githubusercontent.com/fivestarspicy/skipper-oss/main/get.sh | bash
#
# adds the skipper program to the system you already have. it doesn't erase or reinstall anything.
# this script only downloads: the latest release, checked against its published sha256, into ~/skipper-src. then it runs
# ./install.sh --box there, which checks the pi, says what it will do, and asks before doing it.
# rather look first? download the release yourself, read it, and run ./install.sh --box: that is all this does.
# take it off again: skipper uninstall
#
# the only thing left after that is signing in to youtube tv on the tv, once.
#
# options go after `bash -s --`, and are passed to install.sh:
#   curl -fsSL .../get.sh | bash -s -- --check            only check this pi can run it (changes nothing)
#   curl -fsSL .../get.sh | bash -s -- --no-auto-update   install without nightly updates
# env: SKIPPER_SRC (default ~/skipper-src), SKIPPER_REF=main to install the newest unreleased code (not checksummed).
set -euo pipefail

# all in a function, called on the last line: a download cut off half way runs nothing
main() {
REPO="fivestarspicy/skipper-oss"
SRC="${SKIPPER_SRC:-$HOME/skipper-src}"
REF="${SKIPPER_REF:-}"

say() { if [ -t 1 ]; then printf '\033[1m%s\033[0m\n' "$*"; else printf '%s\n' "$*"; fi; }
die() { printf 'skipper: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" != 0 ] || die "run this as your normal desktop user, not with sudo (the installer asks for sudo itself)"
command -v curl >/dev/null || die "curl not found: sudo apt install curl"
command -v tar >/dev/null || die "tar not found: sudo apt install tar"

# not a system you can add programs to? say so before downloading anything
if ! command -v apt-get >/dev/null; then
  os="$(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-}")" || os=""
  die "this needs Raspberry Pi OS (64-bit, with desktop), and this is ${os:-something else}. nothing was changed.
no need to wipe it: put Skipper on a spare microSD card (https://skipper.ad/#install, \"Start fresh\") and swap cards to watch."
fi
command -v python3 >/dev/null || die "python3 not found: sudo apt install python3"

# a git checkout stays a git checkout: update it instead of replacing it
if [ -d "$SRC/.git" ]; then
  say "== updating the git checkout in $SRC"
  git -C "$SRC" pull --ff-only || die "git pull failed in $SRC (local changes?). fix it there, or move it away and run this again"
  cd "$SRC" && exec bash ./install.sh --box "$@"
fi


tmp="$(mktemp -d "${TMPDIR:-/tmp}/skipper-get.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT

fetch() { curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 15 "$@"; }

if [ -z "$REF" ]; then
  base="https://github.com/$REPO/releases/latest/download"
  fetch -o "$tmp/skipper.tar.gz" "$base/skipper.tar.gz" || die "could not download skipper from github: check the network and try again"
  fetch -o "$tmp/SHA256SUMS" "$base/SHA256SUMS" || die "could not download the release's checksums, so nothing was installed: try again in a minute"
  # the same check the nightly updater does. no checksum, or a different one = stop
  want="$(awk '$2 == "skipper.tar.gz" {print $1}' "$tmp/SHA256SUMS")"
  have="$(sha256sum "$tmp/skipper.tar.gz" | cut -d' ' -f1)"
  { [ -n "$want" ] && [ "$want" = "$have" ]; } || die "the download doesn't match the release's SHA256SUMS, so nothing was installed: try again in a minute"
  what="the latest release (checksum ok)"
else
  fetch -o "$tmp/skipper.tar.gz" "https://codeload.github.com/$REPO/tar.gz/refs/heads/$REF" \
    || die "could not download skipper ($REF) from github: check the network and try again"
  what="$REF (unreleased code)"
fi

say "== unpacking $what into $SRC"
mkdir -p "$tmp/src"
tar -xzf "$tmp/skipper.tar.gz" -C "$tmp/src" --strip-components=1
[ -f "$tmp/src/install.sh" ] || die "the download has no install.sh: report this at https://github.com/$REPO/issues"
if [ ! -f "$tmp/src/VERSION" ]; then
  sha="$(fetch "https://api.github.com/repos/$REPO/commits/$REF" 2>/dev/null | sed -n 's/^  "sha": "\([0-9a-f]\{7\}\).*/\1/p' | head -n1)"
  echo "$REF-${sha:-unknown}" > "$tmp/src/VERSION"
fi
# swap in the new source; the previous one is kept once as $SRC.old (the box itself lives in ~/adswap-box)
if [ -e "$SRC" ]; then rm -rf "$SRC.old"; mv "$SRC" "$SRC.old"; fi
mkdir -p "$(dirname "$SRC")"
mv "$tmp/src" "$SRC"

rm -rf "$tmp"; trap - EXIT

cd "$SRC"
exec bash ./install.sh --box "$@"
}

main "$@"
