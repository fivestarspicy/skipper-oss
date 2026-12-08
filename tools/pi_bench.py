"""pi_bench: one-command speed + CPU check of the clip encoder on the pi, fp32 vs int8. run it ON the pi.

question it answers: does mobilenet + clip (int8, or fp32) fit the 1 s per-frame budget of the live loop, with how much headroom,
how hot does the pi get, and how much cpu / memory does it take. tools only: nothing in pi/adswap/ is changed or imported for
its behavior (only its preprocessing functions are reused, so the timings include the real squash / jpeg / resize work).

how to run (about 3 min, the owner can do it between collector games; it is nice'd, 2 threads, and safe to abort):

  # on the mac: copy the tool, the pi preprocessing and the models (see docs/pi-bench.md)
  ssh pi@<pi> 'mkdir -p ~/bench'
  scp tools/pi_bench.py pi@<pi>:~/bench/
  scp -r pi/adswap pi@<pi>:~/bench/            # optional: exact preprocessing; without it a numpy-only approximation is used
  scp model/mobilenet_v3_small.onnx model/clip_vitb32.onnx model/clip_vitb32_int8.onnx pi@<pi>:~/bench/model/

  # on the pi: look first (loads nothing), then run
  cd ~/bench
  python3 pi_bench.py --dry-run
  python3 pi_bench.py --frames ~/some_saved_frames        # a folder of jpgs; omit it to use a synthetic set
  # Ctrl-C at any time: it stops cleanly and still writes + prints what it has.

how to read the result: the last lines are a plain-english verdict, e.g.
  "int8 clip fits the 1 s budget with 62% headroom at 58.0 C"  (headroom = 1 - p99 latency / budget; "fits" = <=1% of ticks over budget)
or "int8 clip does NOT fit ...". the full numbers are in pi_bench.json (path with --out): per config (mobilenet, mobilenet+clip fp32,
mobilenet+clip int8) latency p50/p90/p99 in ms for the whole per-frame work (squash + preprocess + inference), fraction of ticks over
the 1000 ms budget, process cpu% during the run and projected at 1 fps, system-wide cpu% (the collector's chromium shows up here),
rss, and temperature before/after/max. int8 is acceptable on speed if its p50 is >= 1.5x faster than fp32 (docs/clip-int8.md); the
accuracy side is tools/compare_clip_int8.py.

low impact: os.nice(10), --threads 2 (onnxruntime intra-op threads, cv2 threads too), each config capped at --max-s 60 s of paced
work, configs run cheapest first (mobilenet, int8, fp32), the whole run aborts if the soc reaches --max-temp (80 C) or any config
does. frames are paced at --period seconds (default 0.5 s, i.e. 2 fps so 120 frames fit in 60 s); the 1 s budget is fixed, so the
pace does not change the over-budget fraction, and cpu at 1 fps is projected from cpu ms per frame.

needs: python3, onnxruntime, numpy; opencv / pillow optional (jpg loading, exact preprocessing). stdlib-only otherwise, so the stats
and verdict logic (tools/tests/test_pi_bench.py) run anywhere.
"""
import argparse
import gc
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BUDGET_MS = 1000.0
OK_FRAC = 0.01  # "fits" = at most 1% of ticks over budget
SPEEDUP_BAR = 1.5  # docs/clip-int8.md accept bar
CONFIGS = ["mobilenet", "int8", "fp32"]  # cheapest first, so an abort keeps the useful numbers
LABELS = {"mobilenet": "mobilenet alone", "fp32": "mobilenet+clip fp32", "int8": "mobilenet+clip int8"}
HERE = Path(__file__).resolve().parent

STOP = False


# ---------- pure logic (tested with fake timings) ----------

