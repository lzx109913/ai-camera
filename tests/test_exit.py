"""Shutting down cleanly, and the paths that used to leave files half-finished:

* the exit button must wait for every recording before the program ends;
* a switch request landing as the worker finishes must not be lost;
* event clips must be completed before the process goes away;
* a sound track or a video is never deleted when its mux fails;
* a day recorded with the sound switched on and off must not lose its audio.
"""
import re
import shutil
import subprocess
import threading
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.monitor as monitor_module
import app.recorder as recorder_module
from app.config import Settings
from app.monitor import MonitoringService, Retention
from app.recorder import (
    FfmpegSegment, DailyRecorder, _audio_target, _day_path, _has_audio,
    _mix_into, _next_segment_index, merge_day_segments, recover_unfinished,
)
from app.storage import EventStore

FF = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FF, reason="ffmpeg not installed")


@pytest.fixture(autouse=True)
def _no_real_config_writes(monkeypatch):
    """These tests must never touch the real config.json."""
    monkeypatch.setattr(monitor_module, "save", lambda s: None)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _stub_status(svc) -> None:
    svc.status = lambda: {
        "running": svc._running, "exiting": svc._exiting,
        "exit_stage": svc._exit_stage, "exit_done": svc._exit_done,
        "camera_enabled": svc.s.camera_enabled, "audio_enabled": svc.s.audio_enabled,
    }


def _service(tmp_path: Path, **kw) -> MonitoringService:
    """A service with only the attributes the shutdown logic touches."""
    svc = MonitoringService.__new__(MonitoringService)
    svc.s = Settings(data_dir=str(tmp_path), audio_enabled=False, audio_device="", **kw)
    (tmp_path / "recordings").mkdir(parents=True, exist_ok=True)
    (tmp_path / "events").mkdir(parents=True, exist_ok=True)
    svc.store = EventStore(tmp_path / "events.db")
    svc._lock = threading.RLock()
    svc._pipeline_lock = threading.RLock()
    svc._switch_lock = threading.Lock()
    svc._switch_thread = None
    svc._switch_again = False
    svc._switching = False
    svc._switch_started = 0.0
    svc._switch_stage = ""
    svc._switch_timeout = False
    svc._applied_camera = True
    svc._pipeline_up = False
    svc._pipeline_up_at = 0.0
    svc.started_at = 0.0
    svc._running = False
    svc._stop = threading.Event()
    svc._exiting = False
    svc._exit_stage = ""
    svc._exit_done = False
    svc.exit_hook = None
    svc.recorder = None
    svc._audio_only = None
    svc._audio_device = ""
    svc._audio_bitrate = "64k"
    svc._audio_fallback = ""
    svc._audio_lost_seen = False
    svc._face_reduced = False
    svc._clip = None
    svc._clips = set()
    svc._clip_timers = set()
    svc._active_event = None
    svc._event_started = 0.0
    svc._event_last_seen = 0.0
    svc._event_max_persons = 0
    svc._event_max_faces = 0
    svc._event_best_score = 0.0
    svc._detect_thread = None
    svc.retention = SimpleNamespace(start=lambda: None, stop=lambda: None)
    svc.camera = SimpleNamespace(status="off", index=0, actual_width=0, actual_height=0,
                                 fps=0.0, frames_total=0, last_error="",
                                 unsubscribe=lambda cb: None, stop=lambda: None)
    svc.preview = SimpleNamespace(stop=lambda: None, last_encode_ms=0.0)
    _stub_status(svc)
    return svc


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


