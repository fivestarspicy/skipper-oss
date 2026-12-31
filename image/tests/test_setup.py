"""tests for the sd card image's first-time setup server (image/rootfs/usr/local/lib/skipper-setup/skipper_setup.py).
no networkmanager, chromium or root needed: nmcli, systemctl and devtools are fakes.
  python -m pytest -q image/tests"""
import base64
import hashlib
import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import nacl.secret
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


@pytest.mark.parametrize("ip,want", [
    ("127.0.0.1", "tv"), ("::1", "tv"), ("::ffff:127.0.0.1", "tv"), ("10.42.0.17", "hotspot"),
    ("::ffff:10.42.0.17", "hotspot"), ("192.168.1.20", "lan"), ("junk", None),
])
def test_client_kind(ip, want):
    assert ss.client_kind(ip) == want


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


def test_screenshot_never_scales_the_page_on_the_tv():
    sent = []

    class Ws:
        def send(self, m):
            sent.append(json.loads(m))

        def recv(self):
            return json.dumps({"id": 1, "result": {"data": "/9g="}})

        def close(self):
            pass
    page = {"type": "page", "url": "https://tv.youtube.com/", "webSocketDebuggerUrl": "ws://x"}
    tv = ss.Tv(fetch=lambda url: [page], connect=lambda url: Ws())
    assert tv.screenshot() == b"\xff\xd8"
    assert [m["method"] for m in sent] == ["Page.captureScreenshot"] and "clip" not in sent[0]["params"]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_tap_point_ignores_the_black_bars():
    html = (ss.WEB / "phone.html").read_text()
    fn = html[html.index("function tapPoint"):html.index("function wire()")]
    # a 1920x890 page (browser bars showing) in a 320x180 box: 16 px bars above and below
    calls = "[tapPoint(160,90,320,180,1920,890), tapPoint(160,5,320,180,1920,890), tapPoint(80,45,320,180,1920,1080), tapPoint(1,1,320,180,0,0)]"
    out = subprocess.run(["node", "-e", f"{fn};console.log(JSON.stringify({calls}))"], capture_output=True, text=True, check=True)
    mid, bar, full, none = json.loads(out.stdout)
    assert mid == {"x": 0.5, "y": 0.5} and bar is None and full == {"x": 0.25, "y": 0.25} and none is None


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
        self.signin, self.restarts = 0, 0

    def restart_browser(self):
        self.restarts += 1

    def to_signin(self):
        self.signin += 1


class FakeTv:
    plays = home = True

    def at_home(self):
        return self.home

    def can_play(self):
        return self.plays

    def page(self):
        return {"kind": "secret", "label": "Enter your password", "type": "password", "heading": "", "said": ""}

    def answer(self, text, label, type_, enter=True):
        self.typed.append((text, label, type_) if enter else (text, label, type_, "still typing"))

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
    assert v["url"] == f"http://192.168.1.20/#{s.secret}" and v["password"] == "abcd-efgh-jkmn"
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


def test_power_cut_during_the_sign_in_comes_back_to_it(tmp_path):
    (tmp_path / "phase").write_text("signin\n")
    s, _ = make(tmp_path, FakeNet(online_at_boot=True), FakeTv("https://tv.youtube.com/welcome/"))
    run_until(s, lambda s: s.phase == "signin")
    assert not s.again and not (tmp_path / "setup.done").exists()
    assert s.card_now()["step"] == 2 and s.card_now()["url"] == s.setup_url()
    s.stop.set()


def test_power_cut_during_the_sign_in_and_no_network_is_not_a_dead_end(tmp_path):
    (tmp_path / "phase").write_text("signin\n")
    s, _ = make(tmp_path)
    s.run()
    assert (tmp_path / "setup.done").exists() and s.phase == "done"      # Care takes over, with the wi-fi step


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


class Phone:
    """the phone's half of ss.Seal (web/phone.html), in python."""

    def __init__(self, port, secret):
        k = hashlib.sha512(b"skipper-setup\n" + secret.encode()).digest()
        self.port, self.up, self.down, self.n = port, nacl.secret.SecretBox(k[:32]), nacl.secret.SecretBox(k[32:]), 0

    def seal(self, path, body=None):
        self.n += 1
        return base64.b64encode(self.up.encrypt(json.dumps({"p": path, "c": "me", "n": self.n, "b": body or {}}).encode())).decode()

    def call(self, path, body=None):
        st, _, data = req(self.port, "POST", "/api/sealed", {"s": self.seal(path, body)}, POST_H)
        return st, data if st == 403 else self.down.decrypt(data)


