"""tests for adswap/preflight.py: the checks install.sh runs before touching the pi. fake /proc, /etc, /sys trees."""
import tempfile
import unittest
from pathlib import Path

from adswap import preflight as pf


def tree(root, files):
    for rel, text in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


class FakeRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()


class HardwareTests(FakeRoot):
    def test_pi5_passes(self):
        tree(self.root, {"proc/device-tree/model": "Raspberry Pi 5 Model B Rev 1.0\x00"})
        r = pf.check_model(self.root)
        self.assertEqual((r.status, r.detail), (pf.PASS, "Raspberry Pi 5 Model B Rev 1.0"))

    def test_pi4_warns_pi3_fails_for_player(self):
        tree(self.root, {"proc/device-tree/model": "Raspberry Pi 4 Model B Rev 1.4\x00"})
        self.assertEqual(pf.check_model(self.root).status, pf.WARN)
        tree(self.root, {"proc/device-tree/model": "Raspberry Pi 3 Model B Plus Rev 1.3\x00"})
        r = pf.check_model(self.root)
        self.assertEqual(r.status, pf.FAIL)
        self.assertIn("Pi 5", r.fix)
        self.assertEqual(pf.check_model(self.root, player=False).status, pf.WARN)

    def test_not_a_pi(self):
        self.assertEqual(pf.check_model(self.root).status, pf.WARN)
        self.assertEqual(pf.check_model(self.root, player=False).status, pf.PASS)

    def test_ram(self):
        tree(self.root, {"proc/meminfo": "MemTotal:        3884412 kB\nMemFree: 1 kB\n"})
        self.assertEqual(pf.check_ram(self.root).status, pf.PASS)       # a 4 GB pi
        tree(self.root, {"proc/meminfo": "MemTotal:        1918240 kB\n"})
        self.assertEqual(pf.check_ram(self.root).status, pf.FAIL)       # 2 GB
        self.assertEqual(pf.check_ram(self.root, player=False).status, pf.PASS)

    def test_32bit_userland_on_64bit_kernel_fails(self):
        self.assertEqual(pf.check_arch("aarch64", "armhf").status, pf.FAIL)
        self.assertEqual(pf.check_arch("armv7l", "armhf").status, pf.FAIL)
        self.assertEqual(pf.check_arch("aarch64", "arm64").status, pf.PASS)
        self.assertEqual(pf.check_arch("x86_64", "").status, pf.PASS)   # no dpkg: trust uname

    def test_root_fails(self):
        self.assertEqual(pf.check_user(0).status, pf.FAIL)
        self.assertEqual(pf.check_user(1000).status, pf.PASS)


class OsTests(FakeRoot):
    def osr(self, **kv):
        tree(self.root, {"etc/os-release": "\n".join(f'{k}="{v}"' for k, v in kv.items())})
        return pf.check_os(self.root)

    def test_trixie_passes_bookworm_warns_bullseye_fails(self):
        self.assertEqual(self.osr(ID="debian", VERSION_CODENAME="trixie", PRETTY_NAME="Debian 13").status, pf.PASS)
        self.assertEqual(self.osr(ID="raspbian", ID_LIKE="debian", VERSION_CODENAME="bookworm").status, pf.WARN)
        self.assertEqual(self.osr(ID="debian", VERSION_CODENAME="bullseye").status, pf.FAIL)
        self.assertEqual(self.osr(ID="fedora", VERSION_CODENAME="").status, pf.WARN)
        self.assertEqual(self.osr(ID="ubuntu", ID_LIKE="debian", VERSION_CODENAME="noble").status, pf.WARN)

    def test_appliance_systems_and_old_ones_never_say_wipe(self):
        for kv in (dict(ID="haos", PRETTY_NAME="Home Assistant OS 18"), dict(ID="libreelec"),
                   dict(ID="debian", VERSION_CODENAME="bullseye")):
            r = self.osr(**kv)
            self.assertEqual(r.status, pf.FAIL)
            self.assertIn("spare microSD", r.fix)
        self.assertNotIn("reflash", pf.check_arch("armv7l", "armhf").fix)

    def test_python(self):
        self.assertEqual(pf.check_python((3, 9, 2)).status, pf.FAIL)
        self.assertEqual(pf.check_python((3, 13, 5)).status, pf.PASS)

    def test_disk(self):
        self.assertEqual(pf.check_disk(self.root + "/not/made/yet", min_gb=0).status, pf.PASS)
        self.assertEqual(pf.check_disk(self.root, min_gb=1e9).status, pf.FAIL)


