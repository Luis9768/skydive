"""Unit tests for schemas, coordinate conversion, window/memory helpers, and voice tools."""

from io import BytesIO
from pathlib import Path
import threading
from unittest.mock import patch

from PIL import Image
import pytest
from pydantic import ValidationError

from src.agent import ComputerUseAgent
from src.app_launcher import (
    browser_navigate,
    normalize_app_name,
    open_app_or_url_locally,
    resolve_url,
)
from src.executor import (
    DEFAULT_MOVE_DURATION,
    EmergencyAbortError,
    EmergencyStopMonitor,
    execute_action,
    normalized_to_screen,
)
from src.memory import EpisodicMemory
from src.models import AgentAction
from src.screen import ScreenFrame, annotate_grid_bytes, compute_frame_diff
from src.voice import AudioByteBuffer


def _dummy_frame(width: int = 1920, height: int = 1080, left: int = 0, top: int = 0) -> ScreenFrame:
    return ScreenFrame(image_bytes=b"fake-jpeg", width=width, height=height, left=left, top=top)


def test_agent_action_validation_click_requires_coords() -> None:
    with pytest.raises(ValidationError):
        AgentAction(thought="Clicar no botão", action="click")


def test_agent_action_validation_type_requires_text() -> None:
    with pytest.raises(ValidationError):
        AgentAction(thought="Digitar texto", action="type", text="")


def test_agent_action_validation_window_actions_require_title() -> None:
    with pytest.raises(ValidationError):
        AgentAction(thought="Minimizar", action="minimize_window")


def test_agent_action_defaults_for_scroll_and_wait() -> None:
    scroll = AgentAction(thought="Descer página", action="scroll")
    assert scroll.scroll_amount == -7  # wheel notches (~one screen)

    wait = AgentAction(thought="Aguardar carregamento", action="wait")
    assert wait.wait_seconds == 1.5


def test_normalized_to_screen_corners_and_center() -> None:
    frame = _dummy_frame(width=1920, height=1080, left=0, top=0)
    assert normalized_to_screen(0, 0, frame) == (1, 1)
    # 1px away from every corner: PyAutoGUI's FAILSAFE fires on all four.
    assert normalized_to_screen(1000, 1000, frame) == (1918, 1078)
    assert normalized_to_screen(1000, 0, frame) == (1918, 1)
    assert normalized_to_screen(0, 1000, frame) == (1, 1078)
    assert normalized_to_screen(500, 500, frame) == (960, 540)


def test_normalized_to_screen_with_monitor_offset() -> None:
    frame = _dummy_frame(width=1001, height=501, left=1920, top=100)
    assert normalized_to_screen(500, 500, frame) == (2420, 350)


def test_emergency_monitor_aborts_on_hotkey_and_voice_cancel() -> None:
    monitor = EmergencyStopMonitor()
    monitor.abort_event.set()
    action = AgentAction(thought="Clicar", action="click", x=500, y=500)
    with pytest.raises(EmergencyAbortError):
        execute_action(action, _dummy_frame(), monitor=monitor)

    cancel_ev = threading.Event()
    cancel_ev.set()
    monitor2 = EmergencyStopMonitor(external_cancel=cancel_ev)
    with pytest.raises(EmergencyAbortError):
        monitor2.check()


def test_execute_click_and_type_with_accents_mocked() -> None:
    frame = _dummy_frame()
    click_action = AgentAction(thought="Clicar no campo", action="click", x=500, y=500)
    with (
        patch("src.executor.pyautogui.moveTo") as mock_move,
        patch("src.executor.pyautogui.click") as mock_click,
        patch("src.executor.time.sleep"),
    ):
        msg = execute_action(click_action, frame)
        assert mock_move.call_args.args == (960, 540)  # glides, then lands exactly on target
        mock_click.assert_called_once_with(960, 540)
        assert "960, 540" in msg

    type_action = AgentAction(thought="Digitar com acento", action="type", text="Olá, ação!")
    with (
        patch("src.executor.pyperclip.paste", return_value="anterior"),
        patch("src.executor.pyperclip.copy") as mock_copy,
        patch("src.executor.pyautogui.hotkey") as mock_hotkey,
        patch("src.executor.time.sleep"),
    ):
        execute_action(type_action, frame)
        assert mock_copy.call_args_list[0].args[0] == "Olá, ação!"
        mock_hotkey.assert_called_once()


def test_compound_type_with_coords_clear_and_enter() -> None:
    frame = _dummy_frame()
    action = AgentAction(
        thought="Preencher ID",
        action="type",
        x=250,
        y=500,
        text="128456789",
        clear_before_typing=True,
        press_enter=True,
    )
    with (
        patch("src.executor.pyautogui.moveTo") as mock_move,
        patch("src.executor.pyautogui.click") as mock_click,
        patch("src.executor.pyautogui.hotkey") as mock_hotkey,
        patch("src.executor.pyautogui.press") as mock_press,
        patch("src.executor.pyautogui.write") as mock_write,
        patch("src.executor.time.sleep"),
    ):
        msg = execute_action(action, frame)
        from src.executor import normalized_to_screen

        assert mock_move.call_args.args == normalized_to_screen(250, 500, frame)  # lands on target
        mock_click.assert_called_once()
        mock_hotkey.assert_called_once_with("ctrl", "a")
        mock_write.assert_called_once_with("128456789", interval=0.015)
        assert [c.args[0] for c in mock_press.call_args_list] == ["backspace", "enter"]
        assert "Enter" in msg