def test_lan_needs_the_code_from_the_qr(server, monkeypatch):
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    assert req(port, "GET", "/")[0] == 200            # just the page: it holds nothing
    assert req(port, "GET", "/api/state")[0] == 403
    assert req(port, "GET", "/api/screen")[0] == 403
    assert req(port, "POST", "/api/signin", {}, POST_H)[0] == 403
    assert req(port, "GET", "/tv")[0] == 403 and req(port, "GET", "/api/tv")[0] == 403
    assert Phone(port, "abcd-efgh-jkmn-pqrs").call("/api/signin")[0] == 403 and s.phase == "online"
    st, body = Phone(port, s.secret).call("/api/state")
    assert st == 200 and json.loads(body)["phase"] == "online"


def test_hotspot_is_plain_only_until_the_box_is_online(server, monkeypatch):
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip: "hotspot")
    assert req(port, "GET", "/api/state")[0] == 403
    s.phase = "wifi"
    assert req(port, "GET", "/api/state")[0] == 200


def test_sealed_typing_is_unreadable_and_cant_be_replayed(server, monkeypatch):
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    s.start_signin()
    p = Phone(port, s.secret)
    wire = p.seal("/api/type", {"text": "hunter2"})
    assert b"hunter2" not in base64.b64decode(wire)
    assert req(port, "POST", "/api/sealed", {"s": wire}, POST_H)[0] == 200
    assert req(port, "POST", "/api/sealed", {"s": wire}, POST_H)[0] == 403
    assert s.tv.typed == ["hunter2"]
    st, h, body = req(port, "POST", "/api/sealed", {"s": p.seal("/api/screen")}, POST_H)
    assert st == 200 and not body.startswith(b"\xff\xd8") and p.down.decrypt(body).startswith(b"\xff\xd8")
    assert p.call("/api/key", {"key": "F13"})[0] == 400


def test_seal_takes_messages_out_of_order_but_not_old_ones():
    s, p = ss.Seal("x"), Phone(0, "x")
    msgs = [p.seal("/a") for _ in range(3)]
    assert s.open(msgs[2]) and s.open(msgs[0]) and s.open(msgs[1]) and not s.open(msgs[1])
    late = p.seal("/late")
    p.n += 5000
    assert s.open(p.seal("/a")) and s.open(late) is None
    assert s.open("not base64!") is None and s.open("") is None


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_pages_own_code_talks_to_the_box():
    html = (ss.WEB / "phone.html").read_text()
    js = html[html.index("const utf8 ="):html.index("// {status, data (bytes)}")]
    s = ss.Seal("abcd-efgh")
    reply = base64.b64encode(s.close("héllo".encode())).decode()
    run = subprocess.run(["node", "-e", f"""const nacl = require({json.dumps(str(ss.WEB / "nacl.js"))});
      const sessionStorage = {{code: "abcd-efgh"}}; {js}
      console.log(sealRequest("/api/type", {{text: "pä$$ wörd"}}));
      console.log(new TextDecoder().decode(openReply(Uint8Array.from(atob("{reply}"), c => c.charCodeAt(0)))));"""],
        capture_output=True, text=True, check=True)
    sent, got = run.stdout.split("\n")[:2]
    assert s.open(sent) == ("/api/type", {"text": "pä$$ wörd"}) and got == "héllo"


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


def test_typing_with_nothing_to_type_in_says_so(monkeypatch):
    tv, sent, ready = ss.Tv(), [], [False]

    def call(method, **params):
        sent.append(method)
        return {"result": {"value": ready[0]}}
    monkeypatch.setattr(tv, "call", call)
    with pytest.raises(ss.NothingToTypeIn):
        tv.type("hello")
    assert "Input.insertText" not in sent
    ready[0] = True
    tv.type("hello")
    assert sent[-1] == "Input.insertText"


def test_the_phone_hears_that_nothing_took_the_text(server, monkeypatch):
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    s.start_signin()

    def nope(text):
        raise ss.NothingToTypeIn("tap a box")
    s.tv.type = nope
    st, body = Phone(port, s.secret).call("/api/type", {"text": "me@example.com"})
    assert st == 409 and json.loads(body)["error"] == "tap a box"


