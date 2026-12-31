"""tests for adswap/idle.py and what the nightly updater does with it: never restart the tv under someone."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adswap import control, idle, update

ROOT = Path(__file__).resolve().parents[2]
NOW = 1_800_000_000.0


class MayInterrupt(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)

    def ask(self, hour=20, age=0.0, **status):
        if status:
            control.write_status(self.d, now=NOW - age, **status)
        return idle.may_interrupt(self.d, now=NOW, hour=hour)[0]

    def test_a_game_is_never_interrupted(self):
        self.assertFalse(self.ask(health="ok", detail=""))
        self.assertFalse(self.ask(health="ok", detail="", hour=1))
        self.assertFalse(self.ask(health="ok", detail="", hour=4))

    def test_paused_starting_or_healing_counts_as_watching(self):
        for health, detail in (("ok", "paused by the user"), ("starting", ""), ("reloading", "not advancing at t=3.0 (readyState 2)"),
                               ("no_video", "loading")):
            with self.subTest(health + detail):
                self.assertFalse(self.ask(health=health, detail=detail))

    def test_nothing_on(self):
        self.assertTrue(self.ask(health="no_video", detail="not on a watch page"))
        self.assertTrue(self.ask(health="ok", detail="ended"))

    def test_skipper_not_running(self):
        self.assertTrue(self.ask())
        self.assertTrue(self.ask(health="ok", detail="", age=60))

    def test_a_box_left_on_a_channel_still_updates_at_night(self):
        for h in (2, 3):
            self.assertTrue(self.ask(health="ok", detail="", hour=h))

    def test_the_night_is_american_whatever_the_box_thinks(self):
        """skipper cards came with their clock on london time, where 4 am is 8 pm in los angeles."""
        from datetime import datetime, timezone
        at = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()   # noqa: E731
        with mock.patch.dict("os.environ", TZ="Europe/London"):
            self.assertEqual(idle.pacific_hour(at(2027, 1, 3, 4, 30)), 20)
            self.assertEqual(idle.pacific_hour(at(2027, 7, 3, 9, 30)), 2)
            control.write_status(self.d, now=at(2027, 1, 3, 4, 30), health="ok", detail="")
            self.assertFalse(idle.may_interrupt(self.d, now=at(2027, 1, 3, 4, 30))[0])

    def test_the_timer_starts_in_that_window(self):
        timer = (ROOT / "pi/systemd/adswap-update.timer").read_text()
        self.assertIn(f"OnCalendar=*-*-* {idle.NIGHT[0]:02d}:00:00 America/Los_Angeles\n", timer)
        self.assertIn("RandomizedDelaySec=1h\n", timer)


class AutoUpdateWaits(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.box = Path(t.name) / "box"
        (self.box / ".updates").mkdir(parents=True)
        for name, v in (("STATE", Path(t.name) / "state"), ("CONF", Path(t.name) / "conf")):
            p = mock.patch.object(update, name, v)
            p.start(), self.addCleanup(p.stop)
        self.update = mock.patch.object(update, "update", return_value="up_to_date").start()
        self.may = mock.patch.object(idle, "may_interrupt", return_value=(False, "something is playing")).start()
        self.addCleanup(mock.patch.stopall)

    def go(self, *args):
        return update.main(["--box", str(self.box), *args])

    def test_waits_while_something_plays_without_asking_github(self):
        self.assertEqual(self.go("--auto"), 75)
        self.update.assert_not_called()

    def test_goes_ahead_when_nothing_plays(self):
        self.may.return_value = (True, "nothing is playing")
        self.assertEqual(self.go("--auto"), 0)
        self.update.assert_called_once()

    def test_by_hand_never_waits(self):
        self.assertEqual(self.go(), 0)
        self.update.assert_called_once()

    def test_a_half_done_update_does_not_wait(self):
        (self.box / ".updates/in-progress.json").write_text("{}")
        self.assertEqual(self.go("--auto"), 0)
        self.update.assert_called_once()

    def test_the_unit_tries_again_on_that_exit_code(self):
        svc = (ROOT / "pi/systemd/adswap-update.service").read_text()
        self.assertIn("Restart=on-failure\n", svc)
        prevent = svc.split("RestartPreventExitStatus=")[1].splitlines()[0].split()
        self.assertEqual(prevent, ["1", "2", "SIGTERM", "SIGKILL"])       # a failed or hung update waits for the next night
        self.assertNotIn(str(idle.BUSY), prevent)
        self.assertNotIn("\nRestartForceExitStatus", svc)      # systemd refuses the whole unit with it
        self.assertIn("RestartSec=15min\n", svc)      # shorter than the night window, so a busy box gets there
        self.assertNotIn("SuccessExitStatus", svc)    # a success exit code is never restarted


if __name__ == "__main__":
    unittest.main()
