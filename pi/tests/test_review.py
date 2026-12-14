"""the morning-after review: adswap/review.py (covers in the recorder's session folders, shared with
tools/session_report.py) and the phone remote's review list (remote.py --rec-dir). temporary folders, made-up
ticks and a few bytes standing in for each jpg: no pictures anywhere."""
import csv
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from adswap import control, labelcap, remote, review
from tests import test_remote as tr

T0 = 1_796_000_000.0
FAKE_JPG = b"\xff\xd8 not a picture \xff\xd9"


def write_session(root, name, spans, t0=T0, frames=True, meta=None):
    """spans: [(seconds, state)], one tick a second from t0. each tick scores a frame named by its epoch ms."""
    s = Path(root) / name
    (s / "frames").mkdir(parents=True)
    rows, wall = [], t0
    for n, state in spans:
        for _ in range(n):
            ms = int(wall * 1000)
            if frames:
                (s / "frames" / f"{ms}.jpg").write_bytes(FAKE_JPG)
            rows.append([f"{wall:.3f}", f"{wall - t0:.2f}", "0.1", "0.1", "0.8", "0.9" if state == "BREAK" else "0.1",
                         int(state == "BREAK"), state, state, ms if frames else ""])
            wall += 1.0
    with open(s / "ticks.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["wall", "t", "game", "studio", "ad", "p_ad", "hide", "state", "shown", "frame"])
        w.writerows(rows)
    (s / "meta.json").write_text(json.dumps(meta or {"url": f"https://tv.youtube.com/watch/{name.split('_', 1)[1]}",
                                                     "watch_id": name.split("_", 1)[1], "args": {"max_cover_s": 540}}))
    return s


class Episodes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_frames_and_end_time_per_cover(self):
        s = write_session(self.tmp.name, "20261201-010000_AbC123", [(10, "GAME"), (30, "BREAK"), (5, "GAME")])
        [e] = review.episodes(review.iter_ticks(s))
        self.assertEqual((e["start"], e["end"], e["length"]), (T0 + 10, T0 + 40, 30.0))
        self.assertEqual((e["t_start"], e["t_end"]), (10.0, 40.0))
        self.assertEqual(len(e["frames"]), 30)
        self.assertEqual(e["frames"][0], int((T0 + 10) * 1000))

    def test_half_written_last_line_is_skipped(self):
        s = write_session(self.tmp.name, "20261201-010000_AbC123", [(3, "GAME"), (3, "BREAK")])
        with open(s / "ticks.csv", "a") as f:
            f.write("1796000006.0,6.0,0.1")
        [e] = review.episodes(review.iter_ticks(s))
        self.assertEqual(e["ended_by"], "end")

    def test_spread(self):
        self.assertEqual(review.spread(range(10), 4), [0, 3, 6, 9])
        self.assertEqual(review.spread([1, 2], 4), [1, 2])
        self.assertEqual(review.spread(range(9), 1), [4])
        self.assertEqual(review.spread([], 3), [])

    def test_cover_ids(self):
        self.assertEqual(review.cover_id("20261201-010000_AbC", T0 + 0.5), "20261201-010000_AbC/1796000000500")
        self.assertEqual(review.parse_cover_id("20261201-010000_AbC/1796000000500"),
                         ("20261201-010000_AbC", 1796000000500))
        for bad in ("../x/1796000000500", "20261201-010000_AbC/../../etc", "20261201-010000_AbC", None, 5,
                    "20261201-010000_AbC/1/2", "/1796000000500", "20261201-010000_A b/1796000000500"):
            self.assertIsNone(review.parse_cover_id(bad), bad)


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "rec"
        # older night: 3 covers; newer night: 2 covers; plus junk that is not a session
        write_session(self.root, "20261130-200000_Old111", [(10, "GAME"), (20, "BREAK"), (10, "GAME"), (5, "BREAK"),
                                                             (10, "GAME"), (30, "BREAK"), (5, "GAME")], t0=T0)
        write_session(self.root, "20261201-200000_New222", [(5, "GAME"), (40, "BREAK"), (5, "GAME"), (25, "BREAK")],
                      t0=T0 + 86400)
        (self.root / "notes").mkdir()
        (self.root / "20261202-000000_x").mkdir()          # no ticks.csv: no covers
        self.ix = review.CoverIndex(self.root, thumbs=4)

    def test_newest_first_over_sessions_with_pages(self):
        page, more = self.ix.page(0, 2)
        self.assertTrue(more)
        self.assertEqual([c["session"] for c in page], ["20261201-200000_New222"] * 2)
        self.assertEqual([c["length"] for c in page], [25.0, 40.0])    # newest first inside a night too
        self.assertEqual(page[0]["ended_by"], "end")
        page2, more2 = self.ix.page(2, 2)
        self.assertEqual([(c["session"][-6:], c["length"]) for c in page2], [("Old111", 30.0), ("Old111", 5.0)])
        self.assertTrue(more2)
        page3, more3 = self.ix.page(4, 2)
        self.assertEqual([c["length"] for c in page3], [20.0])
        self.assertFalse(more3)
        self.assertEqual(self.ix.page(10, 2), ([], False))

    def test_a_page_reads_only_the_sessions_it_needs_and_caches(self):
        self.ix.page(0, 1)
        self.assertEqual(self.ix.parses, 1)   # 2 covers in the newest night: enough for 1 + "more"
        self.ix.page(0, 1)
        self.assertEqual(self.ix.parses, 1)
        self.ix.page(0, 5)
        self.assertEqual(self.ix.parses, 2)
        with open(self.root / "20261201-200000_New222" / "ticks.csv", "a") as f:   # live session grows
            f.write(f"{T0 + 86400 + 80:.3f},80.00,0.1,0.1,0.8,0.1,0,GAME,GAME,\n")
        self.ix.page(0, 1)
        self.assertEqual(self.ix.parses, 3)

    def test_cover_fields_and_thumbs_inside_the_cover(self):
        c = self.ix.page(0, 5)[0][1]                 # New222's 40 s cover
        self.assertEqual(c["id"], f"20261201-200000_New222/{int((T0 + 86400 + 5) * 1000)}")
        self.assertEqual(c["url"], "https://tv.youtube.com/watch/New222")
        self.assertEqual(c["n_frames"], 40)
        self.assertEqual(len(c["thumbs"]), 4)
        lo, hi = c["frames"]
        self.assertTrue(all(lo < f < hi for f in c["thumbs"]))
        self.assertEqual(self.ix.page(0, 5)[0][3]["flags"], ["short"])
        for f in c["thumbs"]:
            self.assertIsNotNone(self.ix.thumb_path(c["session"], str(f)))

    def test_find(self):
        c = self.ix.page(0, 1)[0][0]
        self.assertEqual(self.ix.find(c["id"])["length"], c["length"])
        self.assertIsNone(self.ix.find("20261201-200000_New222/1796000000001"))
        self.assertIsNone(self.ix.find("20991201-200000_Nope/1796000000001"))
        self.assertIsNone(self.ix.find("../../etc/1796000000001"))

    def test_thumb_paths_stay_inside_the_folder(self):
        s, f = "20261201-200000_New222", str(int((T0 + 86400) * 1000))
        self.assertIsNotNone(self.ix.thumb_path(s, f))
        outside = Path(self.tmp.name) / "secret"
        (outside / "frames").mkdir(parents=True)
        (outside / "frames" / f"{f}.jpg").write_bytes(b"secret")
        os.symlink(outside, self.root / "20261203-000000_Link1")                          # a session that is a link out
        os.symlink(outside / "frames" / f"{f}.jpg", self.root / s / "frames" / "1796999999999.jpg")  # a frame that is
        for sess, fr in [("../secret", f), (s, "../../../secret/frames/" + f), ("20261203-000000_Link1", f),
                         (s, "1796999999999"), (s, f + ".jpg"), (s, "abc"), ("", f), (s, ""), (s, "1" * 30),
                         ("notes", f), (s, "-1"), (None, f), (s, None), (s + "/..", f), ("/etc", f)]:
            self.assertIsNone(self.ix.thumb_path(sess, fr), (sess, fr))
        self.assertNotIn("20261203-000000_Link1", self.ix.sessions())

    def test_missing_root(self):
        ix = review.CoverIndex(Path(self.tmp.name) / "nope")
        self.assertEqual(ix.page(0, 5), ([], False))
        self.assertIsNone(ix.thumb_path("20261201-200000_New222", "1796000000000"))


class RemoteReview(tr.Base):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name) / "rec"
        write_session(self.root, "20261201-200000_AAAAAAAAAA1", [(5, "GAME"), (40, "BREAK"), (5, "GAME"),
                                                                  (25, "BREAK"), (5, "GAME")])
        self.r.covers = review.CoverIndex(self.root)

    def marks(self):
        return [json.loads(x) for x in (self.d / "marks.jsonl").read_text().splitlines()]

    def test_verdict_saved_with_the_cover_fields(self):
        c = self.r.review_page()["covers"][1]
        self.assertEqual(c["channel"], "Zed Network")      # from the guide, by watch id
        self.assertIsNone(c["verdict"])
        self.assertEqual(self.r.act("review", {"cover": c["id"], "kind": "ad"}), "saved: an ad")
        [m] = self.marks()
        self.assertEqual((m["kind"], m["src"], m["cover"], m["session"]), ("ad", "review", c["id"], c["session"]))
        self.assertEqual((m["start"], m["end"], m["frames"]), (c["start"], c["end"], c["frames"]))
        self.assertEqual(m["url"], "https://tv.youtube.com/watch/AAAAAAAAAA1")
        self.assertEqual((m["t_start"], m["t_end"]), (5.0, 45.0))
        self.r.act("review", {"cover": c["id"], "kind": "not_ad"})   # changed my mind: the last one counts
        self.assertEqual(self.r.review_page()["covers"][1]["verdict"], "not_ad")
        self.assertIsNone(self.r.review_page()["covers"][0]["verdict"])

    def test_bad_requests(self):
        c = self.r.review_page()["covers"][0]
        for body in ({"cover": c["id"], "kind": "maybe"}, {"cover": c["id"]},
                     {"cover": "20261201-200000_AAAAAAAAAA1/1796000000001", "kind": "ad"},
                     {"cover": "../../x/1796000000001", "kind": "ad"}, {"cover": ["x"], "kind": "ad"}):
            with self.assertRaises(remote.ActionError):
                self.r.act("review", body)
        self.assertFalse((self.d / "marks.jsonl").exists())

    def test_the_phone_cannot_choose_the_fields(self):
        c = self.r.review_page()["covers"][0]
        self.r.act("review", {"cover": c["id"], "kind": "ad", "url": "https://evil.example/", "start": 1, "src": "x"})
        [m] = self.marks()
        self.assertEqual((m["url"], m["start"], m["src"]), ("https://tv.youtube.com/watch/AAAAAAAAAA1", c["start"], "review"))

    def test_off_without_rec_dir(self):
        self.r.covers = None
        with self.assertRaises(remote.ActionError):
            self.r.act("review", {"cover": "x", "kind": "ad"})
        with self.assertRaises(remote.ActionError):
            self.r.review_page()
        self.assertIsNone(self.r.review_thumb("20261201-200000_AAAAAAAAAA1", str(int((T0 + 5) * 1000))))
        self.assertFalse(self.r.state()["adswap"]["review"])

    def test_review_verdicts_stay_out_of_the_train_numbers_and_undo(self):
        self.r.clock = lambda: T0 + 86400
        control.add_mark(self.d, "ad", now=T0 + 86400 - 5, src="remote")
        c = self.r.review_page()["covers"][0]
        self.r.act("review", {"cover": c["id"], "kind": "not_ad"})
        st = self.r.label_stats()
        self.assertEqual((st["checked_today"], len(st["recent_marks"])), (1, 1))
        self.assertEqual(self.r.label_count(), 2)
        self.r.act("undo_label")                                   # undoes the train tap, not the review verdict
        undo = self.marks()[-1]
        self.assertEqual((undo["kind"], undo["undo_ts"]), ("undo", T0 + 86400 - 5))
        self.assertEqual(self.r.review_page()["covers"][0]["verdict"], "not_ad")
        self.assertTrue(self.r.state()["adswap"]["review"])

    def test_paging_is_clamped(self):
        self.assertEqual(len(self.r.review_page(0, 1000)["covers"]), 2)
        self.assertEqual(self.r.review_page(-5, 0)["offset"], 0)
        self.assertEqual(len(self.r.review_page(-5, 0)["covers"]), 1)


