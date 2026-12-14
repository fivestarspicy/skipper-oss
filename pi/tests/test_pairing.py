"""phone pairing (adswap/pairing.py) and the remote's pairing gate, over a real http server on port 0."""
import json
import tempfile
import unittest
from pathlib import Path

from adswap import control, pairing, remote
from tests.test_remote import Http

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
PIXEL = "Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP2A) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36"


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "phones.json"
        self.now = [1000.0]
        self.p = pairing.Pairing(self.path, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_code_is_single_use_and_rotates(self):
        code = self.p.current()["code"]
        c1 = self.p.redeem(code=code, user_agent=IPHONE)
        self.assertIsNotNone(c1)
        self.assertIsNone(self.p.redeem(code=code))                 # used
        self.assertNotEqual(self.p.current()["code"], code)        # the tv already shows a fresh one
        self.assertIsNotNone(self.p.check(c1))
        self.assertEqual(self.p.name_of(self.p.check(c1)), "iPhone")

    def test_code_expires(self):
        code = self.p.current()["code"]
        self.now[0] += pairing.CODE_TTL_S + 1
        self.assertIsNone(self.p.redeem(code=code))
        self.assertNotEqual(self.p.current()["code"], code)

    def test_word_works_case_insensitive(self):
        word = self.p.current()["word"]
        self.assertIsNone(self.p.redeem(word="ZZZZ"))
        self.assertIsNotNone(self.p.redeem(word=" " + word.lower() + " ", user_agent=PIXEL))
        self.assertEqual([x["name"] for x in self.p.listing()], ["Pixel 8"])

    def test_cookie_checks(self):
        c = self.p.redeem(code=self.p.current()["code"])
        pid = c.split(".")[0]
        for bad in (None, "", "nodot", pid + ".wrong", "x." + c.split(".")[1]):
            self.assertIsNone(self.p.check(bad), bad)
        self.assertNotIn(c.split(".")[1], self.path.read_text())   # only the hash is stored
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_survives_restart_and_expires_after_30_days(self):
        c = self.p.redeem(code=self.p.current()["code"])
        again = pairing.Pairing(self.path, clock=lambda: self.now[0])
        self.assertIsNotNone(again.check(c))
        self.now[0] += pairing.EXPIRE_S + 10
        self.assertIsNone(again.check(c))
        self.assertEqual(again.count(), 0)

    def test_forget_all_and_rename(self):
        c = self.p.redeem(code=self.p.current()["code"])
        pid = self.p.check(c)
        self.assertTrue(self.p.rename(pid, "  Sam's   phone "))
        self.assertEqual(self.p.name_of(pid), "Sam's phone")
        self.assertFalse(self.p.rename(pid, "   "))
        self.assertEqual(self.p.forget_all(), 1)
        self.assertIsNone(self.p.check(c))

    def test_handoff_moves_the_phone(self):
        c = self.p.redeem(code=self.p.current()["code"], user_agent=IPHONE)
        pid = self.p.check(c)
        h = self.p.handoff(pid)
        c2 = self.p.redeem(code=h)
        self.assertIsNotNone(self.p.check(c2))
        self.assertIsNone(self.p.check(c))           # the old address's cookie is gone
        self.assertIsNone(self.p.redeem(code=h))     # one use
        self.assertEqual(self.p.count(), 1)

    def test_names(self):
        self.assertEqual(pairing.phone_name(IPHONE), "iPhone")
        self.assertEqual(pairing.phone_name(PIXEL), "Pixel 8")
        self.assertEqual(pairing.phone_name("Mozilla/5.0 (Linux; Android 10; K) Chrome"), "Android phone")
        self.assertEqual(pairing.phone_name(""), "Phone")


class PairedHttp(Http):
    """the gate as a phone on the home wifi sees it (the test client is not trusted as the box itself)."""

    def start(self, token=None):
        self.p = pairing.Pairing(self.d / "phones.json")
        self.r.pairing = self.p
        self.srv = remote.serve(self.r, "127.0.0.1", 0, token, pairing=self.p, trust_loopback=False)
        self.port = self.srv.server_address[1]
        import threading
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def raw(self, path, headers=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path, headers={"Host": f"localhost:{self.port}", **(headers or {})})
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def pair(self, ua=IPHONE):
        r = self.raw("/p/" + self.p.current()["code"], {"User-Agent": ua})
        self.assertEqual((r.status, r.getheader("Location")), (302, "/?pair=ok"))
        ck = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", ck)
        return ck.split(";")[0]

    # the base class's tests run unpaired here: the ones that need a phone are re-run below with a cookie
    def req(self, method, path, body=None, headers=None, host=None):
        h = dict(headers or {})
        if getattr(self, "cookie", None) and "Cookie" not in h:
            h["Cookie"] = self.cookie
        return super().req(method, path, body, h, host)

    def setUp(self):
        super().setUp()
        self.cookie = self.pair()

    def test_unpaired_is_refused_but_can_ask_for_the_code(self):
        self.cookie = None
        st, r = self.req("GET", "/api/state")
        self.assertEqual((st, r.get("pair")), (401, True))
        self.assertEqual(self.req("POST", "/api/action", {"action": "pause"})[0], 401)
        st, r = self.req("GET", "/api/pair/status")
        self.assertEqual((st, r["paired"]), (200, False))
        self.assertFalse(self.p.showing())
        self.assertTrue(self.req("POST", "/api/pair/show", {})[1]["ok"])
        self.assertTrue(self.p.showing())
        self.assertIn(self.req("GET", "/api/pair/code")[0], (401, 403))   # only the box reads its own code
        self.assertIn(self.req("GET", "/api/tvui")[0], (401, 403))
        self.assertEqual(self.req("GET", "/", headers={"X-Adswap": None})[0], 200)   # the page itself loads

    def test_bad_code_redirects(self):
        r = self.raw("/p/WRONGONE")
        self.assertEqual(r.getheader("Location"), "/?pair=expired")
        self.assertIsNone(r.getheader("Set-Cookie"))

    def test_word_pairing(self):
        self.cookie = None
        st, r = self.req("POST", "/api/pair/word", {"word": "nope"})
        self.assertFalse(r["ok"])
        st, r = self.req("POST", "/api/pair/word", {"word": self.p.current()["word"]})
        self.assertTrue(r["ok"])

    def test_paired_phone_works_and_is_named_on_the_tv(self):
        st, s = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertIn("button", s)
        second = self.pair(ua=IPHONE.replace("iPhone;", "iPhone;"))
        self.p.rename(self.p.check(second.split("=", 1)[1]), "Sam's iPhone")
        st, r = self.req("POST", "/api/action", {"action": "tune", "channel": "king-5"}, headers={"Cookie": second})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.r.toast[0], "KING 5, from Sam's iPhone")

    def test_phones_list_rename_and_forget_all(self):
        st, r = self.req("GET", "/api/phones")
        self.assertEqual([p["me"] for p in r["phones"]], [True])
        self.assertTrue(self.req("POST", "/api/phones", {"rename": "Couch"})[1]["ok"])
        self.assertEqual(self.req("GET", "/api/phones")[1]["phones"][0]["name"], "Couch")
        self.assertTrue(self.req("POST", "/api/phones", {"forget_all": True})[1]["ok"])
        self.assertEqual(self.req("GET", "/api/state")[0], 401)

    def test_token(self):   # with pairing: a paired phone OR the token (agents, maintainers)
        self.stop()
        self.start(token="s3cret")
        self.cookie = None
        self.assertEqual(self.req("GET", "/api/state")[0], 401)
        self.assertEqual(self.req("GET", "/api/state", headers={"X-Adswap-Token": "s3cret"})[0], 200)


