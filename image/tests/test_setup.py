"""tests for the sd card image's first-time setup server (image/rootfs/usr/local/lib/skipper-setup/skipper_setup.py).
no networkmanager, chromium or root needed: nmcli, systemctl and devtools are fakes.
  python -m pytest -q image/tests"""
import http.client
import http.server
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rootfs/usr/local/lib/skipper-setup"))
import skipper_setup as ss  # noqa: E402


# ---------------------------------------------------------------- parsing

def test_split_terse_unescapes():
    assert ss.split_terse(r"My\:Net:80:WPA2") == ["My:Net", "80", "WPA2"]
    assert ss.split_terse(r"back\\slash:1:") == ["back\\slash", "1", ""]


def test_parse_scan_dedupes_sorts_and_skips_own_hotspot():
    out = "\n".join([
        "Home:40:WPA2", "Home:72:WPA2", "Cafe:90:", ":60:WPA2", "Skipper-ab12:99:WPA2",
        "Office:50:WPA2 802.1X", r"A\:B:10:WPA3", "--:20:--",
    ])
    nets = ss.parse_scan(out)
    assert [n["ssid"] for n in nets] == ["Cafe", "Home", "Office", "--", "A:B"]
    home = nets[1]
    assert home["signal"] == 72 and home["secure"]
    assert not nets[0]["secure"]
    assert nets[2]["enterprise"]


@pytest.mark.parametrize("sec,pw,want", [
    ("WPA2", True, "wpa-psk"), ("WPA1 WPA2", True, "wpa-psk"), ("WPA2 WPA3", True, "wpa-psk"),
    ("WPA3", True, "sae"), ("", False, None), ("", True, "wpa-psk"),
])
def test_key_mgmt(sec, pw, want):
    assert ss.key_mgmt(sec, pw) == want


def test_keyfile_keeps_odd_names_and_passwords_intact():
    kf = ss.wifi_keyfile("Ça va; #1", " pa\\ss\nword", "WPA2", False, "wlan0", "u-1")
    assert "ssid=" + "".join(f"{b};" for b in "Ça va; #1".encode()) in kf
    assert "psk=\\spa\\\\ss\\nword" in kf
    assert "key-mgmt=wpa-psk" in kf and "hidden" not in kf
    open_kf = ss.wifi_keyfile("Cafe", "", "", True, "wlan0", "u-2")
    assert "[wifi-security]" not in open_kf and "hidden=true" in open_kf


def test_wifi_qr_text_escapes():
    assert ss.wifi_qr_text("Skipper-ab12", "abcd-efgh") == "WIFI:T:WPA;S:Skipper-ab12;P:abcd-efgh;;"
    assert ss.wifi_qr_text("a;b", 'p:"x') == 'WIFI:T:WPA;S:a\\;b;P:p\\:\\"x;;'


def test_qr_svg_is_svg():
    pytest.importorskip("qrcode")
    assert "<svg" in ss.qr_svg("http://10.42.0.1/")


def test_code_shape():
    c = ss.code()
    assert len(c) == 14 and c.count("-") == 2
    assert set(c.replace("-", "")) <= set(ss.ALPHABET)


def test_friendly_errors():
    assert "password" in ss.friendly_error("Home", "Error: Secrets were required, but not provided")
    assert "no internet" in ss.friendly_error("Home", "no internet")
    assert "close enough" in ss.friendly_error("Home", "Error: No network with SSID 'Home' found.")


@pytest.mark.parametrize("ip,tok,want", [
    ("127.0.0.1", False, "tv"), ("::1", False, "tv"), ("::ffff:127.0.0.1", False, "tv"),
    ("10.42.0.17", False, "hotspot"), ("::ffff:10.42.0.17", False, "hotspot"),
    ("192.168.1.20", False, None), ("192.168.1.20", True, "lan"), ("junk", True, None),
])
def test_client_kind(ip, tok, want):
    assert ss.client_kind(ip, tok) == want


@pytest.mark.parametrize("url,want", [
    ("https://tv.youtube.com/welcome/?dark=1", False), ("https://accounts.google.com/signin", False),
    ("https://tv.youtube.com/", True), ("https://tv.youtube.com/browse", True),
    ("https://tv.youtube.com/live#adswap-scratch", False), ("", False),
])
def test_signed_in(url, want):
    assert ss.signed_in(url) is want


