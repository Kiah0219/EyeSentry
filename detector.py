"""检测：YOLO 推理与跟踪、停留判定、画框、中文标签。

对外两个入口：
  process(frame) -> (annotated, boxes)   推理 + 画框
  update_dwell(boxes, now) -> [事件]      停留判定

boxes 的字段就是二期 C++ 侧车的跨进程协议字段（PRD 7.8），另有 tid——跟踪
留在 Python，所以 tid 由本文件补上，C++ 不产出它。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from coco_labels import name_of

log = logging.getLogger(__name__)

PERSON_CLS = 0
_UNSET = object()

# 标签用 RGB，画到 PIL 图上
_PALETTE = (
    (255, 99, 71), (64, 200, 120), (70, 150, 255), (255, 190, 60),
    (200, 120, 255), (90, 220, 220), (255, 130, 190), (140, 200, 90),
)

_FONT_CANDIDATES = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)


class DetectorError(RuntimeError):
    pass


@dataclass(frozen=True)
class Detection:
    cls: int
    name: str
    conf: float
    xyxy: tuple
    tid: int | None = None

    def as_dict(self) -> dict:
        return {
            "cls": self.cls,
            "name": self.name,
            "conf": round(self.conf, 3),
            "xyxy": [int(v) for v in self.xyxy],
            "tid": self.tid,
        }


@dataclass(frozen=True)
class DwellEvent:
    """一次停留事件：同一帧内所有满足条件的目标合并成一条（F-22）。"""

    people: int
    dwell_seconds: float
    tids: tuple = field(default_factory=tuple)


class DwellTracker:
    """停留判定（PRD 7.5）。纯时间逻辑，不碰像素，也不依赖跟踪器实现。

    只对带 tid 的目标计时——没有 ID 就无法跨帧确认是「同一个人」。
    """

    def __init__(
        self,
        seconds: float = 5.0,
        cooldown_seconds: float = 30.0,
        lost_tolerance_seconds: float = 2.0,
    ):
        self.seconds = float(seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.lost_tolerance_seconds = float(lost_tolerance_seconds)
        self._first_seen: dict[int, float] = {}
        self._last_seen: dict[int, float] = {}
        self._last_trigger: dict[int, float] = {}
        self._lock = threading.Lock()
        log.info(
            "停留判定：阈值 %.1fs 冷却 %.0fs 丢失容忍 %.1fs",
            self.seconds, self.cooldown_seconds, self.lost_tolerance_seconds,
        )

    def update(self, boxes, now: float) -> list[DwellEvent]:
        with self._lock:
            for box in boxes:
                if box.get("cls") != PERSON_CLS:
                    continue
                tid = box.get("tid")
                if tid is None:
                    continue
                self._last_seen[tid] = now
                self._first_seen.setdefault(tid, now)

            due = []
            for tid, first in self._first_seen.items():
                if now - first < self.seconds:
                    continue
                if now - self._last_trigger.get(tid, float("-inf")) < self.cooldown_seconds:
                    continue
                due.append(tid)

            for tid in due:
                self._last_trigger[tid] = now

            for tid in list(self._first_seen):
                if now - self._last_seen.get(tid, now) > self.lost_tolerance_seconds:
                    del self._first_seen[tid]
                    self._last_seen.pop(tid, None)
                    self._last_trigger.pop(tid, None)

            if not due:
                return []
            return [DwellEvent(people=len(due), dwell_seconds=self.seconds, tids=tuple(due))]

    def seconds_for(self, tid: int | None, now: float) -> float:
        """已停留秒数，用于画面显示（F-23）。"""
        with self._lock:
            if tid is None or tid not in self._first_seen:
                return 0.0
            return now - self._first_seen[tid]

    def state(self, now: float | None = None) -> list[dict]:
        """仍在计时的目标及已停留秒数，供 /api/state 读取。"""
        now = time.monotonic() if now is None else now
        with self._lock:
            return [
                {"tid": tid, "dwell_seconds": round(now - first, 1)}
                for tid, first in self._first_seen.items()
            ]

    def reset(self) -> None:
        """换相机后旧画面里的 ID 全部作废，不能接着原来的秒数继续算。"""
        with self._lock:
            self._first_seen.clear()
            self._last_seen.clear()
            self._last_trigger.clear()


def _find_font() -> str | None:
    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            return path
    return None


def _ensure_model(model_path: Path) -> None:
    if model_path.exists():
        return
    model_path.parent.mkdir(parents=True, exist_ok=True)
    log.info("模型 %s 不存在，尝试下载（约 6 MB）", model_path.name)
    try:
        from ultralytics.utils.downloads import attempt_download_asset

        attempt_download_asset(str(model_path))
    except Exception as exc:
        raise DetectorError(
            f"下载模型失败：{exc}。可手动下载 {model_path.name} 放到 {model_path.parent}/"
        ) from exc
    if not model_path.exists():
        raise DetectorError(f"模型未就绪，请把 {model_path.name} 放到 {model_path.parent}/")


class PyDetector:
    def __init__(
        self,
        model_path,
        conf: float = 0.4,
        imgsz: int = 640,
        classes=None,
        dwell: dict | None = None,
        threads: int | None = None,
        detect_every_n: int = 1,
        enabled: bool = True,
    ):
        if not isinstance(enabled, bool):
            raise ValueError("detector.enabled 必须是布尔值")

        if threads is not None:
            if isinstance(threads, bool):
                raise ValueError("detector.threads 必须是正整数")
            try:
                threads = int(threads)
            except (TypeError, ValueError) as exc:
                raise ValueError("detector.threads 必须是正整数") from exc
            if threads < 1:
                raise ValueError("detector.threads 必须是正整数")

        if isinstance(detect_every_n, bool):
            raise ValueError("detector.detect_every_n 必须是正整数")
        try:
            detect_every_n = int(detect_every_n)
        except (TypeError, ValueError) as exc:
            raise ValueError("detector.detect_every_n 必须是正整数") from exc
        if detect_every_n < 1:
            raise ValueError("detector.detect_every_n 必须是正整数")

        model_path = Path(model_path)
        _ensure_model(model_path)
        try:
            from ultralytics import YOLO
        except ImportError as exc:
            raise DetectorError("未安装 ultralytics，执行 pip install -r requirements.txt") from exc

        self._threads = threads
        self._detect_every_n = detect_every_n
        self._frame_idx = 0
        self._cached_boxes: list[Detection] = []
        self._force_infer = False
        self._torch = None
        if self._threads is not None:
            import torch

            if not torch.cuda.is_available():
                os.environ["OMP_NUM_THREADS"] = str(self._threads)
                torch.set_num_threads(self._threads)
                self._torch = torch
                log.info("PyTorch CPU 推理线程数：%d", self._threads)

        self._conf = conf
        self._imgsz = imgsz
        self._classes = [int(c) for c in classes] if classes else None
        is_onnx = model_path.suffix.lower() == ".onnx"
        self._model = YOLO(str(model_path), task="detect") if is_onnx else YOLO(str(model_path))
        if is_onnx and self._threads is not None:
            import onnxruntime as ort

            orig_session = ort.InferenceSession
            num_threads = self._threads

            def _patched_session(path_or_bytes, sess_options=None, *args, **kwargs):
                opts = sess_options if sess_options is not None else ort.SessionOptions()
                opts.intra_op_num_threads = num_threads
                opts.inter_op_num_threads = 1
                opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
                opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
                return orig_session(path_or_bytes, opts, *args, **kwargs)

            ort.InferenceSession = _patched_session
            try:
                self._model.track(
                    np.zeros((imgsz, imgsz, 3), dtype=np.uint8),
                    conf=conf,
                    imgsz=imgsz,
                    classes=self._classes,
                    persist=True,
                    tracker="bytetrack.yaml",
                    verbose=False,
                )
            finally:
                ort.InferenceSession = orig_session
            try:
                self._model.predictor.trackers = []
            except AttributeError:
                pass
            log.info("ONNX Runtime CPU 推理线程数：%d", self._threads)
        self._enabled = enabled
        # _lock 只序列化推理与 ByteTrack trackers；配置/状态走无阻塞 _state_lock
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._reset_pending = False
        self._epoch = 0

        dwell = dwell or {}
        self.dwell = DwellTracker(
            seconds=dwell.get("seconds", 5.0),
            cooldown_seconds=dwell.get("cooldown_seconds", 30.0),
            lost_tolerance_seconds=dwell.get("lost_tolerance_seconds", 2.0),
        )

        self._font_path = _find_font()
        if self._font_path is None:
            log.warning("找不到中文字体，标签将显示英文。可在系统装上 Noto CJK 后重启")
        self._font_cache = {}
        self._label_cache: dict[tuple[str, tuple[int, int, int], int], np.ndarray] = {}
        self.model_name = model_path.name
        log.info(
            "检测器就绪：%s enabled=%s conf=%.2f imgsz=%d detect_every_n=%d 白名单=%s",
            model_path.name, self._enabled, conf, imgsz, self._detect_every_n, self._classes or "全部",
        )

    def _summary_locked(self) -> dict:
        return {
            "backend": "python",
            "model": self.model_name,
            "conf": self._conf,
            "imgsz": self._imgsz,
            "classes": list(self._classes) if self._classes is not None else None,
            "enabled": self._enabled,
            "labels": "chinese" if self._font_path else "english",
            "tracker": "bytetrack",
            "dwell_seconds": self.dwell.seconds,
            "threads": getattr(self, "_threads", None),
            "detect_every_n": getattr(self, "_detect_every_n", 1),
        }

    def summary(self) -> dict:
        with self._state_lock:
            return self._summary_locked()

    def _request_reset_locked(self) -> None:
        self._epoch += 1
        self._reset_pending = True
        self.dwell.reset()

    def _clear_trackers_locked(self) -> None:
        with self._state_lock:
            if not self._reset_pending:
                return
            self._reset_pending = False
        self._cached_boxes = []
        self._frame_idx = 0
        try:
            self._model.predictor.trackers = []
        except AttributeError:
            # 还没跑过第一帧，没有 predictor/trackers，无需清理
            pass

    def _try_clear_trackers_nonblocking(self) -> None:
        if self._lock.acquire(blocking=False):
            try:
                self._clear_trackers_locked()
            finally:
                self._lock.release()

    def process(self, frame):
        with self._state_lock:
            if not self._enabled:
                return frame, []
            conf = self._conf
            imgsz = self._imgsz
            classes = list(self._classes) if self._classes is not None else None
            epoch = self._epoch
            force_infer = getattr(self, "_force_infer", False)
            if force_infer:
                self._force_infer = False

        with self._lock:
            self._clear_trackers_locked()
            detect_every_n = getattr(self, "_detect_every_n", 1)
            frame_idx = getattr(self, "_frame_idx", 0)
            run_infer = force_infer or (detect_every_n <= 1) or (frame_idx % detect_every_n == 0)
            self._frame_idx = frame_idx + 1

            if run_infer:
                torch_mod = getattr(self, "_torch", None)
                if torch_mod is not None and torch_mod.get_num_threads() != self._threads:
                    torch_mod.set_num_threads(self._threads)
                result = self._model.track(
                    frame,
                    conf=conf,
                    imgsz=imgsz,
                    classes=classes,
                    persist=True,
                    tracker="bytetrack.yaml",
                    verbose=False,
                )[0]

                ids = result.boxes.id
                boxes = []
                for index, box in enumerate(result.boxes):
                    cls_id = int(box.cls.item())
                    x1, y1, x2, y2 = (float(v) for v in box.xyxy[0].tolist())
                    boxes.append(
                        Detection(
                            cls=cls_id,
                            name=name_of(cls_id, chinese=self._font_path is not None),
                            conf=float(box.conf.item()),
                            xyxy=(x1, y1, x2, y2),
                            tid=int(ids[index].item()) if ids is not None else None,
                        )
                    )
                self._cached_boxes = list(boxes)
            else:
                boxes = list(getattr(self, "_cached_boxes", []))

        with self._state_lock:
            if not self._enabled or self._epoch != epoch:
                return frame, []

        return self._draw(frame, boxes), [b.as_dict() for b in boxes]

    def update_dwell(self, boxes, now: float | None = None) -> list[DwellEvent]:
        with self._state_lock:
            if not self._enabled:
                return []
        return self.dwell.update(boxes, now if now is not None else time.monotonic())

    def set_enabled(self, enabled: bool) -> bool:
        """暂停/恢复检测（F-48）。恢复时从头计时，不沿用暂停前的 ID 与秒数。"""
        with self._state_lock:
            self._enabled = bool(enabled)
            self._request_reset_locked()
            res = self._enabled
        self._try_clear_trackers_nonblocking()
        log.info("检测已%s", "恢复" if res else "暂停")
        return res

    def reset_tracking(self) -> None:
        """清掉 ByteTrack 的轨迹与停留计时，供相机切换 / 开关检测后重新开始计数。"""
        with self._state_lock:
            self._request_reset_locked()
        self._try_clear_trackers_nonblocking()
        log.info("跟踪状态已重置")

    def set_classes(self, classes) -> list[int]:
        """热改白名单（F-16）。下一帧生效，不需要重启。"""
        with self._state_lock:
            self._classes = [int(c) for c in classes] if classes else None
            self._force_infer = True
            log.info("白名单已更新：%s", self._classes or "全部")
            return list(self._classes) if self._classes else []

    def set_conf(self, conf: float) -> float:
        with self._state_lock:
            self._conf = float(conf)
            self._force_infer = True
            log.info("置信度阈值已更新：%.2f", self._conf)
            return self._conf

    def update_settings(self, *, classes=_UNSET, conf=_UNSET, enabled=_UNSET) -> dict:
        """原子应用多个检测设置，避免推理中途读到半套配置，也不等待推理锁。"""
        need_clear = False
        with self._state_lock:
            if classes is not _UNSET:
                self._classes = [int(c) for c in classes] if classes else None
                self._force_infer = True
                log.info("白名单已更新：%s", self._classes or "全部")
            if conf is not _UNSET:
                self._conf = float(conf)
                self._force_infer = True
                log.info("置信度阈值已更新：%.2f", self._conf)
            if enabled is not _UNSET:
                self._enabled = bool(enabled)
                self._request_reset_locked()
                need_clear = True
                log.info("检测已%s", "恢复" if self._enabled else "暂停")
            snapshot = self._summary_locked()
        if need_clear:
            self._try_clear_trackers_nonblocking()
            log.info("跟踪状态已重置")
        return snapshot

    def _font(self, size: int):
        if self._font_path is None:
            return None
        font = self._font_cache.get(size)
        if font is None:
            try:
                font = ImageFont.truetype(self._font_path, size)
            except OSError:
                font = ImageFont.truetype(self._font_path, size, index=0)
            self._font_cache[size] = font
        return font

    def _label(self, det: Detection, now: float) -> str:
        text = f"{det.name} {det.conf:.2f}"
        if det.cls == PERSON_CLS and det.tid is not None:
            seconds = self.dwell.seconds_for(det.tid, now)
            if seconds >= 0.5:
                text += f" · {seconds:.1f}s"
        return text

    def _render_label_bgr(
        self, text: str, rgb_color: tuple[int, int, int], font_size: int
    ) -> np.ndarray:
        cache = getattr(self, "_label_cache", None)
        if cache is None:
            cache = {}
            self._label_cache = cache
        key = (text, rgb_color, font_size)
        cached = cache.get(key)
        if cached is not None:
            return cached

        font = self._font(font_size)
        left, top, right, bottom = font.getbbox(text)
        box_w = max(1, right - left)
        box_h = max(1, bottom - top)
        pill = Image.new("RGB", (box_w + 10, box_h + 8), rgb_color)
        ImageDraw.Draw(pill).text((5 - left, 4 - top), text, font=font, fill=(16, 16, 16))
        bgr = np.asarray(pill)[:, :, ::-1].copy()
        if len(cache) >= 256:
            cache.clear()
        cache[key] = bgr
        return bgr

    def _draw(self, frame, detections):
        if not detections:
            return frame

        if self._font_path is None:
            return self._draw_cv(frame, detections)

        # 原始帧要留给 /api/snapshot.jpg?raw=1 与 /stream/raw，不能就地画
        out = frame.copy()
        now = time.monotonic()
        img_h, img_w = out.shape[:2]
        font_size = max(14, img_h // 40)
        thickness = max(2, img_h // 360)

        for det in detections:
            ix1, iy1, ix2, iy2 = (int(v) for v in det.xyxy)
            rgb = _PALETTE[det.cls % len(_PALETTE)]
            bgr = (rgb[2], rgb[1], rgb[0])
            cv2.rectangle(out, (ix1, iy1), (ix2, iy2), bgr, thickness)

            pill = self._render_label_bgr(self._label(det, now), rgb, font_size)
            ph, pw = pill.shape[:2]
            tx = max(0, min(ix1, img_w - 1))
            ty = iy1 - ph
            if ty < 0:
                ty = max(0, iy1 + 2)
            x2 = min(img_w, tx + pw)
            y2 = min(img_h, ty + ph)
            if x2 > tx and y2 > ty:
                out[ty:y2, tx:x2] = pill[: y2 - ty, : x2 - tx]

        return out

    def _draw_cv(self, frame, detections):
        # 原始帧要留给 /api/snapshot.jpg?raw=1 与 /stream/raw，不能就地画
        frame = frame.copy()
        now = time.monotonic()
        for det in detections:
            x1, y1, x2, y2 = (int(v) for v in det.xyxy)
            color = _PALETTE[det.cls % len(_PALETTE)]
            color_bgr = (color[2], color[1], color[0])
            cv2.rectangle(frame, (x1, y1), (x2, y2), color_bgr, 2)
            text = self._label(det, now)
            cv2.putText(
                frame, text, (x1 + 4, max(16, y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, color_bgr, 2, cv2.LINE_AA,
            )
        return frame
