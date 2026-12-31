"""the phone remote: a small web server on the pi, one page (remote.html) that is the tv remote.

  python -m adswap.remote --port 8080 [--state-dir DIR] [--favorites "ESPN,FS1,..."] [--token SECRET]

its own process, next to live.py: it talks to chromium's devtools (localhost:9222) for the tv tab and the guide,
and to live.py only through the shared files in control.py (status.json in, control.json + marks.jsonl out). so it
keeps working while live.py is down, and says so on the page.

  tv tab      the page whose url contains tv.youtube.com/watch (else the first tv.youtube.com page that is not one
              of our scratch tabs). only fixed actions: play / pause / back / forward / live / captions / reload, by
              clicking buttons from BUTTONS (aria-label prefixes) or setting the biggest <video>'s currentTime.
              never Emulation.*, screenshots or bring-to-front on it (TvTab refuses them: they shrink or move the tv).
  extra       the web guide stops at 128 rows: channels past it come from <state dir>/channels_extra.json
              ([{"name", "id"}], default NBC Sports Network), tuned by watch id, and the tv landing on an unknown
              live channel adds it there as "channel <id>".
  guide       read from a hidden background tab (#adswap-scratch) with a tall emulated viewport, so all ~124 rows of
              the virtualized list render without scrolling; the tab is always closed after. refreshed every 10 min
              while a phone has the remote open or nothing is playing (never two at once, never more than once a minute) and kept in <state dir>/guide.json.
  channel     a channel key from our own guide cache -> its watch url (must start with https://tv.youtube.com/watch/)
              -> location.href of the tv tab. live.py and the healer follow a url change by themselves. channels with
              no direct link go through the "Join live" dialog in a scratch tab (best effort).
  review      opt-in, --rec-dir DIR (live.py --record's folder, read only): the morning-after list of covers, newest
              first, 10 at a time (adswap/review.py), a few frames from inside each, one tap = "ad" / "not an ad", saved
              to marks.jsonl with src "review" + the cover's session, wall time range and url. frames are served only
              from DIR, by checked names.
  safety      no login, so: private / loopback clients only, Host must be an ip, localhost or *.local (dns
              rebinding), every /api call needs the X-Adswap header (a random web page cannot send it without a
              cors preflight we never answer), changes are POST + json, optional --token. no arbitrary js or urls.
"""
import argparse
import hmac
import ipaddress
import json
import logging
import re
import socket
import struct
import sys
import threading
import time
import urllib.request
import zlib
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from adswap import control as ctl
from adswap import nerd, player
from adswap import review as rv
from adswap.skip import status_line as skipmap_line

log = logging.getLogger("adswap.remote")

CARD_DIR = Path("/run/skipper")   # there while the sd card image's setup service runs (skipper_setup.py)
TV_HOST = "https://tv.youtube.com/"
WATCH_URL = "https://tv.youtube.com/watch/"
SCRATCH_TAG = "#adswap-scratch"
SCRATCH_URL = "https://tv.youtube.com/live" + SCRATCH_TAG
# national sports channels only: local stations differ per city, add yours with --favorites "KXYZ 5,ESPN,..."
DEFAULT_FAVORITES = ("ESPN", "ESPN2", "FS1", "NFL Network", "Big Ten Network")
GUIDE_EVERY_S = 600.0     # background refresh, while a phone has the remote open or nothing is playing
GUIDE_MIN_GAP_S = 60.0    # never scrape more often than this, whoever asks
GUIDE_NOW_S = 1800.0      # an older list says nothing about what is on now
PHONE_S = 60.0            # a page asked for something this recently: a phone has the remote open (it polls about every second)
# channels past the web guide's 128-row cap (measured 2026-11-21): tuned by watch id. ids are stable per channel;
# this vp plays it live. channels_extra.json in the state dir overrides the default list.
LIVE_VP = "?vp=0gEEEgIwAQ%3D%3D"
WATCH_ID = re.compile(r"[A-Za-z0-9_-]{6,20}")
DEFAULT_EXTRA = ({"name": "NBC Sports Network", "id": "oHFh9vgZlXY"},)
MAX_EXTRA = 60            # learn() stops adding past this
HEADER = "X-Adswap"       # required on every /api call
TOKEN_HEADER = "X-Adswap-Token"

# devtools methods that change how the tv tab is drawn or which tab is in front: never on the tv tab
# (a second capture session shrinks the tv picture to 640x360; emulation resizes it). scratch tabs only.
TV_FORBIDDEN = ("Emulation.", "Page.captureScreenshot", "Page.bringToFront", "Target.activateTarget",
                "Page.startScreencast")

# the only player buttons we ever click, by aria-label prefix (measured 2026-11-16 on the real player). nothing
# about the library, dvr, settings, account or purchases is reachable from here.
BUTTONS = {
    "pause": "Pause",
    "play": "Play (",
    "forward_live": "Forward to live",
    "captions": "Subtitles",
}

# ---------- page javascript (fixed templates; the only values put in are json-encoded and checked first) ----------

# the visible copy of a button whose aria-label starts with the prefix (there are two copies of each). returns
# {label, pressed} of what it clicked, or null.
_CLICK_JS = """((prefix) => {
  const b = [...document.querySelectorAll('button[aria-label]')].find(b =>
    b.getAttribute('aria-label').startsWith(prefix) && b.offsetParent !== null);
  if (!b) return null;
  b.click();
  return {label: b.getAttribute('aria-label'), pressed: b.getAttribute('aria-pressed')};
})(%s)"""

# what the tv shows: title texts, the biggest <video>'s state, captions button state, url
_NOW_JS = """(() => {
  const txt = s => { const e = document.querySelector(s); return e ? (e.innerText || '').replace(/\\s+/g, ' ').trim() : ''; };
  const v = [...document.querySelectorAll('video')].sort((a, b) =>
    b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0];
  const cc = [...document.querySelectorAll('button[aria-label^="Subtitles"]')].find(b => b.offsetParent !== null);
  return {url: location.href, title: txt('.ypc-video-title-text'), sub: txt('.ypc-video-secondary-text'),
          has_video: !!v, paused: v ? v.paused : null, t: v ? v.currentTime : null, rs: v ? v.readyState : null,
          captions: cc ? cc.getAttribute('aria-pressed') : null};
})()"""

# the guide, one dict per ytu-epg-row. hrefs are the raw attributes (resolved and checked in python).
# a channel whose current airing can be restarted (most live sports: 13 of 128 rows during monday night football)
# has href="live" instead of a watch link, and a click opens "How would you like to begin watching?". the link
# is still there, in the endpoint element's own data (seen on the real guide 2026-11-16): either
# {watchEndpoint: {videoId, params}} or {unpluggedPopupEndpoint: ... items: [{"Join live" -> command.watchEndpoint},
# {"Start from beginning" -> ...}]}. we only read it, and only ever take the "Join live" item.
GUIDE_JS = """(() => [...document.querySelectorAll('ytu-epg-row')].map(r => {
  const txt = e => e ? (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim() : '';
  const ep = r.querySelector('ytu-endpoint.tenx-thumb');
  const link = r.querySelector('ytu-endpoint.tenx-thumb a[href*="watch/"]');
  const watch = d => (d && d.watchEndpoint && typeof d.watchEndpoint.videoId === 'string') ? d.watchEndpoint : null;
  const fromData = () => {
    try {
      const d = ep && ep.data;
      let w = watch(d);
      const menu = d && d.unpluggedPopupEndpoint && d.unpluggedPopupEndpoint.popupRenderer &&
                   d.unpluggedPopupEndpoint.popupRenderer.unpluggedSelectionMenuDialogRenderer;
      for (const it of (!w && menu && menu.items) || []) {
        const m = it.unpluggedMenuItemRenderer || {};
        const label = ((m.primaryText || {}).runs || []).map(x => x.text).join('').trim();
        if (label === 'Join live') { w = watch(m.command); break; }
      }
      return w ? 'watch/' + w.videoId + (typeof w.params === 'string' && w.params ? '?vp=' + w.params : '') : null;
    } catch (e) { return null; }
  };
  return {name: txt(r.querySelector('.network-title')), href: link ? link.getAttribute('href') : fromData(),
    airings: [...r.querySelectorAll('ytu-epg-airing')].map(a => {
      const p = a.querySelector('.primary-text'), l = a.querySelector('a[href]');
      return {time: txt(a.querySelector('.time-text')), title: (p && (p.getAttribute('title') || txt(p))) || '',
              sub: txt(a.querySelector('.tertiary-container')), href: l ? l.getAttribute('href') : null,
              live: a.hasAttribute('is-live_')};
    })};
}))()"""

