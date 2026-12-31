"""the "get help" report: everyone can read a github issue, so nothing from a log, the tv, the account or the network may
get into it. planted secrets go in everywhere a real box has them, and must not come out."""
import json
import random
import re
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from adswap import control, helpreport as hr, remote

ROOT = Path(__file__).resolve().parents[2]
SRC = hr.Source()
NOW = 1_800_000_000.0
SECRETS = ["pat.doe@gmail.com", "Pat Doe", "HomeWifi-5G", "192.168.1.23", "fd00::1234:abcd", "b8:27:eb:12:34:56", "tskey-auth-kX9Secret",
           "ghp_aBcDeF0123456789aBcDeF0123456789", "SAPISID=abc/123", "https://tv.youtube.com/watch/oHFh9vgZlXY?vp=0gEEEgIwAQ",
           "Otters at Badgers", "King 5 News", "/home/patdoe/adswap-box", "skipper-ab12", "hunter2", "+1 206 555 0147",
           "http://hc-ping.com/11111111-2222", "ERROR hunter2", "KeyError hunter2", "98101"]
WORDS = [w for s in SECRETS for w in re.findall(r"[A-Za-z0-9.@:/_-]{4,}", s) if w not in ("ERROR", "KeyError", "https", "http")]


def clean(text):
    for w in WORDS + SECRETS:
        assert not re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text, re.I), (w, text)      # "King" isn't "seeking"


def entries(lines, unit="adswap-live.service"):
    return [(NOW - 60 + i / 1000, unit, x) for i, x in enumerate(lines)]


def said(lines):
    rows, unknown = hr.errors(entries(lines), SRC)
    return [r[2] for r in rows], unknown


def test_every_message_in_the_source_with_a_secret_in_every_slot():
    assert len(SRC.messages) > 80
    for secret in SECRETS:
        for _, fixed, _ in SRC.messages:
            for head in ("2026-12-29T09:00:00.123 ERROR ", "2026-12-29 09:00:00,123 WARNING adswap.remote ", "ERROR "):
                rows, unknown = said([head + secret.join(fixed) + " [3 similar suppressed]"])
                assert unknown + len(rows) == 1
                clean("\n".join(rows))


def test_what_an_error_line_says_is_word_for_word_from_the_source():
    ours = {m[2] for m in SRC.messages}
    rng = random.Random(4)
    alphabet = SECRETS + [m[2] for m in SRC.messages] + ["TimeoutError", ": ", "\n", "(", ")", "%s", "…", "'", "Traceback (most recent call last):",
                                                       '  File "/home/patdoe/adswap/live.py", line 3, in hunter2']
    for _ in range(3000):
        line = rng.choice(["ERROR ", "WARNING adswap.live ", ""]) + "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 6)))
        for row in said([line])[0]:
            base = re.sub(r" \((?:[A-Za-z]+(?:, )?)*(?:, )?.*\)$", "", row)
            assert row in ours or base in ours or any(row.startswith(o + " (") for o in ours) or row.startswith("crash: "), row
            tail = row[len(max((o for o in ours if row.startswith(o)), key=len, default=row)):]
            for w in re.split(r"[ (),]+", tail):
                assert not w or w in hr.KNOWN_EXC or any(w in r for r in SRC.reasons), row


def test_an_error_says_what_kind_and_why():
    rows, _ = said(["2026-12-29 09:00:00,123 ERROR adswap.remote guide refresh failed: RuntimeError: the guide came back empty (signed out?)",
                    "2026-12-29T09:00:01.123 ERROR tick at t=3.10 failed (ValueError: Pat Doe); 2 in a row, 9 total"])
    assert "guide refresh failed: … (RuntimeError, the guide came back empty (signed out?))" in rows
    assert any(r.startswith("tick at t=… failed") and r.endswith("(ValueError)") for r in rows)
    assert said(["INFO adswap.remote action tune from 192.168.1.23: Otters at Badgers", "hello", ""]) == ([], 0)
    assert said(["ERROR Pat Doe is watching King 5 News"]) == ([], 1)


