import os
import signal
import socket
import struct
import tempfile
import threading
import types
import unittest
from pathlib import Path

from adswap import display, doctor, heartbeat, toplevel
from adswap.display import DisplayGuard
from tests.test_display import FakeBrowser, FakeCover, FakeRandr, out

HANDLES = 0xff000000
WATCH = "https://tv.youtube.com/watch/abc"


class FakeCompositor(threading.Thread):
    """enough of labwc: a registry, a seat, and the window list. windows = [[app, title, {states}]]."""

    def __init__(self, folder, windows, manager=True, stubborn=False):
        super().__init__(daemon=True)
        self.windows, self.has_manager, self.stubborn, self.asked = windows, manager, stubborn, []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(os.path.join(folder, "wayland-0"))
        self.srv.listen(4)
        self.start()

    def run(self):
        while True:
            try:
                self.conn = self.srv.accept()[0]
            except OSError:
                return
            with self.conn:
                self.serve()

    def send(self, obj, op, p=b""):
        self.conn.sendall(struct.pack("<II", obj, ((8 + len(p)) << 16) | op) + p)

    def state(self, i):
        st = sorted(self.windows[i][2])
        self.send(HANDLES + i, 4, struct.pack(f"<{len(st) + 1}I", 4 * len(st), *st))
        self.send(HANDLES + i, 5)

    def serve(self):
        buf, reg, man = b"", None, None
        while True:
            data = self.conn.recv(4096)
            if not data:
                return
            buf += data
            while len(buf) >= 8:
                obj, head = struct.unpack("<II", buf[:8])
                p, buf, op = buf[8:head >> 16], buf[head >> 16:], head & 0xffff
                if (obj, op) == (1, 1):
                    reg = struct.unpack("<I", p)[0]
                    for name, iface in ((1, toplevel.SEAT), (2, toplevel.MANAGER)):
                        if name == 1 or self.has_manager:
                            self.send(reg, 0, toplevel._u(name) + toplevel._string(iface) + toplevel._u(3))
                elif (obj, op) == (1, 0):
                    self.send(struct.unpack("<I", p)[0], 0, b"\0" * 4)
                elif obj == reg and struct.unpack("<I", p[:4])[0] == 2:
                    man = struct.unpack("<I", p[-4:])[0]
                    for i, (app, title, _) in enumerate(self.windows):
                        self.send(man, 0, toplevel._u(HANDLES + i))
                        self.send(HANDLES + i, 0, toplevel._string(title))
                        self.send(HANDLES + i, 1, toplevel._string(app))
                        self.state(i)
                elif obj >= HANDLES:
                    self.asked.append((obj - HANDLES, op))
                    st = self.windows[obj - HANDLES][2]
                    if not self.stubborn:
                        if op in (toplevel.UNSET_MINIMIZED, toplevel.ACTIVATE):
                            st.discard(toplevel.MINIMIZED)
                        if op == toplevel.SET_FULLSCREEN:
                            st.add(toplevel.FULLSCREEN)
                        self.state(obj - HANDLES)


