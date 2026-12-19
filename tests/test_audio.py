"""Microphone on/off: switching audio must never be misreported as unavailable,
and a capture that silently produces no sound must be caught and revived."""
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.monitor import MonitoringService
from app.recorder import (
    AUDIO_BYTES_PER_SEC, AUDIO_FLOW_BYTES, AudioOnlyRecorder, DailyRecorder,
    FfmpegSegment, _audio_capture_cmd,
)


def _bare(tmp_path: Path, device: str = "mic") -> MonitoringService:
    """A service with only the attributes the microphone logic touches."""
    svc = MonitoringService.__new__(MonitoringService)
    svc.s = Settings(data_dir=str(tmp_path), audio_enabled=True, audio_device=device)
    svc._audio_device = ""
    svc._audio_fallback = ""
    svc._audio_lost_seen = False
    svc._running = False
    svc._pipeline_up = False
    svc._switching = False
    svc._audio_only = None
    svc.recorder = None
    return svc


class _Proc:
    """A stand-in for an ffmpeg process."""

    def __init__(self, alive: bool = True, code: int = 0) -> None:
        self._alive = alive
        self.returncode = None if alive else code
        self.killed = False
        self.waits: list = []

    def poll(self):
        return self.returncode if not self._alive else None

    def kill(self) -> None:
        self.killed = True
        self._alive = False
        if self.returncode is None:
            self.returncode = 1

    def wait(self, timeout=None) -> int:
        self.waits.append(timeout)
        if self._alive:
            raise __import__("subprocess").TimeoutExpired("ffmpeg", timeout)
        return self.poll()


# --------------------------------------------------------------------------- #
# device choice: no probe, the real capture decides
# --------------------------------------------------------------------------- #
def test_configured_microphone_is_used_as_is(tmp_path):
    svc = _bare(tmp_path)
    assert svc._resolve_audio_device() == "mic"
    assert svc._audio_fallback == ""


def test_device_name_whitespace_is_trimmed(tmp_path):
    svc = _bare(tmp_path, device="  麦克风 (Realtek) \n")
    assert svc._resolve_audio_device() == "麦克风 (Realtek)"


def test_audio_switched_off_means_silent(tmp_path):
    svc = _bare(tmp_path)
    svc.s.audio_enabled = False
    assert svc._resolve_audio_device() == ""


def test_no_microphone_configured_says_so(tmp_path):
    svc = _bare(tmp_path, device="   ")
    assert svc._resolve_audio_device() == ""
    assert "没有指定麦克风设备" in svc._audio_fallback
    # and it recovers once a device is configured
    svc.s.audio_device = "mic"
    assert svc._resolve_audio_device() == "mic"
    assert svc._audio_fallback == ""


def test_recorder_module_has_no_blocking_microphone_probe():
    import inspect
    import app.recorder as rec
    assert not hasattr(rec, "audio_device_available")
    assert not hasattr(rec, "probe_audio_device")
    assert "subprocess.run(" not in inspect.getsource(rec.FfmpegSegment._launch_audio)


# --------------------------------------------------------------------------- #
# capture state: what actually decides "microphone unavailable"
# --------------------------------------------------------------------------- #
def _segment(tmp_path: Path) -> FfmpegSegment:
    seg = FfmpegSegment(tmp_path / "a.mp4", 64, 48, 8, audio_device="mic")
    seg._audio_started = True
    seg.audio_proc = _Proc()
    return seg


def test_capture_state_follows_the_sound_actually_written(tmp_path):
    seg = FfmpegSegment(tmp_path / "a.mp4", 64, 48, 8, audio_device="mic")
    assert seg.audio_state() == "off"            # not started yet
    seg = _segment(tmp_path)
    assert seg.audio_state() == "starting"       # process alive, nothing written yet
    seg.audio_path.write_bytes(b"\0" * (44 + AUDIO_BYTES_PER_SEC))   # 1s of sound
    assert seg.audio_state() == "flowing"
    assert seg.audio_lost is False
    seg.audio_proc.kill()
    assert seg.audio_state() == "lost"           # ffmpeg exited by itself
    assert seg.audio_lost is True
    seg._closing = True
    assert seg.audio_state() == "off"            # stopped on purpose is not a failure


