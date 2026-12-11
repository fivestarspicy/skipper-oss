"""fantasy football score for the tv: a poller that writes two small text files, one for the ad cover, one for the
corner overlay over the game.

  python -m adswap.fantasy --sleeper-league 1180000000000000000 --who alex,sam

every --every-s seconds (30) it reads this week's matchups of a sleeper league from sleeper's public api
(adswap/sleeper.py: no login, no key; the league id is the long number in the league's sleeper.com url) and writes,
atomically:

  --overlay-out (over the game: small, always on, adswap.fantasy_overlay)
    Alex 115.2 – 129.1  ▼13.9
    Sam 127.4 – 114.1  ▲13.3
    on now: J. Allen 29.7 (S) · J. Chase 31.2 (A)        <- only when a starter plays in the game on the tv
    +6.0 J. Allen (S)                                     <- instead, for a minute after a starter scores

  --out (the ad cover, lots of room, cover.py --ticker / live.py --cover-ticker)
    Alex 115.2 – 129.1  ▼13.9
    vs Fourth and Long  ·  last 10m +6.2 / +0.0
    Sam 127.4 – 114.1  ▲13.3
    vs Gridiron Gang
    Gridiron Gang 98.0 – 101.3 Gridiron Gang              <- the rest of the league, as room allows

"the game on the tv" = the teams named in live.py's status.json show.title (e.g. "NFL Football: Seahawks at
Cowboys"); a title that names no nfl team (news, survivor) shows no "on now" line. readers show a file only while it
is fresh (< 3 min old), so a dead board or a stopped poller just takes the score off the tv. a failed poll leaves the
files alone. stdlib only.

--who = sleeper usernames, display names or team names; "Alex=alexffl" shows "Alex" on the tv. instead of sleeper, --board-url reads a lan "house board"
that answers /api/fantasy?who=NAME in the same shape plus projections and win chance: owner, me / opp {team, points,
projected, yetToPlay, lineup: [{id, short, name, nflTeam, points}]}, winProb (0-1).
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

FRESH_S = 180       # readers ignore a file older than this
WINDOW_S = 600      # "last 10m" change
FLASH_S = 60        # how long "+6.0 J. Allen" stays up
FLASH_MIN = 2.0     # smallest jump that flashes (a catch or two in ppr does not)
COVER_LINES = 8     # the most lines the ad cover shows

# nfl team abbreviation (as the board writes nflTeam) -> words a tv listing may use. cities shared by two teams
# (new york, los angeles) are left out: only the nickname decides those.
TEAMS = {
    "ARI": ("cardinals", "arizona"), "ATL": ("falcons", "atlanta"), "BAL": ("ravens", "baltimore"),
    "BUF": ("bills", "buffalo"), "CAR": ("panthers", "carolina"), "CHI": ("bears", "chicago"),
    "CIN": ("bengals", "cincinnati"), "CLE": ("browns", "cleveland"), "DAL": ("cowboys", "dallas"),
    "DEN": ("broncos", "denver"), "DET": ("lions", "detroit"), "GB": ("packers", "green bay"),
    "HOU": ("texans", "houston"), "IND": ("colts", "indianapolis"), "JAX": ("jaguars", "jacksonville"),
    "KC": ("chiefs", "kansas city"), "LV": ("raiders", "las vegas"), "LAC": ("chargers",), "LAR": ("rams",),
    "MIA": ("dolphins", "miami"), "MIN": ("vikings", "minnesota"), "NE": ("patriots", "new england"),
    "NO": ("saints", "new orleans"), "NYG": ("giants",), "NYJ": ("jets",), "PHI": ("eagles", "philadelphia"),
    "PIT": ("steelers", "pittsburgh"), "SF": ("49ers", "niners", "san francisco"), "SEA": ("seahawks", "seattle"),
    "TB": ("buccaneers", "bucs", "tampa bay"), "TEN": ("titans", "tennessee"), "WAS": ("commanders", "washington"),
}


def default_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def _num(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def f1(x):
    return f"{x:.1f}"


def tv_teams(title):
    """the nfl teams a program title names, e.g. 'NFL Football: Seahawks at Cowboys' -> {'SEA', 'DAL'}."""
    t = " " + re.sub(r"[^a-z0-9]+", " ", (title or "").lower()) + " "
    return {ab for ab, words in TEAMS.items() if any(f" {w} " in t for w in words)}


def _starters(side):
    return [p for p in (side.get("lineup") or []) if isinstance(p, dict)]


def _short(p):
    return p.get("short") or p.get("name") or "?"


class Owner:
    """one owner's matchup over time: the last WINDOW_S of scores, each starter's last points (for the flash)."""

    def __init__(self, key, label=None):
        self.key, self.label, self.name, self.d = key, label, label or key.capitalize(), None
        self.hist = []      # (t, me, opp)
        self.last_pts = {}  # player id -> points at the previous poll

    def update(self, d, now):
        """take a new board answer; returns [(jump, player)] for starters who gained >= FLASH_MIN since last poll."""
        self.d, self.name = d, (self.label or d.get("owner") or self.key.capitalize())
        me, op = _num(d["me"].get("points")), _num(d["opp"].get("points"))
        self.hist.append((now, me, op))
        self.hist = [h for h in self.hist if now - h[0] <= WINDOW_S]
        jumps = []
        for p in _starters(d["me"]):
            pid, pts = p.get("id") or _short(p), _num(p.get("points"))
            if pid in self.last_pts and pts - self.last_pts[pid] >= FLASH_MIN:
                jumps.append((pts - self.last_pts[pid], p))
            self.last_pts[pid] = pts
        return jumps

    def score_line(self):
        me, op = self.hist[-1][1], self.hist[-1][2]
        gap = me - op
        return f"{self.name} {f1(me)} – {f1(op)}  {'▲' if gap >= 0 else '▼'}{f1(abs(gap))}"

    def detail_line(self):
        d, parts = self.d, []
        if d["opp"].get("team"):
            parts.append(f"vs {d['opp']['team']}")
        pm, po = d["me"].get("projected"), d["opp"].get("projected")
        if pm is not None or po is not None:
            parts.append(f"proj {f1(_num(pm))} – {f1(_num(po))}")
        wp = d.get("winProb")
        if isinstance(wp, (int, float)) and not isinstance(wp, bool) and 0.02 <= wp <= 0.98:
            parts.append(f"win {round(wp * 100)}%")   # 0 / 1 = already decided, says nothing new
        ym, yo = d["me"].get("yetToPlay"), d["opp"].get("yetToPlay")
        if isinstance(ym, int) and isinstance(yo, int) and (ym or yo):
            parts.append(f"{ym} to play vs {yo}")
        dm, do = self.hist[-1][1] - self.hist[0][1], self.hist[-1][2] - self.hist[0][2]
        if abs(dm) >= 0.05 or abs(do) >= 0.05:
            parts.append(f"last 10m {dm:+.1f} / {do:+.1f}")
        return "  ·  ".join(parts)


class Board:
    """all owners; makes the cover lines and the overlay lines."""

    def __init__(self, keys):
        """keys: 'sam' or 'Sam=samffl' (shown as Sam, looked up as samffl)."""
        self.owners = []
        for k in keys:
            label, _, key = k.rpartition("=")
            self.owners.append(Owner(key.strip(), label.strip() or None))
        self.flash = None   # (until, text)

    def _tag(self, o):
        return f" ({o.name[:1]})" if len(self.owners) > 1 else ""

    def update(self, answers, now):
        """answers: {key: board answer}; an owner missing this round keeps its last numbers."""
        best = None
        for o in self.owners:
            if answers.get(o.key) is not None:
                for dp, p in o.update(answers[o.key], now):
                    if best is None or dp > best[0]:
                        best = (dp, f"+{f1(dp)} {_short(p)}{self._tag(o)}")
        if best is not None:
            self.flash = (now + FLASH_S, best[1])

    def live(self):
        return [o for o in self.owners if o.d is not None]

    def cover_lines(self, others=()):
        """per owner a score line + a detail line, then the league's other matchups while there is room."""
        out = []
        for o in self.live():
            out.append(o.score_line())
            dl = o.detail_line()
            if dl:
                out.append(dl)
        for ta, pa, tb, pb in others:
            if len(out) >= COVER_LINES:
                break
            out.append(f"{_trim(ta)} {f1(_num(pa))} – {f1(_num(pb))} {_trim(tb)}")
        return out[:COVER_LINES]

    def overlay_lines(self, teams, now):
        out = [o.score_line() for o in self.live()]
        if self.flash and now < self.flash[0]:
            out.append(self.flash[1])
        elif teams:
            on = [f"{_short(p)} {f1(_num(p.get('points')))}{self._tag(o)}"
                  for o in self.live() for p in _starters(o.d["me"]) if p.get("nflTeam") in teams]
            if on:
                out.append("on now: " + " · ".join(on))
        return out


