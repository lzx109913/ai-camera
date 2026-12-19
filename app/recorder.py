"""Continuous recording to disk.

Design notes
------------
The writer runs on its own fixed-rate clock (``record_fps``) and always picks
the most recent camera frame.  That keeps the file timeline locked to wall
clock even when the camera delivers frames irregularly – a frame-arrival based
writer would make the video play faster than reality whenever capture fps
drops below the recording fps.

Standard MP4 is used so recordings open in Windows Media Player, Explorer
preview and mobile players. The moov atom is written at close time, so the
process must shut down gracefully (console close guard, the exit button and
lifespan shutdown all finalise the writer); anything left behind is repaired
by ``recover_unfinished()`` on the next start.

Sound and picture are captured by two ffmpeg processes, because DirectShow
audio timestamps cannot be trusted next to a rawvideo stream.  The microphone
is encoded to AAC **while it is captured**; finalising a segment is then a
plain stream copy that takes seconds even for a whole day.  (Encoding the
sound afterwards from a WAV took ~20x real time on a small CPU – three
minutes for every recorded hour – which blocked the recorder and timed out.)

Two writers share the plumbing:

* ``DailyRecorder`` – one MP4 per calendar day, rotated at midnight.
* ``ClipRecorder``  – a short MP4 capturing a detection event.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np

log = logging.getLogger("aicam.recorder")

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
AUDIO_RATE = 44100
AUDIO_BYTES_PER_SEC = AUDIO_RATE * 2 * 2   # 16-bit stereo WAV (files left by older versions)
AUDIO_FLOW_BYTES = 1000      # this much encoded sound proves the microphone is delivering
_SLOTS = (".mp4", ".video.mp4", ".audio.aac", ".audio.wav", ".aac", ".wav")
_merge_lock = threading.Lock()   # one segment merge at a time (startup, stop, midnight)


def imwrite_unicode(path, img: np.ndarray, params=None) -> bool:
    """cv2.imwrite cannot write non-ASCII (Chinese) paths on Windows.
    Encode in memory first, then write bytes with Python's unicode-aware open()."""
    import cv2
    p = str(path)
    ext = Path(p).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".bmp", ".webp"):
        ext = ".png"
    ok, buf = cv2.imencode(ext, img, params or [])
    if not ok:
        return False
    try:
        with open(p, "wb") as f:
            f.write(buf.tobytes())
        return True
    except Exception as e:
        log.warning("imwrite failed for %s: %s", p, e)
        return False


def _bits_per_sec(rate: str) -> int:
    """'64k' -> 64000. Nominal AAC bitrate, only used for rough size estimates."""
    try:
        r = (rate or "64k").strip().lower()
        if r.endswith("k"):
            return int(float(r[:-1]) * 1000)
        if r.endswith("m"):
            return int(float(r[:-1]) * 1_000_000)
        return int(float(r))
    except (TypeError, ValueError):
        return 64000


def _file_size(path: Optional[Path]) -> int:
    """Real size of a file, even while another process writes it (stat() lags on NTFS)."""
    try:
        with open(path, "rb") as f:
            return f.seek(0, 2)
    except (OSError, TypeError, ValueError):
        return 0


def _duration_of(path: Path) -> Optional[float]:
    """Playback duration of a finished MP4 in seconds (None if it cannot be read)."""
    try:
        res = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                             capture_output=True, timeout=120)
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)",
                      res.stderr.decode("utf-8", "replace"))
        return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None
    except Exception:
        return None


def _has_audio(path: Path) -> Optional[bool]:
    """Whether a finished MP4 carries a sound track (None when it cannot be read)."""
    try:
        res = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                             capture_output=True, timeout=120)
        return "Audio:" in res.stderr.decode("utf-8", "replace")
    except Exception:
        return None


def _publish(video: Path, final: Path) -> bool:
    """Turn a finished video-only file into its final name; False when it was kept."""
    if video == final:
        return True
    try:
        video.replace(final)
        return True
    except OSError as exc:
        log.warning("could not rename %s to %s (%s): kept for the next start",
                    video.name, final.name, exc)
        return False


def _double_rate(rate: str) -> str:
    try:
        if rate.endswith("k"):
            return f"{int(float(rate[:-1]) * 2)}k"
        if rate.endswith("m"):
            return f"{int(float(rate[:-1]) * 2)}m"
        return str(int(rate) * 2)
    except Exception:
        return "1800k"


def _resize(frame: np.ndarray, width: int, height: int) -> np.ndarray:
    import cv2

    return cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)


def _audio_capture_cmd(device: str, bitrate: str, out: Path) -> list[str]:
    """Microphone -> AAC in an ADTS stream.

    Encoded as it arrives, so finalising a recording is a stream copy instead
    of a long re-encode. ADTS has no index: a capture that is killed is still
    readable up to its last frame. ``-flush_packets 1`` puts every frame on
    disk at once, which is what lets the watchdog see sound arriving.
    """
    return [
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-f", "dshow", "-i", f"audio={device}",
        "-ac", "2", "-ar", str(AUDIO_RATE), "-c:a", "aac", "-b:a", bitrate or "64k",
        "-flush_packets", "1",
        "-f", "adts", "-y", str(out),
    ]