# ---------------------------------------------------------------- after setup: the way back in without a keyboard

class CareNet(FakeNet):
    def __init__(self, linked=True, **kw):
        super().__init__(online_at_boot=linked, **kw)

    def link(self):
        return self.is_online

    def wait_link(self, secs):
        return self.is_online

    def reconnect(self, dev):
        self.calls.append(("reconnect",))


class CareUnits(FakeUnits):
    def __init__(self):
        super().__init__()
        self.screen, self.cards = 0, []

    def to_setup_screen(self):
        self.screen += 1

    def card(self, on):
        self.cards.append(on)


class FakeWeb:
    is_open = False

    def open(self, app):
        self.is_open = True

    def close(self):
        self.is_open = False


@pytest.fixture
def care(tmp_path):
    def build(net=None, url="https://tv.youtube.com/live", remote_up=lambda: True):
        now, units = [1000.0], CareUnits()
        s = ss.Care(net or CareNet(), units, FakeTv(url), tmp_path, hostname="skipper-ab12", clock=lambda: now[0],
                    console=lambda text: None, card=ss.Card(units, tmp_path / "card.json", os.getuid()), remote_up=remote_up, web=FakeWeb(),
                    ask_file=tmp_path / "show-password")
        return s, now, tmp_path / "card.json"
    return build


def test_every_start_shows_the_remotes_code_for_a_while(care):
    up = [False]
    s, now, card = care(remote_up=lambda: up[0])
    s.settle()
    s.tick()
    assert not card.exists()                        # nobody can open it yet: the two minutes haven't begun
    up[0], now[0] = True, now[0] + 300
    s.tick()
    c = json.loads(card.read_text())
    assert c["url"] == "http://192.168.1.20:8080/" and "skipper-ab12.local:8080" in c["lines"]
    assert card.stat().st_mode & 0o777 == 0o600
    s.tick()
    assert s.units.cards == [True]                  # not restarted on every look
    now[0] += ss.CARD_S
    s.tick()
    assert not card.exists() and s.units.cards == [True, False] and not s.web.is_open


def test_the_admin_password_goes_on_the_tv_for_a_minute_when_asked(care, tmp_path):
    (tmp_path / "private").mkdir()
    (tmp_path / "private/password").write_text("abcd-efgh-jkmn\n")
    ask = tmp_path / "show-password"
    s, now, card = care()
    s.settle(show_remote=False)
    ask.touch()
    os.utime(ask, (now[0] - ss.PASSWORD_S - 1,) * 2)     # an old request doesn't bring it back after a restart
    s.tick()
    assert not card.exists()
    os.utime(ask, (now[0],) * 2)
    s.tick()
    c = json.loads(card.read_text())
    assert "abcd-efgh-jkmn" in c["lines"] and not c["url"]
    assert "abcd-efgh-jkmn" not in json.dumps(s.phone_view())
    now[0] += ss.PASSWORD_S
    s.tick()
    assert not card.exists()


def test_signed_out_brings_the_sign_in_code_until_signed_in(care):
    s, now, card = care(url="https://tv.youtube.com/welcome")
    s.settle(show_remote=False)
    s.tick()
    now[0] += ss.SIGNED_OUT_S - 1
    s.tick()
    assert s.phase == "done" and not s.web.is_open  # a page on its way through isn't a signed-out tv
    now[0] += 1
    s.tick()
    assert s.phase == "signin" and s.web.is_open
    assert json.loads(card.read_text())["url"] == s.setup_url() and s.secret in s.setup_url()
    view = s.phone_view()                           # the phone has the page open: the tv is needed for signing in
    assert view["again"] and "password" not in view and "ssh" not in view
    s.tick()
    assert not card.exists()
    s.tv.u = "https://tv.youtube.com/live"
    for _ in range(3):
        s.tick()
    assert s.phase == "done" and json.loads(card.read_text())["url"].endswith(":8080/")
    now[0] += ss.LINGER_S + 1
    s.tick()
    assert not s.web.is_open


