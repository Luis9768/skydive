"""Floating status indicator: client safety and voice-state transitions (no window is spawned)."""

import threading
import time
from typing import Any
from unittest.mock import patch

from google.genai import types

from src.models import AgentAction, TaskRunResult
from src.status_overlay import StatusIndicator

_REAL_START = StatusIndicator.start  # conftest replaces start() with a no-op during tests
from src.voice import ConfirmationGate, VoiceAssistant, _status_text
from tests.test_phase1_voice_stability import (
    _FakeMonitor,
    _FakeSession,
    _call,
    _run_fake_session,
    _tool_msg,
    _wait_until,
)


class _Recorder:
    def __init__(self) -> None:
        self.states: list[tuple[str, str]] = []

    def set(self, state: str, detail: str = "") -> None:
        self.states.append((state, detail))

    def level(self, value: float) -> None:
        pass

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_indicator_is_inert_and_safe_when_not_started() -> None:
    ind = StatusIndicator()
    ind.set("ouvindo")
    ind.level(0.5)
    ind.close()  # nothing running: must not raise


def test_indicator_deduplicates_and_drops_when_queue_full() -> None:
    ind = StatusIndicator()
    sent: list[Any] = []
    ind._proc = object()  # type: ignore[assignment]  # pretend it is running
    with patch.object(ind, "_put", side_effect=sent.append):
        ind.set("ouvindo")
        ind.set("ouvindo")
        ind.set("executando", "abrir   a calculadora")
    assert sent == [{"state": "ouvindo", "detail": ""}, {"state": "executando", "detail": "abrir a calculadora"}]
    ind2 = StatusIndicator()
    ind2._proc = object()  # type: ignore[assignment]
    for _ in range(200):  # writer not running: queue fills, set() must still return at once
        ind2._last = None
        ind2.set("ouvindo")


def test_status_text_is_friendly() -> None:
    fc = lambda name, **a: types.FunctionCall(name=name, args=a)  # noqa: E731
    assert _status_text(fc("quick_action", action="hotkey", keys=["ctrl", "t"])) == "atalho ctrl+t"
    assert _status_text(fc("quick_action", action="scroll", scroll_amount=-7)) == "rolando a tela"
    assert _status_text(fc("quick_action", action="focus_window", window_title="chrome da direita")) == "janela chrome da direita"
    assert _status_text(fc("open_app_or_url", target="calculadora")) == "abrindo calculadora"
    assert _status_text(fc("system_volume", percent=30)) == "ajustando o volume"


def test_confirmation_gate_reports_open_and_close() -> None:
    gate = ConfirmationGate(timeout=5, notify=False)
    seen: list[Any] = []
    gate.on_change = seen.append
    result: list[bool] = []
    t = threading.Thread(target=lambda: result.append(gate.request(AgentAction(thought="x", action="wait"), "Enviar para Ana", _FakeMonitor())))
    t.start()
    deadline = time.monotonic() + 2
    while gate.pending_description is None and time.monotonic() < deadline:
        time.sleep(0.01)
    gate.resolve(True)
    t.join(2)
    assert result == [True]
    assert seen == ["Enviar para Ana", None]


def test_voice_states_follow_a_visual_task() -> None:
    def runner(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
        return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="ok")

    assistant = VoiceAssistant(task_runner=runner, api_key="k")
    rec = _Recorder()
    assistant.status = rec  # type: ignore[assignment]
    session = _FakeSession(
        [
            _tool_msg(_call("a", "execute_computer_task", goal="abrir a calculadora")),
            _wait_until(lambda s: "a" in set(s.sent_ids())),
        ]
    )
    _run_fake_session(assistant, session)
    assert rec.states[0] == ("ouvindo", "")
    assert ("executando", "abrir a calculadora") in rec.states
    after = rec.states[rec.states.index(("executando", "abrir a calculadora")) + 1 :]
    assert ("ouvindo", "") in after


