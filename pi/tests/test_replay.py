"""tools/replay_live.py: synthetic frames + the tiny detector from test_detector, no model weights.
a 'frame' here is just the class number; the fake extractor turns it into the feature vector."""
import csv
import importlib.util
import io
import logging
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import numpy as np

from adswap.live import Pipeline, make_state_machine, run
from tests.test_detector import AD, GAME, frame, make_detector

spec = importlib.util.spec_from_file_location("replay_live", Path(__file__).resolve().parents[2] / "tools" / "replay_live.py")
rl = importlib.util.module_from_spec(spec)
sys.modules["replay_live"] = rl
spec.loader.exec_module(rl)

SEQ = [GAME] * 60 + [AD] * 40 + [GAME] * 60


def frames_for(seq, chunk="g", labels=None, start=0):
    names = {GAME: "GAME", AD: "AD"}
    return [rl.Frame(float(start + i), chunk, float(start + i), c, names[c] if labels is None else labels[i]) for i, c in enumerate(seq)]


def replay(seq, **kw):
    return rl.replay(frames_for(seq), lambda c: frame(c), make_detector(), read=lambda c: c, **kw)


class ParityTests(unittest.TestCase):
    def live_states(self, seq, **sm):
        """the real live.run loop (dry run), states read back from its log lines."""
        pipe = Pipeline(make_detector(), 1.0, make_state_machine(**sm))
        with self.assertLogs("adswap.live", logging.INFO) as cm:
            run(((float(i), c) for i, c in enumerate(seq)), lambda c: frame(c), pipe, None, True)
        return [(float(m.group(1)), m.group(2)) for line in cm.output if (m := re.search(r"t=\s*([\d.]+) frame .*state=(\w+)", line))]

    def test_replay_matches_live_run_tick_for_tick(self):
        for sm in ({}, {"enter_delay": 3.0, "exit_delay": 2.0}):
            rows, _ = replay(SEQ, **sm)
            self.assertEqual([(r["t"], r["state"]) for r in rows], self.live_states(SEQ, **sm))

    def test_cover_follows_state_and_a_break_is_covered(self):
        rows, ms = replay(SEQ)
        self.assertEqual(len(rows), len(SEQ))
        self.assertTrue(all(r["cover_on"] == (r["state"] == "BREAK") for r in rows))
        self.assertTrue(any(r["cover_on"] for r in rows[60:100]))
        self.assertFalse(any(r["cover_on"] for r in rows[:55]))
        self.assertGreaterEqual(ms, 0)

    def test_delays_change_the_timeline(self):
        a, _ = replay(SEQ)
        b, _ = replay(SEQ, enter_delay=5.0)
        self.assertLess(sum(r["cover_on"] for r in b), sum(r["cover_on"] for r in a))


class SummaryTests(unittest.TestCase):
    def test_summary_numbers(self):
        rows = [{"t": float(i), "chunk": "g", "t_chunk": float(i), "p_ad": 0, "state": "", "label": l, "cover_on": c}
                for i, (l, c) in enumerate([("GAME", 0)] * 3 + [("AD", 0)] * 2 + [("AD", 1)] * 8 + [("GAME", 1)] * 6 + [("GAME", 0)] * 2 + [("GAME", 1)] * 2)]
        s = rl.summarize(rows, 12.5)
        self.assertIn("AD seconds covered:   80.0% of 10s", s)
        self.assertIn("GAME seconds covered: 61.5% of 13s", s)
        self.assertIn("cover flips: 3", s)
        self.assertIn("longest wrongly-covered GAME stretch: 6s", s)
        self.assertIn("stretches >= 5s: 1", s)
        self.assertIn("g 00:13-00:19  (abs 00:13-00:19, 6s)", s)
        self.assertIn("12.5", s)

    def test_no_ad_seconds_does_not_divide_by_zero(self):
        rows, _ = replay([GAME] * 20)
        self.assertIn("AD seconds covered:   n/a", rl.summarize(rows))

    def test_stretches_break_at_chunks_and_gaps(self):
        mk = lambda c, t: {"t": t, "chunk": c, "cover_on": 1}
        rows = [mk("a", 0.0), mk("a", 1.0), mk("b", 2.0), mk("b", 10.0)]
        self.assertEqual([(a["t"], b["t"]) for a, b in rl.stretches(rows, lambda r: True)], [(0.0, 1.0), (2.0, 2.0), (10.0, 10.0)])

    def test_mmss(self):
        self.assertEqual((rl.mmss(0), rl.mmss(75), rl.mmss(3725)), ("00:00", "01:15", "1:02:05"))


