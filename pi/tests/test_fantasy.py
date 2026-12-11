import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from adswap import control, fantasy, fantasy_overlay


def player(pid, short, team, pts):
    return {"id": pid, "short": short, "name": short, "nflTeam": team, "points": pts, "game": {"state": "in"}}


def answer(owner, me, op, lineup=(), pm=None, po=None, wp=None, ym=None, yo=None):
    """the parts of the house board's /api/fantasy answer the poller reads (shape seen 2026-12-08)."""
    return {"owner": owner, "winProb": wp,
            "me": {"points": me, "projected": pm, "yetToPlay": ym, "lineup": list(lineup), "bench": []},
            "opp": {"points": op, "projected": po, "yetToPlay": yo, "lineup": []}}


ALEX = [player("1", "J. Chase", "CIN", 31.2), player("2", "K. Cousins", "MIN", 32.68)]
SAM = [player("3", "J. Allen", "BUF", 29.68), player("4", "L. McConkey", "LAC", 19.2)]


class TvTeams(unittest.TestCase):
    def test_titles(self):
        self.assertEqual(fantasy.tv_teams("NFL Football: Seahawks at Cowboys"), {"SEA", "DAL"})
        self.assertEqual(fantasy.tv_teams("Sunday Night Football: Buffalo Bills at New England Patriots"), {"BUF", "NE"})
        self.assertEqual(fantasy.tv_teams("Monday Night Football: Giants vs. 49ers"), {"NYG", "SF"})
        self.assertEqual(fantasy.tv_teams("Los Angeles Chargers at Tampa Bay Buccaneers"), {"LAC", "TB"})

    def test_no_game(self):
        for t in ("KOMO 4 News Primetime", "Survivor", "", None, "The Jetsons", "Billsville"):
            self.assertEqual(fantasy.tv_teams(t), set(), t)


class BoardLines(unittest.TestCase):
    def test_two_owners_overlay_and_cover(self):
        b = fantasy.Board(["alex", "sam"])
        b.update({"alex": answer("Alex", 115.18, 129.12, ALEX, 120.3, 131.0, 0.23, 2, 1),
                  "sam": answer("Sam", 127.38, 114.08, SAM, wp=1)}, 0.0)
        self.assertEqual(b.overlay_lines(set(), 0.0), ["Alex 115.2 – 129.1  ▼13.9", "Sam 127.4 – 114.1  ▲13.3"])
        self.assertEqual(b.cover_lines(), ["Alex 115.2 – 129.1  ▼13.9", "proj 120.3 – 131.0  ·  win 23%  ·  2 to play vs 1",
                                           "Sam 127.4 – 114.1  ▲13.3"])

    def test_on_now_only_for_the_tv_game(self):
        b = fantasy.Board(["alex", "sam"])
        b.update({"alex": answer("Alex", 1, 2, ALEX), "sam": answer("Sam", 3, 4, SAM)}, 0.0)
        self.assertEqual(b.overlay_lines(fantasy.tv_teams("Bills at Bengals"), 0.0)[-1],
                         "on now: J. Chase 31.2 (A) · J. Allen 29.7 (S)")
        self.assertEqual(len(b.overlay_lines(fantasy.tv_teams("Rams at Chiefs"), 0.0)), 2)

    def test_one_owner_no_tag(self):
        b = fantasy.Board(["sam"])
        b.update({"sam": answer("Sam", 3, 4, SAM)}, 0.0)
        self.assertEqual(b.overlay_lines({"BUF"}, 0.0)[-1], "on now: J. Allen 29.7")

    def test_flash_after_a_score_then_back(self):
        b = fantasy.Board(["alex", "sam"])
        b.update({"alex": answer("Alex", 1, 2, ALEX), "sam": answer("Sam", 3, 4, SAM)}, 0.0)
        up = [dict(p) for p in SAM]
        up[0]["points"] = 35.68
        small = [dict(p) for p in ALEX]
        small[0]["points"] = 32.2   # +1.0: a catch, no flash
        b.update({"alex": answer("Alex", 1, 2, small), "sam": answer("Sam", 9, 4, up)}, 30.0)
        self.assertEqual(b.overlay_lines({"BUF"}, 31.0)[-1], "+6.0 J. Allen (S)")
        self.assertEqual(b.overlay_lines({"BUF"}, 91.0)[-1], "on now: J. Allen 35.7 (S)")

    def test_last_10m_and_a_missing_owner(self):
        b = fantasy.Board(["alex", "sam"])
        b.update({"alex": answer("Alex", 100, 110)}, 0.0)
        b.update({"alex": answer("Alex", 106.2, 110)}, 300.0)
        self.assertEqual(b.cover_lines(), ["Alex 106.2 – 110.0  ▼3.8", "last 10m +6.2 / +0.0"])   # sam never answered
        b.update({"alex": answer("Alex", 106.2, 110)}, 1000.0)
        self.assertEqual(b.cover_lines(), ["Alex 106.2 – 110.0  ▼3.8"])   # the 0 s score left the window

    def test_nulls(self):
        b = fantasy.Board(["x"])
        b.update({"x": answer(None, None, None, [{"short": None}, "junk"], wp=True)}, 0.0)
        self.assertEqual(b.overlay_lines({"BUF"}, 0.0), ["X 0.0 – 0.0  ▲0.0"])


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = os.path.join(self.tmp.name, "ticker.txt")

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_fresh_and_stale(self):
        fantasy.write_lines(self.p, ["a", "", "b", "c", "d"])
        m = os.path.getmtime(self.p)
        self.assertEqual(fantasy.read_lines(self.p, now=m + 10), ["a", "b", "c"])
        self.assertEqual(fantasy.read_lines(self.p, now=m + 10, max_lines=4), ["a", "b", "c", "d"])
        self.assertEqual(fantasy.read_lines(self.p, now=m + 181), [])
        self.assertEqual(os.listdir(self.tmp.name), ["ticker.txt"])   # no tmp left behind

    def test_missing_file(self):
        self.assertEqual(fantasy.read_lines(self.p), [])

    def test_show_title(self):
        sd = control.state_dir(Path(self.tmp.name) / "state")
        self.assertEqual(fantasy.show_title(sd), "")
        control.write_json(sd / "status.json", {"show": {"title": "Seahawks at Cowboys"}})
        self.assertEqual(fantasy.show_title(sd), "Seahawks at Cowboys")
        control.write_json(sd / "status.json", {"show": "weird"})
        self.assertEqual(fantasy.show_title(sd), "")

    def test_overlay_hides_under_a_live_cover(self):
        sd = control.state_dir(Path(self.tmp.name) / "state")
        fantasy.write_lines(self.p, ["score", "more", "third", "fourth"])
        now = os.path.getmtime(self.p) + 5
        self.assertEqual(fantasy_overlay.lines_to_show(self.p, sd, now=now), ["score", "more", "third"])
        control.write_json(sd / "status.json", {"ts": now, "covered": True})
        self.assertEqual(fantasy_overlay.lines_to_show(self.p, sd, now=now), [])
        # a dead live.py's last "covered" (status older than 10 s) does not hide the score
        self.assertEqual(fantasy_overlay.lines_to_show(self.p, sd, now=now + 60), ["score", "more", "third"])

    def test_overlay_styles(self):
        sizes, alphas = fantasy_overlay.styles(["Alex 1.0 – 2.0  ▼1.0", "on now: J. Allen 3.0"])
        self.assertGreater(sizes[0], sizes[1])
        self.assertGreater(alphas[0], alphas[1])


