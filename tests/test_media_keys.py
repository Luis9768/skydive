"""'Pausa / próxima / anterior' go out as the Windows media keys, instantly and without focus."""
from unittest.mock import patch

from src.executor import execute_action
from src.models import AgentAction
from src.screen import ScreenFrame

FRAME = ScreenFrame(image_bytes=b"", width=1920, height=1080, left=0, top=0)


def _press(keys: list[str]) -> list:
    act = AgentAction(thought="mídia", action="hotkey", keys=keys)
    with patch("src.executor.pyautogui.press") as press, patch("src.executor.pyautogui.hotkey") as hotkey:
        execute_action(act, FRAME)
    hotkey.assert_not_called()
    return [c.args[0] for c in press.call_args_list]


def test_media_keys_are_pressed_as_single_keys() -> None:
    assert _press(["playpause"]) == ["playpause"]
    assert _press(["nexttrack"]) == ["nexttrack"]
    assert _press(["prevtrack"]) == ["prevtrack"]


def test_other_spellings_of_media_keys_are_understood() -> None:
    assert _press(["media_play_pause"]) == ["playpause"]
    assert _press(["Media Next Track"]) == ["nexttrack"]
    assert _press(["previous_track"]) == ["prevtrack"]


def test_the_real_pause_key_keeps_its_meaning() -> None:
    assert _press(["pause"]) == ["pause"]