def percentile(xs, q):
    """linear-interpolation percentile, q in [0, 100]; no numpy."""
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = (len(s) - 1) * q / 100.0
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def summarize(lat_ms, budget_ms=BUDGET_MS):
    """latency stats for one config. over_budget_frac = share of ticks slower than the budget (a 1 fps loop falls behind on those)."""
    n = len(lat_ms)
    if n == 0:
        return {"n": 0}
    return {
        "n": n,
        "mean_ms": sum(lat_ms) / n,
        "p50_ms": percentile(lat_ms, 50),
        "p90_ms": percentile(lat_ms, 90),
        "p99_ms": percentile(lat_ms, 99),
        "max_ms": max(lat_ms),
        "over_budget_frac": sum(1 for x in lat_ms if x > budget_ms) / n,
    }


def fits(stats, budget_ms=BUDGET_MS, ok_frac=OK_FRAC):
    return stats.get("n", 0) > 0 and stats["over_budget_frac"] <= ok_frac and stats["p99_ms"] < budget_ms


def headroom_pct(stats, budget_ms=BUDGET_MS):
    return 100.0 * (1.0 - stats["p99_ms"] / budget_ms)


def _temp_txt(r):
    t = r.get("temp_max_c")
    return f" at {t:.1f} C" if t is not None else " (temperature not available)"


def verdict(results, budget_ms=BUDGET_MS, ok_frac=OK_FRAC):
    """results: {config: summary dict (+ temp_max_c, cpu_pct_at_1fps, aborted)}. returns a list of plain-english lines."""
    lines = []
    have = {k: v for k, v in results.items() if v.get("n", 0) > 0}
    bud = f"{budget_ms / 1000:g} s budget"
    for k in ("int8", "fp32"):
        r = have.get(k)
        if r is None:
            lines.append(f"{k} clip: not measured." if k not in results else f"{k} clip: no frames finished (aborted early).")
            continue
        h = headroom_pct(r, budget_ms)
        if fits(r, budget_ms, ok_frac):
            lines.append(f"{k} clip fits the {bud} with {h:.0f}% headroom{_temp_txt(r)}"
                         f" (p50 {r['p50_ms']:.0f} ms, p99 {r['p99_ms']:.0f} ms, {100 * r['over_budget_frac']:.1f}% of ticks over).")
        else:
            lines.append(f"{k} clip does NOT fit the {bud}: p99 {r['p99_ms']:.0f} ms, {100 * r['over_budget_frac']:.1f}% of ticks over{_temp_txt(r)}.")
        if r.get("partial"):
            lines[-1] += f" (partial: only {r['n']} frames before the run was stopped)"
    if "int8" in have and "fp32" in have:
        sp = have["fp32"]["p50_ms"] / have["int8"]["p50_ms"]
        lines.append(f"int8 is {sp:.2f}x faster than fp32 at p50 ({have['int8']['p50_ms']:.0f} vs {have['fp32']['p50_ms']:.0f} ms) - "
                     + ("meets" if sp >= SPEEDUP_BAR else "misses") + f" the {SPEEDUP_BAR}x bar.")
    best = have.get("int8") or have.get("fp32")
    if best is not None and best.get("cpu_pct_at_1fps") is not None:
        extra = ""
        if "mobilenet" in have and best is not have["mobilenet"]:
            extra = f" (mobilenet alone: {have['mobilenet']['cpu_pct_at_1fps']:.0f}%)"
        lines.append(f"at 1 fps the {'int8' if best is have.get('int8') else 'fp32'} pipeline would use about "
                     f"{best['cpu_pct_at_1fps']:.0f}% of one core{extra}; the pi has 4.")
    for k, r in results.items():
        if r.get("aborted"):
            lines.append(f"note: {k} stopped early: {r['aborted']}.")
    if not have:
        lines.append("no config produced timings.")
    return lines


# ---------- system probes (pi only; every one degrades to None) ----------

def read_temp_c():
    try:
        out = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True, timeout=2).stdout
        return float(out.split("=")[1].split("'")[0])
    except Exception:
        pass
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000.0
    except Exception:
        return None


def read_throttled():
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2).stdout
        return out.strip().split("=")[1]
    except Exception:
        return None


