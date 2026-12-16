"""循环录像与分时段导出测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import alerts as alerts_mod
import detector as detector_mod
import recorder as recorder_mod
import web as web_mod


def _make_fake_frame(w: int = 640, h: int = 480, idx: int = 0, base: np.ndarray | None = None):
    if base is None:
        rng = np.random.default_rng(42)
        base = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
    img = np.roll(base, idx * 7, axis=1)
    cv2.putText(img, f"REC {idx}", (30, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (0, 220, 120), 3)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return SimpleNamespace(jpeg=buf.tobytes(), raw=img, boxes=[], seq=idx + 1, ts=time.time(), width=w, height=h)


def _ffprobe_info(path: Path) -> tuple[dict[str, dict], float]:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height,sample_rate",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(res.stdout)
    streams = {s["codec_type"]: s for s in data.get("streams", [])}
    dur = float(data["format"]["duration"])
    return streams, dur


class TestRecorderConfigAndTimeParsing(unittest.TestCase):
    def test_validate_record_config_defaults_and_errors(self):
        cfg = recorder_mod.validate_record_config(None)
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["retention_hours"], 12.0)
        self.assertEqual(cfg["segment_seconds"], 60)
        self.assertEqual(cfg["stream_source"], "annotated")
        self.assertTrue(cfg["audio"])
        self.assertTrue(cfg["denoise"])
        self.assertEqual(cfg["denoise_mix"], 0.8)

        with tempfile.TemporaryDirectory() as tmp:
            r_on = recorder_mod.Recorder({"denoise": True}, Path(tmp) / "on")
            r_off = recorder_mod.Recorder({"denoise": False}, Path(tmp) / "off")
            self.assertIn("highpass=f=180", r_on._audio_filter("pulse"))
            self.assertIn("alimiter=limit=0.95", r_on._audio_filter("pulse"))
            self.assertNotIn("highpass=", r_off._audio_filter("pulse"))
            self.assertNotIn("highpass=", r_on._audio_filter("lavfi"))

        for bad in (
            {"enabled": "yes"},
            {"retention_hours": 0},
            {"retention_hours": True},
            {"segment_seconds": 5},
            {"stream_source": "invalid"},
            {"audio_backend": "oss"},
            {"denoise": "bad"},
            {"denoise_mix": -0.1},
            {"denoise_mix": 1.2},
            {"denoise_mix": True},
            {"denoise_mix": "bad"},
        ):
            with self.assertRaises(ValueError):
                recorder_mod.validate_record_config(bad)

    def test_parse_time_param(self):
        self.assertEqual(recorder_mod.parse_time_param(1700000000000), 1700000000000)
        self.assertEqual(recorder_mod.parse_time_param(1700000000), 1700000000000)
        self.assertEqual(recorder_mod.parse_time_param("1700000000.5"), 1700000000500)
        ms = recorder_mod.parse_time_param("2026-12-16T22:00:00+08:00")
        self.assertGreater(ms, 1700000000000)
        with self.assertRaises(recorder_mod.RecorderError):
            recorder_mod.parse_time_param("not-a-time")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg/ffprobe")
class TestRecorderFFmpegPipeline(unittest.TestCase):
    def _gen_segment(self, path: Path, duration: float = 3.0) -> None:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc=size=320x240:rate=15:duration={duration}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate=24000:duration={duration}",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "15",
                "-c:a",
                "aac",
                "-ac",
                "1",
                "-ar",
                "24000",
                "-movflags",
                "+faststart",
                str(path),
            ],
            check=True,
        )

    def test_12h_retention_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recordings"
            rec_dir.mkdir(parents=True)
            now_ms = int(time.time() * 1000)
            old_start = now_ms - int(14 * 3600 * 1000)
            old_end = old_start + 60_000
            border_start = now_ms - int(12.5 * 3600 * 1000)
            border_end = border_start + 60_000
            fresh_start = now_ms - int(2 * 3600 * 1000)
            fresh_end = fresh_start + 60_000

            old_p = rec_dir / f"rec_20261216-080000_{old_start}_{old_end}.mp4"
            border_p = rec_dir / f"rec_20261216-093000_{border_start}_{border_end}.mp4"
            fresh_p = rec_dir / f"rec_20261216-200000_{fresh_start}_{fresh_end}.mp4"
            for p in (old_p, border_p, fresh_p):
                p.write_bytes(b"mp4")

            rec = recorder_mod.Recorder({"retention_hours": 12.0}, rec_dir)
            self.assertFalse(old_p.exists())
            self.assertFalse(border_p.exists())
            self.assertTrue(fresh_p.exists())
            self.assertEqual(len(rec.list_segments()), 1)

    def test_export_clip_across_segments_and_http_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_dir = root / "recordings"
            rec_dir.mkdir(parents=True)

            base_ms = int(time.time() * 1000) - 20_000
            s1_start, s1_end = base_ms, base_ms + 3000
            s2_start, s2_end = base_ms + 4000, base_ms + 7000  # 1s 间隔
            seg1_name = f"rec_20261216-220000_{s1_start}_{s1_end}"
            seg2_name = f"rec_20261216-220004_{s2_start}_{s2_end}"
            self._gen_segment(rec_dir / f"{seg1_name}.mp4", duration=3.0)
            self._gen_segment(rec_dir / f"{seg2_name}.mp4", duration=3.0)

            rec = recorder_mod.Recorder({"retention_hours": 12.0}, rec_dir)
            clip_path = rec.export_clip(s1_start + 1500, s2_start + 1500)
            self.assertTrue(clip_path.exists())
            streams, dur = _ffprobe_info(clip_path)
            self.assertIn("video", streams)
            self.assertIn("audio", streams)
            self.assertEqual(streams["video"]["codec_name"], "h264")
            self.assertEqual(streams["audio"]["codec_name"], "aac")
            self.assertGreaterEqual(dur, 2.2)
            self.assertLessEqual(dur, 3.8)

            # FastAPI 路由：列表、分段 Range 回看、裁剪下载、开关
            det = detector_mod.PyDetector.__new__(detector_mod.PyDetector)
            det._model = None
            det._conf = 0.4
            det._imgsz = 640
            det._classes = [0]
            det._enabled = True
            det._lock = threading.RLock()
            det._state_lock = threading.Lock()
            det._reset_pending = False
            det._epoch = 0
            det.dwell = detector_mod.DwellTracker()
            det._font_path = None
            det._font_cache = {}
            det.model_name = "yolov8n.pt"

            fake_runtime = SimpleNamespace(
                detector=det,
                alerts=alerts_mod.Alerts(root),
                recorder=rec,
                tts=SimpleNamespace(audio_dir=root / "audio"),
                channel="web",
                last_alert=None,
                default_source=0,
                info=SimpleNamespace(
                    source=0,
                    backend="uvc",
                    as_dict=lambda: {"backend": "uvc", "source": 0, "width": 320, "height": 240, "fps": 15.0, "fourcc": "MJPG"},
                ),
                stream=SimpleNamespace(
                    stats=lambda: {"connected": True, "fps": 15.0, "seq": 1, "width": 320, "height": 240, "boxes": 0, "last_frame_age_s": 0.1},
                    latest=lambda: None,
                ),
                _loop=None,
                stop=lambda: None,
            )

            prev_runtime = web_mod.app.state.runtime
            web_mod.app.state.runtime = fake_runtime
            try:
                with TestClient(web_mod.app) as client:
                    r_list = client.get("/api/recordings")
                    self.assertEqual(r_list.status_code, 200)
                    self.assertEqual(len(r_list.json()["segments"]), 2)

                    r_seg = client.get(f"/api/recordings/segments/{seg1_name}")
                    self.assertEqual(r_seg.status_code, 200)

                    r_range = client.get(
                        f"/api/recordings/segments/{seg1_name}",
                        headers={"Range": "bytes=0-1023"},
                    )
                    self.assertEqual(r_range.status_code, 206)
                    self.assertEqual(len(r_range.content), 1024)

                    r_bad = client.get("/api/recordings/segments/..%2Fsecret")
                    self.assertIn(r_bad.status_code, (400, 404))

                    r_dl = client.get(
                        f"/api/recordings/clip.mp4?start={s1_start + 1000}&end={s2_end - 1000}&download=1"
                    )
                    self.assertEqual(r_dl.status_code, 200)
                    self.assertIn("attachment", r_dl.headers.get("content-disposition", ""))

                    r_off = client.post("/api/settings", json={"record": False})
                    self.assertEqual(r_off.status_code, 200)
                    self.assertFalse(r_off.json()["record"])
            finally:
                web_mod.app.state.runtime = prev_runtime

    def test_live_recorder_active_export_and_stop_finalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recordings"
            rec = recorder_mod.Recorder(
                {
                    "enabled": True,
                    "retention_hours": 12.0,
                    "segment_seconds": 10,
                    "audio": True,
                    "audio_backend": "lavfi",
                },
                rec_dir,
                fps=15.0,
            )
            rng = np.random.default_rng(42)
            base = rng.integers(0, 255, (480, 640, 3), dtype=np.uint8)
            frames = [_make_fake_frame(640, 480, i, base) for i in range(60)]
            rec.start()
            t_start = int(time.time() * 1000)
            try:
                for fr in frames:
                    rec.push_frame(fr)
                    time.sleep(1 / 15)

                t_now = int(time.time() * 1000)
                active_clip = rec.export_clip(t_start, t_now)
                self.assertTrue(active_clip.exists())
                streams, dur = _ffprobe_info(active_clip)
                self.assertIn("video", streams)
                self.assertIn("audio", streams)
                self.assertGreater(dur, 0.5)
            finally:
                rec.stop()

            segs = rec.list_segments()
            self.assertGreaterEqual(len(segs), 1)
            self.assertGreaterEqual(sum(s["duration_s"] for s in segs), 3.2)
            self.assertTrue(Path(rec.segment_path(segs[0]["id"])).exists())

    def test_export_clip_uses_cache_on_repeat_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recordings"
            rec_dir.mkdir(parents=True)
            s1_start = int(time.time() * 1000) - 20_000
            s1_end = s1_start + 3_000
            s2_start = s1_end
            s2_end = s2_start + 3_000

            self._gen_segment(rec_dir / f"rec_20231114-221320_{s1_start}_{s1_end}.mp4", duration=3.0)
            self._gen_segment(rec_dir / f"rec_20231114-221323_{s2_start}_{s2_end}.mp4", duration=3.0)

            rec = recorder_mod.Recorder({"enabled": False}, rec_dir, fps=15.0)
            real_run = subprocess.run
            with patch("recorder.subprocess.run", wraps=real_run) as mock_run:
                out1 = rec.export_clip(s1_start + 1000, s2_end - 1000)
                out2 = rec.export_clip(s1_start + 1000, s2_end - 1000)
            self.assertEqual(out1, out2)
            self.assertTrue(out1.exists())
            self.assertEqual(mock_run.call_count, 1)

    def test_audio_filter_prefers_rnnoise_when_model_exists_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = recorder_mod.Recorder({"enabled": False, "denoise": True}, Path(tmp) / "recordings", fps=15.0)
            model = Path(tmp) / "rnnoise.rnnn"
            rec._rnnoise_model = model
            self.assertIn("afftdn=nr=30:nf=-38:tn=1", rec._audio_filter("pulse"))
            model.write_bytes(b"rnnoise-nu")
            flt = rec._audio_filter("pulse")
            self.assertIn("arnndn=m=", flt)
            self.assertIn(":mix=0.8", flt)
            self.assertIn("highpass=f=180", flt)


if __name__ == "__main__":
    unittest.main()
