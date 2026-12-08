import json
import unittest

from adswap import player
from adswap.player import END_RULES, EndScreenDetector, end_screen, end_screen_state


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeBrowser:
    """eval() returns what the end-screen scan would: the visible label (or None) and the playback position.
    pos is a number, or a callable of the fake time (a video that advances)."""

    def __init__(self, clock=None):
        self.label = None
        self.pos = 100.0
        self.clock = clock
        self.down = False
        self.js = []

    def eval(self, js):
        self.js.append(js)
        if self.down:
            raise ConnectionError("devtools down")
        pos = self.pos(self.clock.now) if callable(self.pos) else self.pos
        return {"label": self.label, "pos": pos}


def run(det, clock, b, secs, step=1.0):
    out = None
    for _ in range(int(secs / step)):
        clock.now += step
        out = det.check() or out
    return out


class EndScreenTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.b = FakeBrowser(self.clock)
        self.det = EndScreenDetector(self.b, clock=self.clock)

    def test_nothing_on_screen_never_fires(self):
        self.assertIsNone(run(self.det, self.clock, self.b, 600))

    def test_fires_only_after_it_persists(self):
        self.b.label = "more to watch"
        self.assertIsNone(run(self.det, self.clock, self.b, 55))
        hit = run(self.det, self.clock, self.b, 10)
        self.assertEqual(hit[0], "more to watch")
        self.assertGreaterEqual(hit[1], 60)

    def test_transient_overlay_does_not_end_the_game(self):
        for _ in range(5):  # up 15 s, gone, up 15 s, ...
            self.b.label = "just watched"
            self.assertIsNone(run(self.det, self.clock, self.b, 50))
            self.b.label = None
            self.assertIsNone(run(self.det, self.clock, self.b, 3))

    def test_devtools_error_resets_the_count(self):
        self.b.label = "just watched"
        run(self.det, self.clock, self.b, 50)
        self.b.down = True
        self.assertIsNone(run(self.det, self.clock, self.b, 10))
        self.b.down = False
        self.assertIsNone(run(self.det, self.clock, self.b, 55))  # counting from zero again
        self.assertIsNotNone(run(self.det, self.clock, self.b, 10))

    def test_end_text_with_advancing_video_never_fires(self):
        self.b.label, self.b.pos = "just watched", lambda t: 3000 + t
        self.assertIsNone(run(self.det, self.clock, self.b, 600))

    def test_advancing_playback_resets_the_count(self):
        self.b.label = "more to watch"
        run(self.det, self.clock, self.b, 50)
        self.b.pos = 130.0  # moved once
        self.assertIsNone(run(self.det, self.clock, self.b, 55))
        self.assertIsNotNone(run(self.det, self.clock, self.b, 10))

    def test_frozen_time_text_fires_and_changing_time_text_does_not(self):
        self.b.label, self.b.pos = "watch again", "51:12 / 3:29:01"
        self.assertIsNone(run(self.det, self.clock, self.b, 55))
        self.assertIsNotNone(run(self.det, self.clock, self.b, 10))
        det = EndScreenDetector(self.b, clock=self.clock)
        self.b.pos = lambda t: "%d:%02d / 3:29:01" % (t // 60, t % 60)
        self.assertIsNone(run(det, self.clock, self.b, 300))

    def test_end_text_without_any_position_counts_as_frozen(self):
        self.b.label, self.b.pos = "just watched", None
        self.assertIsNotNone(run(self.det, self.clock, self.b, 70))

    def test_polls_are_rate_limited(self):
        self.b.label = "watch again"
        run(self.det, self.clock, self.b, 10, step=0.5)
        self.assertLessEqual(len(self.b.js), 6)

    def test_rules_are_data_in_the_js(self):
        rules = dict(END_RULES, text=["^custom end$"], persist_s=5.0)
        end_screen(self.b, rules)
        self.assertIn(json.dumps(rules), self.b.js[0])
        det = EndScreenDetector(self.b, rules, clock=self.clock)
        self.b.label = "custom end"
        self.assertIsNotNone(run(det, self.clock, self.b, 8))

    def test_rules_are_read_only_and_cover_the_known_screens(self):
        self.assertNotIn(".click(", player._END_JS)
        self.assertNotIn("dispatchEvent", player._END_JS)
        import re
        for text in ("JUST WATCHED", "More to Watch", "WATCH AGAIN"):
            self.assertTrue(any(re.search(p, text, re.I) for p in END_RULES["text"]), text)
        self.assertGreaterEqual(END_RULES["persist_s"], 60)
        self.assertFalse(any(re.search(p, "UP NEXT", re.I) for p in END_RULES["text"]))


def _launch_kw():
    import os
    exe = "/opt/pw-browsers/chromium"
    return {"executable_path": exe, "args": ["--no-sandbox"]} if os.path.isfile(exe) else {}


PAGE = """<body><div id=a>x</div><video style="width:300px;height:100px"></video>%s</body>"""


class RealDomTests(unittest.TestCase):
    """the js itself, in the pre-installed chromium (skipped where playwright is missing)."""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
            cls.br = cls.pw.chromium.launch(**_launch_kw())
        except Exception as e:
            raise unittest.SkipTest(f"no chromium: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.br.close()
        cls.pw.stop()

    def scan(self, body, state=False, page_tpl=PAGE):
        page = self.br.new_page()
        page.set_content(page_tpl % body)

        class B:
            def eval(_, js):
                return page.evaluate(js)

        r = (end_screen_state if state else end_screen)(B())
        page.close()
        return r

    def test_visible_text_matches_case_insensitively(self):
        self.assertEqual(self.scan("<h2>Just Watched</h2>"), "just watched")
        self.assertEqual(self.scan("<div><span>MORE TO WATCH</span></div>"), "more to watch")

    def test_hidden_or_offscreen_or_long_text_is_ignored(self):
        self.assertIsNone(self.scan("<h2 style='display:none'>MORE TO WATCH</h2>"))
        self.assertIsNone(self.scan("<h2 style='visibility:hidden'>UP NEXT</h2>"))
        self.assertIsNone(self.scan("<h2 style='opacity:0'>UP NEXT</h2>"))
        self.assertIsNone(self.scan("<ytu-up-next><yt-formatted-string>UP NEXT</yt-formatted-string></ytu-up-next>"))
        self.assertIsNone(self.scan("<h2 style='position:absolute;left:-5000px'>UP NEXT</h2>"))
        self.assertIsNone(self.scan("<p>the game is up next after the break, then more to watch tonight</p>"))
        self.assertIsNone(self.scan("<p>nothing to see</p>"))

    def test_live_play_chrome_never_matches(self):  # DOM facts from a live game on the pi (opacity 1, always rendered)
        chrome = ("<ytu-up-next><yt-formatted-string class='title'>UP NEXT</yt-formatted-string></ytu-up-next>"
                  "<button>Pause (k)</button><button>Next (SHIFT+n)</button>"
                  "<ytu-time-bar><span class='current-time'>51:12 / 3:29:01</span></ytu-time-bar>"
                  "<a>LIBRARY</a><a>HOME</a><span>\u2022 LIVE</span><span>KIRO 7</span>")
        self.assertIsNone(self.scan(chrome))
        self.assertEqual(self.scan(chrome + "<h2>JUST WATCHED</h2>"), "just watched")
        self.assertEqual(self.scan(chrome, state=True), (None, 0))  # video.currentTime of the empty <video>
        nov = "<body>%s</body>"  # no video: position comes from the time bar text
        self.assertEqual(self.scan(chrome + "<h2>JUST WATCHED</h2>", state=True, page_tpl=nov),
                         ("just watched", "51:12 / 3:29:01"))


if __name__ == "__main__":
    unittest.main()
