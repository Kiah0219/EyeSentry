"""循环录像与分时段导出：视频帧 + 麦克风音频分段落盘（默认保留 12 小时）。

设计要点：
- 不二次打开 V4L2 相机，而是非阻塞接收 LocalStream 推送的 Frame；
- 单个 ffmpeg 子进程同步编码 H.264 + AAC 并按固定时长（默认 60s）写入碎片化 MP4，
  崩溃安全且当前正在录制的分段也能实时回看与裁剪导出；
- 麦克风采集中断或不可用时自动降级到静音轨（anullsrc），确保录像不中断且分段格式一致。
"""

from __future__ import annotations

import csv
import logging
import math
import os
import platform
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import cv2

log = logging.getLogger(__name__)

STREAM_SOURCES = ("annotated", "raw")
AUDIO_BACKENDS = ("auto", "pulse", "alsa", "avfoundation", "lavfi", "none")

_SEG_RE = re.compile(r"^rec_(\d{8}-\d{6})_(\d+)_(\d+)\.mp4$")
_PART_RE = re.compile(r"^seg_(\d+)_(\d+)\.part\.mp4$")

_MAX_EXPORT_CACHE = 10
_EXPORT_TTL_SECONDS = 1800
_CLIP_CACHE_TTL_SECONDS = 60.0
_RNNOISE_MODEL = Path(__file__).resolve().parent / "models" / "rnnoise.rnnn"


class RecorderError(RuntimeError):
    """可向前端直接返回的录像 / 导出错误。"""


def validate_record_config(cfg: dict | None) -> dict:
    cfg = cfg or {}
    if not isinstance(cfg, dict):
        raise ValueError("record 配置必须是对象")

    enabled = cfg.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("record.enabled 必须是布尔值")

    raw_ret = cfg.get("retention_hours", 12.0)
    if isinstance(raw_ret, bool):
        raise ValueError("record.retention_hours 必须是大于 0 的数字")
    try:
        retention_hours = float(raw_ret)
    except (TypeError, ValueError) as exc:
        raise ValueError("record.retention_hours 必须是大于 0 的数字") from exc
    if math.isnan(retention_hours) or math.isinf(retention_hours) or retention_hours <= 0:
        raise ValueError("record.retention_hours 必须大于 0")

    raw_seg = cfg.get("segment_seconds", 60)
    if isinstance(raw_seg, bool):
        raise ValueError("record.segment_seconds 必须是 10~3600 之间的整数")
    try:
        segment_seconds = int(raw_seg)
    except (TypeError, ValueError) as exc:
        raise ValueError("record.segment_seconds 必须是 10~3600 之间的整数") from exc
    if not (10 <= segment_seconds <= 3600):
        raise ValueError("record.segment_seconds 必须在 10 到 3600 之间")

    stream_source = str(cfg.get("stream_source", "annotated")).strip().lower()
    if stream_source not in STREAM_SOURCES:
        raise ValueError(f"record.stream_source 只能是 {' / '.join(STREAM_SOURCES)}")

    audio = cfg.get("audio", True)
    if not isinstance(audio, bool):
        raise ValueError("record.audio 必须是布尔值")

    audio_backend = str(cfg.get("audio_backend", "auto")).strip().lower()
    if audio_backend not in AUDIO_BACKENDS:
        raise ValueError(f"record.audio_backend 只能是 {' / '.join(AUDIO_BACKENDS)}")

    audio_device = str(cfg.get("audio_device", "auto")).strip() or "auto"

    denoise = cfg.get("denoise", True)
    if not isinstance(denoise, bool):
        raise ValueError("record.denoise 必须是布尔值")

    raw_mix = cfg.get("denoise_mix", 0.8)
    if raw_mix is None:
        denoise_mix = 0.8
    elif isinstance(raw_mix, bool):
        raise ValueError("record.denoise_mix 必须在 0 到 1 之间")
    else:
        try:
            denoise_mix = float(raw_mix)
        except (TypeError, ValueError) as exc:
            raise ValueError("record.denoise_mix 必须在 0 到 1 之间") from exc
    if math.isnan(denoise_mix) or math.isinf(denoise_mix) or not (0.0 <= denoise_mix <= 1.0):
        raise ValueError("record.denoise_mix 必须在 0 到 1 之间")

    raw_max_exp = cfg.get("max_export_hours", 4.0)
    if isinstance(raw_max_exp, bool):
        raise ValueError("record.max_export_hours 必须是大于 0 的数字")
    try:
        max_export_hours = float(raw_max_exp)
    except (TypeError, ValueError) as exc:
        raise ValueError("record.max_export_hours 必须是大于 0 的数字") from exc
    if math.isnan(max_export_hours) or math.isinf(max_export_hours) or max_export_hours <= 0:
        raise ValueError("record.max_export_hours 必须大于 0")

    return {
        "enabled": enabled,
        "retention_hours": retention_hours,
        "segment_seconds": segment_seconds,
        "stream_source": stream_source,
        "audio": audio,
        "audio_backend": audio_backend,
        "audio_device": audio_device,
        "denoise": denoise,
        "denoise_mix": denoise_mix,
        "max_export_hours": max_export_hours,
    }


