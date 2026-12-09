# looking after friends' boxes

two optional pieces, both set up once by you (the person who looks after the boxes). your friends only paste what
you send them.

## 1. health ping (uptime kuma)

each box sends one request a minute to a monitor you run. it says **only**: up or down, one status word, the
installed version and the cpu temperature. never the channel, the title, the url, the detector's numbers or a
picture (`pi/adswap/heartbeat.py`, pinned by `pi/tests/test_heartbeat.py`).

| status word | means | monitor sees |
| --- | --- | --- |
| `ok` | playing, or idle on purpose (guide, paused, ended) | up |
| `healing` | stalled or errored, the healer is on it (< 5 min) | up |
| `unhealthy` | stalled / errored / no video on a watch page for 5 min+ | down |
| `not_running` | skipper itself has not run for 5 min+ | down |
| `... hot` | cpu at 80 C+ or the pi reports throttling / under-voltage | (added to the word) |

a box that is off or offline stops pinging, so the monitor goes down after its heartbeat interval.

**your side, once:**
1. run uptime kuma somewhere that is always on: `docker run -d --restart=always -p 3001:3001 -v uptime-kuma:/app/data --name uptime-kuma louislam/uptime-kuma:2`
2. per friend: *add new monitor* → type **push**, heartbeat interval 60 s, retries 2. copy the push url.
3. set up a notification (phone app, email, discord, ...) in kuma's settings.

kuma must be reachable from the friend's box: either through tailscale (below; then the push url is
`http://<your kuma machine's tailscale name>:3001/api/push/...`) or on the public internet with https.

**their side:** `./install.sh --player --systemd --harden --heartbeat '<push url>'`

check on the box: `~/adswap-box/.venv/bin/python -m adswap.heartbeat --dry-run` prints the exact request.
stop it: `systemctl --user disable --now adswap-heartbeat.timer`.

## 2. remote access (tailscale, optional)

your friends do not need a tailscale account or app. the box joins **your** tailnet as a tagged device.

**your side, once:**
1. in the tailscale admin, access controls: add a tag owner and rules so you can reach the boxes and the boxes
   can reach only your kuma machine (give that machine the tag `tag:kuma`; nothing else of yours is reachable):
   ```json
   "tagOwners": { "tag:skipper": ["autogroup:admin"], "tag:kuma": ["autogroup:admin"] },
   "grants": [
     { "src": ["autogroup:admin"], "dst": ["tag:skipper"], "ip": ["*"] },
     { "src": ["tag:skipper"], "dst": ["tag:kuma"], "ip": ["tcp:3001"] }
   ],
   "ssh": [
     { "action": "accept", "src": ["autogroup:admin"], "dst": ["tag:skipper"], "users": ["autogroup:nonroot", "root"] }
   ]
   ```
2. settings → keys → generate auth key: **reusable**, **pre-approved**, tag `tag:skipper`. it is only used at
   install time (90 days at most); tagged devices do not expire after that. revoke it in the admin when you are done.

**their side:** add `--remote-access tskey-...` to the install line. the box shows up as `skipper-<hostname>`;
`ssh <user>@skipper-<hostname>` from your machine. to leave: `sudo tailscale logout` on the box.

## 3. hardening (`--harden`)

- journal kept across reboots, capped at 200 MB (a crash leaves a trace: `journalctl --user -b -1`)
- the pi's watchdog chip reboots the box if it hangs hard for 15 s
- `loginctl enable-linger`: the units and the ping run without anyone logged in over ssh

## privacy

with remote access you can open a shell on their box, so you could see what is on if you went looking: tell them.
the ping itself never carries it.