def test_pick_target_prefers_the_sign_in_page_and_skips_the_remotes_scratch_tab():
    ws = "ws://x"
    t = [{"type": "page", "url": "https://tv.youtube.com/live#adswap-scratch", "webSocketDebuggerUrl": ws},
         {"type": "page", "url": "https://tv.youtube.com/welcome", "webSocketDebuggerUrl": ws},
         {"type": "page", "url": "https://accounts.google.com/v3/signin", "webSocketDebuggerUrl": ws},
         {"type": "service_worker", "url": "https://accounts.google.com/sw.js", "webSocketDebuggerUrl": ws}]
    assert "accounts.google.com/v3" in ss.pick_target(t)["url"]
    assert ss.pick_target(t[:2])["url"].endswith("/welcome")
    assert ss.pick_target([]) is None


# ---------------------------------------------------------------- the flow

class FakeNet:
    def __init__(self, online_at_boot=False, join_ok=True, has_wifi=True):
        self.is_online = online_at_boot
        self.join_ok = join_ok
        self.has_wifi = has_wifi
        self.calls = []

    def wifi_dev(self):
        return "wlan0" if self.has_wifi else None

    def wait_online(self, secs):
        return self.is_online

    def online(self):
        return self.is_online

    def scan(self, dev):
        return [{"ssid": "Home", "signal": 80, "secure": True, "security": "WPA3", "enterprise": False}]

    def hotspot_up(self, dev, ssid, psk):
        self.calls.append(("up", ssid, psk))
        return True, ""

    def hotspot_down(self):
        self.calls.append(("down",))

    def connect(self, dev, ssid, pw, sec, hidden):
        self.calls.append(("connect", ssid, pw, sec, hidden))
        if self.join_ok:
            self.is_online = True
            return True, ""
        return False, "Error: Secrets were required, but not provided"

    def connection(self):
        return "wifi", "Home"

    def lan_ip(self):
        return "192.168.1.20"


class FakeUnits:
    def __init__(self):
        self.signin = 0

    def to_signin(self):
        self.signin += 1


class FakeTv:
    def __init__(self, url=""):
        self.u = url
        self.typed = []

    def url(self):
        return self.u

    def type(self, text):
        self.typed.append(text)

    def screenshot(self):
        return b"\xff\xd8jpeg"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(ss.time, "sleep", lambda s: None)


def make(tmp_path, net=None, tv=None, now=None, console=lambda text: None):
    (tmp_path / "private").mkdir(exist_ok=True)
    (tmp_path / "private" / "password").write_text("abcd-efgh-jkmn\n")
    clock = now or [1000.0]
    s = ss.Setup(net or FakeNet(), FakeUnits(), tv or FakeTv(), tmp_path, hostname="skipper-ab12",
                 clock=lambda: clock[0], console=console)
    return s, clock


def run_until(s, cond):
    """run the worker in a thread until cond(s), then stop it."""
    t = threading.Thread(target=s.run, daemon=True)
    t.start()
    for _ in range(400):
        if cond(s):
            break
        threading.Event().wait(0.01)
    s.stop.set()
    t.join(5)
    assert cond(s), s.phase


def test_online_at_boot_skips_wifi(tmp_path):
    s, _ = make(tmp_path, FakeNet(online_at_boot=True))
    run_until(s, lambda s: s.phase == "online")
    assert (tmp_path / "phase").read_text().strip() == "online"
    v = s.tv_view()
    assert v["url"] == f"http://192.168.1.20/?k={s.token}" and v["password"] == "abcd-efgh-jkmn"
    assert "psk" not in v


def test_offline_starts_hotspot_named_after_the_box(tmp_path):
    net = FakeNet()
    s, _ = make(tmp_path, net)
    run_until(s, lambda s: s.phase == "wifi")
    assert net.calls[0] == ("up", "Skipper-ab12", s.hotspot_psk)
    v = s.tv_view()
    assert v["psk"] == s.hotspot_psk and "password" not in v
    assert "password" not in s.phone_view()


def test_wrong_password_brings_the_hotspot_back_with_a_reason(tmp_path):
    net = FakeNet(join_ok=False)
    s, _ = make(tmp_path, net)
    run_until(s, lambda s: s.phase == "wifi")
    s.join("Home", "wrongpass", False)
    assert s.phase == "wifi"
    assert ("connect", "Home", "wrongpass", "WPA3", False) in net.calls
    assert ("down",) in net.calls and [c[0] for c in net.calls].count("up") == 2
    assert "password" in s.error


def test_good_password_goes_online(tmp_path):
    net = FakeNet()
    s, _ = make(tmp_path, net)
    run_until(s, lambda s: s.phase == "wifi")
    s.join("Home", "rightpass", False)
    assert s.phase == "online"
    assert s.via == ("wifi", "Home") and s.ip == "192.168.1.20"