class SudoNetworkTests(unittest.TestCase):
    def test_sudo_without_password(self):
        self.assertEqual(pf.check_sudo(tty=False, run=lambda cmd: (0, "")).status, pf.PASS)

    def test_sudo_is_not_needed_when_nothing_is_missing(self):
        have = pf.missing_packages(run=lambda cmd: (0, "installed"))
        self.assertEqual(have, [])
        self.assertEqual(pf.check_sudo(tty=False, run=lambda cmd: (1, ""), missing=have).status, pf.PASS)
        self.assertIn("chromium", pf.missing_packages(run=lambda cmd: (1, "")))

    def test_installer_and_preflight_agree_on_packages(self):
        sh = (Path(__file__).resolve().parents[2] / "install.sh").read_text()
        for p in pf.missing_packages(run=lambda cmd: (1, "")):
            self.assertIn(p, sh)

    def test_sudo_password_but_no_terminal_fails_with_a_way_out(self):
        r = pf.check_sudo(tty=False, run=lambda cmd: (1, ""))
        self.assertEqual(r.status, pf.FAIL)
        self.assertIn("sudo -v", r.fix)
        self.assertEqual(pf.check_sudo(tty=True, run=lambda cmd: (1, "")).status, pf.PASS)

    def test_piped_install_still_has_a_terminal(self):
        """`curl ... | bash`: stdin is the script, but sudo can ask on /dev/tty. (raspberry pi os asks since april 2026)"""
        import subprocess
        import sys
        # a process with a terminal of its own, and a stdin that isn't it
        code = ("import os, pty\nfrom adswap import preflight as pf\npid, fd = pty.fork()\n"
                "if pid == 0:\n    os.dup2(os.open('/dev/null', os.O_RDONLY), 0)\n    os._exit(0 if pf.has_terminal() else 1)\n"
                "raise SystemExit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))")
        pi = str(Path(__file__).resolve().parents[1])
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=pi, timeout=30).returncode, 0)
        none = subprocess.run([sys.executable, "-c", "from adswap import preflight as pf; raise SystemExit(pf.has_terminal())"],
                              cwd=pi, timeout=30, start_new_session=True, stdin=subprocess.DEVNULL)
        self.assertEqual(none.returncode, 0)

    def test_network(self):
        self.assertEqual(pf.check_network(("a", "b"), connect=lambda h: None).status, pf.PASS)

        def down(h):
            if h == "b":
                raise OSError("nope")
        r = pf.check_network(("a", "b"), connect=down)
        self.assertEqual(r.status, pf.FAIL)
        self.assertIn("b (OSError)", r.detail)


class DesktopTests(FakeRoot):
    def test_no_wayland_fails_with_raspi_config_fix(self):
        r = pf.check_desktop(self.root, procs={"Xorg"})
        self.assertEqual(r.status, pf.FAIL)
        self.assertIn("X11", r.detail)
        self.assertIn("do_wayland", r.fix)

    def test_no_desktop_at_all_suggests_a_spare_card_not_a_wipe(self):
        r = pf.check_desktop(self.root, procs={"pihole-FTL"}, root=self.root)
        self.assertEqual(r.status, pf.FAIL)
        self.assertIn("no desktop", r.detail)
        self.assertIn("spare microSD", r.fix)
        tree(self.root, {"usr/share/wayland-sessions/labwc.desktop": ""})
        self.assertIn("do_boot_behaviour", pf.check_desktop(self.root, procs=set(), root=self.root).fix)

    def test_neighbours(self):
        self.assertEqual(pf.check_neighbours({"labwc"}).status, pf.PASS)
        r = pf.check_neighbours({"pihole-FTL", "dockerd"})
        self.assertEqual(r.status, pf.PASS)
        self.assertIn("Pi-hole", r.detail)
        r = pf.check_neighbours({"kodi.bin", "pihole-FTL"})
        self.assertEqual(r.status, pf.WARN)
        self.assertIn("autostart off", r.fix)

    def test_labwc_on_wayland0_passes(self):
        tree(self.root, {"wayland-0": "", "wayland-0.lock": ""})
        self.assertEqual(pf.check_desktop(self.root, procs={"labwc"}).status, pf.PASS)
        self.assertEqual(pf.check_desktop(self.root, procs={"gnome-shell"}).status, pf.WARN)

    def test_other_socket_name_warns(self):
        tree(self.root, {"wayland-1": ""})
        r = pf.check_desktop(self.root, procs={"labwc"})
        self.assertEqual(r.status, pf.WARN)
        self.assertIn("wayland-1", r.fix)

    def test_autologin(self):
        self.assertEqual(pf.check_autologin(self.root, "pi").status, pf.WARN)
        tree(self.root, {"etc/lightdm/lightdm.conf": "[Seat:*]\n#autologin-user=\nautologin-user=pi\n"})
        self.assertEqual(pf.check_autologin(self.root, "pi").status, pf.PASS)
        self.assertEqual(pf.check_autologin(self.root, "spicy").status, pf.WARN)
        tree(self.root, {"etc/lightdm/lightdm.conf": "[Seat:*]\n",
                         "etc/lightdm/lightdm.conf.d/50-auto.conf": "autologin-user = spicy\n"})
        self.assertEqual(pf.autologin_user(self.root), "spicy")

    def test_screen(self):
        tree(self.root, {"sys/class/drm/card1-HDMI-A-1/status": "connected\n",
                         "sys/class/drm/card1-HDMI-A-2/status": "disconnected\n"})
        r = pf.check_screen(self.root)
        self.assertEqual((r.status, r.detail), (pf.PASS, "HDMI-A-1"))
        tree(self.root, {"sys/class/drm/card1-HDMI-A-1/status": "disconnected\n"})
        self.assertEqual(pf.check_screen(self.root).status, pf.WARN)


class RunAllTests(unittest.TestCase):
    def test_image_build_skips_live_system_checks(self):
        names = {r.name for r in pf.run_all(player=True, net=False, image=True)}
        self.assertEqual(names, {"user", "64-bit os", "os", "python", "disk space"})

    def test_report_lists_fixes_and_fails(self):
        lines = []
        code = pf.report([pf.Result("a", pf.PASS, "ok"), pf.Result("b", pf.FAIL, "bad", "do x"),
                          pf.Result("c", pf.WARN, "meh", "do y")], out=lines.append)
        self.assertEqual(code, 1)
        self.assertTrue(any("fix: do x" in ln for ln in lines))
        self.assertEqual(lines[-1], "preflight: FAILED (b)")
        self.assertEqual(pf.report([pf.Result("c", pf.WARN, "meh")], out=lines.append), 0)
        self.assertEqual(lines[-1], "preflight: ok with warnings (c)")


if __name__ == "__main__":
    unittest.main()
