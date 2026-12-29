import json
import types
import unittest

from adswap import display
from adswap.display import DisplayGuard, current_mode, mode_ok, parse_mode


def out(name="HDMI-A-2", w=1920, h=1080, hz=60.0, enabled=True):
    return {"name": name, "enabled": enabled, "modes": [
        {"width": 3840, "height": 2160, "refresh": 30.0, "preferred": True, "current": (w, h) == (3840, 2160)},
        {"width": 1920, "height": 1080, "refresh": 60.0, "preferred": False, "current": (w, h) == (1920, 1080)}]}


class FakeRandr:
    def __init__(self, outputs, fail_set=False):
        self.outputs, self.fail_set, self.calls = outputs, fail_set, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[1:] == ["--json"]:
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(self.outputs), stderr="")
        if self.fail_set:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="nope")
        w, h = (int(x) for x in cmd[cmd.index("--mode") + 1].split("@")[0].split("x"))
        self.outputs = [out(o["name"], w, h) if o["name"] == cmd[2] else o for o in self.outputs]
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")


class FakeBrowser:
    def __init__(self, state="fullscreen"):
        self.calls, self.state = [], state

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "Browser.setWindowBounds":
            self.state = params["bounds"].get("windowState", self.state)
        return {"windowId": 7, "bounds": {"windowState": self.state}} if method == "Browser.getWindowForTarget" else {}


class FakeCover:
    def __init__(self):
        self.relayouts = 0

    def relayout(self):
        self.relayouts += 1


class ParseTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_mode("1920x1080@60"), (1920, 1080, 60.0))
        self.assertEqual(parse_mode("1920x1080"), (1920, 1080, None))
        with self.assertRaises(ValueError):
            parse_mode("1080p")

    def test_current_and_ok(self):
        self.assertEqual(current_mode(out(w=3840, h=2160)), (3840, 2160, 30.0))
        self.assertIsNone(current_mode(out(enabled=False)))
        self.assertTrue(mode_ok((1920, 1080, 60.0), (1920, 1080, 60.0)))
        self.assertTrue(mode_ok((1920, 1080, 59.94), (1920, 1080, 60.0)))
        self.assertTrue(mode_ok((1920, 1080, 50.0), (1920, 1080, None)))
        self.assertFalse(mode_ok((3840, 2160, 60.0), (1920, 1080, 60.0)))


class GuardTest(unittest.TestCase):
    def guard(self, outputs, **kw):
        run, b, c = FakeRandr(outputs, **kw), FakeBrowser(), FakeCover()
        return DisplayGuard("1920x1080@60", browser=b, cover=c, run=run, clock=lambda: self.now), run, b, c

    def setUp(self):
        self.now = 0.0

    def test_right_mode_is_left_alone(self):
        g, run, b, c = self.guard([out()])
        self.assertEqual(g.check(), "ok")
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(([m for m, _ in b.calls], c.relayouts), (["Browser.getWindowForTarget"], 0))

    def test_window_that_lost_full_screen_is_put_back(self):
        g, run, b, c = self.guard([out()])
        b.state = "maximized"
        with self.assertLogs("adswap.display", "WARNING"):
            self.assertEqual(g.check(), "refit")
        self.assertEqual([p["bounds"] for m, p in b.calls if m == "Browser.setWindowBounds"],
                         [{"windowState": "normal"}, {"windowState": "fullscreen"}])
        b.state, b.calls[:] = "normal", []
        self.assertEqual(g.check(), "ok")         # too soon to look again
        self.assertEqual(b.calls, [])
        self.now = display.FULLSCREEN_EVERY_S
        with self.assertLogs("adswap.display", "WARNING"):
            self.assertEqual(g.check(), "refit")
        self.assertEqual(b.state, "fullscreen")

    def test_4k_is_put_back_and_browser_and_cover_refit(self):
        g, run, b, c = self.guard([out(w=3840, h=2160)])
        self.assertEqual(g.check(), "fixed")
        self.assertIn(["wlr-randr", "--output", "HDMI-A-2", "--mode", "1920x1080@60", "--scale", "1"], run.calls)
        self.assertEqual([p["bounds"] for m, p in b.calls if m == "Browser.setWindowBounds"],
                         [{"windowState": "normal"}, {"left": 0, "top": 0, "width": 1920, "height": 1080},
                          {"windowState": "fullscreen"}])
        self.assertEqual(c.relayouts, 1)
        self.assertEqual(g.check(), "ok")

    def test_the_pointer_is_parked_again_only_after_a_mode_change(self):
        parked = []
        for outputs, want in (([out()], 0), ([out(w=3840, h=2160)], 1)):
            g, *_ = self.guard(outputs)
            g.park = parked.append
            g.check()
            self.assertEqual(len(parked), want)
        g, *_ = self.guard([out(w=3840, h=2160)])
        g.park = lambda env: 1 / 0
        self.assertEqual(g.check(), "fixed")

    def test_output_off_is_not_touched(self):
        g, run, _, _ = self.guard([out(enabled=False)])
        self.assertEqual(g.check(), "no-output")
        self.assertEqual(len(run.calls), 1)

    def test_named_output(self):
        run = FakeRandr([out("HDMI-A-1", 3840, 2160), out("HDMI-A-2", 3840, 2160)])
        g = DisplayGuard("1920x1080@60", output="HDMI-A-2", run=run)
        g.check()
        self.assertEqual(run.calls[-1][2], "HDMI-A-2")

    def test_idle_is_rate_limited_and_never_raises(self):
        g, run, _, _ = self.guard([out(w=3840, h=2160)], fail_set=True)
        with self.assertLogs("adswap.display", "ERROR") as logs:
            g.idle()
            g.idle()                      # too soon: no look
            self.assertEqual(len(run.calls), 2)   # --json + the failed --mode
            self.now = 5.0
            g.idle()                      # same failure again: tried, but not logged twice
        self.assertEqual(len(run.calls), 4)
        self.assertEqual(sum("display check failed" in m for m in logs.output), 1)

    def test_browser_failure_still_relayouts_cover(self):
        g, run, b, c = self.guard([out(w=3840, h=2160)])
        b.call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("devtools gone"))
        self.assertEqual(g.check(), "fixed")
        self.assertEqual(c.relayouts, 1)


if __name__ == "__main__":
    unittest.main()
