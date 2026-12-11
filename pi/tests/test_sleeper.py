import json
import os
import tempfile
import unittest

from adswap import fantasy, sleeper

L = "123"
USERS = [{"user_id": "u1", "display_name": "alexffl", "metadata": {"team_name": "Bye Week Heroes"}},
         {"user_id": "u2", "display_name": "rivalffl", "metadata": {"team_name": "Fourth and Long"}},
         {"user_id": "u3", "display_name": "samffl", "metadata": {"team_name": "Sam’s Sunday Squad"}},
         {"user_id": "u4", "display_name": "romeffl", "metadata": {}},
         {"user_id": "u5", "display_name": "solo"}, {"user_id": "u6", "display_name": "other"}]
ROSTERS = [{"roster_id": 4, "owner_id": "u1"}, {"roster_id": 10, "owner_id": "u2"},
           {"roster_id": 5, "owner_id": "u3"}, {"roster_id": 8, "owner_id": "u4"},
           {"roster_id": 1, "owner_id": "u5"}, {"roster_id": 2, "owner_id": "u6", "co_owners": ["u5x"]}]
MATCHUPS = [
    {"roster_id": 4, "matchup_id": 6, "points": 115.18, "starters": ["4984", "SEA", "0"],
     "starters_points": [32.68, 8.0, 0], "players_points": {"4984": 32.68, "SEA": 8.0, "9999": 4.0}},
    {"roster_id": 10, "matchup_id": 6, "points": 129.12, "starters": ["4034"], "players_points": {"4034": 24.8}},
    {"roster_id": 5, "matchup_id": 5, "points": 127.38, "starters": ["4017"], "players_points": {"4017": 29.68}},
    {"roster_id": 8, "matchup_id": 5, "points": 114.08, "starters": [], "players_points": {}},
    {"roster_id": 1, "matchup_id": 1, "points": 90.0, "starters": []},
    {"roster_id": 2, "matchup_id": 1, "points": 99.5, "starters": []},
]
PLAYERS = {"4984": {"first_name": "Josh", "last_name": "Allen", "position": "QB", "team": "BUF"},
           "SEA": {"first_name": "Seattle", "last_name": "Seahawks", "position": "DEF", "team": "SEA"},
           "4034": {"first_name": "Christian", "last_name": "McCaffrey", "position": "RB", "team": "SF"},
           "4017": {"first_name": "Ja'Marr", "last_name": "Chase", "position": "WR", "team": "CIN"}, "bad": None}


class FakeApi:
    def __init__(self):
        self.calls = []
        self.fail_players = False

    def __call__(self, url, timeout=10):
        path = url.split("/v1", 1)[1]
        self.calls.append(path)
        if path == "/state/nfl":
            return {"week": 13, "display_week": 13, "season": "2026"}
        if path == f"/league/{L}/users":
            return USERS
        if path == f"/league/{L}/rosters":
            return ROSTERS
        if path == f"/league/{L}/matchups/13":
            return MATCHUPS
        if path == "/players/nfl":
            if self.fail_players:
                raise OSError("down")
            return PLAYERS
        raise AssertionError(path)


class SleeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.api = FakeApi()
        self.s = sleeper.Sleeper(L, cache_dir=self.tmp.name, base="https://x/v1", get=self.api, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_slim_players(self):
        p = sleeper.slim_players(PLAYERS)
        self.assertEqual(p["4984"], {"short": "J. Allen", "name": "Josh Allen", "pos": "QB", "team": "BUF"})
        self.assertEqual(p["SEA"]["short"], "Seahawks D")
        self.assertNotIn("bad", p)

    def test_answers_by_username_team_or_display(self):
        a = self.s.answers(["alexffl", "sam's sunday squad", "nobody"])
        self.assertEqual(set(a), {"alexffl", "sam's sunday squad"})
        me = a["alexffl"]
        self.assertEqual(me["owner"], "alexffl")
        self.assertEqual(me["me"]["team"], "Bye Week Heroes")
        self.assertEqual(me["opp"]["team"], "Fourth and Long")
        self.assertEqual(me["me"]["points"], 115.18)
        self.assertEqual([(p["short"], p["nflTeam"], p["points"]) for p in me["me"]["lineup"]],
                         [("J. Allen", "BUF", 32.68), ("Seahawks D", "SEA", 8.0)])   # empty slot "0" skipped
        self.assertEqual(a["sam's sunday squad"]["opp"]["team"], "romeffl")
        self.assertEqual(self.s.others, [("solo", 90.0, "other", 99.5)])   # mine left out

    def test_caching(self):
        self.s.answers(["samffl"])
        self.s.answers(["samffl"])
        self.assertEqual(self.api.calls.count("/players/nfl"), 1)
        self.assertEqual(self.api.calls.count(f"/league/{L}/users"), 1)
        self.assertEqual(self.api.calls.count(f"/league/{L}/matchups/13"), 2)
        # a restart reads the player list from disk, not from sleeper
        s2 = sleeper.Sleeper(L, cache_dir=self.tmp.name, base="https://x/v1", get=self.api, clock=lambda: os.path.getmtime(
            os.path.join(self.tmp.name, "sleeper-players.json")) + 60)
        s2.answers(["samffl"])
        self.assertEqual(self.api.calls.count("/players/nfl"), 1)

    def test_players_down_shows_ids(self):
        self.api.fail_players = True
        a = self.s.answers(["samffl"])
        self.assertEqual(a["samffl"]["me"]["lineup"][0]["short"], "4017")

    def test_through_the_board(self):
        b = fantasy.Board(["Alex=alexffl", "Sam=samffl"])
        fantasy.poll(b, self.s, 0.0)
        self.assertEqual(b.overlay_lines(fantasy.tv_teams("Bills at Patriots"), 0.0),
                         ["Alex 115.2 – 129.1  ▼13.9", "Sam 127.4 – 114.1  ▲13.3", "on now: J. Allen 32.7 (A)"])
        self.assertEqual(b.cover_lines(self.s.others),
                         ["Alex 115.2 – 129.1  ▼13.9", "vs Fourth and Long", "Sam 127.4 – 114.1  ▲13.3",
                          "vs romeffl", "solo 90.0 – 99.5 other"])

    def test_nobody_found(self):
        with self.assertRaises(RuntimeError):
            fantasy.poll(fantasy.Board(["nobody"]), self.s, 0.0)


if __name__ == "__main__":
    unittest.main()
