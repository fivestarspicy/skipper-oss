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
     { "action": "accept", "src": ["autogroup:admin"], "dst": ["tag:skipper"], "users": ["autogroup:nonroot"] }
   ]
   ```
   ssh is as their normal user, not root: enough to fix skipper (it runs as user units). if a fix needs root, ask
   them to run the `sudo` line, or add `"root"` to `users` knowing it gives you the whole box.
2. per friend: settings → keys → generate auth key: **one-off** (not reusable), **pre-approved**, tag `tag:skipper`,
   shortest expiry that works (a day is plenty). it is only used at install time; tagged devices do not expire after
   that. send it over a private message, not a group chat, and revoke it once their box shows up. a reusable key
   that leaks lets anyone add devices to your tailnet until it expires.

**their side:** add `--remote-access` to the install line. the installer asks for the key and doesn't show it
(or pass a file that holds it: `--remote-access ~/tskey.txt`, then delete the file). it never goes on the command
line, so it doesn't end up in shell history or the sudo log. tailscale is installed with its official script
(`https://tailscale.com/install.sh`, runs as root) if it isn't there yet. the box shows up as
`skipper-<hostname>`; `ssh <user>@skipper-<hostname>` from your machine. to leave: `sudo tailscale logout` on the box.

## 3. hardening (`--harden`)

- journal kept across reboots, capped at 200 MB (a crash leaves a trace: `journalctl --user -b -1`)
- the pi's watchdog chip reboots the box if it hangs hard for 15 s
- `loginctl enable-linger`: the units and the ping run without anyone logged in over ssh

## privacy

with remote access you can open a shell on their box as the user that runs skipper. that user owns the chromium
profile (`~/.config/adswap-chromium`) where they are signed in to youtube tv, and the browser's devtools port, so
you could see what is on and act as their google account in that browser if you went looking. tell them that
plainly. if it matters to them, they can sign in to youtube tv with a google account that isn't their main one.
the ping itself never carries any of it.

the phone remote (`adswap-remote.service`) has no password: anyone on the same home network can change the channel.
on a shared network (dorm, office, guest wifi) start it with `--token SOME-LONG-RANDOM-STRING` and open the page
once as `http://<pi>:8080/?token=...` on each phone.
