#!/usr/bin/env bash
# ship a new version of skipper in one command:
#   ./release.sh            next patch version (v0.1.0 -> v0.1.1)
#   ./release.sh minor      v0.1.1 -> v0.2.0
#   ./release.sh major      v0.2.0 -> v1.0.0
#   ./release.sh v0.3.0     exactly this version
# checks you're on an up-to-date, clean main, runs the tests, tags, and pushes the tag. github actions
# (.github/workflows/release.yml) runs the tests again, builds the tarball and publishes the release; boxes with
# automatic updates install it the next night between 4 and 5 am. -y skips the "ship it?" question.
set -euo pipefail
cd "$(dirname "$0")"
BUMP="patch"; YES=0
for a in "$@"; do
  case "$a" in
    -y|--yes) YES=1 ;;
    patch|minor|major|v[0-9]*.[0-9]*.[0-9]*) BUMP="$a" ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown argument: $a (see ./release.sh --help)" >&2; exit 2 ;;
  esac
done

branch="$(git rev-parse --abbrev-ref HEAD)"
[ "$branch" = main ] || { echo "release from main (you're on $branch)" >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "commit or stash your changes first" >&2; git status --short >&2; exit 1; }
git fetch -q --tags origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "main isn't the same as origin/main: pull/push first" >&2; exit 1; }

last="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | head -n1)"
if [[ "$BUMP" == v* ]]; then
  next="$BUMP"
else
  IFS=. read -r ma mi pa <<< "${last#v}"
  if [ -z "$last" ]; then next="v0.1.0"
  elif [ "$BUMP" = major ]; then next="v$((ma+1)).0.0"
  elif [ "$BUMP" = minor ]; then next="v$ma.$((mi+1)).0"
  else next="v$ma.$mi.$((pa+1))"; fi
fi
[[ "$next" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "bad version $next" >&2; exit 2; }
git rev-parse -q --verify "refs/tags/$next" >/dev/null && { echo "$next already exists" >&2; exit 1; }
if [ -n "$last" ] && [ "$(printf '%s\n%s\n' "$last" "$next" | sort -V | tail -n1)" != "$next" ]; then
  echo "$next is not newer than $last: boxes would never install it" >&2; exit 1
fi
if [ -n "$last" ] && [ "$(git rev-parse HEAD)" = "$(git rev-list -n1 "$last")" ]; then
  echo "nothing new since $last" >&2; exit 1
fi

echo "== tests"
py=python3; [ -x .venv/bin/python ] && py="$PWD/.venv/bin/python"
if "$py" -c "import pytest, numpy, cv2, onnxruntime" 2>/dev/null; then
  (cd pi && "$py" -m pytest -q tests)
else
  echo "test deps not installed here (see README: Tests); github will still run the tests before publishing" >&2
fi

echo
echo "changes since ${last:-the start}:"
git log --oneline --no-merges ${last:+"$last"..HEAD} | head -n 30
echo
if [ "$YES" != 1 ]; then
  read -rp "ship $next to every box with auto-update? [y/N] " ok
  case "$ok" in y|Y|yes) ;; *) echo "not released"; exit 1 ;; esac
fi

git tag -a "$next" -m "Skipper $next"
git push origin "$next"
repo="$(git remote get-url origin | sed -E 's#(git@github.com:|https://github.com/)##; s#\.git$##')"
echo
echo "tagged $next. github is building it: https://github.com/$repo/actions"
echo "release page (in a minute or two): https://github.com/$repo/releases/tag/$next"
echo "boxes install it tonight; to update one right away: ~/adswap-box/.venv/bin/python -m adswap.update"