class ReviewHttp(tr.Base):
    start, stop, req = tr.Http.start, tr.Http.stop, tr.Http.req   # not a subclass: its own tests would run twice

    def setUp(self):
        super().setUp()
        self.start()
        self.addCleanup(self.stop)
        self.root = Path(self.tmp.name) / "rec"
        write_session(self.root, "20261201-200000_AAAAAAAAAA1", [(5, "GAME"), (40, "BREAK"), (5, "GAME")])
        self.r.covers = review.CoverIndex(self.root)

    def test_list_thumb_and_verdict(self):
        st, j = self.req("GET", "/api/review?offset=0&limit=5")
        self.assertEqual((st, j["ok"], len(j["covers"]), j["more"]), (200, True, 1, False))
        c = j["covers"][0]
        st, body = self.req("GET", f"/api/review/thumb.jpg?s={c['session']}&f={c['thumbs'][0]}")
        self.assertEqual((st, body), (200, FAKE_JPG))
        st, r = self.req("POST", "/api/action", {"action": "review", "cover": c["id"], "kind": "ad"})
        self.assertEqual((st, r["ok"]), (200, True))
        self.assertEqual(self.req("GET", "/api/review")[1]["covers"][0]["verdict"], "ad")

    def test_gated_like_every_api_call(self):
        c = self.req("GET", "/api/review")[1]["covers"][0]
        thumb = f"/api/review/thumb.jpg?s={c['session']}&f={c['thumbs'][0]}"
        for path in ("/api/review", thumb):
            self.assertEqual(self.req("GET", path, headers={"X-Adswap": None})[0], 403)
            self.assertEqual(self.req("GET", path, host="evil.example")[0], 403)
        self.stop()
        self.start(token="s3cret")
        self.assertEqual(self.req("GET", thumb)[0], 401)
        self.assertEqual(self.req("GET", thumb, headers={"X-Adswap-Token": "s3cret"})[0], 200)

    def test_no_traversal_over_http(self):
        (Path(self.tmp.name) / "secret.jpg").write_bytes(b"secret")
        for q in ("s=..&f=secret", "s=../..&f=1796000005000", "s=20261201-200000_AAAAAAAAAA1&f=../../../secret",
                  "s=20261201-200000_AAAAAAAAAA1%2F..%2F..&f=1796000005000", "s=%2Fetc&f=passwd", "", "f=1"):
            st, body = self.req("GET", "/api/review/thumb.jpg?" + q)
            self.assertEqual(st, 404, q)
            self.assertNotEqual(body, b"secret")

    def test_bad_paging_and_off(self):
        self.assertEqual(self.req("GET", "/api/review?offset=abc")[0], 400)
        self.r.covers = None
        self.assertEqual(self.req("GET", "/api/review")[0], 404)
        self.assertEqual(self.req("GET", "/api/review/thumb.jpg?s=a&f=1")[0], 404)


class LabelCaptureSkipsReview(unittest.TestCase):
    def test_review_verdicts_get_no_vectors(self):
        with tempfile.TemporaryDirectory() as d:
            cap = labelcap.LabelCapture(d, wall=lambda: T0, threaded=False, grace_s=0)
            self.addCleanup(lambda: cap._stop.set())
            control.add_mark(d, "ad", now=T0, src="review", cover="x/1")
            cap.poll()
            self.assertEqual(cap.pending, {})
            self.assertEqual(cap.missed, 0)


class PageHasTheReview(unittest.TestCase):
    def test_page(self):
        html = remote.CLASSIC.read_text()   # the review lives on the full maintainer page (/classic)
        self.assertIn('id="revSec"', html)
        self.assertIn("/api/review/thumb.jpg", html)
        self.assertIn("URL.createObjectURL", html)
        self.assertNotIn("innerHTML", html)


if __name__ == "__main__":
    unittest.main()