def crash(path, line, func, last):
    return ["Traceback (most recent call last):", '  File "/usr/lib/python3.13/threading.py", line 9, in run', "    self.go('hunter2')",
            f'  File "{path}", line {line}, in {func}', "    x = 'Pat Doe'", "    ~~^^", last]


def test_a_crash_says_where_in_skipper_and_nothing_else():
    box = "/home/patdoe/adswap-box/adswap/"
    assert said(crash(box + "live.py", 40, "main", "KeyError: 'pat.doe@gmail.com'"))[0] == ["crash: KeyError at live.py line 40, main"]
    for path, line, func in ((box + "hunter2.py", 4, "main"), (box + "live.py", 999999, "main"), (box + "live.py", 4, "hunter2"),
                             ("/home/patdoe/hunter2.py", 4, "main")):
        assert said(crash(path, line, func, "hunter2.PatDoeError: hunter2"))[0] == ["crash: An error outside Skipper's own code"]
    rows, unknown = hr.errors(entries(crash(box + "live.py", 40, "main", "KeyError: 1")[:4]) + entries(["ERROR nudge failed: x"], "other"), SRC)
    assert [r[2] for r in rows] == ["nudge failed: …"] and not unknown                      # two services' lines don't mix


def test_the_same_error_is_counted_not_repeated():
    rows, _ = hr.errors(entries([f"ERROR nudge failed: {i}" for i in range(40)]), SRC)
    assert [(r[0], r[2]) for r in rows] == [(40, "nudge failed: …")]


def test_facts_take_only_what_they_know():
    for name, rx in hr.FACTS.items():
        re.compile(rx)
        for s in SECRETS + ["", None, "None", "x\nSkipper: 1", "0.2.0\n", "running, hunter2", "v0.2.0-hunter2", "Raspberry Pi 5 of Pat Doe"]:
            assert hr.fact(name, s) == "unknown", (name, s)
    for name, good in (("Skipper is", "running, hidden"), ("Skipper", "v0.2.0-12-gabcdef0-dirty"), ("Skipper", "0.3.0"), ("Pi", "Raspberry Pi 5 Model B Rev 1.0, 8 GB"),
                       ("Pi", "Raspberry Pi 4 Model B Rev 1.5, 4 GB"), ("Pi", "Raspberry Pi Compute Module 5 Rev 1.0, 8 GB"),
                       ("Pi", "Raspberry Pi 500 Rev 1.0, 8 GB"), ("System", "Debian 13"), ("YouTube TV", "Chromium isn't answering"),
                       ("Heat and power", "61 °C, low voltage, too hot earlier"), ("Last update", "up to date, 3 days ago")):
        assert hr.fact(name, good) == good


