import os
import tempfile
import unittest

import numpy as np

from adswap.live import (Actuator, Extractor, FusedExtractor, Pipeline, Ticker, clip_input, make_state_machine, preprocess,
                         preprocess_clip, run, video_frames)
from adswap.state import BREAK, GAME
from tests.test_detector import AD, GAME as G, frame, make_detector


class TickerTests(unittest.TestCase):
    def test_one_fps_ticks_on_every_frame(self):
        tk = Ticker(1.0)
        out = [tk.add(float(t), np.full(3, t)) for t in range(4)]
        self.assertEqual([len(o) for o in out], [1, 1, 1, 1])
        self.assertEqual([o[0][0] for o in out], [0.0, 1.0, 2.0, 3.0])

    def test_two_fps_averages_the_two_frames_of_a_second(self):
        tk = Ticker(2.0)
        self.assertEqual(tk.add(0.0, np.array([0.0, 2.0])), [])
        (t, feat), = tk.add(0.5, np.array([2.0, 4.0]))
        self.assertEqual(t, 0.5)
        np.testing.assert_allclose(feat, [1.0, 3.0])

    def test_a_missing_frame_flushes_when_the_next_second_starts(self):
        tk = Ticker(2.0)
        self.assertEqual(tk.add(0.0, np.array([4.0])), [])
        out = tk.add(1.1, np.array([8.0]))  # the 0.5s frame never came
        self.assertEqual(len(out), 1)
        np.testing.assert_allclose(out[0][1], [4.0])
        (t, feat), = tk.add(1.6, np.array([6.0]))
        np.testing.assert_allclose(feat, [7.0])

    def test_fractional_fps_still_makes_one_tick_per_second(self):
        tk = Ticker(1.5)  # rounds to 2 frames/s
        ticks = []
        for i in range(30):
            ticks += tk.add(i / 1.5, np.zeros(1))
        self.assertAlmostEqual(len(ticks), 20, delta=2)


class PipelineTests(unittest.TestCase):
    def drive(self, seq, fps=1.0, **sm):
        pipe = Pipeline(make_detector(), fps, make_state_machine(**sm))
        ticks = []
        per_sec = round(fps)
        for i, c in enumerate(seq):  # seq has one class per second
            for k in range(per_sec):
                ticks += pipe.add(i + k / per_sec, frame(c))
        return ticks

    def test_state_follows_the_detector_without_extra_delay(self):
        ticks = self.drive([G] * 60 + [AD] * 60 + [G] * 60)
        for k in ticks:
            self.assertEqual(k.state, BREAK if k.hide else GAME)
        self.assertEqual([k.state for k in ticks if k.changed], [BREAK, GAME])

    def test_exit_delay_holds_the_break_longer(self):
        base = self.drive([G] * 60 + [AD] * 60 + [G] * 60)
        held = self.drive([G] * 60 + [AD] * 60 + [G] * 60, exit_delay=4.0)
        t_off = lambda ks: next(k.t for k in ks if k.t > 100 and k.state == GAME)
        self.assertAlmostEqual(t_off(held), t_off(base) + 4.0)

    def test_enter_delay_holds_the_break_back(self):
        base = self.drive([G] * 60 + [AD] * 60)
        held = self.drive([G] * 60 + [AD] * 60, enter_delay=3.0)
        t_on = lambda ks: next(k.t for k in ks if k.state == BREAK)
        self.assertAlmostEqual(t_on(held), t_on(base) + 3.0)

    def test_two_fps_gives_one_decision_per_second_at_the_same_time_as_one_fps(self):
        one = self.drive([G] * 60 + [AD] * 40, fps=1.0)
        two = self.drive([G] * 60 + [AD] * 40, fps=2.0)
        self.assertEqual(len(one), len(two))
        self.assertEqual([k.hide for k in one], [k.hide for k in two])

    def test_state_is_kept_across_a_gap_in_frames(self):
        pipe = Pipeline(make_detector(), 1.0)
        for t in range(60):
            pipe.add(float(t), frame(G))
        for t in range(60, 90):
            pipe.add(float(t), frame(AD))
        self.assertEqual(pipe.state, BREAK)
        # the camera drops for 10 minutes: no frames, no ticks, so no change (and no reset)
        k, = pipe.add(700.0, frame(AD))
        self.assertEqual(k.state, BREAK)