class LookTests(unittest.TestCase):
    def desktop(self, windows, **kw):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = FakeCompositor(tmp.name, windows, **kw)
        self.addCleanup(c.srv.close)
        return c, {"XDG_RUNTIME_DIR": tmp.name, "WAYLAND_DISPLAY": "wayland-0"}

    def test_a_window_on_the_tv_is_left_alone(self):
        c, env = self.desktop([["chromium", "Bears", {2, 3}]])
        self.assertEqual(toplevel.look("Bears", env, fix=True), "shown")
        self.assertEqual(c.asked, [])

    def test_a_minimized_window_comes_back_and_only_when_asked(self):
        c, env = self.desktop([["foot", "t", set()], ["chromium", "Bears - Chromium", {1}]])
        self.assertEqual(toplevel.look("Bears", env), "minimized")
        self.assertEqual(c.asked, [])
        self.assertEqual(toplevel.look("Bears", env, fix=True), "restored")
        self.assertEqual(c.asked, [(1, 3), (1, 4), (1, 8)])
        self.assertEqual(toplevel.look("Bears", env), "shown")

    def test_a_window_that_stays_away_is_reported(self):
        _, env = self.desktop([["chromium", "Bears", {1}]], stubborn=True)
        self.assertEqual(toplevel.look("Bears", env, fix=True), "minimized")

    def test_someones_own_chromium_is_never_touched(self):
        c, env = self.desktop([["chromium", "Mail - Chromium", {1}], ["chromium", "Bears - Chromium", {3}]])
        self.assertEqual(toplevel.look("Bears", env, fix=True), "shown")
        self.assertIsNone(toplevel.look("Something else", env, fix=True))
        self.assertIsNone(toplevel.look(None, env, fix=True))
        self.assertEqual(c.asked, [])

    def test_other_desktops_raise_instead_of_guessing(self):
        _, env = self.desktop([], manager=False)
        with self.assertRaises(LookupError):
            toplevel.look("x", env)
        with self.assertRaises(OSError):
            toplevel.look("x", {"XDG_RUNTIME_DIR": "/nonexistent"})

    def test_close_menus_only_signals_the_desktop(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, name in (("41", "labwc"), ("42", "chromium")):
                (Path(d) / pid).mkdir()
                (Path(d) / pid / "comm").write_text(name + "\n")
            sent = []
            self.assertEqual(toplevel.close_menus(d, lambda *a: sent.append(a)), 1)
        self.assertEqual(sent, [(41, signal.SIGHUP)])


class Tab(FakeBrowser):
    url, wide, down = WATCH, 1920, False

    def eval(self, js):
        if self.down:
            raise ConnectionError("gone")
        return {"document.title": "Bears", "location.href": self.url, "innerWidth": self.wide}[js]


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.now, self.seen, self.restarts, self.menus = 0.0, "shown", 0, 0
        self.b = Tab()
        self.g = DisplayGuard("1920x1080@60", browser=self.b, cover=FakeCover(), run=FakeRandr([out()]),
                              clock=lambda: self.now, look=lambda *a: self.seen, close_menus=self.menu, restart=self.restart)

    def menu(self):
        self.menus += 1

    def restart(self):
        self.restarts += 1

    def tick(self, seen, n=1):
        for _ in range(n):
            self.now += 5.0
            self.seen = seen
            self.g.idle()

    def test_shown_changes_nothing(self):
        self.tick("shown", 20)
        self.assertEqual((self.restarts, self.menus, self.b.hidden), (0, 0, False))
        self.assertNotIn("Browser.setWindowBounds", [m for m, _ in self.b.calls])

    def test_back_at_once_menu_closed_and_the_page_refitted(self):
        self.tick("shown")
        with self.assertLogs("adswap.display", "WARNING"):
            self.tick("restored")
            self.b.wide = 913
            self.tick("shown")
        self.assertEqual((self.menus, self.restarts, self.b.state), (1, 0, "fullscreen"))
        self.assertIn(("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "normal"}}), self.b.calls)

    def test_stuck_window_restarts_chromium_once_and_returns_to_the_channel(self):
        with self.assertLogs("adswap.display", "WARNING"):
            self.tick("minimized", display.AWAY_CHECKS - 1)
            self.assertEqual((self.restarts, self.b.hidden), (0, True))
            self.tick("minimized", 60)
            self.assertEqual(self.restarts, 1)      # not again within RESTART_EVERY_S
        self.b.down = True
        self.g._return = (WATCH, self.now)
        self.tick("shown")
        self.b.down, self.b.url = False, "https://tv.youtube.com/"
        self.tick("shown", 3)
        self.assertEqual([p for m, p in self.b.calls if m == "Page.navigate"], [{"url": WATCH}])
        self.assertFalse(self.b.hidden)

    def test_a_restart_during_sign_in_goes_nowhere(self):
        self.b.url = "https://accounts.google.com/signin"
        with self.assertLogs("adswap.display", "WARNING"):
            self.tick("minimized", display.AWAY_CHECKS)
        self.assertEqual((self.restarts, self.g._return), (1, None))

    def test_a_window_that_never_goes_full_screen_restarts_chromium(self):
        self.b.call = lambda m, **p: {"windowId": 7, "bounds": {"windowState": "normal"}}
        with self.assertLogs("adswap.display", "WARNING"):
            self.tick("shown", 60)
        self.assertEqual(self.restarts, 1)

    def test_failures_never_reach_the_tv_loop(self):
        def boom(*a):
            raise LookupError("no such desktop")
        self.g.look = boom
        with self.assertLogs("adswap.display", "WARNING") as cm:
            self.tick("shown", 10)
        self.assertEqual((len(cm.output), self.b.hidden), (1, False))      # said once
        self.g.look, self.g.close_menus, self.g.restart = (lambda *a: self.seen), boom, boom
        with self.assertLogs("adswap.display", "WARNING"):
            self.tick("restored")
            self.tick("minimized", 10)


class ReportTests(unittest.TestCase):
    def test_status_says_hidden(self):
        from adswap.live import Actuator, Pipeline
        from adswap.steer import Hooks
        from tests.test_live_guards import make_detector
        with tempfile.TemporaryDirectory() as d:
            b = types.SimpleNamespace(hidden=True)
            act = Actuator(lambda: (True, 0.0), lambda: (True, 0.0))
            h = Hooks(0.0, d, Pipeline(make_detector(), 1.0), act, browser=b)
            s = h._status()
            self.assertEqual(s["health"], "hidden")
            self.assertIn("minimized", s["detail"])
        self.assertIn("hidden", heartbeat.BAD_HEALTH)

    def test_doctor(self):
        b = Tab()
        self.assertEqual(doctor.check_window(b, lambda *a: "minimized").status, doctor.FAIL)
        self.assertEqual(doctor.check_window(b, lambda *a: "shown").status, doctor.PASS)

        def none(*a):
            raise LookupError("x")
        self.assertEqual(doctor.check_window(b, none).status, doctor.PASS)


if __name__ == "__main__":
    unittest.main()
