"""the ad count on the cover (adswap/tally.py) and its wiring in steer.Hooks. injected clocks, no gtk."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from adswap import coverfx, tally
from adswap.state import BREAK, GAME
from adswap.steer import Hooks

EVENING = time.mktime((2026, 12, 22, 20, 0, 0, 0, 0, -1))


class TallyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d, self.now, self.on = Path(tmp.name), 0.0, False
        self.t = self.make()

    def make(self):
        return tally.Tally(self.d, lambda: self.on, clock=lambda: self.now, wall=lambda: EVENING + self.now)

    def play(self, seconds, on):
        self.on = on
        for _ in range(seconds):
            self.t.step()
            self.now += 1
        self.on = False
        self.t.step()

    def line(self, at=None):
        return tally.line(self.d, EVENING + self.now if at is None else at)

    def test_counts_only_while_hiding(self):
        self.assertIsNone(self.line())
        self.play(600, False)
        self.assertIsNone(self.line())
        self.play(420, True)
        self.play(600, False)
        self.assertEqual(tally.read(self.d, EVENING + self.now)["day_s"], 420)
        self.assertEqual(self.line(), "14 ads skipped tonight")   # nothing before today: no second number

    def test_too_little_to_mention(self):
        self.play(59, True)   # also the half-second selftest cover
        self.assertIsNone(self.line())

    def test_a_stall_is_not_counted(self):
        self.on = True
        self.t.step()
        self.now += 3600
        self.t.step()
        self.assertEqual(self.t.n["day_s"], 0)

    def test_day_ends_at_five_and_the_total_stays(self):
        self.play(120, True)
        at = lambda day, h: time.mktime((2026, 12, day, h, 0, 0, 0, 0, -1))  # noqa: E731
        self.assertIn("tonight", self.line(at(23, 1)))
        self.assertEqual(self.line(at(23, 6)), "4 ads skipped in total")
        self.assertEqual(tally.read(self.d, at(23, 6))["total_s"], 120)
        self.now = at(23, 13) - EVENING
        self.play(90, True)
        self.assertEqual(self.line(), "3 ads skipped today · 7 in total")
        self.assertEqual(tally.read(self.d, at(23, 14))["total_s"], 210)

    def test_survives_a_restart_and_a_broken_file(self):
        self.play(120, True)
        self.t = self.make()
        self.play(60, True)
        self.assertEqual(self.t.n["day_s"], 180)
        for bad in ("{", "[]", '{"day_s": "x", "total_s": null, "since": 3}'):
            tally.path(self.d).write_text(bad)
            self.assertEqual(self.make().n["total_s"], 0)
            self.assertIsNone(self.line())

    def test_saved_during_a_long_break(self):
        self.on = True
        for _ in range(70):
            self.t.step()
            self.now += 1
        self.assertEqual(tally.read(self.d, EVENING)["day_s"], 60)

    def test_a_failed_write_is_swallowed(self):
        with mock.patch("adswap.control.write_json", side_effect=OSError("disk full")), \
                self.assertLogs("adswap.tally", "ERROR"):
            self.play(5, True)

    def test_command(self):
        def run(*argv):
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"ADSWAP_STATE_DIR": str(self.d)}), contextlib.redirect_stdout(out):
                tally.main(list(argv))
            return out.getvalue()
        self.play(420, True)
        run("off")
        self.assertIsNone(self.line())
        self.assertIn("14 ads skipped, 7 min", run())
        run("on")
        self.assertIsNotNone(self.line())
        with self.assertRaises(SystemExit):
            run("nope")

    def test_hooks_count_the_cover_but_not_a_paused_tab(self):
        act = SimpleNamespace(tv_shows=GAME)
        h = Hooks(0.0, self.d, SimpleNamespace(state=GAME), act, browser=object())
        self.assertIn(h.tally.step, h._hooks())
        self.assertFalse(h._hiding())
        act.tv_shows = BREAK
        self.assertTrue(h._hiding())
        h.healer.last = {"paused": True}
        self.assertFalse(h._hiding())
        self.assertIsNone(Hooks(45.0, None, SimpleNamespace(state=GAME), act, browser=object()).tally)

    def test_the_overlay_process_does_not_load_numpy_for_it(self):
        code = "import sys; from adswap import tally; tally.line(sys.argv[1]); sys.exit('numpy' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code, str(self.d)]).returncode, 0)

    def test_fancy_cover_caption(self):
        self.assertEqual(coverfx.caption(83, "14 ads skipped tonight"),
                         "ad break 1:23  ·  14 ads skipped tonight")


if __name__ == "__main__":
    unittest.main()