def test_only_real_sound_from_the_microphone_counts(tmp_path):
    # sound is encoded while it is captured; a stuck capture writes nothing
    seg = _segment(tmp_path)
    seg.audio_path.write_bytes(b"\0" * 500)
    assert seg.audio_state() == "starting"
    with open(seg.audio_path, "ab") as f:
        f.write(b"\0" * AUDIO_FLOW_BYTES)      # frames land on disk
    assert seg.audio_state() == "flowing"


def _stalled(tmp_path: Path, seconds: float = 20.0):
    """A capture launched ``seconds`` ago that has written nothing."""
    seg = _segment(tmp_path)
    now = time.time()
    seg.started_at = now - seconds - 2
    seg._audio_opened_at = now - seconds
    return seg


def test_silent_capture_is_restarted_and_its_sound_stays_in_sync(tmp_path):
    # the replacement capture starts late in the segment: the muxer shifts the
    # track by the whole time since the segment began, instead of padding
    seg = _stalled(tmp_path)
    old = seg.audio_proc
    launched = []

    def launch(offset: float = 0.0) -> None:
        launched.append(offset)
        seg._audio_offset = offset          # the real launch records the same thing
        seg.audio_proc = _Proc()

    seg._launch_audio = launch
    assert seg.check_audio() is True
    assert old.killed and old.waits == [3]
    assert len(launched) == 1 and abs(launched[0] - 22) < 2   # whole gap since segment start
    assert abs(seg._audio_offset - 22) < 2 and seg._audio_restarts == 1
    assert seg.audio_lost is False


def test_restart_is_not_too_eager(tmp_path):
    young = _stalled(tmp_path, seconds=FfmpegSegment.AUDIO_START_GRACE - 3)
    young._launch_audio = lambda silence=0.0: (_ for _ in ()).throw(AssertionError("too soon"))
    assert young.check_audio() is False
    assert not young.audio_proc.killed
    # a healthy capture, or one that died, is never "restarted"
    healthy = _stalled(tmp_path)
    healthy.audio_path.write_bytes(b"\0" * (44 + AUDIO_BYTES_PER_SEC))
    healthy._launch_audio = young._launch_audio
    assert healthy.check_audio() is False
    dead = _stalled(tmp_path)
    dead.audio_proc.kill()
    assert dead.check_audio() is False


def test_capture_gives_up_after_the_restart_limit(tmp_path):
    seg = _stalled(tmp_path, seconds=200)
    seg._audio_restarts = FfmpegSegment.AUDIO_RESTART_LIMIT
    seg._launch_audio = lambda silence=0.0: (_ for _ in ()).throw(AssertionError("no restart"))
    assert seg.check_audio() is False
    assert seg.audio_proc is None and seg.audio_proc is None
    assert seg.audio_lost is True
    assert "没有采集到任何声音" in seg.audio_error


def test_audio_error_is_readable(tmp_path):
    seg = FfmpegSegment(tmp_path / "a.mp4", 64, 48, 8, audio_device="mic")
    assert seg.audio_error == ""
    seg._audio_stderr.extend([
        "[dshow @ 0000025404014ac0] Could not find audio only device with name [x]",
        "audio=x: I/O error",
    ])
    # first line only, ffmpeg's "[component @ address]" prefix removed, bounded
    assert seg.audio_error == "Could not find audio only device with name [x]"
    seg._audio_stderr.clear()
    seg._audio_stderr.append("y" * 400)
    assert len(seg.audio_error) == 100


