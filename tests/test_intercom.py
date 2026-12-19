"""Walkie-talkie output: PCM queueing, latency cap and graceful degradation.

The sounddevice stream is replaced with a fake so tests never touch the real
speakers (and still pass on machines with no audio device).
"""
from __future__ import annotations

import struct
import sys
import types

import pytest

from app import intercom


class FakeStream:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.closed = False
        self.callback = kwargs.get("callback")

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def close(self):
        self.closed = True


@pytest.fixture
def fake_sd(monkeypatch):
    """Install a fake sounddevice module and return a factory that makes players."""
    created = []

    def make(**kwargs):
        s = FakeStream(**kwargs)
        created.append(s)
        return s

    fake = types.ModuleType("sounddevice")
    fake.RawOutputStream = make
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return created


def test_defaults_are_speech_settings():
    assert intercom.SAMPLE_RATE == 16000
    assert intercom.CHANNELS == 1
    assert intercom.SAMPLE_WIDTH == 2


def test_player_starts_stream_with_expected_params(fake_sd):
    p = intercom.IntercomPlayer()
    assert p.available
    assert p.start() is True
    s = fake_sd[0]
    assert s.kwargs["samplerate"] == 16000
    assert s.kwargs["channels"] == 1
    assert s.kwargs["dtype"] == "int16"
    assert s.started
    assert p.active
    p.stop()
    assert s.closed and not p.active


def test_start_is_idempotent(fake_sd):
    p = intercom.IntercomPlayer()
    p.start()
    p.start()
    assert len(fake_sd) == 1, "a second connection must reuse the same stream"
    p.stop()


def test_feed_queues_pcm_and_flush_drains(fake_sd):
    p = intercom.IntercomPlayer()
    chunk = b"\x01\x00" * 100
    assert p.feed(chunk) is True
    assert p._pcm.qsize() == 1
    assert p.feed(b"") is False, "empty chunks are ignored"
    p.flush()
    assert p._pcm.qsize() == 0


def test_queue_is_capped_to_keep_latency_low(fake_sd):
    p = intercom.IntercomPlayer()
    chunk = b"\x00\x00" * 10
    for _ in range(intercom.MAX_QUEUE_CHUNKS + 5):
        p.feed(chunk)
    assert p._pcm.qsize() == intercom.MAX_QUEUE_CHUNKS
    assert p.stats()["bytes_dropped"] > 0


def test_output_underflow_is_counted_and_reported(fake_sd):
    """A starved audio thread (output underflow) must be visible, not silent."""
    p = intercom.IntercomPlayer()
    p.start()
    fake_status = types.SimpleNamespace(output_underflow=True)
    assert p.stats()["underflows"] == 0
    p._callback(bytearray(intercom.BLOCK * 2), intercom.BLOCK, None, fake_status)
    assert p.stats()["underflows"] == 1
    # A normal callback does not inflate the counter.
    p._callback(bytearray(intercom.BLOCK * 2), intercom.BLOCK, None, None)
    assert p.stats()["underflows"] == 1
    p.stop()


def test_blocksize_is_large_enough_to_survive_cpu_spikes():
    """200 ms blocks halve the callback rate, reducing underflow on a busy CPU."""
    assert intercom.BLOCK >= 3200, "small blocks starve easily under load"


def test_callback_fills_silence_when_no_pcm(fake_sd):
    p = intercom.IntercomPlayer()
    outdata = bytearray(b"\xff" * 100)
    p._callback(outdata, 50, None, None)
    assert bytes(outdata[:100]) == b"\x00" * 100, "dry queue must play silence"
    assert p.stats()["bytes_played"] == 100


def test_callback_consumes_queued_pcm(fake_sd):
    p = intercom.IntercomPlayer()
    p.feed(b"\x01\x00" * 50)
    outdata = bytearray(100)
    p._callback(outdata, 50, None, None)
    assert bytes(outdata[:100]) == b"\x01\x00" * 50


def test_callback_writes_real_numpy_buffer(fake_sd):
    """sounddevice passes a (frames, channels) int16 ndarray, not a bytearray.

    Assigning raw bytes to such an array raises ValueError under NumPy 2.x,
    which silently killed playback ("only a tiny bit of sound, then nothing").
    This verifies PCM actually reaches a real numpy output buffer.
    """
    import numpy as np

    p = intercom.IntercomPlayer()
    samples = [111, -222, 333, -444, 555, -666, 777, -888]
    p.feed(struct.pack("<8h", *samples))
    out = np.zeros((8, intercom.CHANNELS), dtype=np.int16)  # real callback shape
    p._callback(out, 8, None, None)
    # 播放端有温和线性增益，故按增益后的值断言（仍验证 PCM 确实进了 numpy 缓冲）
    expected = [int(s * intercom.PLAY_GAIN) for s in samples]  # numpy astype 是向零截断
    assert out.flatten().tolist() == expected, "PCM must be written as int16 into the audio buffer"


