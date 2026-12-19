"""Offline playback of the pre-recorded face warning (no TTS at runtime)."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("aicam.voice")

WAV = Path(__file__).resolve().parent / "assets" / "face_warning.wav"


def play_face_warning() -> bool:
    """Play the warning out loud. Returns False when no player is available."""
    if not WAV.exists():
        log.warning("face warning audio is missing: %s", WAV)
        return False
    try:
        if os.name == "nt":
            import winsound
            # SND_ASYNC: the detector thread never waits for the 4.5 s clip.
            winsound.PlaySound(str(WAV), winsound.SND_FILENAME | winsound.SND_ASYNC)
            return True
        for player in ("ffplay", "aplay", "paplay"):
            exe = shutil.which(player)
            if not exe:
                continue
            cmd = ([exe, "-nodisp", "-autoexit", "-loglevel", "quiet", str(WAV)]
                   if player == "ffplay" else [exe, str(WAV)])
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True)
            return True
        log.warning("no audio player found for %s", WAV.name)
        return False
    except Exception:
        log.exception("could not play %s", WAV.name)
        return False