GUIDE_COUNT_JS = "document.querySelectorAll('ytu-epg-row').length"

# join-live step 1: the channel's live airing link (href="live"), scrolled into view; its centre in viewport px
_LIVE_AIRING_JS = """((name) => {
  const txt = e => e ? (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim() : '';
  const row = [...document.querySelectorAll('ytu-epg-row')].find(r => txt(r.querySelector('.network-title')) === name);
  if (!row) return null;
  const airs = [...row.querySelectorAll('ytu-epg-airing')];
  const a = airs.find(a => a.hasAttribute('is-live_')) || airs[0];
  const l = a && (a.querySelector('a[href="live"]') || a.querySelector('a[href]'));
  if (!l) return null;
  l.scrollIntoView({block: 'center'});
  const r = l.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})(%s)"""

# join-live step 2: the "How would you like to begin watching?" dialog: click the leaf whose text is exactly
# "Join live" (never "Start from beginning", never anything else)
_JOIN_JS = """(() => {
  for (const d of document.querySelectorAll('[role=dialog], tp-yt-paper-dialog')) {
    const leaf = [...d.querySelectorAll('*')].find(e => e.children.length === 0 && (e.textContent || '').trim() === 'Join live');
    if (leaf) { leaf.click(); return true; }
  }
  return false;
})()"""

_HREF_MUTED_JS = "(() => { document.querySelectorAll('video').forEach(v => v.muted = true); return location.href; })()"


# ---------- devtools ----------

def fetch_json(url, timeout=5):
    return json.load(urllib.request.urlopen(url, timeout=timeout))


def is_watch_url(url):
    """a watch url we are willing to send the tv to."""
    return isinstance(url, str) and url.startswith(WATCH_URL) and len(url) < 400 and not any(c in url for c in "\"'<> \\\n")


def watch_id(url):
    m = re.match(r"https://tv\.youtube\.com/watch/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def pick_tv_tab(tabs, exclude=()):
    """the tv tab: a page on a tv.youtube.com/watch url, else the first tv.youtube.com page; never a scratch tab."""
    pages = [t for t in tabs if t.get("type") == "page" and t.get("id") not in exclude
             and SCRATCH_TAG not in t.get("url", "")]
    for t in pages:
        if "tv.youtube.com/watch" in t.get("url", ""):
            return t
    for t in pages:
        if "tv.youtube.com" in t.get("url", ""):
            return t
    return None


class TvTab(player.Browser):
    """player.Browser for the tv tab, picked by pick_tv_tab (so it can never be a scratch tab), and refusing the
    devtools calls that would disturb the picture."""

    def __init__(self, port=player.PORT, scratch_ids=None, fetch=fetch_json, connect=None, timeout=10.0):
        super().__init__(port=port, match="tv.youtube.com/watch", timeout=timeout)
        self.scratch_ids = scratch_ids if scratch_ids is not None else set()
        self.fetch, self.connect = fetch, connect
        self.target = None

    def _connect(self):
        tab = pick_tv_tab(self.fetch(f"http://localhost:{self.port}/json/list"), self.scratch_ids)
        if tab is None:
            raise ConnectionError("no youtube tv tab in chromium")
        if self.connect is None:
            import websocket
            self._ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=self.timeout,
                                                   suppress_origin=True)
        else:
            self._ws = self.connect(tab["webSocketDebuggerUrl"])
        self.target = tab.get("id")
        log.info("devtools: attached to the tv tab %s", tab.get("url", "?")[:80])

    def call(self, method, **params):
        if method.startswith(TV_FORBIDDEN):
            raise PermissionError(f"{method} is never sent to the tv tab")
        return super().call(method, **params)


class Cdp:
    """browser-level devtools socket with flattened sessions (for scratch tabs). events are skipped."""

    def __init__(self, ws):
        self.ws = ws
        self._id = 0
        self.scratch_sessions = set()

    def call(self, method, session=None, **params):
        if method.startswith(TV_FORBIDDEN) and session not in self.scratch_sessions:
            raise PermissionError(f"{method} only goes to a scratch tab")
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == self._id:
                break
        if "error" in r:
            raise RuntimeError(f"{method}: {r['error']}")
        return r.get("result", {})

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def open_cdp(port=player.PORT, fetch=fetch_json, timeout=60):
    # a small pi can take most of a minute to answer while it lays out the whole guide
    import websocket
    url = fetch(f"http://localhost:{port}/json/version")["webSocketDebuggerUrl"]
    return Cdp(websocket.create_connection(url, timeout=timeout, suppress_origin=True))


class Scratch:
    """a hidden background tab (never in front, the tv tab stays visible at 1920x1080), with a tall emulated
    viewport. eval / call go to it only. always closed by the `scratch_tab` context manager."""

    def __init__(self, cdp, target, session):
        self.cdp, self.target, self.session = cdp, target, session

    def call(self, method, **params):
        return self.cdp.call(method, session=self.session, **params)

    def eval(self, js):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True)
        return r.get("result", {}).get("value")