def test_stuck_capture_is_not_waited_for_when_stopping(tmp_path):
    stuck = _segment(tmp_path)
    stuck._closing = True
    proc = stuck.audio_proc
    stuck._stop_audio()
    assert stuck.audio_proc is None and proc.killed
    assert proc.waits[0] == 2               # no sound: short wait, then kill
    healthy = _segment(tmp_path)
    healthy.audio_path.write_bytes(b"\0" * (44 + AUDIO_BYTES_PER_SEC))
    healthy._closing = True
    proc = healthy.audio_proc
    healthy._stop_audio()
    assert proc.waits[0] == 8                # sound captured: give it time to finish


def test_recorder_reports_the_live_segment_and_the_gaps_between(tmp_path):
    recd = DailyRecorder(tmp_path, 64, 48, 8, audio_device="mic")
    assert recd.audio_state() == "off" and recd.audio_lost() == (False, "")   # not started
    recd._thread = SimpleNamespace(is_alive=lambda: True)
    assert recd.audio_state() == "starting"      # waiting for the first frame
    dead = _segment(tmp_path)
    dead.audio_proc.kill()
    dead._audio_stderr.append("Could not open audio device")
    recd._seg = dead
    assert recd.audio_state() == "lost"
    assert recd.audio_lost() == (True, "Could not open audio device")
    recd._seg = None
    assert recd.audio_state() == "lost"          # segment rotating: failure is not hidden
    assert recd.audio_lost() == (False, "")      # ...but not a "dead" report either
    live = _segment(tmp_path)
    live.audio_path.write_bytes(b"\0" * (44 + AUDIO_BYTES_PER_SEC))
    recd._seg = live
    assert recd.audio_state() == "flowing"
    recd._seg = None
    assert recd.audio_state() == "starting"      # a new segment is coming: mic starting
    recd._thread = None
    assert recd.audio_state() == "off"


def test_audio_only_recorder_state(tmp_path):
    only = AudioOnlyRecorder(tmp_path, "mic")
    assert only.audio_state() == "off" and only.lost is False   # never started
    only._started = True
    assert only.audio_state() == "lost" and only.lost is True   # ffmpeg could not launch
    only._proc = _Proc()
    only.audio_path = tmp_path / "a.aac"
    assert only.audio_state() == "starting"
    only.audio_path.write_bytes(b"\0" * AUDIO_FLOW_BYTES)
    assert only.audio_state() == "starting"                     # not enough to prove anything
    with open(only.audio_path, "ab") as f:
        f.write(b"\0")
    assert only.audio_state() == "flowing" and only.active is True
    only._stop.set()
    assert only.audio_state() == "off" and only.lost is False   # stopped on purpose


def test_audio_only_watch_restarts_a_silent_capture(tmp_path):
    only = AudioOnlyRecorder(tmp_path, "mic")
    only._started = True
    only.audio_path = tmp_path / "a.aac"
    old = _Proc()
    only._proc = old
    only._opened_at = time.time() - 30          # 30s and nothing written
    launched = []

    def launch() -> None:
        launched.append(1)
        only._opened_at = time.time()
        only._proc = _Proc(alive=False, code=0)   # next tick: it finished normally

    only._launch = launch
    only._watch()
    assert old.killed and launched == [1]
    assert only.error == ""                      # a clean restart is not an error


def test_audio_only_watch_gives_up_after_the_restart_limit(tmp_path):
    only = AudioOnlyRecorder(tmp_path, "mic")
    only._started = True
    only.audio_path = tmp_path / "a.aac"
    only._proc = _Proc()
    only._opened_at = time.time() - 30
    calls = []

    def launch() -> None:
        calls.append(1)
        only._proc = _Proc()

    only._launch = launch
    only._watch()
    assert len(calls) == AudioOnlyRecorder.AUDIO_RESTART_LIMIT
    assert only._proc is None and only.lost is True
    assert "采集不到声音" in only.error


