"""CPU 优化测试（detector.threads 校验与 ROI 标签缓存绘制）。"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import ImageFont

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import detector as detector_mod
import runtime as runtime_mod


class TestDetectorThreadsAndRoiDrawing(unittest.TestCase):
    def test_invalid_threads_fails_before_opening_camera(self):
        for bad in (0, -2, True, "bad"):
            with patch("runtime.open_camera") as mock_open:
                with self.assertRaises(ValueError):
                    runtime_mod.start_runtime({"detector": {"threads": bad}})
            mock_open.assert_not_called()

    def test_invalid_detect_every_n_fails_before_opening_camera(self):
        for bad in (0, -1, True, "bad"):
            with patch("runtime.open_camera") as mock_open:
                with self.assertRaises(ValueError):
                    runtime_mod.start_runtime({"detector": {"detect_every_n": bad}})
            mock_open.assert_not_called()

    def test_invalid_detector_enabled_fails_before_opening_camera(self):
        for bad in ("false", 0, 1):
            with patch("runtime.open_camera") as mock_open:
                with self.assertRaises(ValueError):
                    runtime_mod.start_runtime({"detector": {"enabled": bad}})
            mock_open.assert_not_called()

    def test_disabled_detector_skips_track_and_returns_raw_frame(self):
        det = detector_mod.PyDetector.__new__(detector_mod.PyDetector)
        track_calls = []
        det._model = SimpleNamespace(track=lambda *a, **kw: track_calls.append(1))
        det._enabled = False
        det._conf = 0.4
        det._imgsz = 480
        det._classes = [0]
        det._lock = threading.RLock()
        det._state_lock = threading.Lock()
        det._reset_pending = False
        det._epoch = 0

        raw = np.zeros((60, 80, 3), dtype=np.uint8)
        out_frame, boxes = det.process(raw)
        self.assertIs(out_frame, raw)
        self.assertEqual(boxes, [])
        self.assertEqual(track_calls, [])

    def test_detect_every_n_skips_frames_and_resets_on_reset_tracking(self):
        det = detector_mod.PyDetector.__new__(detector_mod.PyDetector)
        track_calls = []

        class FakeScalar:
            def __init__(self, val):
                self._val = val

            def item(self):
                return self._val

        class FakeTensor:
            def __init__(self, val):
                self._val = val

            def tolist(self):
                return list(self._val)

        class FakeBoxes(list):
            pass

        def fake_track(frame, **kwargs):
            track_calls.append(kwargs)
            b = SimpleNamespace(
                cls=FakeScalar(0),
                conf=FakeScalar(0.9),
                xyxy=[FakeTensor([10.0, 20.0, 60.0, 90.0])],
            )
            boxes = FakeBoxes([b])
            boxes.id = [FakeScalar(7)]
            return [SimpleNamespace(boxes=boxes)]

        det._model = SimpleNamespace(track=fake_track, predictor=SimpleNamespace(trackers=["t1"]))
        det._conf = 0.4
        det._imgsz = 480
        det._classes = [0]
        det._enabled = True
        det._threads = 2
        det._detect_every_n = 3
        det._frame_idx = 0
        det._cached_boxes = []
        det._force_infer = False
        det._torch = None
        det._lock = threading.RLock()
        det._state_lock = threading.Lock()
        det._reset_pending = False
        det._epoch = 0
        det.dwell = detector_mod.DwellTracker()
        det._font_path = detector_mod._find_font() or "__default__"
        det._font_cache = {}
        det._label_cache = {}
        det.model_name = "yolov8n_480.onnx"
        if det._font_path == "__default__":
            det._font_cache[18] = ImageFont.load_default()

        raw = np.zeros((120, 160, 3), dtype=np.uint8)
        for _ in range(5):
            _, boxes = det.process(raw)
            self.assertEqual(len(boxes), 1)
            self.assertEqual(boxes[0]["tid"], 7)

        # 5 帧里只在第 0、3 帧调用 track()
        self.assertEqual(len(track_calls), 2)

        # reset_tracking() 后下一帧必须立刻推理
        det.reset_tracking()
        _, boxes = det.process(raw)
        self.assertEqual(len(track_calls), 3)
        self.assertEqual(len(boxes), 1)

    def test_draw_edge_boxes_preserves_raw_and_reuses_label_cache(self):
        det = detector_mod.PyDetector.__new__(detector_mod.PyDetector)
        det._model = None
        det._conf = 0.4
        det._imgsz = 640
        det._classes = [0]
        det._enabled = True
        det._threads = 2
        det._lock = threading.RLock()
        det._state_lock = threading.Lock()
        det._reset_pending = False
        det._epoch = 0
        det.dwell = detector_mod.DwellTracker()
        det._font_path = detector_mod._find_font() or "__default__"
        det._font_cache = {}
        det._label_cache = {}
        det.model_name = "yolov8n.pt"
        if det._font_path == "__default__":
            det._font_cache[18] = ImageFont.load_default()

        raw = np.zeros((720, 1280, 3), dtype=np.uint8)
        raw_snapshot = raw.copy()
        dets = [
            detector_mod.Detection(cls=0, name="人", conf=0.91, xyxy=(-10.0, -5.0, 50.0, 40.0), tid=None),
            detector_mod.Detection(cls=56, name="椅子", conf=0.72, xyxy=(1250.0, 700.0, 1300.0, 750.0), tid=None),
        ]

        out1 = det._draw(raw, dets)
        self.assertTrue(np.array_equal(raw, raw_snapshot))
        self.assertEqual(out1.shape, raw.shape)
        self.assertEqual(out1.dtype, raw.dtype)
        self.assertFalse(np.array_equal(out1, raw))
        self.assertEqual(len(det._label_cache), 2)

        cached_refs = {k: id(v) for k, v in det._label_cache.items()}
        out2 = det._draw(raw, dets)
        self.assertEqual(out2.shape, raw.shape)
        self.assertEqual({k: id(v) for k, v in det._label_cache.items()}, cached_refs)


if __name__ == "__main__":
    unittest.main()