def rss_mb():
    """(VmRSS, VmHWM) in MB from /proc/self/status. hwm is the process-lifetime peak, so it only grows across configs."""
    try:
        d = {}
        for ln in Path("/proc/self/status").read_text().splitlines():
            if ln.startswith(("VmRSS:", "VmHWM:")):
                d[ln.split(":")[0]] = int(ln.split()[1]) / 1024.0
        return d.get("VmRSS"), d.get("VmHWM")
    except Exception:
        return None, None


def sys_cpu():
    """(busy jiffies, total jiffies) of the whole machine from /proc/stat."""
    try:
        v = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return sum(v) - idle, sum(v)
    except Exception:
        return None


# ---------- frames + preprocessing ----------

def list_frames(d):
    return sorted(p for p in Path(d).rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png"))


def load_frames(d, keep=40):
    """up to `keep` evenly spaced frames from a folder as BGR uint8 arrays (cv2 or pillow)."""
    import numpy as np
    files = list_frames(d)
    if not files:
        raise SystemExit(f"no jpg/png frames under {d}")
    idx = np.linspace(0, len(files) - 1, min(keep, len(files))).astype(int)
    out = []
    try:
        import cv2
        for i in idx:
            im = cv2.imread(str(files[i]), cv2.IMREAD_COLOR)
            if im is not None:
                out.append(im)
    except ImportError:
        from PIL import Image
        for i in idx:
            out.append(np.asarray(Image.open(files[i]).convert("RGB"))[:, :, ::-1].copy())
    if not out:
        raise SystemExit(f"could not decode any frame under {d}")
    return out


def synthetic_frames(n=8, h=360, w=640, seed=0):
    """small deterministic stand-in for tv frames (gradients, a few boxes, noise). timing only: the content does not change cost."""
    import numpy as np
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        yy, xx = np.mgrid[0:h, 0:w]
        img = np.stack([(xx * 255 // w + i * 20) % 256, (yy * 255 // h) % 256, ((xx + yy) * 255 // (w + h) + i * 40) % 256], -1).astype(np.uint8)
        for _ in range(5):
            y, x = int(rng.integers(0, h - 60)), int(rng.integers(0, w - 80))
            img[y:y + 60, x:x + 80] = rng.integers(0, 256, 3, dtype=np.uint8)
        img = np.clip(img.astype(np.int16) + rng.integers(-12, 13, img.shape), 0, 255).astype(np.uint8)
        out.append(img)
    return out


class Prep:
    """the pi's own preprocessing (adswap.live squash / mobilenet_input / clip_input) when opencv + the adswap package are next to us,
    else a numpy-only approximation (nearest-neighbour resize, no jpeg round trip): cheaper than the real thing, so its timings
    are optimistic. `exact` says which one you got."""

    def __init__(self, threads):
        self.exact = False
        self.note = "approximate preprocessing (no opencv / adswap package): timings optimistic"
        try:
            import cv2
            cv2.setNumThreads(threads)
            sys.path.insert(0, str(HERE))
            sys.path.insert(0, str(HERE.parent / "pi"))
            from adswap import live
            self.squash, self.mob, self.clip = live.squash, live.mobilenet_input, live.clip_input
            self.exact, self.note = True, "exact pi preprocessing (adswap.live)"
        except Exception:
            self.squash, self.mob, self.clip = self._squash, self._mob, self._clip

    @staticmethod
    def _squash(f):
        import numpy as np
        h, w = f.shape[:2]
        return f[np.arange(224) * h // 224][:, np.arange(224) * w // 224]

    @staticmethod
    def _mob(img):
        import numpy as np
        return np.ascontiguousarray((img[:, :, ::-1].astype(np.float32) / 255.0).transpose(2, 0, 1)[None])

    _clip = _mob


# ---------- measurement ----------

def make_session(path, threads):
    import onnxruntime as ort
    o = ort.SessionOptions()
    o.intra_op_num_threads = threads
    o.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])


def run_config(name, sessions, prep, frames, a):
    """paced loop: one frame per --period s, at most --n frames and --max-s seconds. returns a result dict."""
    mob = sessions["mobilenet"]
    mob_in = mob.get_inputs()[0].name
    clip = sessions.get("clip")
    clip_in = clip.get_inputs()[0].name if clip else None

    def one(frame):
        img = prep.squash(frame)
        mob.run(None, {mob_in: prep.mob(img)})
        if clip:
            clip.run(None, {clip_in: prep.clip(img)})

    for i in range(3):  # warmup, not counted
        one(frames[i % len(frames)])
    lat, aborted = [], None
    t_start, temp0 = time.monotonic(), read_temp_c()
    cpu0, sys0, temp_max = time.process_time(), sys_cpu(), temp0
    next_t = t_start
    while len(lat) < a.n and not STOP:
        now = time.monotonic()
        if now - t_start >= a.max_s:
            aborted = f"hit the {a.max_s:g} s cap after {len(lat)} frames" if len(lat) < a.n else None
            break
        if now < next_t:
            time.sleep(min(next_t - now, 0.05))
            continue
        t0 = time.perf_counter()
        one(frames[len(lat) % len(frames)])
        lat.append((time.perf_counter() - t0) * 1e3)
        next_t = max(next_t + a.period, time.monotonic() - a.period)  # an overrun does not trigger a burst afterwards
        if len(lat) % 10 == 0:
            t = read_temp_c()
            if t is not None:
                temp_max = max(temp_max or t, t)
                if t >= a.max_temp:
                    aborted = f"soc reached {t:.1f} C (>= --max-temp {a.max_temp:g})"
                    break
    if STOP and not aborted:
        aborted = "interrupted (Ctrl-C)"
    wall = time.monotonic() - t_start
    cpu = time.process_time() - cpu0
    s1 = sys_cpu()
    temp1 = read_temp_c()
    if temp1 is not None:
        temp_max = max(temp_max or temp1, temp1)
    res = summarize(lat)
    res.update(label=LABELS[name], wall_s=wall, aborted=aborted, partial=bool(aborted and len(lat) < a.n))
    if lat:
        res["cpu_ms_per_frame"] = 1e3 * cpu / len(lat)
        res["cpu_pct_measured"] = 100.0 * cpu / wall if wall else None  # of one core, at the bench pace
        res["cpu_pct_at_1fps"] = 100.0 * (cpu / len(lat)) / 1.0       # of one core, if one frame per second
    if sys0 and s1 and s1[1] > sys0[1]:
        res["system_cpu_pct"] = 100.0 * (s1[0] - sys0[0]) / (s1[1] - sys0[1])  # all cores, whole machine, includes the collector
    res["rss_mb"], res["rss_peak_mb_so_far"] = rss_mb()
    res.update(temp_start_c=temp0, temp_end_c=temp1, temp_max_c=temp_max)
    return res


def plan(a):
    """which configs can run, from the files present. returns (list of (name, clip_path or None), problems)."""
    problems, todo = [], []
    if not Path(a.mobilenet).is_file():
        problems.append(f"mobilenet onnx not found: {a.mobilenet}")
        return todo, problems
    for name in CONFIGS:
        if name == "mobilenet":
            todo.append((name, None))
        else:
            p = Path(a.int8 if name == "int8" else a.fp32)
            if p.is_file():
                todo.append((name, p))
            else:
                problems.append(f"{name} clip onnx not found: {p} (that config will be skipped)")
    return todo, problems


def main(argv=None):
    global STOP
    ap = argparse.ArgumentParser(description="pi speed + cpu check: mobilenet alone vs +clip fp32 vs +clip int8 (run on the pi)")
    ap.add_argument("--mobilenet", default="model/mobilenet_v3_small.onnx")
    ap.add_argument("--fp32", default="model/clip_vitb32.onnx", help="fp32 clip onnx")
    ap.add_argument("--int8", default="model/clip_vitb32_int8.onnx", help="int8 clip onnx (tools/quantize_clip.py)")
    ap.add_argument("--frames", help="folder of saved frames (jpg/png, searched recursively); default: a small synthetic set")
    ap.add_argument("--n", type=int, default=120, help="frames per config (default 120)")
    ap.add_argument("--max-s", type=float, default=60.0, help="wall-clock cap per config in seconds (default 60)")
    ap.add_argument("--period", type=float, default=0.5, help="seconds between frames (default 0.5; the budget stays 1 s)")
    ap.add_argument("--threads", type=int, default=2, help="onnxruntime / cv2 threads (default 2)")
    ap.add_argument("--max-temp", type=float, default=80.0, help="abort when the soc reaches this many C (default 80)")
    ap.add_argument("--budget-ms", type=float, default=BUDGET_MS)
    ap.add_argument("--out", default="pi_bench.json")
    ap.add_argument("--dry-run", action="store_true", help="check files and print the plan; loads no model")
    a = ap.parse_args(argv)

    todo, problems = plan(a)
    n_frames = len(list_frames(a.frames)) if a.frames and Path(a.frames).is_dir() else None
    if a.frames and not n_frames:
        problems.append(f"no jpg/png frames under {a.frames}")
    if a.dry_run:
        print("pi_bench plan (dry run, nothing loaded):")
        print(f"  frames: {'%d files in %s' % (n_frames, a.frames) if n_frames else 'synthetic set (8 frames, 360x640)'}")
        print(f"  per config: {a.n} frames, one every {a.period:g} s, cap {a.max_s:g} s, budget {a.budget_ms:g} ms, {a.threads} threads, nice 10")
        for name, p in todo:
            print(f"  run: {LABELS[name]:22s} {('+ ' + str(p)) if p else ''}")
        est = len(todo) * min(a.max_s, a.n * a.period)
        print(f"  longest case: ~{est:.0f} s of paced work plus model loading; abort with Ctrl-C (writes partial {a.out})")
        for mod in ("numpy", "onnxruntime", "cv2", "PIL"):
            try:
                __import__(mod)
                ok = "ok"
            except ImportError:
                ok = "missing (REQUIRED)" if mod in ("numpy", "onnxruntime") else "missing (optional)"
            print(f"  python module {mod}: {ok}")
        print(f"  temperature now: {read_temp_c()} C; throttled flags: {read_throttled()}")
        for p in problems:
            print("  problem:", p)
        return 1 if (not todo or (a.frames and not n_frames)) else 0
    if not todo or (a.frames and not n_frames):
        for p in problems:
            print("error:", p, file=sys.stderr)
        return 1
    for p in problems:
        print("warning:", p)

    try:
        os.nice(10)
    except Exception:
        pass
    signal.signal(signal.SIGINT, lambda *_: globals().__setitem__("STOP", True))
    signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__("STOP", True))

    prep = Prep(a.threads)
    frames = load_frames(a.frames) if a.frames else synthetic_frames()
    print(f"{len(frames)} frames, {prep.note}, {a.threads} threads, temp {read_temp_c()} C", flush=True)

    out = {"args": vars(a), "preprocessing": prep.note, "exact_preprocessing": prep.exact, "temp_c_at_start": read_temp_c(),
           "throttled_at_start": read_throttled(), "cpu_count": os.cpu_count(), "configs": {}}

    def save():
        out["verdict"] = verdict(out["configs"], a.budget_ms)
        Path(a.out).write_text(json.dumps(out, indent=1))

    for name, clip_path in todo:
        if STOP:
            break
        print(f"[{LABELS[name]}] loading...", flush=True)
        sessions = {"mobilenet": make_session(a.mobilenet, a.threads)}
        if clip_path:
            sessions["clip"] = make_session(clip_path, a.threads)
        res = run_config(name, sessions, prep, frames, a)
        out["configs"][name] = res
        if res.get("n"):
            print(f"[{LABELS[name]}] n={res['n']} p50 {res['p50_ms']:.0f} p90 {res['p90_ms']:.0f} p99 {res['p99_ms']:.0f} ms, "
                  f"{100 * res['over_budget_frac']:.1f}% over budget, temp max {res['temp_max_c']} C", flush=True)
        del sessions
        gc.collect()
        save()
        if res.get("aborted") and "soc reached" in res["aborted"]:
            break
    save()
    print()
    for ln in out["verdict"]:
        print(ln)
    print(f"\nwrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