def _mix_into(video: Optional[Path], audio: Optional[Path], out: Path,
              offset: float = 0.0, seconds: Optional[float] = None) -> bool:
    """Combine a video-only MP4 and/or a captured sound file into ``out``.

    True when ``out`` is usable. AAC is stream-copied; a WAV left behind by an
    older version is still accepted (encoded, slow, but nothing is lost).
    ``offset`` is the number of seconds the sound starts after the picture
    (a microphone restarted mid-segment); ``seconds`` trims the result to the
    video so a track that outlives the writer cannot lengthen the file.
    """
    if audio is not None and not audio.exists():
        audio = None
    legacy = audio is not None and audio.suffix.lower() == ".wav"
    if audio is not None:
        tiny = (_file_size(audio) - 44 < AUDIO_BYTES_PER_SEC * 0.5 if legacy
                else _file_size(audio) < AUDIO_FLOW_BYTES)
        if tiny:
            audio = None
    if video is not None and not video.exists():
        video = None
    if video is None and audio is None:
        return False

    tmp = out.with_name(out.stem + ".mux.mp4")
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    if video is not None:
        cmd += ["-i", str(video)]
    if audio is not None:
        if offset > 0.05:
            cmd += ["-itsoffset", f"{offset:.3f}"]
        cmd += ["-i", str(audio)]
    if video is not None and audio is not None:
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        if legacy:
            # apad + -shortest: keep the whole video, fill a short track with silence
            cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "64k", "-af", "apad", "-shortest"]
        else:
            cmd += ["-c", "copy"]
            if seconds is None:
                seconds = _duration_of(video)
            if seconds:
                cmd += ["-t", f"{seconds:.3f}"]
    elif video is not None:
        cmd += ["-map", "0:v:0", "-c", "copy"]
    else:
        cmd += ["-map", "0:a:0"]
        cmd += ["-c:a", "aac", "-b:a", "64k"] if legacy else ["-c", "copy"]
    cmd += ["-f", "mp4", str(tmp)]
    try:
        # a legacy WAV may be hours long and needs encoding: allow plenty of time
        result = subprocess.run(cmd, capture_output=True, timeout=1800 if legacy else 600)
        if result.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
            log.warning("mix failed for %s: %s", out.name,
                        result.stderr.decode("utf-8", "replace")[-200:])
            return False
        tmp.replace(out)
        log.info("recovered %s (%.1f MB)", out.name, out.stat().st_size / 1024 ** 2)
        return True
    except Exception as exc:
        log.warning("mix failed for %s: %s", out.name, exc)
        return False
    finally:
        tmp.unlink(missing_ok=True)


