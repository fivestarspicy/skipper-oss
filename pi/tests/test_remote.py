"""the phone remote (remote.py): fake tv tab, fake browser-level devtools, synthetic guide rows with made-up show
names, a real http server on port 0. no chromium, no youtube tv."""
import http.client
import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from adswap import control, player, remote
from adswap.remote import ActionError, Cdp, Guide, Remote, TvTab

W1 = "watch/AAAAAAAAAA1?vp=0gEEEgIwAQ%3D%3D"
W2 = "watch/BBBBBBBBBB2?vp=xyz%3D"
W3 = "watch/CCCCCCCCCC3?vp=1"


def airing(title, time="7:00 PM", live=False, sub="", href="watch/x"):
    return {"time": time, "title": title, "sub": sub, "href": href, "live": live}


def rows():
    """made-up guide: a sports channel, two favourites, one with no direct link, one empty name."""
    return [
        {"name": "Zed Network", "href": W1, "airings": [
            airing("Old Show", "6:00 PM"), airing("Otters at Badgers", "7:00 PM", live=True, sub="College Football"),
            airing("Postgame Talk", "10:30 PM")]},
        {"name": "KING 5", "href": W2, "airings": [airing("Evening Newsish", live=True), airing("Quiz Night", "7:30 PM")]},
        {"name": "ESPN", "href": W3, "airings": [airing("Highlight Hour", live=True, sub="Studio show")]},
        {"name": "Mystery Ch", "href": None, "airings": [airing("Murder at the Lighthouse", live=True, href="live")]},
        {"name": "", "href": W1, "airings": []},
    ]


class FakeTv:
    """the tv tab: one <video>, the player buttons, location.href. records every eval / call together with the
    user_paused value in control.json at that moment."""

    def __init__(self, state_dir=None):
        self.dir = state_dir
        self.url = "https://tv.youtube.com/watch/AAAAAAAAAA1?vp=0gEEEgIwAQ%3D%3D"
        self.paused, self.has_video, self.t = False, True, 100.0
        self.buttons = {"Pause", "Play (", "Forward to live", "Subtitles"}
        self.cc = "false"
        self.calls = []
        self.down = False

    def _rec(self, what):
        up = control.read_control(self.dir)["user_paused"] if self.dir else None
        self.calls.append((what, up))

    def eval(self, js):
        if self.down:
            raise ConnectionError("devtools down")
        if js == remote._NOW_JS:
            self._rec("now")
            return {"url": self.url, "title": "Otters at Badgers", "sub": "Q2 7:12", "has_video": self.has_video,
                    "paused": self.paused if self.has_video else None, "t": self.t, "captions": self.cc}
        m = re.search(r"\}\)\((\".*\")\)$", js)
        if m and "b.click()" in js:
            prefix = json.loads(m.group(1))
            self._rec(("click", prefix))
            if prefix not in self.buttons or not self.has_video:
                return None
            if prefix == "Pause":
                self.paused = True
            elif prefix == "Play (":
                self.paused = False
            elif prefix == "Subtitles":
                self.cc = "true" if self.cc == "false" else "false"
            return {"label": prefix, "pressed": self.cc}
        if js.startswith("location.href = "):
            self.url = json.loads(js[len("location.href = "):-len("; true")])
            self._rec(("navigate", self.url))
            return True
        for body in ("v.pause()", "v.play()", "currentTime"):
            if body in js:
                self._rec(("video", js.split("return false;")[1].split("; return true")[0].strip()))
                if not self.has_video:
                    return False
                if "v.pause()" in js:
                    self.paused = True
                elif "v.play()" in js and ("if (v.paused)" not in js or self.paused):
                    self.paused = False
                return True
        raise AssertionError("unexpected js: " + js[:80])

    def call(self, method, **params):
        self._rec(("call", method))
        return {}

    def close(self):
        self._rec("close")


class FakeCdp:
    """browser-level devtools: createTarget / attach / emulation / evaluate / closeTarget, scripted per test."""

    def __init__(self, evals=None, raise_on=None):
        self.calls = []
        self.scratch_sessions = set()
        self.evals = evals or {}    # js constant (or callable(js)) -> value
        self.raise_on = raise_on
        self.closed = False
        self.targets = []

    def call(self, method, session=None, **params):
        self.calls.append((method, session, params))
        if self.raise_on and self.raise_on(method, params):
            raise RuntimeError("boom in " + method)
        if method == "Target.createTarget":
            return {"targetId": "SCRATCH1"}
        if method == "Target.attachToTarget":
            return {"sessionId": "SESS1"}
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Runtime.evaluate":
            js = params["expression"]
            v = self.evals.get(js) if js in self.evals else self.evals.get("*")
            return {"result": {"value": v(js) if callable(v) else v}}
        return {}

    def close(self):
        self.closed = True

    def methods(self):
        return [c[0] for c in self.calls]


def no_spawn(f):
    f()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = control.state_dir(Path(self.tmp.name) / "state")
        self.tv = FakeTv(self.d)
        self.cdp = FakeCdp()
        self.sleeps, self.mono = [], [0.0]
        self.r = Remote(self.d, self.tv, lambda: self.cdp, sleep=self.sleep, mono=lambda: self.mono[0], spawn=no_spawn,
                        cache_s=0)
        self.r.guide.scrape = lambda: rows()
        self.r.guide.channels = remote.build_channels(rows())
        self.r.guide.fetched_at = self.r.clock()

    def tearDown(self):
        self.tmp.cleanup()

    def sleep(self, s):
        self.sleeps.append(s)
        self.mono[0] += s

    def key(self, name):
        return next(c["key"] for c in self.r.guide.channels if c["name"] == name)


# ---------- guide -> channel model ----------

