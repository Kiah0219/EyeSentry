"""告警留痕：一条事件 = 一条记录 + 一张带框截图（PRD F-34~F-37）。

存储只用一个 JSONL 加一个截图目录，不引数据库——50 条记录的量级，SQLite 是过度设计。
"""

from __future__ import annotations

from collections import deque
import itertools
import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
import time

import cv2

log = logging.getLogger(__name__)

MAX_ALERTS = 2000
MAX_SNAPSHOTS = MAX_ALERTS
SNAPSHOT_QUALITY = 85
PRUNE_INTERVAL_SECONDS = 30.0


class Alerts:
    def __init__(
        self,
        data_dir: Path,
        max_records: int = MAX_ALERTS,
        retention_hours: float | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.snapshot_dir = self.data_dir / "snapshots"
        self.audio_dir = self.data_dir / "audio"
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl = self.data_dir / "alerts.jsonl"
        self.max_records = max(1, int(max_records))
        self.retention_seconds = (
            float(retention_hours) * 3600.0
            if retention_hours is not None and float(retention_hours) > 0
            else None
        )
        self._lock = threading.Lock()
        self._pending_ids: set[str] = set()
        self._records: deque[dict] = deque(maxlen=self.max_records)
        self._counter = 0
        self._disk_lines = 0
        self._last_prune_ts = 0.0
        self._load_existing()

    def _load_existing(self) -> None:
        valid_count = 0
        max_counter = 0
        modified = False
        if self.jsonl.exists():
            with self.jsonl.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        modified = True
                        continue
                    if not isinstance(rec, dict) or "id" not in rec:
                        modified = True
                        continue
                    valid_count += 1
                    try:
                        max_counter = max(max_counter, int(str(rec["id"]).rsplit("-", 1)[-1]))
                    except ValueError:
                        pass
                    self._records.append(rec)

        for rec in self._records:
            if rec.get("snapshot_url") and not (self.snapshot_dir / f"{rec['id']}.jpg").exists():
                rec["snapshot_url"] = None
                modified = True

        self._counter = max(max_counter, valid_count)
        self._disk_lines = valid_count

        expired = self._prune_expired_locked(force=True)
        if not expired:
            if valid_count > self.max_records or (modified and self.jsonl.exists()):
                self._rewrite_jsonl_locked()
            self._prune_media_locked()

    def _rewrite_jsonl_locked(self) -> None:
        tmp = self.jsonl.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in self._records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, self.jsonl)
        self._disk_lines = len(self._records)

    def reserve_id(self) -> str:
        """先占一个 ID，音频与截图都以它命名，再写记录。"""
        now = datetime.now().astimezone()
        with self._lock:
            self._counter += 1
            alert_id = f"{now:%Y%m%d-%H%M%S}-{self._counter}"
            self._pending_ids.add(alert_id)
            return alert_id

    def release_id(self, alert_id: str) -> None:
        """事件中途失败未落盘时释放占位 ID。"""
        with self._lock:
            self._pending_ids.discard(alert_id)

    def create(self, alert_id: str, frame, people: int, dwell_seconds: float, text: str, audio_url: str | None) -> dict:
        """frame 是带框的 BGR 图；people/dwell 来自 DwellEvent。"""
        now = datetime.now().astimezone()
        with self._lock:
            snapshot = self.snapshot_dir / f"{alert_id}.jpg"
            record = {
                "id": alert_id,
                "ts": now.isoformat(timespec="seconds"),
                "people": people,
                "dwell_seconds": dwell_seconds,
                "text": text,
                "audio_url": audio_url,
                "snapshot_url": f"/api/alerts/{alert_id}/snapshot.jpg",
            }
            ok, buf = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), SNAPSHOT_QUALITY]
            )
            if ok:
                snapshot.write_bytes(buf.tobytes())
            else:
                log.warning("告警截图编码失败，本条记录无图")
                record["snapshot_url"] = None

            self._records.append(record)
            self._pending_ids.discard(alert_id)
            expired = self._prune_expired_locked(force=True)
            if not expired:
                if self._disk_lines >= self.max_records:
                    self._rewrite_jsonl_locked()
                else:
                    with self.jsonl.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    self._disk_lines += 1
                self._prune_media_locked()

        log.info("告警 %s：%d 人，%.1fs", alert_id, people, dwell_seconds)
        return dict(record)

    def _record_ts(self, rec: dict) -> float | None:
        raw = rec.get("ts")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()

    def _prune_expired_locked(self, force: bool = False) -> bool:
        if self.retention_seconds is None:
            return False
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_prune_ts) < PRUNE_INTERVAL_SECONDS:
            return False
        self._last_prune_ts = now_mono
        cutoff = time.time() - self.retention_seconds
        kept = [
            rec for rec in self._records
            if (ts := self._record_ts(rec)) is None or ts >= cutoff
        ]
        if len(kept) == len(self._records):
            return False
        self._records = deque(kept, maxlen=self.max_records)
        if self.jsonl.exists() or self._records:
            self._rewrite_jsonl_locked()
        else:
            self._disk_lines = 0
        self._prune_media_locked()
        return True

    def count(self) -> int:
        with self._lock:
            self._prune_expired_locked(force=False)
            return len(self._records)

    def list(self, limit: int = 50) -> list[dict]:
        limit = max(0, int(limit))
        if limit == 0:
            return []
        with self._lock:
            self._prune_expired_locked(force=False)
            return [dict(rec) for rec in itertools.islice(reversed(self._records), limit)]

    def snapshot_path(self, alert_id: str) -> Path | None:
        # 只接受自家 ID，避免路径穿越
        if not alert_id or "/" in alert_id or "\\" in alert_id or ".." in alert_id:
            return None
        path = self.snapshot_dir / f"{alert_id}.jpg"
        return path if path.exists() else None

    def _prune_media_locked(self) -> None:
        keep_ids = {str(rec["id"]) for rec in self._records} | self._pending_ids
        keep_audio = set(keep_ids)
        for rec in self._records:
            audio_url = rec.get("audio_url")
            if audio_url:
                keep_audio.add(Path(str(audio_url)).stem)

        for stale in self.snapshot_dir.glob("*.jpg"):
            if stale.stem not in keep_ids:
                try:
                    stale.unlink()
                except OSError:
                    pass
        for stale in self.audio_dir.glob("*.mp3"):
            if stale.stem not in keep_audio:
                try:
                    stale.unlink()
                except OSError:
                    pass