def parse_time_param(raw: str | int | float) -> int:
    """解析毫秒时间戳、秒时间戳或 ISO-8601 时间字符串为 epoch 毫秒。"""
    if isinstance(raw, bool):
        raise RecorderError("时间参数格式无效")
    if isinstance(raw, (int, float)):
        val = float(raw)
        if math.isnan(val) or math.isinf(val) or val < 0:
            raise RecorderError(f"时间参数无效：{raw!r}")
        return int(round(val)) if val >= 1e11 else int(round(val * 1000.0))

    text = str(raw).strip()
    if not text:
        raise RecorderError("时间参数不能为空")
    try:
        val = float(text)
    except ValueError:
        pass
    else:
        if math.isnan(val) or math.isinf(val) or val < 0:
            raise RecorderError(f"时间参数无效：{raw!r}")
        return int(round(val)) if val >= 1e11 else int(round(val * 1000.0))

    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise RecorderError(f"时间格式无效：{raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return int(round(dt.timestamp() * 1000.0))


def _iso_from_ms(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000.0).astimezone().isoformat(timespec="seconds")


def _stamp_from_ms(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000.0).astimezone().strftime("%Y%m%d-%H%M%S")


def _ffmpeg_env() -> dict[str, str]:
    env = dict(os.environ)
    if "XDG_RUNTIME_DIR" not in env and hasattr(os, "getuid"):
        runtime = f"/run/user/{os.getuid()}"
        if Path(runtime).is_dir():
            env["XDG_RUNTIME_DIR"] = runtime
    return env


def _probe_duration_ms(path: Path, ffprobe_bin: str | None) -> int:
    if not ffprobe_bin or not path.exists():
        return 0
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        val = float((res.stdout or "").strip())
        if math.isfinite(val) and val > 0:
            return int(round(val * 1000.0))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return 0


@dataclass(frozen=True)
class Segment:
    id: str
    path: Path
    start_ms: int
    end_ms: int
    size_bytes: int

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_ts": _iso_from_ms(self.start_ms),
            "end_ts": _iso_from_ms(self.end_ms),
            "duration_s": round(max(0.0, (self.end_ms - self.start_ms) / 1000.0), 2),
            "size_bytes": self.size_bytes,
            "url": f"/api/recordings/segments/{self.id}",
        }