def _trim(name, n=20):
    name = str(name or "?")
    return name if len(name) <= n else name[:n - 1].rstrip() + "…"


def write_lines(path, lines):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write("".join(ln + "\n" for ln in lines))
    os.replace(tmp, path)


def read_lines(path, now=None, max_lines=3, fresh_s=FRESH_S):
    """the file's non-empty lines, or [] when it is missing, unreadable or stale. never raises."""
    now = time.time() if now is None else now
    try:
        if now - os.path.getmtime(path) >= fresh_s:
            return []
        with open(path) as f:
            return [ln.rstrip() for ln in f.read().splitlines() if ln.strip()][:max_lines]
    except (OSError, UnicodeDecodeError):
        return []


def show_title(state_dir):
    """what live.py says is on the tv (status.json show.title), '' when unknown."""
    try:
        with open(os.path.join(state_dir, "status.json")) as f:
            s = json.load(f)
        return str(((s.get("show") or {}).get("title")) or "")
    except (OSError, ValueError, AttributeError):
        return ""


def fetch(url, who, timeout=8):
    q = urllib.parse.urlencode({"who": who})
    with urllib.request.urlopen(f"{url}{'&' if '?' in url else '?'}{q}", timeout=timeout) as r:
        d = json.load(r)
    if not isinstance(d, dict) or not isinstance(d.get("me"), dict) or not isinstance(d.get("opp"), dict):
        raise ValueError("board answer has no me / opp")
    return d