@pytest.mark.parametrize("url,want", [
    ("https://tv.youtube.com/welcome/", True), ("https://accounts.google.com/v3/signin", True),
    ("https://tv.youtube.com/watch/abc", False), ("chrome-error://chromewebdata/", False), ("", False),
])
def test_signed_out(url, want):
    assert ss.signed_out(url) is want


def test_new_wifi_password_brings_the_wifi_step_back(care):
    net = CareNet(linked=False)
    s, now, _ = care(net)
    t = threading.Thread(target=s.rescue, daemon=True)
    s.dev = "wlan0"
    t.start()
    for _ in range(400):
        if s.phase == "wifi":
            break
        threading.Event().wait(0.01)
    v = s.tv_view()
    assert v["again"] and v["psk"] == s.hotspot_psk and s.units.screen == 1 and s.web.is_open
    s.jobs.put(lambda: s.join("Home", "newpassword", False))
    t.join(10)
    assert not t.is_alive() and s.phase == "done" and s.units.signin == 1 and s.remote_card == "due"


def test_a_slow_router_fixes_itself(care):
    class SlowNet(CareNet):
        def reconnect(self, dev):
            super().reconnect(dev)
            self.is_online = [c[0] for c in self.calls].count("reconnect") == 2
    s, now, _ = care(SlowNet(linked=False))
    s.dev = "wlan0"
    s.start_hotspot()
    psk = s.hotspot_psk
    s.retry_saved()
    assert s.phase == "wifi" and s.hotspot_psk == psk        # the code on the tv is still good
    s.retry_saved()
    assert s.phase == "done" and s.units.signin == 1


def test_restarted_in_the_middle_of_a_rescue(care, tmp_path):
    (tmp_path / "phase").write_text("wifi\n")
    s, _, _ = care()
    s.stop.set()
    s.run()
    assert s.units.signin == 1 and s.phase == "done"


def test_a_new_password_replaces_the_old_one_for_that_wifi_only(tmp_path):
    calls = []
    net = ss.Net(run=lambda argv, timeout=60: calls.append(argv) or (0, "", ""), conn_dir=tmp_path)
    for ssid, pw in (("Home", "oldpassword"), ("Cabin", "cabinpassword"), ("Home", "newpassword")):
        assert net.connect("wlan0", ssid, pw, "WPA2", False)[0]
    saved = "".join(p.read_text() for p in tmp_path.glob("*.nmconnection"))
    assert "newpassword" in saved and "cabinpassword" in saved and "oldpassword" not in saved


def test_the_pages_server_opens_and_closes(care):
    s, _, _ = care()
    s.phase = "wifi"
    web = ss.Web(0)
    web.open(s)
    port = web.srv.server_address[1]
    assert json.loads(req(port, "GET", "/api/tv")[2])["again"]
    web.close()
    assert not web.is_open
    with pytest.raises(OSError):
        req(port, "GET", "/api/tv")


# ---------------------------------------------------------------- signing in, one question at a time

G = "https://accounts.google.com/v3/signin/"


@pytest.mark.parametrize("url,field,want", [
    ("", None, "loading"), ("about:blank", None, "loading"), ("https://tv.youtube.com/welcome/", None, "welcome"),
    (G + "identifier", {"type": "email", "label": "Email or phone"}, "text"), (G + "identifier", None, "picture"),
    (G + "identifier", {"type": "text", "label": "Type the text you hear or see"}, "captcha"),
    (G + "challenge/pwd", {"type": "password", "label": "Enter your password"}, "secret"),
    (G + "challenge/totp", {"type": "tel", "label": "Enter code"}, "code"), (G + "challenge/dp", None, "approve"),
    (G + "challenge/pk", None, "passkey"), (G + "challenge/selection", None, "picture"), (G + "rejected", None, "blocked"),
    ("https://accounts.google.com.evil.example/", {"type": "password", "label": ""}, "picture"),
    ("https://gds.google.com/web/recoveryoptions", {"type": "tel", "label": "Phone"}, "picture"), ("chrome-error://chromewebdata/", None, "loading"),
])
def test_page_kind(url, field, want):
    assert ss.page_kind({"url": url, "field": field, "ready": True}) == want


def test_a_browser_that_is_not_up_yet_is_loading():
    def down(url):
        raise OSError("refused")
    assert ss.Tv(fetch=down).page()["kind"] == "loading"


