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


def test_windows_folders_open_in_explorer_not_similar_apps() -> None:
    from src.app_launcher import known_folder_target, open_app_or_url_locally

    assert known_folder_target("Documentos") == "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
    assert known_folder_target("documentos no explorador de arquivos") == "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}"
    assert known_folder_target("pasta de downloads") == "{374DE290-123F-4565-9164-39C4925E467B}"
    assert known_folder_target("Explorador de Arquivos") == ""
    assert known_folder_target("Reference Documentation") is None
    assert known_folder_target("Chrome") is None
    with patch("src.app_launcher.platform.system", return_value="Windows"), \
         patch("src.app_launcher._known_folder_path", return_value="C:\\"), \
         patch("src.app_launcher._explorer_windows", return_value=[]), \
         patch("src.app_launcher.subprocess.Popen") as popen, \
         patch("src.app_launcher._scan_shortcuts") as scan:
        msg = open_app_or_url_locally("Documentos")
    assert popen.call_args[0][0] == ["explorer.exe", "C:\\"] and "Documentos" in msg
    scan.assert_not_called()  # never even looks at shortcuts like "Reference Documentation"


def test_fuzzy_shortcut_guess_is_not_memorized() -> None:
    from pathlib import Path

    from src import app_launcher

    shortcuts = [("Reference Documentation", app_launcher.normalize_app_name("Reference Documentation"), Path("C:/x.url"))]
    with patch("src.app_launcher.platform.system", return_value="Windows"), \
         patch("src.app_launcher.known_folder_target", return_value=None), \
         patch("src.app_launcher.find_app_window", return_value=None), \
         patch("src.app_launcher._memory", return_value=None), \
         patch("src.app_launcher._scan_shortcuts", return_value=shortcuts), \
         patch("src.app_launcher.os.startfile", create=True), \
         patch("src.app_launcher._remember") as remember:
        msg = app_launcher.open_app_or_url_locally("Documentacao")
    remember.assert_not_called()
    assert "parecido" in msg


def test_folder_reuses_the_open_explorer_window() -> None:
    from src.app_launcher import open_known_folder

    with patch("src.app_launcher._known_folder_path", return_value="C:\\Users\\x\\Documents"), \
         patch("src.app_launcher.os.path.isdir", return_value=True), \
         patch("src.app_launcher._explorer_windows", return_value=[111, 222]), \
         patch("src.app_launcher._navigate_explorer", return_value=True) as nav, \
         patch("src.app_launcher._bring_to_front") as front, \
         patch("src.app_launcher.subprocess.Popen") as popen:
        msg = open_known_folder("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")
    nav.assert_called_once_with(111, "C:\\Users\\x\\Documents")  # the window in front
    front.assert_called_once_with(111)
    popen.assert_not_called()  # no extra Explorer window
    assert "já estava aberta" in msg
