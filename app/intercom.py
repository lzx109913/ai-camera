"""Walkie-talkie audio output: play raw PCM streamed from the browser on the
local speakers.

The browser captures the microphone with the Web Audio API, downsampled to
16 kHz mono int16, and streams PCM chunks over a WebSocket. A sounddevice
RawOutputStream consumes that PCM at real-time pace; when the queue runs dry
it plays silence so a slow network cannot make playback drift or pile up
stale audio.

No decoding is needed (raw int16 goes straight to the sound card), so ffmpeg
is not involved here.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Optional

import numpy as np

log = logging.getLogger("aicam")

SAMPLE_RATE = 16000          # 16 kHz mono is plenty for speech, and cheap
CHANNELS = 1
SAMPLE_WIDTH = 2             # int16
# 200 ms per callback (was 100 ms). The callback runs on PortAudio's audio
# thread and must fill its buffer in time; when the CPU is saturated by the
# recorder/detector that thread can be starved and PortAudio underflows —
# heard as dropouts or no sound at all. Halving the callback rate doubles the
# slack, at the cost of ~100 ms more latency (irrelevant for walkie-talkie).
BLOCK = 3200

# 播放端温和线性增益。关闭浏览器 AGC/降噪后 UU 虚拟麦克风电平偏低，
# 之前在采集端用 tanh(v*3) 放大，把底噪一起放大约 3 倍且产生谐波失真，
# 听感就是"强烈电流噪音 + 破音"。改到这里做纯线性放大 + 限幅：音量提上来，
# 但不引入非线性失真。想调音量只改这个数（1.0 = 不放大）。
PLAY_GAIN = 1.35

# 前端现在按恒定速率每 50ms 发一块（1600 字节 @16kHz），不再是原来
# 256ms 一大块。队列按块数计，20 块只有 1 秒缓冲，不足以吸收 UU 远程
# 的网络抖动；调到 60 块 (~3 秒) 才能稳住，配合前端抖动缓冲彻底消除
# "忽满忽空 -> 放不全/卡顿"。超时的旧块仍会被丢弃，避免延迟越积越大。
MAX_QUEUE_CHUNKS = 60


class IntercomPlayer:
    """Thread-safe, lazily started speaker for one active talk session."""

    def __init__(self) -> None:
        self._error: Optional[str] = None
        self._sd = None
        try:
            import sounddevice as sd  # noqa: F401
            self._sd = sd
        except Exception as exc:  # pragma: no cover - dependency present in prod
            self._error = f"播放库未安装: {exc}"
        self._lock = threading.Lock()
        self._stream = None
        self._pcm: "queue.Queue[bytes]" = queue.Queue(maxsize=MAX_QUEUE_CHUNKS)
        self._pending = b""          # tail of a chunk not yet played by the callback
        self._active = False
        self._bytes_played = 0
        self._bytes_received = 0  # PCM bytes accepted from the browser this session
        self._bytes_dropped = 0
        self._underflows = 0     # PortAudio couldn't get data in time (CPU starvation)
        self._underflow_logged = False

    @property
    def available(self) -> bool:
        return self._error is None

    @property
    def error(self) -> Optional[str]:
        return self._error

    @property
    def active(self) -> bool:
        return self._active

    def stats(self) -> dict:
        return {
            "available": self.available,
            "error": self._error,
            "active": self._active,
            "sample_rate": SAMPLE_RATE,
            "bytes_played": self._bytes_played,
            "bytes_received": self._bytes_received,
            "bytes_dropped": self._bytes_dropped,
            "underflows": self._underflows,
        }

    # -- playback ---------------------------------------------------------
    def start(self) -> bool:
        """Open the output stream. Returns False if audio output is unavailable."""
        with self._lock:
            if self._active:
                return True
            if not self.available:
                return False
            try:
                stream = self._sd.RawOutputStream(
                    samplerate=SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="int16",
                    blocksize=BLOCK,
                    callback=self._callback,
                )
                stream.start()
                self._stream = stream
                self._active = True
                self._bytes_played = 0
                self._bytes_received = 0
                self._bytes_dropped = 0
                self._underflows = 0
                self._underflow_logged = False
                log.info("intercom playback started at %d Hz", SAMPLE_RATE)
                return True
            except Exception as exc:
                self._error = f"无法打开扬声器: {exc}"
                log.warning("intercom playback unavailable: %s", exc)
                return False

    def _callback(self, outdata, frames, time, status):  # pragma: no cover - audio thread
        # Output underflow means PortAudio had to play silence because this
        # callback arrived too late — the audio thread was starved by a busy
        # CPU. Count it so the UI can explain intermittent dropouts.
        if status and getattr(status, "output_underflow", False):
            self._underflows += 1
            if not self._underflow_logged:
                self._underflow_logged = True
                log.warning("intercom output underflow: audio thread starved; "
                            "consider turning off person detection to free CPU")
        need = frames * CHANNELS * SAMPLE_WIDTH
        buf = bytearray(self._pending)   # carry over the unplayed tail of the last chunk
        self._pending = b""
        while len(buf) < need:
            try:
                buf.extend(self._pcm.get_nowait())
            except queue.Empty:
                break
        # Keep anything beyond this callback for the next one — never drop it.
        if len(buf) > need:
            self._pending = bytes(buf[need:])
            buf = buf[:need]
        if len(buf) < need:
            buf.extend(b"\x00" * (need - len(buf)))
        # 关键：必须先把字节流解析成 int16 数值再写入声卡缓冲。
        # 之前写成 outdata[:] = bytes(buf)，NumPy 2.x 会把它当成
        # "把 bytes 字符串转成整数"，直接抛 ValueError —— 回调每帧都失败，
        # PCM 根本没进声卡，表现就是"只有一点声音/几乎没声"。这在 1.x 上
        # 勉强能工作，升级到 2.x 后彻底失效，所以之前调队列/缓冲都没用。
        raw = bytes(buf)
        if isinstance(outdata, np.ndarray):
            # 真实 sounddevice：outdata 是 (frames, channels) 的 int16 ndarray，
            # 必须按 int16 视图写入；直接塞 bytes 在 NumPy 2.x 下会抛异常。
            pcm = np.frombuffer(raw, dtype="<i2")
            if PLAY_GAIN != 1.0:
                # 播放端温和线性增益（纯乘法 + 限幅，不产生 tanh 那种谐波失真）。
                pcm = np.clip(pcm.astype(np.float32) * PLAY_GAIN, -32768, 32767).astype("<i2")
            outdata[:] = pcm.reshape(frames, CHANNELS)
        else:
            # 测试用的 bytearray/可写 buffer：按原始字节写入即可（增益只作用于
            # 真实声卡路径，测试仍可逐字节断言队列/续播逻辑）。
            outdata[:] = raw
        self._bytes_played += need

    # -- incoming PCM -----------------------------------------------------
    def feed(self, pcm: bytes) -> bool:
        """Enqueue a raw int16 PCM chunk. Returns True if it was queued."""
        if not pcm or not self.available:
            return False
        self._bytes_received += len(pcm)
        # Drop oldest if the queue is full (keep latency low).
        while self._pcm.full():
            try:
                self._pcm.get_nowait()
                self._bytes_dropped += 1
            except queue.Empty:
                break
        try:
            self._pcm.put_nowait(pcm)
            return True
        except queue.Full:  # pragma: no cover - handled above
            self._bytes_dropped += 1
            return False

    def flush(self) -> None:
        """Drain queued PCM and any partial chunk (used when a talk session ends)."""
        self._pending = b""
        while True:
            try:
                self._pcm.get_nowait()
            except queue.Empty:
                break

    def stop(self) -> None:
        """Close the output stream (call on shutdown)."""
        with self._lock:
            if not self._active:
                return
            try:
                if self._stream is not None:
                    self._stream.stop()
                    self._stream.close()
            except Exception as exc:  # pragma: no cover
                log.warning("intercom stop error: %s", exc)
            self._stream = None
            self._active = False
        self.flush()


# Module-level singleton shared by all WebSocket connections.
player = IntercomPlayer()
