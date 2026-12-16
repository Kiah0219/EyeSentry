"""P2 修复回归测试（对应 docs/issues/009 ~ 014）。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import alerts as alerts_mod
import detector as detector_mod
import runtime as runtime_mod
import tts as tts_mod
import web as web_mod


def _make_fake_detector():
    det = detector_mod.PyDetector.__new__(detector_mod.PyDetector)
    det._model = None
    det._conf = 0.4
    det._imgsz = 640
    det._classes = [0, 15, 24]
    det._enabled = True
    det._lock = threading.RLock()
    det._state_lock = threading.Lock()
    det._reset_pending = False
    det._epoch = 0
    det.dwell = detector_mod.DwellTracker()
    det._font_path = None
    det._font_cache = {}
    det.model_name = "yolov8n.pt"
    return det


def _make_fake_runtime(tmp_dir: Path, det):
    alerts = alerts_mod.Alerts(tmp_dir)
    return SimpleNamespace(
        detector=det,
        alerts=alerts,
        tts=SimpleNamespace(audio_dir=tmp_dir / "audio"),
        channel="device",
        last_alert=None,
        default_source=0,
        info=SimpleNamespace(
            source=0,
            backend="uvc",
            as_dict=lambda: {
                "backend": "uvc",
                "source": 0,
                "width": 640,
                "height": 480,
                "fps": 15.0,
                "fourcc": "MJPG",
            },
        ),
        stream=SimpleNamespace(
            stats=lambda: {
                "connected": True,
                "fps": 15.0,
                "seq": 1,
                "width": 640,
                "height": 480,
                "boxes": 0,
                "last_frame_age_s": 0.1,
            },
            latest=lambda: None,
        ),
        _loop=None,
        stop=lambda: None,
    )


class TestIssue009LastTriggerCleanup(unittest.TestCase):
    def test_lost_track_clears_last_trigger_and_resets_cooldown(self):
        tracker = detector_mod.DwellTracker(
            seconds=5.0, cooldown_seconds=120.0, lost_tolerance_seconds=2.0
        )

        self.assertEqual(tracker.update([{"cls": 0, "tid": 7}], now=0.0), [])
        events1 = tracker.update([{"cls": 0, "tid": 7}], now=5.0)
        self.assertEqual(len(events1), 1)
        self.assertEqual(events1[0].tids, (7,))
        self.assertEqual(len(tracker._last_trigger), 1)

        # 超过 lost_tolerance_seconds (5.0 -> 8.0) 后彻底清理
        self.assertEqual(tracker.update([], now=8.0), [])
        self.assertEqual(tracker._last_trigger, {})
        self.assertEqual(tracker._first_seen, {})

        # 重新进入画面应从 0 开始计时并在 5s 后再次触发（不被旧 120s 冷却抑制）
        self.assertEqual(tracker.update([{"cls": 0, "tid": 7}], now=10.0), [])
        events2 = tracker.update([{"cls": 0, "tid": 7}], now=15.0)
        self.assertEqual(len(events2), 1)
        self.assertEqual(events2[0].tids, (7,))


class TestIssue010SingleChannelSnapshotPerEvent(unittest.TestCase):
    def test_channel_switch_mid_event_does_not_split_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tts = tts_mod.TTS({}, root / "audio")
            alerts = alerts_mod.Alerts(root)
            rt = runtime_mod.Runtime(
                camera=MagicMock(),
                info=MagicMock(),
                stream=MagicMock(),
                detector=None,
                tts=tts,
                alerts=alerts,
                channel="web",
            )
            try:
                fake_audio = tts.audio_dir / "dummy.mp3"
                fake_audio.write_bytes(b"mp3")

                def synth_and_flip(text, name):
                    rt.channel = "device"
                    return fake_audio

                frame = np.zeros((16, 16, 3), dtype=np.uint8)
                event = detector_mod.DwellEvent(people=1, dwell_seconds=5.0, tids=(1,))
                with (
                    patch.object(tts, "synthesize", side_effect=synth_and_flip),
                    patch.object(tts, "play_on_device") as mock_play,
                    patch.object(rt, "broadcast") as mock_broadcast,
                ):
                    rt._handle_event(event, frame)

                mock_play.assert_not_called()
                mock_broadcast.assert_called_once()
                payload = mock_broadcast.call_args[0][0]
                self.assertTrue(payload["play_web"])
            finally:
                tts.close()


class TestIssue011NonBlockingSettingsAndStatus(unittest.TestCase):
    def test_status_and_settings_do_not_wait_on_inference_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            det = _make_fake_detector()
            fake_runtime = _make_fake_runtime(Path(tmp), det)
            prev_runtime = web_mod.app.state.runtime
            web_mod.app.state.runtime = fake_runtime

            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def hold_inference_lock():
                with det._lock:
                    lock_acquired.set()
                    release_lock.wait(timeout=1.0)

            holder = threading.Thread(target=hold_inference_lock)
            holder.start()
            try:
                self.assertTrue(lock_acquired.wait(timeout=1.0))
                with TestClient(web_mod.app) as client:
                    t0 = time.monotonic()
                    status_res = client.get("/api/status")
                    settings_res = client.post("/api/settings", json={"detect": False})
                    elapsed = time.monotonic() - t0

                self.assertEqual(status_res.status_code, 200)
                self.assertEqual(settings_res.status_code, 200)
                self.assertLess(elapsed, 0.15)
                self.assertFalse(det.summary()["enabled"])
                self.assertTrue(det._reset_pending)
            finally:
                release_lock.set()
                holder.join(timeout=2.0)
                web_mod.app.state.runtime = prev_runtime


class TestIssue012TemplateRenderAttributeError(unittest.TestCase):
    def test_render_attribute_error_falls_back_cleanly(self):
        self.assertEqual(tts_mod.render("{n.foo}", 2, 5.0), "检测到 2 人停留超过 5 秒")
        self.assertEqual(tts_mod.render("共{n}人/{dwell}秒", 3, 5.0), "共3人/5秒")


class TestIssue013FrontendDetails(unittest.TestCase):
    def test_index_html_has_disabled_channel_thumb_fallback_and_total_count(self):
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="ch-mode" disabled', html)
        self.assertIn(".thumb-empty", html)
        self.assertIn('$("modal-img").onerror', html)
        self.assertIn("alerts: alertTotal", html)
        self.assertIn("refreshAlertCounters()", html)


class TestIssue014SettingsBodyValidation(unittest.TestCase):
    def test_non_object_json_bodies_return_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            det = _make_fake_detector()
            fake_runtime = _make_fake_runtime(Path(tmp), det)
            prev_runtime = web_mod.app.state.runtime
            web_mod.app.state.runtime = fake_runtime
            try:
                with TestClient(web_mod.app) as client:
                    for raw_body in ("[]", "1", "null", '"x"'):
                        res = client.post(
                            "/api/settings",
                            content=raw_body,
                            headers={"Content-Type": "application/json"},
                        )
                        self.assertEqual(res.status_code, 400, msg=raw_body)
                        self.assertEqual(res.json()["detail"], "请求体必须是 JSON 对象")
            finally:
                web_mod.app.state.runtime = prev_runtime


if __name__ == "__main__":
    unittest.main()
