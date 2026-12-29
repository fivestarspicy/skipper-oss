"""live.py --fade-in-s (player.mute_js / fade_levels): the gentle sound return after a cover. the volume math in python;
the page script itself runs in node against a fake page (fake <video>s, a hand-cranked setInterval) when node is
installed (the mac), and those tests skip where it is not (the pi). no chromium."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from adswap import player

NODE = shutil.which("node")

# a fake page: document.querySelectorAll('video') -> VIDEOS, setInterval / clearInterval on a manual clock.
# reads STEPS from argv[2] (a json file): ["eval", js] | ["tick", ms] | ["add", volume, muted] | ["drop", i]
# | ["vol", i, volume] | ["snap"]; prints the snaps.
HARNESS = r"""
const fs = require('fs');
const steps = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
let VIDEOS = [], timers = new Map(), nextId = 1, now = 0, snaps = [], sets = 0;
function video(volume, muted) {
  const v = {muted, _vol: volume, log: []};
  Object.defineProperty(v, 'volume', {get() { return this._vol; }, set(x) {
    if (!(x >= 0 && x <= 1)) throw new Error('IndexSizeError: volume ' + x);
    this._vol = x; this.log.push([now, x, this.muted]); }});
  return v;
}
global.window = global;
global.document = {querySelectorAll: sel => sel === 'video' ? VIDEOS.slice() : []};
global.setInterval = (f, ms) => { const id = nextId++; timers.set(id, {f, ms, at: now + ms}); return id; };
global.clearInterval = id => { timers.delete(id); };
function tick(ms) {
  const end = now + ms;
  for (;;) {
    let best = null;
    for (const [id, t] of timers) if (t.at <= end && (!best || t.at < best[1].at)) best = [id, t];
    if (!best) break;
    now = best[1].at; best[1].at += best[1].ms; best[1].f();
  }
  now = end;
}
for (const s of steps) {
  if (s[0] === 'eval') eval(s[1]);
  else if (s[0] === 'tick') tick(s[1]);
  else if (s[0] === 'add') VIDEOS.push(video(s[1], s[2]));
  else if (s[0] === 'drop') VIDEOS.splice(s[1], 1);
  else if (s[0] === 'vol') VIDEOS[s[1]].volume = s[2];
  else if (s[0] === 'snap') snaps.push({t: now, timers: timers.size,
      v: VIDEOS.map(v => ({volume: v.volume, muted: v.muted, log: v.log}))});
}
console.log(JSON.stringify(snaps));
"""


def run_page(steps):
    with tempfile.TemporaryDirectory() as d:
        h, s = Path(d) / "h.js", Path(d) / "s.json"
        h.write_text(HARNESS)
        s.write_text(json.dumps(steps))
        out = subprocess.run([NODE, str(h), str(s)], capture_output=True, text=True, timeout=20)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


UP = ["eval", player.mute_js(True, 1.0)]       # cover up: mute at once
DOWN = ["eval", player.mute_js(False, 1.0)]    # cover down: fade back in over 1 s


class FadeMath(unittest.TestCase):
    def test_levels_rise_to_exactly_one(self):
        lv = player.fade_levels(1.0)
        self.assertEqual(len(lv), 20)                       # one per 50 ms
        self.assertEqual(lv[-1], 1.0)
        self.assertTrue(all(0 < a < b for a, b in zip(lv, lv[1:])))
        self.assertAlmostEqual(lv[9], 0.25)                 # half way in time = a quarter of the volume (squared)
        self.assertLess(lv[0], 0.01)                        # starts nearly silent

    def test_short_and_odd_lengths(self):
        self.assertEqual(player.fade_levels(0.01), [1.0])
        self.assertEqual(len(player.fade_levels(2.0)), 40)
        self.assertEqual(len(player.fade_levels(0.33)), 7)
        self.assertEqual(player.fade_levels(0.33)[-1], 1.0)

    def test_mute_never_fades(self):
        js = player.mute_js(True, 3.0)
        self.assertIn("(true, [], 50)", js)
        self.assertIn("(false, [", player.mute_js(False, 3.0))


class BrowserMute(unittest.TestCase):
    def browser(self, fade):
        b = player.Browser()
        b.fade_in_s = fade
        b.evals = []
        b.eval = lambda js: None if "__adswapHold" in js else b.evals.append(js)   # the hold: test_player.py
        return b

    def test_off_by_default_is_the_old_script(self):
        b = self.browser(0)
        self.assertEqual(player.Browser.fade_in_s, 0.0)
        b.mute(True)
        b.mute(False)
        self.assertEqual(b.evals, ["document.querySelectorAll('video').forEach(v => v.muted = true)",
                                   "document.querySelectorAll('video').forEach(v => v.muted = false)"])

    def test_on(self):
        b = self.browser(1.0)
        b.mute(True)
        b.mute(False)
        self.assertEqual(b.evals, [player.mute_js(True, 1.0), player.mute_js(False, 1.0)])


class FakeBrowser:
    """records what Cover asks of the tab; muted / fading like the page script would, in order."""

    def __init__(self):
        self.calls = []

    def mute(self, on):
        self.calls.append(on)


class CoverUsesMute(unittest.TestCase):
    def test_up_mutes_at_once_down_unmutes_up_again_mid_ramp(self):
        b = FakeBrowser()
        c = player.Cover.__new__(player.Cover)
        c.browser, c.os_mute = b, False

        class Proc:
            def poll(self):
                return None

            def send_signal(self, sig):
                pass
        c.proc = Proc()
        c.to_pi()
        c.to_tv()
        c.to_pi()    # a cover going back up mid-ramp is just another mute(True): the page script stops the ramp
        self.assertEqual(b.calls, [True, False, True])

    def test_os_mute_unmutes_the_sink_after_the_tab_is_at_zero(self):
        order = []

        class B:
            def mute(self, on):
                order.append(("tab", on))
        c = player.Cover.__new__(player.Cover)
        c.browser, c.os_mute, c.sink = B(), True, lambda on: order.append(("sink", on))

        class Proc:
            def poll(self):
                return None

            def send_signal(self, sig):
                pass
        c.proc = Proc()
        c.to_tv()
        self.assertEqual(order, [("tab", False), ("sink", False)])   # the tab is at volume 0 before the sink opens


@unittest.skipIf(NODE is None, "node not installed (the page-script tests run on the mac)")
class PageScript(unittest.TestCase):
    def test_ramp_restores_the_exact_volume(self):
        snaps = run_page([["add", 0.73, False], UP, ["snap"], DOWN, ["snap"], ["tick", 500], ["snap"],
                          ["tick", 600], ["snap"]])
        up, start, half, done = (s["v"][0] for s in snaps)
        self.assertEqual((up["muted"], up["volume"]), (True, 0.73))          # muting leaves the volume alone
        self.assertEqual((start["muted"], start["volume"]), (False, 0))      # unmuted at 0, then rising
        self.assertGreater(half["volume"], 0)
        self.assertLess(half["volume"], 0.73 * 0.35)
        self.assertEqual(done["volume"], 0.73)                               # bit for bit
        self.assertEqual(snaps[-1]["timers"], 0)
        vols = [x[1] for x in done["log"]]
        self.assertEqual(vols[0], 0)
        self.assertTrue(all(a <= b for a, b in zip(vols, vols[1:])))         # never goes down while ramping
        self.assertEqual(len(vols), 21)                                      # 0, then 20 steps

    def test_cover_up_mid_ramp_restores_then_next_ramp_reaches_the_level(self):
        snaps = run_page([["add", 0.6, False], UP, DOWN, ["tick", 300], ["snap"], UP, ["snap"], ["tick", 2000],
                          ["snap"], DOWN, ["tick", 1100], ["snap"]])
        mid, up, idle, done = (s["v"][0] for s in snaps)
        self.assertTrue(0 < mid["volume"] < 0.6)
        self.assertEqual((up["muted"], up["volume"]), (True, 0.6))           # back at the person's level, muted
        self.assertEqual(snaps[1]["timers"], 0)                              # the ramp is gone
        self.assertEqual((idle["muted"], idle["volume"]), (True, 0.6))       # nothing touches it while covered
        self.assertEqual((done["muted"], done["volume"]), (False, 0.6))      # the second ramp ends at 0.6, not lower

    def test_many_interruptions_never_leave_it_lower(self):
        steps = [["add", 0.9, False], UP]
        for ms in (10, 60, 120, 400, 949, 999):
            steps += [DOWN, ["tick", ms], UP]
        steps += [["snap"], DOWN, ["tick", 1100], ["snap"]]
        up, done = (s["v"][0] for s in run_page(steps))
        self.assertEqual((up["muted"], up["volume"]), (True, 0.9))
        self.assertEqual((done["muted"], done["volume"]), (False, 0.9))

    def test_unmuted_videos_are_not_dipped_and_new_ones_join(self):
        # video 0: the game, muted by the cover. video 1: an ad youtube handed over unmuted (left alone).
        # video 2 shows up muted mid-ramp (a watchdog unmute while the ramp runs): it joins, the ramp is not restarted.
        snaps = run_page([["add", 0.5, True], ["add", 1.0, False], DOWN, ["tick", 500], ["add", 0.8, True],
                          DOWN, ["snap"], ["tick", 600], ["snap"]])
        mid, done = snaps
        self.assertEqual(mid["v"][1]["log"], [])                             # never touched
        self.assertEqual(mid["v"][2]["volume"], 0)
        self.assertGreater(mid["v"][0]["volume"], 0)                         # the first ramp went on
        self.assertEqual([v["volume"] for v in done["v"]], [0.5, 1.0, 0.8])
        self.assertEqual([v["muted"] for v in done["v"]], [False, False, False])
        self.assertEqual(done["timers"], 0)

    def test_a_video_that_left_the_page_mid_ramp_is_harmless(self):
        snaps = run_page([["add", 0.7, True], DOWN, ["tick", 200], ["drop", 0], ["add", 0.4, False], UP,
                          ["snap"], DOWN, ["tick", 1100], ["snap"]])
        self.assertEqual(snaps[0]["v"][0]["volume"], 0.4)
        self.assertEqual((snaps[1]["v"][0]["volume"], snaps[1]["v"][0]["muted"]), (0.4, False))
        self.assertEqual(snaps[1]["timers"], 0)

    def test_no_video_no_timer(self):
        snaps = run_page([DOWN, ["snap"], UP, ["snap"]])
        self.assertEqual([s["timers"] for s in snaps], [0, 0])


if __name__ == "__main__":
    unittest.main()
