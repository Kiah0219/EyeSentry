"""P0/P1 修复回归测试（对应 docs/issues/001 ~ 008）。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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


class TestIssue001PersonOnlyDwell(unittest.TestCase):
    def test_non_person_never_triggers_and_mixed_counts_only_people(self):
        tracker = detector_mod.DwellTracker(seconds=5.0, cooldown_seconds=30.0, lost_tolerance_seconds=2.0)

        # 非人目标（猫 15、椅子 56）停留 10 秒不应触发
        for t in (0.0, 3.0, 6.0, 10.0):
            events = tracker.update(
                [{"cls": 15, "tid": 101}, {"cls": 56, "tid": 102}],
                now=t,
            )
            self.assertEqual(events, [])
        self.assertEqual(tracker.state(now=10.0), [])

        # 人 (cls=0) 与非人混合进入，只有人计数和触发
        self.assertEqual(
            tracker.update(
                [{"cls": 0, "tid": 1}, {"cls": 15, "tid": 2}, {"cls": 56, "tid": 3}],
                now=20.0,
            ),
            [],
        )
        events = tracker.update(
            [{"cls": 0, "tid": 1}, {"cls": 15, "tid": 2}, {"cls": 56, "tid": 3}],
            now=25.5,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].people, 1)
        self.assertEqual(events[0].tids, (1,))


class TestIssue002DwellStateThreadSafety(unittest.TestCase):
    def test_concurrent_update_and_state_read(self):
        tracker = detector_mod.DwellTracker(seconds=2.0, cooldown_seconds=10.0, lost_tolerance_seconds=0.05)
        stop = threading.Event()
        errors: list[BaseException] = []

        def writer():
            t = 0.0
            tid = 1
            try:
                while not stop.is_set():
                    boxes = [{"cls": 0, "tid": (tid + i) % 50} for i in range(15)]
                    tracker.update(boxes, now=t)
                    t += 0.02
                    tid += 3
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        def reader():
            try:
                while not stop.is_set():
                    snap = tracker.state()
                    self.assertIsInstance(snap, list)
                    tracker.seconds_for(1, time.monotonic())
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        w = threading.Thread(target=writer)
        r = threading.Thread(target=reader)
        w.start()
        r.start()
        time.sleep(0.5)
        stop.set()
        w.join(timeout=2)
        r.join(timeout=2)
        self.assertEqual(errors, [])


class TestIssue003AtomicSettingsAndBodyValidation(unittest.TestCase):
    def _make_fake_detector(self):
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

    def test_partial_invalid_settings_has_no_side_effect_and_valid_applies_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            alerts = alerts_mod.Alerts(Path(tmp))
            det = self._make_fake_detector()
            fake_runtime = SimpleNamespace(
                detector=det,
                alerts=alerts,
                tts=SimpleNamespace(audio_dir=Path(tmp) / "audio"),
                channel="device",
                last_alert=None,
                default_source=0,
                info=SimpleNamespace(
                    source=0,
                    backend="uvc",
                    as_dict=lambda: {"backend": "uvc", "source": 0, "width": 640, "height": 480, "fps": 15.0, "fourcc": "MJPG"},
                ),
                stream=SimpleNamespace(
                    stats=lambda: {"connected": True, "fps": 15.0, "seq": 1, "width": 640, "height": 480, "boxes": 0, "last_frame_age_s": 0.1},
                    latest=lambda: None,
                ),
                _loop=None,
                stop=lambda: None,
            )

            prev_runtime = web_mod.app.state.runtime
            web_mod.app.state.runtime = fake_runtime
            try:
                with TestClient(web_mod.app) as client:
                    # 1. 部分合法 + 部分非法：整单拒绝且不产生半生效
                    res = client.post("/api/settings", json={"classes": [0], "conf": "bad"})
                    self.assertEqual(res.status_code, 400)
                    self.assertEqual(det.summary()["classes"], [0, 15, 24])
                    self.assertAlmostEqual(det.summary()["conf"], 0.4)

                    # 2. bool 不应被当作 int/float 接受
                    res_bool = client.post("/api/settings", json={"classes": [True], "channel": "web"})
                    self.assertEqual(res_bool.status_code, 400)
                    self.assertEqual(fake_runtime.channel, "device")

                    # 3. 非对象 JSON 返回 400 而不是 500
                    res_list = client.post("/api/settings", json=[1, 2])
                    self.assertEqual(res_list.status_code, 400)

                    # 4. 全部合法则一次性生效
                    res_ok = client.post(
                        "/api/settings",
                        json={"classes": [0, 15], "conf": 0.55, "channel": "web", "detect": False},
                    )
                    self.assertEqual(res_ok.status_code, 200)
                    data = res_ok.json()
                    self.assertEqual(data["classes"], [0, 15])
                    self.assertAlmostEqual(data["conf"], 0.55)
                    self.assertEqual(data["channel"], "web")
                    self.assertFalse(data["enabled"])

                    # 5. /api/status 返回告警数量
                    status_res = client.get("/api/status")
                    self.assertEqual(status_res.status_code, 200)
                    self.assertEqual(status_res.json()["alerts"], 0)
            finally:
                web_mod.app.state.runtime = prev_runtime


class TestIssue005AlertStorageRetention(unittest.TestCase):
    def test_jsonl_snapshots_and_audio_pruned_together(self):
        frame = np.zeros((32, 32, 3), dtype=np.uint8)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alerts = alerts_mod.Alerts(root, max_records=5)

            for i in range(20):
                aid = alerts.reserve_id()
                audio_file = alerts.audio_dir / f"{aid}.mp3"
                audio_file.write_bytes(b"fake-mp3")
                alerts.create(aid, frame, people=1, dwell_seconds=5.0, text=f"alert-{i}", audio_url=f"/audio/{aid}.mp3")

            self.assertEqual(alerts.count(), 5)
            listed = alerts.list(limit=50)
            self.assertEqual(len(listed), 5)
            self.assertEqual([r["text"] for r in listed], ["alert-19", "alert-18", "alert-17", "alert-16", "alert-15"])

            lines = [ln for ln in alerts.jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 5)
            self.assertEqual(len(list(alerts.snapshot_dir.glob("*.jpg"))), 5)
            self.assertEqual(len(list(alerts.audio_dir.glob("*.mp3"))), 5)
            for rec in listed:
                self.assertIsNotNone(alerts.snapshot_path(rec["id"]))
                self.assertTrue((alerts.audio_dir / f"{rec['id']}.mp3").exists())

            # 重载后计数递增且记录完整
            reloaded = alerts_mod.Alerts(root, max_records=5)
            self.assertEqual(reloaded.count(), 5)
            next_id = reloaded.reserve_id()
            self.assertGreater(int(next_id.rsplit("-", 1)[-1]), 20)

    def test_count_is_o1_in_memory(self):
        frame = np.zeros((16, 16, 3), dtype=np.uint8)
        with tempfile.TemporaryDirectory() as tmp:
            alerts = alerts_mod.Alerts(Path(tmp), max_records=200)
            for i in range(250):
                aid = alerts.reserve_id()
                alerts.create(aid, frame, people=1, dwell_seconds=5.0, text=f"a-{i}", audio_url=None)
            t0 = time.perf_counter()
            for _ in range(1000):
                self.assertEqual(alerts.count(), 200)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0)

    def test_retention_hours_prunes_old_alerts_and_keeps_tts_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snapshots"
            audio_dir = root / "audio"
            cache_dir = audio_dir / "cache"
            snap_dir.mkdir(parents=True)
            cache_dir.mkdir(parents=True)

            now = datetime.now().astimezone()
            old_ts = (now - timedelta(hours=13)).isoformat(timespec="seconds")
            fresh_ts = (now - timedelta(hours=1)).isoformat(timespec="seconds")

            old_rec = {
                "id": "old-1",
                "ts": old_ts,
                "people": 1,
                "dwell_seconds": 5.0,
                "text": "old",
                "audio_url": "/audio/old-1.mp3",
                "snapshot_url": "/api/alerts/old-1/snapshot.jpg",
            }
            fresh_rec = {
                "id": "fresh-2",
                "ts": fresh_ts,
                "people": 1,
                "dwell_seconds": 5.0,
                "text": "fresh",
                "audio_url": "/audio/fresh-2.mp3",
                "snapshot_url": "/api/alerts/fresh-2/snapshot.jpg",
            }
            (root / "alerts.jsonl").write_text(
                json.dumps(old_rec) + "\n" + json.dumps(fresh_rec) + "\n",
                encoding="utf-8",
            )
            (snap_dir / "old-1.jpg").write_bytes(b"old-jpg")
            (snap_dir / "fresh-2.jpg").write_bytes(b"fresh-jpg")
            (audio_dir / "old-1.mp3").write_bytes(b"old-mp3")
            (audio_dir / "fresh-2.mp3").write_bytes(b"fresh-mp3")
            cache_file = cache_dir / "keep-me.mp3"
            cache_file.write_bytes(b"cached-tts")

            alerts = alerts_mod.Alerts(root, retention_hours=12.0)
            self.assertEqual(alerts.count(), 1)
            self.assertEqual(alerts.list()[0]["id"], "fresh-2")
            self.assertFalse((snap_dir / "old-1.jpg").exists())
            self.assertFalse((audio_dir / "old-1.mp3").exists())
            self.assertTrue((snap_dir / "fresh-2.jpg").exists())
            self.assertTrue((audio_dir / "fresh-2.mp3").exists())
            self.assertTrue(cache_file.exists())


class TestIssue006StartupConfigValidation(unittest.TestCase):
    def test_invalid_channel_fails_before_opening_camera(self):
        with patch("runtime.open_camera") as mock_open:
            with self.assertRaises(ValueError) as ctx:
                runtime_mod.start_runtime({"tts": {"channel": "foo"}})
        self.assertIn("tts.channel 只能是", str(ctx.exception))
        mock_open.assert_not_called()

    def test_main_cli_invalid_channel_prints_clean_error_without_traceback(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as fh:
            fh.write("tts:\n  channel: foo\n")
            cfg_path = fh.name
        try:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "-c", cfg_path],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("启动失败：tts.channel 只能是", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
        finally:
            Path(cfg_path).unlink(missing_ok=True)


class TestIssue008TTSTimeoutAndProcessCleanup(unittest.TestCase):
    def test_synthesize_timeout_returns_none_quickly(self):
        with tempfile.TemporaryDirectory() as tmp:
            tts = tts_mod.TTS({"timeout": 0.5}, Path(tmp))
            try:
                async def hanging_synth(text, target):
                    await asyncio.sleep(5.0)

                with patch.object(tts, "_synth", side_effect=hanging_synth):
                    t0 = time.monotonic()
                    result = tts.synthesize("测试超时", "timeout-1")
                    elapsed = time.monotonic() - t0
                self.assertIsNone(result)
                self.assertLess(elapsed, 2.0)
                self.assertFalse((Path(tmp) / "timeout-1.mp3").exists())
            finally:
                tts.close()

    def test_close_terminates_active_player_process_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tts = tts_mod.TTS({}, Path(tmp))
            dummy_audio = Path(tmp) / "dummy.mp3"
            dummy_audio.write_bytes(b"mp3")
            cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
            with patch("tts._device_command", return_value=cmd):
                tts.play_on_device(dummy_audio)
                deadline = time.monotonic() + 3.0
                while tts._current_proc is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                proc = tts._current_proc
                self.assertIsNotNone(proc)

                tts.close()
                tts.close()  # 幂等

                self.assertIsNotNone(proc.poll())
                self.assertFalse(tts._worker.is_alive())

    def test_tts_disk_cache_and_proxy_fallback(self):
        calls: list[dict] = []

        class FakeCommunicate:
            def __init__(self, text, voice, proxy=None):
                calls.append({"text": text, "voice": voice, "proxy": proxy})
                self._proxy = proxy

            async def save(self, target_path: str):
                if self._proxy:
                    raise RuntimeError("proxy refused")
                Path(target_path).write_bytes(b"fake-edge-mp3")

        with tempfile.TemporaryDirectory() as tmp:
            tts = tts_mod.TTS({"proxy": "http://127.0.0.1:7890"}, Path(tmp))
            try:
                fake_edge = SimpleNamespace(Communicate=FakeCommunicate)
                with patch.dict(sys.modules, {"edge_tts": fake_edge}):
                    p1 = tts.synthesize("检测到1人停留超过5秒", "alert-1")
                    self.assertIsNotNone(p1)
                    self.assertEqual(p1.read_bytes(), b"fake-edge-mp3")
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[0]["proxy"], "http://127.0.0.1:7890")
                    self.assertIsNone(calls[1]["proxy"])

                    # 相同文案再次合成应直接命中磁盘缓存，不再联网
                    p2 = tts.synthesize("检测到1人停留超过5秒", "alert-2")
                    self.assertIsNotNone(p2)
                    self.assertEqual(p2.read_bytes(), b"fake-edge-mp3")
                    self.assertEqual(len(calls), 2)
            finally:
                tts.close()


if __name__ == "__main__":
    unittest.main()
