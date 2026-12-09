import json
import tempfile
import unittest
from pathlib import Path

from adswap import control


class ControlFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = control.state_dir(Path(self.tmp.name) / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_control_reads_as_adswap_on(self):
        self.assertEqual(control.read_control(self.d), control.DEFAULT_CONTROL)

    def test_broken_control_reads_as_defaults(self):
        for text in ("", "{", "[1, 2]", '"x"', '{"enabled": "no", "override": {"show": "x", "until": 9e9}, "user_paused": 1}'):
            (self.d / "control.json").write_text(text)
            self.assertEqual(control.read_control(self.d), control.DEFAULT_CONTROL, text)

    def test_write_then_read(self):
        control.write_control(self.d, now=100.0, enabled=False, user_paused=True)
        self.assertEqual(control.read_control(self.d, now=101.0), {"enabled": False, "override": None, "user_paused": True, "train": False, "mode": "auto"})
        control.write_control(self.d, now=102.0, enabled=True)   # other keys are kept
        self.assertEqual(control.read_control(self.d, now=103.0), {"enabled": True, "override": None, "user_paused": True, "train": False, "mode": "auto"})

    def test_override_expires_by_itself(self):
        control.write_control(self.d, now=100.0, override=("tv", 120))
        self.assertEqual(control.read_control(self.d, now=219.0)["override"], {"show": "tv", "until": 220.0})
        self.assertIsNone(control.read_control(self.d, now=220.0)["override"])
        control.write_control(self.d, now=100.0, override=("cover", 60))
        control.write_control(self.d, now=101.0, override=None)
        self.assertIsNone(control.read_control(self.d, now=102.0)["override"])

    def test_bad_changes_are_refused(self):
        with self.assertRaises(KeyError):
            control.write_control(self.d, volume=3)
        with self.assertRaises(ValueError):
            control.write_control(self.d, override=("sideways", 5))
        self.assertFalse((self.d / "control.json").exists())

    def test_status_alive_only_while_fresh(self):
        self.assertEqual(control.read_status(self.d, now=5.0), {"alive": False})
        control.write_status(self.d, now=100.0, health="ok", state="GAME", p_ad=0.1)
        s = control.read_status(self.d, now=103.0)
        self.assertTrue(s["alive"])
        self.assertEqual((s["health"], s["state"], s["p_ad"]), ("ok", "GAME", 0.1))
        self.assertFalse(control.read_status(self.d, now=100.0 + control.STALE_S + 1)["alive"])

    def test_writes_leave_no_tmp_files(self):
        control.write_status(self.d, health="ok")
        control.write_control(self.d, enabled=False)
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["control.json", "status.json"])

    def test_marks_append(self):
        control.add_mark(self.d, "not_ad", now=1.0, url="u", video_t=12.5)
        control.add_mark(self.d, "ad", now=2.0)
        rows = [json.loads(line) for line in (self.d / "marks.jsonl").read_text().splitlines()]
        self.assertEqual(rows, [{"ts": 1.0, "kind": "not_ad", "url": "u", "video_t": 12.5}, {"ts": 2.0, "kind": "ad"}])
        with self.assertRaises(ValueError):
            control.add_mark(self.d, "maybe")


if __name__ == "__main__":
    unittest.main()
