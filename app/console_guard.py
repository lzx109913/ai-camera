"""Windows console close guard.

When the user clicks the X on the console window, Windows sends
CTRL_CLOSE_EVENT and terminates the process in ~5 seconds by default.
Python/uvicorn do not run the normal shutdown path in that case, so the
ffmpeg writer never finalizes the MP4 (no moov atom) and the file is broken.

This module installs a native console control handler that runs a callback
synchronously on CTRL_CLOSE_EVENT to finalize recordings before exit.
"""
from __future__ import annotations

import logging
import os
from typing import Callable, List

log = logging.getLogger("aicam.console_guard")

CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6

# Keep callback objects alive; ctypes does not hold a reference for us.
_hooks: List = []


def install(close_callback: Callable[[], None]) -> bool:
    """Install a console handler that calls ``close_callback`` on window close.

    Returns True if the handler was installed. Only effective on Windows.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        HandlerType = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _handler(ctrl_type: int) -> bool:
            if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                try:
                    log.info("console close event %s - finalizing recording", ctrl_type)
                    close_callback()
                except Exception:
                    log.exception("console close callback failed")
            # Return False so the OS continues its default termination.
            return False

        cb = HandlerType(_handler)
        _hooks.append(cb)
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, True):
            log.warning("SetConsoleCtrlHandler failed")
            return False
        log.info("console close guard installed")
        return True
    except Exception:
        log.exception("failed to install console close guard")
        return False