class Poller(unittest.TestCase):
    def setUp(self):
        self.answers = {"alex": json.dumps(answer("Alex", 10, 5, ALEX, 20, 25, 0.4)).encode(),
                        "sam": json.dumps(answer("Sam", 7, 9, SAM)).encode()}
        seen = self.seen = []
        answers = self.answers

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                who = parse_qs(urlparse(self.path).query).get("who", [""])[0]
                seen.append(who)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(answers.get(who, b"{}"))

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/api/fantasy"
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_bad_answer_raises(self):
        with self.assertRaises(ValueError):
            fantasy.fetch(self.url, "nobody")

    def test_once(self):
        self.assertEqual(fantasy.main(["--board-url", self.url, "--who", "alex", "--once", "--state-dir", self.tmp.name]), 0)
        self.assertEqual(fantasy.main(["--board-url", self.url, "--who", "nobody", "--once", "--state-dir", self.tmp.name]), 1)

    def test_loop_writes_both_files(self):
        t = Path(self.tmp.name)
        sd = control.state_dir(t / "state")
        control.write_json(sd / "status.json", {"show": {"title": "NFL Football: Chargers at Buccaneers"}})
        orig = fantasy.time.sleep
        fantasy.time.sleep = lambda s: (_ for _ in ()).throw(KeyboardInterrupt())
        try:
            with self.assertRaises(KeyboardInterrupt):
                fantasy.main(["--board-url", self.url, "--who", "alex, sam, nobody", "--out", str(t / "c.txt"),
                              "--overlay-out", str(t / "o.txt"), "--state-dir", str(sd)])
        finally:
            fantasy.time.sleep = orig
        self.assertEqual(self.seen, ["alex", "sam", "nobody"])
        self.assertEqual((t / "o.txt").read_text().splitlines(),
                         ["Alex 10.0 – 5.0  ▲5.0", "Sam 7.0 – 9.0  ▼2.0", "on now: L. McConkey 19.2 (S)"])
        self.assertEqual((t / "c.txt").read_text().splitlines(),
                         ["Alex 10.0 – 5.0  ▲5.0", "proj 20.0 – 25.0  ·  win 40%", "Sam 7.0 – 9.0  ▼2.0"])


if __name__ == "__main__":
    unittest.main()


class Labels(unittest.TestCase):
    def test_label_equals_key(self):
        b = fantasy.Board(["Alex=alexffl", "sam"])
        self.assertEqual([(o.key, o.name) for o in b.owners], [("alexffl", "Alex"), ("sam", "Sam")])
        b.update({"alexffl": answer("alexffl", 1, 2), "sam": answer("samffl", 3, 1)}, 0.0)
        self.assertEqual(b.overlay_lines(set(), 0.0), ["Alex 1.0 – 2.0  ▼1.0", "samffl 3.0 – 1.0  ▲2.0"])

    def test_cover_vs_team_and_league_lines(self):
        b = fantasy.Board(["Alex=x"])
        d = answer("x", 1, 2)
        d["opp"]["team"] = "Fourth and Long"
        b.update({"x": d}, 0.0)
        others = [("Gridiron Gang", 98, "A Very Long Team Name Indeed", 101.25)] * 10
        lines = b.cover_lines(others)
        self.assertEqual(lines[:3], ["Alex 1.0 – 2.0  ▼1.0", "vs Fourth and Long",
                                     "Gridiron Gang 98.0 – 101.2 A Very Long Team Na…"])
        self.assertEqual(len(lines), fantasy.COVER_LINES)