class RunTests(unittest.TestCase):
    def test_logs_every_tick_and_marks_changes_dry_run(self):
        frames = [(float(i), c) for i, c in enumerate([G] * 40 + [AD] * 40 + [G] * 40)]
        calls = []
        act = Actuator(lambda: calls.append("pi") or (True, 0.1), lambda: calls.append("tv") or (True, 0.1))
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(frames, frame, Pipeline(make_detector(), 1.0), act, dry_run=True)
        lines = [m for m in cm.output if "frame GAME=" in m]
        self.assertEqual(len(lines), 120)
        self.assertEqual(sum("<-- BREAK" in m for m in lines), 1)
        self.assertEqual(sum("<-- GAME" in m for m in lines), 1)
        self.assertEqual(sum("DRY RUN: would" in m for m in cm.output), 2)
        self.assertEqual(calls, [])  # dry run never touches cec
        self.assertIn("done:", cm.output[-1])

    def test_live_calls_cec_once_per_change(self):
        frames = [(float(i), c) for i, c in enumerate([G] * 40 + [AD] * 40 + [G] * 40)]
        calls = []
        act = Actuator(lambda: calls.append("pi") or (True, 0.1), lambda: calls.append("tv") or (True, 0.1))
        with self.assertLogs("adswap.live", "INFO") as cm:
            run(frames, frame, Pipeline(make_detector(), 1.0), act, dry_run=False)
        self.assertEqual(calls, ["pi", "tv"])
        self.assertEqual(sum("cec to_pi ok" in m or "cec to_tv ok" in m for m in cm.output), 2)


class ActuatorTests(unittest.TestCase):
    def make(self, results=None):
        calls = []
        results = iter(results or [])

        def cmd(name):
            def f():
                calls.append(name)
                return next(results, (True, 0.1))
            return f
        return Actuator(cmd("pi"), cmd("tv"), retry_s=5.0), calls

    def test_nothing_sent_at_startup_or_while_state_unchanged(self):
        act, calls = self.make()
        for t in range(10):
            self.assertIsNone(act.apply(GAME, t))
        self.assertEqual(calls, [])

    def test_state_changes_call_to_pi_then_to_tv_once_each(self):
        act, calls = self.make()
        for t in range(5):
            act.apply(BREAK, t)
        for t in range(5, 10):
            act.apply(GAME, t)
        self.assertEqual(calls, ["pi", "tv"])

    def test_failed_call_is_retried_after_retry_s(self):
        act, calls = self.make([(False, 0.1), (True, 0.1)])
        self.assertEqual(act.apply(BREAK, 0.0)[1], False)
        self.assertIsNone(act.apply(BREAK, 2.0))  # too soon
        self.assertEqual(act.apply(BREAK, 5.0)[1], True)
        self.assertIsNone(act.apply(BREAK, 6.0))
        self.assertEqual(calls, ["pi", "pi"])

    def test_break_that_never_took_effect_needs_no_to_tv(self):
        act, calls = self.make([(False, 0.1)])
        act.apply(BREAK, 0.0)
        act.apply(GAME, 1.0)  # tv never left the game input
        self.assertEqual(calls, ["pi"])


def have_cv2():
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(have_cv2(), "opencv not installed")
class PreprocessTests(unittest.TestCase):
    def test_shape_dtype_and_range(self):
        x = preprocess(np.full((720, 1280, 3), 128, np.uint8))
        self.assertEqual(x.shape, (1, 3, 224, 224))
        self.assertEqual(x.dtype, np.float32)
        np.testing.assert_allclose(x, 128 / 255, atol=1e-6)  # normalization lives in the onnx, not here

    def test_bgr_is_swapped_to_rgb(self):
        frame_bgr = np.zeros((224, 224, 3), np.uint8)
        frame_bgr[:, :, 2] = 255  # pure red in BGR order
        x = preprocess(frame_bgr)
        self.assertGreater(x[0, 0, 100, 100], 0.99)  # channel 0 = red
        self.assertLess(x[0, 2, 100, 100], 0.01)

    def test_works_on_odd_sizes(self):
        self.assertEqual(preprocess(np.zeros((480, 640, 3), np.uint8)).shape, (1, 3, 224, 224))


