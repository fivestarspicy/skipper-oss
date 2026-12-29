"""the parts that keep skipper light on a small pi: cheap devtools messages, a model that sleeps between frames, and
--light-capture (small pictures while the game shows, full-size ones under a cover or when anything goes wrong)."""
import base64
import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from adswap import live, player, remote

MODEL = Path(__file__).resolve().parents[1] / "model" / "mobilenet_v3_small.onnx"


def test_devtools_sockets_do_not_check_every_byte_in_python(monkeypatch):
    seen = []
    monkeypatch.setitem(sys.modules, "websocket",
                        types.SimpleNamespace(create_connection=lambda url, **kw: seen.append((url, kw)) or object()))
    monkeypatch.setattr(player.json, "load", lambda f: [{"type": "page", "url": player.WATCH_PREFIX, "webSocketDebuggerUrl": "ws://tv"}])
    monkeypatch.setattr(player.urllib.request, "urlopen", lambda *a, **k: None)
    player.Browser(timeout=7)._connect()
    remote.TvTab(fetch=lambda url: [{"type": "page", "id": "1", "url": player.WATCH_PREFIX, "webSocketDebuggerUrl": "ws://tab"}])._connect()
    remote.open_cdp(fetch=lambda url: {"webSocketDebuggerUrl": "ws://all"})
    assert [u for u, _ in seen] == ["ws://tv", "ws://tab", "ws://all"]
    assert all(kw["skip_utf8_validation"] and kw["suppress_origin"] for _, kw in seen) and seen[0][1]["timeout"] == 7


def test_the_model_gives_the_same_numbers_without_busy_waiting():
    ort = pytest.importorskip("onnxruntime")
    pytest.importorskip("cv2")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    plain = ort.InferenceSession(str(MODEL), opts, providers=["CPUExecutionProvider"])
    ours = live.ort_session(MODEL, 2)
    assert ours.get_session_options().get_session_config_entry("session.intra_op.allow_spinning") == "0"
    x = live.preprocess(np.random.default_rng(0).integers(0, 255, (360, 640, 3), np.uint8))
    name = plain.get_inputs()[0].name
    assert np.array_equal(plain.run(None, {name: x})[0], ours.run(None, {name: x})[0])


class Socket:
    """chromium's side: answers calls, sends one screencast picture (or none, or an error)."""

    def __init__(self, small, full, mode="ok"):
        self.small, self.full, self.mode, self.sent, self.out, self.waits = small, full, mode, [], [], []

    def settimeout(self, s):
        self.waits.append(s)

    def send(self, raw):
        m = json.loads(raw)
        self.sent.append(m["method"])
        res = {"data": self.full} if m["method"] == "Page.captureScreenshot" else {}
        if m["method"] == "Page.startScreencast" and self.mode == "refused":
            self.out.append({"id": m["id"], "error": {"message": "no"}})
            return
        self.out.append({"id": m["id"], "result": res})
        if m["method"] == "Page.startScreencast" and self.mode == "ok":
            self.out += [{"method": "Page.screencastFrame", "params": {"data": self.small, "sessionId": 1}}] * 2

    def recv(self):
        if not self.out:
            raise TimeoutError("timed out")
        return json.dumps(self.out.pop(0))

    def close(self):
        pass


@pytest.fixture
def tab(monkeypatch):
    cv2 = pytest.importorskip("cv2")

    def jpg(w, h, v):
        return base64.b64encode(cv2.imencode(".jpg", np.full((h, w, 3), v, np.uint8))[1].tobytes()).decode()
    b = player.Browser(timeout=15.0)
    b._ws = Socket(jpg(640, 360, 200), jpg(1920, 1080, 50))
    b.light_capture = True
    b.rect = {"x": 0, "y": 0, "w": 1920, "h": 1080, "vw": 1920, "vh": 1080, "url": player.WATCH_PREFIX + "abc"}
    b.eval = lambda js: b.rect
    b.clock = 100.0
    monkeypatch.setattr(player.time, "monotonic", lambda: b.clock)
    return b


def is_small(img):
    assert img.shape == (360, 640, 3)
    return img.mean() > 150


def test_light_capture_takes_the_small_picture_and_leaves_nothing_behind(tab):
    for _ in range(3):   # the second picture in the queue must not confuse the next call
        assert is_small(tab.frame())
    assert tab._ws.sent == ["Page.startScreencast", "Page.stopScreencast"] * 3
    assert tab._ws.waits[-1] == 15.0                      # the socket's own timeout is back


def test_light_capture_is_off_by_default(tab):
    tab.light_capture = player.Browser.light_capture
    assert not is_small(tab.frame()) and tab._ws.sent == ["Page.captureScreenshot"]


def test_full_size_under_a_cover_and_just_after(tab):
    tab.covered = lambda: True
    assert not is_small(tab.frame())
    tab.covered = lambda: False
    tab.clock += 1
    assert not is_small(tab.frame())
    tab.clock += tab.LIGHT_AFTER_COVER_S
    assert is_small(tab.frame())


@pytest.mark.parametrize("mode", ["silent", "refused"])
def test_a_failed_small_picture_never_costs_the_detector_a_frame(tab, mode):
    tab._ws.mode = mode
    assert not is_small(tab.frame())
    tab._ws.sent.clear()
    assert not is_small(tab.frame()) and tab._ws.sent == ["Page.captureScreenshot"]   # not tried again right away
    tab._ws.mode, tab.clock = "ok", tab.clock + tab.LIGHT_REST_S + 1
    assert is_small(tab.frame())


def test_a_video_smaller_than_the_page_gets_the_full_size_picture(tab):
    tab.rect.update(x=100, y=100, w=960, h=540)
    tab.frame()
    assert tab._ws.sent == ["Page.captureScreenshot"]
