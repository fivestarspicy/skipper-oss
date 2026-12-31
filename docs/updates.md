# updates

## shipping a new version (you)

```
git checkout main && git pull
./release.sh            # v0.1.0 -> v0.1.1. or: ./release.sh minor | major | v0.4.0
```

it checks you're on a clean, pushed `main`, runs the tests, shows what changed since the last release, asks
"ship it?", then tags and pushes the tag. github actions (`.github/workflows/release.yml`) runs the tests again,
builds the tarball (`tools/build_release.sh`: the repo at that tag without `site/` and `.github/`, plus a `VERSION`
file) and publishes a github release with three files:

| file | for |
| --- | --- |
| `skipper-vX.Y.Z.tar.gz` | the updater on the boxes |
| `skipper.tar.gz` | the same bytes under a fixed name, so `releases/latest/download/skipper.tar.gz` (the site and README install line) is always the newest |
| `SHA256SUMS` | hashes of both |

no terminal handy? on github.com: releases → draft a new release → choose a tag → type the next version
(`v0.1.1`) → "create new tag on publish" → publish. the same workflow then tests, builds and attaches the three files.

if the tests fail on github, nothing is published; delete the tag (`git push --delete origin vX.Y.Z && git tag -d vX.Y.Z`),
fix, and run `./release.sh` again.

if a release needs something the updater can't do by itself (a new apt package, a sudo step), say so in the release
notes: the updater never uses sudo.

## what a box does (`adswap-update.timer`, on with `install.sh --systemd`)

every night at 2 am Pacific (5 am Eastern) plus a random 0-60 min, `python -m adswap.update --auto` does the steps below. a box that was off
at that time catches up within an hour of being turned on, but not while something is playing: then it asks again every
15 minutes until nothing is, or until the next night. (between 2 and 4 am Pacific it goes ahead either way: a box left on a
channel looks the same as one someone is watching.) `skipper update` by hand never waits.

1. asks github for the latest release. not newer than the box's `~/adswap-box/VERSION` = done.
2. downloads `skipper-vX.Y.Z.tar.gz` and `SHA256SUMS`, checks the hash, checks the tarball holds only plain files
   under one folder (no links, no `..`) and that its `VERSION` is the release tag. anything off = stop, nothing changed.
3. snapshots the installed code and the `adswap-*` user units to `~/adswap-box/.updates/rollback-<old>.tar.gz`
   (the last two are kept). the venv, `model/mobilenet_v3_small.onnx` and the cover pictures are not in it.
4. runs the new release's `install.sh --update`: copies the runtime, `pip install`s the requirements, refreshes the
   user units the box already has. no apt, no sudo, no prompts. what you changed in a unit (a flag, a setting, a line)
   stays; the rest follows the release. it compares yours with the one it installed last, in
   `~/adswap-box/systemd/.installed`. to go back to the shipped unit: delete yours and run `./install.sh --box` again.
   then the new models get three drawn pictures and have to tell the ad from the other two.
5. checks the new code imports, restarts the skipper units that were running, waits 45 s for them to stay up, and
   checks skipper is writing its status again.
6. if 4 or 5 fails: puts the snapshot back, reinstalls the old requirements, restarts again, and remembers that
   release so it doesn't retry it every night. the next, newer release is tried as normal.
7. if the power goes out partway, `~/adswap-box/.updates/in-progress.json` is still there. the next run (that night, or
   `skipper update`) puts the snapshot back first, then tries the update again.

the result: `~/.local/state/adswap/update.json` and `journalctl --user -u adswap-update`. the health ping reports
the version, so your uptime kuma shows which boxes are on what.

a box built from a git checkout with local edits (`VERSION` ends in `-dirty`) is never updated, so your dev box is safe.
a checkout that's ahead of the last tag only updates when a newer release comes out.

## on a box

```
~/adswap-box/.venv/bin/python -m adswap.update --check      # installed vs latest
~/adswap-box/.venv/bin/python -m adswap.update              # update now
~/adswap-box/.venv/bin/python -m adswap.update --rollback   # back to the version before the last update
~/adswap-box/.venv/bin/python -m adswap.update --force      # reinstall latest (or retry one that was rolled back)
touch ~/.config/skipper/no-auto-update                      # stop automatic updates (rm it to start again)
```

## boxes installed before auto-update existed

they have no updater yet, so they need one last manual update. on the box (or over tailscale ssh):

```
cd ~/skipper-src && git pull && ./install.sh --player --systemd
```

(the same flags they were installed with; `--systemd` is what turns the updater on.) after that they update themselves.

## private repo

while `fivestarspicy/skipper-oss` is private, github answers "not found" to anyone without access, so the
`curl ... releases/latest/download/...` install line doesn't work and the updater needs a token.

**your side, once per box:** github → settings → developer settings → fine-grained tokens → generate:
repository access **only skipper-oss**, permissions **Contents: read-only** (nothing else), an expiry you'll
remember to renew. send it privately. a token that leaks lets someone read the repo until you revoke it, nothing more.

**their side** (someone added as a collaborator can clone with their own github login; anyone else, send them the
tarball from the release page):

```
git clone https://github.com/fivestarspicy/skipper-oss ~/skipper-src && cd ~/skipper-src
./install.sh --player --systemd --github-token
```

`--github-token` asks for the token without showing it (or `--github-token FILE`, then delete the file) and saves it
to `~/.config/skipper/github.token`, readable only by that user. the updater only sends it to `api.github.com`,
never to the download mirror github redirects to. when the token expires, updates stop (the journal says why) until
they run `./install.sh --github-token` again or you go public, after which the token file is simply not needed.

check it works: `~/adswap-box/.venv/bin/python -m adswap.update --check`

## trust

a box installs whatever the newest release on this repo is. anyone who can push a tag here can run code on every
box with auto-update on, as the user that's signed in to youtube tv. keep 2fa on the github account, and don't
give others write access lightly.