class FfmpegSegment:
    """A single rawvideo -> H.264 MP4 process fed through stdin."""

    # 麦克风采集看门狗：启动后这么久还没有写入任何声音，就杀掉重开。
    # 本机实测 dshow 从启动到第一个音频帧落盘约 3.5 秒，12 秒留足了余量。
    AUDIO_START_GRACE = 12.0
    AUDIO_RESTART_LIMIT = 3    # 同一段录像里最多重试这么多次，再不行就如实报"录音中断"

    def __init__(
        self,
        path: Path,
        width: int,
        height: int,
        fps: int,
        crf: int = 30,
        maxrate: str = "900k",
        preset: str = "veryfast",
        threads: int = 0,
        audio_device: str = "",
        audio_bitrate: str = "64k",
        faststart: bool = False,
    ) -> None:
        self.path = path
        self.width = width
        self.height = height
        self.fps = max(1, int(fps))
        self.crf = crf
        self.maxrate = maxrate
        self.preset = preset
        self.threads = max(0, int(threads))
        self.audio_device = audio_device.strip()
        self.audio_bitrate = audio_bitrate or "64k"
        # +faststart rewrites the whole file once more when it is closed (and
        # needs that much free space). Pointless for a multi-hour recording,
        # so only short event clips ask for it.
        self.faststart = faststart
        self.proc: Optional[subprocess.Popen] = None
        self.audio_proc: Optional[subprocess.Popen] = None
        self.video_path = path
        self.audio_path = path.with_name(path.stem + ".audio.aac")
        self._stderr: deque[str] = deque(maxlen=20)
        self._audio_stderr: deque[str] = deque(maxlen=5)
        self._drain: Optional[threading.Thread] = None
        self._closing = False
        self._audio_started = False   # 麦克风采集进程已经尝试启动过
        self._audio_opened_at = 0.0   # 当前采集进程是什么时候启动的
        self._audio_offset = 0.0      # 合成时音轨要往后挪多少秒（启动慢 + 看门狗重开）
        self._audio_launch_offset = 0.0   # 本次采集是在画面开始后多少秒启动的
        self._audio_warmup = 0.0      # 本次采集从启动到第一帧声音落盘用了多少秒
        self._audio_restarts = 0
        self._audio_failed = False    # 重试多次仍没有声音
        self.bytes_written = 0
        self.frames = 0               # frames handed to the encoder (sets the file length)
        self.started_at = 0.0
        self._broken = False

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        audio_on = bool(self.audio_device)
        if audio_on:
            # Windows dshow 音频的时间戳从系统启动时间开始，直接和 rawvideo
            # 一起送进 ffmpeg 会被判成远在未来。因此视频和音频分别录制，
            # close() 时再把音轨复制进来。
            self.video_path = self.path.with_name(self.path.stem + ".video.mp4")
            self.audio_path = self.path.with_name(self.path.stem + ".audio.aac")
            try:
                self._launch_audio()
            except Exception as exc:
                log.warning("audio capture failed to start: %s", exc)
                self.audio_proc = None
                audio_on = False
            self._audio_started = True
        if not audio_on:
            self.video_path = self.path

        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{self.width}x{self.height}", "-r", str(self.fps),
            "-i", "pipe:0", "-an",
            # 限制编码线程，避免 ffmpeg 抢占检测线程
            *(["-threads", str(self.threads)] if self.threads else []),
            "-c:v", "libx264", "-preset", self.preset, "-tune", "zerolatency",
            "-crf", str(self.crf),
            "-maxrate", self.maxrate, "-bufsize", _double_rate(self.maxrate),
            "-pix_fmt", "yuv420p", "-g", str(self.fps * 2), "-sc_threshold", "0",
            "-flush_packets", "1",
            *(["-movflags", "+faststart"] if self.faststart else []),
            "-f", "mp4", "-y", str(self.video_path),
        ]
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.started_at = time.time()
        self._drain = threading.Thread(target=self._drain_stderr, args=(self.proc,),
                                       name="ffmpeg-stderr", daemon=True)
        self._drain.start()
        log.info("recording -> %s (%dx%d @ %dfps, audio=%s)", self.path, self.width,
                 self.height, self.fps, "on" if audio_on else "off")

    def _launch_audio(self, offset: float = 0.0) -> None:
        """Start one ffmpeg process capturing the microphone to an AAC stream.

        ``offset`` seconds of missing sound precede this capture (the capture
        it replaces had hung); the muxer shifts the track accordingly, so
        everything recorded after a restart stays in sync with the picture.
        """
        proc = subprocess.Popen(
            _audio_capture_cmd(self.audio_device, self.audio_bitrate, self.audio_path),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.audio_proc = proc
        self._audio_launch_offset = max(0.0, offset)
        self._audio_warmup = 0.0
        self._audio_offset = self._audio_launch_offset
        self._audio_opened_at = time.time()
        # Keep the few error lines ffmpeg prints when it cannot open the
        # microphone, so the page can say why recording is silent.
        threading.Thread(target=self._drain_audio_stderr, args=(proc,),
                         name="ffmpeg-audio-stderr", daemon=True).start()
        threading.Thread(target=self._track_audio_start,
                         args=(proc, self._audio_opened_at),
                         name="ffmpeg-audio-start", daemon=True).start()

    def _track_audio_start(self, proc: subprocess.Popen, opened_at: float) -> None:
        """Measure how late the first sound arrives, and use it as the mux offset.

        Windows dshow often needs seconds before it delivers a sample, but ADTS
        has no timestamps: without this, the first sound would be placed at
        second 0 of the picture and everything would be that much too early.
        Polling the file is cheap (open/seek only) and follows the real device,
        so a slow or restarted microphone cannot desync the finished video.
        """
        deadline = opened_at + 30
        while time.time() < deadline and not self._closing:
            if self.audio_proc is not proc:
                return                      # a watchdog restart replaced this capture
            try:
                # A few ADTS frames are enough to timestamp the start. Waiting
                # for AUDIO_FLOW_BYTES would add seconds while the file grows
                # slowly during silence and push the sound too far back.
                if _file_size(self.audio_path) > 64:
                    self._audio_warmup = max(0.0, time.time() - opened_at)
                    self._audio_offset = self._audio_launch_offset + self._audio_warmup
                    log.info("audio starts %.2fs late in %s; sync offset %.2fs",
                             self._audio_warmup, self.path.name, self._audio_offset)
                    return
            except OSError:
                pass
            time.sleep(0.1)

    def _kill_audio(self, proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass

    def _audio_bytes(self) -> int:
        return _file_size(self.audio_path)

    def audio_flowing(self) -> bool:
        """The microphone itself has written sound to disk."""
        return self._audio_bytes() > AUDIO_FLOW_BYTES

    def audio_state(self) -> str:
        """"off" | "starting" | "flowing" | "lost" – the real state of the mic."""
        if not self.audio_device or not self._audio_started or self._closing:
            return "off"
        proc = self.audio_proc
        if proc is None or proc.poll() is not None or self._audio_failed:
            return "lost"
        return "flowing" if self.audio_flowing() else "starting"

    def check_audio(self) -> bool:
        """Called every few seconds while recording; True if the capture was restarted.

        Right after a microphone is switched on – especially while the machine
        is busy – DirectShow sometimes never delivers a single sample: ffmpeg
        stays alive, writes nothing and no longer reads the quit command, so
        the whole segment would be silent. Such a capture is killed and
        started again. A capture that exits by itself is not touched here;
        that is a real failure and is reported as "lost".
        """
        if self.audio_state() != "starting":
            return False
        if time.time() - self._audio_opened_at < self.AUDIO_START_GRACE:
            return False
        proc = self.audio_proc
        if proc is None:
            return False
        if self._audio_restarts >= self.AUDIO_RESTART_LIMIT:
            log.error("microphone capture of %s produced no sound after %d restarts: "
                      "giving up on this segment", self.path.name, self._audio_restarts)
            self._kill_audio(proc)
            self.audio_proc = None
            self._audio_failed = True
            self._audio_stderr.append(f"麦克风 {self.AUDIO_START_GRACE:.0f} 秒内没有采集到任何声音")
            return False
        self._audio_restarts += 1
        log.warning("microphone capture of %s produced no sound for %.0fs: restarting it "
                    "(attempt %d)", self.path.name, time.time() - self._audio_opened_at,
                    self._audio_restarts)
        self._kill_audio(proc)
        try:
            self._launch_audio(offset=time.time() - self.started_at)
        except Exception as exc:
            log.exception("restarting the microphone capture failed: %s", exc)
            self.audio_proc = None
        return True

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        if not proc or not proc.stderr:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._stderr.append(line)
        except Exception:
            pass

    def _drain_audio_stderr(self, proc: subprocess.Popen) -> None:
        if not proc or not proc.stderr:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._audio_stderr.append(line)
        except Exception:
            pass

    @property
    def audio_lost(self) -> bool:
        """True only when the microphone capture died on its own.

        Not before the capture process was launched (a segment that is still
        starting up is not a failure), and not while it is being stopped on
        purpose.
        """
        return self.audio_state() == "lost"

    @property
    def audio_error(self) -> str:
        """Why the capture died, in plain words: ffmpeg's first error line."""
        for line in self._audio_stderr:
            # "[dshow @ 00000123456] Could not find audio device [name]..." -> plain text
            # (only ffmpeg's own "[component @ address]" prefixes go; a device
            # name in brackets is part of the message and stays)
            text = re.sub(r"\[[^\]]*@ [0-9A-Fa-f]+\]\s*", "", line).strip()
            if text:
                return text[:100]
        return ""

    def write(self, frame: np.ndarray) -> bool:
        proc = self.proc
        if proc is None or proc.poll() is not None or self._broken:
            return False
        h, w = frame.shape[:2]
        if (w, h) != (self.width, self.height):
            frame = _resize(frame, self.width, self.height)
        try:
            proc.stdin.write(memoryview(frame).cast("B"))
            self.bytes_written += frame.nbytes
            self.frames += 1
            return True
        except (BrokenPipeError, ValueError, OSError):
            self._broken = True
            return False

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None and not self._broken)

    def kill(self) -> None:
        """Force-kill the encoder so a blocked stdin write fails fast."""
        self._broken = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self, quick: bool = False) -> None:
        """Finish the segment: close both encoders, then fold in the sound track.

        ``quick`` is for an abrupt exit, where Windows only grants a few
        seconds: the same steps with short waits (the sound is on disk as it
        is captured, so killing the microphone capture loses nothing).
        """
        self._closing = True
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5 if quick else 10)
            except subprocess.TimeoutExpired:
                log.warning("video encoder for %s did not finish in time, killing it",
                            self.path.name)
                proc.kill()
                proc.wait(timeout=5)
            if proc.returncode not in (0, None) and self._stderr:
                log.warning("ffmpeg exit %s for %s: %s", proc.returncode, self.path.name,
                            " | ".join(list(self._stderr)[-3:]))
        self._stop_audio(quick)
        if self._audio_started:
            self._mux_audio()
        if self.video_path == self.path and (
                not self.path.exists() or _file_size(self.path) == 0):
            log.warning("empty recording file %s", self.path)

    def close_fast(self, timeout: float = 1.5) -> None:
        """Finalise quickly when Windows is about to kill the process.

        Closing stdin makes ffmpeg write a playable MP4, which is fast.
        Mixing the sound track in is left to ``recover_unfinished()`` on the
        next start: the sound file is kept next to the video.
        """
        self._closing = True
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        audio, self.audio_proc = self.audio_proc, None
        if audio is not None:
            try:
                if audio.stdin:
                    audio.stdin.close()
            except Exception:
                pass
            try:
                audio.wait(timeout=min(timeout, 0.5))   # the sound is on disk already
            except subprocess.TimeoutExpired:
                audio.kill()
                audio.wait(timeout=1)
        if self.video_path != self.path:
            if self._audio_started and self.audio_flowing():
                _write_offset(self.audio_path, self._audio_offset)
                log.info("fast finalise %s (sound kept for the next start)", self.path.name)
            else:
                self.audio_path.unlink(missing_ok=True)
                _offset_path(self.audio_path).unlink(missing_ok=True)
                _publish(self.video_path, self.path)
        log.info("fast finalise %s", self.path.name)

    def _stop_audio(self, quick: bool = False) -> None:
        proc, self.audio_proc = self.audio_proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
        except Exception:
            pass
        # A capture that never wrote any sound is usually stuck inside the
        # device and never reads the quit command: do not sit out the whole
        # timeout waiting for it (sound already written survives a kill).
        # Every sound frame is already on disk, so a short wait costs nothing:
        # ``quick`` (abrupt exit, a few seconds in total) does not sit out a
        # capture that is slow to let go of the microphone.
        flowing = self.audio_flowing()
        timeout = 0.5 if quick else (8 if flowing else 2)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            log.warning("microphone capture %s did not stop in time%s, killing it",
                        self.path.name, "" if flowing else " (no sound was captured)")
            proc.kill()
            proc.wait(timeout=3)
        if self._audio_stderr:
            log.warning("microphone capture %s ended with: %s",
                        self.path.name, self.audio_error)

    def _video_seconds(self) -> Optional[float]:
        if self.frames:
            return self.frames / self.fps
        return _duration_of(self.video_path)

    def _mux_audio(self) -> None:
        """Fold the captured sound into the video file (a stream copy: seconds)."""
        video, audio = self.video_path, self.audio_path
        if not video.exists():
            audio.unlink(missing_ok=True)
            return
        if not audio.exists() or not self.audio_flowing():
            # nothing usable was captured: keep the plain video
            log.info("no sound captured for %s: keeping it without a sound track", self.path.name)
            audio.unlink(missing_ok=True)
            _publish(video, self.path)
            return
        if _mix_into(video, audio, self.path, offset=self._audio_offset,
                     seconds=self._video_seconds()):
            log.info("audio muxed into %s", self.path.name)
            audio.unlink(missing_ok=True)
            _offset_path(audio).unlink(missing_ok=True)
            video.unlink(missing_ok=True)
        else:
            # Neither the picture nor the sound is removed: the pair stays for
            # recover_unfinished() on the next start, which needs the delay.
            _write_offset(audio, self._audio_offset)
            log.warning("audio mux failed for %s: kept for the next start", self.path.name)