class Recorder:
    def __init__(
        self,
        cfg: dict | None,
        data_dir: Path,
        fps: float = 15.0,
        jpeg_quality: int = 80,
    ):
        self.cfg = validate_record_config(cfg)
        self.data_dir = Path(data_dir)
        self.active_dir = self.data_dir / ".active"
        self.export_dir = self.data_dir / ".exports"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.active_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        self.fps = max(1.0, float(fps or 15.0))
        self.jpeg_quality = int(jpeg_quality)
        self._ffmpeg = shutil.which("ffmpeg")
        self._ffprobe = shutil.which("ffprobe")

        self._lock = threading.Lock()
        self._segments: list[Segment] = []
        self._enabled = bool(self.cfg["enabled"])
        self._recording = False
        self._available = bool(self._ffmpeg)
        self._audio_active = False
        self._audio_backend = "none"
        self._audio_device = "silence"
        self._audio_error: str | None = None
        self._last_error: str | None = (
            None if self._ffmpeg else "未找到 ffmpeg，循环录像不可用"
        )

        self._queue: queue.Queue = queue.Queue(maxsize=30)
        self._stop_event = threading.Event()
        self._started = False
        self._feeder_thread: threading.Thread | None = None
        self._watcher_thread: threading.Thread | None = None

        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._session_id: int = 0
        self._session_start_ms: int = 0
        self._csv_path: Path | None = None
        self._finalized_parts: set[str] = set()
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._rnnoise_model = _RNNOISE_MODEL
        self._export_lock = threading.Lock()
        self._export_cache: dict[tuple[int, int], tuple[Path, float]] = {}

        self._recover_leftover_parts()
        self._reload_segments()
        self._prune_expired()
        self._prune_exports()

    # ---- 启动 / 停止 / 热开关 ----

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
        self._feeder_thread = threading.Thread(
            target=self._feeder_loop, name="recorder-feeder", daemon=True
        )
        self._watcher_thread = threading.Thread(
            target=self._watcher_loop, name="recorder-watcher", daemon=True
        )
        self._feeder_thread.start()
        self._watcher_thread.start()
        log.info(
            "循环录像就绪：enabled=%s retention=%.1fh segment=%ds audio=%s(%s)",
            self._enabled,
            self.cfg["retention_hours"],
            self.cfg["segment_seconds"],
            self.cfg["audio"],
            self.cfg["audio_backend"],
        )

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._stop_event.set()
        self._enqueue_sentinel()
        if self._feeder_thread is not None and self._feeder_thread.is_alive():
            self._feeder_thread.join(timeout=8.0)
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            self._watcher_thread.join(timeout=4.0)
        self._stop_ffmpeg()
        self._recover_leftover_parts()
        self._reload_segments()
        with self._lock:
            self._recording = False

    def set_enabled(self, enabled: bool) -> dict:
        enabled = bool(enabled)
        with self._lock:
            prev = self._enabled
            self._enabled = enabled
        if prev and not enabled:
            self._drain_queue()
            self._stop_ffmpeg()
            self._recover_leftover_parts()
            self._reload_segments()
        log.info("循环录像已%s", "开启" if enabled else "暂停")
        return self.status()

    def push_frame(self, frame) -> None:
        """非阻塞接收采集帧，队列满时丢弃最旧帧，绝不反压摄像头线程。"""
        with self._lock:
            if not self._enabled or not self._started or not self._available:
                return
        if self._stop_event.is_set():
            return
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(frame)
            except queue.Full:
                pass

    # ---- 队列与 FFmpeg 推流线程 ----

    def _enqueue_sentinel(self) -> None:
        while True:
            try:
                self._queue.put_nowait(None)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    return

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def _encode_frame_jpeg(self, frame) -> bytes | None:
        if self.cfg["stream_source"] == "raw":
            raw = getattr(frame, "raw", None)
            if raw is None:
                return getattr(frame, "jpeg", None)
            ok, buf = cv2.imencode(
                ".jpg", raw, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality]
            )
            return buf.tobytes() if ok else None
        return getattr(frame, "jpeg", None)

    def _audio_candidates(self) -> list[tuple[str, str, list[str]]]:
        silent = (
            "none",
            "silence",
            ["-f", "lavfi", "-re", "-i", "anullsrc=channel_layout=mono:sample_rate=24000"],
        )
        if not self.cfg["audio"] or self.cfg["audio_backend"] == "none":
            return [silent]

        backend = self.cfg["audio_backend"]
        dev = self.cfg["audio_device"]
        dev = "default" if dev in ("", "auto") else dev

        if backend == "lavfi":
            return [
                (
                    "lavfi",
                    "anullsrc",
                    ["-f", "lavfi", "-re", "-i", "anullsrc=channel_layout=mono:sample_rate=24000"],
                )
            ]

        candidates: list[tuple[str, str, list[str]]] = []
        if backend == "pulse":
            candidates.append(("pulse", dev, ["-f", "pulse", "-thread_queue_size", "512", "-i", dev]))
        elif backend == "alsa":
            candidates.append(("alsa", dev, ["-f", "alsa", "-thread_queue_size", "1024", "-i", dev]))
        elif backend == "avfoundation":
            inp = dev if dev.startswith(":") else (":0" if dev == "default" else f":{dev}")
            candidates.append(("avfoundation", inp, ["-f", "avfoundation", "-i", inp]))
        else:
            system = platform.system()
            if system == "Darwin":
                inp = dev if dev.startswith(":") else (":0" if dev == "default" else f":{dev}")
                candidates.append(("avfoundation", inp, ["-f", "avfoundation", "-i", inp]))
            else:
                env = _ffmpeg_env()
                pulse_sock = Path(env.get("XDG_RUNTIME_DIR", "")) / "pulse" / "native"
                if pulse_sock.exists() or "PULSE_SERVER" in env:
                    candidates.append(("pulse", dev, ["-f", "pulse", "-thread_queue_size", "512", "-i", dev]))
                candidates.append(("alsa", dev, ["-f", "alsa", "-thread_queue_size", "1024", "-i", dev]))
                if dev == "default":
                    candidates.append(
                        ("alsa", "pipewire", ["-f", "alsa", "-thread_queue_size", "1024", "-i", "pipewire"])
                    )
        candidates.append(silent)
        return candidates

    def _audio_filter(self, backend: str) -> str:
        flt = "aresample=async=1000:first_pts=0"
        if self.cfg["denoise"] and backend not in ("none", "lavfi"):
            if self._rnnoise_model.exists():
                model_arg = str(self._rnnoise_model).replace("\\", "\\\\").replace("'", "\\'")
                flt += f",highpass=f=180,arnndn=m='{model_arg}':mix={self.cfg['denoise_mix']:g},alimiter=limit=0.95"
            else:
                flt += ",highpass=f=180,lowpass=f=7000,afftdn=nr=30:nf=-38:tn=1,alimiter=limit=0.95"
        return flt

    def _start_ffmpeg(self, candidate: tuple[str, str, list[str]]) -> subprocess.Popen | None:
        if not self._ffmpeg:
            return None
        backend, device, audio_args = candidate
        session_id = int(time.time() * 1000)
        csv_path = self.active_dir / f"segments_{session_id}.csv"
        out_pattern = str(self.active_dir / f"seg_{session_id}_%05d.part.mp4")
        fps_str = f"{self.fps:g}"
        gop_str = str(max(1, int(round(self.fps * 2))))

        cmd = [
            self._ffmpeg,
            "-y",
            "-loglevel",
            "warning",
            *audio_args,
            "-use_wallclock_as_timestamps",
            "1",
            "-probesize",
            "65536",
            "-analyzeduration",
            "100000",
            "-thread_queue_size",
            "128",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-i",
            "pipe:0",
            "-map",
            "0:a:0",
            "-map",
            "1:v:0",
            "-vf",
            f"setpts=PTS-STARTPTS,fps={fps_str}",
            "-af",
            self._audio_filter(backend),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "zerolatency",
            "-crf",
            "28",
            "-maxrate",
            "1500k",
            "-bufsize",
            "3000k",
            "-pix_fmt",
            "yuv420p",
            "-g",
            gop_str,
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-ac",
            "1",
            "-ar",
            "24000",
            "-shortest",
            "-f",
            "segment",
            "-segment_time",
            str(self.cfg["segment_seconds"]),
            "-reset_timestamps",
            "1",
            "-segment_format",
            "mp4",
            "-segment_format_options",
            "movflags=+frag_keyframe+empty_moov+default_base_moof",
            "-segment_list",
            str(csv_path),
            "-segment_list_type",
            "csv",
            "-segment_list_flags",
            "+live",
            out_pattern,
        ]

        self._stderr_tail.clear()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=_ffmpeg_env(),
            )
        except OSError as exc:
            with self._lock:
                self._last_error = f"启动 ffmpeg 失败：{exc}"
            return None

        threading.Thread(
            target=self._drain_stderr, args=(proc,), name="recorder-stderr", daemon=True
        ).start()

        with self._proc_lock:
            self._proc = proc
            self._session_id = session_id
            self._session_start_ms = session_id
            self._csv_path = csv_path
            self._finalized_parts.clear()

        with self._lock:
            self._recording = True
            self._audio_backend = backend
            self._audio_device = device
            self._audio_active = backend not in ("none", "lavfi")
            if backend != "none":
                self._audio_error = None
            self._last_error = None

        return proc

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        if proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_tail.append(line)
        except OSError:
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    def _stop_ffmpeg(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        except OSError:
            pass
        with self._proc_lock:
            if self._proc is proc:
                self._proc = None
        with self._lock:
            self._recording = False

    def _feeder_loop(self) -> None:
        candidates = self._audio_candidates()
        cand_idx = 0
        last_jpeg: bytes | None = None
        last_write_mono = 0.0
        proc_started_mono = 0.0

        while not self._stop_event.is_set():
            with self._lock:
                enabled = self._enabled and self._available
            if not enabled:
                self._stop_ffmpeg()
                try:
                    item = self._queue.get(timeout=0.5)
                    if item is None:
                        break
                except queue.Empty:
                    pass
                continue

            try:
                item = self._queue.get(timeout=0.5)
                if item is None:
                    break
                jpeg = self._encode_frame_jpeg(item)
                if jpeg:
                    last_jpeg = jpeg
            except queue.Empty:
                if (
                    self._proc is not None
                    and last_jpeg is not None
                    and time.monotonic() - last_write_mono >= 1.0
                ):
                    jpeg = last_jpeg
                else:
                    continue

            if not jpeg:
                continue

            with self._proc_lock:
                proc = self._proc

            if proc is None or proc.poll() is not None:
                if proc is not None:
                    self._handle_ffmpeg_exit(proc, proc_started_mono)
                    if time.monotonic() - proc_started_mono < 3.0 and cand_idx + 1 < len(candidates):
                        cand_idx += 1
                    else:
                        cand_idx = 0
                        self._stop_event.wait(0.5)
                if self._stop_event.is_set():
                    break
                proc = self._start_ffmpeg(candidates[cand_idx])
                if proc is None:
                    self._stop_event.wait(1.0)
                    continue
                proc_started_mono = time.monotonic()
                with self._proc_lock:
                    self._session_start_ms = int(time.time() * 1000)

            try:
                assert proc.stdin is not None
                proc.stdin.write(jpeg)
                proc.stdin.flush()
                last_write_mono = time.monotonic()
            except (BrokenPipeError, OSError):
                self._handle_ffmpeg_exit(proc, proc_started_mono)
                if time.monotonic() - proc_started_mono < 3.0 and cand_idx + 1 < len(candidates):
                    cand_idx += 1
                else:
                    cand_idx = 0
                    self._stop_event.wait(0.5)

        self._stop_ffmpeg()

    def _handle_ffmpeg_exit(self, proc: subprocess.Popen, started_mono: float) -> None:
        rc = proc.poll()
        tail = " | ".join(self._stderr_tail)
        with self._proc_lock:
            if self._proc is proc:
                self._proc = None
        with self._lock:
            self._recording = False
            if rc not in (0, None):
                msg = tail or f"ffmpeg 退出码 {rc}"
                if self._audio_active and time.monotonic() - started_mono < 3.0:
                    self._audio_error = f"{self._audio_backend}({self._audio_device}): {msg}"
                    log.warning("麦克风音频源 %s 失败，尝试降级：%s", self._audio_backend, msg)
                else:
                    self._last_error = msg
                    log.warning("录像进程退出（%s）：%s", rc, msg)
        self._finalize_session_parts()

    # ---- 分段封口、恢复与保留清理 ----

    def _watcher_loop(self) -> None:
        last_prune = 0.0
        while not self._stop_event.wait(1.0):
            self._finalize_ready_parts()
            now = time.monotonic()
            if now - last_prune >= 60.0:
                self._prune_expired()
                self._prune_exports()
                last_prune = now

    def _read_csv_map(self, csv_path: Path | None) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        if csv_path is None or not csv_path.exists():
            return out
        try:
            with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
                for row in csv.reader(fh):
                    if len(row) < 3:
                        continue
                    try:
                        out[Path(row[0]).name] = (float(row[1]), float(row[2]))
                    except ValueError:
                        continue
        except OSError:
            pass
        return out

    def _finalize_ready_parts(self) -> None:
        with self._proc_lock:
            session_id = self._session_id
            base_ms = self._session_start_ms
            csv_path = self._csv_path
            proc = self._proc

        if not session_id or proc is None:
            return

        parts = sorted(self.active_dir.glob(f"seg_{session_id}_*.part.mp4"))
        if len(parts) <= 1:
            return
        csv_map = self._read_csv_map(csv_path)
        for part in parts[:-1]:
            if part.name in self._finalized_parts:
                continue
            self._finalize_one_part(part, base_ms, csv_map.get(part.name))
            self._finalized_parts.add(part.name)

    def _finalize_session_parts(self) -> None:
        with self._proc_lock:
            session_id = self._session_id
            base_ms = self._session_start_ms
            csv_path = self._csv_path
        if not session_id:
            return
        csv_map = self._read_csv_map(csv_path)
        for part in sorted(self.active_dir.glob(f"seg_{session_id}_*.part.mp4")):
            if part.name not in self._finalized_parts:
                self._finalize_one_part(part, base_ms, csv_map.get(part.name))
                self._finalized_parts.add(part.name)
        if csv_path is not None:
            csv_path.unlink(missing_ok=True)

    def _recover_leftover_parts(self) -> None:
        for csv_path in sorted(self.active_dir.glob("segments_*.csv")):
            m = re.match(r"^segments_(\d+)\.csv$", csv_path.name)
            if not m:
                continue
            sid = m.group(1)
            if not list(self.active_dir.glob(f"seg_{sid}_*.part.mp4")):
                csv_path.unlink(missing_ok=True)

        csv_cache: dict[str, dict[str, tuple[float, float]]] = {}
        for part in sorted(self.active_dir.glob("seg_*.part.mp4")):
            m = _PART_RE.match(part.name)
            if not m:
                continue
            sid = m.group(1)
            with self._proc_lock:
                if self._proc is not None and int(sid) == self._session_id:
                    continue
            if sid not in csv_cache:
                csv_cache[sid] = self._read_csv_map(self.active_dir / f"segments_{sid}.csv")
            self._finalize_one_part(part, int(sid), csv_cache[sid].get(part.name))
            (self.active_dir / f"segments_{sid}.csv").unlink(missing_ok=True)

    def _finalize_one_part(
        self, part: Path, session_base_ms: int, csv_times: tuple[float, float] | None
    ) -> None:
        if not part.exists() or part.stat().st_size == 0:
            part.unlink(missing_ok=True)
            return

        if csv_times is not None and csv_times[1] > csv_times[0]:
            start_ms = session_base_ms + int(round(csv_times[0] * 1000.0))
            end_ms = session_base_ms + int(round(csv_times[1] * 1000.0))
        else:
            dur_ms = _probe_duration_ms(part, self._ffprobe)
            if dur_ms <= 0:
                part.unlink(missing_ok=True)
                return
            end_ms = int(round(part.stat().st_mtime * 1000.0))
            start_ms = max(session_base_ms, end_ms - dur_ms)

        if end_ms <= start_ms:
            part.unlink(missing_ok=True)
            return

        stem = f"rec_{_stamp_from_ms(start_ms)}_{start_ms}_{end_ms}"
        final_path = self.data_dir / f"{stem}.mp4"
        tmp_path = self.data_dir / f".{stem}.{uuid.uuid4().hex[:6]}.tmp.mp4"

        remuxed = False
        if self._ffmpeg:
            try:
                res = subprocess.run(
                    [
                        self._ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-err_detect",
                        "ignore_err",
                        "-i",
                        str(part),
                        "-c",
                        "copy",
                        "-movflags",
                        "+faststart",
                        str(tmp_path),
                    ],
                    capture_output=True,
                    timeout=15,
                )
                remuxed = res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0
            except (OSError, subprocess.SubprocessError):
                remuxed = False

        if remuxed:
            os.replace(tmp_path, final_path)
            part.unlink(missing_ok=True)
        else:
            tmp_path.unlink(missing_ok=True)
            os.replace(part, final_path)

        seg = Segment(
            id=stem,
            path=final_path,
            start_ms=start_ms,
            end_ms=end_ms,
            size_bytes=final_path.stat().st_size,
        )
        with self._lock:
            self._segments.append(seg)
            self._segments.sort(key=lambda s: s.start_ms)
        self._prune_expired()

    def _reload_segments(self) -> None:
        found: list[Segment] = []
        for path in self.data_dir.glob("rec_*.mp4"):
            m = _SEG_RE.match(path.name)
            if not m:
                continue
            start_ms = int(m.group(2))
            end_ms = int(m.group(3))
            if end_ms <= start_ms:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            found.append(
                Segment(id=path.stem, path=path, start_ms=start_ms, end_ms=end_ms, size_bytes=size)
            )
        found.sort(key=lambda s: s.start_ms)
        with self._lock:
            self._segments = found

    def _prune_expired(self) -> None:
        cutoff_ms = int(time.time() * 1000) - int(self.cfg["retention_hours"] * 3600 * 1000)
        removed = False
        with self._lock:
            kept: list[Segment] = []
            for seg in self._segments:
                if seg.end_ms < cutoff_ms:
                    try:
                        seg.path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    removed = True
                else:
                    kept.append(seg)
            if removed:
                self._segments = kept

    def _prune_exports(self) -> None:
        now = time.time()
        files = sorted(
            self.export_dir.glob("clip_*.mp4"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for idx, path in enumerate(files):
            try:
                age = now - path.stat().st_mtime
                if idx >= _MAX_EXPORT_CACHE or age > _EXPORT_TTL_SECONDS:
                    path.unlink(missing_ok=True)
            except OSError:
                pass

    # ---- 查询、回看与任意时段裁剪导出 ----

    def _active_segment_snapshot(
        self, start_ms: int, end_ms: int, temp_dir: Path
    ) -> Segment | None:
        """把当前正在录制的 .part.mp4 复制一份并快封装，使最近几秒立刻可导可看。"""
        with self._proc_lock:
            proc = self._proc
            session_id = self._session_id
            base_ms = self._session_start_ms
            csv_path = self._csv_path

        if proc is None or proc.poll() is not None or not session_id or not self._ffmpeg:
            return None

        parts = sorted(self.active_dir.glob(f"seg_{session_id}_*.part.mp4"))
        if not parts:
            return None
        active_part = parts[-1]
        if not active_part.exists() or active_part.stat().st_size == 0:
            return None

        csv_map = self._read_csv_map(csv_path)
        if active_part.name in csv_map:
            seg_start_ms = base_ms + int(round(csv_map[active_part.name][0] * 1000.0))
        else:
            prev_end_ms = base_ms
            for prev in parts[:-1]:
                if prev.name in csv_map:
                    prev_end_ms = max(prev_end_ms, base_ms + int(round(csv_map[prev.name][1] * 1000.0)))
            seg_start_ms = prev_end_ms

        if seg_start_ms >= end_ms:
            return None

        copied = temp_dir / f"active_{uuid.uuid4().hex[:8]}.part.mp4"
        remuxed = temp_dir / f"active_{uuid.uuid4().hex[:8]}.mp4"
        try:
            shutil.copy2(active_part, copied)
            res = subprocess.run(
                [
                    self._ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-err_detect",
                    "ignore_err",
                    "-i",
                    str(copied),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(remuxed),
                ],
                capture_output=True,
                timeout=10,
            )
            if res.returncode != 0 or not remuxed.exists() or remuxed.stat().st_size == 0:
                return None
            dur_ms = _probe_duration_ms(remuxed, self._ffprobe)
            if dur_ms <= 0:
                return None
            seg_end_ms = seg_start_ms + dur_ms
            if seg_end_ms <= start_ms:
                return None
            return Segment(
                id="active",
                path=remuxed,
                start_ms=seg_start_ms,
                end_ms=seg_end_ms,
                size_bytes=remuxed.stat().st_size,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            copied.unlink(missing_ok=True)

    def status(self) -> dict:
        with self._lock:
            segs = list(self._segments)
            enabled = self._enabled
            recording = self._recording
            available = self._available
            audio_active = self._audio_active
            audio_backend = self._audio_backend
            audio_device = self._audio_device
            audio_error = self._audio_error
            last_error = self._last_error

        total_bytes = sum(s.size_bytes for s in segs)
        earliest_ms = segs[0].start_ms if segs else None
        latest_ms = segs[-1].end_ms if segs else None
        return {
            "enabled": enabled,
            "recording": recording,
            "available": available,
            "retention_hours": self.cfg["retention_hours"],
            "segment_seconds": self.cfg["segment_seconds"],
            "stream_source": self.cfg["stream_source"],
            "max_export_hours": self.cfg["max_export_hours"],
            "segments": len(segs),
            "total_bytes": total_bytes,
            "earliest_ms": earliest_ms,
            "latest_ms": latest_ms,
            "earliest_ts": _iso_from_ms(earliest_ms) if earliest_ms else None,
            "latest_ts": _iso_from_ms(latest_ms) if latest_ms else None,
            "audio": {
                "configured": self.cfg["audio"],
                "active": audio_active,
                "backend": audio_backend,
                "device": audio_device,
                "denoise": self.cfg["denoise"],
                "denoise_mix": self.cfg["denoise_mix"],
                "rnnoise": bool(self.cfg["denoise"] and self._rnnoise_model.exists()),
                "error": audio_error,
            },
            "last_error": last_error,
        }

    def list_segments(
        self, start_ms: int | None = None, end_ms: int | None = None
    ) -> list[dict]:
        with self._lock:
            segs = list(self._segments)
        out = []
        for seg in segs:
            if start_ms is not None and seg.end_ms <= start_ms:
                continue
            if end_ms is not None and seg.start_ms >= end_ms:
                continue
            out.append(seg.as_dict())
        return out

    def segment_path(self, segment_id: str) -> Path | None:
        if not segment_id or "/" in segment_id or "\\" in segment_id or ".." in segment_id:
            return None
        stem = segment_id[:-4] if segment_id.endswith(".mp4") else segment_id
        if not _SEG_RE.match(f"{stem}.mp4"):
            return None
        path = self.data_dir / f"{stem}.mp4"
        return path if path.exists() else None

    def export_clip(self, start_ms: int, end_ms: int) -> Path:
        if not self._ffmpeg:
            raise RecorderError("未找到 ffmpeg，无法导出视频")
        if start_ms >= end_ms:
            raise RecorderError("结束时间必须晚于开始时间")
        max_ms = int(self.cfg["max_export_hours"] * 3600 * 1000)
        if end_ms - start_ms > max_ms:
            raise RecorderError(f"单次导出时长不能超过 {self.cfg['max_export_hours']:g} 小时")

        cache_key = (int(start_ms), int(end_ms))
        with self._export_lock:
            now_mono = time.monotonic()
            expired_keys = [
                key
                for key, (cached_path, created_ts) in self._export_cache.items()
                if (now_mono - created_ts) >= _CLIP_CACHE_TTL_SECONDS or not cached_path.exists()
            ]
            for key in expired_keys:
                self._export_cache.pop(key, None)

            cached = self._export_cache.get(cache_key)
            if cached is not None:
                cached_path, _ = cached
                if cached_path.exists() and cached_path.stat().st_size > 0:
                    return cached_path

            with self._lock:
                candidates = [
                    seg for seg in self._segments if seg.end_ms > start_ms and seg.start_ms < end_ms
                ]

            active_temp = self._active_segment_snapshot(start_ms, end_ms, self.export_dir)
            if active_temp is not None:
                candidates.append(active_temp)
                candidates.sort(key=lambda s: s.start_ms)

            entries: list[tuple[Path, float, float]] = []
            for seg in candidates:
                seg_dur = (seg.end_ms - seg.start_ms) / 1000.0
                inpoint = max(0.0, (start_ms - seg.start_ms) / 1000.0)
                outpoint = min(seg_dur, (end_ms - seg.start_ms) / 1000.0)
                if outpoint - inpoint >= 0.05:
                    entries.append((seg.path, inpoint, outpoint))

            if not entries:
                if active_temp is not None:
                    active_temp.path.unlink(missing_ok=True)
                raise RecorderError("所选时间段内没有可用录像")

            self._prune_exports()
            nonce = uuid.uuid4().hex[:8]
            concat_file = self.export_dir / f"concat_{nonce}.txt"
            tmp_out = self.export_dir / f"tmp_{nonce}.mp4"
            final_out = self.export_dir / f"clip_{start_ms}_{end_ms}_{nonce}.mp4"

            try:
                lines = ["ffconcat version 1.0"]
                for path, inpoint, outpoint in entries:
                    escaped = str(path.resolve()).replace("'", "'\\''")
                    lines.append(f"file '{escaped}'")
                    lines.append(f"inpoint {inpoint:.3f}")
                    lines.append(f"outpoint {outpoint:.3f}")
                concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

                res = subprocess.run(
                    [
                        self._ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(concat_file),
                        "-c",
                        "copy",
                        "-avoid_negative_ts",
                        "make_zero",
                        "-movflags",
                        "+faststart",
                        str(tmp_out),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if res.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
                    detail = (res.stderr or "").strip() or f"exit {res.returncode}"
                    raise RecorderError(f"导出拼接失败：{detail}")
                os.replace(tmp_out, final_out)
                self._export_cache[cache_key] = (final_out, time.monotonic())
                return final_out
            except subprocess.TimeoutExpired as exc:
                raise RecorderError("导出视频超时，请缩小时间范围重试") from exc
            finally:
                concat_file.unlink(missing_ok=True)
                tmp_out.unlink(missing_ok=True)
                if active_temp is not None:
                    active_temp.path.unlink(missing_ok=True)