# --------------------------------------------------------------------------- #
# exit button
# --------------------------------------------------------------------------- #
def test_exit_finalises_everything_before_the_program_ends(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    calls, merged = [], []
    hooks = []
    svc.exit_hook = lambda: hooks.append(svc._exit_done)

    def stop_components():
        calls.append("stop")
        time.sleep(0.05)               # closing the last file takes a moment
        svc._pipeline_up = False
        return ["recorder"]

    svc._stop_components = stop_components
    svc._wait_finalised = lambda draining, timeout: calls.append(("wait", tuple(draining)))
    monkeypatch.setattr(monitor_module, "merge_day_segments",
                        lambda root, skip=None: merged.append(root.name))
    svc._pipeline_up = True
    svc._running = True

    assert svc.request_exit()["exiting"] is True
    assert svc._running is False            # nothing new may start
    assert hooks == []                      # the program is still running
    svc.request_exit()                       # a second click changes nothing
    assert _wait_until(lambda: hooks)
    assert calls == ["stop", ("wait", ("recorder",))]
    assert merged == ["recordings"]        # merged before the program ended
    assert hooks == [True]                  # and only then: over
    assert svc.status()["exit_done"] is True and svc.status()["exit_stage"] == "完成"

    # while the program is closing the switches are inert
    assert svc.start()["running"] is False
    assert svc.set_toggles(audio_enabled=True)["audio_enabled"] is False
    assert svc.stop()["running"] is False
    assert svc._switch_thread is None
    svc.store.close()


def test_exit_hook_is_called_even_when_finalising_fails(tmp_path):
    svc = _service(tmp_path)
    hooks = []
    svc.exit_hook = lambda: hooks.append(svc._exit_done)
    svc._pipeline_up = True

    def boom():
        raise RuntimeError("device gone")

    svc._stop_components = boom
    svc.request_exit()
    assert _wait_until(lambda: hooks)      # never a program that will not close
    assert hooks == [True]
    svc.store.close()


def test_exit_without_a_hook_still_reports_done(tmp_path):
    svc = _service(tmp_path)
    svc.request_exit()
    assert _wait_until(lambda: svc._exit_done)
    svc.store.close()


def test_stopping_at_shutdown_waits_for_the_sound_track(tmp_path):
    svc = _service(tmp_path)
    waited = []
    recorder = SimpleNamespace(wait=lambda t: waited.append(t))
    done = SimpleNamespace(stop=lambda: None)          # already synchronous
    svc._pipeline_up = True
    svc._stop_components = lambda: [done, recorder]
    svc._stop_later()
    assert waited and 0 < waited[0] <= svc.FINALISE_WAIT
    svc.store.close()


def test_status_reports_the_exit_progress(tmp_path):
    svc = _service(tmp_path)
    assert svc.status()["exiting"] is False
    svc._exit_stage = "合并当天录像分段"
    assert svc.status()["exit_stage"] == "合并当天录像分段"
    svc.store.close()


# --------------------------------------------------------------------------- #
# switch worker: a request arriving as it finishes is never lost
# --------------------------------------------------------------------------- #
def test_rapid_switches_converge_on_the_final_state(tmp_path):
    svc = _service(tmp_path)
    svc._running = True
    svc._pipeline_up = True

    def reconcile():
        time.sleep(0.01)                 # the pipeline follows the switch, slowly
        svc._pipeline_up = svc._running

    svc._reconcile = reconcile
    for _ in range(30):
        svc.start()
        svc.stop()
    assert _wait_until(lambda: svc._switch_thread is None, timeout=20)
    time.sleep(0.2)                      # give a lost request time to show
    assert svc._running is False
    assert svc._pipeline_up is False        # the camera is really off
    assert svc._switch_again is False       # nothing left queued and unheard
    assert svc._switching is False
    svc.store.close()


def test_a_stop_requested_while_the_worker_is_busy_is_honoured(tmp_path):
    svc = _service(tmp_path)
    svc._running = True
    svc._pipeline_up = True
    hits = []

    def reconcile():
        hits.append(1)
        svc._pipeline_up = svc._running
        if len(hits) == 1:
            threading.Timer(0.0, svc.stop).start()   # lands while the worker is busy

    svc._reconcile = reconcile
    svc._schedule_switch()
    assert _wait_until(lambda: svc._switch_thread is None, timeout=20)
    time.sleep(0.2)
    assert svc._pipeline_up is False and svc._running is False
    svc.store.close()


# --------------------------------------------------------------------------- #
# event clips are completed when the pipeline stops
# --------------------------------------------------------------------------- #
class _FakeClip:
    def __init__(self) -> None:
        self.stopped = 0
        self.waits: list = []

    def stop(self) -> None:
        self.stopped += 1

    def wait(self, timeout: float) -> None:
        self.waits.append(timeout)


def test_stopping_the_pipeline_waits_for_the_running_clip(tmp_path):
    svc = _service(tmp_path)
    clip = _FakeClip()
    svc._clips.add(clip)
    svc._clip = clip
    timer = threading.Timer(30, clip.stop)      # the usual 1.5s tail, still pending
    timer.daemon = True
    svc._clip_timers.add(timer)
    timer.start()
    svc._pipeline_up = True
    svc._stop_components()
    assert clip.stopped >= 1 and clip.waits      # ended now, waited for – not 1.5s later
    assert timer.finished.is_set() and not svc._clip_timers
    svc.store.close()


def test_no_event_starts_while_the_pipeline_is_stopping(tmp_path):
    svc = _service(tmp_path)
    svc._stop.set()
    svc._tick_event([SimpleNamespace(score=0.9)], [], None)
    assert svc._active_event is None
    svc.store.close()


def test_delete_all_events_finishes_the_clip_before_deleting(tmp_path):
    svc = _service(tmp_path)
    clip = _FakeClip()
    svc._clips.add(clip)
    svc._active_event = svc.store.add(datetime.now(), 1, 0, 0.9, "events/x.jpg", "")
    svc.delete_all_events()
    assert clip.stopped == 1 and clip.waits      # its file is written, then removed
    assert svc.store.counts() == 0
    svc.store.close()


def test_a_failing_detection_does_not_kill_the_detector(tmp_path):
    svc = _service(tmp_path)
    svc._stop.clear()
    seq = [0]

    def frame():
        seq[0] += 1
        return object(), time.time(), seq[0]

    svc.camera.get_frame = frame
    svc.detector = SimpleNamespace(
        detect=lambda f: (_ for _ in ()).throw(RuntimeError("model blew up")),
        latency_ms=0)
    svc.faces = SimpleNamespace(available=True)
    svc.snapshot = monitor_module.Snapshot()
    thread = threading.Thread(target=svc._detect_loop, daemon=True)
    thread.start()
    time.sleep(0.6)
    assert thread.is_alive()                      # the loop went on instead of dying
    assert svc._stop.is_set() is False
    svc._stop.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    svc.store.close()


def test_a_failing_clip_does_not_lose_the_event(tmp_path):
    svc = _service(tmp_path)
    svc._stop.clear()
    frame = __import__("numpy").zeros((48, 64, 3), dtype="uint8")
    svc.s.event_clip_seconds = 10

    def boom(*a, **k):
        raise RuntimeError("ffmpeg missing")

    monkey = pytest.MonkeyPatch()
    monkey.setattr(monitor_module, "ClipRecorder", boom)
    try:
        svc._start_event([SimpleNamespace(score=0.9, x1=1, y1=1, x2=9, y2=9)], [], frame, time.time())
    finally:
        monkey.undo()
    assert svc._active_event is not None        # the event is recorded, clip or not
    svc.store.close()


# --------------------------------------------------------------------------- #
# recorder: nothing on disk is ever lost by a failed finalisation
# --------------------------------------------------------------------------- #
def test_a_new_segment_never_overwrites_one_kept_for_recovery(tmp_path):
    day = date(2026, 1, 2)
    # a pair left by an interrupted mux (sound switched on) occupies its slot
    (tmp_path / "2026-01-02.mp4").write_bytes(b"x" * 4096)
    (tmp_path / "2026-01-02_part2.video.mp4").write_bytes(b"x")
    (tmp_path / "2026-01-02_part2.audio.aac").write_bytes(b"x")
    assert _next_segment_index(tmp_path, day) == 3
    (tmp_path / "2026-01-02_part2.audio.aac").unlink()
    assert _next_segment_index(tmp_path, day) == 3     # the video alone holds the slot
    # numbers only go up: a gap left by a merge is not refilled
    (tmp_path / "2026-01-02_part2.video.mp4").unlink()
    (tmp_path / "2026-01-02_part3.mp4").write_bytes(b"x")
    assert _next_segment_index(tmp_path, day) == 4
    # repairing that very pair leaves it out of the count
    video = tmp_path / "2026-01-02_part4.video.mp4"
    video.write_bytes(b"x")
    assert _next_segment_index(tmp_path, day, {video}) == 4


def test_audio_only_segments_never_overwrite_their_own_leftovers(tmp_path):
    day = date(2026, 1, 2)
    (tmp_path / "2026-01-02_audio.mp4").write_bytes(b"x" * 4096)
    (tmp_path / "2026-01-02_audio_part2.aac").write_bytes(b"x")
    assert _audio_target(tmp_path, day).name == "2026-01-02_audio_part3.mp4"
    # repairing the leftover itself must not step on it
    left = tmp_path / "2026-01-02_audio_part2.aac"
    assert _audio_target(tmp_path, day, {left}).name == "2026-01-02_audio_part2.mp4"


def test_size_rotation_watches_the_file_actually_written(tmp_path, monkeypatch):
    """With sound on the big file is ``.video.mp4``; the final name only
    appears when the segment is closed, so the old size check never fired."""
    today = date.today().isoformat()

    class FakeSeg:
        def __init__(self, path, *a, **k):
            self.path = path
            self.video_path = path.with_name(path.stem + ".video.mp4")

        def start(self):
            self.video_path.write_bytes(b"x")

        def close(self):
            self.video_path.unlink(missing_ok=True)

        def alive(self):
            return True

    monkeypatch.setattr(recorder_module, "FfmpegSegment", FakeSeg)
    root = tmp_path / "rec"
    root.mkdir()
    (root / f"{today}.mp4").write_bytes(b"x" * 4096)
    daily = recorder_module.DailyRecorder(root, 64, 48, 8, max_file_mb=0.001, audio_device="mic")
    daily._ensure_segment(None)
    assert daily._seg.path.name == f"{today}_part2.mp4"
    (daily._seg.video_path).write_bytes(b"x" * 4096)       # past the limit
    daily._ensure_segment(None)
    assert daily._seg.path.name == f"{today}_part3.mp4"   # rotated
    daily._close_segment()


@needs_ffmpeg
def test_copy_mux_keeps_the_video_length_and_the_sound_position(tmp_path):
    video = _make(["-f", "lavfi", "-i", "testsrc=duration=10:size=64x48:rate=8",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / "v.mp4")
    audio = _make(["-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                   "-ac", "2", "-c:a", "aac", "-b:a", "64k", "-f", "adts"], tmp_path / "a.aac")
    out = tmp_path / "out.mp4"
    assert _mix_into(video, audio, out, offset=4.0, seconds=10.0)
    assert not (tmp_path / "out.mux.mp4").exists()
    assert _duration(out) == pytest.approx(10.0, abs=0.15)       # the picture, whole
    assert _first_audio_dts(out) == pytest.approx(4.0, abs=0.05)   # sound starts where it was
    assert _has_audio(out) is True


@needs_ffmpeg
def test_copy_mux_trims_sound_that_outlives_the_video(tmp_path):
    video = _make(["-f", "lavfi", "-i", "testsrc=duration=5:size=64x48:rate=8",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / "v.mp4")
    audio = _make(["-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                   "-ac", "2", "-c:a", "aac", "-b:a", "64k", "-f", "adts"], tmp_path / "a.aac")
    out = tmp_path / "out.mp4"
    assert _mix_into(video, audio, out, seconds=5.0)
    assert _duration(out) == pytest.approx(5.0, abs=0.15)


@needs_ffmpeg
def test_legacy_wav_is_still_folded_in(tmp_path):
    """A WAV from an earlier version is slow to encode but nothing is lost."""
    video = _make(["-f", "lavfi", "-i", "testsrc=duration=6:size=64x48:rate=8",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / "v.mp4")
    wav = _make(["-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                 "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le"], tmp_path / "a.wav")
    out = tmp_path / "out.mp4"
    assert _mix_into(video, wav, out)
    assert _duration(out) == pytest.approx(6.0, abs=0.3)   # apad: the video is not cut
    assert _has_audio(out) is True


def _fail_ffmpeg(monkeypatch):
    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("ffmpeg", 600)

    monkeypatch.setattr(subprocess, "run", timeout)


def test_failed_mux_keeps_both_the_video_and_the_sound(tmp_path, monkeypatch):
    """The old code renamed the video to its final name and deleted the WAV
    when the mix timed out: an hour of sound, gone without a trace."""
    video = tmp_path / "2026-01-02_part2.video.mp4"
    video.write_bytes(b"v" * 5000)
    sound = tmp_path / "2026-01-02_part2.audio.aac"
    sound.write_bytes(b"a" * 5000)
    seg = FfmpegSegment(tmp_path / "2026-01-02_part2.mp4", 64, 48, 8, audio_device="mic")
    seg.video_path, seg.audio_path = video, sound
    seg._audio_started = True
    _fail_ffmpeg(monkeypatch)
    seg._mux_audio()
    assert video.exists() and sound.exists()       # kept for recover_unfinished()
    assert not (tmp_path / "2026-01-02_part2.mp4").exists()   # no half-finished final file
    # the next start cannot combine them either: still nothing is thrown away
    recover_unfinished(tmp_path)
    assert video.exists() and sound.exists()


@needs_ffmpeg
def test_repair_drops_a_sound_track_only_when_it_is_empty(tmp_path):
    video = tmp_path / "2026-01-02.video.mp4"
    _make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=8",
           "-pix_fmt", "yuv420p", "-c:v", "libx264"], video)
    sound = tmp_path / "2026-01-02.audio.aac"
    sound.write_bytes(b"a" * 10)                   # a few bytes: nothing was captured
    recover_unfinished(tmp_path)
    assert not video.exists() and not sound.exists()   # published as video-only
    assert (tmp_path / "2026-01-02.mp4").exists()
    assert _has_audio(tmp_path / "2026-01-02.mp4") is False


def test_recover_removes_only_truly_orphaned_sound(tmp_path, monkeypatch):
    orphan = tmp_path / "2026-01-02.audio.aac"
    orphan.write_bytes(b"a" * 5000)
    kept_video = tmp_path / "2026-01-02_part2.video.mp4"
    kept_video.write_bytes(b"v")
    kept_sound = tmp_path / "2026-01-02_part2.audio.aac"
    kept_sound.write_bytes(b"a" * 5000)
    monkeypatch.setattr(recorder_module, "_mix_into", lambda *a, **k: False)
    recover_unfinished(tmp_path)
    assert not orphan.exists()                     # no video anywhere: deleted
    assert kept_video.exists() and kept_sound.exists()   # its video is kept, so is its sound


def test_first_audio_frame_sets_the_sync_offset(tmp_path):
    """The delay from Popen to the first AAC frame is the amount to shift the
    sound by when it is folded into the picture (dshow starts late)."""
    seg = FfmpegSegment(tmp_path / "v.mp4", 64, 48, 8, audio_device="mic")
    seg.audio_path.write_bytes(b"")
    proc = object()
    seg.audio_proc = proc
    opened = time.time() - 1.2
    threading.Timer(0.15, lambda: seg.audio_path.write_bytes(b"x" * 120)).start()
    seg._track_audio_start(proc, opened)
    assert seg._audio_warmup == pytest.approx(1.35, abs=0.25)
    assert seg._audio_offset == pytest.approx(seg._audio_warmup)


def test_recovery_keeps_the_measured_audio_offset(tmp_path, monkeypatch):
    video = tmp_path / "2026-01-02.video.mp4"
    sound = tmp_path / "2026-01-02.audio.aac"
    video.write_bytes(b"v")
    sound.write_bytes(b"a" * 5000)
    offset_file = recorder_module._offset_path(sound)
    offset_file.write_text("2.500")
    seen = {}

    def fake_mix(v, a, out, **kwargs):
        seen.update(kwargs)
        return True

    monkeypatch.setattr(recorder_module, "_mix_into", fake_mix)
    recover_unfinished(tmp_path)
    assert seen["offset"] == 2.5
    assert not offset_file.exists()


@needs_ffmpeg
def test_merge_skips_temporary_files_and_days_with_the_sound_switched(tmp_path):
    day = "2026-01-02"
    plain = _make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=8",
                   "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / f"{day}.mp4")
    with_sound = _make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=8",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                        "-map", "0:v", "-map", "1:a", "-pix_fmt", "yuv420p",
                        "-c:v", "libx264", "-c:a", "aac", "-b:a", "64k", "-shortest"],
                       tmp_path / f"{day}_part2.mp4")
    temp = tmp_path / f"{day}_part3.video.mp4"    # a segment still being finalised
    temp.write_bytes(b"x")
    merge_day_segments(tmp_path)
    # the sound was switched on between the two: left separate rather than merged silent
    assert plain.exists() and with_sound.exists()
    assert _has_audio(with_sound) is True
    assert temp.exists()


@needs_ffmpeg
def test_merge_still_combines_matching_segments(tmp_path):
    day = "2026-01-02"
    _make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=8",
           "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / f"{day}.mp4")
    _make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=8",
           "-pix_fmt", "yuv420p", "-c:v", "libx264"], tmp_path / f"{day}_part2.mp4")
    merge_day_segments(tmp_path)
    assert not (tmp_path / f"{day}_part2.mp4").exists()
    assert _duration(tmp_path / f"{day}.mp4") == pytest.approx(2.0, abs=0.2)


def test_a_failed_merge_leaves_the_segments_and_goes_on(tmp_path, monkeypatch):
    """One locked file must not abort the other days (and never raise)."""
    calls = []
    monkeypatch.setattr(recorder_module, "_mixed_sound", lambda inputs: False)

    def concat(inputs, out):
        calls.append(out.name)
        return False

    monkeypatch.setattr(recorder_module, "_concat", concat)
    for day in ("2026-01-01", "2026-01-02"):
        (tmp_path / f"{day}.mp4").write_bytes(b"x" * 4096)
        (tmp_path / f"{day}_part2.mp4").write_bytes(b"x" * 4096)
    merge_day_segments(tmp_path)
    assert sorted(calls) == ["2026-01-01.mp4", "2026-01-02.mp4"]   # both attempted
    assert (tmp_path / "2026-01-02_part2.mp4").exists()            # and nothing was lost


# --------------------------------------------------------------------------- #
# retention
# --------------------------------------------------------------------------- #
def test_retention_never_deletes_the_file_being_recorded(tmp_path):
    """Windows refuses to unlink an open file anyway; Linux does not, and
    there the capture in progress would simply vanish."""
    settings = Settings(data_dir=str(tmp_path), cleanup_mode="overwrite", min_free_gb=5)
    for sub in ("recordings", "events"):
        (tmp_path / sub).mkdir()
    today = date.today()
    live = tmp_path / "recordings" / f"{today.isoformat()}_part2.video.mp4"
    live.write_bytes(b"x" * 100)
    live_audio = tmp_path / "recordings" / f"{today.isoformat()}_part2.audio.aac"
    live_audio.write_bytes(b"x" * 100)
    old = tmp_path / "recordings" / "2026-01-01.mp4"
    old.write_bytes(b"x" * 100)
    store = EventStore(tmp_path / "events.db")
    busy = [live, live_audio]
    retention = Retention(settings, store, free_bytes=lambda: 0, protected=lambda: busy)
    retention.cleanup()                      # disk "full": everything is a candidate
    assert live.exists() and live_audio.exists()
    assert not old.exists()                  # the finished file goes instead
    store.close()


def test_daily_recorder_wait_reports_when_the_writer_is_done(tmp_path):
    daily = DailyRecorder(tmp_path, 64, 48, 8)
    assert daily.wait(1.0) is True           # never started: nothing to wait for
    daily.start()
    daily.stop()
    assert daily.wait(5.0) is True
    assert daily.audio_state() == "off"      # stopped on purpose is not a failure


# --------------------------------------------------------------------------- #
# media helpers
# --------------------------------------------------------------------------- #
def _make(args: list[str], out: Path) -> Path:
    subprocess.run([FF, "-hide_banner", "-loglevel", "error", *args, "-y", str(out)],
                   check=True, capture_output=True)
    return out


def _duration(path: Path) -> float:
    err = subprocess.run([FF, "-hide_banner", "-i", str(path)],
                         capture_output=True).stderr.decode("utf-8", "replace")
    h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _first_audio_dts(path: Path) -> float:
    out = subprocess.run([FF, "-hide_banner", "-i", str(path), "-map", "0:a", "-c", "copy",
                          "-f", "framecrc", "-"], capture_output=True).stdout.decode()
    line = [ln for ln in out.splitlines() if ln and not ln.startswith("#")][0]
    return int(line.split(",")[1].strip()) / 44100


def test_face_warning_is_a_rising_edge_with_a_cooldown(tmp_path):
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    try:
        svc.s.face_warning_enabled = True
        t = 1000.0
        svc._maybe_face_warning([object()], t)
        assert svc._face_warning_seq == 1
        svc._maybe_face_warning([object()], t + 1)
        assert svc._face_warning_seq == 1          # same face, still in frame
        svc._maybe_face_warning([], t + 2)
        svc._maybe_face_warning([object()], t + 3)
        assert svc._face_warning_seq == 1          # came back too soon
        svc._maybe_face_warning([], t + 10)
        svc._maybe_face_warning([object()], t + 10 + svc.FACE_WARNING_COOLDOWN)
        assert svc._face_warning_seq == 2
        svc.s.face_warning_enabled = False
        svc._maybe_face_warning([object()], t + 200)
        assert svc._face_warning_seq == 2          # disabled: never queues
    finally:
        svc.close()


def test_face_warning_toggle_defaults_off_and_is_saved(tmp_path, monkeypatch):
    saved = []
    monkeypatch.setattr(monitor_module, "save", lambda s: saved.append(s.face_warning_enabled))
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    try:
        assert svc.status()["face_warning_enabled"] is False
        assert svc.status()["face_warning_seq"] == 0
        assert svc.set_toggles(face_warning_enabled=True)["face_warning_enabled"] is True
        assert saved[-1] is True
        assert svc.set_toggles(face_warning_enabled=False)["face_warning_enabled"] is False
        assert saved[-1] is False
    finally:
        svc.close()


def test_face_warning_plays_the_saved_wav_once_per_trigger(tmp_path, monkeypatch):
    played = []
    monkeypatch.setattr(monitor_module, "play_face_warning", lambda: played.append(1))
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    try:
        svc.s.face_warning_enabled = True
        t = 1000.0
        svc._maybe_face_warning([object()], t)
        svc._maybe_face_warning([object()], t + 1)
        assert len(played) == 1                    # no repeat while the face stays
        svc._maybe_face_warning([], t + 2)
        svc._maybe_face_warning([object()], t + 3)
        assert len(played) == 1                    # cooldown
        svc._maybe_face_warning([], t + 20)
        svc._maybe_face_warning([object()], t + 20 + svc.FACE_WARNING_COOLDOWN)
        assert len(played) == 2
        svc.s.face_warning_enabled = False
        svc._maybe_face_warning([object()], t + 200)
        assert len(played) == 2                    # disabled: silent
    finally:
        svc.close()


def test_warning_audio_file_exists_and_plays(monkeypatch):
    import sys
    import app.voice as voice_module
    assert voice_module.WAV.exists()
    assert voice_module.WAV.stat().st_size > 100_000
    calls = []
    fake = type(sys)("winsound")
    fake.SND_FILENAME, fake.SND_ASYNC = 2, 8
    fake.PlaySound = lambda path, flags: calls.append((path, flags))
    monkeypatch.setitem(sys.modules, "winsound", fake)
    assert voice_module.play_face_warning() is True
    assert calls and calls[0][0] == str(voice_module.WAV)


def test_master_switch_off_keeps_today_segments_separate(tmp_path, monkeypatch):
    """Turning the master switch off is a manual break: the day keeps its files."""
    svc = _service(tmp_path)
    merged = []
    monkeypatch.setattr(monitor_module, "merge_day_segments",
                        lambda root, skip=None: merged.append((root, skip)))
    monkeypatch.setattr(monitor_module, "threading", threading)
    svc.retention = SimpleNamespace(stop=lambda: None)
    svc._stop_components = lambda: []
    svc._stage = lambda s: None
    svc._pipeline_up = True
    svc._running = False

    svc._reconcile()

    marker = recorder_module._no_merge_marker(svc.s.data_path("recordings"), date.today())
    assert marker.exists(), "the day must be marked so it is not merged back"
    assert len(merged) == 1 and merged[0][1] == date.today(), \
        "merge must skip today so the segment before the switch stays separate"
    svc.store.close()


def test_size_split_day_stays_separate_after_a_later_merge(tmp_path):
    """A .nomerge marker (size split or manual stop) is honoured by the merger."""
    from app.recorder import _no_merge_marker
    root = tmp_path / "recordings"
    root.mkdir()
    day = date(2026, 12, 6)
    name = day.isoformat()
    for part in (f"{name}.mp4", f"{name}_part2.mp4"):
        (root / part).write_bytes(b"\x00" * 2048)
    _no_merge_marker(root, day).touch()
    merge_day_segments(root)
    assert (root / f"{name}.mp4").exists()
    assert (root / f"{name}_part2.mp4").exists(), "segments must not be concatenated"


def test_recover_saves_audio_when_video_is_unreadable(tmp_path, monkeypatch):
    """A moov-damaged video cannot be recovered, but its sound must be kept."""
    root = tmp_path / "recordings"
    root.mkdir()
    video = root / "2026-12-06.video.mp4"
    audio = root / "2026-12-06.audio.aac"
    video.write_bytes(b"\x00" * 2048)
    # big enough to pass the "has sound" size check
    audio.write_bytes(b"\x21" * (recorder_module.AUDIO_FLOW_BYTES + 1024))
    solutions = []

    def fake_mix(v, a, out, **kw):
        solutions.append((v, a, out))
        if v is not None:
            return False            # damaged video: mux fails
        out.write_bytes(b"\x00" * 2048)   # audio-only rescue succeeds
        return True

    monkeypatch.setattr(recorder_module, "_mix_into", fake_mix)
    recorder_module.recover_unfinished(root)

    assert video.exists() and audio.exists(), "original user files must never be deleted"
    rescued = root / "2026-12-06_rescued_audio.mp4"
    assert rescued.exists(), "the audio must be saved as a playable file"
    assert any(s[0] is None for s in solutions), "an audio-only mux must be attempted"


# --------------------------------------------------------------------------- #
# 录像分段大小（运行时可选）
# --------------------------------------------------------------------------- #
def test_segment_size_toggle_validates_and_saves(tmp_path, monkeypatch):
    saved = []
    monkeypatch.setattr(monitor_module, "save", lambda s: saved.append(s.record_max_file_mb))
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    try:
        assert svc.status()["record_max_file_mb"] == 100
        assert svc.set_toggles(record_max_file_mb=20)["record_max_file_mb"] == 20
        assert saved[-1] == 20
        assert svc.set_toggles(record_max_file_mb=50)["record_max_file_mb"] == 50
        assert saved[-1] == 50
        assert svc.set_toggles(record_max_file_mb=200)["record_max_file_mb"] == 200
        assert svc.set_toggles(record_max_file_mb=500)["record_max_file_mb"] == 500
        assert svc.set_toggles(record_max_file_mb=1024)["record_max_file_mb"] == 1024
        assert svc.set_toggles(record_max_file_mb=100)["record_max_file_mb"] == 100
        # 非候选值必须被拒绝，且不落盘
        before = list(saved)
        with pytest.raises(ValueError):
            svc.set_toggles(record_max_file_mb=33)
        assert saved == before
        assert svc.s.record_max_file_mb == 100
    finally:
        svc.close()


def test_person_detect_toggle_defaults_on_and_is_saved(tmp_path, monkeypatch):
    saved = []
    monkeypatch.setattr(monitor_module, "save", lambda s: saved.append(s.person_detect_enabled))
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    try:
        assert svc.status()["person_detect_enabled"] is True
        assert svc.set_toggles(person_detect_enabled=False)["person_detect_enabled"] is False
        assert saved[-1] is False
        assert svc.set_toggles(person_detect_enabled=True)["person_detect_enabled"] is True
        assert saved[-1] is True
    finally:
        svc.close()


def test_detect_loop_skips_inference_when_disabled(tmp_path):
    """关闭人像检测后，循环不得调用人像/人脸推理，人数保持清零。"""
    import app.monitor as mon

    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    svc.s.person_detect_enabled = False
    called = []
    svc.detector.detect = lambda frame: called.append("person") or []
    svc.faces.detect = lambda frame, w: called.append("face") or []
    frame = object()

    class FakeCam:
        def get_frame(self):
            return frame, 0.0, 1

    svc.camera = FakeCam()
    svc._stop.clear()
    svc.snapshot = mon.Snapshot(3, 2, [object()] * 3, [object()] * 2, 0.0)

    def run_once():
        svc._stop.set()          # one pass then exit

    import threading
    t = threading.Thread(target=lambda: (time.sleep(0.05), run_once()))
    t.start()
    svc._detect_loop()
    t.join()

    assert "person" not in called and "face" not in called, "inference ran while disabled"
    assert svc.snapshot.persons == 0 and svc.snapshot.faces == 0
    svc.close()


def test_segment_size_toggle_updates_running_recorder(tmp_path):
    """改变分段大小后，运行中的录像器必须立刻采用新值，无需重启摄像头。"""
    svc = MonitoringService(Settings(data_dir=str(tmp_path / "data")))
    fake = SimpleNamespace(max_file_mb=100)
    svc.recorder = fake
    svc.status = lambda: {}          # status 需要完整录像器；这里只验证属性同步
    try:
        svc.set_toggles(record_max_file_mb=20)
        assert fake.max_file_mb == 20, "running recorder did not pick up the new size"
        svc.set_toggles(record_max_file_mb=100)
        assert fake.max_file_mb == 100
    finally:
        svc.recorder = None
        svc.close()


