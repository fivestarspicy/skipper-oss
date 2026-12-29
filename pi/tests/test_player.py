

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


def test_only_channels_and_recordings_are_judged():
    """the home page and the signed-out page play previews: the cover came up over the menus because of them."""
    import json
    import shutil
    import subprocess

    import pytest

    from adswap import player
    if not shutil.which("node"):
        pytest.skip("needs node")
    js = """const document = {querySelectorAll: () => [{readyState: 4, getBoundingClientRect: () => ({x: 0, y: 0, width: 1920, height: 1080})}]};
      const scrollX = 0, scrollY = 0; let location;
      console.log(JSON.stringify(["/", "/live", "/welcome/", "/watch/abc", "/watch/abc?vpp=x"].map(p => {
        location = new URL("https://tv.youtube.com" + p); return !!(%s); })))""" % player._VIDEO_RECT_JS
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [False, False, False, True, True]
