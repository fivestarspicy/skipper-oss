"""install.sh / uninstall.sh / skipper, run for real in a throwaway home folder with fake systemctl, dpkg-query and sudo:
what setting up and removing skipper does to a pi someone already uses."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LINE = "systemctl --user start adswap-live.service &"


@unittest.skipUnless((REPO / "install.sh").exists() and shutil.which("bash"), "needs the repo checkout and bash")
class HomeCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name) / "home"
        self.bin = Path(t.name) / "bin"
        self.log = Path(t.name) / "calls"
        self.etc = Path(t.name) / "etc"
        self.home.mkdir(), self.bin.mkdir(), self.etc.mkdir(), self.log.touch()
        self.tool("systemctl", 'case "$*" in *is-active*|*is-enabled*) exit 3;; esac')
        self.tool("sudo", "exit 0")
        self.tool("dpkg-query", "echo installed")
        self.tool("id", "echo 1000")   # the scripts refuse root, which is what a ci container may be

    def tool(self, name, body):
        p = self.bin / name
        p.write_text(f'#!/bin/bash\necho "{name} $*" >> {self.log}\n{body}\n')
        p.chmod(0o755)

    def run_(self, *cmd, **kw):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "USER": "pi",
               "SKIPPER_ETC": str(self.etc)}
        # a session of its own: no terminal, like a coding agent's shell
        return subprocess.run([str(c) for c in cmd], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              start_new_session=True, timeout=60, **kw)

    def fake_box(self):
        """what an install leaves behind, without the venv."""
        box = self.home / "adswap-box"
        (box / "adswap").mkdir(parents=True), (box / "assets").mkdir()
        (box / "adswap/live.py").touch()
        (box / "VERSION").write_text("v1.0.0\n")
        for f in ("skipper", "uninstall.sh"):
            shutil.copy2(REPO / "pi" / f, box / f)
        (box / "assets/default-cover.jpg").write_text("lake")
        (box / "assets/nature.jpg").write_text("lake")
        for d in (".config/skipper", ".config/systemd/user", ".config/labwc", ".config/adswap-chromium", ".local/bin",
                  ".local/state/adswap", ".local/share/applications"):
            (self.home / d).mkdir(parents=True)
        (self.home / ".config/systemd/user/adswap-live.service").touch()
        (self.home / ".local/bin/skipper").symlink_to(box / "skipper")
        (self.home / ".local/share/applications/skipper.desktop").touch()
        return box


class UninstallTests(HomeCase):
    def test_removes_skipper_and_nothing_else(self):
        box = self.fake_box()
        auto = self.home / ".config/labwc/autostart"
        auto.write_text(f"my-thing &\n{LINE}\n")
        mine = [self.home / "notes.txt", self.home / ".config/systemd/user/pihole-sync.service", self.home / ".local/bin/other"]
        for p in mine:
            p.write_text("mine")
        r = self.run_(box / "uninstall.sh", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(all(p.read_text() == "mine" for p in mine))
        self.assertEqual(auto.read_text(), "my-thing &\n")
        left = [str(p) for p in self.home.rglob("*") if re.search("skipper|adswap", str(p.relative_to(self.home)))]
        self.assertEqual(left, [])

    def test_own_picture_and_login_can_stay(self):
        box = self.fake_box()
        (box / "assets/nature.jpg").write_text("my dog")
        self.assertEqual(self.run_(box / "uninstall.sh", "--yes", "--keep-login").returncode, 0)
        self.assertEqual((self.home / "skipper-picture.jpg").read_text(), "my dog")
        self.assertTrue((self.home / ".config/adswap-chromium").is_dir())

    def test_asks_first_and_dry_run_removes_nothing(self):
        box = self.fake_box()
        self.assertEqual(self.run_(box / "uninstall.sh").returncode, 2)   # nobody to ask
        r = self.run_(box / "uninstall.sh", "--dry-run")
        self.assertIn(str(box), r.stdout)
        self.assertTrue((box / "VERSION").exists())

    def test_leaves_a_git_checkout_and_lookalike_folders(self):
        box = self.fake_box()
        src = self.home / "skipper-src"
        (src / "pi/adswap").mkdir(parents=True), (src / ".git").mkdir()
        (src / "install.sh").touch(), (src / "pi/adswap/live.py").touch()
        old = self.home / "skipper-src.old"    # has the name, but isn't a skipper download
        old.mkdir(), (old / "thesis.txt").touch()
        self.run_(box / "uninstall.sh", "--yes")
        self.assertTrue((src / "install.sh").exists() and (old / "thesis.txt").exists())

    def test_stops_if_skipper_will_not_stop(self):
        box = self.fake_box()
        self.tool("systemctl", "exit 0")   # is-active says yes, whatever we do
        self.assertEqual(self.run_(box / "uninstall.sh", "--yes").returncode, 1)
        self.assertTrue((box / "adswap/live.py").exists())

    def test_packages_are_listed_not_removed(self):
        box = self.fake_box()
        (self.home / ".config/skipper/apt-added").write_text("wlr-randr\n")
        r = self.run_(box / "uninstall.sh", "--yes")
        self.assertIn("sudo apt remove wlr-randr", r.stdout)
        self.assertNotIn("sudo", self.log.read_text())

    def test_a_skipper_card_is_left_alone_unless_forced(self):
        box = self.fake_box()
        (self.etc / "skipper-image").touch()
        conf = self.etc / "systemd/journald.conf.d/skipper.conf"
        conf.parent.mkdir(parents=True), conf.touch()
        self.assertEqual(self.run_(box / "uninstall.sh", "--yes").returncode, 1)
        self.assertTrue((box / "VERSION").exists())
        r = self.run_(box / "uninstall.sh", "--yes", "--force")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"sudo rm {conf}", r.stdout)
        self.assertNotIn("--harden", r.stdout)    # the card sets that file itself
        self.assertTrue(conf.exists())

    def test_nothing_installed(self):
        r = self.run_(REPO / "pi/uninstall.sh", "--yes")
        self.assertEqual(r.returncode, 0)
        self.assertIn("nothing to remove", r.stdout)


class AutostartTests(HomeCase):
    def test_off_and_on_keep_other_lines(self):
        box = self.fake_box()
        auto = self.home / ".config/labwc/autostart"
        auto.write_text("my-thing &\n")
        for _ in range(2):   # twice: no duplicate line
            self.assertEqual(self.run_(box / "skipper", "autostart", "on").returncode, 0)
        self.assertEqual(auto.read_text(), f"my-thing &\n{LINE}\n")
        self.run_(box / "skipper", "autostart", "off")
        self.assertEqual(auto.read_text(), "my-thing &\n")
        self.assertEqual(self.run_(box / "skipper", "autostart").stdout.strip(), "off")

    def test_a_failure_does_not_say_it_worked(self):
        box = self.fake_box()
        self.tool("systemctl", "exit 1")
        r = self.run_(box / "skipper", "autostart", "on")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("opens by itself", r.stdout)
        self.assertIn("could not turn on", r.stderr)

    def test_no_answer_is_not_the_same_as_no(self):
        """an agent's shell can have a terminal with nobody at it: it must not read that as a finished install."""
        import pty
        sh = (REPO / "install.sh").read_text()
        ask = re.search(r"^ask\(\) \{.*?^\}", sh, re.M | re.S).group(0).replace("-t 300", "-t 1")
        for typed, want in (("", 2), ("n\n", 1), ("y\n", 0)):
            pid, fd = pty.fork()
            if pid == 0:
                os.execv("/bin/bash", ["bash", "-c", ask + '\nask "Go ahead?"'])
            os.write(fd, typed.encode())
            code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            os.close(fd)
            self.assertEqual(code, want)
        self.assertRegex(sh, r'"\$said" = 2 \]; then .*exit 4')

    def test_off_removes_a_file_only_skipper_used(self):
        box = self.fake_box()
        self.run_(box / "skipper", "autostart", "on")
        self.run_(box / "skipper", "autostart", "off")
        self.assertFalse((self.home / ".config/labwc/autostart").exists())