@unittest.skipUnless(have_cv2(), "opencv not installed")
class ClipPreprocessTests(unittest.TestCase):
    def test_identity_on_a_224_square_and_leaves_the_pixels_alone(self):
        rng = np.random.default_rng(0)
        img = rng.integers(0, 256, (224, 224, 3), dtype=np.uint8)
        x = clip_input(img)
        self.assertEqual((x.shape, x.dtype), ((1, 3, 224, 224), np.float32))
        np.testing.assert_allclose(x[0], img[:, :, ::-1].transpose(2, 0, 1) / 255.0, atol=1e-6)  # BGR -> RGB, /255 only

    def test_wide_frame_is_resized_on_the_short_side_then_center_cropped(self):
        img = np.zeros((360, 640, 3), np.uint8)
        img[:, :80] = 255  # left 80 px white: 640x360 -> 398x224, the crop drops 87 px each side, so it is all cut
        x = clip_input(img)
        self.assertEqual(x.shape, (1, 3, 224, 224))
        self.assertLess(float(x.max()), 0.01)

    def test_pi_path_squashes_first_so_the_whole_frame_is_kept(self):
        img = np.zeros((360, 640, 3), np.uint8)
        img[:, :80] = 255
        x = preprocess_clip(img)
        self.assertGreater(float(x[0, 0, 100, :20].mean()), 0.9)  # the white left edge survives the squash

    def test_matches_open_clip_transform_when_installed(self):
        try:
            import open_clip
            from PIL import Image
        except ImportError:
            self.skipTest("open_clip not installed")
        import torch  # noqa: F401
        _, _, pre = open_clip.create_model_and_transforms("ViT-B-32", pretrained=None)
        mean, std = (np.array(v, np.float32)[:, None, None] for v in (pre.transforms[-1].mean, pre.transforms[-1].std))
        rng = np.random.default_rng(1)
        for shape in ((360, 640, 3), (301, 517, 3), (640, 360, 3)):
            img = np.ascontiguousarray(rng.integers(0, 256, shape, dtype=np.uint8))
            want = pre(Image.fromarray(img[:, :, ::-1])).numpy()
            np.testing.assert_allclose((clip_input(img)[0] - mean) / std, want, atol=1e-4)


def tiny_onnx(path, out_dim, seed):
    """stand-in encoder: mean over pixels (N,3) @ fixed (3, out_dim). enough to test wiring without real weights."""
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    w = numpy_helper.from_array(np.random.default_rng(seed).normal(0, 1, (3, out_dim)).astype(np.float32), "w")
    g = helper.make_graph(
        [helper.make_node("ReduceMean", ["image"], ["m"], axes=[2, 3], keepdims=0), helper.make_node("MatMul", ["m", "w"], ["features"])],
        "tiny", [helper.make_tensor_value_info("image", TensorProto.FLOAT, ["batch", 3, 224, 224])],
        [helper.make_tensor_value_info("features", TensorProto.FLOAT, ["batch", out_dim])], [w])
    onnx.save(helper.make_model(g, opset_imports=[helper.make_opsetid("", 13)], ir_version=8), path)


def have_onnx():
    try:
        import onnx  # noqa: F401
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(have_cv2() and have_onnx(), "opencv / onnx / onnxruntime not installed")
class FusedExtractorTests(unittest.TestCase):
    def test_concatenates_both_encoders_and_times_them(self):
        with tempfile.TemporaryDirectory() as d:
            m, c = os.path.join(d, "m.onnx"), os.path.join(d, "c.onnx")
            tiny_onnx(m, 576, 0)
            tiny_onnx(c, 512, 1)
            mob = Extractor(m, threads=1)
            fx = FusedExtractor(mob, c, threads=1)
            frame = np.random.default_rng(0).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
            v = fx(frame)
            self.assertEqual(v.shape, (576 + 512,))
            np.testing.assert_allclose(v[:576], mob(frame), atol=1e-6)  # mobilenet half is exactly the default path
            self.assertEqual(len(fx.timings), 2)
            self.assertTrue(all(t > 0 for t in fx.timings))

    def test_run_logs_per_frame_ms_only_with_clip(self):
        class Fake:
            timings = (12.0, 34.0)

            def __call__(self, frame):
                return frame
        rng = np.random.default_rng(0)
        from adswap.detector import FusedDetector
        det = FusedDetector(rng.normal(0, .1, (576, 3)), np.zeros(3), rng.normal(0, .1, (512, 3)), np.zeros(3), 0.5,
                            make_detector().h, make_detector().A, 0.25, 0.4, 0.3, 240)
        frames = [(float(t), rng.normal(0, 1, 576 + 512)) for t in range(5)]
        with self.assertLogs("adswap.live", level="INFO") as cm:
            run(iter(frames), Fake(), Pipeline(det, 1.0), Actuator(), True)
        ms = [l for l in cm.output if " ms mobilenet=12 clip=34" in l]
        self.assertEqual(len(ms), 5)
        with self.assertLogs("adswap.live", level="INFO") as cm:
            run(iter([(float(t), np.zeros(6)) for t in range(3)]), lambda f: f, Pipeline(make_detector(), 1.0), Actuator(), True)
        self.assertFalse([l for l in cm.output if " ms " in l])


@unittest.skipUnless(have_cv2(), "opencv not installed")
class VideoFramesTests(unittest.TestCase):
    def test_samples_by_video_time(self):
        import cv2
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "clip.avi")
            w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
            for i in range(100):  # 10 s at 10 fps
                w.write(np.full((48, 64, 3), i, np.uint8))
            w.release()
            one = [t for t, _ in video_frames(path, 1.0)]
            two = [t for t, _ in video_frames(path, 2.0)]
        self.assertEqual(len(one), 10)
        self.assertAlmostEqual(one[3], 3.0, places=1)
        self.assertEqual(len(two), 20)


if __name__ == "__main__":
    unittest.main()