class OneButton(unittest.TestCase):
    """the contextual button follows the tv."""

    def setUp(self):
        from tests.test_remote import FakeTv, FakeCdp, rows, no_spawn
        self.tmp = tempfile.TemporaryDirectory()
        self.d = control.state_dir(Path(self.tmp.name) / "s")
        self.now = [5000.0]
        self.tv = FakeTv(self.d)
        self.r = remote.Remote(self.d, self.tv, lambda: FakeCdp(), clock=lambda: self.now[0], spawn=no_spawn,
                               cache_s=0, sleep=lambda s: None)
        self.r.guide.channels = remote.build_channels(rows())

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, covered, alive=True):
        control.write_json(self.d / "status.json", {"ts": self.now[0] if alive else 1, "covered": covered})
        self.r.sample()

    def label(self):
        return self.r.state()["button"]["action"]

    def test_flow(self):
        self.status(False)
        self.assertEqual(self.label(), "is_ad")
        self.status(True)
        self.now[0] += 40
        self.status(True)
        b = self.r.state()["button"]
        self.assertEqual((b["action"], b["hint"]), ("show_me", "uncovers and rewinds 43 s"))
        self.r.act("show_me")
        self.assertIn("v.currentTime - 43.0", str(self.tv.calls[-1]))
        self.assertEqual(control.read_control(self.d, now=self.now[0])["override"]["show"], "tv")
        self.status(False)
        self.assertEqual(self.label(), "rewind_cover")
        self.now[0] += remote.REWIND_OFFER_S + 1
        self.status(False)
        self.assertEqual(self.label(), "is_ad")

    def test_off_and_dead(self):
        self.status(False, alive=False)
        self.assertEqual(self.label(), "restart_live")
        self.status(False)
        control.write_control(self.d, enabled=False)
        self.assertEqual(self.label(), "adswap_on")

    def test_channel_ring(self):
        self.r._seen_channel("king-5")
        self.r._seen_channel("zed-network")
        ring = self.r.channel_ring()
        self.assertEqual(ring[:2], ["zed-network", "king-5"])
        self.r.act("next_channel")
        self.assertTrue(self.tv.url.endswith("BBBBBBBBBB2?vp=xyz%3D"))


if __name__ == "__main__":
    unittest.main()
