"""tests for adswap/doctor.py: the end-to-end check, with a fake browser and fake systemctl."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adswap import control, doctor
from adswap.preflight import FAIL, PASS, WARN, Result

PI = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


class FakeBrowser:
    def __init__(self, url="https://tv.youtube.com/live", cookies=("SID", "PREF"), states=None, broken=False):
        self.url, self.cookies, self.states, self.broken, self.closed = url, cookies, list(states or []), broken, 0

    def eval(self, js):
        if self.broken:
            raise ConnectionRefusedError("nothing on 9222")
        if js == "1+1":
            return 2
        if js == "location.href":
            return self.url
        return self.states.pop(0) if self.states else {"url": self.url}

    def call(self, method, **kw):
        assert method == "Network.getCookies"
        if self.cookies is None:
            raise RuntimeError("no cookies api")
        return {"cookies": [{"name": n, "value": "SECRET"} for n in self.cookies]}

    def close(self):
        self.closed += 1


class SigninTests(unittest.TestCase):
    def test_signed_in(self):
        self.assertEqual(doctor.signin_state(FakeBrowser())[0], "in")
        self.assertEqual(doctor.check_signin(FakeBrowser()).status, PASS)

    def test_signed_out_is_wait_with_a_hint_for_the_person(self):
        r = doctor.check_signin(FakeBrowser(url="https://tv.youtube.com/welcome", cookies=("PREF", "VISITOR_INFO1_LIVE")))
        self.assertEqual(r.status, doctor.WAIT)
        self.assertIn("sign in to YouTube TV", r.fix)

    def test_on_the_google_page(self):
        st, _ = doctor.signin_state(FakeBrowser(url="https://accounts.google.com/v3/signin/identifier", cookies=()))
        self.assertEqual(st, "signing_in")

    def test_signed_in_without_membership(self):
        r = doctor.check_signin(FakeBrowser(url="https://tv.youtube.com/welcome?ref=x", cookies=("SAPISID",)))
        self.assertEqual(r.status, doctor.WAIT)
        self.assertIn("membership", r.fix)

    def test_no_cookie_api_falls_back_to_the_address(self):
        self.assertEqual(doctor.signin_state(FakeBrowser(cookies=None))[0], "in")
        self.assertEqual(doctor.signin_state(FakeBrowser(url="https://tv.youtube.com/welcome", cookies=None))[0], "out")

    def test_a_busy_tab_is_asked_again(self):
        b, naps = FakeBrowser(broken=True), []
        def nap(s):
            naps.append(s)
            b.broken = len(naps) < 2
        self.assertEqual(doctor.check_signin(b, sleep=nap).status, PASS)
        self.assertEqual(len(naps), 2)

    def test_a_dead_tab_fails(self):
        r = doctor.check_signin(FakeBrowser(broken=True), sleep=lambda s: None)
        self.assertEqual(r.status, FAIL)
        self.assertIn("ConnectionRefusedError", r.detail)

    def test_never_reports_cookie_values(self):
        for b in (FakeBrowser(), FakeBrowser(url="https://tv.youtube.com/welcome", cookies=("SID",))):
            self.assertNotIn("SECRET", repr(doctor.check_signin(b).as_dict()))

    def test_wait_signin_polls_until_signed_in(self):
        seq = [FakeBrowser(url="https://tv.youtube.com/welcome", cookies=()),
               FakeBrowser(url="https://accounts.google.com/x", cookies=()), FakeBrowser()]
        t = [0.0]
        out = []
        ok = doctor.wait_signin(60, out=out.append, sleep=lambda s: t.__setitem__(0, t[0] + s),
                                clock=lambda: t[0], make_browser=lambda: seq.pop(0))
        self.assertTrue(ok)
        self.assertEqual(out[-1], "signed in to YouTube TV")

    def test_wait_signin_times_out(self):
        t = [0.0]
        ok = doctor.wait_signin(20, out=lambda s: None, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0],
                                make_browser=lambda: FakeBrowser(url="https://tv.youtube.com/welcome", cookies=()))
        self.assertFalse(ok)


class TabTests(unittest.TestCase):
    def test_devtools_down_is_a_fail_with_restart_fix(self):
        r = doctor.check_devtools(FakeBrowser(broken=True))
        self.assertEqual(r.status, FAIL)
        self.assertIn("restart adswap-chromium", r.fix)

    def test_playback(self):
        w = "https://tv.youtube.com/watch/abc"
        moving = FakeBrowser(states=[{"url": w, "t": 10.0, "paused": False}, {"url": w, "t": 12.0, "paused": False, "rs": 4}])
        self.assertEqual(doctor.check_playback(moving, sleep=lambda s: None).status, PASS)
        stuck = FakeBrowser(states=[{"url": w, "t": 10.0}, {"url": w, "t": 10.0}])
        self.assertEqual(doctor.check_playback(stuck, sleep=lambda s: None).status, WARN)
        guide = FakeBrowser(states=[{"url": "https://tv.youtube.com/browse"}])
        self.assertEqual(doctor.check_playback(guide, sleep=lambda s: None).status, PASS)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def units(self, *names):
        for n in names:
            (self.d / n).write_text("[Service]\nExecStart=%h/adswap-box/.venv/bin/python -m adswap.live --player --ctx "
                                    "--detector model/model_ctx.npz --cover assets/nature.jpg\n")

    def test_units_missing_disabled_inactive(self):
        sd = lambda *a: (0, "enabled" if a[0] == "is-enabled" else "active")   # noqa: E731
        self.assertEqual(doctor.check_units(self.d, sd).status, FAIL)
        self.units(*doctor.CORE_UNITS)
        self.assertEqual(doctor.check_units(self.d, sd).status, PASS)
        r = doctor.check_units(self.d, lambda *a: (1, "disabled") if a[0] == "is-enabled" else (0, "active"))
        self.assertEqual(r.status, FAIL)
        self.assertIn("enable --now", r.fix)
        r = doctor.check_units(self.d, lambda *a: (0, "enabled") if a[0] == "is-enabled" else (3, "failed"))
        self.assertIn("journalctl", r.fix)

    def test_unit_args_reads_the_live_flags(self):
        self.units("adswap-live.service")
        args = doctor.unit_args("adswap-live.service", self.d)
        self.assertEqual(args[:2], ["--player", "--ctx"])
        self.assertIn("model/model_ctx.npz", args)
        self.assertEqual(doctor.unit_args("nope.service", self.d), [])

    def test_shipped_unit_parses(self):
        args = doctor.unit_args("adswap-live.service", Path(__file__).resolve().parents[1] / "systemd")
        self.assertIn("--player", args)
        self.assertIn("--detector", args)

    def test_live_status(self):
        self.assertEqual(doctor.check_live(self.d, now=NOW).status, FAIL)
        control.write_json(self.d / "status.json", {"ts": NOW, "health": "ok", "state": "GAME"})
        self.assertEqual(doctor.check_live(self.d, now=NOW).status, PASS)
        control.write_json(self.d / "status.json", {"ts": NOW, "health": "stalled"})
        self.assertEqual(doctor.check_live(self.d, now=NOW).status, WARN)
        control.write_json(self.d / "status.json", {"ts": NOW - 60, "health": "ok"})
        self.assertEqual(doctor.check_live(self.d, now=NOW).status, FAIL)

    def test_reboot_needs_a_starter(self):
        autostart = self.d / "autostart"
        inactive = lambda *a: (3, "inactive")   # noqa: E731
        r = doctor.check_reboot(inactive, autostart, root=self.d)
        self.assertEqual(r.status, FAIL)
        autostart.write_text(doctor.AUTOSTART_LINE + "\n")
        self.assertEqual(doctor.check_reboot(inactive, autostart, root=self.d).status, WARN)   # no auto-login

    def test_reboot_on_an_sd_card_box(self):
        """the card starts skipper from its own xdg autostart file: no labwc line and no graphical-session.target needed."""
        f = self.d / doctor.CARD_AUTOSTART
        f.parent.mkdir(parents=True)
        f.write_text("[Desktop Entry]\n")
        self.assertTrue((PI.parent / "image/rootfs" / doctor.CARD_AUTOSTART).is_file())
        with mock.patch.object(doctor.preflight, "autologin_user", return_value="skipper"), mock.patch.dict(doctor.os.environ, USER="skipper"):
            self.assertEqual(doctor.check_reboot(lambda *a: (3, "inactive"), self.d / "autostart", root=self.d, by_hand=False).status, PASS)


def have_models():
    try:
        import cv2  # noqa: F401
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return (PI / "model/mobilenet_v3_small.onnx").exists()


@unittest.skipUnless(have_models(), "opencv / onnxruntime not installed")
class ModelTests(unittest.TestCase):
    """an update rolls back when this fails, so every detector we ship has to pass it clearly."""

    def args(self, detector, ctx):
        return ["--model", "model/mobilenet_v3_small.onnx", "--detector", f"model/{detector}"] + (["--ctx"] if ctx else [])

    def test_shipped_detectors_are_sure(self):
        import numpy as np
        from adswap import live
        extract = live.Extractor(str(PI / "model/mobilenet_v3_small.onnx"), 2, None)
        feats = [(n, np.asarray(extract(im)), ad) for n, im, ad in doctor.known_pictures()]
        for name, ctx in (("model.npz", False), ("model_ctx.npz", True), ("model_fast.npz", True)):
            self.assertEqual(doctor.check_models(PI, self.args(name, ctx)).status, PASS, name)
            for pic, f, ad in feats:
                with self.subTest(f"{name} {pic}"):
                    det = live.load_detector(str(PI / "model" / name), None, ctx)
                    p = [det.step(f).p_ad for _ in range(5)][-1]
                    self.assertGreater(p if ad else 1 - p, 0.7)     # room to spare around the check's 0.5

    def test_a_detector_that_stopped_telling_them_apart_fails(self):
        from types import SimpleNamespace as NS
        from adswap import live
        for p in (0.02, 0.98):
            with self.subTest(p), mock.patch.object(live, "load_detector", return_value=NS(step=lambda f: NS(p_ad=p))):
                r = doctor.check_models(PI, self.args("model_fast.npz", True))
                self.assertEqual(r.status, FAIL)
                self.assertIn("can't tell ads", r.detail)

    def test_a_feature_model_that_does_not_fit_the_detector_fails(self):
        """the same shape, other numbers: it loads and scores, and means nothing."""
        import numpy as np
        from adswap import live
        real = live.Extractor.__call__
        with mock.patch.object(live.Extractor, "__call__", lambda s, im: np.roll(np.asarray(real(s, im)), 100)):
            self.assertEqual(doctor.check_models(PI, self.args("model_fast.npz", True)).status, FAIL)


class VerdictTests(unittest.TestCase):
    def test_verdict_order_fail_then_wait_then_ok(self):
        ok, wait = Result("a", PASS), Result("sign-in", doctor.WAIT, "", "sign in")
        fail = Result("chromium", FAIL, "down", "restart it")
        self.assertEqual(doctor.verdict([ok])[0], 0)
        self.assertEqual(doctor.verdict([ok, wait]), (2, "your turn: sign in"))
        self.assertEqual(doctor.verdict([wait, fail])[0], 1)
        self.assertIn("restart it", doctor.verdict([wait, fail])[1])

    def test_safe_turns_exceptions_into_fail_rows(self):
        def boom():
            raise ImportError("no onnxruntime")
        r = doctor.safe("models", boom)
        self.assertEqual((r.name, r.status), ("models", FAIL))
        self.assertIn("install.sh --box", r.fix)


class OpenedByHandTests(unittest.TestCase):
    """`skipper autostart off`: not enabled is what the person asked for, not something to fix."""

    def test_not_enabled_is_fine(self):
        with tempfile.TemporaryDirectory() as d:
            for u in doctor.CORE_UNITS:
                (Path(d) / u).touch()
            sd = lambda *a: (0, "active") if a[0] == "is-active" else (1, "disabled")   # noqa: E731
            self.assertEqual(doctor.check_units(d, sd, by_hand=True).status, "PASS")
            self.assertEqual(doctor.check_units(d, sd, by_hand=False).status, "FAIL")
        self.assertEqual(doctor.check_reboot(sd=lambda *a: (3, ""), by_hand=True).status, "PASS")


if __name__ == "__main__":
    unittest.main()
