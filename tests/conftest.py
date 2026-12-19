"""Shared test setup.

The dashboard keeps its External sentiment switch in data/settings.json. Tests must never read the owner's real
setting (if it is ON, scoring would go to Google News and Reddit), so every test gets its own empty settings file.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    try:
        import app
    except Exception:  # some tests never import the app
        return
    monkeypatch.setattr(app, "SETTINGS_PATH", tmp_path / "settings.json")
