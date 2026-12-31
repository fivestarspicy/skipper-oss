"""tests for adswap/update.py: when it updates, that it refuses bad downloads, and that a failed update rolls back."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from adswap import doctor, update

ROOT = Path(__file__).resolve().parents[2]


def make_tarball(tag, files=None, top=None, version=None, extra=None):
    """a release-shaped tar.gz in memory: one top folder with VERSION, install.sh, requirements.txt, pi/..."""
    top = top or f"skipper-{tag}"
    files = dict(files or {})
    files.setdefault("VERSION", (version or tag) + "\n")
    files.setdefault("install.sh", "#!/bin/bash\n")
    files.setdefault("requirements.txt", "numpy\n")
    files.setdefault("pi/adswap/update.py", "# new\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, text in files.items():
            data = text.encode()
            ti = tarfile.TarInfo(f"{top}/{name}")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        for ti in extra or []:
            tf.addfile(ti, io.BytesIO(b"x" * ti.size) if ti.isfile() else None)
    return buf.getvalue()


class VersionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(update.parse_version("v1.2.3"), (1, 2, 3, 0))
        self.assertEqual(update.parse_version("0.10.0"), (0, 10, 0, 0))
        self.assertEqual(update.parse_version("v1.2.3-4-gabc1234"), (1, 2, 3, 4))
        self.assertIsNone(update.parse_version("abc1234"))
        self.assertIsNone(update.parse_version("unknown"))

    def test_should_update(self):
        self.assertTrue(update.should_update("v0.1.0", "v0.1.1")[0])
        self.assertTrue(update.should_update("v0.9.0", "v0.10.0")[0])        # numeric, not string compare
        self.assertFalse(update.should_update("v0.1.1", "v0.1.1")[0])
        self.assertFalse(update.should_update("v0.2.0", "v0.1.9")[0])        # never downgrade
        self.assertFalse(update.should_update("v0.1.0-3-gabc", "v0.1.0")[0])  # git box ahead of the release
        self.assertTrue(update.should_update("v0.1.0-3-gabc", "v0.1.1")[0])
        self.assertTrue(update.should_update("5afe67a", "v0.1.0")[0])        # installed from git before releases
        self.assertFalse(update.should_update("5afe67a-dirty", "v9.0.0")[0])  # someone's working copy: hands off
        self.assertFalse(update.should_update("v0.1.0", "nightly")[0])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sha256(self):
        data = b"hello"
        h = hashlib.sha256(data).hexdigest()
        update.check_sha256(data, f"{h}  skipper-v1.0.0.tar.gz\n{'0' * 64}  other\n", "skipper-v1.0.0.tar.gz")
        with self.assertRaises(ValueError):
            update.check_sha256(b"tampered", f"{h}  skipper-v1.0.0.tar.gz\n", "skipper-v1.0.0.tar.gz")
        with self.assertRaises(ValueError):
            update.check_sha256(data, f"{h}  something-else.tar.gz\n", "skipper-v1.0.0.tar.gz")

    def test_extract_ok(self):
        top = update.safe_extract(make_tarball("v1.0.0"), self.d, "v1.0.0")
        self.assertEqual(top.name, "skipper-v1.0.0")
        self.assertTrue((top / "pi/adswap/update.py").is_file())

    def test_extract_refuses(self):
        with self.assertRaises(ValueError):          # VERSION inside doesn't match the tag
            update.safe_extract(make_tarball("v1.0.0", version="v0.9.0"), self.d / "a", "v1.0.0")
        with self.assertRaises(ValueError):          # path escape
            update.safe_extract(make_tarball("v1.0.0", files={"../evil": "x"}), self.d / "b", "v1.0.0")
        link = tarfile.TarInfo("skipper-v1.0.0/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        with self.assertRaises(ValueError):          # links
            update.safe_extract(make_tarball("v1.0.0", extra=[link]), self.d / "c", "v1.0.0")
        two = tarfile.TarInfo("other-top/x")
        two.size = 1
        with self.assertRaises(ValueError):          # more than one top folder
            update.safe_extract(make_tarball("v1.0.0", extra=[two]), self.d / "d", "v1.0.0")
        with self.assertRaises(ValueError):          # not a skipper release
            update.safe_extract(_without(make_tarball("v1.0.0"), "skipper-v1.0.0/install.sh"), self.d / "e", "v1.0.0")


def _without(data, name):
    src = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for m in src.getmembers():
            if m.name != name:
                tf.addfile(m, src.extractfile(m))
    return buf.getvalue()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = Path(self.tmp.name) / "box"
        self.units = Path(self.tmp.name) / "units"
        for rel, text in {"VERSION": "v1.0.0\n", "adswap/live.py": "old live\n", "model/model.npz": "old model",
                          "model/mobilenet_v3_small.onnx": "onnx", "assets/nature.jpg": "my picture",
                          ".venv/bin/python": "venv"}.items():
            (self.box / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.box / rel).write_text(text)
        self.units.mkdir()
        (self.units / "adswap-live.service").write_text("old unit")
        (self.units / "other.service").write_text("not ours")

    def tearDown(self):
        self.tmp.cleanup()

    def test_code_files_skip_kept(self):
        self.assertEqual(update.code_files(self.box), ["VERSION", "adswap/live.py", "model/model.npz"])

    def test_restore_puts_old_back(self):
        snap = self.box / ".updates/rollback-v1.0.0.tar.gz"
        update.snapshot(self.box, self.units, snap)
        # the "new version": changes a file, adds one, changes the unit, and touches things that must survive
        (self.box / "adswap/live.py").write_text("new live")
        (self.box / "adswap/newthing.py").write_text("new")
        (self.box / "VERSION").write_text("v1.1.0\n")
        (self.units / "adswap-live.service").write_text("new unit")
        (self.box / "assets/nature.jpg").write_text("my new picture")
        update.restore(self.box, self.units, snap)
        self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")
        self.assertFalse((self.box / "adswap/newthing.py").exists())
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertEqual((self.units / "adswap-live.service").read_text(), "old unit")
        self.assertEqual((self.box / "assets/nature.jpg").read_text(), "my new picture")   # never touched
        self.assertEqual((self.box / "model/mobilenet_v3_small.onnx").read_text(), "onnx")
        self.assertEqual((self.units / "other.service").read_text(), "not ours")

    def test_prune_keeps_newest(self):
        d = self.box / ".updates"
        d.mkdir()
        for i in range(4):
            p = d / f"rollback-v1.0.{i}.tar.gz"
            p.write_text("x")
            os.utime(p, (1000 + i, 1000 + i))
        update.prune(d, keep=2)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["rollback-v1.0.2.tar.gz", "rollback-v1.0.3.tar.gz"])


class FakeSystem:
    """stands in for subprocess.run: systemctl, the new install.sh, the import check and pip."""

    def __init__(self, box, install_ok=True, import_ok=True, units_ok=True):
        self.box, self.install_ok, self.import_ok, self.units_ok = Path(box), install_ok, import_ok, units_ok
        self.calls = []
        self.restarts = 0

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[0] == "systemctl":
            verb = cmd[2]
            if verb == "is-active":
                broke = not self.units_ok and update.installed_version(self.box) != "v1.0.0"
                out = "failed" if broke else "active"
            elif verb == "show":
                out = str(self.restarts)
        elif cmd[0] == "bash":                      # install.sh --update from the new release: copy pi/ over
            src = Path(kw["cwd"])
            shutil.copytree(src / "pi", self.box, dirs_exist_ok=True)
            shutil.copy(src / "VERSION", self.box / "VERSION")
            rc = 0 if self.install_ok else 1
        elif cmd[0].endswith("python"):
            rc = 0 if self.import_ok else 1
        return subprocess.CompletedProcess(cmd, rc, out, "" if rc == 0 else "ImportError: boom")


class UpdateFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.box, self.units, self.state = t / "box", t / "units", t / "state"
        (self.box / "adswap").mkdir(parents=True)
        (self.box / "adswap/live.py").write_text("old live\n")
        (self.box / "VERSION").write_text("v1.0.0\n")
        self.units.mkdir()
        self.tar = make_tarball("v1.1.0", files={"pi/adswap/live.py": "new live\n"})
        self.sums = f"{hashlib.sha256(self.tar).hexdigest()}  skipper-v1.1.0.tar.gz\n".encode()

    def tearDown(self):
        self.tmp.cleanup()

    def get(self, url, token=None, accept=None, limit=None):
        if url.endswith("/releases/latest"):
            return json.dumps({"tag_name": "v1.1.0", "assets": [
                {"name": "skipper-v1.1.0.tar.gz", "url": "https://api.github.com/a/1"},
                {"name": "SHA256SUMS", "url": "https://api.github.com/a/2"}]}).encode()
        return {"https://api.github.com/a/1": self.tar, "https://api.github.com/a/2": self.sums}[url]

    def go(self, sysfake, get=None):
        return update.update(self.box, "x/y", None, self.units, self.state, get=get or self.get, run=sysfake,
                             sleep=lambda s: None, settle_s=0)

    def result(self):
        return json.loads((self.state / "update.json").read_text())

    def test_updates(self):
        s = FakeSystem(self.box)
        self.assertEqual(self.go(s), "updated")
        self.assertEqual(update.installed_version(self.box), "v1.1.0")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "new live\n")
        self.assertIn(["systemctl", "--user", "restart", *update.UNITS], s.calls)
        self.assertEqual(self.result()["result"], "updated")
        self.assertTrue((self.box / ".updates/rollback-v1.0.0.tar.gz").is_file())
        self.assertEqual(self.go(FakeSystem(self.box)), "up_to_date")

    def test_bad_hash_changes_nothing(self):
        self.sums = f"{'0' * 64}  skipper-v1.1.0.tar.gz\n".encode()
        s = FakeSystem(self.box)
        with self.assertRaises(ValueError):
            self.go(s)
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertFalse(any(c[0] == "bash" for c in s.calls))

    def test_rolls_back_when_it_does_not_import(self):
        self.assertEqual(self.go(FakeSystem(self.box, import_ok=False)), "rolled_back")
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")
        self.assertEqual(self.result()["result"], "rolled_back")

    def test_failed_release_is_not_retried_every_night(self):
        self.assertEqual(self.go(FakeSystem(self.box, import_ok=False)), "rolled_back")
        s = FakeSystem(self.box)
        self.assertEqual(self.go(s), "skipped")
        self.assertFalse(any(c[0] == "bash" for c in s.calls))
        self.assertEqual(update.update(self.box, "x/y", None, self.units, self.state, force=True, get=self.get,
                                       run=FakeSystem(self.box), sleep=lambda s: None, settle_s=0), "updated")

    def test_manual_rollback_goes_to_the_version_before(self):
        self.assertEqual(self.go(FakeSystem(self.box)), "updated")
        self.assertEqual(update.manual_rollback(self.box, self.units, self.state, run=FakeSystem(self.box),
                                                 sleep=lambda s: None, settle_s=0), 0)
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")

    def test_rolls_back_when_units_fail(self):
        self.assertEqual(self.go(FakeSystem(self.box, units_ok=False)), "rolled_back")
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertIn("adswap-live.service", self.result()["detail"])

    def test_rolls_back_when_install_fails(self):
        self.assertEqual(self.go(FakeSystem(self.box, install_ok=False)), "rolled_back")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")


class PowerCut(BaseException):
    """the process is gone: nothing after this point runs, not even `except Exception`."""


class CutSystem(FakeSystem):
    """a power cut at one point of the update."""

    def __init__(self, box, at):
        super().__init__(box)
        self.at = at

    def __call__(self, cmd, **kw):
        if cmd[0] == "bash" and self.at != "before install":
            src = Path(kw["cwd"])
            (self.box / "adswap/extra.py").write_text("only in the new version\n")
            (self.box / "adswap/live.py").write_text("new li")        # half a file
            if self.at == "copying files":
                raise PowerCut
            shutil.copy(src / "VERSION", self.box / "VERSION")         # install.sh does this before pip
            if self.at == "installing packages":
                raise PowerCut
        if (cmd[0] == "bash" and self.at == "before install") or \
                (cmd[0].endswith("python") and self.at == "checking imports") or \
                (cmd[:3] == ["systemctl", "--user", "restart"] and self.at == "restarting"):
            raise PowerCut
        return super().__call__(cmd, **kw)


class PowerCutTests(UpdateFlowTests):
    POINTS = ("before install", "copying files", "installing packages", "checking imports", "restarting")

    def cut(self, at):
        self.tearDown()
        self.setUp()
        (self.units / "adswap-live.service").write_text("old unit\n")
        with self.assertRaises(PowerCut):
            self.go(CutSystem(self.box, at))
        self.assertTrue((self.box / ".updates/in-progress.json").is_file())

    def assert_old(self):
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")
        self.assertFalse((self.box / "adswap/extra.py").exists())
        self.assertFalse((self.box / ".updates/in-progress.json").exists())

    def test_next_run_finishes_the_update(self):
        for at in self.POINTS:
            with self.subTest(at):
                self.cut(at)
                s = FakeSystem(self.box)
                self.assertEqual(self.go(s), "updated")
                self.assertTrue(any(c[0] == "bash" for c in s.calls))    # really installed again, not "up to date"
                self.assertEqual((self.box / "adswap/live.py").read_text(), "new live\n")
                self.assertFalse((self.box / ".updates/in-progress.json").exists())
                self.assertEqual(self.go(FakeSystem(self.box)), "up_to_date")

    def test_offline_after_the_cut_goes_back_to_the_old_version(self):
        def offline(*a, **kw):
            raise OSError("no network")
        for at in self.POINTS:
            with self.subTest(at):
                self.cut(at)
                with self.assertRaises(OSError):
                    self.go(FakeSystem(self.box), get=offline)
                self.assert_old()
                self.assertEqual(self.result()["result"], "interrupted")

    def test_cut_again_while_putting_the_old_version_back(self):
        self.cut("installing packages")
        with mock.patch.object(update, "restore", side_effect=PowerCut), self.assertRaises(PowerCut):
            self.go(FakeSystem(self.box))
        self.assertTrue((self.box / ".updates/in-progress.json").is_file())
        self.assertEqual(self.go(FakeSystem(self.box)), "updated")

    def test_old_packages_not_back_yet_keeps_the_note(self):
        class NoPip(FakeSystem):
            def __call__(self, cmd, **kw):
                if cmd[0].endswith("pip"):
                    return subprocess.CompletedProcess(cmd, 1, "", "no network")
                return super().__call__(cmd, **kw)
        self.cut("installing packages")
        update.recover(self.box, self.units, self.state, run=NoPip(self.box), sleep=lambda s: None, settle_s=0)
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertTrue((self.box / ".updates/in-progress.json").is_file())
        update.recover(self.box, self.units, self.state, run=FakeSystem(self.box), sleep=lambda s: None, settle_s=0)
        self.assert_old()

    def test_lost_snapshot_installs_again(self):
        self.cut("installing packages")
        (self.box / ".updates/rollback-v1.0.0.tar.gz").write_bytes(b"")
        self.assertEqual(self.go(FakeSystem(self.box)), "updated")
        self.assertEqual((self.box / "adswap/live.py").read_text(), "new live\n")
        self.assertFalse((self.box / ".updates/in-progress.json").exists())

    def test_manual_rollback_after_a_cut(self):
        for at in self.POINTS:
            with self.subTest(at):
                self.cut(at)
                self.assertEqual(update.manual_rollback(self.box, self.units, self.state, run=FakeSystem(self.box),
                                                         sleep=lambda s: None, settle_s=0), 0)
                self.assert_old()

    def test_the_kept_updater_recovers_when_the_installed_one_is_ruined(self):
        self.cut("copying files")
        (self.box / "adswap/update.py").write_text("")
        env = dict(os.environ, HOME=str(self.box.parent / "home"), PATH="/nonexistent")   # no systemctl here
        pip = self.box / ".venv/bin/pip"
        pip.parent.mkdir(parents=True)
        pip.write_text("#!/bin/sh\nexit 0\n")
        pip.chmod(0o755)
        code = ("import sys, runpy, time; time.sleep = lambda s: None; sys.argv = ['update.py', '--recover']; "
                f"runpy.run_path({str(self.box / '.updates/update.py')!r}, run_name='__main__')")
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_old()


class GoingBackTests(UpdateFlowTests):
    """`skipper update --rollback` sticks: the version left is skipped, a newer one isn't, and a power cut can't undo it."""

    def setUp(self):
        super().setUp()
        self.latest = "v1.1.0"
        self.assertEqual(self.go(FakeSystem(self.box)), "updated")

    def get(self, url, token=None, accept=None, limit=None):
        if url.endswith("/releases/latest") and self.latest != "v1.1.0":
            self.tar = make_tarball(self.latest, files={"pi/adswap/live.py": f"live {self.latest}\n"})
            self.sums = f"{hashlib.sha256(self.tar).hexdigest()}  skipper-{self.latest}.tar.gz\n".encode()
        return super().get(url).replace(b"v1.1.0", self.latest.encode()) if url.endswith("/releases/latest") else super().get(url)

    def back(self, sysfake=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = update.manual_rollback(self.box, self.units, self.state, run=sysfake or FakeSystem(self.box), sleep=lambda s: None, settle_s=0)
        return rc, out.getvalue()

    def night(self):
        s = FakeSystem(self.box)
        res = self.go(s)
        self.assertEqual(any(c[0] == "bash" for c in s.calls), res == "updated")
        return res, update.installed_version(self.box)

    # these start from a box that isn't updated yet
    test_updates = test_bad_hash_changes_nothing = test_rolls_back_when_it_does_not_import = None
    test_failed_release_is_not_retried_every_night = test_manual_rollback_goes_to_the_version_before = None
    test_rolls_back_when_units_fail = test_rolls_back_when_install_fails = None

    def test_the_version_left_stays_away_and_a_newer_one_comes(self):
        rc, said = self.back()
        self.assertEqual(rc, 0)
        self.assertIn("went back from v1.1.0 to v1.0.0", said)
        self.assertIn("v1.1.0 won't be installed again by itself; the next newer version will", said)
        for _ in range(3):
            self.assertEqual(self.night(), ("skipped", "v1.0.0"))
        self.latest = "v1.1.1"
        self.assertEqual(self.night(), ("updated", "v1.1.1"))
        self.assertIsNone(update.skipping(self.box, self.state))
        self.assertEqual(self.night(), ("up_to_date", "v1.1.1"))

    def test_an_offline_night_does_not_forget_it(self):
        self.back()
        update.write_result(self.state, result="failed", detail="no network")      # what main() writes then
        self.assertEqual(self.night(), ("skipped", "v1.0.0"))
        self.assertEqual((self.result()["result"], self.result()["latest"]), ("rolled_back", "v1.1.0"))   # for an older updater
        (self.box / ".updates/skip.json").unlink()                                  # only that file knows
        self.assertEqual(self.night(), ("skipped", "v1.0.0"))

    def test_a_release_that_failed_here_survives_an_offline_night_too(self):
        self.latest = "v1.2.0"
        self.assertEqual(self.go(FakeSystem(self.box, import_ok=False)), "rolled_back")
        update.write_result(self.state, result="failed", detail="no network")
        self.assertEqual(self.night(), ("skipped", "v1.1.0"))
        self.assertIn("v1.2.0 didn't work here", update.why_skipping(update.skipping(self.box, self.state), "v1.1.0"))

    def test_force_brings_it_back(self):
        self.back()
        self.assertEqual(update.update(self.box, "x/y", None, self.units, self.state, force=True, get=self.get,
                                       run=FakeSystem(self.box), sleep=lambda s: None, settle_s=0), "updated")
        self.assertEqual(self.night(), ("up_to_date", "v1.1.0"))

    def test_going_back_twice_skips_both_and_never_goes_forward(self):
        self.latest = "v1.2.0"
        self.assertEqual(self.night(), ("updated", "v1.2.0"))
        self.assertEqual(self.back()[0], 0)
        self.assertEqual(update.installed_version(self.box), "v1.1.0")
        self.assertEqual(self.back()[0], 0)
        self.assertEqual(update.installed_version(self.box), "v1.0.0")
        self.assertEqual(self.back()[0], 1)                                          # nothing older: not up to v1.1.0
        for self.latest in ("v1.2.0", "v1.1.0"):                                    # v1.2.0 pulled: v1.1.0 is the latest again
            self.assertEqual(self.night(), ("skipped", "v1.0.0"))

    def test_the_words(self):
        self.back()
        with self.assertLogs("adswap.update", "INFO") as logs:
            self.night()
        said = "\n".join(logs.output)
        self.assertIn("staying on v1.0.0: you went back from v1.1.0, so that one is skipped. the next newer version is installed as usual", said)
        self.assertIn("skipper update --force", said)
        out = io.StringIO()
        with mock.patch.object(update, "STATE", self.state), mock.patch.object(update, "http_get", self.get), \
                mock.patch.object(update, "latest_release", lambda repo, token: {"tag": "v1.1.0", "assets": {}}), contextlib.redirect_stdout(out):
            update.main(["--check", "--box", str(self.box)])
        self.assertIn("no update: staying on v1.0.0", out.getvalue())

    def test_the_doctor_says_so(self):
        on = lambda *a: (0, "enabled")   # noqa: E731
        with mock.patch.object(Path, "home", return_value=self.box.parent):
            check = lambda: doctor.check_updates(on, self.box, self.state)   # noqa: E731
            self.assertNotIn("staying", check().detail)
            self.back()
            r = check()
            self.assertEqual(r.status, "PASS")
            self.assertIn("staying on v1.0.0: you went back from v1.1.0", r.detail)
            update.write_skip(self.box, "v1.1.0", "failed", "boom")
            self.assertEqual(check().status, "WARN")
            (self.box / ".updates/in-progress.json").write_text("{}")
            self.assertIn("cut off", check().detail)
            (self.box / ".updates/in-progress.json").unlink()
            self.latest = "v1.2.0"
            self.night()
            self.assertEqual((check().status, "staying" in check().detail), ("PASS", False))

    def test_a_power_cut_at_every_step_still_ends_on_the_old_version(self):
        real_copy = shutil.copy2

        def half_way(src, dst, **kw):
            real_copy(src, dst, **kw)
            raise PowerCut
        cuts = {"after the first file": mock.patch.object(update.shutil, "copy2", half_way),
                "before the first file": mock.patch.object(update, "restore", side_effect=PowerCut),
                "fetching packages": mock.patch.object(update, "pip_reinstall", side_effect=PowerCut),
                "restarting": mock.patch.object(update, "restart_and_settle", side_effect=PowerCut),
                "before the note": mock.patch.object(update, "begin", side_effect=PowerCut)}
        for at, cut in cuts.items():
            for then in ("the night", "going back again", "offline"):
                with self.subTest(at, then=then):
                    self.tearDown()
                    self.setUp()
                    with cut, self.assertRaises(PowerCut):
                        self.back()
                    if at == "before the note":                 # nothing had changed: still on it, whole, and it can be left again
                        self.assertEqual(update.installed_version(self.box), "v1.1.0")
                        self.assertEqual(self.night(), ("up_to_date", "v1.1.0"))
                        self.assertIsNone(update.skipping(self.box, self.state))
                        self.assertEqual(self.back()[0], 0)
                    elif then == "going back again":
                        self.assertEqual(self.back()[0], 0 if at != "restarting" else 1)      # restarting: it was already back
                    elif then == "offline":
                        update.recover(self.box, self.units, self.state, run=FakeSystem(self.box), sleep=lambda s: None, settle_s=0)
                    for _ in range(2):
                        self.assertEqual(self.night(), ("skipped", "v1.0.0"))
                    self.assertEqual((self.box / "adswap/live.py").read_text(), "old live\n")
                    self.assertFalse((self.box / ".updates/in-progress.json").exists())
                    self.latest = "v1.2.0"
                    self.assertEqual(self.night(), ("updated", "v1.2.0"))

    def test_no_packages_yet_is_said_and_finished_later(self):
        class NoPip(FakeSystem):
            def __call__(self, cmd, **kw):
                return subprocess.CompletedProcess(cmd, 1, "", "no network") if cmd[0].endswith("pip") else super().__call__(cmd, **kw)
        rc, said = self.back(NoPip(self.box))
        self.assertEqual((rc, update.installed_version(self.box)), (0, "v1.0.0"))
        self.assertIn("couldn't be fetched", said)
        self.assertEqual(self.night(), ("skipped", "v1.0.0"))
        self.assertFalse((self.box / ".updates/in-progress.json").exists())

    def test_it_waits_for_a_running_update(self):
        with open(self.box / ".updates/lock", "w") as f, mock.patch.object(update, "manual_rollback") as back:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(update.main(["--rollback", "--box", str(self.box)]), 1)
            back.assert_not_called()


class RedirectTests(unittest.TestCase):
    def test_token_not_sent_to_download_host(self):
        h = update._DropAuthOnRedirect()
        req = urllib.request.Request("https://api.github.com/repos/x/y/releases/assets/1",
                                     headers={"Authorization": "Bearer SECRET"})
        new = h.redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob?sig=1")
        self.assertNotIn("Authorization", new.headers)
        same = h.redirect_request(req, None, 302, "Found", {}, "https://api.github.com/other")
        self.assertEqual(same.headers.get("Authorization"), "Bearer SECRET")


class ShippedFilesTests(unittest.TestCase):
    def test_units_point_at_the_updater(self):
        svc = (ROOT / "pi/systemd/adswap-update.service").read_text()
        self.assertIn("-m adswap.update --auto", svc)
        self.assertIn("no-auto-update", svc)
        self.assertIn("OnCalendar=", (ROOT / "pi/systemd/adswap-update.timer").read_text())

    def test_install_knows_update_mode(self):
        sh = (ROOT / "install.sh").read_text()
        self.assertIn("--update) UPDATE=1", sh)
        self.assertIn('if [ -f "$SRC/VERSION" ]', sh)

    def test_install_saves_the_token_privately(self):
        sh = (ROOT / "install.sh").read_text()
        self.assertIn('(umask 077; printf', sh)
        self.assertIn('/.config/skipper/github.token"', sh)
        self.assertIn("don't put the github token on the command line", sh)


if __name__ == "__main__":
    unittest.main()
