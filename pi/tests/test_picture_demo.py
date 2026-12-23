"""skipper picture and skipper demo."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from adswap import demo, picture

try:
    import cv2
except ImportError:
    cv2 = None


@unittest.skipUnless(cv2, "opencv not installed")
class PictureTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.box = Path(t.name)
        (self.box / "assets").mkdir()
        for f in ("nature.jpg", "default-cover.jpg"):
            cv2.imwrite(str(self.box / "assets" / f), np.zeros((9, 16, 3), np.uint8))

    def test_any_shape_fills_the_screen(self):
        for h, w in ((4000, 3000), (300, 4000), (1080, 1920), (50, 50)):
            self.assertEqual(picture.fit(np.zeros((h, w, 3), np.uint8)).shape, (1080, 1920, 3))

    def test_set_and_back_to_default(self):
        src = self.box / "dog.png"
        cv2.imwrite(str(src), np.full((900, 400, 3), 200, np.uint8))
        self.assertTrue(picture.is_default(self.box))
        picture.set_picture(src, self.box)
        self.assertFalse(picture.is_default(self.box))
        self.assertEqual(cv2.imread(str(self.box / "assets/nature.jpg")).shape, (1080, 1920, 3))
        picture.set_default(self.box)
        self.assertTrue(picture.is_default(self.box))

    def test_a_bad_file_keeps_the_old_picture(self):
        bad = self.box / "photo.heic"
        bad.write_text("not a picture")
        with self.assertRaisesRegex(ValueError, "JPG"):
            picture.set_picture(bad, self.box)
        with self.assertRaisesRegex(ValueError, "no file"):
            picture.set_picture(self.box / "nope.jpg", self.box)
        self.assertTrue(picture.is_default(self.box))


class DemoTests(unittest.TestCase):
    def cover(self, ok=True):
        calls = self.calls = []

        class C:
            def __init__(self, image):
                calls.append(image)

            def to_pi(self):
                calls.append("up")
                return ok, 0

            def close(self):
                calls.append("closed")
        return C

    def test_goes_up_and_comes_down(self):
        demo.run("x.jpg", 3, cover=self.cover(), sleep=lambda s: self.calls.append(s), out=lambda s: None)
        self.assertEqual(self.calls, ["x.jpg", "up", 3, "closed"])

    def test_always_comes_down(self):
        def ctrl_c(_):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            demo.run("x.jpg", 3, cover=self.cover(), sleep=ctrl_c, out=lambda s: None)
        self.assertEqual(self.calls[-1], "closed")
        with self.assertRaises(RuntimeError):
            demo.run("x.jpg", 3, cover=self.cover(ok=False), sleep=lambda s: None, out=lambda s: None)
        self.assertEqual(self.calls[-1], "closed")


if __name__ == "__main__":
    unittest.main()
