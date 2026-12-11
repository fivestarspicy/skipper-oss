"""read a sleeper fantasy football league straight from sleeper's public api (no login, no key; read only).

used by adswap.fantasy (--sleeper-league). one poll = one matchups call for the whole league; the league's users and
rosters are re-read every hour, the nfl week every 10 min, and the player list (5+ MB from sleeper, asked to be
fetched at most once a day) is kept slimmed down in --cache-dir and refreshed daily.

  answers(["alex", "sam"]) -> {"alex": answer, ...}   who = sleeper username, display name or team name
  answer = {"owner", "me": side, "opp": side, "winProb": None}
  side   = {"team", "points", "lineup": [{"id", "short", "name", "pos", "nflTeam", "points"}]}

the same shape the house board's /api/fantasy answers, minus projections / win chance, which the public api lacks.
api docs: https://docs.sleeper.com
"""
import json
import os
import time
import urllib.request

BASE = "https://api.sleeper.app/v1"
STATE_S = 600          # nfl week
LEAGUE_S = 3600        # users + rosters
PLAYERS_S = 86400      # player list


def get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "skipper-fantasy"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def slim_players(raw):
    """sleeper's player dict -> {id: {"short", "name", "pos", "team"}}, a few % of the size."""
    out = {}
    for pid, p in (raw or {}).items():
        if not isinstance(p, dict):
            continue
        first, last, pos = p.get("first_name") or "", p.get("last_name") or "", p.get("position") or ""
        if pos == "DEF":
            short = f"{last or pid} D"
        else:
            short = f"{first[:1]}. {last}".strip(". ") if last else first
        out[pid] = {"short": short or pid, "name": f"{first} {last}".strip() or pid, "pos": pos, "team": p.get("team")}
    return out


def _norm(s):
    return " ".join(str(s or "").lower().replace("’", "'").split())


class Sleeper:
    def __init__(self, league_id, cache_dir=None, base=BASE, get=get_json, clock=time.time):
        self.league_id, self.base, self.get, self.clock = str(league_id), base.rstrip("/"), get, clock
        self.cache_dir = cache_dir or os.path.expanduser("~/.cache/skipper")
        self._state = (0.0, None)      # (fetched at, state)
        self._league = (0.0, None)     # (fetched at, (users, rosters))
        self._players = (0.0, None)    # (fetched at, slim dict)
        self.others = []               # the league's other matchups at the last poll: (team, pts, team, pts)

    # ---- slow-changing parts, cached ----
    def week(self):
        t, st = self._state
        if st is None or self.clock() - t > STATE_S:
            st = self.get(f"{self.base}/state/nfl")
            self._state = (self.clock(), st)
        return int(st.get("display_week") or st.get("week") or 1)

    def league(self):
        t, lg = self._league
        if lg is None or self.clock() - t > LEAGUE_S:
            users = self.get(f"{self.base}/league/{self.league_id}/users") or []
            rosters = self.get(f"{self.base}/league/{self.league_id}/rosters") or []
            lg = (users, rosters)
            self._league = (self.clock(), lg)
        return lg

    def players(self):
        t, pl = self._players
        if pl is not None and self.clock() - t <= PLAYERS_S:
            return pl
        path = os.path.join(self.cache_dir, "sleeper-players.json")
        try:   # the file on disk first: a restart must not cost another 5 MB download
            if self.clock() - os.path.getmtime(path) <= PLAYERS_S:
                with open(path) as f:
                    pl = json.load(f)
                self._players = (os.path.getmtime(path), pl)
                return pl
        except (OSError, ValueError):
            pass
        try:
            pl = slim_players(self.get(f"{self.base}/players/nfl", timeout=60))
            os.makedirs(self.cache_dir, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump(pl, f)
            os.replace(tmp, path)
        except Exception:
            if pl is None:   # no fresh list: an old file beats none, none beats crashing (ids show instead of names)
                try:
                    with open(path) as f:
                        pl = json.load(f)
                except (OSError, ValueError):
                    pl = {}
        self._players = (self.clock(), pl)
        return pl

    # ---- per poll ----
    def teams(self):
        """roster_id -> {"owner", "team", "keys": names that pick this roster}."""
        users, rosters = self.league()
        by_user = {u.get("user_id"): u for u in users if isinstance(u, dict)}
        out = {}
        for r in rosters:
            if not isinstance(r, dict):
                continue
            owners = [by_user.get(r.get("owner_id"))] + [by_user.get(c) for c in (r.get("co_owners") or [])]
            owners = [u for u in owners if u]
            u = owners[0] if owners else {}
            team = ((u.get("metadata") or {}).get("team_name")) or u.get("display_name") or f"Team {r.get('roster_id')}"
            keys = {_norm(team)}
            for o in owners:
                keys |= {_norm(o.get("display_name")), _norm(o.get("username")), _norm(o.get("user_id"))}
            out[r.get("roster_id")] = {"owner": u.get("display_name") or team, "team": team, "keys": keys - {""}}
        return out

    def _side(self, m, team, players):
        pts = m.get("players_points") or {}
        lineup = []
        for i, pid in enumerate(m.get("starters") or []):
            if not pid or pid == "0":   # an empty slot
                continue
            p = players.get(pid) or {}
            sp = m.get("starters_points") or []
            lineup.append({"id": pid, "short": p.get("short") or pid, "name": p.get("name") or pid, "pos": p.get("pos"),
                           "nflTeam": p.get("team") or (pid if pid.isalpha() else None),
                           "points": pts.get(pid, sp[i] if i < len(sp) else 0)})
        return {"team": team, "points": m.get("points") or 0, "lineup": lineup}

    def poll(self):
        """this week's matchups: [(side a, side b or None)], each side with its roster's names."""
        week, teams, players = self.week(), self.teams(), self.players()
        rows = self.get(f"{self.base}/league/{self.league_id}/matchups/{week}") or []
        groups = {}
        for m in rows:
            if isinstance(m, dict) and m.get("matchup_id") is not None:
                groups.setdefault(m["matchup_id"], []).append(m)
        pairs = []
        for mid in sorted(groups):
            sides = []
            for m in groups[mid][:2]:
                t = teams.get(m.get("roster_id")) or {"owner": "?", "team": f"Team {m.get('roster_id')}", "keys": set()}
                s = self._side(m, t["team"], players)
                s["_owner"], s["_keys"] = t["owner"], t["keys"]
                sides.append(s)
            pairs.append((sides[0], sides[1] if len(sides) > 1 else None))
        return pairs

    def answers(self, keys):
        pairs = self.poll()
        out = {}
        for k in keys:
            nk = _norm(k)
            for a, b in pairs:
                for me, opp in ((a, b), (b, a)):
                    if me is not None and nk in me["_keys"]:
                        out[k] = {"owner": me["_owner"], "winProb": None, "me": _clean(me),
                                  "opp": _clean(opp) if opp else {"team": "bye", "points": 0, "lineup": []}}
        mine = {id(s) for a, b in pairs for s in (a, b) if s is not None and any(_norm(k) in s["_keys"] for k in keys)}
        self.others = [(a["team"], a["points"], b["team"], b["points"]) for a, b in pairs
                       if b is not None and id(a) not in mine and id(b) not in mine]
        return out


def _clean(side):
    return {k: v for k, v in side.items() if not k.startswith("_")}
