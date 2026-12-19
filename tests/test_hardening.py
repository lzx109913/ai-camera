"""Regression tests for the config-integrity and event-name hardening fixes."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import app.config as config
from app.config import Settings


def test_save_is_atomic_no_temp_left(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    s = Settings(port=8123, person_conf=0.75)
    config.save(s)
    assert cfg.exists()
    assert not (tmp_path / "config.json.tmp").exists(), "temp file must be replaced"
    assert json.loads(cfg.read_text("utf-8"))["port"] == 8123


def test_load_corrupt_json_backs_up_and_warns(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{ this is not json", "utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    s = config.load()
    assert s.port == 8080, "defaults restored"
    assert config.load_warning, "user must be told the config was reset"
    backups = list(tmp_path.glob("config.json.corrupt-*"))
    assert len(backups) == 1, "corrupt file backed up"
    assert backups[0].read_text("utf-8") == "{ this is not json"


def test_load_bad_field_type_falls_back_per_field(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"port": 9999, "person_conf": "not-a-number"}), "utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    s = config.load()
    assert s.port == 9999, "valid fields preserved"
    assert s.person_conf == 0.65, "only the bad field falls back"
    assert config.load_warning, "user notified"


def test_event_names_unique_within_one_second():
    """Two events in the same second must not share a snapshot/clip basename."""
    from datetime import datetime
    from app.monitor import event_base_name

    stamp = datetime.fromtimestamp(1700000000.123456)
    names = [event_base_name(stamp, seq) for seq in range(1, 6)]
    assert len(set(names)) == 5, f"basenames collided: {names}"
    assert all(n.startswith(stamp.strftime("%H%M%S")) for n in names)
