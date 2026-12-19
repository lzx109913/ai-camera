"""FastAPI application: REST API, MJPEG live view, web UI."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import BASE_DIR, Settings, ensure_dirs, load
from .intercom import player as intercom_player
from .model_manager import ensure_models_async
from .monitor import MonitoringService

log = logging.getLogger("aicam")

settings: Settings = load()
ensure_dirs(settings)


def _setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    logfile = settings.data_path("logs", "aicam.log")
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        fh = RotatingFileHandler(logfile, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


_setup_logging()
service = MonitoringService(settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("AI Camera starting (data=%s)", settings.data_path())
    # Closing the console window sends CTRL_CLOSE_EVENT, which bypasses the
    # normal shutdown path. Finalise recordings first so MP4s stay playable.
    from .console_guard import install as install_console_guard
    install_console_guard(service.emergency_finalize)
    ensure_models_async(BASE_DIR / "models")
    if settings.autostart:
        try:
            service.start()
        except Exception:
            log.exception("autostart failed")
    yield
    log.info("AI Camera shutting down")
    # 同步收尾：进程退出时后台线程会被直接杀掉，录像必须在这里写完
    # （stop(wait=True) 会等到音轨合成结束）
    service.stop(wait=True)
    service.close()
    intercom_player.stop()


app = FastAPI(title="AI Camera", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
# Ended by the exit button once the recordings are finalised (see __main__).
app.state.uvicorn_server = None


# ---------------------------------------------------------------------------
# pages
# ---------------------------------------------------------------------------
@app.get("/")
def index() -> FileResponse:
    # no-store: 前端资源用 ?v= 版本号做缓存失效，HTML 本身不缓存
    return FileResponse(
        Path(__file__).parent / "static" / "index.html",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/favicon.svg")
def favicon() -> Response:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="14" fill="#0b1220"/>'
        '<circle cx="32" cy="32" r="16" fill="none" stroke="#22d3ee" stroke-width="4"/>'
        '<circle cx="32" cy="32" r="6" fill="#22c55e"/></svg>'
    )
    return Response(svg, media_type="image/svg+xml")


# ---------------------------------------------------------------------------
# control
# ---------------------------------------------------------------------------
@app.get("/api/status")
def api_status() -> JSONResponse:
    return JSONResponse(service.status())


@app.get("/api/intercom/status")
def api_intercom_status() -> JSONResponse:
    """Whether the walkie-talkie speaker output is ready."""
    return JSONResponse(intercom_player.stats())


@app.websocket("/api/intercom")
async def ws_intercom(ws: WebSocket) -> None:
    """Receive browser-captured 16 kHz int16 PCM and play it on the speakers.

    Connections share the same player/queue.
    """
    await ws.accept()
    if not intercom_player.available:
        await ws.send_json({"type": "error", "message": intercom_player.error or "对讲不可用"})
        await ws.close()
        return
    if not intercom_player.start():
        await ws.send_json({"type": "error", "message": intercom_player.error or "无法打开扬声器"})
        await ws.close()
        return
    # 新会话先清掉上一次残留：播放器是全局单例，上一次对讲点"停止"后
    # 队列里可能还有没播完的语音，必须丢弃，否则会在本次开头串音。
    intercom_player.flush()
    # 对讲期间临时暂停人像检测，把 CPU 让给录音/编码/音频播放，
    # 避免高负载下录音中断、预览闪黑、声音断续。断开后一定恢复。
    # 关键：set_talk_pause(True) 之后的所有步骤都必须在 try/finally 内，
    # 否则 send_json 抛异常时 finally 不执行，引用计数永不归零 ->
    # 检测永久暂停。这也是"关掉对讲后检测不自动恢复"的根因之一。
    service.set_talk_pause(True)
    try:
        await ws.send_json({"type": "ready"})
        while True:
            data = await ws.receive_bytes()
            intercom_player.feed(data)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("intercom websocket error: %s", exc)
    finally:
        service.set_talk_pause(False)
        # 不在这里 flush：队列里已缓冲的语音让声卡自然播完，避免"放不全"。
        # 残留只在下一次新会话开始时清掉（见上面的 start 之后）。


@app.post("/api/monitor/start")
def api_start(request: Request) -> JSONResponse:
    return JSONResponse(service.start())


@app.post("/api/monitor/stop")
def api_stop(request: Request) -> JSONResponse:
    return JSONResponse(service.stop())


@app.post("/api/monitor/toggle")
def api_toggle(request: Request) -> JSONResponse:
    return JSONResponse(service.toggle(not service.running))


@app.post("/api/exit")
def api_exit(request: Request) -> JSONResponse:
    """Save and merge every recording, then stop the program.

    Returns at once; the page follows ``exit_stage`` in /api/status and closes
    itself once ``exit_done`` is set (or the server is gone).
    """
    # 结束所有实时画面连接：否则服务要等它们超时才能退出
    global _stream_gen
    _stream_gen += 1
    return JSONResponse(service.request_exit())


def _stop_server() -> None:
    """End the process once the exit button has finished saving recordings.

    ``should_exit`` alone is not enough: a stuck MJPEG stream (or any pending
    request) can keep uvicorn's event loop alive after the graceful shutdown
    starts, leaving the console window open with the page already closed.  The
    recordings are fully finalised by this point, so a short watchdog that
    hard-exits is safe and guarantees the window actually closes.
    """
    def _hard_exit() -> None:
        time.sleep(3)
        # Reaching here means uvicorn did not finish its graceful shutdown.
        # Nothing is being written any more (exit_worker drained the writers),
        # so ending the process cannot leave a half-written MP4.
        log.warning("graceful shutdown stalled; forcing process exit")
        try:
            service.close()
            logging.shutdown()
        finally:
            os._exit(0)

    threading.Thread(target=_hard_exit, name="force-exit", daemon=True).start()

    server = app.state.uvicorn_server
    if server is not None:
        server.should_exit = True
        return
    # Started by some other runner: the recordings are already finalised, so
    # ending the process here is safe.
    service.close()
    logging.shutdown()
    os._exit(0)


service.exit_hook = _stop_server


@app.post("/api/monitor/options")
def api_options(request: Request, camera_enabled: Optional[bool] = None,
                      audio_enabled: Optional[bool] = None,
                      cleanup_mode: Optional[str] = None,
                      min_free_gb: Optional[float] = None,
                      person_conf: Optional[float] = None,
                      face_warning_enabled: Optional[bool] = None,
                      record_max_file_mb: Optional[int] = None,
                      person_detect_enabled: Optional[bool] = None,
                      pause_detect_on_talk: Optional[bool] = None) -> JSONResponse:
    """Control the camera/microphone switches, cleanup policy and thresholds."""
    if cleanup_mode is not None and cleanup_mode not in ("low_space", "overwrite"):
        raise HTTPException(status_code=400, detail="bad cleanup_mode")

    def _choice(value, allowed, name):
        if value is None:
            return None
        try:
            v = round(float(value), 2)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"bad {name}")
        if v not in allowed:
            raise HTTPException(status_code=400, detail=f"bad {name}")
        return v

    min_free_gb = _choice(min_free_gb, service.MIN_FREE_CHOICES, "min_free_gb")
    person_conf = _choice(person_conf, service.CONF_CHOICES, "person_conf")
    if record_max_file_mb is not None:
        if int(record_max_file_mb) not in service.MAX_FILE_CHOICES:
            raise HTTPException(status_code=400, detail="bad record_max_file_mb")
        record_max_file_mb = int(record_max_file_mb)
    return JSONResponse(service.set_toggles(camera_enabled, audio_enabled, cleanup_mode,
                                           min_free_gb, person_conf, face_warning_enabled,
                                           record_max_file_mb, person_detect_enabled,
                                           pause_detect_on_talk))


@app.get("/api/config")
def api_config() -> JSONResponse:
    return JSONResponse({
        "detect_fps": settings.detect_fps,
        "person_conf": settings.person_conf,
        "face_enabled": settings.face_enabled,
        "record_width": settings.record_width,
        "record_height": settings.record_height,
        "record_fps": settings.record_fps,
        "event_clip_seconds": settings.event_clip_seconds,
        "camera_index": settings.camera_index,
        "camera_enabled": bool(getattr(settings, "camera_enabled", True)),
        "audio_enabled": bool(getattr(settings, "audio_enabled", False)),
        "audio_device": getattr(settings, "audio_device", ""),
        "cleanup_mode": getattr(settings, "cleanup_mode", "low_space"),
        "min_free_gb": getattr(settings, "min_free_gb", 0.5),
        "record_max_file_mb": int(getattr(settings, "record_max_file_mb", 100)),
        "person_detect_enabled": bool(getattr(settings, "person_detect_enabled", True)),
        "pause_detect_on_talk": bool(getattr(settings, "pause_detect_on_talk", True)),
    })


# ---------------------------------------------------------------------------
# live view
# ---------------------------------------------------------------------------
_stream_gen = 0          # 只允许最新的一条 MJPEG 连接存活，避免旧连接堆积占满浏览器连接数


@app.get("/stream.mjpg")
async def stream(request: Request) -> StreamingResponse:
    if not service.running:
        raise HTTPException(status_code=409, detail="monitoring is off")

    global _stream_gen
    _stream_gen += 1
    my_gen = _stream_gen

    async def gen():
        boundary = b"--aicamframe\r\n"
        last = -1
        idle = 0
        try:
            while True:
                # 页面刷新/重连后旧连接必须立刻退出，否则浏览器到主机的
                # 6 条连接会被死流占满，状态轮询拿不到响应，看起来像"卡住"。
                if _stream_gen != my_gen:
                    break
                if await request.is_disconnected():
                    break
                jpeg, ver = await asyncio.to_thread(service.preview.wait_frame, last, 0.5)
                if jpeg is None:
                    idle += 1
                    if idle > 10:      # 约 5 秒没有新帧就断开，让页面自己重连
                        break
                    await asyncio.sleep(0.1)
                    continue
                if ver == last:
                    continue
                idle = 0
                last = ver
                yield boundary + b"Content-Type: image/jpeg\r\nContent-Length: " \
                    + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
        finally:
            pass

    return StreamingResponse(
        gen(),
        media_type="multipart/x-mixed-replace; boundary=aicamframe",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                 "Pragma": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/snapshot.jpg")
def api_snapshot(request: Request) -> Response:
    import cv2

    frame, ts, _ = service.camera.get_frame()
    if frame is None:
        raise HTTPException(status_code=503, detail="no frame available")
    img = frame.copy()
    service.draw_overlay(img)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise HTTPException(status_code=500, detail="encode failed")
    return Response(buf.tobytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------
@app.delete("/api/events/all")
def api_events_delete_all(request: Request) -> JSONResponse:
    result = service.delete_all_events()
    return JSONResponse({"ok": True, **result})


@app.get("/api/events")
def api_events(request: Request, day: Optional[str] = None,
                     limit: int = Query(200, ge=1, le=1000)) -> JSONResponse:
    rows = service.store.list(day=day, limit=limit)
    for r in rows:
        r["has_snapshot"] = bool(r.get("snapshot") and service.event_path(r["snapshot"]) and
                                 service.event_path(r["snapshot"]).exists())
        r["has_clip"] = bool(r.get("clip") and service.event_path(r["clip"]) and
                             service.event_path(r["clip"]).exists())
    return JSONResponse({"events": rows, "days": service.store.days(), "count": len(rows)})


@app.get("/api/events/{event_id}")
def api_event(event_id: int, request: Request) -> JSONResponse:
    ev = service.store.get(event_id)
    if not ev:
        raise HTTPException(status_code=404, detail="event not found")
    return JSONResponse(ev)


@app.get("/api/events/{event_id}/snapshot")
def api_event_snapshot(event_id: int, request: Request) -> FileResponse:
    ev = service.store.get(event_id)
    if not ev or not ev.get("snapshot"):
        raise HTTPException(status_code=404, detail="snapshot not found")
    p = service.event_path(ev["snapshot"])
    if not p or not p.exists():
        raise HTTPException(status_code=404, detail="snapshot missing on disk")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})


@app.get("/api/events/{event_id}/clip")
def api_event_clip(event_id: int, request: Request) -> FileResponse:
    ev = service.store.get(event_id)
    if not ev or not ev.get("clip"):
        raise HTTPException(status_code=404, detail="clip not found")
    p = service.event_path(ev["clip"])
    if not p or not p.exists():
        raise HTTPException(status_code=404, detail="clip missing on disk")
    return FileResponse(p, media_type="video/mp4")


@app.delete("/api/events/{event_id}")
def api_event_delete(event_id: int, request: Request) -> JSONResponse:
    ev = service.store.delete(event_id)
    if not ev:
        raise HTTPException(status_code=404, detail="event not found")
    for key in ("snapshot", "clip"):
        p = service.event_path(ev.get(key) or "")
        if p and p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    return JSONResponse({"deleted": event_id})


# ---------------------------------------------------------------------------
# recordings
# ---------------------------------------------------------------------------
@app.delete("/api/recordings/all")
def api_recordings_delete_all(request: Request) -> JSONResponse:
    result = service.delete_all_recordings()
    return JSONResponse({"ok": True, **result})


@app.get("/api/recordings")
def api_recordings(request: Request) -> JSONResponse:
    stats = service.storage_stats()
    rec_dir = settings.data_path("recordings")
    files = []
    for p in sorted(rec_dir.glob("*.mp4"), reverse=True):
        # 跳过 ffmpeg 的临时产物：录音模式的 .video.mp4、合成中的 .mux.mp4、
        # 分段合并中的 .merge.mp4。它们收尾后会变成正式文件名。
        if p.name.endswith((".mux.mp4", ".merge.mp4")):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        files.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "day": p.name.split("_part")[0].removesuffix(".mp4").removesuffix("_audio"),
            "kind": "audio" if "_audio" in p.stem else "video",
        })
    return JSONResponse({"files": files, "storage": stats})


@app.post("/api/storage/open")
def api_storage_open(request: Request) -> JSONResponse:
    """Open the actual recordings folder in Explorer (storage path unchanged)."""
    rec_dir = settings.data_path("recordings")
    rec_dir.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", str(rec_dir)], close_fds=True)
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(rec_dir)], close_fds=True)
        elif shutil.which("open"):
            subprocess.Popen(["open", str(rec_dir)], close_fds=True)
        else:
            raise RuntimeError("no file manager available")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"cannot open file manager: {exc}")
    return JSONResponse({"ok": True, "path": str(rec_dir)})


@app.post("/api/recordings/{name}/locate")
def api_recording_locate(name: str, request: Request) -> JSONResponse:
    """Open Explorer with this recording selected; storage location is unchanged."""
    if ("/" in name or "\\" in name or ".." in name or '"' in name
            or any(ord(c) < 32 for c in name)):
        raise HTTPException(status_code=400, detail="bad file name")
    rec_dir = settings.data_path("recordings")
    p = rec_dir / name
    if not p.exists() or p.resolve().parent != rec_dir.resolve():
        raise HTTPException(status_code=404, detail="recording not found")
    try:
        # 带引号的字符串形式对中文/空格路径最稳；文件名已严格校验，无注入风险。
        subprocess.Popen(f'explorer /select,"{p}"', close_fds=True)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"cannot open file manager: {exc}")
    return JSONResponse({"ok": True, "path": str(p)})


@app.get("/api/recordings/{name}")
def api_recording(name: str, request: Request) -> FileResponse:
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(status_code=400, detail="bad file name")
    p = settings.data_path("recordings", name)
    if not p.exists():
        raise HTTPException(status_code=404, detail="recording not found")
    return FileResponse(p, media_type="video/mp4", filename=name)


@app.get("/api/health")
def api_health() -> JSONResponse:
    return JSONResponse({"ok": True, "running": service.running,
                         "camera": service.camera.status,
                         "time": datetime.now().isoformat(timespec="seconds")})


def _open_browser_when_ready(port: int) -> None:
    """Open the UI only after uvicorn really accepts connections.

    Opening the browser first (as the old .bat did) shows a connection-error
    page while Python is still importing/downloading; users then had to
    refresh by hand. A successful TCP connect means the app is ready.
    """
    url = f"http://127.0.0.1:{port}/"
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.2)
    else:
        log.warning("server did not become ready; please open %s yourself", url)
        return
    log.info("server ready, opening %s", url)
    try:
        webbrowser.open(url)
    except Exception:
        log.exception("could not open the browser; please open %s yourself", url)


if __name__ == "__main__":
    import uvicorn

    if "--open-browser" in sys.argv[1:]:
        threading.Thread(target=_open_browser_when_ready, args=(settings.port,),
                         name="open-browser", daemon=True).start()

    # Run through the Server object so the exit button can stop it
    # (`should_exit`) once the recordings are finalised.
    server = uvicorn.Server(uvicorn.Config(
        app, host=settings.host, port=settings.port,
        log_level="info", access_log=False,
    ))
    app.state.uvicorn_server = server
    server.run()
