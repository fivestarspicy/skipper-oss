"""tv-remote keys over hdmi-cec (adswap/cec_keys.py): parsing cec-ctl --monitor output and debouncing."""
import unittest

from adswap import cec_keys as ck

TWO_LINE = """Received from TV to Playback Device 1 (0 to 4): USER_CONTROL_PRESSED (0x44):
	ui-cmd: up (0x01)
Received from TV to Playback Device 1 (0 to 4): USER_CONTROL_RELEASED (0x45)
Received from TV to Playback Device 1 (0 to 4): USER_CONTROL_PRESSED (0x44):
	ui-cmd: select (0x00)
Transmitted by Playback Device 1 to TV (4 to 0): REPORT_POWER_STATUS (0x90):
	pwr-state: on (0x00)
Received from TV to Playback Device 1 (0 to 4): USER_CONTROL_PRESSED (0x44):
	ui-cmd: exit (0x0d)
"""


class ParserTest(unittest.TestCase):
    def feed(self, text):
        p = ck.Parser()
        return [c for c in (p.feed(l) for l in text.splitlines(True)) if c is not None]

    def test_two_line_format(self):
        self.assertEqual(self.feed(TWO_LINE), [0x01, ck.RELEASE, 0x00, 0x0D])

    def test_one_line_format(self):
        self.assertEqual(self.feed("Received from TV (0 to 4): USER_CONTROL_PRESSED (0x44): ui-cmd: right (0x04)\n"),
                         [0x04])

    def test_ignores_our_own_and_other_messages(self):
        self.assertEqual(self.feed("Transmitted by Playback Device 1 to TV (4 to 0): REPORT_POWER_STATUS (0x90):\n"
                                   "\tpwr-state: on (0x00)\n"), [])


class KeysTest(unittest.TestCase):
    def test_map_and_debounce(self):
        t = [0.0]
        k = ck.Keys(clock=lambda: t[0])
        self.assertEqual(k.press(0x00), "playpause")
        t[0] += 0.2
        self.assertIsNone(k.press(0x00))        # held
        t[0] += 1.0
        self.assertEqual(k.press(0x04), "next_channel")
        self.assertIsNone(k.press(0x7E))        # unknown key: counted, no action
        self.assertEqual(k.counts, {"ok": 1, "right": 1, "key 0x7e": 1})

    def test_quick_taps_each_count(self):   # seen on a hisense: fast-forward x6, ~0.3 s apart, each released
        t = [0.0]
        k = ck.Keys(clock=lambda: t[0])
        acts = []
        for _ in range(6):
            acts.append(k.press(0x49))
            k.release()
            t[0] += 0.3
        self.assertEqual(acts, ["forward"] * 6)


if __name__ == "__main__":
    unittest.main()


class TvuiLayout(unittest.TestCase):
    def test_layout_scales_and_stays_on_screen(self):
        from adswap import tvui
        ui = {"bar": {"channel": "ESPN"}, "card": {"url": "http://x/p/A"}, "toast": "ESPN, from Sam's iPhone"}
        for w, h in ((1920, 1080), (3840, 2160), (1280, 720)):
            box = tvui.layout(w, h, ui)
            for name, (x, y, bw, bh) in box.items():
                self.assertTrue(0 <= x and x + bw <= w and 0 <= y and y + bh <= h, (name, w, h))
        self.assertEqual(tvui.layout(1920, 1080, {"bar": None, "card": None, "toast": None}), {})


class FindDev(unittest.TestCase):
    def test_picks_the_port_with_a_tv(self):
        outs = {"/dev/cec0": "Physical Address           : f.f.f.f\n", "/dev/cec1": "Physical Address           : 3.0.0.0\n"}
        self.assertEqual(ck.find_dev(["/dev/cec0", "/dev/cec1"], run_=outs.get), "/dev/cec1")
        self.assertEqual(ck.find_dev(["/dev/cec0"], run_=lambda d: "Physical Address : f.f.f.f"), "/dev/cec0")
        self.assertIsNone(ck.find_dev([]))
