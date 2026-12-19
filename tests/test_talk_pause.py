"""对讲时临时暂停人像检测：引用计数、自动恢复、不动用户设置。"""
from __future__ import annotations

import threading

from app.config import Settings
from app.monitor import MonitoringService, Snapshot


def _service(pause_on_talk: bool = True) -> MonitoringService:
    svc = MonitoringService.__new__(MonitoringService)
    svc.s = Settings(pause_detect_on_talk=pause_on_talk)
    svc._talk_pause_refs = 0
    svc._talk_pause_lock = threading.Lock()
    svc._lock = threading.RLock()
    svc.snapshot = Snapshot()
    svc._face_seen = False
    svc._face_reduced = False
    return svc


def test_default_on():
    assert Settings().pause_detect_on_talk is True


def test_pause_and_resume():
    svc = _service()
    assert not svc.talk_detect_paused()
    svc.set_talk_pause(True)
    assert svc.talk_detect_paused(), "talk must pause detection"
    assert svc.s.person_detect_enabled, "user's switch must not be changed"
    svc.set_talk_pause(False)
    assert not svc.talk_detect_paused(), "detection must resume after talk"


def test_reference_count():
    """Two overlapping talk connections require two releases."""
    svc = _service()
    svc.set_talk_pause(True)
    svc.set_talk_pause(True)
    assert svc.talk_detect_paused()
    svc.set_talk_pause(False)
    assert svc.talk_detect_paused(), "one connection still talking"
    svc.set_talk_pause(False)
    assert not svc.talk_detect_paused()


def test_resume_never_goes_negative():
    svc = _service()
    svc.set_talk_pause(False)
    assert svc._talk_pause_refs == 0
    assert not svc.talk_detect_paused()


def test_switch_off_means_no_pause():
    svc = _service(pause_on_talk=False)
    svc.set_talk_pause(True)
    assert not svc.talk_detect_paused(), "feature off -> detection keeps running"


def test_pause_clears_stale_snapshot_and_flag():
    svc = _service()
    svc.snapshot = Snapshot(persons=3, faces=2)
    svc._face_reduced = True
    svc._face_seen = True
    svc.set_talk_pause(True)
    assert svc.snapshot.persons == 0, "stale detection must be cleared on pause"
    assert not svc._face_reduced, "stale downgrade flag must be cleared on pause"


def test_status_fields_are_wired():
    """status() must surface both the config switch and the live pause state."""
    import inspect

    src = inspect.getsource(MonitoringService.status)
    assert '"pause_detect_on_talk"' in src
    assert '"detect_paused_by_talk"' in src


def test_ready_send_is_inside_try_finally():
    """send_json(ready) must sit inside try/finally after set_talk_pause(True).

    Otherwise a client disconnect during the handshake skips the finally that
    releases the pause reference, leaving person detection paused forever.
    """
    import inspect
    from app import main

    src = inspect.getsource(main.ws_intercom)
    pause_at = src.index("set_talk_pause(True)")
    try_at = src.index("try:", pause_at)
    ready_at = src.index('send_json({"type": "ready"})')
    finally_at = src.index("finally:", ready_at)
    assert pause_at < try_at < ready_at < finally_at, (
        "set_talk_pause(True) -> try -> send_json(ready) -> finally ordering required "
        "so any handshake failure still resumes detection"
    )


def test_frontend_pump_skips_silence_and_stop_closes_connecting():
    """Guard the two JS regressions this round fixed.

    - talkPump must return early when the queue is empty (no silence packets
      that would fill the backend queue and crowd out real speech).
    - talkStop must close the WS in any non-CLOSED state, including CONNECTING,
      so a stop during handshake cannot leak a paused backend session.
    """
    import pathlib

    js = pathlib.Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
    src = js.read_text(encoding="utf-8")

    pump = src[src.index("function talkPump()"):src.index("async function talkStart()")]
    assert "if (!talk.pcmQueue.length) return;" in pump, (
        "pump must not send silence when no real PCM is queued"
    )
    stop_start = src.index("function talkStop()")
    next_fn = src.find("\nfunction ", stop_start + 10)
    stop = src[stop_start:next_fn if next_fn != -1 else len(src)]
    assert "talk.ws.readyState !== WebSocket.CLOSED" in stop, (
        "talkStop must close the socket in CONNECTING/OPEN/CLOSING states"
    )