def test_signin_then_auto_finish(tmp_path):
    tv = FakeTv("https://tv.youtube.com/welcome")
    s, clock = make(tmp_path, FakeNet(online_at_boot=True), tv)
    s.went_online()
    assert s.start_signin() and s.units.signin == 1
    assert s.start_signin() and s.units.signin == 1           # twice = once
    clock[0] += 30
    for _ in range(5):
        s.tick()
    assert s.phase == "signin"
    tv.u = "https://tv.youtube.com/browse"
    for _ in range(3):
        s.tick()
    assert s.phase == "done" and (tmp_path / "setup.done").exists()
    assert s.phone_view()["password"] == "abcd-efgh-jkmn"
    clock[0] += ss.LINGER_S + 1
    s.tick()
    assert s.stop.is_set()


def test_signin_only_after_online(tmp_path):
    s, _ = make(tmp_path)
    s.phase = "wifi"
    assert not s.start_signin() and s.units.signin == 0


def test_reboot_during_signin_finishes_setup(tmp_path):
    (tmp_path / "phase").write_text("signin\n")
    s, _ = make(tmp_path)
    s.run()
    assert (tmp_path / "setup.done").exists() and s.phase == "done"


# ---------------------------------------------------------------- plain text when the tv page doesn't start

def test_text_fallback_shows_the_hotspot_after_the_grace_period(tmp_path):
    shown = []
    s, clock = make(tmp_path, console=shown.append)
    run_until(s, lambda s: s.phase == "wifi")
    s.tick()
    assert shown == []                              # still giving the tv page time
    clock[0] += ss.TV_GRACE_S + 1
    s.tick()
    s.tick()
    assert len(shown) == 1                          # not on every tick
    assert "Skipper-ab12" in shown[0] and s.hotspot_psk in shown[0]
    assert "abcd-efgh-jkmn" not in shown[0]         # the admin password waits until the box is online
    s.went_online()
    clock[0] += ss.TV_TEXT_EVERY_S
    s.tick()
    assert s.setup_url() in shown[1]


def test_text_fallback_stays_quiet_while_the_tv_page_is_up(server):
    s, port = server
    shown, now = [], [1000.0 + 10 * ss.TV_GRACE_S]
    s.console, s.clock = shown.append, lambda: now[0]
    assert req(port, "GET", "/api/tv")[0] == 200
    s.tick()
    assert shown == []
    now[0] += ss.TV_SEEN_S
    s.tick()
    assert len(shown) == 1


def test_text_fallback_survives_a_missing_console(tmp_path):
    def broken(text):
        raise OSError("no console")
    s, clock = make(tmp_path, console=broken)
    s.went_online()
    clock[0] += ss.TV_GRACE_S + 1
    s.tick()


def test_write_console_clears_and_uses_plain_ascii(tmp_path):
    f = tmp_path / "tty"
    ss.write_console("a\n\u201cb\u201d", str(f))
    assert f.read_bytes() == b"\x1b[2J\x1b[Ha\r\n?b?"


# ---------------------------------------------------------------- http

@pytest.fixture
def server(tmp_path):
    s, clock = make(tmp_path, FakeNet(online_at_boot=True), FakeTv("https://tv.youtube.com/welcome"))
    s.went_online()
    ss.Handler.app = s
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ss.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield s, srv.server_address[1]
    srv.shutdown()


def req(port, method, path, body=None, headers=None, host="127.0.0.1"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host, **(headers or {})}
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    data = r.read()
    return r.status, dict(r.getheaders()), data


POST_H = {"Content-Type": "application/json", "X-Skipper": "1"}


def test_tv_page_and_state(server):
    s, port = server
    st, _, body = req(port, "GET", "/tv")
    assert st == 200 and b"Let's get you online" in body
    st, _, body = req(port, "GET", "/api/tv")
    assert st == 200 and json.loads(body)["phase"] == "online"


def test_foreign_host_is_refused(server):
    _, port = server
    st, _, _ = req(port, "GET", "/api/tv", host="evil.example")    # dns rebinding
    assert st == 421


def test_token_link_sets_cookie_and_drops_token(server):
    s, port = server
    st, h, _ = req(port, "GET", f"/?k={s.token}")
    assert st == 302 and h["Location"] == "/"
    assert f"{ss.COOKIE}={s.token}" in h["Set-Cookie"] and "HttpOnly" in h["Set-Cookie"]
    st, _, _ = req(port, "GET", "/?k=wrong")
    assert st == 200      # from 127.0.0.1 the tv counts as allowed; lan clients get locked.html (see test below)


