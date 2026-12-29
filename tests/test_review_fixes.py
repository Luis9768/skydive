"""Regression tests for the independent bug review (stop semantics, window failures, stale
screens, failsafe corners, markup escaping, go_away, orphan confirmations)."""

import asyncio
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pyautogui
import pytest

import src.main as main_mod
from src.executor import StaleScreenError, actuation, actuation_sequence
from src.models import AgentAction, TaskRunResult
from src.screen import ScreenFrame
from src.voice import ConfirmationGate, VoiceAssistant, _is_send_like, _parse_seconds
from tests.test_phase1_voice_stability import (
    _FakeMonitor,
    _FakeSession,
    _call,
    _make_fake_agent,
    _run_fake_session,
    _tool_msg,
    _wait_until,
)

FRAME = ScreenFrame(image_bytes=b"x", width=1920, height=1080, left=0, top=0)


def _loop(actions: list[AgentAction], **patches: Any) -> tuple[TaskRunResult, MagicMock]:
    agent = _make_fake_agent(actions)
    exec_side = patches.pop("execute_side_effect", None)
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory"),
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=FRAME),
        patch.object(main_mod, "compute_frame_diff", return_value=50.0),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "_adaptive_wait_for_settle", return_value=FRAME),
        patch.object(main_mod, "execute_action", return_value="ok", side_effect=exec_side) as exec_mock,
    ):
        ctx = [patch.object(main_mod, n, v) for n, v in patches.items()]
        for c in ctx:
            c.start()
        try:
            result = main_mod.run_loop(
                goal="g", max_steps=4, model="m", delay=0.0, confirm_each_step=False,
                confirm_callback=lambda *a: True,
            )
        finally:
            for c in ctx:
                c.stop()
    return result, exec_mock


# ----------------------------------------------------------------------------- #3
def test_irreversible_not_executed_if_screen_changed_during_confirmation() -> None:
    send = AgentAction(thought="Enviar", action="click", x=10, y=10, is_irreversible=True)
    result, exec_mock = _loop([send], _screen_still_matches=lambda *a: False)
    exec_mock.assert_not_called()
    assert result.success is False and "mudou durante a confirmação" in result.summary


def test_stale_screen_inside_lock_drops_action_and_replans() -> None:
    click = AgentAction(thought="c", action="click", x=10, y=10)
    done = AgentAction(thought="ok", action="done", summary="ok")
    result, exec_mock = _loop(
        [click, done], execute_side_effect=StaleScreenError("a tela foi alterada")
    )
    assert result.success is True and exec_mock.call_count == 1


def test_actuation_expected_seq_is_checked_atomically() -> None:
    seq = actuation_sequence()
    with actuation(1.0, expected_seq=seq):
        pass
    with pytest.raises(StaleScreenError):
        with actuation(1.0, expected_seq=seq):  # seq moved on with the previous actuation
            pass


# ----------------------------------------------------------------------------- #1 FAILSAFE
def test_failsafe_ends_task_as_cancellation() -> None:
    click = AgentAction(thought="c", action="click", x=10, y=10)
    result, _ = _loop([click], execute_side_effect=pyautogui.FailSafeException("canto"))
    assert result.exit_code == 130 and "FAILSAFE" in result.summary


# ----------------------------------------------------------------------------- #5 markup
def test_markup_in_dynamic_text_does_not_crash_loop() -> None:
    weird = AgentAction(thought="abrir [/r/python] e [bold", action="done", summary="[/x] feito")
    result, _ = _loop([weird])
    assert result.success is True


# ----------------------------------------------------------------------------- #1/#2 batches
def _runner_cancelled(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
    return TaskRunResult(exit_code=130, success=False, steps_used=1, summary="Ctrl+Shift+Q")


def test_emergency_stopped_run_cancels_rest_of_batch() -> None:
    assistant = VoiceAssistant(task_runner=_runner_cancelled, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(
                _call("a", "execute_computer_task", goal="abrir conversa"),
                _call("b", "execute_computer_task", goal="enviar mensagem"),
            ),
            _wait_until(lambda s: {"a", "b"} <= set(s.sent_ids())),
        ]
    )
    with patch("src.voice.execute_action", return_value="x"):
        _run_fake_session(assistant, session)
    assert session.by_id("a").response.get("cancelled") is True
    assert session.by_id("b").response.get("cancelled") is True