class HouseBoard:
    """a lan board answering /api/fantasy?who=NAME (one call per owner)."""

    def __init__(self, url):
        self.url, self.others = url, []

    def answers(self, keys):
        out = {}
        for k in keys:
            try:
                out[k] = fetch(self.url, k)
            except Exception as e:   # board down, bad json: keep that owner's last numbers
                print(f"fantasy: {k}:", e, file=sys.stderr, flush=True)
        return out


def poll(board, source, now):
    answers = source.answers([o.key for o in board.owners])
    missing = [o.key for o in board.owners if o.key not in answers]
    if missing and answers:
        print("fantasy: not in this week's matchups:", ", ".join(missing), file=sys.stderr, flush=True)
    if not answers:
        raise RuntimeError("no owner found: check --who against the league's usernames / team names")
    board.update(answers, now)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="adswap.fantasy", description=__doc__.split("\n")[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--sleeper-league", metavar="ID", help="sleeper league id (the number in the league's url)")
    src.add_argument("--board-url", metavar="URL", help="instead: a lan board's /api/fantasy endpoint")
    ap.add_argument("--who", required=True,
                    help="whose matchups, comma separated: sleeper usernames, display names or team names. "
                         "NAME=who shows NAME on the tv (Alex=alexffl,Sam=samffl)")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/skipper"), help="sleeper player list cache")
    ap.add_argument("--out", default=os.path.join(default_dir(), "adswap-ticker.txt"),
                    help="cover lines; give the same path to live.py --cover-ticker")
    ap.add_argument("--overlay-out", default=os.path.join(default_dir(), "adswap-fantasy-overlay.txt"),
                    help="corner lines over the game; give the same path to adswap.fantasy_overlay --lines")
    ap.add_argument("--state-dir", default=os.environ.get("ADSWAP_STATE_DIR") or os.path.expanduser("~/.local/state/adswap"),
                    help="live.py's --state-dir: its status.json says what is on the tv")
    ap.add_argument("--every-s", type=float, default=30.0)
    ap.add_argument("--until", metavar="HH:MM", help="stop at this local time (e.g. 00:30 for one night)")
    ap.add_argument("--once", action="store_true", help="one poll, print both views, write nothing")
    a = ap.parse_args(argv)

    board = Board([w.strip() for w in a.who.split(",") if w.strip()])
    if a.sleeper_league:
        from adswap.sleeper import Sleeper
        source = Sleeper(a.sleeper_league, cache_dir=a.cache_dir)
    else:
        source = HouseBoard(a.board_url)
    stop_at = None
    if a.until:
        h, m = (int(x) for x in a.until.split(":"))
        lt = time.localtime()
        stop_at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))
        if stop_at <= time.time():
            stop_at += 86400
    while True:
        now = time.time()
        try:
            poll(board, source, now)
            title = show_title(a.state_dir)
            over = board.overlay_lines(tv_teams(title), now)
            if a.once:
                print(f"on the tv: {title!r}\n-- overlay --\n" + "\n".join(over)
                      + "\n-- cover --\n" + "\n".join(board.cover_lines(source.others)))
                return 0
            write_lines(a.out, board.cover_lines(source.others))
            write_lines(a.overlay_out, over)
        except Exception as e:
            print("fantasy:", e, file=sys.stderr, flush=True)
            if a.once:
                return 1
        if stop_at is not None and time.time() >= stop_at:
            return 0
        time.sleep(a.every_s)


if __name__ == "__main__":
    sys.exit(main())
