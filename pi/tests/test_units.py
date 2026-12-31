"""tests for adswap/units.py: an update changes the units it ships, and keeps what someone changed in theirs."""
import shlex
import tempfile
import unittest
from pathlib import Path

from adswap import units

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = {p.name: p.read_text() for p in (ROOT / "pi/systemd").glob("adswap-*") if p.suffix in (".service", ".timer")}
LIVE, REMOTE, TIMER = (SHIPPED[f"adswap-{n}"] for n in ("live.service", "remote.service", "update.timer"))


def edit(text, *pairs):
    for a, b in pairs:
        assert a in text, a
        text = text.replace(a, b, 1)
    return text


class Merge(unittest.TestCase):
    def test_nothing_changed_follows_the_release(self):
        for name, text in SHIPPED.items():
            with self.subTest(name):
                newer = text.replace("[Unit]", "# newer\n[Unit]", 1)
                self.assertEqual(units.merge(text, text, newer), (newer, []))
                self.assertEqual(units.merge(text, text, text), (text, []))

    def test_a_changed_flag_stays_and_the_release_changes_the_rest(self):
        mine = edit(LIVE, ("1920x1080@60", "1280x720@60"))
        new = edit(LIVE, ("--enter 0.6", "--enter 0.55"), ("--heal-s 45", "--heal-s 45 --new-thing 3"), (" --exit-delay 0", ""))
        out, kept = units.merge(LIVE, mine, new)
        self.assertEqual(out, edit(new, ("1920x1080@60", "1280x720@60")))
        self.assertEqual(kept, ["--pin-output"])

    def test_added_and_removed_flags(self):
        added = '--favorites "ESPN,FS1,KCBS 2"'
        mine = REMOTE.replace("--port 8080", "--port 8080 " + added)
        out, kept = units.merge(REMOTE, mine, REMOTE)
        self.assertIn(added, out)
        self.assertEqual(kept, ["--favorites"])
        out, kept = units.merge(LIVE, edit(LIVE, (" --os-mute", "")), edit(LIVE, ("--enter 0.6", "--enter 0.5")))
        self.assertNotIn("--os-mute", out)
        self.assertIn("--enter 0.5 ", out)

    def test_the_same_flag_written_another_way_is_no_change(self):
        for a in ("--pin-output=1920x1080@60", '--pin-output "1920x1080@60"'):
            self.assertEqual(units.merge(LIVE, edit(LIVE, ("--pin-output 1920x1080@60", a)), LIVE), (LIVE, []))

    def test_the_release_caught_up_with_the_change(self):
        new = edit(LIVE, ("1920x1080@60", "1280x720@60"))
        self.assertEqual(units.merge(LIVE, new, new), (new, []))

    def test_other_lines(self):
        mine = edit(LIVE, ("WAYLAND_DISPLAY=wayland-0", "WAYLAND_DISPLAY=wayland-1"), ("\nRestartSec=10\n", "\nRestartSec=20\nEnvironment=MINE=1\n"),
                    ("TimeoutStopSec=15\n", ""))
        new = edit(LIVE, ("Restart=on-failure", "Restart=always"))
        out, kept = units.merge(LIVE, mine, new)
        d = units.parse(out)
        for want in ("WAYLAND_DISPLAY=wayland-1", "MINE=1"):
            self.assertIn(("[Service]", "Environment", want), d)
        self.assertNotIn(("[Service]", "Environment", "WAYLAND_DISPLAY=wayland-0"), d)
        self.assertIn(("[Service]", "RestartSec", "20"), d)
        self.assertIn(("[Service]", "Restart", "always"), d)
        self.assertNotIn("TimeoutStopSec", [k for _, k, _ in d])
        self.assertEqual(sorted(kept), ["MINE", "RestartSec", "TimeoutStopSec", "WAYLAND_DISPLAY"])

    def test_another_time_of_day(self):
        out, _ = units.merge(TIMER, edit(TIMER, ("04:00:00", "10:00:00")), edit(TIMER, ("=1h", "=30min")))
        self.assertEqual(out, edit(TIMER, ("04:00:00", "10:00:00"), ("=1h", "=30min")))

    def test_a_long_line_split_over_several(self):
        mine = edit(LIVE, (" --pin-output 1920x1080@60", " \\\n  --pin-output 3840x2160@60"))
        self.assertIn("--pin-output 3840x2160@60 --heal-s 45", units.merge(LIVE, mine, LIVE)[0])

    def test_doing_it_again_changes_nothing(self):
        mine = edit(LIVE, ("1920x1080@60", "1280x720@60"), (" --os-mute", ""), ("\nRestartSec=10\n", "\nRestartSec=20\n"))
        once, kept = units.merge(LIVE, mine, LIVE)
        self.assertEqual(units.merge(LIVE, once, LIVE), (once, kept))
        shlex.split(once.split("ExecStart=")[1].splitlines()[0])


class Put(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.box, self.dir = Path(t.name) / "box", Path(t.name) / "units"
        (self.box / "systemd").mkdir(parents=True)
        self.dir.mkdir()
        self.name = "adswap-live.service"
        self.unit = self.dir / self.name

    def ship(self, text):
        (self.box / "systemd" / self.name).write_text(text)
        return units.put(self.name, self.box, self.dir, uid=1001)

    def test_over_several_updates(self):
        self.assertEqual(self.ship(LIVE), [])
        self.assertIn("/run/user/1001/bus", self.unit.read_text())
        self.assertNotIn("/run/user/1000", self.unit.read_text())
        self.unit.write_text(edit(self.unit.read_text(), ("1920x1080@60", "1280x720@60")))
        self.unit.chmod(0o600)
        v2 = edit(LIVE, ("--leave 0.4", "--leave 0.3"))
        self.assertEqual(self.ship(v2), ["--pin-output"])
        self.assertEqual(self.ship(LIVE), ["--pin-output"])        # a value we changed and changed back isn't theirs
        self.assertEqual(self.unit.read_text(),
                         edit(LIVE, ("1920x1080@60", "1280x720@60")).replace("/run/user/1000", "/run/user/1001"))
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.dir.iterdir()], [self.name])

    def test_only_present_ones(self):
        (self.box / "systemd" / self.name).write_text(LIVE)
        args = ["--box", str(self.box), "--unit-dir", str(self.dir)]
        units.main([*args, "--present"])
        self.assertFalse(self.unit.exists())
        units.main(args)
        self.assertTrue(self.unit.exists())


if __name__ == "__main__":
    unittest.main()
