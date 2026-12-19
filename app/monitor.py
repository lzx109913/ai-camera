"""Monitoring service: capture fan-out, detection loop, events, retention."""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

from .camera import CameraManager
from . import config as _config
from .config import Settings, ensure_dirs, save
from .detector import Detection, FaceDetector, PersonDetector
from .recorder import (AudioOnlyRecorder, ClipRecorder, DailyRecorder,
                       _no_merge_marker, imwrite_unicode, merge_day_segments,
                       recover_unfinished)
from .storage import EventStore
from .voice import play_face_warning

log = logging.getLogger("aicam.monitor")

GREEN = (80, 220, 90)
RED = (60, 60, 230)
CYAN = (230, 230, 60)
WHITE = (245, 245, 245)


@dataclass
class Snapshot:
    persons: int = 0
    faces: int = 0
    detections: list[Detection] = field(default_factory=list)
    face_boxes: list[Detection] = field(default_factory=list)
    ts: float = 0.0


class PreviewStreamer:
    """Encodes one annotated JPEG per tick and shares it with all viewers."""

    def __init__(self, camera: CameraManager, service: "MonitoringService", fps: int, quality: int) -> None:
        self.camera = camera
        self.service = service
        self.fps = max(1, fps)
        self.quality = quality
        self._lock = threading.Lock()
        self._jpeg: Optional[bytes] = None
        self._version = 0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.last_encode_ms = 0.0
        # 最近一次有人取流的时间。无人观看时跳过 JPEG 编码（720p 编码是常驻
        # CPU 大头之一），有人打开页面/APP 取流时立刻恢复，最多延迟一个 tick。
        self._last_consumer = 0.0

    def start(self) -> None:
        self._stop.clear()
        # 给一个初始编码宽限期：页面刚打开时缓存里已经有帧，首屏不用等。
        self._last_consumer = time.time()
        self._thread = threading.Thread(target=self._run, name="preview", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._thread = None
        self._last_consumer = 0.0
        with self._lock:
            self._jpeg = None

    def wait_frame(self, after_version: int = -1, timeout: float = 2.0) -> tuple[Optional[bytes], int]:
        # 任何取流请求（网页、APP、快照）都视为"有人在看"，唤醒编码线程。
        self._last_consumer = time.time()
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self._jpeg is not None and self._version != after_version:
                    return self._jpeg, self._version
            time.sleep(0.02)
        with self._lock:
            return self._jpeg, self._version

    @property
    def has_consumer(self) -> bool:
        """Whether somebody fetched a frame recently (within IDLE_GRACE)."""
        return (time.time() - self._last_consumer) < self.IDLE_GRACE

    # 距上次取流超过这个秒数就认为没人观看，暂停编码。要比前端取流间隔
    # (0.5s 超时就再取) 大得多，避免正常观看被误判成空闲。
    IDLE_GRACE = 3.0

    def _run(self) -> None:
        interval = 1.0 / self.fps
        last_seq = -1
        while not self._stop.is_set():
            # 无人观看：不 copy 帧、不画 overlay、不编码，只低频检查是否有人来了。
            if not self.has_consumer:
                self._stop.wait(0.25)
                continue
            t0 = time.time()
            try:
                frame, ts, seq = self.camera.get_frame()
                if frame is not None and seq != last_seq:
                    last_seq = seq
                    img = frame.copy()
                    self.service.draw_overlay(img)
                    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
                    if ok:
                        with self._lock:
                            self._jpeg = buf.tobytes()
                            self._version += 1
                        self.last_encode_ms = round((time.time() - t0) * 1000, 1)
            except Exception:
                # This thread is the only preview writer: it must survive anything.
                log.exception("preview encoding failed")
                self._stop.wait(0.2)
            dt = time.time() - t0
            self._stop.wait(max(0.005, interval - dt))


def _min_free_gb(settings: Settings) -> float:
    """Configured free-space trigger line in GB (bad values fall back to 500MB)."""
    try:
        return float(getattr(settings, "min_free_gb", 0.5))
    except (TypeError, ValueError):
        return 0.5


class Retention:
    """Keeps the disk from filling up.

    There is no age-based deletion: recordings stay until the disk drops below
    the trigger line, and then the storage policy decides what goes
    (``low_space`` drops the oldest whole day, ``overwrite`` removes the oldest
    files one by one).
    """

    CHECK_SECONDS = 15     # 满额覆盖要等到空间真的不够时及时接上，所以查得勤一些
    HEADROOM = 64 * 1024 * 1024   # extra room kept for the writer in overwrite mode

    def __init__(self, settings: Settings, store: EventStore,
                 free_bytes: Optional[Callable[[], int]] = None,
                 protected: Optional[Callable[[], list[Path]]] = None) -> None:
        self.s = settings
        self.store = store
        self.free_bytes = free_bytes      # injectable for tests
        self.protected = protected        # files a writer holds open right now
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_run: float = 0.0
        self.last_emergency: dict = {}  # 最近一次磁盘不足自动清理

    def _free(self) -> int:
        if self.free_bytes is not None:
            return int(self.free_bytes())
        return shutil.disk_usage(self.s.data_path("recordings")).free

    def _low(self, extra_bytes: int = 0) -> bool:
        return self._free() < _min_free_gb(self.s) * 1024 ** 3 + extra_bytes

    def _overwrite_mode(self) -> bool:
        return getattr(self.s, "cleanup_mode", "low_space") == "overwrite"

    def start(self) -> None:
        self._stop.clear()
        t = self._thread
        if t is not None and t.is_alive():
            return  # 已有清理线程在跑，复用它，避免重复线程
        self._thread = threading.Thread(target=self._run, name="retention", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.cleanup()
            except Exception:
                log.exception("storage cleanup failed")
            self._stop.wait(self.CHECK_SECONDS)

    def cleanup(self) -> dict:
        """Apply the storage policy once; returns what was removed."""
        if self._overwrite_mode():
            freed, files = self._overwrite_oldest()
        elif self._low():
            freed, files = self._delete_oldest_day()
        else:
            freed, files = 0, 0
        self.last_run = time.time()
        return {"freed_bytes": freed, "removed_files": files}

    def _delete_oldest_day(self) -> tuple[int, int]:
        """low_space mode: remove the oldest whole day in one go."""
        freed = 0
        removed_total = 0
        rec_dir = self.s.data_path("recordings")
        days = sorted({_parse_day(p.name) for p in rec_dir.glob("*.mp4")} - {None})
        for day in days:
            if day >= date.today():
                continue
            removed = 0
            for p in rec_dir.glob(f"{day.isoformat()}*.mp4"):
                try:
                    freed += p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            removed_total += removed
            shutil.rmtree(self.s.data_path("events", day.isoformat()), ignore_errors=True)
            self.store.purge_day(day)
            self.last_emergency = {
                "at": time.time(),
                "mode": "low_space",
                "day": day.isoformat(),
                "files": removed,
                "freed_bytes": freed,
            }
            log.warning("low disk space: dropped %s", day)
            if not self._low():
                break
        return freed, removed_total

    def _overwrite_oldest(self) -> tuple[int, int]:
        """overwrite mode: delete oldest files one by one until there is room.

        This behaves like dashcam loop recording: it keeps as much recent
        footage as possible instead of dropping an entire day at once, and
        does it silently (no "disk full" notice, like a dashcam).
        """
        rec_dir = self.s.data_path("recordings")
        if not self._low(self.HEADROOM):
            return 0, 0

        candidates: list[tuple[date, float, Path]] = []
        for p in list(rec_dir.glob("*.mp4")) + list(rec_dir.glob("*.wav")):
            day = _parse_day(p.name)
            if day is None:
                continue
            try:
                candidates.append((day, p.stat().st_mtime, p))
            except OSError:
                continue
        candidates.sort(key=lambda x: (x[0], x[1]))  # oldest day, then oldest file

        freed = 0
        removed = 0
        touched_days: set[date] = set()
        # Windows refuses to delete a file a writer holds open; other systems
        # do not, so the files being recorded right now are skipped explicitly
        # instead of relying on the sharing violation.
        busy = set(self.protected()) if self.protected else set()
        for day, _mtime, p in candidates:
            if not self._low(self.HEADROOM):
                break
            if p in busy:
                continue
            try:
                size = p.stat().st_size
                p.unlink()
            except OSError:
                continue  # 正在写入的文件在 Windows 上删不掉，下一轮再试
            freed += size
            removed += 1
            touched_days.add(day)

        # 某一天的录像全部覆盖后，连同事件截图/片段和数据库记录一起清掉
        for day in sorted(touched_days):
            if day >= date.today():
                continue
            if any(_parse_day(q.name) == day for q in rec_dir.glob("*.mp4")):
                continue
            ev_dir = self.s.data_path("events", day.isoformat())
            if ev_dir.exists():
                for f in ev_dir.rglob("*"):
                    if f.is_file():
                        try:
                            freed += f.stat().st_size
                        except OSError:
                            pass
                shutil.rmtree(ev_dir, ignore_errors=True)
            self.store.purge_day(day)

        if removed:
            log.info("storage: overwrote %d oldest file(s), freed %d MB",
                     removed, freed // (1024 * 1024))
        return freed, removed


class MonitoringService:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        ensure_dirs(settings)
        # 上次被强关（关窗口/结束进程）时来不及合成音轨，这里先补齐，
        # 再把历史分段合并回每天一个文件。
        recover_unfinished(settings.data_path("recordings"))
        merge_day_segments(settings.data_path("recordings"))

        self.store = EventStore(settings.data_path("events.db"))
        self.camera = CameraManager(
            index=settings.camera_index,
            width=settings.capture_width,
            height=settings.capture_height,
            fps=settings.capture_fps,
            fourcc=settings.fourcc,
        )
        self.detector = PersonDetector(
            Path(__file__).resolve().parent.parent / "models",
            conf=settings.person_conf,
            size=settings.detect_size,
        )
        self.faces = FaceDetector(
            Path(__file__).resolve().parent.parent / "models" / "face_detection_yunet_2023mar.onnx",
            conf=settings.face_conf,
        )
        self.preview = PreviewStreamer(self.camera, self, settings.stream_fps, settings.stream_quality)
        self.retention = Retention(settings, self.store, protected=self._open_recording_files)

        self._lock = threading.RLock()
        self._running = False
        # 开关切换时"停止-重启"流水线要花几秒（关摄像头/收尾录像/重开设备），
        # 必须放到工作线程里执行，否则请求线程被卡住、页面和实时画面一起假死。
        self._pipeline_lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self._switch_thread: Optional[threading.Thread] = None
        self._switch_again = False
        self._switching = False
        self._switch_started = 0.0
        self._switch_stage = ""        # 当前切换进行到哪一步（页面展示用）
        self._switch_timeout = False   # 切换超时被强制复位（页面提示用）
        self._applied_camera = False   # 流水线实际按哪个摄像头开关启动的
        self._pipeline_up = False      # 采集/录像流水线当前是否真的在跑
        self._pipeline_up_at = 0.0     # 流水线最近一次起来的时间（判断摄像头是否还在开）
        self.started_at: float = 0.0
        self.recorder: Optional[DailyRecorder] = None
        self._audio_only: Optional[AudioOnlyRecorder] = None
        self._detect_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._audio_device = ""
        self._audio_bitrate = getattr(settings, "audio_bitrate", "64k")
        # 降级原因：程序自动降低规格时记录下来，供页面提示
        self._audio_fallback = ""   # 没有配置麦克风 -> 无声录像
        self._audio_lost_seen = False  # 录音进程退出只记一次日志
        self._face_reduced = False  # CPU 忙 -> 人脸检测隔帧运行
        # 对讲时临时暂停人像检测：引用计数（多个对讲连接时只在最后一个断开后恢复）。
        # 这是运行时状态，不改用户的 person_detect_enabled 持久设置，对讲结束自动恢复。
        self._talk_pause_refs = 0
        self._talk_pause_lock = threading.Lock()
        # 人脸提示音：只在“刚看到人脸”时让网页播报一次，避免反复响
        self._face_seen = False
        self._face_warning_last = 0.0
        self._face_warning_seq = 0

        self.snapshot = Snapshot()
        self._active_event: Optional[int] = None
        self._event_started: float = 0.0
        self._event_last_seen: float = 0.0
        self._event_max_persons = 0
        self._event_max_faces = 0
        self._event_best_score = 0.0
        self.events_today_cache = 0
        # status() 每 2 秒被前端轮询，其中 storage_stats() 要遍历录像目录里
        # 所有 mp4 并 stat + 磁盘用量查询。缓存短时结果避免反复扫描磁盘：
        # TTL 到期或保留期清理刚跑过（last_run 变化）就重算。
        self._storage_cache: tuple[float, float, dict] = (0.0, 0.0, {})
        # 还在写盘的事件片段（含已结束、正在收尾的那个）及其"再多录 1.5 秒"的定时器
        self._clip: Optional[ClipRecorder] = None   # 当前正在接收画面的片段
        self._clips: set[ClipRecorder] = set()
        self._clip_timers: set[threading.Timer] = set()
        # 安全退出：先把录像收尾合成做完，再结束程序
        self._exiting = False
        self._exit_stage = ""
        self._exit_done = False
        self.exit_hook: Optional[Callable[[], None]] = None   # 由 main.py 设置：结束服务进程

    # -- lifecycle -------------------------------------------------------
    def _resolve_audio_device(self) -> str:
        """Return the configured microphone name, or "" for silent recording.

        The microphone is deliberately *not* probed before use. The ffmpeg
        probe needs seconds and times out whenever the CPU is busy (program
        start, model loading, recording), and one timeout used to mute the
        recording with "microphone unavailable" – even right after it had been
        working, when the audio switch was turned on again.

        The real capture decides instead: ffmpeg exits at once with a reason
        when a device cannot be opened, which ``_degradations`` reports.
        """
        if not getattr(self.s, "audio_enabled", False):
            return ""
        device = (getattr(self.s, "audio_device", "") or "").strip()
        if not device:
            self._audio_fallback = "没有指定麦克风设备，本次录像没有声音。"
            log.warning("audio disabled: no microphone configured")
        else:
            self._audio_fallback = ""
        return device

    def _audio_state(self) -> tuple[str, str]:
        """(microphone state, reason) for whichever recorder holds it.

        "off" | "starting" | "flowing" | "lost" – see FfmpegSegment.audio_state.
        """
        rec, only = self.recorder, self._audio_only
        if rec is not None:
            state = rec.audio_state()
            return state, (rec.audio_lost()[1] if state == "lost" else "")
        if only is not None:
            state = only.audio_state()
            return state, (only.error if state == "lost" else "")
        return "off", ""

    def _make_recorder(self) -> DailyRecorder:
        return DailyRecorder(
            self.s.data_path("recordings"),
            self.s.record_width or self.s.capture_width,
            self.s.record_height or self.s.capture_height,
            self.s.record_fps,
            crf=self.s.record_crf,
            maxrate=self.s.record_maxrate,
            max_file_mb=self.s.record_max_file_mb,
            threads=getattr(self.s, "encoder_threads", 0),
            preset=getattr(self.s, "record_preset", "veryfast"),
            audio_device=self._audio_device,
            audio_bitrate=self._audio_bitrate,
        )

    def _stage(self, text: str) -> None:
        """Record what the switch is doing; surfaced in /api/status."""
        self._switch_stage = text

    def _start_components(self) -> None:
        """Start capture/recording pipeline according to the sub-switches.

        None of the slow steps (device open, recorder start, audio mux) may
        hold ``self._lock``: ``status()`` needs it, and a blocked status call
        makes the whole page look frozen.
        """
        self._stop.clear()
        self._audio_bitrate = getattr(self.s, "audio_bitrate", "64k")
        camera_on = bool(getattr(self.s, "camera_enabled", True))
        # 摄像头关闭时依然录音。直接用配置的麦克风，不做探测（见 _resolve_audio_device）。
        if not getattr(self.s, "audio_enabled", False):
            self._audio_device = ""
        else:
            self._audio_device = self._resolve_audio_device()

        had_audio_only = self._audio_only is not None
        if had_audio_only:
            self._stage("收尾录音段")
            self._stop_audio_only(non_blocking=camera_on)

        if camera_on:
            if had_audio_only and self._audio_device:
                # dshow 释放麦克风需要一点时间，否则新录像开头几百毫秒没声音
                time.sleep(0.3)
            self._stage("打开摄像头")
            self.camera.subscribe(self._on_frame)
            self.camera.start()
            self._stage("启动录像")
            rec = self._make_recorder()
            with self._lock:
                self.recorder = rec
            rec.start()
            self.preview.start()
            self._stage("启动检测")
            thread = threading.Thread(
                target=self._detect_loop, name="detect", daemon=True
            )
            with self._lock:
                self._detect_thread = thread
            thread.start()
        else:
            # 摄像头关闭时不打开设备，也不启动检测和视频录像线程
            with self._lock:
                self.recorder = None
                self._detect_thread = None
            self._start_audio_only()
        self._applied_camera = camera_on
        self._pipeline_up = True
        self._pipeline_up_at = time.time()
        self._stage("")
        # 保留期清理只在总开关开启/关闭时启停，切换子开关时不需要重启它

    def _start_audio_only(self) -> None:
        if not self._audio_device:
            return
        self._audio_only = AudioOnlyRecorder(
            self.s.data_path("recordings"), self._audio_device, self._audio_bitrate,
        )
        self._audio_only.start()

    def _stop_audio_only(self, non_blocking: bool = False) -> None:
        """Finalise a microphone-only segment, if one is running.

        With ``non_blocking`` the (possibly slow) audio mux runs on a helper
        thread so a camera switch is not delayed by an 11-minute WAV.
        """
        with self._lock:
            rec, self._audio_only = self._audio_only, None
        if rec is None:
            return

        def _finish() -> None:
            try:
                rec.stop()
            except Exception:
                log.exception("failed to stop audio-only recorder")

        if non_blocking:
            t = threading.Thread(target=_finish, name="audio-finalise", daemon=True)
            t.start()
        else:
            _finish()

    def _stop_components(self) -> list:
        """Stop every running component but leave the master switch untouched.

        Returns the recorders whose finalisation may still be running on
        their own thread, so a caller that is about to exit can wait for them.
        """
        self._stage("停止采集")
        with self._lock:
            self._stop.set()
        if self._detect_thread:
            self._detect_thread.join(timeout=3)
            self._detect_thread = None
        self._close_event(reason="stop")
        # 事件片段平时靠 1.5 秒后的定时器收尾；程序若在这期间退出，片段就成了
        # 没有音轨的半成品，所以停止流水线时直接等它写完
        self._finish_clips(timeout=10)
        self.preview.stop()
        self._stage("收尾录像")
        self._stop_audio_only()
        with self._lock:
            rec, self.recorder = self.recorder, None
        if rec is not None:
            rec.stop()
        self.camera.unsubscribe(self._on_frame)
        self._stage("关闭摄像头")
        self.camera.stop()
        # 检测线程若刚才没来得及退出，可能又开了一个事件：再收一次尾
        self._close_event(reason="stop")
        self._finish_clips(timeout=5)
        self.snapshot = Snapshot()
        self._pipeline_up = False
        self._applied_camera = bool(getattr(self.s, "camera_enabled", True))
        self._stage("")
        return [rec] if rec is not None else []

    def _finish_clips(self, timeout: float) -> None:
        """End every running event clip now and wait until it is written to disk."""
        for timer in list(self._clip_timers):
            timer.cancel()
        self._clip_timers.clear()
        deadline = time.time() + timeout
        for clip in list(self._clips):
            clip.stop()
            clip.wait(max(0.1, deadline - time.time()))

    def _open_recording_files(self) -> list[Path]:
        """Files the recorders are writing right now (never deleted by retention)."""
        files: list[Path] = []
        for writer in (self.recorder, self._audio_only):
            if writer is not None:
                files.extend(writer.open_files)
        return files

    def start(self) -> dict:
        """Turn the master switch on.

        Returns at once: the capture pipeline is brought up by the switch
        worker, so a slow camera open or recorder finalise can never block the
        request (and the page) the way it used to.
        """
        if self._exiting:
            return self.status()      # the program is shutting down
        # 两个子开关都关着时开总开关没有东西可跑：自动把摄像头打开
        with self._lock:
            already = self._running
        if not already and not getattr(self.s, "camera_enabled", True) \
                and not getattr(self.s, "audio_enabled", False):
            self.s.camera_enabled = True
            save(self.s)
            log.info("both sub-switches were off: camera enabled on start")
        with self._lock:
            self._running = True
            if not self.started_at:
                self.started_at = time.time()
        log.info("monitor start requested (camera=%s audio=%s)",
                 getattr(self.s, "camera_enabled", True),
                 bool(getattr(self.s, "audio_enabled", False)))
        self._schedule_switch()
        return self.status()

    def stop(self, wait: bool = False) -> dict:
        """Turn the master switch off.

        The request returns at once; the recorder and camera are finalised by
        the switch worker. ``wait=True`` (interpreter shutdown) finalises
        synchronously – and waits for the sound track to be mixed in – because
        daemon threads die with the process.
        """
        if self._exiting:
            return self.status()
        with self._lock:
            self._running = False
            self.started_at = 0.0
        log.info("monitor stop requested")
        if wait:
            self._stop_later()
        else:
            self._schedule_switch()
        return self.status()

    def _min_gb(self) -> float:
        return _min_free_gb(self.s)

    @staticmethod
    def fmt_limit(gb: float) -> str:
        """500MB / 1GB / 2.5GB"""
        return f"{gb * 1000:.0f} MB" if gb < 1 else f"{gb:g} GB"

    def _stop_async(self, reason: str) -> dict:
        """Master switch off (both sub-switches closed): off now, finalise later."""
        with self._lock:
            self._running = False
            self.started_at = 0.0
        log.info("monitor stop requested (%s)", reason)
        self._schedule_switch()
        return self.status()

    def _stop_later(self) -> None:
        """Synchronous finalisation for interpreter shutdown (``stop(wait=True)``)."""
        with self._pipeline_lock:
            try:
                draining = self._stop_components() if self._pipeline_up else []
                self.retention.stop()
            except Exception:
                log.exception("finalising recordings failed")
                draining = [rec for rec in (self.recorder,) if rec is not None]
        self._wait_finalised(draining, self.FINALISE_WAIT)
        log.info("monitoring stopped")

    FINALISE_WAIT = 120.0    # how long a shutdown waits for the last sound track

    def _wait_finalised(self, draining: list, timeout: float) -> None:
        """Stand by while recorders finish writing (mixing in sound, closing files)."""
        deadline = time.time() + timeout
        for rec in draining:
            try:
                if hasattr(rec, "wait"):
                    rec.wait(max(0.5, deadline - time.time()))
            except Exception:
                log.exception("waiting for a recorder to finish failed")

    def _cleanup_once(self) -> None:
        try:
            self.retention.cleanup()
        except Exception:
            log.exception("cleanup after mode change failed")

    MIN_FREE_CHOICES = (0.2, 0.5, 1.0, 2.0, 3.0, 5.0)   # 清理阈值（GB），0.5 = 500MB
    CONF_CHOICES = (0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8)  # 事件置信度
    MAX_FILE_CHOICES = (20, 50, 100, 200, 500, 1024)     # 录像分段大小（MB），1024 = 1GB
    FACE_WARNING_COOLDOWN = 15.0  # seconds between spoken warnings

    # -- walkie-talkie <-> detection -------------------------------------
    def talk_detect_paused(self) -> bool:
        """Whether detection is currently suppressed for an active talk session."""
        return (self._talk_pause_refs > 0
                and bool(getattr(self.s, "pause_detect_on_talk", True)))

    def set_talk_pause(self, active: bool) -> None:
        """Enter/leave a talk session, pausing detection to free CPU.

        Uses a reference count so several simultaneous intercom connections
        (or a quick reconnect) cannot resume detection while another is still
        talking. ``person_detect_enabled`` itself is never touched — the user's
        switch keeps its state and detection resumes automatically afterwards.
        """
        with self._talk_pause_lock:
            if active:
                self._talk_pause_refs += 1
            else:
                self._talk_pause_refs = max(0, self._talk_pause_refs - 1)
            paused = self.talk_detect_paused()
        if paused:
            # 暂停瞬间清空屏幕上的框和降频提示，避免停留在暂停前的旧检测值；
            # 检测线程里也走同一套关闭分支（喂空列表让进行中的事件按 gap 收尾）。
            with self._lock:
                self.snapshot = Snapshot(0, 0, [], [], time.time())
                self._face_seen = False
                self._face_reduced = False
            log.info("detection paused for intercom (refs=%d)", self._talk_pause_refs)

    def set_toggles(self, camera_enabled: Optional[bool] = None,
                    audio_enabled: Optional[bool] = None,
                    cleanup_mode: Optional[str] = None,
                    min_free_gb: Optional[float] = None,
                    person_conf: Optional[float] = None,
                    face_warning_enabled: Optional[bool] = None,
                    record_max_file_mb: Optional[int] = None,
                    person_detect_enabled: Optional[bool] = None,
                    pause_detect_on_talk: Optional[bool] = None) -> dict:
        """Change the independent camera/audio switches and storage policy."""
        if self._exiting:
            return self.status()      # the program is shutting down
        camera_changed = False
        audio_changed = False
        cleanup_changed = False
        person_changed = False
        warning_changed = False
        segment_changed = False
        detect_changed = False
        talk_pause_changed = False
        with self._lock:
            if camera_enabled is not None:
                value = bool(camera_enabled)
                if value != bool(getattr(self.s, "camera_enabled", True)):
                    self.s.camera_enabled = value
                    camera_changed = True
            if audio_enabled is not None:
                value = bool(audio_enabled)
                if value != bool(getattr(self.s, "audio_enabled", False)):
                    self.s.audio_enabled = value
                    audio_changed = True
            if cleanup_mode in ("low_space", "overwrite"):
                if cleanup_mode != getattr(self.s, "cleanup_mode", "low_space"):
                    self.s.cleanup_mode = cleanup_mode
                    cleanup_changed = True
            if min_free_gb is not None:
                try:
                    value = round(float(min_free_gb), 2)
                except (TypeError, ValueError):
                    value = None
                if value not in self.MIN_FREE_CHOICES:
                    raise ValueError("bad min_free_gb")
                if value != round(self._min_gb(), 2):
                    self.s.min_free_gb = value
                    cleanup_changed = True
            if person_conf is not None:
                try:
                    value = round(float(person_conf), 2)
                except (TypeError, ValueError):
                    value = None
                if value not in self.CONF_CHOICES:
                    raise ValueError("bad person_conf")
                if value != round(float(getattr(self.s, "person_conf", 0.65)), 2):
                    self.s.person_conf = value
                    # 立即生效：检测器每次推理都读 self.conf
                    self.detector.conf = value
                    person_changed = True
                    log.info("person confidence -> %.2f", value)
            if face_warning_enabled is not None:
                value = bool(face_warning_enabled)
                if value != bool(getattr(self.s, "face_warning_enabled", False)):
                    self.s.face_warning_enabled = value
                    warning_changed = True
                    # Turning it on must not replay an old detection.
                    self._face_seen = False
                    log.info("face warning -> %s", "on" if value else "off")
            if record_max_file_mb is not None:
                try:
                    value = int(record_max_file_mb)
                except (TypeError, ValueError):
                    value = None
                if value not in self.MAX_FILE_CHOICES:
                    raise ValueError("bad record_max_file_mb")
                if value != int(getattr(self.s, "record_max_file_mb", 100)):
                    self.s.record_max_file_mb = value
                    segment_changed = True
                    # 立即生效：录像器每次分段前都读 self.max_file_mb，
                    # 改运行中实例的属性即可，不必重启摄像头或中断当前段。
                    if self.recorder is not None:
                        self.recorder.max_file_mb = value
                    log.info("segment size -> %dMB", value)
            if person_detect_enabled is not None:
                value = bool(person_detect_enabled)
                if value != bool(getattr(self.s, "person_detect_enabled", True)):
                    self.s.person_detect_enabled = value
                    detect_changed = True
                    # 关闭瞬间清空显示，避免人数停在最后一个检测值
                    if not value:
                        self.snapshot = Snapshot(0, 0, [], [], time.time())
                        self._face_seen = False
                        # 检测线程可能已停（总开关关闭/摄像头关），此时
                        # _detect_loop 没机会清这个标志，页面会残留降频提示。
                        self._face_reduced = False
                    log.info("person detection -> %s", "on" if value else "off")
            if pause_detect_on_talk is not None:
                value = bool(pause_detect_on_talk)
                if value != bool(getattr(self.s, "pause_detect_on_talk", True)):
                    self.s.pause_detect_on_talk = value
                    talk_pause_changed = True
                    log.info("pause detection on talk -> %s", "on" if value else "off")
        if not (camera_changed or audio_changed or cleanup_changed
                or person_changed or warning_changed or segment_changed or detect_changed
                or talk_pause_changed):
            return self.status()
        save(self.s)
        if cleanup_changed:
            log.info("cleanup mode -> %s, limit -> %s", self.s.cleanup_mode,
                     self.fmt_limit(self._min_gb()))
            # 切换后立即按新策略检查一次，不必等定时器
            threading.Thread(target=self._cleanup_once, name="cleanup-mode", daemon=True).start()

        cam_on = bool(getattr(self.s, "camera_enabled", True))
        aud_on = bool(getattr(self.s, "audio_enabled", False))
        if self._running and (camera_changed or audio_changed):
            if not cam_on and not aud_on:
                # 两个单独开关都关了：总开关一起关掉（收尾在后台做，接口立刻返回）
                return self._stop_async("both sub-switches off")
            # 立即返回：设置已生效并落盘，真正的重启交给后台线程，
            # 页面上的开关会马上变化，不会出现"点了没反应"。
            self._schedule_switch()
        return self.status()

    def _schedule_switch(self) -> None:
        """Bring the pipeline in line on a worker thread (never inline).

        Used for the master switch as well as the sub-switches, so no HTTP
        request ever waits on a camera open, audio mux or recorder finalise.
        """
        with self._switch_lock:
            if self._switch_thread is not None and self._switch_thread.is_alive():
                self._switch_again = True   # 合并连续点击，本轮结束后再跑一次
                return
            self._switch_again = False
            # 先在当前线程里标记"切换中"，请求返回给页面的状态里就是切换中，
            # 页面不会在后台线程起步前的那一瞬间误判成"已经切换完、录音不可用"
            self._switching = True
            self._switch_started = time.time()
            self._switch_thread = threading.Thread(
                target=self._switch_worker, name="switch-restart", daemon=True
            )
            self._switch_thread.start()

    RETRY_SECONDS = 3.0   # 启动失败后多久再试

    def _switch_worker(self) -> None:
        """Rebuild the capture/recording pipeline in the background.

        Every pass re-reads the switches, so quick off/on clicks just queue
        one more pass and the pipeline converges on the final state. A failed
        start is retried instead of leaving the switch "on" with nothing
        running behind it.
        """
        started = time.time()
        self._switch_started = started
        self._switch_timeout = False
        failures = 0
        while True:
            self._switching = True
            try:
                with self._pipeline_lock:
                    self._reconcile()
                failures = 0
            except Exception:
                failures += 1
                log.exception("applying switch changes failed")
            # Decide whether another pass is needed and hand the worker slot
            # back under the same lock. A request arriving before this point
            # sets ``_switch_again`` and gets another pass; one arriving after
            # sees no worker and starts a new one. Nothing can slip in between
            # (a stop clicked right as a worker finished used to be dropped,
            # leaving the switch off with the camera still recording).
            with self._switch_lock:
                pending, self._switch_again = self._switch_again, False
                if not pending and self._running == self._pipeline_up:
                    self._switch_thread = None
                    self._switching = False
                    self._switch_stage = ""
                    log.info("switch finished in %.1fs", time.time() - started)
                    return
            time.sleep(min(self.RETRY_SECONDS * max(1, failures), 15.0))

    def _reconcile(self) -> None:
        """One pass: make the running pipeline match the switches (lock held)."""
        with self._lock:
            running = self._running
        if not running:
            if self._pipeline_up:
                self._stop_components()
                self.retention.stop()
                log.info("monitoring stopped")
                # 关总开关算一次明确的分段：把当天标记成"不再合并"，这样关之前
                # 那段独立保存，再开启时写入新文件，不会又拼回同一个 MP4。
                try:
                    _no_merge_marker(self.s.data_path("recordings"), date.today()).touch(exist_ok=True)
                except OSError:
                    log.exception("could not mark %s as manually split", date.today())
                # 仍然合并以前日期的分段；当天的由上面的标记保留成独立文件。
                self._merge_later(skip=date.today())
            return
        if not self._pipeline_up:
            try:
                self._start_components()
            except Exception:
                log.exception("starting the pipeline failed; will retry")
                # 把已经起来的那一半收干净，下一轮从头再启动
                try:
                    self._stop_components()
                except Exception:
                    log.exception("cleanup after a failed start failed")
                return
            self.retention.start()
            log.info("monitoring started (camera=%s audio=%s)",
                     getattr(self.s, "camera_enabled", True), bool(self._audio_device))
        else:
            self.retention.start()
            self._apply_switches()

    def _merge_later(self, skip: Optional[date] = None) -> None:
        """Merge day segments on a helper thread; never blocks a switch."""
        rec_dir = self.s.data_path("recordings")
        threading.Thread(target=merge_day_segments, args=(rec_dir, skip),
                         name="merge-segments", daemon=True).start()

    def _apply_switches(self) -> None:
        """Bring the running pipeline in line with the current sub-switches."""
        camera_on = bool(getattr(self.s, "camera_enabled", True))
        if camera_on != self._applied_camera:
            # 摄像头开关变了：整条采集/录像/检测/预览链路都要重建
            self._stop_components()
            self._start_components()
        elif camera_on:
            # 只改了录音：不打断画面，先正常写完当前 MP4，再换音轨设置继续录
            self._stage("切换录音")
            self._close_event(reason="audio-toggle")
            with self._lock:
                old, self.recorder = self.recorder, None
            if old is not None:
                old.stop()
            # 把以前日期的分段合并放到后台（合成几十 MB 要很久，不能卡住切换）；
            # 当天的分段等下次启动或停止后再合并。
            self._merge_later(skip=date.today())
            self._audio_device = self._resolve_audio_device()
            self._stage("重启录像")
            rec = self._make_recorder()
            with self._lock:
                self.recorder = rec
            rec.start()
        else:
            # 摄像头已关闭：只重启"纯录音"段
            self._stage("切换录音")
            self._stop_audio_only()
            self._audio_device = self._resolve_audio_device()
            self._start_audio_only()
        self._stage("")
        log.info("switches applied: camera=%s audio=%s",
                 camera_on, bool(self._audio_device))

    def request_exit(self) -> dict:
        """Begin a clean shutdown (the red "退出" button).

        Returns at once. A worker thread stops the pipeline, waits until every
        recording is finalised (sound track mixed in, the day's segments
        merged), then calls ``exit_hook`` to end the server. Until that point
        ``status()`` reports how far it got, so the page can show progress and
        close itself only when everything is saved – killing the process at
        the console is what used to leave half-finished files behind.
        """
        with self._lock:
            if self._exiting:
                return self.status()
            self._exiting = True
            self._exit_done = False
            self._exit_stage = "停止采集并保存录像"
            self._running = False
            self.started_at = 0.0
        log.info("exit requested: finalising recordings")
        threading.Thread(target=self._exit_worker, name="exit", daemon=True).start()
        return self.status()

    def _exit_worker(self) -> None:
        started = time.time()
        try:
            with self._pipeline_lock:
                # A switch that is still running holds this lock; by the time
                # it is ours the pipeline state is consistent.
                draining = self._stop_components() if self._pipeline_up else []
                self.retention.stop()
            self._exit_stage = "合成音轨"
            self._wait_finalised(draining, self.FINALISE_WAIT)
            self._exit_stage = "合并当天录像分段"
            merge_day_segments(self.s.data_path("recordings"))
            log.info("exit: recordings finalised in %.1fs", time.time() - started)
        except Exception:
            # Never leave the user with a program that will not close: what
            # could not be finished now is repaired on the next start.
            log.exception("exit: finalising recordings failed")
        finally:
            self._exit_stage = "完成"
            self._exit_done = True
            hook = self.exit_hook
            if hook is None:
                log.error("exit: no shutdown hook installed; close the console window")
                return
            try:
                hook()
            except Exception:
                log.exception("exit: shutdown hook failed")

    def close(self) -> None:
        """Release resources held for the whole process lifetime (event database)."""
        try:
            self.store.close()
        except Exception:
            log.exception("closing the event database failed")

    def emergency_finalize(self) -> None:
        """Fast, idempotent finalisation for abrupt process exit.

        Windows gives a console-close handler only ~5s. Finalising the ffmpeg
        writers is what makes MP4 files playable (moov atom), so do that first
        and skip the slow threads/cleanup that ``stop()`` performs.
        """
        try:
            self._running = False
            self._stop.set()
        except Exception:
            pass
        writers = [getattr(self, attr, None) for attr in ("recorder", "_audio_only")]
        writers += [clip for clip in list(getattr(self, "_clips", ())) if clip is not None]
        for writer in writers:
            if writer is None:
                continue
            try:
                # Windows 只给关闭窗口 ~5 秒：只把 MP4 收尾成可播放状态，音轨留给
                # 下次启动（recover_unfinished）复制进去，否则进程会被强杀在收尾中途。
                fast = getattr(writer, "fast_finalize", None) or getattr(writer, "fast_stop", None)
                if fast is not None:
                    fast()
                else:
                    writer.stop()
            except Exception:
                log.exception("emergency finalise failed")
        for timer in list(getattr(self, "_clip_timers", ())):
            timer.cancel()
        # The event that was running gets its end time, so it does not sit
        # in the list as "in progress" forever after this exit.
        try:
            self._close_event(reason="exit")
        except Exception:
            log.exception("closing the active event failed")
        log.info("emergency finalise done")

    def delete_all_events(self) -> dict:
        """Delete all event records plus their snapshot/clip files on disk."""
        # Stop any in-progress event first so its clip writer releases the file.
        with self._lock:
            self._active_event = None
            self._event_started = 0.0
        self._close_event(reason="purge")
        # 等片段写完再删文件，否则它会在删除之后才落盘，留下一个孤儿文件
        self._finish_clips(timeout=15)

        removed = self.store.delete_all()
        files = 0
        data_root = self.s.data_path()
        events_root = data_root / "events"
        if events_root.exists():
            for p in events_root.rglob("*"):
                if p.is_file():
                    try:
                        p.unlink()
                        files += 1
                    except OSError:
                        pass
        log.info("deleted all events: %d rows, %d files", removed, files)
        return {"events": removed, "files": files}

    def delete_all_recordings(self) -> dict:
        """Delete every continuous recording; recording auto-resumes after."""
        removed = 0
        audio_restart = self._audio_only is not None
        if audio_restart:
            self._stop_audio_only()
        if self.recorder is not None:
            removed = self.recorder.clear_all()
        else:
            rec_dir = self.s.data_path("recordings")
            # 同时清掉纯录音文件和上一次异常退出可能残留的临时 WAV
            for p in list(rec_dir.glob("*.mp4")) + list(rec_dir.glob("*.wav")):
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        if audio_restart and self._running and self.recorder is None:
            self._audio_device = self._resolve_audio_device()
            self._start_audio_only()
        log.info("deleted all recordings: %d files", removed)
        return {"files": removed}

    def toggle(self, on: bool) -> dict:
        return self.start() if on else self.stop()

    @property
    def running(self) -> bool:
        return self._running

    # -- capture fan-out --------------------------------------------------
    def _on_frame(self, frame: np.ndarray) -> None:
        rec = self.recorder
        if rec is not None:
            rec.submit(frame)
        clip = self._clip
        if clip is not None:
            clip.submit(frame)

    # -- detection loop ---------------------------------------------------
    def _maybe_face_warning(self, faces: list, now: float) -> None:
        """Play the pre-recorded warning on the rising edge of face detection.

        A cooldown stops a face that stays in frame from repeating the
        message forever. The counter is still exposed in status so the page
        can show/troubleshoot what happened.
        """
        if not getattr(self.s, "face_warning_enabled", False):
            self._face_seen = False
            return
        if faces:
            if not self._face_seen and \
                    now - self._face_warning_last >= self.FACE_WARNING_COOLDOWN:
                self._face_warning_seq += 1
                self._face_warning_last = now
                log.info("face warning #%d playing", self._face_warning_seq)
                play_face_warning()
            self._face_seen = True
        else:
            self._face_seen = False

    def _detect_loop(self) -> None:
        interval = 1.0 / max(0.5, self.s.detect_fps)
        last_seq = -1
        cycle = 0
        while not self._stop.is_set():
            t0 = time.time()
            try:
                frame, ts, seq = self.camera.get_frame()
                if frame is not None and seq != last_seq:
                    last_seq = seq
                    cycle += 1
                    detect_off = (not bool(getattr(self.s, "person_detect_enabled", True))
                                  or self.talk_detect_paused())
                    if detect_off:
                        # 人像检测关闭 / 对讲时临时暂停：不跑任何推理（省 CPU），人数清零；
                        # 仍喂给 _tick_event 空列表，让进行中的事件按 gap 正常收尾。
                        # 没有推理时无需 3fps 高频唤醒，降到约 1fps；事件收尾的
                        # gap 判断最多晚不到 1 秒，感知不到。
                        self._face_reduced = False
                        self.snapshot = Snapshot(0, 0, [], [], time.time())
                        self._tick_event([], [], frame)
                        self._stop.wait(max(interval, 1.0))
                        continue
                    try:
                        persons = self.detector.detect(frame)
                        # face detection is the slower model: run it only when a
                        # person is in frame, and at half rate when the CPU is busy
                        if self.s.face_enabled and persons:
                            slow = self.detector.latency_ms > interval * 1000 * 0.6
                            self._face_reduced = bool(slow)
                            if not (slow and cycle % 2):
                                faces = self.faces.detect(frame, self.s.face_input_width)
                            else:
                                faces = self.snapshot.face_boxes
                        else:
                            # No person (or face detection off): the previous
                            # "throttled" state must not linger in the UI.
                            self._face_reduced = False
                            faces = []
                    except Exception:
                        log.exception("detection cycle failed")
                        persons, faces = [], []
                    now = time.time()
                    if persons:
                        self.snapshot = Snapshot(len(persons), len(faces), persons, faces, now)
                    else:
                        self.snapshot = Snapshot(0, 0, [], [], now)
                    self._maybe_face_warning(faces, now)
                    self._tick_event(persons, faces, frame)
                    elapsed = time.time() - t0
                    self._stop.wait(max(0.01, interval - elapsed))
            except Exception:
                # This thread is the only detector: it must survive anything.
                log.exception("detection iteration failed")
                self._stop.wait(0.5)

    def _tick_event(self, persons: list[Detection], faces: list[Detection], frame: np.ndarray) -> None:
        if self._stop.is_set():
            return      # the pipeline is shutting down: no new event, no new clip
        now = time.time()
        with self._lock:
            if persons:
                self._event_last_seen = now
                if self._active_event is None:
                    self._start_event(persons, faces, frame, now)
                else:
                    self._event_max_persons = max(self._event_max_persons, len(persons))
                    self._event_max_faces = max(self._event_max_faces, len(faces))
                    self._event_best_score = max(
                        self._event_best_score, max(p.score for p in persons)
                    )
            elif self._active_event is not None:
                if now - self._event_last_seen >= self.s.event_gap_seconds:
                    self._close_event(reason="gone")

    def _start_event(self, persons: list[Detection], faces: list[Detection],
                     frame: np.ndarray, now: float) -> None:
        stamp = datetime.fromtimestamp(now)
        day = stamp.date().isoformat()
        # Milliseconds + a per-process counter guarantee uniqueness even when
        # two events start within the same second (old %H%M%S overwrote the
        # first snapshot/clip). The time prefix keeps names sortable by day.
        self._event_name_seq = getattr(self, "_event_name_seq", 0) + 1
        base = event_base_name(stamp, self._event_name_seq)
        ev_dir = self.s.data_path("events", day)
        ev_dir.mkdir(parents=True, exist_ok=True)

        annotated = frame.copy()
        for d in persons:
            draw_box(annotated, d, GREEN, 0.55)
        for d in faces:
            draw_box(annotated, d, CYAN, 0.5, label_prefix="face ")
        path = ev_dir / f"snap_{base}.jpg"
        imwrite_unicode(path, annotated, [cv2.IMWRITE_JPEG_QUALITY, 88])

        rel_snap = str(path.relative_to(self.s.data_path()))
        bbox = ", ".join(f"{int(d.x1)},{int(d.y1)},{int(d.x2)},{int(d.y2)}" for d in persons[:6])
        event_id = self.store.add(
            started_at=stamp,
            persons=len(persons),
            faces=len(faces),
            score=max((p.score for p in persons), default=0.0),
            snapshot=rel_snap,
            bbox=bbox,
        )
        self._active_event = event_id
        self._event_started = now
        self._event_last_seen = now
        self._event_max_persons = len(persons)
        self._event_max_faces = len(faces)
        self._event_best_score = max((p.score for p in persons), default=0.0)
        log.info("event #%d started: %d person(s), %d face(s)", event_id, len(persons), len(faces))

        if self.s.event_clip_seconds > 0:
            clip_path = ev_dir / f"clip_{base}.mp4"
            # The event is recorded even if its clip cannot start.
            try:
                clip = ClipRecorder(
                    clip_path,
                    self.s.record_width or self.s.capture_width,
                    self.s.record_height or self.s.capture_height,
                    self.s.record_fps,
                    duration=float(self.s.event_clip_seconds),
                    threads=getattr(self.s, "encoder_threads", 0),
                    preset=getattr(self.s, "record_preset", "veryfast"),
                    audio_device=getattr(self, "_audio_device", ""),
                    audio_bitrate=getattr(self, "_audio_bitrate", "64k"),
                )
                clip.on_done = lambda p, dur, eid=event_id, c=clip: self._on_clip_done(eid, p, dur, c)
                clip.start()
            except Exception:
                log.exception("event clip failed to start")
                return
            self._clip = clip
            self._clips.add(clip)
            self.store.set_clip(event_id, str(clip_path.relative_to(self.s.data_path())))

    def _on_clip_done(self, event_id: int, path: Path, duration: float,
                      clip: Optional[ClipRecorder] = None) -> None:
        if clip is not None:
            self._clips.discard(clip)
        try:
            rel = str(path.relative_to(self.s.data_path()))
        except ValueError:
            rel = str(path)
        self.store.set_clip(event_id, rel, round(duration, 1))
        log.info("event #%d clip saved (%.1fs, %d KB)", event_id, duration,
                 path.stat().st_size // 1024 if path.exists() else 0)

    def _close_event(self, reason: str = "gone") -> None:
        with self._lock:
            eid, self._active_event = self._active_event, None
            clip, self._clip = self._clip, None
            started = self._event_started
            self._event_started = 0.0
            if eid is None:
                return
            now = time.time()
            duration = now - started
            self.store.finish(eid, datetime.fromtimestamp(now),
                              self._event_max_persons, self._event_max_faces)
            self._clip_timers = {t for t in self._clip_timers if t.is_alive()}
        if clip is not None:
            # keep a 1.5 s tail so people walking out are still in the clip;
            # stopping the pipeline cancels this and waits for the clip instead
            timer = threading.Timer(1.5, clip.stop)
            timer.daemon = True
            self._clip_timers.add(timer)
            timer.start()
        log.info("event #%d closed (%s, %.1fs)", eid, reason, duration)

    # -- drawing -----------------------------------------------------------
    def draw_overlay(self, img: np.ndarray) -> None:
        snap = self.snapshot
        fresh = snap.ts and (time.time() - snap.ts) < 2.0
        h, w = img.shape[:2]
        if fresh:
            for d in snap.detections:
                if (d.x2 - d.x1) < 4:
                    continue
                draw_box(img, d, GREEN, 0.55)
            for d in snap.face_boxes:
                draw_box(img, d, CYAN, 0.5, label_prefix="face ")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _text(img, f"AICAM  {ts}", (12, 28), WHITE, 0.62)
        status = "REC" if self.recorder else "IDLE"
        _text(img, f"{status}  {w}x{h}", (12, 54), RED if status == "REC" else WHITE, 0.55)
        if snap.ts:
            counts = f"persons {snap.persons}   faces {snap.faces}"
            _text(img, counts, (12, 80), CYAN, 0.55)
        if self._active_event is not None:
            _text(img, f"EVENT #{self._active_event}", (12, h - 18), RED, 0.58)

    # -- status ------------------------------------------------------------
    SWITCH_TIMEOUT = 75.0   # 切换超过这个时间就强制复位，页面绝不会永远卡在"切换中"

    def _switching_now(self) -> tuple[bool, float]:
        """Return (switching, elapsed) and self-heal a watchdog kill."""
        if not self._switching:
            return False, 0.0
        elapsed = time.time() - self._switch_started if self._switch_started else 0.0
        if elapsed > self.SWITCH_TIMEOUT:
            if not self._switch_timeout:
                log.error("switch watchdog: stuck in '%s' for %.0fs, resetting",
                          self._switch_stage or "?", elapsed)
            self._switching = False
            self._switch_timeout = True
            self._switch_stage = ""
            return False, elapsed
        return True, elapsed

    def _switch_kind(self) -> str:
        """What the switch worker is doing right now (for the page copy)."""
        with self._lock:
            running = self._running
        if not running:
            return "stop"
        if not self._pipeline_up:
            return "start"
        cam_on = bool(getattr(self.s, "camera_enabled", True))
        if cam_on != self._applied_camera:
            return "camera_on" if cam_on else "camera_off"
        return "audio"

    CAMERA_OPEN_GRACE = 45.0   # 流水线起来后，最多这么久之内摄像头没出图还算"正在开启"
    STOP_STAGES = ("停止采集", "收尾录像", "关闭摄像头", "切换录音")

    def _opening(self) -> bool:
        """Pipeline is up but the camera has not delivered its first frame yet.

        Reported as an on-going "start" so the page keeps showing progress
        instead of jumping to an empty picture while the device wakes up.
        """
        return bool(
            self._running and self._pipeline_up
            and getattr(self.s, "camera_enabled", True)
            and self.camera.status in ("connecting", "reconnecting")
            and time.time() - self._pipeline_up_at < self.CAMERA_OPEN_GRACE
        )

    def _audio_expected(self) -> bool:
        """The pipeline is up, settled, and should be recording from the mic."""
        return bool(
            self._running and self._pipeline_up and self._audio_device
            and getattr(self.s, "audio_enabled", False)
        )

    def status(self) -> dict:
        rec, only = self.recorder, self._audio_only
        cam = self.camera
        today = date.today().isoformat()
        storage = self.storage_stats()
        switching, switch_elapsed = self._switching_now()
        kind = self._switch_kind() if switching else ""
        stage = self._switch_stage if switching else ""
        if kind == "stop" and stage not in self.STOP_STAGES:
            stage = ""   # 开到一半又关：别把"检查麦克风"这种启动步骤显示成关闭进度
        if not switching and self._opening():
            switching, kind, stage = True, "start", "打开摄像头"
            switch_elapsed = time.time() - self._pipeline_up_at
        # audio_active 只在麦克风真的在写入声音时为真；切换中、采集刚启动还没出声时
        # 由 audio_pending 表示"正在处理"，页面不会把这些瞬间当成"麦克风不可用"
        audio_state, audio_err = self._audio_state()
        audio_expected = self._audio_expected()
        return {
            "running": self._running,
            "exiting": self._exiting,             # 安全退出进行中
            "exit_stage": self._exit_stage,       # 正在做哪一步
            "exit_done": self._exit_done,         # 录像全部收尾完成，程序即将结束
            "switching": switching,
            "switch_kind": kind,
            "switch_stage": stage,
            "switch_seconds": round(switch_elapsed, 1) if switching else 0,
            "switch_timeout": self._switch_timeout,
            "applied_camera": self._applied_camera,   # 流水线当前实际状态，用来判断切换方向
            "min_free_gb": self._min_gb(),
            "min_free_label": self.fmt_limit(self._min_gb()),
            "person_conf": round(float(getattr(self.s, "person_conf", 0.65)), 2),
            "person_detect_enabled": bool(getattr(self.s, "person_detect_enabled", True)),
            "pause_detect_on_talk": bool(getattr(self.s, "pause_detect_on_talk", True)),
            "detect_paused_by_talk": self.talk_detect_paused(),
            "record_max_file_mb": int(getattr(self.s, "record_max_file_mb", 100)),
            "camera_enabled": bool(getattr(self.s, "camera_enabled", True)),
            "audio_enabled": bool(getattr(self.s, "audio_enabled", False)),
            "face_warning_enabled": bool(getattr(self.s, "face_warning_enabled", False)),
            "face_warning_seq": self._face_warning_seq,   # 网页据此播报一次警示语
            "cleanup_mode": getattr(self.s, "cleanup_mode", "low_space"),
            "camera_active": cam.status == "running",
            "audio_active": audio_expected and audio_state == "flowing",
            "audio_pending": bool(getattr(self.s, "audio_enabled", False))
            and self._running and (switching or (audio_expected and audio_state == "starting")),
            "audio_error": audio_err,
            "started_at": datetime.fromtimestamp(self.started_at).isoformat(timespec="seconds")
            if self.started_at else None,
            "uptime_seconds": int(time.time() - self.started_at) if self.started_at else 0,
            "camera": {
                "status": cam.status,
                "index": cam.index,
                "width": cam.actual_width,
                "height": cam.actual_height,
                "fps": round(cam.fps, 1),
                "frames": cam.frames_total,
                "error": cam.last_error,
            },
            "detector": {
                **self.detector.info(),
                "face": self.faces.info(),
                "persons": self.snapshot.persons,
                "faces": self.snapshot.faces,
                "detect_fps": self.s.detect_fps,
            },
            "recording": {
                "file": _rel(self.s, rec.current_file) if rec else None,
                "segment_bytes": rec.today_size() if rec else 0,
                "dropped_frames": rec.dropped if rec else 0,
                "event_active": self._active_event is not None,
                "active_event_id": self._active_event,
            },
            "audio_recording": {
                "active": bool(only and only.active),
                "file": _rel(self.s, only.current_file()) if only else None,
                "bytes": only.bytes_written() if only else 0,
            },
            "events_today": self.store.counts(today),
            "storage": storage,
            "preview": {"fps": self.s.stream_fps, "encode_ms": self.preview.last_encode_ms},
            "degradations": self._degradations(rec, cam, storage),
        }

    def _degradations(self, rec: Optional[DailyRecorder], cam: CameraManager,
                      storage: dict) -> list[dict]:
        """运行时自动降级的可见提示。其余只在监控运行时检测。"""
        out: list[dict] = []

        def add(level: str, title: str, detail: str) -> None:
            out.append({"level": level, "title": title, "detail": detail})

        # 配置损坏：load() 时检测到并已备份，如实告知用户设置被重置。
        warning = getattr(_config, "load_warning", "")
        if warning:
            add("warn", "配置文件已恢复默认", warning)

        # 磁盘空间：低空间预警 + 已自动清理（总开关关闭时也需要看到）。
        # 满额覆盖模式像行车记录仪一样静默循环：不提示空间不足，直接覆盖最旧录像。
        free_gb = storage.get("disk_free_bytes", 0) / 1024 ** 3
        min_gb = self._min_gb()
        limit = self.fmt_limit(min_gb)
        free_txt = self.fmt_limit(free_gb)
        mode = getattr(self.s, "cleanup_mode", "low_space")
        if mode != "overwrite":
            if free_gb <= min_gb:
                add("warn", "磁盘空间不足",
                    f"剩余 {free_txt}，已低于 {limit} 自动清理线；"
                    "程序会自动删除最旧一天的录像和事件。")
            em = self.retention.last_emergency
            if em and time.time() - em.get("at", 0) < 86400:
                add("warn", "已自动清理旧录像",
                    f"磁盘空间不足，已删除 {em.get('day', '')} 的录像/事件，"
                    f"释放约 {em.get('freed_bytes', 0) / 1024 ** 2:.0f} MB。")

        if not self._running:
            return out

        # 录音开着但没有麦克风可用 -> 无声录像。切换进行中（例如刚点了"打开录音"）
        # 时麦克风状态本来就在变化，这时不出提示，等切换结束再判断：
        # 以前会在这一瞬间闪出"录音已降级为无声 / 未配置录音设备"。
        audio_on = bool(getattr(self.s, "audio_enabled", False))
        switching = self._switching_now()[0]
        if audio_on and not self._audio_device and not switching \
                and not self._audio_fallback:
            self._audio_fallback = "未配置录音设备，本次录像没有声音。"
        if audio_on and not self._audio_device and not switching:
            add("warn", "录音已降级为无声", self._audio_fallback)
        elif audio_on and not switching and self._audio_expected():
            state, err = self._audio_state()
            if state == "lost":
                # 采集进程自己退出了（设备被拔掉/被独占/名字不对），或重试多次
                # 仍然一个声音都采不到：如实提示。关掉再打开"录音"开关会重试。
                if not self._audio_lost_seen:
                    self._audio_lost_seen = True
                    log.warning("audio capture stopped on its own: %s",
                                err or "ffmpeg exited")
                add("warn", "录音中断",
                    f"麦克风没有在采集声音（{err or '录音进程已退出'}），"
                    "这段录像将没有声音。把“录音”开关关掉再打开可以重试。")
            else:
                self._audio_lost_seen = False

        # 摄像头断线 / 取帧异常
        if cam.status in ("reconnecting", "error"):
            add("error", "摄像头连接异常",
                cam.last_error or "摄像头断开连接，正在自动重连；恢复后录像会继续。")

        # 对讲时临时暂停检测（有意行为，说明结束对讲会自动恢复）
        if self.talk_detect_paused():
            add("info", "对讲中·检测已暂停",
                "对讲期间临时跳过人像/人脸检测以腾出 CPU，保证录音、画面和声音流畅；结束对讲后自动恢复。")

        # 人像检测被用户关闭（有意的选择，不是降级，但如实告知以免误以为坏了）
        if not bool(getattr(self.s, "person_detect_enabled", True)):
            add("info", "人像检测已关闭",
                "已按你的设置跳过人像/人脸检测，不记录人像事件、不播报人脸提示音；连续录像不受影响。")

        # 检测模型缺失
        det = self.detector.info()
        if det.get("backend") == "none" and bool(getattr(self.s, "person_detect_enabled", True)):
            add("error", "人像检测不可用", "未找到检测模型，人像事件不会记录，但连续录像正常。")
        if not self.faces.available and bool(getattr(self.s, "person_detect_enabled", True)):
            add("warn", "人脸检测未启用", "人脸模型未就绪，事件仍会记录人像，但没有人脸框。")

        # CPU 忙 -> 人脸检测隔帧。人像检测关闭时根本不跑人脸检测，
        # 更不能拿旧的降频标志吓用户，所以一并判断总开关。
        if self._face_reduced and self.s.face_enabled and \
                bool(getattr(self.s, "person_detect_enabled", True)):
            add("info", "人脸检测已降频",
                "检测到 CPU 较忙，人脸检测改为隔帧运行以保住录像流畅度；人像检测不受影响。")

        # 录像帧率跟不上 / 丢帧
        fps = cam.fps
        rec_fps = self.s.record_fps
        if fps > 0 and fps < rec_fps * 0.6:
            add("warn", "摄像头帧率偏低",
                f"实测 {fps:.1f} fps，低于录像设定 {rec_fps} fps，录像会用重复帧补齐时间轴"
                "（不会倍速）。多为摄像头硬件上限或 CPU 繁忙所致。")
        if rec is not None and rec.skipped > 0:
            add("warn", "录像有丢帧",
                f"录像跳过 {rec.skipped} 帧（摄像头取帧不连续或 CPU 过载），画面可能短暂停顿。")
        if rec is not None and rec.error:
            add("error", "录像写入异常", f"编码器曾出错：{rec.error}；程序已自动尝试恢复。")

        return out

    STORAGE_CACHE_TTL = 1.5   # 前端 2 秒轮询；缓存 1.5 秒让多数轮询直接命中

    def storage_stats(self, force: bool = False) -> dict:
        now = time.time()
        cached_at, cached_cleanup, cached = self._storage_cache
        if (not force and cached
                and now - cached_at < self.STORAGE_CACHE_TTL
                and cached_cleanup == self.retention.last_run):
            return cached
        result = self._storage_stats_uncached()
        self._storage_cache = (now, self.retention.last_run, result)
        return result

    def _storage_stats_uncached(self) -> dict:
        rec_dir = self.s.data_path("recordings")
        ev_dir = self.s.data_path("events")
        days: dict[str, dict] = {}
        total = 0
        for p in rec_dir.glob("*.mp4"):
            day = _parse_day(p.name)
            if not day:
                continue
            try:
                size = p.stat().st_size
            except OSError:
                # 文件可能刚好被保留期清理删掉，跳过即可
                continue
            total += size
            d = days.setdefault(day.isoformat(), {"date": day.isoformat(), "bytes": 0, "files": 0})
            d["bytes"] += size
            d["files"] += 1
        events = {row["day"]: row["events"] for row in self.store.days()}
        for day, cnt in events.items():
            d = days.setdefault(day, {"date": day, "bytes": 0, "files": 0})
            d["events"] = cnt
        for d in days.values():
            d.setdefault("events", 0)
        usage = shutil.disk_usage(rec_dir)
        return {
            "used_bytes": total,
            "disk_free_bytes": usage.free,
            "disk_total_bytes": usage.total,
            "days": sorted(days.values(), key=lambda x: x["date"], reverse=True),
            "cleanup_mode": getattr(self.s, "cleanup_mode", "low_space"),
            "last_cleanup": datetime.fromtimestamp(self.retention.last_run).isoformat(timespec="seconds")
            if self.retention.last_run else None,
        }

    def event_path(self, rel: str) -> Optional[Path]:
        if not rel:
            return None
        p = (self.s.data_path() / rel).resolve()
        root = self.s.data_path().resolve()
        if root not in p.parents:
            return None
        return p


def event_base_name(stamp: datetime, seq: int) -> str:
    """Unique, sortable basename for an event's snapshot/clip files."""
    return f"{stamp.strftime('%H%M%S')}_{stamp.microsecond // 1000:03d}_{seq:02d}"


def _rel(settings: Settings, path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return str(path.relative_to(settings.data_path()))
    except ValueError:
        return str(path)


def _parse_day(name: str) -> Optional[date]:
    try:
        stem = name.split("_part")[0]
        for ext in (".mp4", ".wav"):
            stem = stem.removesuffix(ext)
        stem = stem.removesuffix("_audio")
        return datetime.strptime(stem, "%Y-%m-%d").date()
    except ValueError:
        return None


def draw_box(img: np.ndarray, d: Detection, color: tuple[int, int, int],
             alpha: float = 0.55, label_prefix: str = "") -> None:
    x1, y1, x2, y2 = int(d.x1), int(d.y1), int(d.x2), int(d.y2)
    cv2.rectangle(img, (x1, y1), (x2, y2), color, 2)
    label = f"{label_prefix}{d.score:.2f}"
    (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    top = max(0, y1 - th - 8)
    cv2.rectangle(img, (x1, top), (x1 + tw + 8, y1), color, -1)
    cv2.putText(img, label, (x1 + 4, y1 - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                (20, 20, 20), 1, cv2.LINE_AA)


def _text(img: np.ndarray, text: str, org: tuple[int, int],
          color: tuple[int, int, int], scale: float) -> None:
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), 4, cv2.LINE_AA)
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)