@contextmanager
def scratch_tab(cdp, ids, url=SCRATCH_URL, height=30000, focus=False):
    tid = cdp.call("Target.createTarget", url=url, background=True)["targetId"]
    ids.add(tid)
    try:
        sid = cdp.call("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
        cdp.scratch_sessions.add(sid)
        tab = Scratch(cdp, tid, sid)
        tab.call("Emulation.setDeviceMetricsOverride", width=1280, height=height, deviceScaleFactor=1, mobile=False)
        if focus:  # a hidden tab then reports itself visible and focused (for the join-live click)
            tab.call("Emulation.setFocusEmulationEnabled", enabled=True)
        yield tab
    finally:
        try:
            cdp.call("Target.closeTarget", targetId=tid)
        except Exception as e:
            log.error("closing scratch tab %s failed: %s", tid, e)


def close_leftover_scratch(cdp):
    """scratch tabs a crashed earlier run left open (they would sit in chromium forever)."""
    n = 0
    for t in cdp.call("Target.getTargets").get("targetInfos", []):
        if t.get("type") == "page" and SCRATCH_TAG in t.get("url", ""):
            cdp.call("Target.closeTarget", targetId=t["targetId"])
            n += 1
    if n:
        log.info("closed %d leftover scratch tab(s)", n)
    return n


# ---------- guide -> channels ----------

LEAGUES = re.compile(r"\b(nfl|nba|wnba|nhl|mlb|mls|nwsl|ncaa|ncaaf|ncaab|ufc|wwe|pga|lpga|nascar|indycar|f1|"
                     r"formula 1|premier league|la liga|serie a|bundesliga|champions league|uefa|fifa|"
                     r"college football|college basketball|football|basketball|hockey|soccer|baseball|"
                     r"volleyball|softball|tennis|golf|boxing|wrestling|rugby|cricket|lacrosse)\b", re.I)


def _matchup(title):
    """"Seahawks at Rams", "Duke vs. UNC", "LAL @ BOS": two capitalized sides around at / vs / v / @."""
    m = re.search(r"\s(?:at|vs\.?|v\.?|@)\s", title)
    if not m:
        return False
    sides = (title[:m.start()].strip(), title[m.end():].strip())
    if not all(sides):
        return False
    if m.group(0).strip() != "at":
        return True
    # " at " is common in other titles ("Murder at the Vicarage"): both sides must be all capitalized words
    words = (sides[0] + " " + sides[1]).replace("(", " ").replace(")", " ").split()
    return len(words) <= 8 and all(w[0].isupper() or w[0].isdigit() or w in ("&", "-") for w in words)


NOT_SPORTS = re.compile(r"\b(news|shop|shopping)\b", re.I)   # "Channel 5 News at 5 With ...", "Football Fan Shop"


def is_sports(title, sub=""):
    return bool(title) and not NOT_SPORTS.search(title) and (_matchup(title) or bool(LEAGUES.search(title)) or bool(LEAGUES.search(sub or "")))


# by name, so there is something to tap when no game is on. national ones only
SPORTS_CHANNEL = re.compile(r"\b(espn\w*|fs1|fs2|fox sports|(nfl|nba|nhl|mlb|big ten|sec|acc|olympic) (network|channel|tv)|redzone|"
                            r"golf|tennis|bein|sports?|soccer)\b", re.I)


def is_game(a):
    """an airing that reads like two sides playing. a guess from the title: a rerun looks the same, and a game with an
    odd title is missed, so nothing may say "no games are on" because of this."""
    t, s = (a or {}).get("title") or "", (a or {}).get("sub") or ""
    return bool(t) and not NOT_SPORTS.search(t) and not re.search(r"\b(movie|film)\b", s, re.I) and _matchup(t)


def resolve_href(href):
    """a guide href ("watch/ID?vp=..." as given, query string kept exactly) -> absolute watch url, or None."""
    if not isinstance(href, str):
        return None
    if href.startswith(WATCH_URL):
        url = href
    elif href.startswith("/watch/"):
        url = TV_HOST + href[1:]
    elif href.startswith("watch/"):
        url = TV_HOST + href
    else:
        return None
    return url if is_watch_url(url) else None


def norm_name(s):
    s = re.sub(r"\(.*?\)", " ", s or "")
    return re.sub(r"\s+", " ", s).strip().lower()


def _key(name, seen):
    k = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "channel"
    base, i = k, 2
    while k in seen:
        k, i = f"{base}-{i}", i + 1
    seen.add(k)
    return k


def _airing(a):
    return {"time": str(a.get("time") or "")[:20], "title": str(a.get("title") or "")[:200],
            "sub": str(a.get("sub") or "")[:200]} if a else None


def build_channels(rows):
    """guide rows (GUIDE_JS) -> channels: key, name, url (a checked watch url or None), join (no direct link, but a
    live airing: try the join-live dialog), now / next airings, sports."""
    out, seen = [], set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()[:80]
        if not name:
            continue
        airs = [a for a in (r.get("airings") or []) if isinstance(a, dict)]
        cur = next((i for i, a in enumerate(airs) if a.get("live")), 0 if airs else None)
        now = airs[cur] if cur is not None else None
        nxt = airs[cur + 1] if cur is not None and cur + 1 < len(airs) else None
        url = resolve_href(r.get("href"))
        if url is None and now is not None:   # some rows only link from the airing itself
            url = resolve_href(now.get("href"))
        out.append({"key": _key(name, seen), "name": name, "url": url, "id": watch_id(url),
                    "join": url is None and now is not None and now.get("href") == "live",
                    "now": _airing(now), "next": _airing(nxt),
                    "sports": bool(now) and is_sports(now.get("title"), now.get("sub"))})
    return out


def favorites_of(channels, favorites):
    by = {}
    for c in channels:
        by.setdefault(norm_name(c["name"]), c)
    return [by[norm_name(f)] for f in favorites if norm_name(f) in by]


def sections(channels, favorites):
    """what the page lists: sports on now (what looks like a game first), then favourites (in the given order), then
    everything. for when no game was found: "stations", the sports channels, the ones with a game up next ("soon") first."""
    on = [c for c in channels if c.get("sports")]
    games = [c["key"] for c in on if is_game(c.get("now"))]
    st = [c for c in channels if SPORTS_CHANNEL.search(c["name"]) and not NOT_SPORTS.search(c["name"])]
    soon = [c["key"] for c in channels if is_game(c.get("next"))]
    return {"sports": games + [c["key"] for c in on if c["key"] not in games], "games": games, "soon": soon,
            "stations": [c["key"] for c in sorted(st, key=lambda c: c["key"] not in soon)],
            "favorites": [c["key"] for c in favorites_of(channels, favorites)],
            "all": [c["key"] for c in sorted(channels, key=lambda c: c["name"].lower())]}


def load_extra(path):
    """channels_extra.json: [{"name", "id"}, ...] -> (entries, ok). missing file -> the defaults; a broken file ->
    logged, ignored (defaults), ok=False so we never overwrite it."""
    try:
        raw = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return [dict(e) for e in DEFAULT_EXTRA], True
    except (OSError, ValueError) as e:
        log.error("%s unreadable, ignored: %s", path, e)
        return [dict(e) for e in DEFAULT_EXTRA], False
    if not isinstance(raw, list) or not all(isinstance(e, dict) and isinstance(e.get("id"), str)
                                            and WATCH_ID.fullmatch(e["id"]) for e in raw):
        log.error("%s is not a list of {name, id}, ignored", path)
        return [dict(e) for e in DEFAULT_EXTRA], False
    return [{"name": str(e.get("name") or "channel " + e["id"]).strip()[:80], "id": e["id"]} for e in raw], True


def merge_extra(scraped, extra):
    """the scraped rows, then the extra channels whose watch id the guide does not have (marked extra=True)."""
    ids, seen = {c.get("id") for c in scraped if c.get("id")}, {c["key"] for c in scraped}
    out = list(scraped)
    for e in extra:
        if e["id"] in ids:
            continue
        ids.add(e["id"])
        url = WATCH_URL + e["id"] + LIVE_VP
        out.append({"key": _key(e["name"], seen), "name": e["name"], "url": url, "id": e["id"], "join": False,
                    "now": None, "next": None, "sports": False, "extra": True})
    return out


class Guide:
    """the channel list. refresh() scrapes in a scratch tab: one at a time, at most once per min_gap_s. the last
    good guide is kept in guide.json so the page has channels right after a reboot (shown with its age).
    the web guide stops at 128 rows, so channels past that come from extra_path (channels_extra.json), merged in
    after the scraped rows; learn() adds live channels the tv lands on that neither list knows."""

    def __init__(self, path, scrape, clock=time.time, min_gap_s=GUIDE_MIN_GAP_S, extra_path=None):
        self.path, self.scrape, self.clock, self.min_gap_s = Path(path), scrape, clock, min_gap_s
        self.extra_path = Path(extra_path) if extra_path else None
        self.scraped, self.channels, self.fetched_at, self.error, self.tried_at = [], [], None, None, None
        self.extra, self.extra_ok = [], False
        self._lock, self._extra_lock = threading.Lock(), threading.Lock()
        self.refreshing = False
        self._load()

    def _load(self):
        g = ctl.read_json(self.path) or {}
        ch = g.get("channels")
        if isinstance(ch, list):
            self.scraped = [c for c in ch if isinstance(c, dict) and c.get("key") and c.get("name")]
            self.fetched_at = g.get("fetched_at") if isinstance(g.get("fetched_at"), (int, float)) else None
        if self.extra_path:
            self.extra, self.extra_ok = load_extra(self.extra_path)
        self._merge()

    def _merge(self):
        self.channels = merge_extra(self.scraped, self.extra)

    def learn(self, url, title=""):
        """the tv is on a live watch url (no vpp: that is a recording) whose id no list has: remember it as
        "channel <id>" (rename it in the file). skipped while there is no guide, or when the tv's title is the
        live airing of a guide row without a direct link (a join-live channel, already listed). returns the name."""
        i = watch_id(url)
        if (not self.extra_path or not self.extra_ok or not i or not is_watch_url(url) or "vpp=" in url
                or not self.scraped or self.by_url(url) or len(self.extra) >= MAX_EXTRA):
            return None
        if title and any(not c.get("id") and c.get("now") and c["now"].get("title") == title for c in self.scraped):
            return None
        with self._extra_lock:
            if any(e["id"] == i for e in self.extra):
                return None
            e = {"name": "channel " + i, "id": i}
            self.extra = self.extra + [e]
            self._merge()
            try:
                self.extra_path.write_text(json.dumps(self.extra, indent=1) + "\n")
            except OSError as err:
                log.error("%s write failed: %s", self.extra_path, err)
        log.info("learned a channel past the guide: %s", i)
        return e["name"]

    def listed(self):
        """what the page shows. nothing until the guide has been read once: the extra channels alone look like a
        guide with one channel in it."""
        return [] if all(c.get("extra") for c in self.channels) else self.channels

    def by_key(self, key):
        return next((c for c in self.channels if c["key"] == key), None)

    def by_url(self, url):
        i = watch_id(url)
        return next((c for c in self.channels if i and c.get("id") == i), None) if i else None

    def age_s(self):
        return None if self.fetched_at is None else max(0.0, self.clock() - self.fetched_at)

    def refresh(self):
        """returns "ok" | "busy" | "too soon" | "failed: ..."; never raises."""
        now = self.clock()
        if self.tried_at is not None and now - self.tried_at < self.min_gap_s:
            return "too soon"
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            if self.tried_at is not None and self.clock() - self.tried_at < self.min_gap_s:
                return "too soon"
            self.tried_at, self.refreshing = self.clock(), True
            try:
                channels = build_channels(self.scrape())
                if not channels:
                    raise RuntimeError("the guide came back empty (signed out?)")
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"[:200]
                log.error("guide refresh failed: %s", self.error)
                return "failed: " + self.error
            self.scraped, self.fetched_at, self.error = channels, self.clock(), None
            self._merge()
            try:
                ctl.write_json(self.path, {"fetched_at": self.fetched_at, "channels": channels})
            except OSError as e:
                log.error("guide.json write failed: %s", e)
            log.info("guide: %d channels, %d with a direct link", len(channels), sum(1 for c in channels if c["url"]))
            return "ok"
        finally:
            self.refreshing = False
            self._lock.release()

    def not_yet(self):
        """there's nothing to read a guide from. a try that failed for that reason doesn't count, once there is."""
        if self.error and not self.refreshing:
            self.error = self.tried_at = None

    def partial(self, rows):
        """what a first, slow read has so far, so the page can fill in. an older complete list beats half a new one."""
        if self.fetched_at is None:
            self.scraped = build_channels(rows)
            self._merge()

    def due(self, every_s=GUIDE_EVERY_S, retry_s=300.0):
        """old enough to refresh. after a failure (chromium down, signed out) wait retry_s: no tab every minute."""
        now = self.clock()
        if self.fetched_at is None:
            retry_s = min(retry_s, 60.0)       # nothing to show yet: somebody is looking at an empty list
        if self.error and self.tried_at is not None and now - self.tried_at < retry_s:
            return False
        return self.fetched_at is None or now - self.fetched_at >= every_s


def scrape_guide(cdp, ids, sleep=time.sleep, clock=time.monotonic, timeout_s=150.0, settle=3, partial=None):
    """all guide rows from a scratch tab. waits until the row count has stopped growing for `settle` polls. partial gets
    the rows so far, at most every 10 s: reading them is work for a small pi."""
    with scratch_tab(cdp, ids) as tab:
        t0, last, same, told = clock(), -1, 0, None
        while clock() - t0 < timeout_s:
            sleep(1.0)
            n = tab.eval(GUIDE_COUNT_JS) or 0
            same = same + 1 if n == last and n > 0 else 0
            if partial and n > max(last, 0) and (told is None or clock() - told >= 10):
                partial(tab.eval(GUIDE_JS) or [])
                told = clock()
            last = n
            if same >= settle:
                break
        rows = tab.eval(GUIDE_JS) or []
        log.info("guide: %d rows after %.0fs", len(rows), clock() - t0)
        return rows


def join_live(cdp, ids, name, sleep=time.sleep, clock=time.monotonic, load_s=45.0, wait_s=12.0):
    """the watch url of a channel the guide only offers via the "How would you like to begin watching?" dialog:
    real mouse click on its live airing in a scratch tab, then "Join live", then read where the tab went.
    returns the url or None. unverified in a hidden tab (it worked in a visible one)."""
    with scratch_tab(cdp, ids, focus=True) as tab:
        t0, pt = clock(), None
        while clock() - t0 < load_s:
            sleep(1.0)
            pt = tab.eval(_LIVE_AIRING_JS % json.dumps(name))
            if pt:
                break
        if not pt:
            log.warning("join live %s: no live airing in the guide", name)
            return None
        sleep(0.5)  # after scrollIntoView
        x, y = float(pt["x"]), float(pt["y"])
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            extra = {} if kind == "mouseMoved" else {"button": "left", "clickCount": 1}
            tab.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, **extra)
        sleep(3.0)
        if not tab.eval(_JOIN_JS):
            log.warning("join live %s: no \"Join live\" button after the click", name)
            return None
        t1 = clock()
        while clock() - t1 < wait_s:
            sleep(1.0)
            href = tab.eval(_HREF_MUTED_JS)   # muted: the scratch tab must not play sound over the tv
            if is_watch_url(href):
                return href
        log.warning("join live %s: the tab did not reach a watch page", name)
        return None