def test_playback_gain_amplifies_linearly_without_distortion(fake_sd):
    """音量在播放端做温和线性放大：静音仍静音，波形按比例放大且限幅不溢出。"""
    import numpy as np

    assert 1.0 < intercom.PLAY_GAIN <= 2.0, "播放增益应温和，避免破音"
    p = intercom.IntercomPlayer()
    # 用很小的电平模拟 UU 虚拟麦克风的低音量
    quiet = 1000
    p.feed(struct.pack("<8h", *([quiet] * 8)))
    out = np.zeros((8, intercom.CHANNELS), dtype=np.int16)
    p._callback(out, 8, None, None)
    assert out[0, 0] == int(quiet * intercom.PLAY_GAIN), "线性增益必须按比例放大"

    # 满幅信号经增益后必须被限幅在 int16 范围内，不能溢出成反向爆音
    p2 = intercom.IntercomPlayer()
    p2.feed(struct.pack("<8h", *([32767] * 8)))
    out2 = np.zeros((8, intercom.CHANNELS), dtype=np.int16)
    p2._callback(out2, 8, None, None)
    assert out2[0, 0] == 32767, "增益后必须硬限幅到 int16 上限"

    # 静音段不能被凭空放大成噪音
    p3 = intercom.IntercomPlayer()
    out3 = np.zeros((8, intercom.CHANNELS), dtype=np.int16)
    p3._callback(out3, 8, None, None)
    assert (out3 == 0).all(), "空队列补的静音不能被增益成噪音"


def test_stats_reports_bytes_received(fake_sd):
    """The browser-to-backend byte count must be exposed for diagnosis."""
    p = intercom.IntercomPlayer()
    assert p.stats()["bytes_received"] == 0
    p.feed(b"\x01\x00" * 50)
    assert p.stats()["bytes_received"] == 100



def test_large_browser_chunk_is_not_truncated(fake_sd):
    """A browser ScriptProcessor chunk (4096 samples = 8192 bytes) is larger
    than one output block. Its tail must be carried to the next callback, not
    dropped — otherwise a spoken sentence plays only its first 0.2 seconds.
    """
    p = intercom.IntercomPlayer()
    need = intercom.BLOCK * intercom.CHANNELS * intercom.SAMPLE_WIDTH
    chunk = bytes((i * 7) % 256 for i in range(8192))  # 256ms of speech
    p.feed(chunk)
    played = bytearray()
    for _ in range(10):
        out = bytearray(need)
        p._callback(out, intercom.BLOCK, None, None)
        played.extend(out)
        if len(played) >= len(chunk):
            break
    assert bytes(played[:len(chunk)]) == chunk, "audio tail was truncated"


def test_flush_clears_pending_tail(fake_sd):
    p = intercom.IntercomPlayer()
    need = intercom.BLOCK * intercom.CHANNELS * intercom.SAMPLE_WIDTH
    p.feed(b"\x05\x00" * 4096)  # 8192 bytes > one block
    out = bytearray(need)
    p._callback(out, intercom.BLOCK, None, None)
    assert p._pending, "a tail should be pending after a partial play"
    p.flush()
    assert p._pending == b"", "a new session must not replay the last session's tail"
    out2 = bytearray(need)
    p._callback(out2, intercom.BLOCK, None, None)
    assert bytes(out2) == b"\x00" * need, "flushed tail must play as silence"


def test_missing_sounddevice_degrades(monkeypatch):
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def blocked(name, *a, **k):
        if name == "sounddevice":
            raise ImportError("no sounddevice")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", blocked)
    p = intercom.IntercomPlayer()
    assert p.available is False
    assert "播放库未安装" in (p.error or "")
    assert p.start() is False
    assert p.feed(b"\x00\x00") is False


def test_open_failure_is_reported_not_raised(monkeypatch):
    fake = types.ModuleType("sounddevice")

    def boom(**kwargs):
        raise OSError("no output device")

    fake.RawOutputStream = boom
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    p = intercom.IntercomPlayer()
    assert p.start() is False
    assert "无法打开扬声器" in (p.error or "")
    assert not p.active
