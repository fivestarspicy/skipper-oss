

def test_chromium_never_asks_the_desktop_for_a_camera(monkeypatch):
    from adswap import player
    seen = []
    monkeypatch.setattr(player.subprocess, "Popen", lambda args, **kw: seen.append(args))
    player.start_chromium()
    assert "--disable-features=WebRtcPipeWireCamera" in seen[0]
    assert sum(a.startswith("--disable-features") for a in seen[0]) == 1   # chromium only keeps the last one