# ---------- status ----------

def show_line(s):
    """one short line from status.json's "show" (live.py --show-head), or None when the sports detector is in charge."""
    if not isinstance(s, dict) or s.get("mode") != "show":
        return None
    p = s.get("p")
    return f"survivor detector ({s.get('why') or '?'})" + (f": ad {round(100 * p)}%" if isinstance(p, (int, float)) else "")


def adswap_mode(s):
    """one line for the page: what adswap is doing (status.json from read_status)."""
    if not s.get("alive"):
        return "adswap is not running"
    if s.get("enabled") is False:
        return "off"
    if s.get("why") == "healing" or s.get("health") in ("reloading", "error_page", "stalled"):
        return "fixing the stream"
    if s.get("covered"):
        return "covering an ad"
    if s.get("health") == "no_video":
        return "waiting for video"
    return "watching"


# ---------- the remote ----------

class ActionError(Exception):
    """a short message for the page."""


def _unreachable(e):
    if isinstance(e, ConnectionError) and "no youtube tv tab" in str(e):
        return "can't find the youtube tv tab in chromium"
    return f"can't reach the tv tab: is chromium running? ({type(e).__name__})"


UNDO_S = 30.0


class Insight:
    """train mode: ~1 s samples of status.json. the last keep_s seconds for the phone's chart (ts, filtered p_ad,
    this frame's own ad prob, covered) and today's totals (breaks covered, minutes covered)."""

    def __init__(self, keep_s=180.0, clock=time.time):
        self.keep_s, self.clock = keep_s, clock
        self.hist, self.day, self.breaks, self.covered_s, self._last = deque(), None, 0, 0.0, None

    def add(self, s):
        ts = s.get("ts")
        if not s.get("alive") or not isinstance(ts, (int, float)) or (self.hist and ts <= self.hist[-1][0]):
            return
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        if day != self.day:
            self.day, self.breaks, self.covered_s = day, 0, 0.0
        cov = bool(s.get("covered"))
        if self._last is not None:
            lt, lc = self._last
            if cov and not lc:
                self.breaks += 1
            if lc and ts - lt < 10:   # a gap (remote or live.py down) is not counted
                self.covered_s += ts - lt
        self._last = (ts, cov)
        pf = s.get("p_frame")
        fa = pf[2] if isinstance(pf, list) and len(pf) == 3 else None
        self.hist.append((ts, s.get("p_ad"), fa, cov))
        while self.hist and ts - self.hist[0][0] > self.keep_s:
            self.hist.popleft()

    def view(self):
        return {"hist": [[round(t, 1), p, f, c] for t, p, f, c in self.hist], "breaks_today": self.breaks,
                "covered_min_today": round(self.covered_s / 60, 1)}