class AudioOnlyRecorder:
    """Microphone-only recording for the 'camera off, audio on' state.

    The microphone is captured to AAC while it records (same reason as
    FfmpegSegment: dshow timestamps are unreliable), then wrapped in a
    standard audio-only MP4 when the segment ends so it is playable in
    ordinary media players.
    """

    AUDIO_START_GRACE = FfmpegSegment.AUDIO_START_GRACE
    AUDIO_RESTART_LIMIT = FfmpegSegment.AUDIO_RESTART_LIMIT

    def __init__(self, root: Path, device: str, bitrate: str = "64k") -> None:
        self.root = root
        self.device = device.strip()
        self.bitrate = bitrate or "64k"
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self.path: Optional[Path] = None
        self.audio_path: Optional[Path] = None
        self.error = ""
        self._started = False   # start() 已经执行过
        self._opened_at = 0.0   # 当前采集进程是什么时候启动的
        self._failed = False    # 重试多次仍没有声音

    @property
    def active(self) -> bool:
        return bool(self._proc and self._proc.poll() is None and not self._stop.is_set())

    @property
    def lost(self) -> bool:
        """The capture is gone for good (exited by itself / never produced sound)."""
        return self.audio_state() == "lost"

    def audio_state(self) -> str:
        """"off" | "starting" | "flowing" | "lost" (see FfmpegSegment.audio_state)."""
        if not self._started or self._stop.is_set():
            return "off"
        if self._failed or not self.active:
            return "lost"
        return "flowing" if self._flowing() else "starting"

    def _audio_bytes(self) -> int:
        return _file_size(self.audio_path)

    def _flowing(self) -> bool:
        return self._audio_bytes() > AUDIO_FLOW_BYTES

    def current_file(self) -> Optional[Path]:
        return self.path

    def bytes_written(self) -> int:
        return self._audio_bytes()

    @property
    def open_files(self) -> list[Path]:
        """Files the capture holds open right now (the retention must not touch them)."""
        return [self.audio_path, self.path]

    def _launch(self) -> None:
        """Start a fresh ffmpeg process capturing to ``audio_path``."""
        self._proc = subprocess.Popen(
            _audio_capture_cmd(self.device, self.bitrate, self.audio_path),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._opened_at = time.time()

    def start(self) -> None:
        if not self.device:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self.path = _audio_target(self.root, date.today())
        self.audio_path = self.path.with_name(self.path.stem + ".aac")
        try:
            self._launch()
        except Exception as exc:
            self.error = str(exc)
            log.warning("audio-only capture failed to start: %s", exc)
            self._proc = None
            self._started = True
            return
        self._started = True
        self._thread = threading.Thread(target=self._watch, name="audio-only", daemon=True)
        self._thread.start()
        log.info("audio-only recording -> %s", self.path)

    def _watch(self) -> None:
        """Wait for the capture; restart one that stays silent (see FfmpegSegment)."""
        restarts = 0
        while not self._stop.is_set():
            proc = self._proc
            if proc is None:
                return
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if self._proc is not proc or self._stop.is_set():
                    return          # replaced or stopped meanwhile
                if self._flowing() or time.time() - self._opened_at < self.AUDIO_START_GRACE:
                    continue
                if restarts >= self.AUDIO_RESTART_LIMIT:
                    log.error("audio-only capture produced no sound after %d restarts: "
                              "giving up", restarts)
                    self._failed = True
                    self.error = "麦克风一直采集不到声音"
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                    self._proc = None
                    return
                restarts += 1
                log.warning("audio-only capture produced no sound for %.0fs: restarting it "
                            "(attempt %d)", time.time() - self._opened_at, restarts)
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                    self._launch()
                except Exception as exc:
                    log.exception("restarting the audio-only capture failed: %s", exc)
                    self._proc = None
                    self.error = str(exc)
                    return
                continue
            if self._proc is not proc or self._stop.is_set():
                return
            if proc.returncode not in (0, None):
                self.error = f"录音进程已退出（代码 {proc.returncode}）"
                log.warning("audio-only capture stopped: %s", self.error)
            return

    def stop(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        thread, self._thread = self._thread, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.wait(timeout=8 if self._flowing() else 2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        self._finalize()

    def fast_stop(self) -> None:
        """Quick shutdown: close the stream cleanly, wrap it on the next start."""
        self._stop.set()
        proc, self._proc = self._proc, None
        thread, self._thread = self._thread, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1)
        log.info("fast stop audio-only (sound kept for next start)")

    def _finalize(self) -> None:
        audio, out = self.audio_path, self.path
        if audio is None or out is None:
            return
        if not self._flowing():
            audio.unlink(missing_ok=True)
            return
        if _mix_into(None, audio, out):
            log.info("audio-only saved -> %s", out.name)
            audio.unlink(missing_ok=True)
        # on failure the sound file stays; recover_unfinished() retries it

    def wait(self, timeout: float) -> None:
        """stop() is synchronous; nothing to wait for."""


class _FrameSlot:
    """Latest-frame holder shared between the capture thread and a writer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame: Optional[np.ndarray] = None
        self._ts = 0.0
        self.count = 0

    def put(self, frame: np.ndarray) -> None:
        with self._lock:
            self._frame = frame
            self._ts = time.time()
            self.count += 1

    def get(self) -> tuple[Optional[np.ndarray], float]:
        with self._lock:
            return self._frame, self._ts


class DailyRecorder:
    """Writes one MP4 per day at a fixed frame rate."""

    def __init__(
        self,
        root: Path,
        width: int,
        height: int,
        fps: int,
        crf: int = 30,
        maxrate: str = "900k",
        max_file_mb: int = 4096,
        threads: int = 0,
        preset: str = "veryfast",
        audio_device: str = "",
        audio_bitrate: str = "64k",
    ) -> None:
        self.root = root
        self.width, self.height, self.fps = width, height, max(1, int(fps) if fps else 8)
        self.crf, self.maxrate, self.max_file_mb = crf, maxrate, max_file_mb
        self.threads = threads
        self.preset = preset
        self.audio_device = audio_device
        self.audio_bitrate = audio_bitrate

        self._slot = _FrameSlot()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._watchdog: Optional[threading.Thread] = None
        self._seg: Optional[FfmpegSegment] = None
        self._seg_date: Optional[date] = None
        self._seg_index = 0
        self._audio_last_state = "off"
        self._lock = threading.Lock()

        self.frames_written = 0
        self.skipped = 0
        self.error: str = ""
        # Used by clear_all(): pause the writer so the active segment can be
        # closed and its file unlinked (Windows cannot delete an open file).
        self._suspend = threading.Event()
        self._suspended = threading.Event()

    # -- public ---------------------------------------------------------
    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="daily-recorder", daemon=True)
        self._thread.start()
        self._watchdog = threading.Thread(target=self._watch, name="recorder-watchdog", daemon=True)
        self._watchdog.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=8)
            # the writer may still be finalising its segment: keep the handle
            # so wait() can stand by until the sound track is in the file
            if not t.is_alive():
                self._thread = None
        self._close_segment()

    def wait(self, timeout: float) -> bool:
        """Wait until the writer thread has finished finalising (True when done)."""
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
            return not t.is_alive()
        return True

    def fast_finalize(self) -> None:
        """Quick shutdown: make the MP4 playable, mix audio on next start."""
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        self._thread = None
        with self._lock:
            seg, self._seg = self._seg, None
        if seg is not None:
            try:
                seg.close_fast()
            except Exception:
                log.exception("fast finalise of segment failed")

    def audio_lost(self) -> tuple[bool, str]:
        """(microphone capture died, reason).

        False while no segment is open (one is being rotated), so a slow
        finalise is never reported as a dead microphone.
        """
        seg = self._seg
        if seg is None or not self.audio_device:
            return False, ""
        return seg.audio_lost, seg.audio_error

    def audio_state(self) -> str:
        """"off" | "starting" | "flowing" | "lost" (see FfmpegSegment.audio_state).

        While no segment is open the recorder is between segments or waiting
        for its first frame: the microphone is then starting, except after a
        failure (which stays "lost" until the next segment proves otherwise).
        """
        if not self.audio_device or self._thread is None or self._stop.is_set():
            return "off"
        seg = self._seg
        if seg is None:
            return "lost" if self._audio_last_state == "lost" else "starting"
        self._audio_last_state = seg.audio_state()
        return self._audio_last_state

    def _watch(self) -> None:
        """Housekeeping every 5s: kill a wedged encoder, revive a silent microphone."""
        last_seen = -1
        last_change = time.time()
        while not self._stop.wait(5):
            try:
                seg = self._seg
                if seg is not None:
                    seg.check_audio()
                written = self.frames_written
                if written != last_seen:
                    last_seen = written
                    last_change = time.time()
                    continue
                frame, ts = self._slot.get()
                stale = (time.time() - ts) > 2.0
                if not stale and time.time() - last_change > 20 and self._seg is not None:
                    log.error("recorder stalled, restarting encoder")
                    self._seg.kill()
                    self._close_segment()
                    last_change = time.time()
            except Exception:
                log.exception("recorder watchdog failed")

    def submit(self, frame: np.ndarray) -> None:
        """Called from the capture thread; never blocks."""
        self._slot.put(frame)

    @property
    def current_file(self) -> Optional[Path]:
        seg = self._seg
        if seg is None:
            return None
        # 录音模式下真正写入的是 .video.mp4，直到 close() 合成音轨后才变成
        # 最终文件名。状态接口要报实际在写的文件，页面才能识别"录制中"。
        return seg.video_path if seg.video_path.exists() else seg.path

    def today_size(self) -> int:
        p = self.current_file
        return _file_size(p) if p is not None else 0

    @property
    def open_files(self) -> list[Path]:
        """Files the writer holds open right now (the retention must not touch them)."""
        seg = self._seg
        return [seg.video_path, seg.audio_path] if seg is not None else []

    @property
    def dropped(self) -> int:  # kept for API compatibility with the status page
        return self.skipped

    def clear_all(self, timeout: float = 8.0) -> int:
        """Close the active segment, delete every recording, then auto-resume.

        Returns the number of files removed. Pauses the writer briefly so the
        ffmpeg process releases its file handle before unlink (required on
        Windows) and resets segment numbering so recording starts fresh.
        """
        live = self._thread is not None and self._thread.is_alive()
        if live:
            self._suspend.set()
            self._suspended.wait(timeout)
        else:
            self._close_segment()

        removed = 0
        for p in sorted(self.root.glob("*.mp4")):
            try:
                p.unlink()
                removed += 1
                log.info("deleted recording %s", p.name)
            except OSError as e:
                log.warning("could not delete %s: %s", p.name, e)

        with self._lock:
            self._seg_index = 0
            self._seg_date = None
        self._suspend.clear()
        self._suspended.clear()
        return removed

    # -- internals -------------------------------------------------------
    def _run(self) -> None:
        # Wall-clock locked timeline.  We write exactly ``fps`` frames for
        # every real second, repeating the newest camera frame when capture is
        # slower than the target rate.  Resyncing the tick on lag (the old
        #  behaviour) silently dropped frames and made playback look sped-up.
        interval = 1.0 / self.fps
        start = time.time()
        next_index = 1  # the frame slot index we should be writing now
        while not self._stop.is_set():
            try:
                if self._suspend.is_set():
                    self._close_segment()
                    self._suspended.set()
                    self._stop.wait(0.05)
                    start = time.time() - next_index * interval  # freeze timeline
                    continue
                self._suspended.clear()
                now = time.time()
                due = int((now - start) / interval) + 1
                if due <= next_index:
                    self._stop.wait(min(interval, 0.02))
                    continue
                # Never burst more than one second of frames at once (keeps a
                # CPU spike from generating a huge duplicate-frame block).
                count = min(due - next_index, self.fps)
                frame, ts = self._slot.get()
                if frame is None:
                    self._stop.wait(0.05)
                    continue
                stale = (time.time() - ts) > 5.0
                if stale:
                    self.skipped += count
                else:
                    for _ in range(count):
                        try:
                            if self._ensure_segment(frame) and self._seg and self._seg.write(frame):
                                self.frames_written += 1
                            else:
                                self._close_segment()
                                break
                        except Exception as exc:
                            self.error = str(exc)
                            log.exception("recorder write failed")
                            self._close_segment()
                            break
                next_index += count
            except Exception as exc:
                # This thread is the only writer: it must survive anything.
                self.error = str(exc)
                log.exception("recorder iteration failed; continuing")
                self._stop.wait(0.2)

    def _ensure_segment(self, frame: np.ndarray) -> bool:
        today = date.today()
        rotate = False
        size_split = False
        if self._seg is None:
            rotate = True
        elif self._seg_date != today:
            log.info("midnight rotation")
            rotate = True
        elif not self._seg.alive():
            rotate = True
        elif self.max_file_mb and _file_size(self._seg.video_path) > \
                self.max_file_mb * 1024 * 1024:
            # The file actually being written is .video.mp4 while sound is on;
            # checking the final name there never triggered a rotation.
            # _file_size() seeks to the real end: stat() caches the size of a
            # file another process is still writing on NTFS and can report a
            # stale, much smaller value, letting a segment overshoot badly.
            log.info("size rotation at %dMB", self.max_file_mb)
            rotate = True
            size_split = True

        if rotate:
            previous = self._seg_date
            self._close_segment()
            if size_split:
                # Keep the 100 MB segments as separate files: the usual
                # end-of-day merge would put them back into one big file.
                try:
                    _no_merge_marker(self.root, today).touch(exist_ok=True)
                except OSError:
                    log.exception("could not mark %s as size-split", today)
            if self._seg_index == 0 or self._seg_date != today:
                self._seg_index = _next_segment_index(self.root, today)
            self._seg_date = today
            self._seg = FfmpegSegment(
                _day_path(self.root, today, self._seg_index),
                self.width, self.height, self.fps, self.crf, self.maxrate,
                threads=self.threads, preset=self.preset,
                audio_device=self.audio_device, audio_bitrate=self.audio_bitrate,
            )
            self._seg.start()
            self._seg_index += 1
            if previous is not None and previous != today:
                # a new day started: fold yesterday's restart segments together
                threading.Thread(
                    target=merge_day_segments, args=(self.root, today), daemon=True
                ).start()
        return self._seg is not None

    def _close_segment(self) -> None:
        with self._lock:
            seg, self._seg = self._seg, None
        if seg is not None:
            try:
                seg.close()
            except Exception:
                log.exception("closing recording segment %s failed", seg.path.name)


def _day_path(root: Path, day: date, index: int) -> Path:
    if index <= 1:
        return root / f"{day.isoformat()}.mp4"
    return root / f"{day.isoformat()}_part{index}.mp4"


def _next_index(root: Path, base: Path, prefix: str,
                ignore: Iterable[Path] = ()) -> int:
    """One past the highest part number in use for ``base`` / ``prefix``N.

    A slot counts as used by its final file *or* by its temporary
    ``.video.mp4`` / ``.audio.*`` files, so a recording kept for recovery is
    never overwritten by a new one. ``ignore`` leaves the files being repaired
    now out of the count.
    """
    skip = set(ignore)
    used = [base.with_name(base.name + ext) for ext in _SLOTS]
    highest = 1 if any(p.exists() and p not in skip for p in used) else 0
    for p in root.glob(prefix + "[0-9]*"):
        if p in skip:
            continue
        m = re.fullmatch(r"(\d+)(?:\.\w+)+", p.name[len(prefix):])
        if m:
            highest = max(highest, int(m[1]))
    return highest + 1


def _next_segment_index(root: Path, day: date, ignore: Iterable[Path] = ()) -> int:
    return _next_index(root, root / day.isoformat(), f"{day.isoformat()}_part", ignore)


def _audio_target(root: Path, day: date, ignore: Iterable[Path] = ()) -> Path:
    """Where a microphone-only segment for ``day`` goes (numbering as _next_index)."""
    stem = f"{day.isoformat()}_audio"
    index = _next_index(root, root / stem, f"{stem}_part", ignore)
    return root / (f"{stem}.mp4" if index <= 1 else f"{stem}_part{index}.mp4")


class ClipRecorder:
    """Short fixed-rate clip for one detection event."""

    def __init__(
        self,
        path: Path,
        width: int,
        height: int,
        fps: int,
        duration: float,
        crf: int = 26,
        maxrate: str = "1400k",
        on_done: Optional[Callable[[Path, float], None]] = None,
        threads: int = 0,
        preset: str = "veryfast",
        audio_device: str = "",
        audio_bitrate: str = "64k",
    ) -> None:
        self.path = path
        self.width, self.height, self.fps = width, height, max(1, int(fps))
        self.duration = duration
        self.crf, self.maxrate = crf, maxrate
        self.on_done = on_done
        # A clip is a few seconds: +faststart costs nothing and lets the
        # browser play it straight away.
        self._seg = FfmpegSegment(path, width, height, self.fps, crf, maxrate,
                                  threads=threads, preset=preset,
                                  audio_device=audio_device,
                                  audio_bitrate=audio_bitrate,
                                  faststart=True)
        self._slot = _FrameSlot()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="clip-recorder", daemon=True)
        self._started = 0.0
        self._quick = False      # set by fast_finalize(): finalise with short waits

    def start(self) -> None:
        self._started = time.time()
        self._seg.start()
        self._thread.start()

    def submit(self, frame: np.ndarray) -> None:
        self._slot.put(frame)

    def stop(self) -> None:
        self._stop.set()

    def fast_finalize(self, timeout: float = 3.0) -> None:
        """Abrupt exit (the console window is closing): finish the clip now.

        The clip writer's own finalisation runs as usual – sound folded in,
        the event record updated – only with short waits, so a clip that is
        recording is not left behind as an unplayable file.
        """
        self._quick = True
        self._stop.set()
        self.wait(timeout)

    def wait(self, timeout: float) -> None:
        """Stand by until the clip is written to disk (matters when shutting down)."""
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout)

    def _run(self) -> None:
        interval = 1.0 / self.fps
        deadline = self._started + self.duration
        next_tick = time.time()
        try:
            while not self._stop.is_set() and time.time() < deadline:
                next_tick += interval
                frame, ts = self._slot.get()
                if frame is not None and time.time() - ts < 2.0 and not self._seg.write(frame):
                    break
                delay = next_tick - time.time()
                if delay > 0:
                    self._stop.wait(delay)
                else:
                    next_tick = time.time()
        except Exception:
            log.exception("event clip writer failed")
        finally:
            # Whatever happens above, the file is completed and reported.
            try:
                self._seg.close(quick=self._quick)
            except Exception:
                log.exception("closing event clip %s failed", self.path.name)
            if self.on_done:
                try:
                    self.on_done(self.path, time.time() - self._started)
                except Exception:
                    log.exception("clip on_done callback failed")


def _day_of(stem: str) -> Optional[date]:
    try:
        return datetime.strptime(
            stem.split("_part")[0].removesuffix("_audio"), "%Y-%m-%d"
        ).date()
    except ValueError:
        return None


def _sidecar(root: Path, stem: str) -> Optional[Path]:
    """The sound captured next to ``<stem>.video.mp4`` (AAC, or a WAV left by
    an older version)."""
    for suffix in (".audio.aac", ".audio.wav"):
        p = root / (stem + suffix)
        if p.exists():
            return p
    return None


def _no_merge_marker(root: Path, day: date) -> Path:
    """A day whose segments were split by size stays split (100 MB files)."""
    return root / f"{day.isoformat()}.nomerge"


def _offset_path(audio: Path) -> Path:
    return audio.with_suffix(".offset")


def _write_offset(audio: Path, offset: float) -> None:
    """Remember the measured start delay for a mux that is done next start."""
    try:
        _offset_path(audio).write_text(f"{max(0.0, offset):.3f}", "ascii")
    except OSError:
        pass


def _recovered_offset(video: Path, audio: Path) -> float:
    """Start delay of a pair left behind by an abrupt exit."""
    p = _offset_path(audio)
    if p.exists():
        try:
            return max(0.0, min(30.0, float(p.read_text("ascii").strip())))
        except (OSError, ValueError):
            pass
    if os.name == "nt":
        # NTFS creation time still carries the order of the two processes
        # even if the program was killed before it could write the sidecar.
        try:
            gap = audio.stat().st_ctime - video.stat().st_ctime
            if 0 < gap < 30:
                return gap
        except OSError:
            pass
    return 0.0


def recover_unfinished(root: Path) -> None:
    """Finish segments left behind by an abrupt exit (console close / kill).

    An interrupted close leaves ``<day>.video.mp4`` + ``<day>.audio.*`` and
    sometimes a partial ``.mux.mp4``.  Finalising at shutdown is unreliable
    when Windows only grants a few seconds, so the sound track is folded in
    here on the next start instead — neither the video nor the audio is lost.
    A pair that still cannot be combined is kept, sound included, and tried
    again on a later start.
    """
    try:
        root.mkdir(parents=True, exist_ok=True)
        for p in root.glob("*.mux.mp4"):
            p.unlink(missing_ok=True)   # 合成中断的半成品

        for video in sorted(root.glob("*.video.mp4")):
            stem = video.name[: -len(".video.mp4")]
            audio = _sidecar(root, stem)
            final = root / f"{stem}.mp4"
            if final.exists() and final.stat().st_size >= 1024:
                # 当天的正式文件已存在：这是另一段没来得及收尾的录像
                day = _day_of(stem)
                if day is None:
                    video.unlink(missing_ok=True)
                    if audio:
                        audio.unlink(missing_ok=True)
                    continue
                final = _day_path(root, day, _next_segment_index(root, day, {video}))
            offset = _recovered_offset(video, audio) if audio is not None else 0.0
            if _mix_into(video, audio, final, offset=offset):
                # 没有可用的声音时 _mix_into 只留下视频，同样算完成
                video.unlink(missing_ok=True)
                if audio:
                    audio.unlink(missing_ok=True)
                    _offset_path(audio).unlink(missing_ok=True)
            else:
                log.warning("recover kept %s for a later retry", video.name)
                # 视频索引坏了（断电/强杀时的 moov atom 丢失）：整段画面救不回来，
                # 但音频文件往往是完好的。把声音单独封装成可播放的音频 MP4，
                # 至少保住录音；原始 .video.mp4 / .audio.* 一律保留，交给用户处理。
                if audio is not None and _file_size(audio) > AUDIO_FLOW_BYTES:
                    rescued = root / f"{stem}_rescued_audio.mp4"
                    if not rescued.exists() and _mix_into(None, audio, rescued):
                        log.warning("video %s unreadable: saved its sound to %s",
                                    video.name, rescued.name)

        # 纯录音中断：声音文件还在，包成可播放的音频 MP4（含 _audio_partN）
        leftovers = sorted(root.glob("*_audio*.aac")) + sorted(root.glob("*_audio*.wav"))
        for audio in leftovers:
            size = _file_size(audio)
            tiny = (size - 44 < AUDIO_BYTES_PER_SEC * 0.5 if audio.suffix == ".wav"
                    else size < AUDIO_FLOW_BYTES)
            if tiny:
                audio.unlink(missing_ok=True)   # 只写了一点，没有内容
                continue
            day = _day_of(audio.stem)
            if day is None:
                continue
            if _mix_into(None, audio, _audio_target(root, day, {audio})):
                audio.unlink(missing_ok=True)

        # 没有对应视频的孤立音轨；视频还留着（等下次重试）的音轨要保住
        for audio in list(root.glob("*.audio.aac")) + list(root.glob("*.audio.wav")):
            stem = audio.name.split(".audio.")[0]
            if not (root / f"{stem}.video.mp4").exists():
                audio.unlink(missing_ok=True)
                _offset_path(audio).unlink(missing_ok=True)
    except Exception:
        log.exception("recover_unfinished failed")


def merge_day_segments(root: Path, skip: Optional[date] = None) -> None:
    """Merge ``YYYY-MM-DD_partN.mp4`` segments back into one file per day.

    Called at startup and whenever monitoring stops, so a restart in the
    middle of the day still ends up as a single daily file.  A day whose
    segments were recorded with the sound switched on and off is left as it
    is: stream-copying such files together silently drops the sound of the
    later segments, and separate playable files beat a silent merge.  Days
    marked by a size rotation keep their 100 MB segments as separate files.
    """
    with _merge_lock:
        try:
            groups: dict[str, list[Path]] = {}
            for p in root.glob("*_part*.mp4"):
                if p.name.endswith((".video.mp4", ".mux.mp4", ".merge.mp4")):
                    continue   # temporary files of a segment still being finalised
                stem = p.name.split("_part")[0]
                if stem.endswith("_audio"):
                    continue  # 纯录音分段不参与视频合并
                try:
                    day = datetime.strptime(stem, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if skip and day >= skip:
                    continue
                groups.setdefault(stem, []).append(p)
            for stem, parts in groups.items():
                if _no_merge_marker(root, date.fromisoformat(stem)).exists():
                    log.info("kept %d segments of %s separate: size-split day",
                             len(parts), stem)
                    continue
                base = root / f"{stem}.mp4"
                parts.sort(key=lambda p: int(p.name.split("_part")[1].split(".")[0]))
                if base.exists() and base.stat().st_size < 1024:
                    base.unlink(missing_ok=True)
                inputs = ([base] if base.exists() else []) + parts
                if len(inputs) < 2:
                    continue
                if _mixed_sound(inputs):
                    log.info("kept %d segments of %s separate: the sound was "
                             "switched on/off between them", len(inputs), stem)
                    continue
                _concat(inputs, base)
        except Exception:
            log.exception("merge_day_segments failed")


def _mixed_sound(inputs: list[Path]) -> bool:
    """True when the files differ in whether they carry a sound track."""
    flags = [_has_audio(p) for p in inputs]
    if any(f is None for f in flags):
        return False   # could not tell: leave it to the muxer as before
    return len(set(flags)) > 1


def _concat_quote(path: Path) -> str:
    """A path for ffmpeg's concat list: single-quoted, a quote inside as '\''."""
    return "'" + str(path.resolve()).replace("'", "'\\''") + "'"


def _concat(inputs: list[Path], out: Path) -> bool:
    listfile = out.parent / f".concat_{out.stem}.txt"
    tmp = out.with_name(out.stem + ".merge.mp4")
    try:
        # ffmpeg's concat list quotes paths in single quotes; an apostrophe
        # inside one is written as '\''.
        lines = [f"file {_concat_quote(p)}" for p in inputs]
        listfile.write_text("\n".join(lines) + "\n", "utf-8")
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(listfile),
            "-c", "copy", "-f", "mp4", str(tmp),
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=3600)
        if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024:
            log.warning("concat failed for %s: %s", out.name,
                        res.stderr.decode("utf-8", "replace")[-300:])
            return False
        tmp.replace(out)
        for p in inputs:
            if p != out:
                p.unlink(missing_ok=True)
        log.info("merged %d segments -> %s", len(inputs), out.name)
        return True
    except Exception as exc:
        log.warning("merging into %s failed: %s", out.name, exc)
        return False
    finally:
        listfile.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
