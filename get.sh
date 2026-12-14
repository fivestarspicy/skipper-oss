#!/usr/bin/env bash
# skipper in one command, on the raspberry pi (as your normal desktop user, not root):
#
#   curl -fsSL https://raw.githubusercontent.com/fivestarspicy/skipper-oss/main/get.sh | bash
#
# downloads the latest release to ~/skipper-src (or main, while there is no release yet) and runs
# ./install.sh --box there: checks the pi first, installs, starts youtube tv on the tv and runs the doctor.
# the only thing left after that is signing in to youtube tv on the tv, once.
#
# options go after `bash -s --`, and are passed to install.sh:
#   curl -fsSL .../get.sh | bash -s -- --check            only check this pi can run it (changes nothing)
#   curl -fsSL .../get.sh | bash -s -- --no-auto-update   install without nightly updates
# env: SKIPPER_SRC (default ~/skipper-src), SKIPPER_REF=main to install main even when there is a release.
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

# a git checkout stays a git checkout: update it instead of replacing it
if [ -d "$SRC/.git" ]; then
  say "== updating the git checkout in $SRC"
  git -C "$SRC" pull --ff-only || die "git pull failed in $SRC (local changes?). fix it there, or move it away and run this again"
  cd "$SRC" && exec ./install.sh --box "$@"
fi


tmp="$(mktemp -d "${TMPDIR:-/tmp}/skipper-get.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT

fetch() { curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 15 "$@"; }

if [ -z "$REF" ] && fetch -o "$tmp/skipper.tar.gz" "https://github.com/$REPO/releases/latest/download/skipper.tar.gz" 2>/dev/null; then
  # verify against the release's SHA256SUMS (the same check the nightly updater does)
  if fetch -o "$tmp/SHA256SUMS" "https://github.com/$REPO/releases/latest/download/SHA256SUMS" 2>/dev/null; then
    want="$(awk '$2 == "skipper.tar.gz" {print $1}' "$tmp/SHA256SUMS")"
    have="$(sha256sum "$tmp/skipper.tar.gz" | cut -d' ' -f1)"
    [ -n "$want" ] && [ "$want" = "$have" ] || die "the download doesn't match the release's SHA256SUMS; try again in a minute"
  fi
  what="the latest release"
else
  REF="${REF:-main}"
  # no release yet (or SKIPPER_REF set): the branch's source. the nightly updater moves it to the first real release.
  fetch -o "$tmp/skipper.tar.gz" "https://codeload.github.com/$REPO/tar.gz/refs/heads/$REF" \
    || die "could not download skipper ($REF) from github: check the network and try again"
  what="$REF (no release yet)"
fi

say "== unpacking $what into $SRC"
mkdir -p "$tmp/src"
tar -xzf "$tmp/skipper.tar.gz" -C "$tmp/src" --strip-components=1
[ -x "$tmp/src/install.sh" ] || die "the download has no install.sh: report this at https://github.com/$REPO/issues"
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
exec ./install.sh --box "$@"
}

main "$@"