def test_failed_focus_is_failure_and_blocks_following_hotkey() -> None:
    assistant = VoiceAssistant(task_runner=_runner_cancelled, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(
                _call("f", "quick_action", action="focus_window", window_title="Edge"),
                _call("h", "quick_action", action="hotkey", keys=["ctrl", "w"]),
            ),
            _wait_until(lambda s: {"f", "h"} <= set(s.sent_ids())),
        ]
    )
    calls: list[str] = []

    def fake_exec(act: AgentAction, *a: Any, **k: Any) -> str:
        calls.append(act.action)
        return "Janela 'Edge' não encontrada."

    with patch("src.voice.execute_action", side_effect=fake_exec):
        _run_fake_session(assistant, session)
    assert session.by_id("f").response["ok"] is False
    assert session.by_id("h").response.get("cancelled") is True
    assert calls == ["focus_window"], "Ctrl+W rodou depois de falhar o foco!"


def test_send_like_hotkeys_blocked_in_fast_path() -> None:
    assert _is_send_like(["ctrl", "enter"]) and _is_send_like(["Ctrl", "Shift", "Enter"])
    assert not _is_send_like(["ctrl", "t"]) and not _is_send_like(["enter"])
    assistant = VoiceAssistant(task_runner=_runner_cancelled, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(_call("s", "quick_action", action="hotkey", keys=["ctrl", "enter"])),
            _wait_until(lambda s: "s" in s.sent_ids()),
        ]
    )
    with patch("src.voice.execute_action", side_effect=AssertionError("executou!")):
        _run_fake_session(assistant, session)
    assert session.by_id("s").response["ok"] is False


# ----------------------------------------------------------------------------- #7 open_app
def test_open_app_timeout_does_not_start_duplicate_visual_task() -> None:
    ran: list[str] = []

    def runner(goal: str, ev: threading.Event, confirm: Any) -> TaskRunResult:
        ran.append(goal)
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="ok")

    assistant = VoiceAssistant(task_runner=runner, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(_call("o", "open_app_or_url", target="Spotify")),
            _wait_until(lambda s: "o" in s.sent_ids()),
        ]
    )
    with patch("src.voice.open_app_or_url_locally", side_effect=TimeoutError("lento")):
        _run_fake_session(assistant, session)
    assert ran == [] and session.by_id("o").response["ok"] is False

    session2 = _FakeSession(
        [
            _tool_msg(_call("o2", "open_app_or_url", target="AppX")),
            _wait_until(lambda s: "o2" in s.sent_ids()),
        ]
    )
    with patch("src.voice.open_app_or_url_locally", side_effect=FileNotFoundError("não achei")):
        _run_fake_session(assistant, session2)
    assert len(ran) == 1  # genuinely not found -> visual fallback


# ----------------------------------------------------------------------------- #6 go_away
def test_go_away_waits_for_running_task_before_reconnecting() -> None:
    release = threading.Event()

    def runner(goal: str, ev: threading.Event, confirm: Any) -> TaskRunResult:
        release.wait(3)
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="feito")

    from types import SimpleNamespace

    assistant = VoiceAssistant(task_runner=runner, api_key="k")

    async def _release_later(_: Any) -> None:
        await asyncio.sleep(0.5)
        release.set()

    session = _FakeSession(
        [
            _tool_msg(_call("t", "execute_computer_task", goal="tarefa longa")),
            SimpleNamespace(go_away=SimpleNamespace(time_left="30s")),
            _release_later,
            _wait_until(lambda s: "t" in s.sent_ids(), timeout=5),
        ]
    )
    # Once the task is answered, the go_away reconnect (ConnectionError) and the end of this
    # script race each other; both are correct endings. What matters: the task was not killed.
    try:
        _run_fake_session(assistant, session)
    except ConnectionError:
        pass
    assert session.by_id("t").response["ok"] is True  # task finished, not killed by go_away
    assert _parse_seconds("50s", 1.0) == 50.0 and _parse_seconds(None, 7.0) == 7.0


# ----------------------------------------------------------------------------- #9 orphan
def test_cancelled_run_cannot_overwrite_pending_confirmation() -> None:
    gate = ConfirmationGate(timeout=2.0, notify=False)
    live_cancel = threading.Event()
    live_result: list[bool] = []
    act = AgentAction(thought="x", action="click", x=1, y=1, is_irreversible=True)
    t = threading.Thread(
        target=lambda: live_result.append(gate.request(act, "ENVIAR", _FakeMonitor(external_cancel=live_cancel)))
    )
    t.start()
    while gate.pending_description is None:
        pass
    orphan_cancel = threading.Event()
    orphan_cancel.set()
    with pytest.raises(Exception):
        gate.request(act, "ORFA", _FakeMonitor(external_cancel=orphan_cancel))
    assert gate.pending_description == "ENVIAR"
    assert gate.resolve(True) == "ENVIAR"
    t.join(3)
    assert live_result == [True]