class Remote:
    """everything the http handlers can do. a fixed list of actions (ACTIONS); the tv tab is used by one request
    at a time (tv_lock), the scratch tab by one job at a time (scratch_lock)."""

    ACTIONS = ("playpause", "play", "pause", "back", "forward", "live", "captions", "reload",
               "adswap_on", "adswap_off", "not_ad", "is_ad", "cancel_override", "tune", "refresh_guide",
               "train_on", "train_off", "confirm", "undo_label", "review", "mode_auto", "mode_sports", "mode_show",
               "show_password", "nerd_on", "nerd_off")

    def __init__(self, state_dir, tv, open_cdp, favorites=DEFAULT_FAVORITES, scratch_ids=None, clock=time.time,
                 sleep=time.sleep, mono=time.monotonic, spawn=None, nudge_s=5.0, cache_s=0.8, peek=None, rec_dir=None):
        self.peek = peek   # live.py --peek: the latest frame (jpeg) for train mode
        self.covers = rv.CoverIndex(rec_dir) if rec_dir else None   # --rec-dir: the morning-after review list
        self.insight = Insight(clock=clock)
        self.nerd = nerd.Nerd(state_dir, clock=clock)   # the debug page, off until someone asks (adswap/nerd.py)
        self.dir, self.tv, self.open_cdp, self.favorites = Path(state_dir), tv, open_cdp, list(favorites)
        self.scratch_ids = scratch_ids if scratch_ids is not None else set()
        self.clock, self.sleep, self.mono, self.nudge_s, self.cache_s = clock, sleep, mono, nudge_s, cache_s
        self.spawn = spawn or (lambda f: threading.Thread(target=f, daemon=True).start())
        self.tv_lock, self.scratch_lock = threading.Lock(), threading.Lock()
        self.guide = Guide(self.dir / "guide.json", self._scrape, clock=clock,
                           extra_path=self.dir / "channels_extra.json")
        self._now, self._now_at, self._now_err = None, None, None
        self.assets = Path(__file__).resolve().parents[1] / "assets"
        self.phone_at = None   # when a page last asked for the state or the guide
        self.note = None   # (text, until): a short message for every page ("switching to ...")

    # ----- devtools plumbing -----

    def _tv(self, js):
        """eval in the tv tab; one reconnect on a dropped socket. raises ActionError."""
        with self.tv_lock:
            for attempt in (0, 1):
                try:
                    return self.tv.eval(js)
                except PermissionError:
                    raise
                except Exception as e:
                    if attempt:
                        raise ActionError(_unreachable(e)) from e
                    self.tv.close()

    def _tv_call(self, method, **params):
        with self.tv_lock:
            try:
                return self.tv.call(method, **params)
            except PermissionError:
                raise
            except Exception as e:
                raise ActionError(_unreachable(e)) from e

    def _with_scratch(self, job):
        with self.scratch_lock:
            cdp = self.open_cdp()
            try:
                return job(cdp)
            finally:
                cdp.close()

    def _scrape(self):
        return self._with_scratch(lambda cdp: scrape_guide(cdp, self.scratch_ids, sleep=self.sleep, clock=self.mono,
                                                           partial=self.guide.partial))

    def cleanup(self):
        """at startup: close scratch tabs an earlier run left behind."""
        try:
            return self._with_scratch(close_leftover_scratch)
        except Exception as e:
            log.warning("scratch cleanup skipped: %s", e)
            return 0

    def click(self, name):
        """click a player button from BUTTONS (visible copy). returns {label, pressed} or None."""
        prefix = BUTTONS[name]   # KeyError for anything not on the list
        return self._tv(_CLICK_JS % json.dumps(prefix))

    def video(self, body):
        """run one of our fixed snippets on the biggest <video>. False if there is none."""
        return self._tv(player.video_js(body))

    # ----- state -----

    def now_playing(self, fresh=False):
        t = self.mono()
        if not fresh and self._now_at is not None and t - self._now_at < self.cache_s:
            return self._now, self._now_err
        try:
            n, err = self._tv(_NOW_JS) or {}, None
        except ActionError as e:
            n, err = None, str(e)
        self._now, self._now_at, self._now_err = n, t, err
        return n, err

    def state(self):
        n, err = self.now_playing()
        s = ctl.read_status(self.dir, now=self.clock())
        c = ctl.read_control(self.dir, now=self.clock())
        tv = None
        if n is not None:
            self.guide.learn(n.get("url"), n.get("title") or "")
            ch = self.guide.by_url(n.get("url"))
            tv = {"channel": ch["name"] if ch else None, "key": ch["key"] if ch else None,
                  "title": n.get("title") or (ch and ch["now"] and not self.guide_old() and ch["now"]["title"]) or "",
                  "sub": n.get("sub") or "", "paused": n.get("paused"), "has_video": n.get("has_video"),
                  "watch": player.is_watch_url(n.get("url")), "captions": n.get("captions")}
        o = c.get("override")
        note = self.note[0] if self.note and self.note[1] > self.clock() else None
        return {"tv": tv, "tv_error": err, "note": note,
                "adswap": {"alive": bool(s.get("alive")), "mode": adswap_mode(s), "covered": bool(s.get("covered")),
                           "enabled": c["enabled"], "user_paused": c["user_paused"], "train": c["train"],
                           "peek": self.peek_ok(), "labels": self.label_count(), "review": self.covers is not None,
                           "nerd": self.nerd.on(),
                           "p_frame": s.get("p_frame"), "enter": s.get("enter"), "leave": s.get("leave"),
                           "insight": {**self.insight.view(), **self.label_stats()},
                           "override": ({"show": o["show"], "left_s": round(o["until"] - self.clock())} if o else None),
                           "health": s.get("health"), "detail": s.get("detail"), "p_ad": s.get("p_ad"),
                           "skipmap": skipmap_line(s.get("skipmap")) if s.get("alive") else None,
                           "detector": c["mode"], "show": show_line(s.get("show")) if s.get("alive") else None,
                           "has_modes": isinstance(s.get("show"), dict)},   # live.py --show-head: the choice does something
                "guide": {"fetched_at": self.guide.fetched_at, "age_s": self.guide.age_s(),
                          "refreshing": self.guide.refreshing, "signed_out": self.signed_out(), "error": self.guide.error,
                          "count": len(self.guide.listed())}}

    def peek_ok(self, max_age_s=6.0):
        """live.py --peek is writing (the file exists and is fresh). a stat, no read."""
        try:
            return bool(self.peek) and self.clock() - Path(self.peek).stat().st_mtime <= max_age_s
        except OSError:
            return False

    def peek_jpeg(self):
        """the latest frame live.py wrote (--peek), or None if off / missing / stale."""
        try:
            return Path(self.peek).read_bytes() if self.peek_ok() else None
        except OSError:
            return None

    def cover_jpeg(self, max_bytes=8_000_000):
        """the picture live.py puts over the ads (the page's little tv shows the same one), or None."""
        for name in ("nature.jpg", "default-cover.jpg"):
            p = self.assets / name
            try:
                if p.stat().st_size <= max_bytes:
                    return p.read_bytes()
            except OSError:
                pass
        return None

    def _marks(self):
        """marks.jsonl as dicts, with undone ones dropped (an undo line names the ts it cancels)."""
        out = []
        try:
            with open(self.dir / "marks.jsonl") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            return []
        gone = {m.get("undo_ts") for m in out if m.get("kind") == "undo"}
        return [m for m in out if m.get("kind") != "undo" and m.get("ts") not in gone]

    def label_count(self):
        """labels saved (all time, undone ones excluded): the train-mode counter."""
        return len(self._marks())

    def label_stats(self, recent_s=180.0):
        """today: how often you checked the detector and how often it was already right; recent taps for the chart."""
        now = self.clock()
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        ms = [m for m in self._marks() if isinstance(m.get("ts"), (int, float)) and m.get("src") != "review"
              and time.strftime("%Y-%m-%d", time.localtime(m["ts"])) == today]
        right = sum(1 for m in ms if m.get("src") == "remote-confirm")
        return {"checked_today": len(ms), "right_today": right, "fixed_today": len(ms) - right,
                "recent_marks": [[round(m["ts"], 1), m.get("kind")] for m in ms if now - m["ts"] <= recent_s],
                "can_undo": bool(ms) and now - ms[-1]["ts"] <= UNDO_S}

    def sample(self):
        """one status.json sample for the train-mode chart (the remote's insight thread, ~1 a second)."""
        s = ctl.read_status(self.dir, now=self.clock())
        self.insight.add(s)
        self.nerd.add(s)

    def nerd_view(self, since=0.0):
        """everything on the debug page: what the detector says, how the pi is doing. never what's on."""
        s = ctl.read_status(self.dir, now=self.clock())
        st = self.label_stats()
        return self.nerd.view(s, since, {"total": self.label_count(), "checked_today": st["checked_today"],
                                         "right_today": st["right_today"], "fixed_today": st["fixed_today"]})

    def guide_old(self):
        return (self.guide.age_s() or 0) > GUIDE_NOW_S

    def guide_view(self):
        """an old list is only channel names: yesterday's games must not be shown as on now while a new one loads."""
        ch = self.guide.listed()
        if self.guide_old():
            ch = [{**c, "now": None, "next": None, "sports": False} for c in ch]
        return {"fetched_at": self.guide.fetched_at, "age_s": self.guide.age_s(), "error": self.guide.error,
                "channels": ch, "sections": sections(ch, self.favorites)}

    def _say(self, text, secs=8.0):
        self.note = (text, self.clock() + secs)

    # ----- actions -----

    def act(self, action, body=None):
        """returns a short message for the page; raises ActionError (shown as is) or KeyError (unknown action)."""
        if action not in self.ACTIONS:
            raise KeyError(action)
        r = getattr(self, "do_" + action)(body or {})
        self._now_at = None   # the next state poll reads the tab again
        return r

    def do_pause(self, _):
        # first: the healer un-pauses a video paused for 45 s unless control.json says the person did it
        ctl.write_control(self.dir, user_paused=True)
        try:
            if self.click("pause") or self.video("v.pause()"):
                return "paused"
            err = ActionError("no video to pause")
        except ActionError as e:
            err = e
        ctl.write_control(self.dir, user_paused=False)   # nothing was paused: do not tie the healer's hands
        raise err

    def do_play(self, _):
        ctl.write_control(self.dir, user_paused=False)
        if not self.click("play"):
            if not self.video("v.play()"):
                raise ActionError("no video to play")
        return "playing"

    def do_playpause(self, body):
        n, err = self.now_playing(fresh=True)
        if n is None:
            raise ActionError(err or "can't reach the tv tab")
        return self.do_play(body) if n.get("paused") else self.do_pause(body)

    def do_back(self, _):
        # the "Back 15 seconds" button ignores a js click (measured): move the video instead
        if not self.video("v.currentTime = Math.max(0, v.currentTime - 15)"):
            raise ActionError("no video")
        return "back 15 s"

    def do_forward(self, _):
        if not self.video("v.currentTime = v.currentTime + 15"):   # past the live edge clamps to live
            raise ActionError("no video")
        return "forward 15 s"

    def do_live(self, _):
        ctl.write_control(self.dir, user_paused=False)
        if not self.click("forward_live"):
            # no button (already live, or the controls are hidden): a big seek clamps to the live edge
            if not self.video("v.currentTime = v.currentTime + 86400; if (v.paused) v.play()"):
                raise ActionError("no video")
        else:
            self.video("if (v.paused) v.play()")
        return "jumped to live"

    def do_captions(self, _):
        r = self.click("captions")
        if not r:
            raise ActionError("no captions button right now")
        return "captions"

    def do_reload(self, _):
        ctl.write_control(self.dir, user_paused=False)
        self._tv_call("Page.reload")
        self.spawn(self._nudge)
        return "reloading the stream"

    def do_adswap_on(self, _):
        ctl.write_control(self.dir, enabled=True)
        return "adswap on"

    def do_adswap_off(self, _):
        ctl.write_control(self.dir, enabled=False)
        return "adswap off: nothing will be covered"

    def do_show_password(self, _):
        """sd card image only: ask the setup service (root) to put the box's admin password on the tv for a minute. it
        never comes through here: this page is plain http, and anyone on the wi-fi can open it."""
        if not CARD_DIR.is_dir():
            raise ActionError("this box has no password card")
        (self.dir / "show-password").touch()
        return "look at your tv"

    def do_nerd_on(self, _):
        self.nerd.set(True)
        return "nerd mode on: open /nerd"

    def do_nerd_off(self, _):
        self.nerd.set(False)
        return "nerd mode off"

    def _mark(self, kind, src="remote"):
        """a training label: what live.py saw at the tap (status.json), plus the tab's own time if live.py is down."""
        s = ctl.read_status(self.dir, now=self.clock())
        n, _ = self.now_playing()
        fields = {"url": s.get("url") or (n or {}).get("url"), "video_t": s.get("video_t"), "state": s.get("state"),
                  "p_ad": s.get("p_ad"), "covered": s.get("covered"), "alive": bool(s.get("alive")), "src": src}
        if fields["video_t"] is None and n:
            fields["video_t"] = n.get("t")
        ch = self.guide.by_url(fields["url"])
        if ch:
            fields["channel"] = ch["name"]
        ctl.add_mark(self.dir, kind, now=self.clock(), **fields)

    def do_not_ad(self, _):
        ctl.write_control(self.dir, now=self.clock(), override=("tv", 120))
        self._mark("not_ad")
        return "showing the tv for 2 min (saved as not an ad)"

    def do_is_ad(self, _):
        ctl.write_control(self.dir, now=self.clock(), override=("cover", 90))
        self._mark("ad")
        return "covering for 90 s (saved as an ad)"

    def do_train_on(self, _):
        ctl.write_control(self.dir, now=self.clock(), train=True)
        return "train mode on: the tv shows a small peek during breaks; tap ad / show to teach it"

    def do_train_off(self, _):
        ctl.write_control(self.dir, now=self.clock(), train=False)
        return "train mode off"

    # live.py --show-head: which detector covers (control.json "mode"); without --show-head live.py ignores it
    def do_mode_auto(self, _):
        ctl.write_control(self.dir, now=self.clock(), mode="auto")
        return "detector: auto (survivor by its title, everything else sports)"

    def do_mode_sports(self, _):
        ctl.write_control(self.dir, now=self.clock(), mode="sports")
        return "detector: sports"

    def do_mode_show(self, _):
        ctl.write_control(self.dir, now=self.clock(), mode="show")
        return "detector: show (survivor head)"

    def do_confirm(self, body):
        """train mode: 'yes, the detector is right' (ad while covered, show while not). a label, no override."""
        kind = body.get("kind")
        if kind not in ("ad", "not_ad"):
            raise ActionError("confirm needs kind ad or not_ad")
        self._mark(kind, src="remote-confirm")
        return "saved: " + ("ad" if kind == "ad" else "show")

    def do_undo_label(self, _):
        """take back the last tap (within UNDO_S). a correction's override is cancelled too. review verdicts are not
        undone here (tap the other button on the review card instead)."""
        ms = [m for m in self._marks() if m.get("src") != "review"]
        if not ms or self.clock() - ms[-1].get("ts", 0) > UNDO_S:
            raise ActionError("nothing to undo")
        last = ms[-1]
        ctl.add_mark(self.dir, "undo", now=self.clock(), undo_ts=last["ts"])
        if last.get("src") == "remote":
            ctl.write_control(self.dir, override=None)
        return "undone"

    # ----- morning-after review (--rec-dir) -----

    def review_page(self, offset=0, limit=10):
        """covers newest first, with the last review verdict of each (None = not reviewed yet)."""
        if self.covers is None:
            raise ActionError("review is off (start the remote with --rec-dir)")
        offset, limit = max(0, min(int(offset), 100000)), max(1, min(int(limit), 20))
        page, more = self.covers.page(offset, limit)
        verdicts = {m.get("cover"): m.get("kind") for m in self._marks() if m.get("src") == "review"}
        out = []
        for c in page:
            ch = self.guide.by_url(c.get("url"))
            out.append({**c, "verdict": verdicts.get(c["id"]), "channel": ch["name"] if ch else None})
        return {"covers": out, "more": more, "offset": offset}

    def review_thumb(self, session, frame, max_bytes=2_000_000):
        """the jpeg bytes of one saved frame, or None (off, bad name, outside the folder, missing, too big)."""
        p = self.covers.thumb_path(session, frame) if self.covers is not None else None
        try:
            if p is None or p.stat().st_size > max_bytes:
                return None
            return p.read_bytes()
        except OSError:
            return None

    def do_review(self, body):
        """one verdict on one cover: {"cover": id, "kind": "ad" | "not_ad"}. the label's fields come from the
        recorder's files, never from the phone. a later verdict on the same cover replaces it."""
        if self.covers is None:
            raise ActionError("review is off (start the remote with --rec-dir)")
        kind = body.get("kind")
        if kind not in ("ad", "not_ad"):
            raise ActionError("review needs kind ad or not_ad")
        c = self.covers.find(body.get("cover"))
        if c is None:
            raise ActionError("no such cover (the list may be out of date)")
        fields = {k: c[k] for k in ("session", "start", "end", "length", "t_start", "t_end", "frames", "url",
                                    "watch_id", "ended_by", "p_max", "shown", "flags")}
        ctl.add_mark(self.dir, kind, now=self.clock(), src="review", cover=c["id"], **fields)
        return "saved: " + ("an ad" if kind == "ad" else "not an ad")

    def insight_loop(self, stop, every_s=1.0):
        while not stop.wait(every_s):
            try:
                self.sample()
            except Exception as e:   # never let the chart take the remote down
                log.debug("insight sample failed: %s", e)

    def do_cancel_override(self, _):
        ctl.write_control(self.dir, override=None)
        return "back to the detector"

    def do_refresh_guide(self, _):
        if self.guide.refreshing:
            return "already refreshing the guide"
        if self.guide.tried_at is not None and self.clock() - self.guide.tried_at < self.guide.min_gap_s:
            if self.guide.error:
                raise ActionError("the guide could not be read just now; try again in a minute")
            return "the guide was just refreshed"
        self.spawn(self.guide.refresh)
        return "refreshing the guide (20 s, or a few minutes on a small Pi)"

    def do_tune(self, body):
        key = body.get("channel")
        ch = self.guide.by_key(key) if isinstance(key, str) else None
        if ch is None:
            raise ActionError("unknown channel (refresh the guide)")
        url = ch.get("url")
        if not is_watch_url(url):
            if not ch.get("join"):
                raise ActionError(f"can't open {ch['name']} from here")
            self._say(f"opening {ch['name']}...", 30)
            self.spawn(lambda: self._join_and_tune(ch))
            return f"opening {ch['name']} (takes ~20 s)"
        self._go(url)
        self._say(f"switching to {ch['name']}")
        return f"switching to {ch['name']}"

    def _go(self, url):
        if not is_watch_url(url):   # last line of defence: only our own, checked watch urls
            raise ActionError("not a youtube tv watch url")
        ctl.write_control(self.dir, user_paused=False)
        self._tv("location.href = %s; true" % json.dumps(url))
        self.spawn(self._nudge)

    def _join_and_tune(self, ch):
        try:
            url = self._with_scratch(lambda cdp: join_live(cdp, self.scratch_ids, ch["name"], sleep=self.sleep,
                                                                clock=self.mono))
        except Exception as e:
            log.error("join live %s failed: %s", ch["name"], e)
            url = None
        if not is_watch_url(url):
            self._say(f"can't open {ch['name']} from here", 20)
            return False
        try:
            self._go(url)
        except ActionError as e:
            self._say(str(e), 20)
            return False
        self._say(f"switching to {ch['name']}")
        return True

    def _nudge(self):
        """a new page sometimes sits paused at 0: press play once, unless the person paused it."""
        self.sleep(self.nudge_s)
        try:
            n, _ = self.now_playing(fresh=True)
            if n and n.get("paused") and not ctl.read_control(self.dir)["user_paused"]:
                log.info("nudge: the new page is paused; pressing play once")
                self.video("v.play()")
                return True
        except Exception as e:
            log.warning("nudge failed: %s", e)
        return False

    def guide_ready(self):
        """is there a youtube tv to read a guide from: chromium is up, and on it, and signed in."""
        url = str((self.now_playing()[0] or {}).get("url") or "")
        return url.startswith(TV_HOST) and not url.startswith(TV_HOST + "welcome")

    def signed_out(self):
        """on youtube tv's welcome page or google's sign-in: there is no guide to read yet."""
        url = str((self.now_playing()[0] or {}).get("url") or "")
        return url.startswith(TV_HOST + "welcome") or url.startswith("https://accounts.google.com/")

    def phone_seen(self):
        self.phone_at = self.mono()

    def phone_open(self):
        return self.phone_at is not None and self.mono() - self.phone_at < PHONE_S

    def playing(self):
        n = self.now_playing()[0] or {}
        return bool(n.get("has_video")) and not n.get("paused")

    def guide_loop(self, stop, every_s=GUIDE_EVERY_S, check_s=30.0):
        """background: refresh when the guide is older than every_s and a phone has the remote open or nothing is
        playing. reading it loads a second youtube tv page, and with no phone it would do that next to the game for nobody. without a list, or after a sign-in
        (maybe another account), at once. not before that, and not before chromium is up: it can only fail, takes minutes
        to, and opens a second youtube tv tab behind the sign-in page."""
        new_login = False
        while not stop.is_set():
            ready = self.guide_ready()
            if not ready:
                new_login = new_login or self.signed_out()
                self.guide.not_yet()
            elif (new_login or self.guide.fetched_at is None or self.phone_open()
                  or not self.playing()) and self.guide.due(every_s):
                self.guide.refresh()
                new_login = False
            stop.wait(check_s if ready and self.guide.fetched_at else 3.0)


