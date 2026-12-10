#!/usr/bin/env bash
# build the release files for a tag: skipper-<tag>.tar.gz, skipper.tar.gz (same bytes; the site links to it through
# github's releases/latest/download/ url) and SHA256SUMS. run by .github/workflows/release.yml; works locally too.
# usage: tools/build_release.sh v1.2.3 [OUTDIR]
set -euo pipefail
TAG="${1:?usage: tools/build_release.sh vX.Y.Z [OUTDIR]}"
OUT="${2:-dist}"
[[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "tag must look like v1.2.3, got $TAG" >&2; exit 2; }
ROOT="$(git rev-parse --show-toplevel)"
git -C "$ROOT" rev-parse -q --verify "refs/tags/$TAG" >/dev/null || { echo "no tag $TAG" >&2; exit 2; }
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
name="skipper-$TAG"
git -C "$ROOT" archive --format=tar --prefix="$name/" "$TAG" | tar -xf - -C "$work"
echo "$TAG" > "$work/$name/VERSION"
# fixed owner, order and times so the same tag always gives the same bytes
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime="@$(git -C "$ROOT" log -1 --format=%ct "$TAG")" \
    -C "$work" -cf - "$name" | gzip -n -9 > "$OUT/$name.tar.gz"
cp "$OUT/$name.tar.gz" "$OUT/skipper.tar.gz"
(cd "$OUT" && sha256sum "$name.tar.gz" skipper.tar.gz > SHA256SUMS)
echo "built $OUT/$name.tar.gz ($(du -k "$OUT/$name.tar.gz" | cut -f1) KB)"
cat "$OUT/SHA256SUMS"