class UpdateKeepsEdits(HomeCase):
    def old_box(self):
        """a box installed by an older version: its shipped units, and nothing about what was installed last."""
        box, units = self.home / "adswap-box", self.home / ".config/systemd/user"
        (box / ".venv/bin").mkdir(parents=True), (box / "systemd").mkdir(), units.mkdir(parents=True)
        for t in ("python", "pip"):
            (box / ".venv/bin" / t).write_text("#!/bin/sh\nexit 0\n")
            (box / ".venv/bin" / t).chmod(0o755)
        for n in ("live", "remote"):
            old = (REPO / f"pi/systemd/adswap-{n}.service").read_text().replace("--leave 0.4", "--leave 0.18")
            (box / f"systemd/adswap-{n}.service").write_text(old)
            (units / f"adswap-{n}.service").write_text(old)
        return units

    def update(self):
        r = self.run_("bash", REPO / "install.sh", "--update")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_edited_flags_survive_and_the_rest_is_refreshed(self):
        units = self.old_box()
        live, remote = units / "adswap-live.service", units / "adswap-remote.service"
        live.write_text(live.read_text().replace("1920x1080@60", "1280x720@60"))
        remote.write_text(re.sub(r"(?m)^(ExecStart=.*)$", r'\1 --favorites "ESPN,KCBS 2"', remote.read_text()))
        for _ in range(2):
            out = self.update()
            self.assertIn("kept your changes in adswap-live.service: --pin-output", out)
            self.assertNotIn("KCBS", out)            # names, never values
            shipped = (REPO / "pi/systemd/adswap-live.service").read_text()
            self.assertEqual(live.read_text(), shipped.replace("1920x1080@60", "1280x720@60"))
            self.assertIn('--favorites "ESPN,KCBS 2"', remote.read_text())
        self.assertFalse((units / "adswap-chromium.service").exists())   # units it didn't have stay off

    def test_a_version_that_does_not_recognize_ads_fails_the_update(self):
        self.old_box()
        (self.home / "adswap-box/.venv/bin/python").write_text('#!/bin/sh\ncase "$*" in *--models-only*) exit 1;; esac\n')
        r = self.run_("bash", REPO / "install.sh", "--update")
        self.assertEqual(r.returncode, 1)
        self.assertIn("doesn't recognize ads", r.stderr)

    def test_untouched_units_become_the_shipped_ones(self):
        units = self.old_box()
        self.update()
        for n in ("live", "remote"):
            self.assertEqual((units / f"adswap-{n}.service").read_text(), (REPO / f"pi/systemd/adswap-{n}.service").read_text())

    def test_an_install_that_stopped_halfway_does_not_turn_old_values_into_edits(self):
        units = self.old_box()
        pip = self.home / "adswap-box/.venv/bin/pip"
        pip.write_text("#!/bin/sh\nexit 1\n")
        self.assertNotEqual(self.run_("bash", REPO / "install.sh", "--update").returncode, 0)
        pip.write_text("#!/bin/sh\nexit 0\n")
        self.update()
        self.assertIn("--leave 0.4 ", (units / "adswap-live.service").read_text())