@pytest.fixture
def box(tmp_path):
    """a box with a secret in every file, answer and log line the report looks at."""
    root, state = tmp_path / "root", tmp_path / "state"
    for rel, text in (("proc/device-tree/model", "Raspberry Pi 5 Model B Rev 1.0\0"), ("proc/meminfo", "MemTotal: 8250000 kB\n"),
                      ("etc/os-release", 'ID=debian\nVERSION_ID="13"\nPRETTY_NAME="Pat Doe"\n'), ("sys/class/drm/card1-HDMI-A-1/status", "connected\n"),
                      ("box/VERSION", "v0.3.0 hunter2\n")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    state.mkdir()
    (state / "status.json").write_text(json.dumps({"ts": NOW - 1, "health": "ok", "detail": "Pat Doe", "url": SECRETS[9], "title": SECRETS[10]}))
    (state / "control.json").write_text(json.dumps({"enabled": False, "note": "hunter2"}))
    (state / "update.json").write_text(json.dumps({"ts": NOW - 3 * 86400, "result": "failed", "detail": "ghp_aBcDeF0123456789aBcDeF0123456789"}))
    log = [f"2027-01-15T08:00:00.000 ERROR heal: no advancing video for 45s ({s}) at {s}: cover down, sound on, healing" for s in SECRETS]
    log += [f"ERROR {s}" for s in SECRETS] + crash("/home/patdoe/adswap-box/adswap/live.py", 40, "main", "OSError: HomeWifi-5G")

    def run(cmd, **kw):
        if cmd[0] == "journalctl":
            rows = [{"__REALTIME_TIMESTAMP": str(int((NOW - 30) * 1e6)), "_SYSTEMD_USER_UNIT": "adswap-live.service", "_HOSTNAME": "skipper-ab12",
                     "MESSAGE": m} for m in log] + [{"MESSAGE": [1, 2]}, {"x": "hunter2"}]
            assert "-r" in cmd                                         # so newest first
            return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, rows[::-1])) + "\nhunter2 not json\n")
        return SimpleNamespace(returncode=0, stdout="ActiveState=active\nNRestarts=3\nResult=success\nStatusText=hunter2\n")
    stats = SimpleNamespace(read=lambda: {"temp_c": 61.2, "disk_free_gb": 12.4, "model": "Pat Doe", "power": {"now": [], "since_boot": ["low voltage"]}})
    playing = lambda: ({"url": SECRETS[9], "title": SECRETS[10]}, None)   # noqa: E731
    return dict(state_dir=state, playing=playing, now=NOW, run=run, root=root, box=root / "box", card=True, stats=stats, source=SRC)


def test_the_whole_report(box):
    text = hr.build(**box)
    clean(text)
    for line in ("Skipper: v0.3.0", "Pi: Raspberry Pi 5 Model B Rev 1.0, 8 GB", "System: Debian 13", "Installed: SD card image", "Screen: connected",
                 "Heat and power: 61 °C, low voltage earlier", "Free disk: 12 GB", "Skipper is: running, switched off, ok", "YouTube TV: signed in",
                 "Last update: failed, 3 days ago", "  live: active, restarts: 3", "crash: OSError at live.py line 40, main",
                 f"  {len(SECRETS)} lines this version doesn't know"):
        assert line in text, (line, text)


def test_secrets_where_a_plain_answer_belongs(box):
    for s in SECRETS:
        for rel in ("proc/device-tree/model", "box/VERSION"):
            (box["root"] / rel).write_text(s)
        (box["root"] / "etc/os-release").write_text(f"ID=debian\nVERSION_ID={s}\n")
        (box["state_dir"] / "status.json").write_text(json.dumps({"ts": NOW, "health": s}))
        (box["state_dir"] / "update.json").write_text(json.dumps({"ts": NOW, "result": s}))
        b = dict(box, run=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=f"ActiveState={s}\nNRestarts={s}\nResult={s}\n"),
                 playing=lambda: ({"url": s}, None), stats=SimpleNamespace(read=lambda: {"temp_c": 50, "disk_free_gb": 3, "power": {"now": [s]}}))
        clean(hr.build(**b))
        clean(hr.build(**dict(b, playing=lambda: (None, s))))


def test_it_still_answers_when_everything_is_broken(tmp_path):
    def boom(*a, **k):
        raise OSError("hunter2")
    text = hr.build(tmp_path / "gone", playing=boom, run=boom, root=tmp_path, box=tmp_path, stats=SimpleNamespace(read=boom), source=SRC)
    clean(text)
    assert "Skipper's log couldn't be read" in text and "Skipper: unknown" in text


