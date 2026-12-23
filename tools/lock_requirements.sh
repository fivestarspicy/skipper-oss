#!/usr/bin/env bash
# rewrite requirements.lock (what the pi installs: exact versions + sha256 of every file) from requirements.txt (what
# we ask for). needs uv (https://docs.astral.sh/uv/). run it, run the tests, look at the diff, commit both.
set -euo pipefail
cd "$(dirname "$0")/.."
uv pip compile --universal --python-version 3.11 --generate-hashes --upgrade \
  --custom-compile-command "tools/lock_requirements.sh" requirements.txt -o requirements.lock -q
grep == requirements.lock
