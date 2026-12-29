"""Hotkeys from the voice model: names are normalized, unknown keys are refused (never silently dropped)."""

from unittest.mock import patch

import pytest

from src.executor import InvalidKeyError, _normalize_key, execute_action
from src.models import AgentAction
from src.screen import ScreenFrame

FRAME = ScreenFrame(image_bytes=b"", width=1366, height=768, left=0, top=0)


@pytest.mark.parametrize(
    "raw, expected",
    [("page_down", "pagedown"), ("Page Up", "pageup"), ("pg_dn", "pagedown"), ("PgUp", "pageup"),
     ("Control", "ctrl"), ("ArrowLeft", "left"), ("tab", "tab"), ("1", "1"), ("+", "+"), ("F5", "f5")],
)
def test_key_names_are_normalized(raw: str, expected: str) -> None:
    assert _normalize_key(raw) == expected


def test_next_tab_sends_the_real_chord() -> None:
    with patch("src.executor.pyautogui.hotkey") as hotkey:
        msg = execute_action(AgentAction(thought="t", action="hotkey", keys=["ctrl", "page_down"]), FRAME)
    hotkey.assert_called_once_with("ctrl", "pagedown")
    assert "ctrl+pagedown" in msg


def test_unknown_key_is_refused_not_half_pressed() -> None:
    with patch("src.executor.pyautogui.hotkey") as hotkey, pytest.raises(InvalidKeyError):
        execute_action(AgentAction(thought="t", action="hotkey", keys=["ctrl", "guia_do_lado"]), FRAME)
    hotkey.assert_not_called()


def test_voice_instructions_teach_tab_switching() -> None:
    from src.voice import VOICE_SILENT_INSTRUCTION, VOICE_SPOKEN_INSTRUCTION

    for text in (VOICE_SILENT_INSTRUCTION, VOICE_SPOKEN_INSTRUCTION):
        assert '"guia do lado"' in text and '["ctrl", "tab"]' in text and '["ctrl", "shift", "tab"]' in text