def test_without_a_journal_it_reads_the_end_of_live_log(box):
    stamp = __import__("time").strftime("%Y-%m-%dT%H:%M:%S", __import__("time").localtime(NOW - 5))
    old = "2020-01-01T00:00:00.000 ERROR display check failed: hunter2\n"
    (box["state_dir"] / "live.log").write_text(old * 10 + f"{stamp}.000 ERROR nudge failed: hunter2\n")

    def no_journal(cmd, **kw):
        if cmd[0] == "journalctl":
            raise subprocess.TimeoutExpired(cmd, 8)
        return box["run"](cmd, **kw)
    text = hr.build(**dict(box, run=no_journal))
    clean(text)
    assert "1x, in the last 10 minutes: nudge failed: …" in text and "display check" not in text


def test_the_worst_report_still_fits_in_a_link(box):
    log = [f"ERROR {'x'.join(fixed)}" for _, fixed, _ in SRC.messages]
    rows = "\n".join(json.dumps({"__REALTIME_TIMESTAMP": str(int(NOW * 1e6)), "_SYSTEMD_USER_UNIT": "u", "MESSAGE": m}) for m in log)
    text = hr.build(**dict(box, run=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=rows if cmd[0] == "journalctl" else "")))
    assert "other kinds" in text and len(hr.issue_url(text)) < 6000


def test_a_long_odd_line_is_quick():
    import time
    t = time.monotonic()
    said(["ERROR " + "heal: (: ) at , : " * 5000] * 20)
    assert time.monotonic() - t < 5


def test_the_link_goes_to_the_form_and_the_form_has_the_field():
    u = urlsplit(hr.issue_url("a & b\n#c"))
    assert (u.scheme, u.netloc, u.path) == ("https", "github.com", "/fivestarspicy/skipper-oss/issues/new") and not u.fragment
    q = parse_qs(u.query)
    assert q == {"template": [hr.FORM], "report": ["a & b\n#c"]}
    form = (ROOT / ".github/ISSUE_TEMPLATE" / hr.FORM).read_text()
    assert re.findall(r"^    id: (\w+)$", form, re.M) == ["what", "report"]
    assert f'"{hr.NEW_ISSUE}?template={hr.FORM}"' in remote.PAGE.read_text()


def test_the_remote_serves_it_behind_the_same_gate(tmp_path, monkeypatch):
    import http.client
    calls = []
    monkeypatch.setattr(hr, "build", lambda *a, **k: calls.append(1) or "Skipper: 0.3.0")
    r = remote.Remote(control.state_dir(tmp_path), None, None)
    srv = remote.serve(r, "127.0.0.1", 0, "s3cret")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        def get(**h):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            c.request("GET", "/api/help", headers=h)
            a = c.getresponse()
            return a.status, json.loads(a.read())
        assert get()[0] == 403 and get(**{"X-Adswap": "1"})[0] == 401 and not calls
        for _ in range(2):
            st, j = get(**{"X-Adswap": "1", "X-Adswap-Token": "s3cret"})
            assert st == 200 and j["text"] == "Skipper: 0.3.0" and j["url"] == hr.issue_url(j["text"]) and "s3cret" not in j["url"]
        assert len(calls) == 1                                                       # a double tap reads the journal once
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_status_written_while_the_report_is_made_is_not_called_stopped(tmp_path):
    def slow():
        control.write_status(tmp_path, health="no_video")
        return {"temp_c": 50}
    text = hr.build(tmp_path, root=tmp_path, box=tmp_path, run=lambda *a, **k: SimpleNamespace(stdout=""), stats=SimpleNamespace(read=slow), source=SRC)
    assert "Skipper is: running, no video" in text


def test_an_update_waiting_for_the_game_to_end_is_not_a_broken_one():
    def services(status):
        text = f"ActiveState=activating\nNRestarts=6\nResult=exit-code\nExecMainStatus={status}\n"
        return dict(hr.units(lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=text if "ExecMainStatus" in cmd[-1] else "")))
    assert services(75)["update"] == "waiting until nothing is playing"
    assert services(75)["live"] == services(1)["update"] == "activating, restarts: 6, exit-code"      # only the update waits
