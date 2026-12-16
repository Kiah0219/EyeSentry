"""HTTP / WebSocket 层。

只通过 Runtime 暴露的操作访问业务；流式接口与页面资源都在这里，
换成 C++ 侧车时本文件不需要改。
"""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from camera import CameraError, list_sources
from coco_labels import COCO_ZH
from detector import _UNSET
from recorder import RecorderError, parse_time_param
from runtime import Runtime, start_runtime
from settings import BASE_DIR, CHANNELS, CONFIG_PATH, load_config

BOUNDARY = "frame"
MJPEG_TYPE = f"multipart/x-mixed-replace; boundary={BOUNDARY}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if getattr(app.state, "runtime", None) is None:
        app.state.runtime = start_runtime(app.state.config)
    runtime: Runtime = app.state.runtime
    runtime._loop = asyncio.get_running_loop()
    try:
        yield
    finally:
        runtime.stop()


app = FastAPI(title="EyeSentry", lifespan=lifespan)
app.state.config = load_config(CONFIG_PATH) if CONFIG_PATH.exists() else {}
app.state.runtime = None


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/status")
def status(request: Request):
    runtime: Runtime = request.app.state.runtime
    detector = runtime.detector
    det_summary = {"backend": "none"}
    if detector is not None:
        det_summary = detector.summary()
        det_summary["class_options"] = [
            {"id": index, "name": name} for index, name in enumerate(COCO_ZH)
        ]
    camera = runtime.info.as_dict()
    camera["default_source"] = str(runtime.default_source)
    camera["is_default"] = str(runtime.info.source) == str(runtime.default_source)
    recorder = getattr(runtime, "recorder", None)
    return JSONResponse(
        {
            "camera": camera,
            "stream": runtime.stream.stats(),
            "detector": det_summary,
            "channel": runtime.channel,
            "alerts": runtime.alerts.count(),
            "recorder": recorder.status() if recorder is not None else {"enabled": False, "recording": False, "available": False},
        }
    )


@app.get("/api/cameras")
def list_cameras(request: Request):
    runtime: Runtime = request.app.state.runtime
    items = list_sources(
        active_source=runtime.info.source,
        default_source=runtime.default_source,
    )
    return JSONResponse(
        {
            "default_source": str(runtime.default_source),
            "current": {"backend": runtime.info.backend, "source": runtime.info.source},
            "items": items,
        }
    )


class CameraSwitchBody(BaseModel):
    backend: str = "uvc"
    source: int | str


@app.post("/api/camera")
def switch_camera(request: Request, body: CameraSwitchBody):
    runtime: Runtime = request.app.state.runtime
    try:
        info = runtime.switch_camera(body.backend, body.source)
    except CameraError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    return JSONResponse(
        {
            "camera": info.as_dict(),
            "default_source": str(runtime.default_source),
            "ok": True,
        }
    )


@app.get("/api/snapshot.jpg")
def snapshot(request: Request, raw: bool = False):
    runtime: Runtime = request.app.state.runtime
    frame = runtime.stream.latest()
    if frame is None:
        return JSONResponse({"detail": "还没有画面"}, status_code=503)
    image = runtime.stream.encode_jpeg(frame.raw) if raw else frame.jpeg
    if image is None:
        return JSONResponse({"detail": "JPEG 编码失败"}, status_code=503)
    return Response(
        content=image,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Seq": str(frame.seq),
            "X-Frame-Age-Ms": str(int((time.time() - frame.ts) * 1000)),
        },
    )


@app.get("/api/state")
def live_state(request: Request):
    runtime: Runtime = request.app.state.runtime
    frame = runtime.stream.latest()
    dwell = {}
    if runtime.detector is not None:
        dwell = {t["tid"]: t["dwell_seconds"] for t in runtime.detector.dwell.state()}
    targets = [
        {
            "tid": box.get("tid"),
            "cls": box.get("cls"),
            "name": box.get("name"),
            "conf": box.get("conf"),
            "xyxy": box.get("xyxy"),
            "dwell_seconds": dwell.get(box.get("tid"), 0.0),
        }
        for box in (frame.boxes if frame else [])
    ]
    return JSONResponse(
        {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "frame_age_s": round(time.time() - frame.ts, 2) if frame else None,
            "frame_seq": frame.seq if frame else None,
            "snapshot_url": "/api/snapshot.jpg" if frame else None,
            "raw_snapshot_url": "/api/snapshot.jpg?raw=1" if frame else None,
            "people": sum(1 for t in targets if t["cls"] == 0),
            "targets": targets,
            "last_alert": runtime.last_alert,
        }
    )