def test_execute_minimize_window_action_mocked() -> None:
    frame = _dummy_frame()
    action = AgentAction(
        thought="Minimizar AnyDesk",
        action="minimize_window",
        window_title="AnyDesk",
    )
    with patch("src.executor.minimize_window", return_value="Janela minimizada: 'AnyDesk'.") as mock_min:
        msg = execute_action(action, frame)
        mock_min.assert_called_once_with("AnyDesk")
        assert "minimizada" in msg


def test_audio_byte_buffer_preserves_sequential_order() -> None:
    buf = AudioByteBuffer()
    buf.append(b"\x01\x02\x03\x04\x05\x06")
    buf.append(b"\x07\x08")
    assert buf.read_exact(4) == b"\x01\x02\x03\x04"
    assert buf.read_exact(4) == b"\x05\x06\x07\x08"
    assert buf.read_exact(2) == b"\x00\x00"
    buf.append(b"\x09\x0a")
    buf.clear()
    assert buf.read_exact(2) == b"\x00\x00"


def test_open_app_or_url_locally_web_shortcut() -> None:
    assert resolve_url("Globosport") == "https://ge.globo.com"
    assert resolve_url("Globo Esporte") == "https://ge.globo.com"
    assert resolve_url("whatsapp") == "https://web.whatsapp.com"
    with (
        patch("src.app_launcher.find_window", return_value=None),
        patch("src.app_launcher.webbrowser.open") as mock_open,
    ):
        msg = open_app_or_url_locally("whatsapp")
        mock_open.assert_called_once_with("https://web.whatsapp.com")
        assert "web.whatsapp.com" in msg


def test_browser_navigate_uses_existing_chrome_new_tab() -> None:
    fake_win = type("Win", (), {"title": "Google Chrome"})()
    with (
        patch("src.app_launcher.find_window", side_effect=[fake_win]),
        patch("src.app_launcher.activate_window", return_value=True) as mock_activate,
        patch("src.app_launcher.get_foreground_process", return_value="chrome.exe"),
        patch("src.app_launcher.platform.system", return_value="Windows"),
        patch("src.app_launcher.pyperclip.paste", return_value="old"),
        patch("src.app_launcher.pyperclip.copy") as mock_copy,
        patch("src.app_launcher.pyautogui.hotkey") as mock_hotkey,
        patch("src.app_launcher.pyautogui.press") as mock_press,
        patch("src.app_launcher.time.sleep"),
    ):
        msg = browser_navigate("Globosport", new_tab=True)
        mock_activate.assert_called_once_with(fake_win)
        assert mock_copy.call_args_list[0].args[0] == "https://ge.globo.com"
        mock_press.assert_called_once_with("enter")
        assert mock_hotkey.call_count == 2
        assert "ge.globo.com" in msg


def test_open_app_or_url_phonetic_match_for_any_installed_app() -> None:
    fake_shortcut = Path(r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\VonixPhone.lnk")
    with (
        patch("src.app_launcher.find_window", return_value=None),
        patch(
            "src.app_launcher._scan_shortcuts",
            return_value=[("VonixPhone", normalize_app_name("VonixPhone"), fake_shortcut)],
        ),
        patch("src.app_launcher.os.startfile", create=True) as mock_start,
    ):
        msg = open_app_or_url_locally("VonixFone")
        mock_start.assert_called_once_with(str(fake_shortcut))
        assert "VonixPhone" in msg

    fake_folder = Path(r"C:\Users\usuario\Desktop\Projetos Zenexx - editados")
    with (
        patch("src.app_launcher.find_window", return_value=None),
        patch(
            "src.app_launcher._scan_shortcuts",
            return_value=[
                (
                    "Projetos Zenexx - editados",
                    normalize_app_name("Projetos Zenexx - editados"),
                    fake_folder,
                )
            ],
        ),
        patch("src.app_launcher.os.startfile", create=True) as mock_start2,
    ):
        msg2 = open_app_or_url_locally("Projeto Ze-Next")
        mock_start2.assert_called_once_with(str(fake_folder))
        assert "Projetos Zenexx" in msg2


def test_agent_scratchpad_persists_beyond_history_window() -> None:
    agent = ComputerUseAgent(api_key="test-key", max_history=2)
    a1 = AgentAction(
        thought="Li código",
        action="wait",
        scratchpad_note="Código AnyDesk: 128456789",
    )
    a2 = AgentAction(thought="Passo 2", action="wait")
    a3 = AgentAction(thought="Passo 3", action="wait")
    agent.record_step(1, a1, executed=True, note="ok")
    agent.record_step(2, a2, executed=True, note="ok")
    agent.record_step(3, a3, executed=True, note="ok")
    assert "Passo 1" not in agent._format_history()
    assert "Código AnyDesk: 128456789" in agent._format_scratchpad()


def test_compute_frame_diff_and_grid_overlay() -> None:
    def _make_jpeg(color: tuple[int, int, int]) -> ScreenFrame:
        b = BytesIO()
        Image.new("RGB", (320, 180), color=color).save(b, format="JPEG")
        return ScreenFrame(image_bytes=b.getvalue(), width=1920, height=1080, left=0, top=0)

    dark = _make_jpeg((0, 0, 0))
    light = _make_jpeg((255, 255, 255))
    assert compute_frame_diff(dark, dark) == 0.0
    assert compute_frame_diff(dark, light) > 95.0
    gridded = annotate_grid_bytes(dark)
    assert len(gridded) > len(dark.image_bytes)


def test_episodic_memory_save_and_retrieve(tmp_path: Path) -> None:
    mem = EpisodicMemory(db_path=tmp_path / "mem.db")
    mem.save_episode(
        "Abrir VonixPhone e conectar",
        "VonixPhone aberto pelo atalho",
        ["usar focus_window"],
    )
    tips = mem.retrieve_relevant("Abrir o VonixPhone")
    assert len(tips) == 1
    assert "VonixPhone" in tips[0]