class ChannelModel(unittest.TestCase):
    def test_rows_to_channels(self):
        ch = remote.build_channels(rows())
        self.assertEqual([c["name"] for c in ch], ["Zed Network", "KING 5", "ESPN", "Mystery Ch"])  # nameless dropped
        z = ch[0]
        self.assertEqual(z["key"], "zed-network")
        self.assertEqual(z["url"], "https://tv.youtube.com/" + W1)   # query string kept exactly
        self.assertEqual(z["id"], "AAAAAAAAAA1")
        self.assertEqual(z["now"]["title"], "Otters at Badgers")    # the is-live_ airing, not the first one
        self.assertEqual(z["next"]["title"], "Postgame Talk")
        self.assertTrue(z["sports"])
        self.assertFalse(z["join"])
        m = ch[3]
        self.assertIsNone(m["url"])
        self.assertTrue(m["join"])
        self.assertFalse(m["sports"])                                 # " at " in a non-matchup title

    def test_keys_unique(self):
        ch = remote.build_channels([{"name": "A B", "href": W1, "airings": []}, {"name": "a-b", "href": W2, "airings": []}])
        self.assertEqual([c["key"] for c in ch], ["a-b", "a-b-2"])

    def test_resolve_href_only_watch(self):
        self.assertEqual(remote.resolve_href(W2), "https://tv.youtube.com/" + W2)
        self.assertEqual(remote.resolve_href("/" + W2), "https://tv.youtube.com/" + W2)
        for bad in ("live", "https://evil.example/watch/x", "javascript:alert(1)", "browse/xyz", None,
                    "watch/a\"b", "https://tv.youtube.com/live"):
            self.assertIsNone(remote.resolve_href(bad), bad)

    def test_sports_heuristic(self):
        for t in ("Otters at Badgers", "Duke vs. Kentucky", "LAL @ BOS", "NFL Sunday Ticket Preview", "Premier League Live"):
            self.assertTrue(remote.is_sports(t), t)
        for t in ("Murder at the Lighthouse", "Evening Newsish", "", "Cooking at home",
                  "Channel 9 News at 5 With Pat Example", "Football Fan Shop Gifts"):
            self.assertFalse(remote.is_sports(t), t)
        self.assertTrue(remote.is_sports("Week 11", "NCAA football"))

    def test_sections_order(self):
        ch = remote.build_channels(rows())
        s = remote.sections(ch, ["ESPN", "Nope", "King 5"])
        self.assertEqual(s["sports"], ["zed-network"])
        self.assertEqual(s["favorites"], ["espn", "king-5"])          # favourites in the given order, case-blind
        self.assertEqual(s["all"], ["espn", "king-5", "mystery-ch", "zed-network"])

    def test_favorites_exact_not_prefix(self):
        ch = remote.build_channels([{"name": "ESPN2", "href": W1, "airings": []}, {"name": "ESPN News", "href": W2, "airings": []}])
        self.assertEqual(remote.favorites_of(ch, ["ESPN"]), [])

    def test_adswap_mode(self):
        self.assertEqual(remote.adswap_mode({"alive": False, "covered": True}), "adswap is not running")
        self.assertEqual(remote.adswap_mode({"alive": True, "enabled": False}), "off")
        self.assertEqual(remote.adswap_mode({"alive": True, "why": "healing"}), "fixing the stream")
        self.assertEqual(remote.adswap_mode({"alive": True, "health": "error_page"}), "fixing the stream")
        self.assertEqual(remote.adswap_mode({"alive": True, "health": "ok", "covered": True}), "covering an ad")
        self.assertEqual(remote.adswap_mode({"alive": True, "health": "ok", "covered": False, "new": 1}), "watching")


# ---------- tabs and devtools safety ----------