class PromiseTests(unittest.TestCase):
    """what SECURITY.md and the site say. if one of these fails, change the words too, not just the test."""

    def test_onnxruntime_telemetry_is_off(self):
        import adswap  # noqa: F401
        self.assertEqual(os.environ.get("ORT_DISABLE_TELEMETRY"), "1")

    def test_units_turn_it_off_too(self):
        for u in ("live", "queue", "update"):
            self.assertIn("Environment=ORT_DISABLE_TELEMETRY=1", (REPO / f"pi/systemd/adswap-{u}.service").read_text())

    def test_every_package_is_pinned_with_a_checksum(self):
        lock = REPO / "requirements.lock"
        if not lock.exists():
            self.skipTest("not in a checkout")
        entries = [e for e in re.split(r"\n(?=[a-z])", lock.read_text()) if re.match("[a-z]", e)]
        self.assertGreater(len(entries), 4)
        for e in entries:
            self.assertRegex(e, r"^[a-z0-9-]+==\S+")
            self.assertIn("--hash=sha256:", e)
        asked = {re.match(r"[\w-]+", ln)[0] for ln in (REPO / "requirements.txt").read_text().splitlines() if re.match(r"\w", ln)}
        self.assertLessEqual(asked, {e.split("==")[0] for e in entries})

    def test_the_phone_remote_is_off_by_default(self):
        sh = (REPO / "install.sh").read_text() + (REPO / "pi/skipper").read_text()
        for line in sh.splitlines():
            if "enable" in line and "adswap-remote" in line and "disable" not in line:
                self.assertIn("remote-was-on", line + (REPO / "pi/skipper").read_text())
        self.assertNotRegex((REPO / "install.sh").read_text(), r"enable[^\n]*adswap-remote")


if __name__ == "__main__":
    unittest.main()