class InputTests(unittest.TestCase):
    def test_collector_folder_ms_names_in_two_chunks(self):
        with tempfile.TemporaryDirectory() as d:
            for chunk, ms in (("b", [0, 1000, 2000]), ("a", [5000, 6000])):
                (Path(d) / chunk).mkdir()
                for m in ms:
                    (Path(d) / chunk / f"{m:010d}.jpg").write_bytes(b"x")
            fs = rl.load_frames(d)
        self.assertEqual([(f.chunk, f.t_chunk) for f in fs], [("a", 5.0), ("a", 6.0), ("b", 0.0), ("b", 1.0), ("b", 2.0)])
        self.assertEqual([f.t for f in fs], [5.0, 6.0, 7.0, 8.0, 9.0])  # chunks laid end to end

    def test_dataset_folder_uses_labels_csv(self):
        with tempfile.TemporaryDirectory() as d:
            with open(Path(d) / "labels.csv", "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["file", "video", "t_sec", "label", "group"])
                for v, n in (("g1", 3), ("g2", 2)):
                    for i in range(n):
                        w.writerow([f"{v}_{i}.jpg", v, f"{i}.0", "AD" if i else "GAME", f"{v}:0"])
            fs = rl.load_frames(d)
        self.assertEqual([(f.chunk, f.t, f.label) for f in fs],
                         [("g1", 0.0, "GAME"), ("g1", 1.0, "AD"), ("g1", 2.0, "AD"), ("g2", 3.0, "GAME"), ("g2", 4.0, "AD")])
        self.assertEqual(fs[0].path.name, "g1_0.jpg")

    def test_empty_folder_exits(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(SystemExit):
            rl.load_frames(d)

    def test_timeline_csv_round_trip_and_columns(self):
        rows, _ = replay(SEQ[:30])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.csv"
            rl.write_timeline(rows, p)
            self.assertEqual(next(csv.reader(open(p)))[:4], ["t", "p_ad", "state", "cover_on"])
            back = rl.read_timeline(p)
        self.assertEqual([r["cover_on"] for r in back], [r["cover_on"] for r in rows])
        self.assertEqual(back[5]["label"], "GAME")


class CompareTests(unittest.TestCase):
    def test_identical_timelines(self):
        rows, _ = replay(SEQ)
        self.assertIn("cover state differs: 0s", rl.compare(rows, rows))

    def test_differing_stretches(self):
        a, _ = replay(SEQ)
        b, _ = replay(SEQ, enter_delay=5.0)
        out = rl.compare(a, b)
        n = sum(x["cover_on"] != y["cover_on"] for x, y in zip(a, b))
        self.assertGreater(n, 0)
        self.assertIn(f"cover state differs: {n}s", out)
        self.assertIn("A covers, B shows", out)
        self.assertNotIn("B covers, A shows", out)

    def test_cli_compare(self):
        a, _ = replay(SEQ)
        b, _ = replay(SEQ, enter_delay=5.0)
        with tempfile.TemporaryDirectory() as d:
            rl.write_timeline(a, Path(d) / "a.csv")
            rl.write_timeline(b, Path(d) / "b.csv")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rl.main(["--compare", str(Path(d) / "a.csv"), str(Path(d) / "b.csv")])
        self.assertIn("seconds compared: 160", buf.getvalue())

    def test_unmatched_seconds_are_counted(self):
        a, _ = replay(SEQ)
        self.assertIn("only in A: 10", rl.compare(a, a[10:]))


class ReadTests(unittest.TestCase):
    def test_read_bgr_decodes_a_jpeg(self):
        try:
            import cv2
        except ImportError:
            self.skipTest("no cv2")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "0000000000.jpg"
            cv2.imwrite(str(p), np.full((8, 8, 3), 200, np.uint8))
            self.assertEqual(rl.read_bgr(p).shape, (8, 8, 3))


if __name__ == "__main__":
    unittest.main()


class ChunkOrderTest(unittest.TestCase):
    def test_chunks_in_number_order(self):
        chunks = [(f"g-c{i}", [(0.0, Path(f"{i}.jpg"), "")]) for i in (1, 10, 11, 2, 9)]
        self.assertEqual([f.chunk for f in rl._lay_out(chunks)], ["g-c1", "g-c2", "g-c9", "g-c10", "g-c11"])