class Tabs(unittest.TestCase):
    def test_pick_tv_tab_never_scratch(self):
        tabs = [{"id": "S", "type": "page", "url": "https://tv.youtube.com/live#adswap-scratch"},
                {"id": "J", "type": "page", "url": "https://tv.youtube.com/watch/zzz"},   # a scratch tab after join live
                {"id": "G", "type": "page", "url": "https://tv.youtube.com/live"},
                {"id": "TV", "type": "page", "url": "https://tv.youtube.com/watch/abc"}]
        self.assertEqual(remote.pick_tv_tab(tabs, exclude={"J"})["id"], "TV")
        self.assertEqual(remote.pick_tv_tab(tabs[:3], exclude={"J"})["id"], "G")
        self.assertIsNone(remote.pick_tv_tab(tabs[:2], exclude={"J"}))

    def test_tv_tab_refuses_picture_calls(self):
        tab = TvTab(fetch=lambda url: [], connect=lambda u: None)
        for m in ("Emulation.setDeviceMetricsOverride", "Emulation.setFocusEmulationEnabled", "Page.captureScreenshot",
                  "Page.bringToFront", "Target.activateTarget"):
            with self.assertRaises(PermissionError):
                tab.call(m)

    def test_tv_tab_attaches_to_tv(self):
        sent = []

        class WS:
            def send(self, m):
                sent.append(json.loads(m))

            def recv(self):
                return json.dumps({"id": sent[-1]["id"], "result": {"result": {"value": 7}}})

            def close(self):
                pass
        tabs = [{"id": "S", "type": "page", "url": "https://tv.youtube.com/live#adswap-scratch", "webSocketDebuggerUrl": "ws://s"},
                {"id": "TV", "type": "page", "url": "https://tv.youtube.com/watch/abc", "webSocketDebuggerUrl": "ws://tv"}]
        urls = []
        tab = TvTab(fetch=lambda url: tabs, connect=lambda u: urls.append(u) or WS())
        self.assertEqual(tab.eval("1"), 7)
        self.assertEqual((urls, tab.target), (["ws://tv"], "TV"))

    def test_cdp_emulation_only_on_scratch_sessions(self):
        class WS:
            def __init__(self):
                self.sent = []

            def send(self, m):
                self.sent.append(json.loads(m))

            def recv(self):
                return json.dumps({"id": self.sent[-1]["id"], "result": {}})
        cdp = Cdp(WS())
        with self.assertRaises(PermissionError):
            cdp.call("Emulation.setDeviceMetricsOverride", session="TVSESSION", width=1)
        with self.assertRaises(PermissionError):
            cdp.call("Page.captureScreenshot")
        cdp.scratch_sessions.add("S1")
        cdp.call("Emulation.setDeviceMetricsOverride", session="S1", width=1)
        self.assertEqual(cdp.ws.sent[-1]["sessionId"], "S1")

    def test_scratch_tab_closed_when_scrape_raises(self):
        cdp = FakeCdp(evals={"*": lambda js: (_ for _ in ()).throw(RuntimeError("page crashed"))})
        ids = set()
        with self.assertRaises(RuntimeError):
            remote.scrape_guide(cdp, ids, sleep=lambda s: None)
        self.assertEqual(cdp.methods()[-1], "Target.closeTarget")
        self.assertEqual(cdp.calls[-1][2], {"targetId": "SCRATCH1"})
        self.assertIn("SCRATCH1", ids)   # the tv tab picker will never take it
        create = cdp.calls[0]
        self.assertEqual(create[0], "Target.createTarget")
        self.assertTrue(create[2]["background"])
        self.assertIn("#adswap-scratch", create[2]["url"])

    def test_scratch_tab_closed_when_attach_raises(self):
        cdp = FakeCdp(raise_on=lambda m, p: m == "Target.attachToTarget")
        with self.assertRaises(RuntimeError):
            remote.scrape_guide(cdp, set(), sleep=lambda s: None)
        self.assertEqual(cdp.methods()[-1], "Target.closeTarget")

    def test_scrape_waits_for_rows_then_reads(self):
        counts = iter([0, 8, 60, 124, 124, 124, 124])
        clock = [0.0]
        cdp = FakeCdp(evals={remote.GUIDE_COUNT_JS: lambda js: next(counts), remote.GUIDE_JS: rows()})
        out = remote.scrape_guide(cdp, set(), sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertEqual(out, rows())
        emu = [c for c in cdp.calls if c[0].startswith("Emulation.")]
        self.assertEqual(len(emu), 1)
        self.assertEqual((emu[0][1], emu[0][2]["height"]), ("SESS1", 30000))   # only ever on the scratch session
        self.assertEqual(cdp.methods()[-1], "Target.closeTarget")

    def test_a_first_slow_read_fills_the_list_in_as_it_comes(self):
        counts, clock, seen = iter([0, 2, 3, 4, 4, 4, 4]), [0.0], []
        cdp = FakeCdp(evals={remote.GUIDE_COUNT_JS: lambda js: next(counts), remote.GUIDE_JS: rows()})
        remote.scrape_guide(cdp, set(), sleep=lambda s: clock.__setitem__(0, clock[0] + 6), clock=lambda: clock[0], partial=seen.append)
        self.assertEqual(len(seen), 2)                  # not at every step: reading the rows is work too
        with tempfile.TemporaryDirectory() as d:
            g = Guide(Path(d) / "guide.json", rows)
            g.partial(rows()[:1])
            self.assertEqual((len(g.listed()), g.fetched_at), (1, None))
            g.refresh()
            g.partial(rows()[:1])
            self.assertEqual(len(g.listed()), 4)        # half a new list never replaces a complete one

    def test_scrape_gives_a_slow_pi_time(self):
        clock, polls = [0.0], [0]

        def count(js):           # 20 s an answer, and nothing for the first minute
            clock[0] += 20
            polls[0] += 1
            return 0 if polls[0] < 4 else 124
        cdp = FakeCdp(evals={remote.GUIDE_COUNT_JS: count, remote.GUIDE_JS: rows()})
        out = remote.scrape_guide(cdp, set(), sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertEqual(out, rows())
        self.assertGreaterEqual(polls[0], 7)

    def test_leftover_scratch_closed(self):
        cdp = FakeCdp()
        cdp.targets = [{"targetId": "old", "type": "page", "url": "https://tv.youtube.com/live#adswap-scratch"},
                       {"targetId": "tv", "type": "page", "url": "https://tv.youtube.com/watch/abc"}]
        self.assertEqual(remote.close_leftover_scratch(cdp), 1)
        self.assertEqual([c[2] for c in cdp.calls if c[0] == "Target.closeTarget"], [{"targetId": "old"}])


class Games(unittest.TestCase):
    def test_what_reads_like_a_game(self):
        for t, sub, want in (("Otters at Badgers", "", True), ("Duke vs. UNC", "Basketball", True), ("Football Tonight", "Football", False),
                             ("Kramer vs. Kramer", "Movie, 1979", False), ("Murder at the Lighthouse", "", False), ("", "", False)):
            self.assertEqual(remote.is_game({"title": t, "sub": sub}), want, t)
        self.assertFalse(remote.is_game(None))

    def test_games_first_and_sports_channels_when_there_are_none(self):
        def ch(name, now, nxt=None):
            return {"name": name, "href": W1, "airings": [airing(now, live=True)] + ([airing(nxt, "7:30 PM")] if nxt else [])}
        s = remote.sections(remote.build_channels([ch("ESPN", "Football Tonight"), ch("KING 5", "Otters at Badgers")]), [])
        self.assertEqual((s["games"], s["sports"]), (["king-5"], ["king-5", "espn"]))
        s = remote.sections(remote.build_channels([ch("ESPN", "Talk Hour"), ch("KING 5", "Evening Newsish"), ch("FS1", "Studio", "Otters at Badgers"),
                                                   ch("Fox News", "Panel"), ch("Golf Channel", "Lessons")]), [])
        self.assertEqual((s["games"], s["soon"], s["stations"]), ([], ["fs1"], ["fs1", "espn", "golf-channel"]))


# ---------- guide refresh ----------

class GuideRefresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "guide.json"
        self.now = [1000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_refresh_at_a_time(self):
        go, inside = threading.Event(), threading.Event()

        def slow():
            inside.set()
            go.wait(5)
            return rows()
        g = Guide(self.path, slow, clock=lambda: self.now[0])
        out = []
        t = threading.Thread(target=lambda: out.append(g.refresh()))
        t.start()
        inside.wait(5)
        self.assertTrue(g.refreshing)
        self.now[0] += 120    # even with the gap passed: the first one is still running
        self.assertEqual(g.refresh(), "busy")
        go.set()
        t.join(5)
        self.assertEqual(out, ["ok"])
        self.assertFalse(g.refreshing)

    def test_not_more_than_once_a_minute(self):
        n = []
        g = Guide(self.path, lambda: n.append(1) or rows(), clock=lambda: self.now[0])
        self.assertEqual(g.refresh(), "ok")
        self.now[0] += 30
        self.assertEqual(g.refresh(), "too soon")
        self.now[0] += 31
        self.assertEqual(g.refresh(), "ok")
        self.assertEqual(len(n), 2)

    def test_kept_on_disk_and_survives_a_failure(self):
        g = Guide(self.path, rows, clock=lambda: self.now[0])
        g.refresh()
        self.now[0] += 600
        g2 = Guide(self.path, lambda: (_ for _ in ()).throw(ConnectionError("no chromium")), clock=lambda: self.now[0])
        self.assertEqual(len(g2.channels), 4)
        self.assertEqual(g2.age_s(), 600)
        self.assertTrue(g2.refresh().startswith("failed"))
        self.assertEqual(len(g2.channels), 4)          # the old guide stays
        self.assertIn("no chromium", g2.error)
        self.now[0] += 120
        self.assertFalse(g2.due())                      # after a failure: wait 5 min, not every minute
        self.now[0] += 300
        self.assertTrue(g2.due())

    def test_empty_guide_is_a_failure(self):
        g = Guide(self.path, lambda: [], clock=lambda: self.now[0])
        self.assertIn("empty", g.refresh())
        self.assertFalse(self.path.exists())


# ---------- channels past the guide's row cap ----------

class ExtraChannels(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "guide.json"
        self.extra = Path(self.tmp.name) / "channels_extra.json"
        self.now = [1000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def guide(self):
        g = Guide(self.path, rows, clock=lambda: self.now[0], extra_path=self.extra)
        g.refresh()
        return g

    def test_default_when_missing(self):
        g = self.guide()
        self.assertEqual([c["name"] for c in g.channels][:4], ["Zed Network", "KING 5", "ESPN", "Mystery Ch"])
        nbc = g.channels[-1]
        self.assertEqual((nbc["name"], nbc["id"], nbc["extra"], nbc["now"]),
                         ("NBC Sports Network", "oHFh9vgZlXY", True, None))
        self.assertEqual(nbc["url"], "https://tv.youtube.com/watch/oHFh9vgZlXY?vp=0gEEEgIwAQ%3D%3D")
        self.assertIn(nbc["key"], remote.sections(g.channels, [])["all"])
        self.assertFalse(self.extra.exists())                 # the default is not written out
        self.assertNotIn("NBC", self.path.read_text())        # guide.json keeps only the scraped rows

    def test_file_merged_after_the_guide_deduped_by_id(self):
        self.extra.write_text(json.dumps([{"name": "Dup of Zed", "id": "AAAAAAAAAA1"}, {"name": "Far Ch", "id": "FFFFFFFFFF6"},
                                          {"name": "Far Ch again", "id": "FFFFFFFFFF6"}, {"name": "KING 5", "id": "KKKKKKKKKK7"}]))
        g = self.guide()
        extra = [c for c in g.channels if c.get("extra")]
        self.assertEqual([(c["name"], c["key"]) for c in extra], [("Far Ch", "far-ch"), ("KING 5", "king-5-2")])
        self.assertEqual(g.by_url("https://tv.youtube.com/watch/FFFFFFFFFF6?vp=x")["name"], "Far Ch")

    def test_malformed_file_logged_ignored_never_overwritten(self):
        for bad in ("{not json", json.dumps({"name": "x"}), json.dumps([{"name": "x", "id": "bad id!"}])):
            self.extra.write_text(bad)
            with self.assertLogs("adswap.remote", "ERROR"):
                g = self.guide()
            self.assertEqual([c["name"] for c in g.channels if c.get("extra")], ["NBC Sports Network"])
            self.assertIsNone(g.learn("https://tv.youtube.com/watch/NNNNNNNNNN8?vp=1"))
            self.assertEqual(self.extra.read_text(), bad)

    def test_learn_unknown_live_channel(self):
        g = self.guide()
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/AAAAAAAAAA1?vp=1"))           # in the guide
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/oHFh9vgZlXY?vp=1"))           # already extra
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/NNNNNNNNNN8?vpp=rec"))        # a recording
        self.assertIsNone(g.learn("https://tv.youtube.com/live"))
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/JJJJJJJJJJ9?vp=1", "Murder at the Lighthouse"))  # join-live row
        self.assertEqual(g.learn("https://tv.youtube.com/watch/NNNNNNNNNN8?vp=1", "Some Show"), "channel NNNNNNNNNN8")
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/NNNNNNNNNN8?vp=2"))           # once
        self.assertEqual(json.loads(self.extra.read_text()),
                         [{"name": "NBC Sports Network", "id": "oHFh9vgZlXY"}, {"name": "channel NNNNNNNNNN8", "id": "NNNNNNNNNN8"}])
        self.assertEqual(g.by_url("https://tv.youtube.com/watch/NNNNNNNNNN8")["name"], "channel NNNNNNNNNN8")
        self.assertEqual(len(Guide(self.path, rows, extra_path=self.extra).channels), 6)   # survives a restart

    def test_extras_alone_are_not_a_guide(self):
        def slow():
            raise TimeoutError("Connection timed out")
        g = Guide(self.path, slow, clock=lambda: self.now[0], extra_path=self.extra)
        with self.assertLogs("adswap.remote", "ERROR"):
            g.refresh()
        self.assertEqual((len(g.channels), g.listed()), (1, []))     # the page says why instead of one odd channel
        g = self.guide()
        self.assertEqual(g.listed(), g.channels)

    def test_no_learning_without_a_guide(self):
        g = Guide(self.path, rows, clock=lambda: self.now[0], extra_path=self.extra)
        self.assertIsNone(g.learn("https://tv.youtube.com/watch/NNNNNNNNNN8?vp=1"))
        self.assertFalse(self.extra.exists())



class ExtraTune(Base):
    def setUp(self):
        super().setUp()
        self.r.guide.scraped = remote.build_channels(rows())
        self.r.guide._merge()

    def test_tune_an_extra_channel(self):
        self.r.act("tune", {"channel": self.key("NBC Sports Network")})
        self.assertEqual([c[0][1] for c in self.tv.calls if c[0][0] == "navigate"],
                         ["https://tv.youtube.com/watch/oHFh9vgZlXY?vp=0gEEEgIwAQ%3D%3D"])

    def test_state_poll_learns(self):
        self.tv.url = "https://tv.youtube.com/watch/NNNNNNNNNN8?vp=0gEEEgIwAQ%3D%3D"
        self.assertEqual(self.r.state()["tv"]["channel"], "channel NNNNNNNNNN8")
        self.assertIn("NNNNNNNNNN8", (self.d / "channels_extra.json").read_text())


# ---------- actions ----------

class Actions(Base):
    def test_allowlist(self):
        for bad in ("eval", "navigate", "do_play", "__init__", "", "Page.reload"):
            with self.assertRaises(KeyError):
                self.r.act(bad)
        with self.assertRaises(KeyError):
            self.r.click("settings")
        for prefix in remote.BUTTONS.values():
            for word in ("library", "record", "dvr", "setting", "account", "buy", "purchase"):
                self.assertNotIn(word, prefix.lower())

    def test_the_guide_waits_for_the_sign_in_then_loads_at_once(self):
        urls = ["https://tv.youtube.com/welcome/", "https://accounts.google.com/v3/signin/identifier", "https://tv.youtube.com/live"]
        tries, waits = [], []

        class Stop:
            def is_set(self):
                return not urls

            def wait(self, s):
                waits.append(s)
                urls.pop(0)
        with mock.patch.object(self.r, "now_playing", lambda *a, **k: ({"url": urls[0]}, None)), \
                mock.patch.object(self.r.guide, "due", lambda *a: True), \
                mock.patch.object(self.r.guide, "refresh", lambda: tries.append(urls[0])):
            self.r.guide_loop(Stop())
        self.assertEqual(tries, ["https://tv.youtube.com/live"])
        self.assertLessEqual(max(waits[:2]), 5)

    def evening(self, phone=lambda t: False, hours=3.5, first=True, poll_s=1.0, playing=lambda t: True):
        """guide_loop over a simulated evening on youtube tv; phone(t) says if a page is open. returns when the guide was read (s)."""
        t, reads = [0.0], []
        self.r.clock = self.r.mono = self.r.guide.clock = lambda: t[0]
        self.r.guide.scrape = lambda: reads.append(t[0]) or rows()
        self.r.guide.fetched_at = None if first else 0.0
        self.r.guide.tried_at = None

        class Stop:
            def is_set(_):
                return t[0] >= hours * 3600

            def wait(_, s):
                end = t[0] + s
                while t[0] < end:
                    t[0] += poll_s
                    if phone(t[0]):
                        self.r.phone_seen()
        with mock.patch.object(self.r, "guide_ready", lambda: True), \
                mock.patch.object(self.r, "playing", lambda: playing(t[0])):
            self.r.guide_loop(Stop())
        return reads

    def test_no_phone_no_guide_page_next_to_the_game(self):
        self.assertEqual(self.evening(), [0.0])                 # the first one, so the channels are there; then none
        self.assertEqual(self.evening(first=False), [])         # guide.json has a list from before

    def test_a_phone_that_opens_gets_a_fresh_guide_soon(self):
        reads = self.evening(lambda t: 7200 <= t < 7500)
        self.assertEqual(len(reads), 2)
        self.assertLessEqual(reads[1] - 7200, 30)

    def test_with_nothing_playing_the_guide_stays_fresh_without_a_phone(self):
        reads = self.evening(playing=lambda t: t >= 3600)
        self.assertIn(len(reads), (6, 7))
        self.assertLess(reads[-1], 3600)

    def test_playing_is_a_video_that_runs(self):
        for n, want in (({"has_video": True, "paused": False}, True), ({"has_video": True, "paused": True}, False),
                        ({"has_video": False}, False), (None, False)):
            with mock.patch.object(self.r, "now_playing", lambda *a, **k: (n, None)):
                self.assertEqual(self.r.playing(), want, n)

    def test_a_12_hour_old_list_shows_channels_but_not_yesterdays_games(self):
        g, now = self.r.guide, self.r.clock()
        g.fetched_at = now - 60
        fresh = self.r.guide_view()
        self.assertTrue(fresh["sections"]["sports"])
        control.write_json(g.path, {"fetched_at": now - 12 * 3600, "channels": remote.build_channels(rows())})
        g._load()
        old = self.r.guide_view()
        self.assertLessEqual({c["key"] for c in fresh["channels"]}, {c["key"] for c in old["channels"]})
        self.assertTrue(all(c["now"] is None and c["next"] is None for c in old["channels"]))
        self.assertEqual([old["sections"][k] for k in ("sports", "games", "soon")], [[], [], []])
        self.assertTrue(old["sections"]["favorites"] or old["sections"]["all"])
        self.assertTrue(any(c["now"] for c in g.channels))            # the saved list itself is untouched

    def test_a_phone_that_stays_open_keeps_the_guide_fresh(self):
        gaps = (lambda r: [b - a for a, b in zip(r, r[1:])])(self.evening(lambda t: True))
        self.assertGreater(len(gaps), 18)
        self.assertLessEqual(max(gaps), 630)

    def test_the_guide_waits_for_chromium_and_a_failed_first_try_does_not_cost_minutes(self):
        self.tv.down = True
        self.assertFalse(self.r.guide_ready())
        g = self.r.guide
        g.fetched_at, g.error, g.tried_at = None, "refused", self.r.clock()
        g.not_yet()
        self.assertTrue(g.due())
        g.error, g.tried_at = "x", g.clock() - 61
        self.assertTrue(g.due())                            # nothing to show yet: not 5 minutes

    def test_the_password_is_asked_for_but_never_sent(self):
        with mock.patch.object(remote, "CARD_DIR", self.d / "nope"), self.assertRaises(remote.ActionError):
            self.r.act("show_password")
        self.assertFalse((self.d / "show-password").exists())
        with mock.patch.object(remote, "CARD_DIR", self.d):
            self.assertEqual(self.r.act("show_password"), "look at your tv")
        self.assertEqual((self.d / "show-password").read_bytes(), b"")

    def test_user_paused_written_before_the_pause(self):
        self.r.act("pause")
        first = next(c for c in self.tv.calls if c[0] == ("click", "Pause"))
        self.assertTrue(first[1])          # control.json already said user_paused when the click went out
        self.assertTrue(self.tv.paused)
        self.r.act("play")
        self.assertFalse(control.read_control(self.d)["user_paused"])
        self.assertFalse(self.tv.paused)

    def test_playpause_toggles_from_fresh_state(self):
        self.assertEqual(self.r.act("playpause"), "paused")
        self.assertEqual(self.r.act("playpause"), "playing")

    def test_pause_falls_back_to_the_video(self):
        self.tv.buttons = set()
        self.r.act("pause")
        self.assertIn(("video", "v.pause()"), [c[0] for c in self.tv.calls])
        self.assertTrue(self.tv.paused)

    def test_failed_pause_does_not_leave_user_paused(self):
        self.tv.has_video = False
        with self.assertRaises(ActionError):
            self.r.act("pause")
        self.assertFalse(control.read_control(self.d)["user_paused"])

    def test_back_and_forward_move_the_video(self):
        self.r.act("back")
        self.r.act("forward")
        bodies = [c[0][1] for c in self.tv.calls if c[0][0] == "video"]
        self.assertIn("v.currentTime = Math.max(0, v.currentTime - 15)", bodies)
        self.assertIn("v.currentTime = v.currentTime + 15", bodies)
        self.assertFalse(any(c[0] == ("click", "Back 15 seconds") for c in self.tv.calls))

    def test_live_by_button_else_big_seek(self):
        control.write_control(self.d, user_paused=True)
        self.r.act("live")
        self.assertIn(("click", "Forward to live"), [c[0] for c in self.tv.calls])
        self.assertFalse(control.read_control(self.d)["user_paused"])
        self.tv.buttons.discard("Forward to live")
        self.r.act("live")
        self.assertTrue(any(c[0][0] == "video" and "86400" in c[0][1] for c in self.tv.calls))

    def test_captions(self):
        self.r.act("captions")
        self.assertEqual(self.tv.cc, "true")
        self.tv.buttons.discard("Subtitles")
        with self.assertRaises(ActionError):
            self.r.act("captions")

    def test_reload_and_nudge(self):
        control.write_control(self.d, user_paused=True)
        self.tv.paused = True
        self.r.act("reload")
        self.assertIn(("call", "Page.reload"), [c[0] for c in self.tv.calls])
        self.assertEqual(self.sleeps, [5.0])
        self.assertFalse(self.tv.paused)     # reload clears user_paused, so the nudge pressed play

    def test_tv_down_is_a_short_message(self):
        self.tv.down = True
        with self.assertRaises(ActionError) as e:
            self.r.act("back")
        self.assertIn("can't reach the tv tab", str(e.exception))
        self.assertIsNone(self.r.state()["tv"])
        self.assertIn("can't reach", self.r.state()["tv_error"])

    def test_adswap_switch_and_overrides(self):
        self.r.act("adswap_off")
        self.assertFalse(control.read_control(self.d)["enabled"])
        self.r.act("adswap_on")
        self.assertTrue(control.read_control(self.d)["enabled"])
        self.r.act("is_ad")
        self.assertEqual(control.read_control(self.d)["override"]["show"], "cover")
        self.r.act("cancel_override")
        self.assertIsNone(control.read_control(self.d)["override"])

    def test_marks_carry_the_label_fields(self):
        control.write_status(self.d, url="https://tv.youtube.com/watch/AAAAAAAAAA1?vp=x", video_t=512.5, state="BREAK",
                             p_ad=0.91, covered=True, health="ok")
        self.r.act("not_ad")
        c = control.read_control(self.d)
        self.assertEqual(c["override"]["show"], "tv")
        self.assertAlmostEqual(c["override"]["until"] - control.read_json(self.d / "control.json")["ts"], 120, places=3)
        m = json.loads((self.d / "marks.jsonl").read_text().splitlines()[-1])
        self.assertEqual((m["kind"], m["url"], m["video_t"], m["state"], m["p_ad"], m["channel"]),
                         ("not_ad", "https://tv.youtube.com/watch/AAAAAAAAAA1?vp=x", 512.5, "BREAK", 0.91, "Zed Network"))
        self.r.act("is_ad")
        m = json.loads((self.d / "marks.jsonl").read_text().splitlines()[-1])
        self.assertEqual(m["kind"], "ad")

    def test_mark_without_live_uses_the_tab(self):
        self.r.act("is_ad")
        m = json.loads((self.d / "marks.jsonl").read_text().splitlines()[-1])
        self.assertEqual((m["alive"], m["video_t"], m["url"]), (False, 100.0, self.tv.url))

    def test_state(self):
        s = self.r.state()
        self.assertEqual(s["tv"]["channel"], "Zed Network")       # matched by watch id against the guide
        self.assertEqual(s["tv"]["title"], "Otters at Badgers")
        self.assertEqual(s["adswap"]["mode"], "adswap is not running")
        control.write_status(self.d, health="ok", covered=True, enabled=True, why="detector")
        self.assertEqual(self.r.state()["adswap"]["mode"], "covering an ad")


class Train(Base):
    def test_train_switch_and_state(self):
        self.r.act("train_on")
        self.assertTrue(control.read_control(self.d)["train"])
        a = self.r.state()["adswap"]
        self.assertEqual((a["train"], a["peek"], a["labels"]), (True, False, 0))
        self.r.act("train_off")
        self.assertFalse(control.read_control(self.d)["train"])

    def test_confirm_saves_a_label_without_an_override(self):
        self.r.act("confirm", {"kind": "ad"})
        m = json.loads((self.d / "marks.jsonl").read_text().splitlines()[-1])
        self.assertEqual((m["kind"], m["src"]), ("ad", "remote-confirm"))
        self.assertIsNone(control.read_control(self.d)["override"])
        self.assertEqual(self.r.state()["adswap"]["labels"], 1)
        with self.assertRaises(remote.ActionError):
            self.r.act("confirm", {"kind": "maybe"})

    def test_peek_fresh_stale_missing(self):
        self.assertIsNone(self.r.peek_jpeg())          # --peek off
        self.r.peek = str(self.d / "peek.jpg")
        self.assertIsNone(self.r.peek_jpeg())          # missing
        Path(self.r.peek).write_bytes(b"\xff\xd8jpg")
        self.assertEqual(self.r.peek_jpeg(), b"\xff\xd8jpg")
        self.r.clock = lambda: time.time() + 60        # stale
        self.assertIsNone(self.r.peek_jpeg())


class TrainInsight(Base):
    def test_insight_history_and_today(self):
        ins = remote.Insight(keep_s=10)
        t0 = time.time()
        for i, cov in enumerate([False, True, True, True, False, True]):
            ins.add({"alive": True, "ts": t0 + i, "p_ad": 0.5, "p_frame": [0.1, 0.1, 0.8], "covered": cov})
        ins.add({"alive": True, "ts": t0 + 5, "covered": True})       # not newer: ignored
        ins.add({"alive": False, "ts": t0 + 9, "covered": True})      # live.py down: ignored
        v = ins.view()
        self.assertEqual((v["breaks_today"], v["covered_min_today"], len(v["hist"])), (2, round(3 / 60, 1), 6))
        self.assertEqual(v["hist"][0][2], 0.8)
        ins.add({"alive": True, "ts": t0 + 30, "covered": False})     # older than keep_s fall off
        self.assertEqual(len(ins.view()["hist"]), 1)

    def test_undo_and_today_stats(self):
        self.r.act("confirm", {"kind": "ad"})
        self.r.act("not_ad")
        st = self.r.label_stats()
        self.assertEqual((st["checked_today"], st["right_today"], st["fixed_today"], st["can_undo"]), (2, 1, 1, True))
        self.r.act("undo_label")                       # the correction: its override goes too
        self.assertIsNone(control.read_control(self.d)["override"])
        self.assertEqual((self.r.label_count(), self.r.label_stats()["fixed_today"]), (1, 0))
        self.r.act("undo_label")
        self.assertEqual(self.r.label_count(), 0)
        with self.assertRaises(remote.ActionError):
            self.r.act("undo_label")

    def test_state_carries_the_insight(self):
        control.write_status(self.d, p_ad=0.7, p_frame=[0.2, 0.1, 0.7], enter=0.6, leave=0.3, covered=True)
        self.r.sample()
        a = self.r.state()["adswap"]
        self.assertEqual((a["p_frame"], a["enter"], a["leave"]), ([0.2, 0.1, 0.7], 0.6, 0.3))
        self.assertEqual(len(a["insight"]["hist"]), 1)


class Tune(Base):
    def test_tune_uses_the_cached_url_only(self):
        control.write_control(self.d, user_paused=True)
        self.tv.paused = True
        self.r.act("tune", {"channel": self.key("KING 5"), "url": "https://evil.example/"})
        nav = [c for c in self.tv.calls if c[0][0] == "navigate"]
        self.assertEqual([n[0][1] for n in nav], ["https://tv.youtube.com/" + W2])
        self.assertFalse(nav[0][1])     # user_paused cleared before the navigation
        self.assertEqual(self.sleeps, [5.0])
        self.assertFalse(self.tv.paused)     # nudged once: paused and not paused by the person

    def test_nudge_leaves_a_user_pause_alone(self):
        def pause_meanwhile(s):
            self.sleep(s)
            control.write_control(self.d, user_paused=True)
        self.r.sleep = pause_meanwhile
        self.tv.paused = True
        self.r.act("tune", {"channel": self.key("ESPN")})
        self.assertTrue(self.tv.paused)

    def test_unknown_or_bad_channel(self):
        for body in ({"channel": "nope"}, {"channel": None}, {"channel": ["x"]}, {}):
            with self.assertRaises(ActionError):
                self.r.act("tune", body)
        self.r.guide.channels[0]["url"] = "javascript:alert(1)"    # a broken cache never reaches the tab
        with self.assertRaises(ActionError):
            self.r.act("tune", {"channel": "zed-network"})
        self.assertFalse([c for c in self.tv.calls if c[0][0] == "navigate"])

    def test_join_live_fallback(self):
        target = "https://tv.youtube.com/watch/MMMMMMMMMM4?vp=jl"
        self.cdp.evals = {"*": lambda js: {"x": 300, "y": 900} if "scrollIntoView" in js
                          else True if "Join live" in js else target if "muted = true" in js else None}
        msg = self.r.act("tune", {"channel": self.key("Mystery Ch")})
        self.assertIn("Mystery Ch", msg)
        m = self.cdp.methods()
        self.assertEqual(m[0], "Target.createTarget")
        clicks = [c[2]["type"] for c in self.cdp.calls if c[0] == "Input.dispatchMouseEvent"]
        self.assertEqual(clicks, ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertTrue(all(c[1] == "SESS1" for c in self.cdp.calls if c[0] == "Input.dispatchMouseEvent"))
        self.assertEqual(m[-1], "Target.closeTarget")
        self.assertTrue(self.cdp.closed)
        self.assertEqual([c[0][1] for c in self.tv.calls if c[0][0] == "navigate"], [target])
        self.assertEqual(self.r.state()["note"], "switching to Mystery Ch")

    def test_join_live_failure_says_so(self):
        self.cdp.evals = {"*": lambda js: {"x": 300, "y": 900} if "scrollIntoView" in js else False}
        self.r.act("tune", {"channel": self.key("Mystery Ch")})
        self.assertEqual(self.r.state()["note"], "can't open Mystery Ch from here")
        self.assertEqual(self.cdp.methods()[-1], "Target.closeTarget")
        self.assertFalse([c for c in self.tv.calls if c[0][0] == "navigate"])

    def test_join_live_lands_somewhere_odd(self):
        self.cdp.evals = {"*": lambda js: {"x": 1, "y": 1} if "scrollIntoView" in js else True if "Join live" in js
                          else "https://evil.example/watch/x" if "muted = true" in js else None}
        self.r.act("tune", {"channel": self.key("Mystery Ch")})
        self.assertEqual(self.r.state()["note"], "can't open Mystery Ch from here")
        self.assertFalse([c for c in self.tv.calls if c[0][0] == "navigate"])

    def test_no_link_no_join(self):
        self.r.guide.channels[3]["join"] = False
        with self.assertRaises(ActionError) as e:
            self.r.act("tune", {"channel": "mystery-ch"})
        self.assertEqual(str(e.exception), "can't open Mystery Ch from here")


# ---------- http ----------

class Checks(unittest.TestCase):
    def test_client(self):
        for ok in ("127.0.0.1", "192.168.1.20", "10.0.0.5", "172.16.3.4", "::1", "fe80::1%en0", "::ffff:192.168.1.9"):
            self.assertTrue(remote.client_ok(ok), ok)
        for bad in ("8.8.8.8", "1.2.3.4", "2001:4860::1", "::ffff:8.8.8.8", "nonsense", ""):
            self.assertFalse(remote.client_ok(bad), bad)

    def test_host(self):
        for ok in ("adswap5.local:8080", "adswap5.local", "192.168.1.20:8080", "localhost:8080", "[::1]:8080", "127.0.0.1"):
            self.assertTrue(remote.host_ok(ok), ok)
        for bad in ("", None, "evil.example:8080", "evil.example", "adswap5.local.evil.example", "rebind.attacker.com:8080",
                    "a b.local"):
            self.assertFalse(remote.host_ok(bad), bad)

    def test_icon_is_a_png(self):
        p = remote.png_icon(32)
        self.assertTrue(p.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_page_is_self_contained(self):
        html = remote.PAGE.read_text()
        self.assertNotRegex(html, r"(src|href)=\"(https?:)?//")    # no cdn, no external requests
        self.assertNotIn("innerHTML", html)                         # guide text only ever goes in as text
        self.assertIn("X-Adswap", html)

    def test_page_can_ask_for_every_action_a_person_needs(self):
        html = remote.PAGE.read_text()
        for a in ("play", "pause", "back", "forward", "live", "captions", "reload", "adswap_on", "adswap_off", "not_ad",
                  "is_ad", "tune", "refresh_guide", "train_on", "train_off", "confirm", "undo_label", "review", "show_password"):
            self.assertIn(a, remote.Remote.ACTIONS)
            self.assertIn(f'"{a}"', html)
        for m in ("auto", "sports", "show"):
            self.assertIn("mode_" + m, remote.Remote.ACTIONS)
            self.assertIn(f'data-mode="{m}"', html)

    def test_page_words_are_for_people(self):
        body = remote.PAGE.read_text().split("<body")[1].split("<script>")[0]
        words = re.sub(r"<[^>]*>", " ", body).lower()
        for w in ("adswap", "detector", "survivor by title", "exception"):
            self.assertNotIn(w, words)

    def test_only_a_skipper_cards_own_name_goes_in_the_page(self):
        page = remote.PAGE.read_bytes()
        self.assertIn(b'const BOX = "skipper-ab12"', remote.named(page, "skipper-ab12"))
        for other in ("raspberrypi", 'skipper-ab12"</script>', "skipper-kitchen"):    # not unique, or not ours
            self.assertIn(b'const BOX = "";', remote.named(page, other))


class Http(Base):
    def setUp(self):
        super().setUp()
        self.token = None
        self.start()

    def start(self, token=None):
        self.srv = remote.serve(self.r, "127.0.0.1", 0, token)
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def tearDown(self):
        self.stop()
        super().tearDown()

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"X-Adswap": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        h = {k: v for k, v in h.items() if v is not None}
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host or f"localhost:{self.port}")
        data = json.dumps(body).encode() if body is not None else b""
        for k, v in h.items():
            c.putheader(k, v)
        if method == "POST":
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data if method == "POST" else None)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw

    def test_page_and_icon(self):
        st, body = self.req("GET", "/", headers={"X-Adswap": None})
        self.assertEqual(st, 200)
        self.assertIn(b"<title>TV remote</title>", body)
        self.assertEqual(self.req("GET", "/apple-touch-icon.png")[0], 200)
        self.assertEqual(self.req("GET", "/manifest.webmanifest")[1]["display"], "standalone")

    def test_peek_endpoint_is_gated(self):
        self.assertEqual(self.req("GET", "/api/peek.jpg")[0], 404)
        self.r.peek = str(self.d / "peek.jpg")
        Path(self.r.peek).write_bytes(b"\xff\xd8jpg")
        self.assertEqual(self.req("GET", "/api/peek.jpg"), (200, b"\xff\xd8jpg"))
        self.assertEqual(self.req("GET", "/api/peek.jpg", headers={"X-Adswap": None})[0], 403)

    def test_cover_picture_is_the_tvs_own(self):
        self.r.assets = self.d
        self.assertEqual(self.req("GET", "/api/cover.jpg")[0], 404)
        (self.d / "default-cover.jpg").write_bytes(b"\xff\xd8lake")
        self.assertEqual(self.req("GET", "/api/cover.jpg"), (200, b"\xff\xd8lake"))
        (self.d / "nature.jpg").write_bytes(b"\xff\xd8dog")            # their own picture wins
        self.assertEqual(self.req("GET", "/api/cover.jpg"), (200, b"\xff\xd8dog"))
        self.assertEqual(self.req("GET", "/api/cover.jpg", headers={"X-Adswap": None})[0], 403)

    def test_only_a_page_that_is_open_counts_as_a_phone(self):
        for path, seen in (("/", False), ("/api/peek.jpg", False), ("/api/state", True), ("/api/guide", True)):
            self.r.phone_at = None
            self.req("GET", path)
            self.assertEqual(self.r.phone_open(), seen, path)
        self.r.phone_at = None
        self.req("GET", "/api/state", headers={"X-Adswap": None})      # refused: not our page
        self.assertFalse(self.r.phone_open())

    def test_state_and_guide(self):
        st, s = self.req("GET", "/api/state")
        self.assertEqual((st, s["ok"], s["tv"]["channel"]), (200, True, "Zed Network"))
        st, g = self.req("GET", "/api/guide")
        self.assertEqual(g["sections"]["sports"], ["zed-network"])
        self.assertEqual(len(g["channels"]), 4)

    def test_actions_end_to_end(self):
        st, r = self.req("POST", "/api/action", {"action": "pause"})
        self.assertEqual((st, r["ok"]), (200, True))
        self.assertTrue(control.read_control(self.d)["user_paused"])
        st, r = self.req("POST", "/api/action", {"action": "tune", "channel": "king-5"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.tv.url.endswith(W2))
        st, r = self.req("POST", "/api/action", {"action": "tune", "channel": "nope"})
        self.assertEqual((st, r["ok"], r["error"]), (200, False, "unknown channel (refresh the guide)"))
        st, r = self.req("POST", "/api/action", {"action": "Runtime.evaluate", "expression": "alert(1)"})
        self.assertEqual((st, r["error"]), (400, "unknown action"))

    def test_refused_without_header(self):
        st, r = self.req("POST", "/api/action", {"action": "pause"}, headers={"X-Adswap": None})
        self.assertEqual(st, 403)
        self.assertFalse(self.tv.paused)
        self.assertEqual(self.req("GET", "/api/state", headers={"X-Adswap": None})[0], 403)

    def test_refused_bad_host(self):
        st, _ = self.req("POST", "/api/action", {"action": "pause"}, host="evil.example:8080")
        self.assertEqual(st, 403)
        self.assertEqual(self.req("GET", "/", host="rebind.attacker.com")[0], 403)
        self.assertFalse(self.tv.paused)

    def test_refused_client(self):
        with mock.patch.object(remote, "client_ok", return_value=False):
            self.assertEqual(self.req("GET", "/")[0], 403)
            self.assertEqual(self.req("POST", "/api/action", {"action": "pause"})[0], 403)
        self.assertFalse(self.tv.paused)

    def test_only_json_posts(self):
        self.assertEqual(self.req("POST", "/api/action", {"action": "pause"}, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.req("POST", "/api/action", ["pause"])[0], 400)
        self.assertEqual(self.req("GET", "/api/action")[0], 404)
        self.assertEqual(self.req("OPTIONS", "/api/action")[0], 405)
        self.assertFalse(self.tv.paused)

    def test_token(self):
        self.stop()
        self.start(token="s3cret")
        self.assertEqual(self.req("GET", "/")[0], 200)     # the page itself; the api needs the token
        self.assertEqual(self.req("GET", "/api/state")[0], 401)
        self.assertEqual(self.req("POST", "/api/action", {"action": "pause"}, headers={"X-Adswap-Token": "nope"})[0], 401)
        self.assertFalse(self.tv.paused)
        st, r = self.req("POST", "/api/action", {"action": "pause"}, headers={"X-Adswap-Token": "s3cret"})
        self.assertEqual((st, r["ok"]), (200, True))

    def test_no_cors_headers(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/api/state", headers={"X-Adswap": "1", "Origin": "http://evil.example"})
        r = c.getresponse()
        r.read()
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
        c.close()


class Unit(unittest.TestCase):
    def test_unit_file(self):
        import configparser
        p = Path(__file__).resolve().parents[1] / "systemd" / "adswap-remote.service"
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read(p)
        self.assertEqual(cp["Service"]["Restart"], "always")
        self.assertIn("adswap-chromium.service", cp["Unit"]["After"])
        self.assertIn("-m adswap.remote --port 8080", cp["Service"]["ExecStart"])
        self.assertIn("adswap-remote.service", (p.parent / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
