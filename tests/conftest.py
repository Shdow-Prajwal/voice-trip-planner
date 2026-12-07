"""Test fixtures: every test gets its own database, signing keys, and clean faults."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Tests use a known token; the library itself no longer ships a default secret.
os.environ.setdefault("TRIP_API_TOKENS", "dev-token:traveler")

from app import config, db, faults, xray  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "trip.db")
    monkeypatch.setattr(config, "KEYS_DIR", tmp_path / "keys")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    faults.clear()
    xray.clear_mcp_feed()
    db.reset_connection()
    db.init_db()
    yield tmp_path
    faults.clear()
    xray.clear_mcp_feed()
    db.reset_connection()