def test_microphone_is_encoded_while_captured():
    cmd = _audio_capture_cmd("mic", "64k", Path("x.aac"))
    text = " ".join(cmd)
    assert "-c:a aac" in text and "adts" in text      # no WAV to encode afterwards
    assert "-flush_packets 1" in text                # the watchdog must see frames land
    assert "subprocess" not in text


# --------------------------------------------------------------------------- #
# muxing: sound shorter than the video must not cut the video
# --------------------------------------------------------------------------- #
_FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not _FFMPEG, reason="ffmpeg not installed")


def _duration(path: Path) -> float:
    err = subprocess.run([_FFMPEG, "-hide_banner", "-i", str(path)],
                         capture_output=True).stderr.decode("utf-8", "replace")
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _make(args: list[str], out: Path) -> Path:
    subprocess.run([_FFMPEG, "-hide_banner", "-loglevel", "error", *args, "-y", str(out)],
                   check=True, capture_output=True)
    return out


def _mux(tmp_path: Path, wav: Path) -> Path:
    video = _make(["-f", "lavfi", "-i", "testsrc=duration=10:size=64x48:rate=8",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / "v.mp4")
    out = tmp_path / "out.mp4"
    seg = FfmpegSegment(out, 64, 48, 8, audio_device="mic")
    seg.video_path, seg.audio_path = video, wav
    seg._mux_audio()
    return out


@needs_ffmpeg
def test_short_sound_does_not_cut_the_video(tmp_path):
    # a slow microphone: only 4s of sound for 10s of video
    wav = _make(["-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                 "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le"], tmp_path / "a.wav")
    out = _mux(tmp_path, wav)
    assert out.exists()
    assert _duration(out) > 9.5                       # the whole recording is kept
    assert not wav.exists()                           # temporary WAV cleaned up


@needs_ffmpeg
def test_sound_after_a_silence_padded_restart_stays_in_the_file(tmp_path):
    # watchdog restart after 6s: 6s of silence, then 3s of real sound
    wav = _make(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:duration=6",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                 "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]", "-map", "[a]",
                 "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le"], tmp_path / "a.wav")
    out = _mux(tmp_path, wav)
    assert _duration(out) > 9.5


@needs_ffmpeg
def test_too_little_sound_keeps_the_plain_video(tmp_path):
    # 0.2s of sound is not worth a track: the video-only file is kept as is
    wav = _make(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.2",
                 "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le"], tmp_path / "a.wav")
    out = _mux(tmp_path, wav)
    assert out.exists() and _duration(out) > 9.5
    assert not wav.exists()


# --------------------------------------------------------------------------- #
# monitor
# --------------------------------------------------------------------------- #
def test_monitor_reads_the_live_capture_state(tmp_path):
    svc = _bare(tmp_path)
    assert svc._audio_state() == ("off", "")
    svc.recorder = SimpleNamespace(
        audio_state=lambda: "lost", audio_lost=lambda: (True, "device busy"))
    assert svc._audio_state() == ("lost", "device busy")
    svc.recorder = SimpleNamespace(audio_state=lambda: "starting", audio_lost=lambda: (False, ""))
    assert svc._audio_state() == ("starting", "")
    svc.recorder = None
    svc._audio_only = SimpleNamespace(audio_state=lambda: "flowing", error="old error")
    assert svc._audio_state() == ("flowing", "")
    svc._audio_only = SimpleNamespace(audio_state=lambda: "lost", error="录音进程已退出（代码 1）")
    assert svc._audio_state() == ("lost", "录音进程已退出（代码 1）")


def test_audio_is_only_expected_on_a_settled_pipeline(tmp_path):
    svc = _bare(tmp_path)
    svc._audio_device = "mic"
    assert svc._audio_expected() is False              # not running
    svc._running = True
    assert svc._audio_expected() is False              # pipeline still starting
    svc._pipeline_up = True
    assert svc._audio_expected() is True
    svc.s.audio_enabled = False
    assert svc._audio_expected() is False             # user turned audio off
