import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pi_bench as B  # noqa: E402


def cfg(lats, **kw):
    r = B.summarize(lats)
    r.update(temp_max_c=58.0, cpu_pct_at_1fps=12.0)
    r.update(kw)
    return r


class Stats(unittest.TestCase):
    def test_percentiles(self):
        xs = list(range(1, 101))
        self.assertAlmostEqual(B.percentile(xs, 50), 50.5)
        self.assertAlmostEqual(B.percentile(xs, 99), 99.01)
        self.assertEqual(B.percentile([7], 90), 7)
        self.assertTrue(B.percentile([], 50) != B.percentile([], 50))  # nan

    def test_summarize_over_budget(self):
        s = B.summarize([100.0] * 98 + [1500.0, 2000.0])
        self.assertEqual(s["n"], 100)
        self.assertAlmostEqual(s["over_budget_frac"], 0.02)
        self.assertEqual(s["max_ms"], 2000.0)
        self.assertEqual(B.summarize([])["n"], 0)

    def test_fits_and_headroom(self):
        ok = B.summarize([300.0] * 100)
        self.assertTrue(B.fits(ok))
        self.assertAlmostEqual(B.headroom_pct(ok), 70.0)
        self.assertFalse(B.fits(B.summarize([300.0] * 90 + [1200.0] * 10)))
        self.assertFalse(B.fits(B.summarize([])))


class Verdict(unittest.TestCase):
    def test_int8_fits(self):
        v = B.verdict({"mobilenet": cfg([30.0] * 50), "int8": cfg([150.0] * 100), "fp32": cfg([300.0] * 100)})
        self.assertIn("int8 clip fits the 1 s budget with 85% headroom at 58.0 C", v[0])
        self.assertTrue(any("2.00x faster" in x and "meets" in x for x in v))

    def test_int8_too_slow_and_misses_bar(self):
        v = B.verdict({"int8": cfg([1100.0] * 100), "fp32": cfg([1200.0] * 100)})
        self.assertIn("int8 clip does NOT fit", v[0])
        self.assertTrue(any("misses" in x for x in v))

    def test_missing_and_aborted(self):
        v = B.verdict({"mobilenet": cfg([30.0] * 10), "int8": {"n": 0, "aborted": "interrupted (Ctrl-C)"}})
        self.assertTrue(any("int8 clip: no frames finished" in x for x in v))
        self.assertTrue(any("fp32 clip: not measured" in x for x in v))
        self.assertTrue(any("stopped early" in x for x in v))
        self.assertEqual(B.verdict({}), ["int8 clip: not measured.", "fp32 clip: not measured.", "no config produced timings."])

    def test_no_temperature(self):
        v = B.verdict({"int8": cfg([100.0] * 20, temp_max_c=None)})
        self.assertIn("temperature not available", v[0])


class Plan(unittest.TestCase):
    def test_plan_skips_missing_clip(self):
        with tempfile.TemporaryDirectory() as d:
            m = os.path.join(d, "m.onnx")
            open(m, "w").close()
            a = type("A", (), dict(mobilenet=m, fp32=os.path.join(d, "no.onnx"), int8=m))()
            todo, problems = B.plan(a)
            self.assertEqual([n for n, _ in todo], ["mobilenet", "int8"])
            self.assertEqual(len(problems), 1)
            a.mobilenet = os.path.join(d, "gone.onnx")
            self.assertEqual(B.plan(a)[0], [])

    def test_dry_run_loads_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            m = os.path.join(d, "m.onnx")
            open(m, "w").close()
            self.assertEqual(B.main(["--dry-run", "--mobilenet", m, "--fp32", m, "--int8", m]), 0)
            self.assertEqual(B.main(["--dry-run", "--mobilenet", os.path.join(d, "x")]), 1)


if __name__ == "__main__":
    unittest.main()