def test_lan_without_token_gets_the_locked_page(server, monkeypatch):
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip, tok: "lan" if tok else None)
    st, _, body = req(port, "GET", "/")
    assert st == 200 and b"Scan the code on your TV" in body
    st, _, _ = req(port, "GET", "/api/state")
    assert st == 403
    st, _, _ = req(port, "POST", "/api/signin", {}, POST_H)
    assert st == 403
    st, _, body = req(port, "GET", "/api/state", headers={"Cookie": f"{ss.COOKIE}={s.token}"})
    assert st == 200 and json.loads(body)["phase"] == "online"
    st, _, _ = req(port, "GET", "/tv", headers={"Cookie": f"{ss.COOKIE}={s.token}"})
    assert st == 403      # the tv page (hotspot password, qr) is for the tv only


def test_post_needs_json_and_the_custom_header(server):
    s, port = server
    st, _, _ = req(port, "POST", "/api/signin", {}, {"Content-Type": "application/json"})
    assert st == 403
    st, _, _ = req(port, "POST", "/api/signin", {}, {"Content-Type": "text/plain", "X-Skipper": "1"})
    assert st == 403
    st, _, body = req(port, "POST", "/api/signin", {}, POST_H)
    assert st == 200 and json.loads(body)["ok"] and s.phase == "signin"


def test_helper_types_on_the_tv_only_while_signing_in(server):
    s, port = server
    st, _, _ = req(port, "POST", "/api/type", {"text": "me@example.com"}, POST_H)
    assert st == 409
    s.start_signin()
    st, _, _ = req(port, "POST", "/api/type", {"text": "me@example.com"}, POST_H)
    assert st == 200 and s.tv.typed == ["me@example.com"]
    st, h, body = req(port, "GET", "/api/screen")
    assert st == 200 and h["Content-Type"] == "image/jpeg" and body.startswith(b"\xff\xd8")
    st, _, _ = req(port, "POST", "/api/key", {"key": "F13"}, POST_H)
    assert st == 400


def test_wifi_post_validates(server):
    s, port = server
    s.phase = "wifi"
    st, _, body = req(port, "POST", "/api/wifi", {"ssid": "Home", "password": "short"}, POST_H)
    assert st == 400 and "8 characters" in json.loads(body)["error"]
    st, _, _ = req(port, "POST", "/api/wifi", {"ssid": "", "password": "longenough"}, POST_H)
    assert st == 400
    st, _, _ = req(port, "POST", "/api/wifi", {"ssid": "Home", "password": "longenough"}, POST_H)
    assert st == 200 and s.jobs.qsize() == 1


def test_static_fonts_path_is_strict(server):
    _, port = server
    st, _, _ = req(port, "GET", "/fonts/../skipper_setup.py")
    assert st == 404


def test_keyfile_written_private(tmp_path):
    calls = []

    def run(argv, timeout=60):
        calls.append(argv)
        return (0, "", "")
    net = ss.Net(run=run, conn_dir=tmp_path)
    ok, _ = net.connect("wlan0", "Home", "secretpass", "WPA2", False)
    assert ok
    f = next(tmp_path.glob("skipper-*.nmconnection"))
    assert f.stat().st_mode & 0o777 == 0o600 and "psk=secretpass" in f.read_text()
    assert not any("secretpass" in " ".join(a) for a in calls)      # never on a command line


def test_failed_join_removes_the_profile(tmp_path):
    def run(argv, timeout=60):
        return (4, "", "Error: Secrets were required") if "up" in argv else (0, "", "")
    net = ss.Net(run=run, conn_dir=tmp_path)
    ok, err = net.connect("wlan0", "Home", "wrongpass", "WPA2", False)
    assert not ok and "Secrets" in err and not list(tmp_path.glob("*.nmconnection"))


def test_online_needs_route_and_dns():
    net = ss.Net(run=lambda a, timeout=0: (0, "default via 192.168.1.1 dev wlan0\n", ""),
                 resolve=lambda h, p: [()])
    assert net.online()
    net = ss.Net(run=lambda a, timeout=0: (0, "", ""), resolve=lambda h, p: [()])
    assert not net.online()

    def nodns(h, p):
        raise socket.gaierror("no")
    net = ss.Net(run=lambda a, timeout=0: (0, "default via x\n", ""), resolve=nodns)
    assert not net.online()
