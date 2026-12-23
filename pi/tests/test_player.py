

def test_chromium_never_asks_the_desktop_for_a_camera(monkeypatch):
    from adswap import player
    seen = []
    monkeypatch.setattr(player.subprocess, "Popen", lambda args, **kw: seen.append(args))
    monkeypatch.setattr(player, "quiet_profile", lambda p: True)
    player.start_chromium()
    assert "--disable-features=WebRtcPipeWireCamera" in seen[0]
    assert sum(a.startswith("--disable-features") for a in seen[0]) == 1   # chromium only keeps the last one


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