def test_an_answer_only_goes_in_the_box_it_was_meant_for(monkeypatch):
    tv, sent, same = ss.Tv(), [], [False]

    def call(method, **params):
        sent.append((method, params))
        return {"result": {"value": same[0]}}
    monkeypatch.setattr(tv, "call", call)
    with pytest.raises(ss.NothingToTypeIn):
        tv.answer("hunter2", "Enter your password", "password")
    assert "hunter2" not in repr(sent)
    same[0] = True
    tv.answer("hunter2", "Enter your password", "password")
    assert [m for m, _ in sent[1:]] == ["Runtime.evaluate", "Input.insertText", "Input.dispatchKeyEvent", "Input.dispatchKeyEvent"]


def test_answers_need_the_code_and_are_never_logged(server, monkeypatch, caplog):
    caplog.set_level(0)
    s, port = server
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    s.start_signin()
    ask = {"text": "hunter2", "label": "Enter your password", "type": "password"}
    assert req(port, "POST", "/api/answer", ask, POST_H)[0] == 403 and not s.tv.typed
    p = Phone(port, s.secret)
    assert json.loads(p.call("/api/page")[1])["kind"] == "secret"
    assert p.call("/api/answer", ask)[0] == 200 and s.tv.typed == [("hunter2", "Enter your password", "password")]
    assert "hunter2" not in caplog.text


def first_time(tmp_path, url):
    s, now = make(tmp_path, FakeNet(online_at_boot=True), FakeTv(url))
    s.remote_up = lambda: True
    s.went_online()
    s.start_signin()
    return s, now