# ----------------------------------------------------------------------------- hybrid screen
def test_screen_stream_sends_only_changed_frames_and_pauses_during_tasks() -> None:
    import src.voice as voice_mod

    frames = iter([1.0, 0.1, 3.0, 3.0, 3.0, 3.0, 3.0, 3.0])  # diffs: first frame always sent
    sent: list[Any] = []

    class _Sess(_FakeSession):
        async def send_realtime_input(self, **kw: Any) -> None:
            if "video" in kw:
                sent.append(kw["video"])

    from types import SimpleNamespace

    session = _Sess([_wait_until(lambda s: len(sent) >= 2, timeout=3), SimpleNamespace()])
    assistant = VoiceAssistant(task_runner=_runner_cancelled, api_key="k", stream_screen=True)
    fake = ScreenFrame(image_bytes=b"jpg", width=768, height=432, left=0, top=0)
    with (
        patch.object(voice_mod, "SCREEN_STREAM_INTERVAL_SECONDS", 0.01),
        patch.object(voice_mod, "capture_primary_screen", return_value=fake),
        patch.object(voice_mod, "compute_frame_diff", side_effect=lambda *a: next(frames)),
    ):
        _run_fake_session(assistant, session)
    assert len(sent) >= 2 and sent[0].mime_type == "image/jpeg"
    cfg = assistant._build_config()
    assert "Visão da tela" in cfg.system_instruction.parts[0].text
    off = VoiceAssistant(task_runner=_runner_cancelled, api_key="k", stream_screen=False)
    assert "Visão da tela" not in off._build_config().system_instruction.parts[0].text


def test_unpark_cursor_only_from_failsafe_corner() -> None:
    import src.executor as ex
    from types import SimpleNamespace

    with (
        patch.object(ex.pyautogui, "position", return_value=SimpleNamespace(x=1365, y=0)),
        patch.object(ex.pyautogui, "size", return_value=(1366, 768)),
        patch.object(ex.pyautogui, "FAILSAFE_POINTS", [(0, 0), (0, 767), (1365, 0), (1365, 767)]),
        patch.object(ex.platform, "system", return_value="Windows"),
        patch.object(ex.ctypes, "windll", create=True) as windll,
    ):
        assert ex.unpark_cursor_from_corner() is True
        windll.user32.SetCursorPos.assert_called_once_with(1325, 40)
    with patch.object(ex.pyautogui, "position", return_value=SimpleNamespace(x=500, y=300)):
        assert ex.unpark_cursor_from_corner() is False
    assert ex.pyautogui.FAILSAFE is True


def test_voice_stop_then_new_task_still_runs() -> None:
    """'cancela, faz Y': the stopped run returning late must not drop the new utterance."""
    ran: list[str] = []
    first_started = threading.Event()

    def runner(goal: str, ev: threading.Event, confirm: Any) -> TaskRunResult:
        ran.append(goal)
        if goal == "A":
            first_started.set()
            ev.wait(5)
            import time as _t
            _t.sleep(0.3)  # returns late, after the new task was queued
            return TaskRunResult(exit_code=130, success=False, steps_used=1, summary="parado")
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="feito")

    async def _started(_: Any) -> None:
        await asyncio.to_thread(first_started.wait, 3)

    assistant = VoiceAssistant(task_runner=runner, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(_call("a", "execute_computer_task", goal="A")),
            _started,
            _tool_msg(_call("s", "stop_current_task")),
            _tool_msg(_call("b", "execute_computer_task", goal="B")),
            _wait_until(lambda s: {"a", "s", "b"} <= set(s.sent_ids()), timeout=5),
        ]
    )
    _run_fake_session(assistant, session)
    assert session.by_id("a").response.get("cancelled") is True
    assert session.by_id("b").response["ok"] is True and ran == ["A", "B"]


def test_region_diff_ignores_changes_far_from_target() -> None:
    import numpy as np

    a = ScreenFrame(image_bytes=b"", width=1366, height=768, left=0, top=0, thumb=np.zeros((270, 480), np.float32))
    t = np.zeros((270, 480), np.float32)
    t[:, 400:] = 255  # terminal area on the right changed a lot
    b = ScreenFrame(image_bytes=b"", width=1366, height=768, left=0, top=0, thumb=t)
    from src.screen import region_diff

    assert region_diff(a, b, 100, 500) == 0.0
    assert region_diff(a, b, 950, 500) > 50.0