@app.get("/api/alerts")
def list_alerts(request: Request, limit: int = 50):
    runtime: Runtime = request.app.state.runtime
    limit = max(1, min(int(limit), 500))
    return JSONResponse(runtime.alerts.list(limit=limit))


@app.get("/api/alerts/{alert_id}/snapshot.jpg")
def alert_snapshot(request: Request, alert_id: str):
    runtime: Runtime = request.app.state.runtime
    path = runtime.alerts.snapshot_path(alert_id)
    if path is None:
        return JSONResponse({"detail": "截图不存在"}, status_code=404)
    return FileResponse(path, media_type="image/jpeg")


@app.get("/audio/{name}.mp3")
def audio(request: Request, name: str):
    runtime: Runtime = request.app.state.runtime
    if not name or "/" in name or "\\" in name or ".." in name:
        return JSONResponse({"detail": "非法文件名"}, status_code=400)
    path = runtime.tts.audio_dir / f"{name}.mp3"
    if not path.exists():
        return JSONResponse({"detail": "音频不存在"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg")


@app.post("/api/settings")
async def update_settings(request: Request):
    runtime: Runtime = request.app.state.runtime
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"detail": "请求体必须是合法 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"detail": "请求体必须是 JSON 对象"}, status_code=400)

    detector = runtime.detector
    recorder = getattr(runtime, "recorder", None)
    new_detect = _UNSET
    new_channel = _UNSET
    new_classes = _UNSET
    new_conf = _UNSET
    new_record = _UNSET

    # 阶段 1：先把所有字段校验并规范化到局部变量，任一项非法直接 400，零副作用
    if "detect" in body:
        if detector is None:
            return JSONResponse(
                {"detail": "检测器未启动（detector.backend: none），无法开关检测"},
                status_code=400,
            )
        if not isinstance(body["detect"], bool):
            return JSONResponse({"detail": "detect 必须是布尔值"}, status_code=400)
        new_detect = body["detect"]

    if "channel" in body and body["channel"] is not None:
        channel = body["channel"]
        if not isinstance(channel, str) or channel not in CHANNELS:
            return JSONResponse(
                {"detail": f"channel 只能是 {' / '.join(CHANNELS)}"},
                status_code=400,
            )
        new_channel = channel

    if "classes" in body and detector is not None:
        raw = [] if body["classes"] is None else body["classes"]
        if not isinstance(raw, list):
            return JSONResponse({"detail": "classes 必须是类别编号数组"}, status_code=400)
        parsed: set[int] = set()
        for item in raw:
            if isinstance(item, bool):
                return JSONResponse({"detail": "classes 必须是类别编号数组"}, status_code=400)
            try:
                cls_id = int(item)
            except (TypeError, ValueError):
                return JSONResponse({"detail": "classes 必须是类别编号数组"}, status_code=400)
            if 0 <= cls_id < len(COCO_ZH):
                parsed.add(cls_id)
        new_classes = sorted(parsed)

    if "conf" in body and detector is not None:
        raw_conf = body["conf"]
        if isinstance(raw_conf, bool):
            return JSONResponse({"detail": "conf 必须是数字"}, status_code=400)
        try:
            conf = float(raw_conf)
        except (TypeError, ValueError):
            return JSONResponse({"detail": "conf 必须是数字"}, status_code=400)
        if math.isnan(conf) or math.isinf(conf):
            return JSONResponse({"detail": "conf 必须是数字"}, status_code=400)
        new_conf = min(max(conf, 0.01), 0.99)

    if "record" in body:
        if recorder is None:
            return JSONResponse({"detail": "录像模块未启动"}, status_code=400)
        if not isinstance(body["record"], bool):
            return JSONResponse({"detail": "record 必须是布尔值"}, status_code=400)
        new_record = body["record"]

    # 阶段 2：全部校验通过后再原子应用；检测器锁放入线程池，避免阻塞事件循环
    if detector is not None:
        if any(v is not _UNSET for v in (new_classes, new_conf, new_detect)):
            summary = await asyncio.to_thread(
                detector.update_settings,
                classes=new_classes,
                conf=new_conf,
                enabled=new_detect,
            )
        else:
            summary = detector.summary()
    else:
        summary = None

    if new_channel is not _UNSET:
        runtime.channel = new_channel

    if new_record is not _UNSET and recorder is not None:
        rec_status = await asyncio.to_thread(recorder.set_enabled, new_record)
    else:
        rec_status = recorder.status() if recorder is not None else None

    return JSONResponse(
        {
            "channel": runtime.channel,
            "classes": summary["classes"] if summary else [],
            "conf": summary["conf"] if summary else None,
            "enabled": summary["enabled"] if summary else None,
            "record": rec_status["enabled"] if rec_status else None,
        }
    )


@app.get("/api/recordings")
def list_recordings(request: Request, start: str | None = None, end: str | None = None):
    runtime: Runtime = request.app.state.runtime
    recorder = getattr(runtime, "recorder", None)
    if recorder is None:
        return JSONResponse({"detail": "录像模块未启动"}, status_code=503)
    try:
        start_ms = parse_time_param(start) if start else None
        end_ms = parse_time_param(end) if end else None
    except RecorderError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    return JSONResponse(
        {
            **recorder.status(),
            "segments": recorder.list_segments(start_ms=start_ms, end_ms=end_ms),
        }
    )


@app.get("/api/recordings/segments/{segment_id}")
def get_recording_segment(request: Request, segment_id: str):
    runtime: Runtime = request.app.state.runtime
    recorder = getattr(runtime, "recorder", None)
    if recorder is None:
        return JSONResponse({"detail": "录像模块未启动"}, status_code=503)
    if not segment_id or "/" in segment_id or "\\" in segment_id or ".." in segment_id:
        return JSONResponse({"detail": "非法录像文件名"}, status_code=400)
    path = recorder.segment_path(segment_id)
    if path is None:
        return JSONResponse({"detail": "录像分段不存在"}, status_code=404)
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/recordings/clip.mp4")
async def export_recording_clip(
    request: Request,
    start: str,
    end: str,
    download: bool = False,
):
    runtime: Runtime = request.app.state.runtime
    recorder = getattr(runtime, "recorder", None)
    if recorder is None:
        return JSONResponse({"detail": "录像模块未启动"}, status_code=503)
    try:
        start_ms = parse_time_param(start)
        end_ms = parse_time_param(end)
    except RecorderError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    try:
        path = await asyncio.to_thread(recorder.export_clip, start_ms, end_ms)
    except RecorderError as exc:
        msg = str(exc)
        code = 404 if "没有可用录像" in msg else 400
        return JSONResponse({"detail": msg}, status_code=code)

    if download:
        return FileResponse(
            path,
            media_type="video/mp4",
            filename=f"EyeSentry_{start_ms}_{end_ms}.mp4",
        )
    return FileResponse(path, media_type="video/mp4")


@app.websocket("/ws/alerts")
async def ws_alerts(websocket: WebSocket):
    runtime: Runtime = websocket.app.state.runtime
    await websocket.accept()
    client = runtime.register_client()
    try:
        while True:
            payload = await client.get()
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        pass
    finally:
        runtime.unregister_client(client)
        try:
            await websocket.close()
        except RuntimeError:
            pass


def _mjpeg_chunk(jpeg: bytes) -> bytes:
    return (
        b"--" + BOUNDARY.encode() + b"\r\n"
        b"Content-Type: image/jpeg\r\n"
        b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n"
        + jpeg + b"\r\n"
    )


@app.get("/stream")
def video_stream(request: Request):
    stream = request.app.state.runtime.stream

    def gen():
        for frame in stream.frames():
            yield _mjpeg_chunk(frame.jpeg)

    return StreamingResponse(gen(), media_type=MJPEG_TYPE)


@app.get("/stream/raw")
def raw_video_stream(request: Request):
    stream = request.app.state.runtime.stream

    def gen():
        # 只在有人看时编码，没客户端时这段代码不跑，不额外占 CPU
        for frame in stream.frames():
            jpeg = stream.encode_jpeg(frame.raw)
            if jpeg is not None:
                yield _mjpeg_chunk(jpeg)

    return StreamingResponse(gen(), media_type=MJPEG_TYPE)
