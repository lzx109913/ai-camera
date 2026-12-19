"""Regression tests for the CPU-idle optimisations.

* The preview encoder must not burn CPU encoding 720p JPEGs when nobody is
  watching the MJPEG stream, and must wake up as soon as somebody asks.
* storage_stats() must be cached so a 2-second status poll does not re-walk
  the whole recordings directory, but must refresh after cleanup.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from app.config import Settings
from app.monitor import MonitoringService, PreviewStreamer, Retention
from app.storage import EventStore


def _streamer() -> PreviewStreamer:
    cam = SimpleNamespace(get_frame=lambda: (None, 0.0, -1))
    svc = SimpleNamespace(draw_overlay=lambda img: None)
    return PreviewStreamer(cam, svc, fps=10, quality=72)


def test_preview_idle_without_consumer():
    """Fresh streamer with no consumer stays idle (no _jpeg produced)."""
    p = _streamer()
    assert p.has_consumer is False
    assert p._jpeg is None


def test_wait_frame_marks_consumer_and_expires():
    """Fetching a frame wakes the encoder; the mark lapses after IDLE_GRACE."""
    p = _streamer()
    p.wait_frame(after_version=-1, timeout=0.01)
    assert p.has_consumer is True, "a fetch must mark the stream as watched"
    p._last_consumer = time.time() - (p.IDLE_GRACE + 1)
    assert p.has_consumer is False, "stale consumer must be treated as gone"


def test_start_grants_initial_encode_window():
    """start() seeds the consumer clock so the first page load sees a frame."""
    p = _streamer()
    p.start()
    try:
        assert p.has_consumer is True, "startup must encode an initial window"
    finally:
        p.stop()


def test_idle_thread_does_not_encode(monkeypatch):
    """With no consumer the run loop takes the idle branch, never encoding."""
    import app.monitor as monitor_module

    p = _streamer()
    p._last_consumer = 0.0  # nobody watching
    state = {"encode": 0, "idle_wait": 0}

    def fake_imencode(*a, **k):
        state["encode"] += 1
        return False, None

    def fake_wait(t):
        # First wait() is the idle-branch sleep; stop the loop after it so the
        # test runs exactly one idle iteration.
        state["idle_wait"] += 1
        p._stop.set()

    monkeypatch.setattr(monitor_module.cv2, "imencode", fake_imencode)
    monkeypatch.setattr(p._stop, "wait", fake_wait)
    p._run()
    assert state["idle_wait"] == 1, "expected the idle branch to sleep"
    assert state["encode"] == 0, "idle branch must not call imencode"


def _service(tmp_path: Path) -> MonitoringService:
    svc = MonitoringService.__new__(MonitoringService)
    svc.s = Settings(data_dir=str(tmp_path))
    (tmp_path / "recordings").mkdir(parents=True, exist_ok=True)
    (tmp_path / "events").mkdir(parents=True, exist_ok=True)
    svc.store = EventStore(tmp_path / "events.db")
    svc.retention = Retention(svc.s, svc.store)
    svc._storage_cache = (0.0, 0.0, {})
    return svc


def test_storage_stats_cached_between_polls():
    """Two calls inside the TTL hit the cache instead of re-scanning disk."""
    svc = _service(Path("/nonexistent"))  # replaced below via monkeypatch-free stub
    calls = {"n": 0}

    def fake_uncached():
        calls["n"] += 1
        return {"used_bytes": calls["n"], "days": []}

    svc._storage_stats_uncached = fake_uncached
    svc.retention.last_run = 0.0
    a = svc.storage_stats()
    b = svc.storage_stats()
    assert a is b, "cache should return the same object within TTL"
    assert calls["n"] == 1, "second poll must not rescan disk"


def test_storage_stats_refreshes_after_cleanup():
    """A retention run (last_run changed) invalidates the cache immediately."""
    svc = _service(Path("/nonexistent"))
    calls = {"n": 0}

    def fake_uncached():
        calls["n"] += 1
        return {"used_bytes": calls["n"], "days": []}

    svc._storage_stats_uncached = fake_uncached
    svc.retention.last_run = 100.0
    svc.storage_stats()
    svc.retention.last_run = 101.0       # cleanup just ran
    svc.storage_stats()
    assert calls["n"] == 2, "cleanup must force a fresh scan"

    svc.storage_stats(force=True)
    assert calls["n"] == 3, "force=True must bypass the cache"