def test_the_tv_says_which_step_it_is_until_a_game_is_on(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/live")
    assert "url" in s.card_now() and s.card_now()["step"] == 2 and s.card_now()["url"] == s.setup_url()
    s.phone_view()
    assert s.card_now()["url"] == ""                      # their phone is on it: no code to scan
    s.finish("signed in")
    assert s.card_now()["step"] == 3 and s.card_now()["url"].endswith(":8080/")
    now[0] += ss.CARD_S
    assert s.card_now()["step"] == 4
    s.tv.u = "https://tv.youtube.com/watch/abc?vpp=1"     # a recording counts
    assert s.card_now()["title"] == "You're all set"
    now[0] += ss.TOLD_S
    assert s.card_now() is None


def test_the_remotes_code_comes_first_even_if_a_channel_is_already_on(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/watch/abc")
    s.finish("signed in")
    assert s.card_now()["step"] == 3
    now[0] += ss.CARD_MIN_S
    assert s.card_now()["title"] == "You're all set"


def test_a_browser_that_cant_play_is_restarted_once(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/live")
    s.finish("signed in")
    s.tv.plays = False
    s.tick()
    assert s.units.restarts == 0                          # its module may still be on its way
    now[0] += ss.WIDEVINE_S
    s.tv.plays = None
    s.tick()
    s.tv.plays = False
    s.tick()
    s.tick()
    assert s.units.restarts == 1


CHROME = next((c for c in map(shutil.which, ("google-chrome", "chromium", "chromium-browser", "/opt/pw-browsers/chromium")) if c), None)
LANGUAGES = """<div jsname="lang"><div role="combobox" aria-live="polite" aria-expanded="false" tabindex="0"><span>English (United States)</span></div>
  <div aria-live="polite"><div role="listbox"><div role="option" aria-selected="true">English (United States)</div></div></div>
  <div role="listbox"><div aria-live="polite">English (United States)</div></div></div>"""


@pytest.mark.skipif(not CHROME, reason="needs chrome")
@pytest.mark.parametrize("box,error,want", [
    ("", "", ""), ('aria-invalid="true"', "Couldn't find your Google Account", "Couldn't find your Google Account"),
    ('aria-invalid="false"', "Not your computer? Use Guest mode", ""),
])
def test_googles_language_menu_is_not_an_error(tmp_path, box, error, want):
    page = tmp_path / "page.html"
    page.write_text(f"""<!doctype html><h1>Sign in</h1><form><input type="email" aria-label="Email or phone" {box}>
      <div aria-live="polite">{error}</div></form>{LANGUAGES}<pre id="out"></pre>
      <script>const r = {ss.PAGE_JS}; document.getElementById("out").textContent = "<<" + JSON.stringify(r) + ">>";</script>""")
    out = ss.subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={tmp_path}/p", "--dump-dom", page.as_uri()],
                            capture_output=True, text=True, timeout=60).stdout
    import html
    got = json.loads(html.unescape(out).split('id="out"><<')[1].split(">>")[0])
    assert (got["said"], got["field"]["label"], got["heading"]) == (want, "Email or phone", "Sign in")


def test_a_slow_first_page_is_not_a_sign_in(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/")
    s.tv.home = None
    now[0] += 60
    for _ in range(5):
        s.tick()
    assert s.phase == "signin"
    s.tv.home = True
    for _ in range(3):
        s.tick()
    assert s.phase == "done"


def test_not_signed_in_after_all_goes_back_to_that_step(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/welcome/")
    s.finish("i'm already signed in")
    s.tick()
    assert s.phase == "done"
    now[0] += ss.SIGNED_OUT_S
    s.tick()
    assert s.phase == "signin" and s.card_now()["step"] == 2


def test_a_question_from_youtube_tv_is_not_the_end_of_the_sign_in(tmp_path):
    s, now = first_time(tmp_path, "https://tv.youtube.com/")
    now[0] += 60
    s.tv.home = False                                      # "where are you watching?"
    for _ in range(10):
        s.tick()
    assert s.phase == "signin"
    now[0] += ss.ASKING_S
    s.tick()
    assert s.phase == "done"                               # its menu may have changed: never stuck for good


@pytest.mark.parametrize("url,label,heading,want", [
    ("challenge/kpe", "Enter recovery email address", "Verify it's you", "ask"),
    ("challenge/kpp", "Phone number", "Verify it's you", "ask"),
    ("challenge/ipp", "Enter the code", "2-Step Verification", "code"),
    ("challenge/totp", "", "", "code"),
])
def test_not_every_second_step_is_a_code(url, label, heading, want):
    assert ss.page_kind({"url": G + url, "heading": heading, "field": {"type": "tel", "label": label}, "ready": True}) == want


@pytest.mark.skipif(not CHROME, reason="needs chrome")
@pytest.mark.parametrize("body,want", [
    ('<a href="https://tv.youtube.com/live">Live</a>', True), ("<ytu-epg-row></ytu-epg-row>", True),
    ('<ytu-app><ytu-nav-bar><a href="live"></a><a href="library"></a></ytu-nav-bar><ytu-home-shelf></ytu-home-shelf></ytu-app>', True),
    ('<a href="library">Library</a>', True), ('<a href="/learn/hululivetv/">Compare</a>', False),
    ("<h1>Allow your location?</h1><button>Allow</button>", False),
    ('<ytu-nav-bar><a href="live">Live</a></ytu-nav-bar><div role="dialog">Is this your home area?</div>', False),
    ('<a href="https://tv.youtube.com/live">Live</a><div role="dialog">Who is watching?</div>', False),
])
def test_what_counts_as_youtube_tv(tmp_path, body, want):
    page = tmp_path / "page.html"
    js = ss.HOME_JS.replace('location.origin !== "https://tv.youtube.com"', "false")
    assert js != ss.HOME_JS
    page.write_text(f"""<!doctype html><base href="https://tv.youtube.com/">{body}<pre id="out"></pre><script>
      onload = () => setTimeout(() => {{ document.getElementById("out").textContent = "<<" + {js} + ">>"; }}, 0);</script>""")
    out = ss.subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={tmp_path}/p", "--virtual-time-budget=2000",
                             "--dump-dom", page.as_uri()], capture_output=True, text=True, timeout=60).stdout
    assert out.split('id="out">&lt;&lt;')[1].split("&gt;&gt;")[0] == str(want).lower()


# ---------------------------------------------------------------- the phone as the tv's mouse, the keyboard on the tv

class FakePointer:
    def __init__(self):
        self.moves, self.parked = [], 0

    def move(self, *a):
        self.moves.append(a)
        return .25, .5

    def park(self):
        self.parked += 1


def signing_in(server):
    s, port = server
    s.pointer, s.units.keyboards = FakePointer(), 0

    def tv_keyboard():
        s.units.keyboards += 1
    s.units.tv_keyboard = tv_keyboard
    return s, port


def test_the_phone_moves_the_pointer_only_with_the_code_and_only_while_signing_in(server, monkeypatch):
    s, port = signing_in(server)
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    p, move = Phone(port, s.secret), {"x": 12, "y": -3.5, "s": 0, "click": True}
    assert p.call("/api/pad", move)[0] == 409
    s.start_signin()
    st, body = p.call("/api/pad", move)
    assert st == 200 and json.loads(body)["at"] == [.25, .5] and s.pointer.moves == [(12.0, -3.5, 0.0, True)]
    assert Phone(port, "abcd-efgh-jkmn-pqrs").call("/api/pad", move)[0] == 403
    assert req(port, "POST", "/api/pad", move, POST_H)[0] == 403
    assert p.call("/api/pad", {"x": float("nan"), "y": 1e9})[0] == 200 and s.pointer.moves[-1] == (0.0, 2000, 0.0, False)
    assert p.call("/api/pad", {"x": "left"})[0] == 400

    def broken(*a):
        raise OSError("no desktop")
    s.pointer.move = broken
    st, body = p.call("/api/pad", move)
    assert st == 503 and "Type on your phone" in json.loads(body)["error"]


def test_the_keyboard_is_there_when_a_box_wants_typing_and_leaves_after(server):
    s, port = signing_in(server)
    s.start_signin()
    keys = lambda: json.loads(req(port, "POST", "/api/keys", {}, POST_H)[2])   # noqa: E731
    req(port, "POST", "/api/page", {}, POST_H)
    req(port, "POST", "/api/pad", {"x": 1}, POST_H)
    assert keys() == {"for": None} and s.units.keyboards == 0     # they type on the phone unless they ask for this
    s.keys_seen = float("-inf")
    req(port, "POST", "/api/keyboard", {"on": True}, POST_H)
    for _ in range(3):
        req(port, "POST", "/api/pad", {"x": 1}, POST_H)
    assert json.loads(req(port, "POST", "/api/pad", {"x": 1}, POST_H)[2])["tick"] == 0
    req(port, "POST", "/api/keys", {"over": True}, POST_H)        # the pointer is on another key: the phone buzzes
    assert json.loads(req(port, "POST", "/api/pad", {"x": 1}, POST_H)[2])["tick"] == 1
    assert s.units.keyboards == 1                                 # started once, not on every move
    first = keys()["for"]
    assert first
    req(port, "POST", "/api/keyboard", {"on": True}, POST_H)
    assert keys()["for"] not in (None, first)                     # hidden, and asked for again
    req(port, "POST", "/api/keyboard", {"on": False}, POST_H)
    assert keys() == {"for": None}
    req(port, "POST", "/api/keyboard", {"on": True}, POST_H)
    s.saw_page({"kind": "almost", "label": ""})
    assert keys() == {"for": None}
    s.saw_page({"kind": "secret", "label": "Enter your password"})
    req(port, "POST", "/api/onphone", {}, POST_H)
    assert keys() == {"for": None} and s.pointer.parked == 1
    s.finish("test")
    assert keys() == {"over": True} and s.pointer.parked == 2


def test_only_the_tv_itself_has_the_keyboard_and_keys_are_never_logged(server, monkeypatch, caplog):
    s, port = signing_in(server)
    got = []
    s.tv.press_key = lambda text, key: got.append((text, key))
    caplog.set_level("DEBUG")
    assert req(port, "POST", "/api/tvkey", {"text": "Q"}, POST_H)[0] == 409
    s.start_signin()
    assert req(port, "POST", "/api/tvkey", {"text": "Q"}, {"Content-Type": "application/json"})[0] == 403   # another site
    assert req(port, "POST", "/api/tvkey", {"text": "Qzx9"}, POST_H)[0] == 200
    assert req(port, "POST", "/api/tvkey", {"key": "Enter"}, POST_H)[0] == 200
    assert req(port, "POST", "/api/tvkey", {"key": "F13"}, POST_H)[0] == 400
    assert got == [("Qzx9", ""), ("", "Enter")] and "Qzx9" not in caplog.text
    monkeypatch.setattr(ss, "client_kind", lambda ip: "lan")
    assert req(port, "POST", "/api/tvkey", {"text": "Q"}, POST_H)[0] == 403
    assert req(port, "POST", "/api/keys", {}, POST_H)[0] == 403
    assert Phone(port, s.secret).call("/api/tvkey", {"text": "Q"})[0] == 404
    assert len(got) == 2


def test_the_keyboard_has_what_an_email_and_a_password_need():
    import tvkeys
    seen = set()
    for shift, symbols in ((False, False), (True, False), (False, True)):
        r = tvkeys.rows(shift, symbols)
        assert all(sum(tvkeys.WIDE.get(name, 1) for name, _ in line) == 11 for line in r)
        seen |= {what for line in r for _, (kind, what) in line if kind == "text"}
        assert all(what in ss.KEYS for line in r for _, (kind, what) in line if kind == "key")
    assert {chr(c) for c in range(32, 127)} <= seen


def desktop(conns, names=(b"wl_seat", b"zwlr_virtual_pointer_manager_v1")):
    """a wayland desktop with these globals. what it's told ends up in conns, one list of (object, opcode, bytes) each."""
    import struct

    def connect():
        ours, theirs = socket.socketpair()
        ours.settimeout(3)
        heard = []
        conns.append((heard, theirs))

        def serve():
            buf = b""
            while True:
                try:
                    d = theirs.recv(65536)
                except OSError:
                    return
                if not d:
                    return
                buf += d
                while len(buf) >= 8:
                    obj, so = struct.unpack("<II", buf[:8])
                    if len(buf) < so >> 16:
                        break
                    heard.append((obj, so & 0xffff, buf[8:so >> 16]))
                    buf = buf[so >> 16:]
                    if heard[-1][:2] == (1, 0):
                        out = b""
                        for i, n in enumerate(names):
                            n += b"\0" * (4 - len(n) % 4)
                            p = struct.pack("<II", i + 1, len(n.rstrip(b"\0")) + 1) + n + struct.pack("<I", 1)
                            out += struct.pack("<II", 2, (8 + len(p)) << 16) + p
                        theirs.sendall(out + struct.pack("<III", 3, 12 << 16, 0))
        threading.Thread(target=serve, daemon=True).start()
        return ours
    return connect


def test_the_pointer_speaks_wayland_stays_on_screen_and_survives_a_desktop_restart():
    import struct

    import tvpointer
    conns = []
    p = tvpointer.Pointer(connect=desktop(conns))

    def heard(n, count):
        for _ in range(200):
            if len(conns[n][0]) >= count:
                break
            threading.Event().wait(0.01)
        return conns[n][0]
    p.move(-5000, 10, click=True)
    msgs = heard(0, 10)
    assert msgs[2][:2] == (2, 0) and struct.unpack("<I", msgs[2][2][:4]) == (2,)          # the right global
    at = [m for m in msgs if m[:2] == (5, 1)]
    assert struct.unpack("<IIIII", at[0][2])[1:] == (0, 550, 1920, 1080)
    assert [struct.unpack("<III", m[2])[1:] for m in msgs if m[:2] == (5, 2)] == [(272, 1), (272, 0)]
    conns[0][1].shutdown(socket.SHUT_RDWR)
    p.move(7, 0)
    at = [m for m in heard(1, 6) if m[:2] == (5, 1)]
    assert struct.unpack("<IIIII", at[-1][2])[1:3] == (7, 550)
    p.park()
    assert (p.x, p.y) == (960, 540) and p.sock is None


def test_a_desktop_without_a_virtual_pointer_says_so():
    import tvpointer
    with pytest.raises(OSError, match="virtual pointer"):
        tvpointer.Pointer(connect=desktop([], names=(b"wl_seat",))).move(1, 1)


def test_typing_shows_on_the_tv_before_enter(server, monkeypatch):
    s, port = signing_in(server)
    s.start_signin()
    ask = {"label": "Email", "type": "email"}
    for body in ({"text": "a", "enter": False}, {"text": "ab"}):
        assert req(port, "POST", "/api/answer", {**ask, **body}, POST_H)[0] == 200
    assert s.tv.typed == [("a", "Email", "email", "still typing"), ("ab", "Email", "email")]
    tv, sent = ss.Tv(), []
    monkeypatch.setattr(tv, "call", lambda m, **p: sent.append(p.get("text") or p.get("key") or m) or {"result": {"value": True}})
    tv.answer("a", "Email", "email", enter=False)
    assert sent[1:] == ["a"]
    sent.clear()
    tv.answer("", "Email", "email", enter=False)                  # everything deleted again
    assert sent[1:] == ["Backspace", "Backspace"]
