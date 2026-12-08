# pi bench: the real pi measurement for clip fp32 vs int8

`tools/pi_bench.py` is the last gate before shipping clip on the pi (docs/clip-int8.md, docs/product-routes.md section 9/10): mac numbers say
dynamic int8 clip is 352 -> 96 MB, cosine 0.990, 1.6-1.7x faster; fp32 clip was ~240 ms/frame on the pi. this measures it on the box.
tools only, nothing in `pi/adswap/` changes. it is short (about 3 min), nice'd, 2 threads, and safe to abort (Ctrl-C writes what it has).

## run it (between collector games)

```
# mac
ssh pi@<pi> 'mkdir -p ~/bench/model'
scp tools/pi_bench.py pi@<pi>:~/bench/
scp -r pi/adswap pi@<pi>:~/bench/          # optional: exact preprocessing (needs opencv on the pi); otherwise a numpy approximation, flagged in the output
scp model/mobilenet_v3_small.onnx model/clip_vitb32.onnx model/clip_vitb32_int8.onnx pi@<pi>:~/bench/model/

# pi
cd ~/bench
python3 pi_bench.py --dry-run                       # checks files + modules, shows the plan, loads nothing
python3 pi_bench.py                                 # synthetic frames
python3 pi_bench.py --frames ~/some_saved_frames    # or a folder of real jpgs (recommended; any 40 or so)
```

useful flags: `--threads 2` (default), `--n 120`, `--max-s 60` (cap per config), `--period 0.5` (s between frames), `--max-temp 80`, `--out pi_bench.json`.
order is mobilenet alone, then +clip int8, then +clip fp32 (cheapest first). a missing clip file just skips that config.

## read the result

the printed verdict, e.g. `int8 clip fits the 1 s budget with 62% headroom at 58.0 C`:

- **headroom** = 1 - p99 latency / 1000 ms. **fits** = at most 1% of ticks over 1000 ms *and* p99 under 1000 ms. "does NOT fit" lists the numbers.
- latency is the whole per-frame work (squash + jpeg + preprocess + inference), the same work the live loop does, per config.
- the speed-up line compares p50; the bar is >= 1.5x (docs/clip-int8.md). accuracy is separate (tools/compare_clip_int8.py).
- "about N% of one core at 1 fps": process cpu per frame projected to one frame per second; the pi has 4 cores. `system_cpu_pct` in the json is the whole machine during the run, so the Chromium collector shows up there. if it is high before you start, the numbers are pessimistic.
- json: per config p50/p90/p99/max, `over_budget_frac`, `cpu_*`, `rss_mb` (`rss_peak_mb_so_far` is the process peak and only grows across configs), `temp_start/end/max_c`, `aborted` if stopped early. `throttled_at_start` is `vcgencmd get_throttled` (0x0 = fine).
- if `preprocessing` says approximate, timings are a bit optimistic; copy `pi/adswap` and make sure opencv is installed for exact numbers.
- stop conditions: `--max-s` per config, `--max-temp` (aborts the whole run), Ctrl-C.
- if int8 shows no speed-up, check the onnxruntime aarch64 build (dotprod kernels), see docs/clip-int8.md.

tests: `python -m unittest discover -s tools/tests` (stats and verdict logic with fake timings).
