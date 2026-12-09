import os
import random
import tempfile
import unittest

from adswap import coverfx as fx


class CoverFx(unittest.TestCase):
    def test_list_images(self):
        with tempfile.TemporaryDirectory() as d:
            for f in ("b.jpg", "a.PNG", "notes.txt", ".hidden.jpg"):
                open(os.path.join(d, f), "w").close()
            self.assertEqual([os.path.basename(p) for p in fx.list_images(d)], ["a.PNG", "b.jpg"])
            self.assertEqual(fx.list_images(os.path.join(d, "b.jpg")), [os.path.join(d, "b.jpg")])
            self.assertEqual(fx.list_images(os.path.join(d, "nope")), [])

    def test_cycle_every_image_once_and_no_repeat_in_a_row(self):
        c = fx.ImageCycle(list("abcd"), rng=random.Random(1))
        seq = [c.next() for _ in range(40)]
        for i in range(0, 40, 4):
            self.assertEqual(sorted(seq[i:i + 4]), list("abcd"))
        self.assertTrue(all(x != y for x, y in zip(seq, seq[1:])))
        self.assertEqual(fx.ImageCycle(["x"]).next(), "x")
        with self.assertRaises(ValueError):
            fx.ImageCycle([])

    def test_fader(self):
        f = fx.Fader(fade_in=0.4, fade_out=0.8)
        self.assertEqual(f.value(0), 0.0)
        f.set(True, 10.0)
        self.assertAlmostEqual(f.value(10.2), 0.5)
        self.assertEqual(f.value(10.4), 1.0)
        self.assertTrue(f.done(10.4))
        f.set(False, 11.0)
        self.assertAlmostEqual(f.value(11.4), 0.5)
        f.set(True, 11.4)                       # reversed halfway: half the fade-in left
        self.assertFalse(f.done(11.5))
        self.assertTrue(f.done(11.61))
        self.assertEqual(f.value(11.61), 1.0)

    def test_layout_and_text(self):
        x, y, w, h = fx.peek_rect(1920, 1080)
        self.assertEqual((w, h), (537, 302))
        self.assertTrue(x + w < 1920 and y > 0)
        self.assertEqual(fx.caption(83.7), "ad break 1:23")
        self.assertIn("ad 93%", fx.train_line({"p_ad": 0.93}))
        self.assertNotIn("%", fx.train_line(None))
        self.assertTrue(fx.peek_fresh(100.0, 103.0))
        self.assertFalse(fx.peek_fresh(100.0, 120.0))
        self.assertFalse(fx.peek_fresh(None, 1.0))

    def test_unsure_and_thresholds(self):
        self.assertEqual(fx.thresholds(None), (0.6, 0.3))
        self.assertEqual(fx.thresholds({"enter": 0.7, "leave": 0.2}), (0.7, 0.2))
        self.assertTrue(fx.unsure({"p_ad": 0.45}))
        self.assertFalse(fx.unsure({"p_ad": 0.95, "p_frame": [0.05, 0.05, 0.9]}))
        self.assertTrue(fx.unsure({"p_ad": 0.95, "p_frame": [0.8, 0.1, 0.1]}))   # frame says game, filter holds
        self.assertFalse(fx.unsure({}))
        self.assertIn("unsure", fx.train_line({"p_ad": 0.45}))


if __name__ == "__main__":
    unittest.main()