# ---------- http ----------

def client_ok(addr):
    """private (home lan) or loopback clients only."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private


def host_ok(host):
    """the Host header must name this box by ip, localhost or a .local name: a dns-rebinding page has its own."""
    if not host:
        return False
    host = host.strip().lower()
    if host.startswith("["):
        h = host[1:host.find("]")] if "]" in host else ""
    else:
        h = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if h == "localhost" or (h.endswith(".local") and re.fullmatch(r"[a-z0-9.-]+", h)):
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def png_icon(size=180):
    """the home-screen icon (no files to ship): skipper's mark, a tv half covered in orange. tiny png from zlib."""
    ink, paper, orange = (21, 21, 21), (243, 241, 234), (255, 122, 51)

    def box(u, v, x0, y0, x1, y1, r):      # inside a rounded rectangle, in 32nds like the site's favicon
        dx, dy = max(x0 + r - u, u - x1 + r, 0), max(y0 + r - v, v - y1 + r, 0)
        return x0 <= u <= x1 and y0 <= v <= y1 and dx * dx + dy * dy <= r * r

    def colour(u, v):
        if box(u, v, 16.6, 11.1, 23.4, 18.9, .6):
            return orange
        if box(u, v, 5.9, 7.9, 26.1, 22.1, 3) and not box(u, v, 8.1, 10.1, 23.9, 19.9, 1.2):
            return paper
        return paper if box(u, v, 11, 24.4, 21, 26.6, 1.1) else ink

    rows, k = [], 32 / size
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            near = [colour((x + i) * k, (y + j) * k) for i in (.25, .75) for j in (.25, .75)]    # 2x2: smooth edges
            row += bytes(sum(c[n] for c in near) // 4 for n in range(3))
        rows.append(bytes(row))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


MANIFEST = {"name": "tv remote", "short_name": "remote", "start_url": "/", "display": "standalone",
            "background_color": "#0c0c0b", "theme_color": "#0c0c0b",
            "icons": [{"src": "/icon.png", "sizes": "180x180", "type": "image/png"}]}
PAGE = Path(__file__).with_name("remote.html")


def named(page, hostname):
    """the page with the box's name in it, if it has one of its own (the sd card image makes skipper-ab12)."""
    return page.replace(b"{{box}}", hostname.encode() if re.fullmatch(r"skipper-[0-9a-f]{4}", hostname) else b"")


def make_handler(remote, token=None, page=None):
    page_bytes = named(page if page is not None else PAGE.read_bytes(), socket.gethostname().lower())
    icon = png_icon()

    class Handler(BaseHTTPRequestHandler):
        server_version = "adswap-remote"
        sys_version = ""

        def log_message(self, fmt, *args):
            log.debug("http %s " + fmt, self.client_address[0], *args)

        def _send(self, code, body, ctype="application/json", cache="no-store"):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _gate(self, api):
            """True if the request may go on; else the refusal has been sent."""
            if not client_ok(self.client_address[0]):
                log.warning("refused client %s", self.client_address[0])
                self._send(403, {"ok": False, "error": "not from the home network"})
                return False
            if not host_ok(self.headers.get("Host")):
                self._send(403, {"ok": False, "error": "bad host"})
                return False
            if api:
                if self.headers.get(HEADER) != "1":
                    self._send(403, {"ok": False, "error": "missing header"})
                    return False
                if token and not hmac.compare_digest(self.headers.get(TOKEN_HEADER) or "", token):
                    self._send(401, {"ok": False, "error": "wrong or missing token (open the page with ?token=...)"})
                    return False
            return True

        def do_GET(self):
            path = urlsplit(self.path).path
            if not self._gate(path.startswith("/api/")):
                return
            if path in ("/", "/index.html"):
                self._send(200, page_bytes, "text/html; charset=utf-8", cache="no-cache")
            elif path == "/manifest.webmanifest":
                self._send(200, json.dumps(MANIFEST).encode(), "application/manifest+json", cache="no-cache")
            elif path in ("/icon.png", "/apple-touch-icon.png"):
                self._send(200, icon, "image/png", cache="max-age=86400")
            elif path == "/api/state":
                remote.phone_seen()
                self._send(200, {"ok": True, **remote.state()})
            elif path == "/api/peek.jpg":
                jpg = remote.peek_jpeg()
                if jpg is None:
                    self._send(404, {"ok": False, "error": "no peek (live.py --peek) or it is stale"})
                else:
                    self._send(200, jpg, "image/jpeg")
            elif path == "/api/cover.jpg":
                jpg = remote.cover_jpeg()
                if jpg is None:
                    self._send(404, {"ok": False, "error": "no cover picture"})
                else:
                    self._send(200, jpg, "image/jpeg", cache="private, max-age=300")
            elif path == "/nerd":
                self._nerd_page()
            elif path == "/api/nerd":
                self._nerd_data()
            elif path == "/api/guide":
                remote.phone_seen()
                self._send(200, {"ok": True, **remote.guide_view()})
            elif path == "/api/review":
                q = parse_qs(urlsplit(self.path).query)
                try:
                    view = remote.review_page(int((q.get("offset") or ["0"])[0]), int((q.get("limit") or ["10"])[0]))
                except ValueError:
                    self._send(400, {"ok": False, "error": "bad offset / limit"})
                    return
                except ActionError as e:
                    self._send(404, {"ok": False, "error": str(e)})
                    return
                self._send(200, {"ok": True, **view})
            elif path == "/api/review/thumb.jpg":
                q = parse_qs(urlsplit(self.path).query)
                jpg = remote.review_thumb((q.get("s") or [""])[0], (q.get("f") or [""])[0])
                if jpg is None:
                    self._send(404, {"ok": False, "error": "no such frame"})
                else:
                    self._send(200, jpg, "image/jpeg", cache="private, max-age=86400")
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def _nerd_page(self):
            """read per request: a missing or broken nerd.html costs this page only, never the remote."""
            try:
                if remote.nerd.on():
                    self._send(200, nerd.PAGE.read_bytes(), "text/html; charset=utf-8", cache="no-cache")
                    return
            except OSError as e:
                log.warning("nerd page: %s", e)
            self._send(404, b"Nerd mode is off. Turn it on in the remote's settings, or run: skipper nerd on",
                       "text/plain; charset=utf-8")

        def _nerd_data(self):
            if not remote.nerd.on():
                self._send(404, {"ok": False, "error": "nerd mode is off"})
                return
            try:
                since = float((parse_qs(urlsplit(self.path).query).get("since") or ["0"])[0])
                self._send(200, {"ok": True, **remote.nerd_view(since)})
            except ValueError:
                self._send(400, {"ok": False, "error": "bad since"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if not self._gate(True):
                return
            if path != "/api/action":
                self._send(404, {"ok": False, "error": "not found"})
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self._send(415, {"ok": False, "error": "json only"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 < n <= 4096:
                self._send(400, {"ok": False, "error": "bad body"})
                return
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                self._send(400, {"ok": False, "error": "bad json"})
                return
            if not isinstance(body, dict) or not isinstance(body.get("action"), str):
                self._send(400, {"ok": False, "error": "no action"})
                return
            try:
                msg = remote.act(body["action"], body)
            except KeyError:
                self._send(400, {"ok": False, "error": "unknown action"})
                return
            except ActionError as e:
                self._send(200, {"ok": False, "error": str(e)})
                return
            except Exception as e:
                log.exception("action %s failed", body["action"])
                self._send(500, {"ok": False, "error": f"{body['action']} failed ({type(e).__name__})"})
                return
            log.info("action %s from %s: %s", body["action"], self.client_address[0], msg)
            self._send(200, {"ok": True, "msg": msg})

        def do_OPTIONS(self):   # no cors, ever: a preflight from another origin gets nothing it can use
            self._send(405, {"ok": False, "error": "no"})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(remote, host="0.0.0.0", port=8080, token=None):
    return Server((host, port), make_handler(remote, token))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0", help="address to listen on (default: all, i.e. the lan)")
    ap.add_argument("--state-dir", help="status.json / control.json / marks.jsonl / guide.json (default as live.py: "
                                        "$ADSWAP_STATE_DIR or ~/.local/state/adswap)")
    ap.add_argument("--favorites", help="comma separated channel names, in order (default: %s)" % ", ".join(DEFAULT_FAVORITES))
    ap.add_argument("--token", help="optional: also require this token (open the page once with ?token=...)")
    ap.add_argument("--devtools-port", type=int, default=player.PORT)
    ap.add_argument("--peek", metavar="JPG", help="opt-in: the frame live.py --peek writes; train mode shows it on the phone")
    ap.add_argument("--no-guide", action="store_true", help="never scrape the guide (use guide.json as it is)")
    ap.add_argument("--rec-dir", metavar="DIR", help="opt-in: live.py --record's folder (read only); the page gets a "
                                                     "morning-after review of the covers in it. omitted = no review")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
    d = ctl.state_dir(a.state_dir)
    favs = [f.strip() for f in a.favorites.split(",") if f.strip()] if a.favorites else DEFAULT_FAVORITES
    ids = set()
    remote = Remote(d, TvTab(port=a.devtools_port, scratch_ids=ids), lambda: open_cdp(a.devtools_port),
                    favorites=favs, scratch_ids=ids, peek=a.peek, rec_dir=a.rec_dir)
    remote.cleanup()
    stop = threading.Event()
    if not a.no_guide:
        threading.Thread(target=remote.guide_loop, args=(stop,), daemon=True, name="guide").start()
    threading.Thread(target=remote.insight_loop, args=(stop,), daemon=True, name="insight").start()
    httpd = serve(remote, a.bind, a.port, a.token)
    log.info("remote on http://%s:%d/ (state dir %s, %d channels cached)", a.bind, a.port, d, len(remote.guide.channels))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