def test_cli_confirmation_does_not_recheck_screen() -> None:
    send = AgentAction(thought="Enviar", action="click", x=10, y=10, is_irreversible=True)
    done = AgentAction(thought="ok", action="done", summary="ok")
    agent = _make_fake_agent([send, done])
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory"),
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=FRAME),
        patch.object(main_mod, "compute_frame_diff", return_value=50.0),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "_adaptive_wait_for_settle", return_value=FRAME),
        patch.object(main_mod, "_screen_still_matches", side_effect=AssertionError("checou no CLI")),
        patch.object(main_mod, "execute_action", return_value="ok") as exec_mock,
        patch.object(main_mod.Confirm, "ask", return_value=True),
    ):
        result = main_mod.run_loop(goal="g", max_steps=3, model="m", delay=0.0, confirm_each_step=False)
    assert result.success and exec_mock.call_count == 1


# ----------------------------------------------------------------------------- live test feedback
def test_user_confirmed_in_same_command_skips_second_question() -> None:
    seen: list[bool] = []

    def runner(goal: str, ev: threading.Event, confirm: Any) -> TaskRunResult:
        act = AgentAction(thought="x", action="type", text="oi", x=1, y=1, is_irreversible=True)
        seen.append(confirm(act, "type 'oi'", _FakeMonitor(external_cancel=ev)))
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="ok")

    assistant = VoiceAssistant(task_runner=runner, api_key="k")
    assistant.confirm_gate.timeout = 0.3
    session = _FakeSession(
        [
            _tool_msg(_call("a", "execute_computer_task", goal="Escreve oi", user_confirmed=True)),
            _wait_until(lambda s: "a" in s.sent_ids()),
            _tool_msg(_call("b", "execute_computer_task", goal="Escreve oi")),
            _wait_until(lambda s: "b" in s.sent_ids()),
        ]
    )
    _run_fake_session(assistant, session)
    assert seen == [True, False]  # pre-confirmed once; without it the gate asks (and times out)


def test_new_command_drops_stale_pending_confirmation() -> None:
    gate_result: list[bool] = []
    started = threading.Event()

    def runner(goal: str, ev: threading.Event, confirm: Any) -> TaskRunResult:
        if goal == "A":
            started.set()
            act = AgentAction(thought="x", action="click", x=1, y=1, is_irreversible=True)
            gate_result.append(confirm(act, "enviar A", _FakeMonitor(external_cancel=ev)))
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary=goal)

    async def _started(_: Any) -> None:
        await asyncio.to_thread(started.wait, 3)
        while assistant.confirm_gate.pending_description is None:
            await asyncio.sleep(0.01)

    assistant = VoiceAssistant(task_runner=runner, api_key="k")
    session = _FakeSession(
        [
            _tool_msg(_call("a", "execute_computer_task", goal="A")),
            _started,
            _tool_msg(_call("b", "execute_computer_task", goal="B")),
            _wait_until(lambda s: {"a", "b"} <= set(s.sent_ids()), timeout=5),
        ]
    )
    import time as _t

    t0 = _t.monotonic()
    _run_fake_session(assistant, session)
    assert gate_result == [False] and _t.monotonic() - t0 < 10  # did not wait the 30s timeout
    assert session.by_id("b").response["ok"] is True


def test_confirmation_recheck_uses_target_control_not_pixels() -> None:
    from src.ui_tree import UIElement

    box = UIElement(1, "Digite uma mensagem para Ana Trabalho", "Campo de texto", 800, 510, 1300, 550)
    other = UIElement(1, "Digite uma mensagem para Maria", "Campo de texto", 800, 510, 1300, 550)
    act = AgentAction(thought="x", action="type", text="oi", x=780, y=690)
    frame = ScreenFrame(image_bytes=b"", width=1366, height=768, left=0, top=0)
    assert main_mod._element_at(act, [box], frame) is box
    with (
        patch.object(main_mod, "get_foreground_hwnd", return_value=7),
        patch.object(main_mod, "read_window_elements", return_value=[box]),
        patch.object(main_mod, "capture_primary_screen", side_effect=AssertionError("usou pixels")),
    ):
        assert main_mod._real_screen_still_matches(frame, 7, act, box) is True
    with (
        patch.object(main_mod, "get_foreground_hwnd", return_value=7),
        patch.object(main_mod, "read_window_elements", return_value=[other]),
    ):
        assert main_mod._real_screen_still_matches(frame, 7, act, box) is False  # conversation changed
    with patch.object(main_mod, "get_foreground_hwnd", return_value=8):
        assert main_mod._real_screen_still_matches(frame, 7, act, box) is False  # other window
