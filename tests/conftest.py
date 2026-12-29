"""Shared fixtures: never touch the user's real memory database during tests."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    import src.memory as memory_mod

    monkeypatch.setattr(memory_mod, "DEFAULT_DB_PATH", tmp_path / "test_memory.db")
    import src.telemetry as telemetry_mod

    monkeypatch.setattr(telemetry_mod, "DEFAULT_METRICS_PATH", tmp_path / "test_metrics.db")
    yield


@pytest.fixture(autouse=True)
def _no_real_ui_tree(monkeypatch):
    """run_loop must not read the real foreground window's UI Automation tree in tests."""
    import src.main as main_mod

    monkeypatch.setattr(main_mod, "read_window_elements", lambda *a, **k: [])
    monkeypatch.setattr(main_mod, "get_foreground_hwnd", lambda: 1)
    monkeypatch.setattr(main_mod, "_real_screen_still_matches", main_mod._screen_still_matches, raising=False)
    monkeypatch.setattr(main_mod, "_screen_still_matches", lambda *a, **k: True)
    monkeypatch.setattr(main_mod, "unpark_cursor_from_corner", lambda: False)
    yield


@pytest.fixture(autouse=True)
def _no_status_overlay_process(monkeypatch):
    """Tests must never spawn the floating status window."""
    import src.status_overlay as overlay_mod

    monkeypatch.setattr(overlay_mod.StatusIndicator, "start", lambda self: None)
