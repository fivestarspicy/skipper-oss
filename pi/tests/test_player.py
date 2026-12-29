

def test_chromium_never_asks_the_desktop_for_a_camera(monkeypatch):
    from adswap import player
    seen = []
    monkeypatch.setattr(player.subprocess, "Popen", lambda args, **kw: seen.append(args))
    monkeypatch.setattr(player, "quiet_profile", lambda p: True)
    player.start_chromium()
    assert "--disable-features=WebRtcPipeWireCamera" in seen[0]
    assert sum(a.startswith("--disable-features") for a in seen[0]) == 1   # chromium only keeps the last one


def test_chromium_is_pointed_at_the_copy_protection_module(tmp_path):
    import json

    from adswap import player
    cdm, prof = tmp_path / "opt", tmp_path / "prof"
    assert not player.find_widevine(str(prof), str(cdm)) and not prof.exists()     # not installed: nothing written
    cdm.mkdir()
    (cdm / "manifest.json").write_text("{}")
    hint = prof / "WidevineCdm" / "latest-component-updated-widevine-cdm"
    assert player.find_widevine(str(prof), str(cdm)) and json.loads(hint.read_text()) == {"Path": str(cdm)}
    newer = tmp_path / "newer"
    newer.mkdir()
    (newer / "manifest.json").write_text("{}")
    hint.write_text(json.dumps({"Path": str(newer)}))
    assert player.find_widevine(str(prof), str(cdm)) and json.loads(hint.read_text()) == {"Path": str(newer)}
    hint.write_text(json.dumps({"Path": str(tmp_path / "gone")}))
    assert player.find_widevine(str(prof), str(cdm)) and json.loads(hint.read_text()) == {"Path": str(cdm)}


def test_quiet_profile_keeps_the_rest_of_the_settings(tmp_path):
    import json
    from adswap import player
    prefs = tmp_path / "Default" / "Preferences"
    assert player.quiet_profile(str(tmp_path))            # a new profile
    assert json.loads(prefs.read_text())["credentials_enable_service"] is False
    prefs.write_text(json.dumps({"mine": 1, "profile": {"name": "x", "password_manager_enabled": True}}))
    assert player.quiet_profile(str(tmp_path))
    p = json.loads(prefs.read_text())
    assert p["mine"] == 1 and p["profile"]["name"] == "x" and p["profile"]["password_manager_enabled"] is False
    prefs.write_text("not json")
    assert not player.quiet_profile(str(tmp_path)) and prefs.read_text() == "not json"


def test_a_picture_never_flashes_the_tv_and_only_judges_channels(monkeypatch):
    import base64

    import cv2
    import numpy as np

    from adswap import player
    page = np.zeros((1080, 1920, 3), np.uint8)
    page[200:740, 100:1060] = 255
    jpg = base64.b64encode(cv2.imencode(".jpg", page)[1].tobytes()).decode()
    b, sent = player.Browser.__new__(player.Browser), []
    rect = {"x": 100, "y": 200, "w": 960, "h": 540, "vw": 1920, "vh": 1080, "url": player.WATCH_PREFIX + "abc"}
    monkeypatch.setattr(b, "eval", lambda js: rect)
    monkeypatch.setattr(b, "call", lambda m, **kw: sent.append(kw) or {"data": jpg})
    img = b.frame()
    assert "clip" not in sent[0] and img.shape[:2] == (360, 640) and img.mean() > 250
    rect["url"] = player.WATCH_PREFIX + "/abc?vpp=0gEEEgIwAQ"               # a recording, or a game started over
    assert b.frame().shape[:2] == (360, 640)
    rect["y"] = 1070                                                     # scrolled off the screen
    assert b.frame() is None
    n = len(sent)
    for menu in ("", "live", "welcome/", "library"):
        rect.update(y=200, url="https://tv.youtube.com/" + menu)
        assert b.frame() is None and len(sent) == n                      # not even a picture


def test_the_mute_hold_is_renewed_during_a_break_and_dropped_first_on_unmute(monkeypatch):
    from adswap import player
    b, seen = player.Browser.__new__(player.Browser), []
    monkeypatch.setattr(b, "eval", lambda js: seen.append(js))
    b.mute(True)
    b.mute(False)
    holds = [js for js in seen if "__adswapHold" in js]
    assert holds[0].endswith("(10000)") and holds[1].endswith("(0)") and seen.index(holds[1]) == 2   # before the unmute
    covered, held = [True], []

    class B:
        def eval(self, js): return None
        def hold_mute(self, on): held.append(on)
        def mute(self, on): held.append(("mute", on))
    dog = player.Watchdog(B(), muted=lambda: covered[0])
    dog.step({"t": 1.0, "muted": True, "paused": False, "rs": 4})
    assert held == [True]
    covered[0] = False
    dog.step({"t": 2.0, "muted": False, "paused": False, "rs": 4})
    assert held == [True]