def test_voice_falls_back_to_reserve_model_after_three_failed_connects() -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    import src.voice as v

    assistant = VoiceAssistant(task_runner=lambda *a: None, api_key="k")
    assert assistant.voice_model == v.DEFAULT_VOICE_MODEL == "gemini-live-1"
    tried: list[str] = []

    async def failing_session(_q: Any) -> None:
        tried.append(assistant.voice_model)
        if len(tried) >= 5:
            assistant._stop_event.set()
        raise ConnectionError("indisponível")

    assistant._run_session = failing_session  # type: ignore[method-assign]
    with patch.object(v.sd, "InputStream", MagicMock()), patch.object(v.sd, "query_devices", return_value={"name": "mic"}), \
         patch.object(v, "EmergencyStopMonitor", MagicMock()), patch.object(v, "prewarm_caches", lambda: None), \
         patch("src.voice.asyncio.sleep", AsyncMock()):
        asyncio.run(assistant.run())
    assert tried[:3] == ["gemini-live-1"] * 3
    assert tried[3:] and set(tried[3:]) == {v.FALLBACK_VOICE_MODEL}


def test_orb_renders_every_state_with_transparent_corners() -> None:
    from src.orb import LOOKS, pill_image, premultiplied_bgra, render_orb

    for state in LOOKS:
        img = render_orb(150, state, 1.3, level=0.7)
        assert img.size == (150, 150)
        assert img.getpixel((0, 0))[3] == 0  # corners stay see-through (click-through)
        assert img.getpixel((75, 75))[3] == 255  # the core is solid
        assert len(premultiplied_bgra(img)) == 150 * 150 * 4
    assert pill_image("", "", (0, 0, 0), 200) is None
    label = pill_image("Executando:", "x" * 200, (0, 229, 255), 290)
    assert label is not None and label.width <= 290  # long text is shortened, never overflows


def test_orb_waves_follow_the_voice_level() -> None:
    from PIL import ImageChops

    from src.orb import render_orb

    quiet = render_orb(150, "ouvindo", 0.5, level=0.0)
    loud = render_orb(150, "ouvindo", 0.5, level=1.0)
    assert ImageChops.difference(quiet, loud).getbbox() is not None


def test_orb_window_stays_on_screen() -> None:
    from src.status_overlay import WIN_H, WIN_W, clamp_window, text_for

    area = (0, 0, 1366, 728)
    assert clamp_window(5000, 5000, area) == (1366 - WIN_W, 728 - WIN_H)
    assert clamp_window(-300, -300, area) == (0, 0)
    assert text_for("ouvindo", "qualquer") == ("Jarvis ouvindo", "")
    head, tail = text_for("executando", "abre a calculadora")
    assert head == "Executando:" and tail == "abre a calculadora"


def test_indicator_passes_parent_pid_so_orb_dies_with_voice() -> None:
    import os
    from unittest.mock import MagicMock

    ind = StatusIndicator()
    ind.enabled = True
    with patch("subprocess.Popen", return_value=MagicMock()) as popen:
        _REAL_START(ind)
    args = popen.call_args[0][0]
    assert args[args.index("--parent-pid") + 1] == str(os.getpid())
    ind.close()


def test_console_close_stops_running_task_and_orb() -> None:
    import ctypes
    import sys

    if sys.platform != "win32":
        return
    assistant = VoiceAssistant(task_runner=lambda *a: TaskRunResult(exit_code=0, success=True, steps_used=0, summary=""), api_key="k")
    ev = threading.Event()
    assistant._active_runs.add(ev)
    closed: list[bool] = []
    assistant.status.close = lambda: closed.append(True)  # type: ignore[method-assign]
    with patch.object(ctypes.windll.kernel32, "SetConsoleCtrlHandler", return_value=1):
        assistant._install_console_close_handler()
    assert assistant._console_handler(2) is False  # CTRL_CLOSE_EVENT: Windows still ends the process
    assert ev.is_set() and closed == [True]
