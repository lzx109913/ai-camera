"""Configuration for AI Camera.

Settings live in ``config.json`` at the project root (created on first run
from the defaults below).  Environment variables are not used, so the file
is the single source of truth and can be edited while the service is down.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("AICAM_CONFIG", BASE_DIR / "config.json"))
MODELS_DIR = BASE_DIR / "models"


@dataclass
class Settings:
    # --- server -------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8080

    # --- camera -------------------------------------------------------
    camera_index: int = 0
    capture_width: int = 1280
    capture_height: int = 720
    capture_fps: int = 30        # requested device fps (OpenCV mode selection)
    fourcc: str = "MJPG"
    camera_enabled: bool = True  # 独立开关：摄像头/录像（总开关关闭时不生效）

    # --- recording ----------------------------------------------------
    record_width: int = 1280       # 摄像头原生 1280x720；0 = keep source size
    record_height: int = 720
    record_fps: int = 8            # 接近摄像头实际上限(约7.6fps)，避免重复补帧浪费 CPU
    record_crf: int = 30           # higher = smaller file, lower quality
    record_preset: str = "ultrafast"  # 2物理核+录音时 veryfast 会挤掉摄像头帧率
    record_maxrate: str = "600k"   # hard bitrate ceiling
    record_max_file_mb: int = 100   # start a new segment once the video reaches 100 MB
    retention_days: int = 3       # 已废弃：不再按天数删除录像（保留字段是为了兼容旧配置）
    min_free_gb: float = 0.5     # 磁盘剩余低于该值触发清理（默认 500MB）
    # low_space=低于阈值删除最旧一天（有提示）；overwrite=低于阈值静默覆盖最旧录像
    cleanup_mode: str = "low_space"
    encoder_threads: int = 1       # 单线程已足够 8fps，比 2 线程省约 2.6% CPU
    audio_enabled: bool = True     # 录像同时录麦克风声音
    audio_device: str = ""          # 留空 = 自动探测系统默认麦克风（Windows 下按 DirectShow 名称匹配）
    audio_bitrate: str = "64k"

    # --- detection ----------------------------------------------------
    person_detect_enabled: bool = True   # 独立开关：关闭后不跑人像/人脸检测（省 CPU，仍连续录像）
    pause_detect_on_talk: bool = True    # 对讲时临时暂停检测，结束自动恢复；避免检测抢占 CPU 导致录音/预览/播放卡顿
    detect_fps: float = 3.0        # 3 次/秒：比 4 次省 CPU、比 2 次反应快（用户的平衡点）
    detect_size: int = 256         # SSD 输入边长(160~300)，越小 CPU 占用越低
    person_conf: float = 0.65      # 人像置信度达到该值才判定为事件
    face_enabled: bool = True
    face_input_width: int = 320    # YuNet 输入宽度，640→320 可省约 70% 人脸检测耗时
    face_conf: float = 0.6
    face_warning_enabled: bool = False   # 检测到人脸时由网页播报警示语（默认关闭）
    track_iou: float = 0.30
    event_gap_seconds: float = 2.5   # no person for this long -> close event
    event_clip_seconds: int = 10     # 0 disables event clips
    event_min_seconds: float = 0.4

    # --- preview ------------------------------------------------------
    stream_fps: int = 10
    stream_quality: int = 72

    # --- misc ---------------------------------------------------------
    autostart: bool = True
    data_dir: str = "data"

    # ---------------------------------------------------------------
    def data_path(self, *parts: str) -> Path:
        p = Path(self.data_dir)
        if not p.is_absolute():
            p = BASE_DIR / p
        for part in parts:
            p = p / part
        return p


_lock = threading.Lock()
# Set by load() when config.json was damaged; surfaced in the UI as a notice.
load_warning: str = ""


def load() -> Settings:
    """Load settings, filling missing keys with defaults.

    A corrupt file is never silently discarded: it is backed up to
    ``config.json.corrupt-<timestamp>`` and ``load_warning`` is set so the
    dashboard can tell the user their settings were reset.
    """
    global load_warning
    load_warning = ""
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config root is not an object")
        except Exception as exc:
            backup = CONFIG_PATH.with_name(
                f"{CONFIG_PATH.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
            )
            try:
                backup.write_text(CONFIG_PATH.read_text("utf-8"), "utf-8")
            except Exception:
                pass
            load_warning = (f"配置文件已损坏，原文件已备份为 {backup.name}，"
                            f"本次已恢复默认设置（{exc}）。")
            raw = {}
        known = {f.name for f in fields(Settings)}
        data: dict[str, Any] = {k: v for k, v in raw.items() if k in known}
        # Dataclasses don't type-check at runtime, so validate explicitly:
        # drop only the fields with an invalid type instead of losing the file.
        bad = {k: v for k, v in data.items() if not _valid_type(k, v)}
        if bad:
            backup = CONFIG_PATH.with_name(
                f"{CONFIG_PATH.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
            )
            try:
                backup.write_text(CONFIG_PATH.read_text("utf-8"), "utf-8")
            except Exception:
                pass
            load_warning = (f"配置文件中有无效的值，原文件已备份为 {backup.name}，"
                            f"这些项已恢复默认（{', '.join(bad)}）。")
        clean = {k: v for k, v in data.items() if k not in bad}
        s = Settings(**clean)
    else:
        s = Settings()
        save(s)
    return s


def _valid_type(name: str, value: Any) -> bool:
    """Loose type check matching what Settings expects, for safe per-field fallback.

    With ``from __future__ import annotations`` field types are strings, so
    compare against their textual names.
    """
    for f in fields(Settings):
        if f.name != name:
            continue
        t = f.type if isinstance(f.type, str) else getattr(f.type, "__name__", "")
        if t == "int":
            return isinstance(value, int) and not isinstance(value, bool)
        if t == "float":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if t == "bool":
            return isinstance(value, bool)
        if t == "str":
            return isinstance(value, str)
        return True
    return True


def save(s: Settings) -> None:
    """Atomically persist settings so a power loss cannot leave a half-written file.

    Write to a temp file in the same directory, flush to disk, then os.replace
    (atomic on the same filesystem). The live config is never truncated.
    """
    with _lock:
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
        text = json.dumps(asdict(s), indent=2, ensure_ascii=False) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            # Fallback for platforms/filesystems where os.replace is unavailable:
            # still prefer a direct write over losing the change entirely.
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            CONFIG_PATH.write_text(text, "utf-8")


def ensure_dirs(s: Settings) -> None:
    for sub in ("", "recordings", "events", "snapshots", "logs"):
        s.data_path(sub).mkdir(parents=True, exist_ok=True)
