"""Phase 1 regression tests: no stdin in voice mode, per-run cancel, Live API protocol.

Everything is mocked: no real mouse/keyboard, no network, no microphone, and no writes
to the user's real `.skydive_memory.db`.
"""

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Callable, Optional
from unittest.mock import MagicMock, patch

import pytest

import src.main as main_mod
from src.executor import EmergencyAbortError, EmergencyStopMonitor
from src.models import AgentAction, TaskRunResult
from src.screen import ScreenFrame
from src.voice import ConfirmationGate, VoiceAssistant


# ---------------------------------------------------------------------------
# run_loop: confirmation goes through the injected callback, never Confirm.ask
# ---------------------------------------------------------------------------

class _FakeMonitor:
    def __init__(self, external_cancel: Optional[threading.Event] = None, **_: Any) -> None:
        self._cancel = external_cancel

    def __enter__(self) -> "_FakeMonitor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def check(self) -> None:
        if self._cancel is not None and self._cancel.is_set():
            raise EmergencyAbortError("cancelado")


def _make_fake_agent(actions: list[AgentAction]) -> MagicMock:
    agent = MagicMock()
    agent.next_action.side_effect = actions
    agent.scratchpad = []
    agent.learned_facts = []
    agent.should_refine.return_value = False
    return agent


def _run_loop_mocked(
    actions: list[AgentAction],
    confirm_callback: Callable[..., bool],
    confirm_each_step: bool = False,
) -> tuple[TaskRunResult, MagicMock]:
    frame = ScreenFrame(image_bytes=b"x", width=1920, height=1080, left=0, top=0)
    agent = _make_fake_agent(actions)
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory") as mem_cls,
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=frame),
        patch.object(main_mod, "compute_frame_diff", return_value=50.0),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "_adaptive_wait_for_settle", return_value=frame),
        patch.object(main_mod, "execute_action", return_value="ok") as exec_mock,
        patch.object(main_mod.Confirm, "ask", side_effect=AssertionError("stdin usado!")),
    ):
        mem_cls.return_value.retrieve_relevant.return_value = []
        result = main_mod.run_loop(
            goal="enviar mensagem",
            max_steps=5,
            model="m",
            delay=0.0,
            confirm_each_step=confirm_each_step,
            confirm_callback=confirm_callback,
        )
    return result, exec_mock


def test_run_loop_irreversible_refused_stops_task_without_stdin() -> None:
    send = AgentAction(thought="Enviar", action="click", x=10, y=10, is_irreversible=True)
    calls: list[str] = []

    def refuse(action: AgentAction, desc: str, monitor: Any) -> bool:
        calls.append(desc)
        return False

    result, exec_mock = _run_loop_mocked([send], refuse)
    assert calls and "click" in calls[0]
    exec_mock.assert_not_called()
    assert result.success is False
    assert "NÃO confirmada" in result.summary


def test_run_loop_irreversible_approved_executes_without_stdin() -> None:
    send = AgentAction(thought="Enviar", action="click", x=10, y=10, is_irreversible=True)
    done = AgentAction(thought="Pronto", action="done", summary="Mensagem enviada")
    result, exec_mock = _run_loop_mocked([send, done], lambda *a: True)
    exec_mock.assert_called_once()
    assert result.success is True


def test_run_loop_confirm_each_step_skip_keeps_running() -> None:
    step = AgentAction(thought="Rolar", action="scroll")
    done = AgentAction(thought="Pronto", action="done", summary="ok")
    answers = iter([False, True])
    result, exec_mock = _run_loop_mocked(
        [step, done], lambda *a: next(answers), confirm_each_step=True
    )
    exec_mock.assert_not_called()
    assert result.success is True


# ---------------------------------------------------------------------------
# ConfirmationGate
# ---------------------------------------------------------------------------

def _irreversible() -> AgentAction:
    return AgentAction(thought="Enviar", action="click", x=1, y=1, is_irreversible=True)


def test_confirmation_gate_approve_from_other_thread() -> None:
    gate = ConfirmationGate(timeout=3.0, notify=False)
    monitor = EmergencyStopMonitor()

    def approve_later() -> None:
        for _ in range(100):
            if gate.pending_description:
                gate.resolve(True)
                return
            time.sleep(0.01)

    t = threading.Thread(target=approve_later)
    t.start()
    assert gate.request(_irreversible(), "clicar Enviar", monitor) is True
    t.join()
    assert gate.pending_description is None


def test_confirmation_gate_timeout_refuses_and_resolve_without_pending() -> None:
    gate = ConfirmationGate(timeout=0.2, notify=False)
    assert gate.request(_irreversible(), "x", EmergencyStopMonitor()) is False
    assert gate.resolve(True) is None


def test_confirmation_gate_aborts_on_cancel_event() -> None:
    gate = ConfirmationGate(timeout=5.0, notify=False)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(EmergencyAbortError):
        gate.request(_irreversible(), "x", EmergencyStopMonitor(external_cancel=cancel))


# ---------------------------------------------------------------------------
# Live API session protocol with a fake session
# ---------------------------------------------------------------------------

def _call(call_id: str, name: str, **args: Any) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, name=name, args=args)


def _tool_msg(*calls: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(tool_call=SimpleNamespace(function_calls=list(calls)))


class _EndOfScript(Exception):
    pass


class _FakeSession:
    def __init__(self, script: list[Any]) -> None:
        self.script = script
        self.sent: list[Any] = []
        self._served = False

    async def send_realtime_input(self, **_: Any) -> None:
        return None

    async def send_tool_response(self, function_responses: list[Any]) -> None:
        self.sent.extend(function_responses)

    def sent_ids(self) -> list[str]:
        return [r.id for r in self.sent]

    def by_id(self, call_id: str) -> Any:
        return next(r for r in self.sent if r.id == call_id)

    async def receive(self):  # type: ignore[no-untyped-def]
        if self._served:
            raise _EndOfScript()
        self._served = True
        for item in self.script:
            if callable(item):
                await item(self)
            else:
                yield item


def _wait_until(pred: Callable[[_FakeSession], bool], timeout: float = 3.0):
    async def _waiter(session: _FakeSession) -> None:
        deadline = time.monotonic() + timeout
        while not pred(session):
            if time.monotonic() > deadline:
                raise AssertionError(f"Condição não atingida. Enviados: {session.sent_ids()}")
            await asyncio.sleep(0.01)

    return _waiter


def _run_fake_session(assistant: VoiceAssistant, session: _FakeSession) -> None:
    @asynccontextmanager
    async def _connect(**_: Any):
        yield session

    assistant.client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))

    async def _main() -> None:
        with pytest.raises(_EndOfScript):
            await assistant._run_session(asyncio.Queue())

    asyncio.run(_main())


def test_voice_protocol_fast_lane_stop_drain_and_unknown_tool() -> None:
    started = threading.Event()
    run_events: list[threading.Event] = []

    def runner(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
        run_events.append(cancel_event)
        started.set()
        cancel_event.wait(5)
        return TaskRunResult(exit_code=130, success=False, steps_used=1, summary="Interrompido")

    assistant = VoiceAssistant(task_runner=runner, api_key="test-key")

    async def _wait_started(_: _FakeSession) -> None:
        await asyncio.to_thread(started.wait, 3)

    session = _FakeSession(
        [
            _tool_msg(
                _call("v1", "execute_computer_task", goal="clicar no perfil"),
                _call("v2", "execute_computer_task", goal="abrir conversa"),
            ),
            _wait_started,
            # A quick command in a new message is NOT stuck behind the 120s visual task.
            _tool_msg(_call("q1", "quick_action", action="hotkey", keys=["ctrl", "t"])),
            _wait_until(lambda s: "q1" in s.sent_ids()),
            _tool_msg(_call("s1", "stop_current_task")),
            _wait_until(lambda s: {"s1", "v1", "v2"} <= set(s.sent_ids())),
            _tool_msg(_call("u1", "tool_que_nao_existe")),
            _tool_msg(_call("c1", "confirm_pending_action", approve=True)),
            _wait_until(lambda s: {"u1", "c1"} <= set(s.sent_ids())),
        ]
    )
    with patch("src.voice.execute_action", return_value="Atalho executado: ctrl+t."):
        _run_fake_session(assistant, session)

    ids = session.sent_ids()
    assert ids.index("q1") < ids.index("v1"), "comando rápido ficou preso atrás da tarefa visual"
    assert session.by_id("q1").response["ok"] is True
    assert session.by_id("s1").response["ok"] is True
    assert session.by_id("v1").response["ok"] is False
    # Stopped run = cancellation (SILENT), never a failure the model would retry.
    assert session.by_id("v1").response.get("cancelled") is True
    assert session.by_id("v2").response.get("cancelled") is True
    assert session.by_id("u1").response["ok"] is False
    assert session.by_id("c1").response["ok"] is False  # nothing pending
    # Every call got exactly one response.
    assert sorted(ids) == sorted({"v1", "v2", "q1", "s1", "u1", "c1"})
    # The run used its own fresh cancel event, which was set.
    assert len(run_events) == 1 and run_events[0].is_set()


def test_voice_protocol_server_cancellation_is_targeted_and_not_answered() -> None:
    started = threading.Event()
    run_events: list[threading.Event] = []

    def runner(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
        run_events.append(cancel_event)
        started.set()
        cancel_event.wait(5)
        return TaskRunResult(exit_code=130, success=False, steps_used=1, summary="Interrompido")

    assistant = VoiceAssistant(task_runner=runner, api_key="test-key")

    async def _wait_started(_: _FakeSession) -> None:
        await asyncio.to_thread(started.wait, 3)

    async def _wait_run_finished(_: _FakeSession) -> None:
        deadline = time.monotonic() + 3
        while assistant._active_runs and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    session = _FakeSession(
        [
            _tool_msg(_call("v1", "execute_computer_task", goal="tarefa longa")),
            _wait_started,
            SimpleNamespace(tool_call_cancellation=SimpleNamespace(ids=["v1"])),
            _wait_run_finished,
            _tool_msg(_call("q1", "quick_action", action="hotkey", keys=["f5"])),
            _wait_until(lambda s: "q1" in s.sent_ids()),
        ]
    )
    with patch("src.voice.execute_action", return_value="ok"):
        _run_fake_session(assistant, session)

    assert run_events[0].is_set()
    assert "v1" not in session.sent_ids()  # server-cancelled ids are never answered
    assert session.by_id("q1").response["ok"] is True


def test_voice_confirmation_resolved_by_voice_tool() -> None:
    def runner(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
        monitor = EmergencyStopMonitor(external_cancel=cancel_event)
        approved = confirm(_irreversible(), "clicar em Enviar", monitor)
        return TaskRunResult(
            exit_code=0 if approved else 1, success=approved, steps_used=1, summary=str(approved)
        )

    assistant = VoiceAssistant(task_runner=runner, api_key="test-key")
    assistant.confirm_gate.notify = False

    async def _wait_pending(_: _FakeSession) -> None:
        deadline = time.monotonic() + 3
        while assistant.confirm_gate.pending_description is None:
            if time.monotonic() > deadline:
                raise AssertionError("confirmação não ficou pendente")
            await asyncio.sleep(0.01)

    session = _FakeSession(
        [
            _tool_msg(_call("v1", "execute_computer_task", goal="enviar mensagem")),
            _wait_pending,
            _tool_msg(_call("c1", "confirm_pending_action", approve=True)),
            _wait_until(lambda s: {"v1", "c1"} <= set(s.sent_ids())),
        ]
    )
    _run_fake_session(assistant, session)
    assert session.by_id("c1").response["ok"] is True
    assert session.by_id("v1").response["ok"] is True


# ---------------------------------------------------------------------------
# Actuation lock, stale screenshot, CLI behaviour, NON_BLOCKING declaration
# ---------------------------------------------------------------------------

def test_busy_actuation_lock_gives_up_without_acting() -> None:
    from src.executor import ACTUATION_LOCK, ActuationBusyError, execute_action

    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with ACTUATION_LOCK:
            held.set()
            release.wait(3)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(2)
    try:
        action = AgentAction(thought="Fechar aba", action="hotkey", keys=["ctrl", "w"])
        frame = ScreenFrame(image_bytes=b"", width=1920, height=1080, left=0, top=0)
        with patch("src.executor.pyautogui.hotkey") as mock_hotkey:
            with pytest.raises(ActuationBusyError):
                execute_action(action, frame, lock_timeout=0.1)
            release.set()
            t.join()
            time.sleep(0.05)
            mock_hotkey.assert_not_called()  # never fires late
    finally:
        release.set()
        t.join()


def test_wait_action_does_not_hold_actuation_lock() -> None:
    from src.executor import ACTUATION_LOCK, execute_action

    action = AgentAction(thought="Esperar", action="wait", wait_seconds=0.3)
    frame = ScreenFrame(image_bytes=b"", width=1920, height=1080, left=0, top=0)
    acquired: list[bool] = []

    def try_lock() -> None:
        time.sleep(0.1)
        ok = ACTUATION_LOCK.acquire(timeout=0.05)
        acquired.append(ok)
        if ok:
            ACTUATION_LOCK.release()

    t = threading.Thread(target=try_lock)
    t.start()
    execute_action(action, frame)
    t.join()
    assert acquired == [True]


def test_run_loop_recaptures_screen_after_external_actuation() -> None:
    from src import executor as executor_mod

    step = AgentAction(thought="Rolar", action="scroll")
    done = AgentAction(thought="Pronto", action="done", summary="ok")
    frame = ScreenFrame(image_bytes=b"x", width=1920, height=1080, left=0, top=0)
    agent = _make_fake_agent([step, done])

    def fake_execute(*_: Any, **__: Any) -> str:
        return "ok"

    def settle_and_external_command(**_: Any) -> ScreenFrame:
        # Simulate an instant voice command (e.g. Ctrl+T) between two visual steps.
        with executor_mod.actuation():
            pass
        return frame

    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory") as mem_cls,
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=frame) as cap,
        patch.object(main_mod, "compute_frame_diff", return_value=50.0),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "_adaptive_wait_for_settle", side_effect=settle_and_external_command),
        patch.object(main_mod, "execute_action", side_effect=fake_execute),
    ):
        mem_cls.return_value.retrieve_relevant.return_value = []
        main_mod.run_loop(goal="g", max_steps=3, model="m", delay=0.0, confirm_each_step=False)
    # Step 1 capture + step 2 recapture (cached frame was invalidated).
    assert cap.call_count == 2


def test_cli_refused_irreversible_keeps_original_skip_behaviour() -> None:
    send = AgentAction(thought="Enviar", action="click", x=10, y=10, is_irreversible=True)
    done = AgentAction(thought="Pronto", action="done", summary="ok")
    frame = ScreenFrame(image_bytes=b"x", width=1920, height=1080, left=0, top=0)
    agent = _make_fake_agent([send, done])
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory") as mem_cls,
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=frame),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "execute_action") as exec_mock,
        patch.object(main_mod.Confirm, "ask", return_value=False) as ask,
    ):
        mem_cls.return_value.retrieve_relevant.return_value = []
        result = main_mod.run_loop(goal="g", max_steps=3, model="m", delay=0.0, confirm_each_step=False)
    ask.assert_called_once()
    exec_mock.assert_not_called()
    assert result.success is True  # skipped, then continued to 'done'


def test_execute_computer_task_declared_non_blocking() -> None:
    from google.genai import types

    from src.voice import _build_tools

    decls = {d.name: d for d in _build_tools()[0].function_declarations}
    assert decls["execute_computer_task"].behavior == types.Behavior.NON_BLOCKING
    assert "confirm_pending_action" in decls


def test_run_loop_drops_action_if_screen_changed_while_model_was_thinking() -> None:
    from src import executor as executor_mod

    click = AgentAction(thought="Clicar", action="click", x=500, y=500)
    done = AgentAction(thought="Pronto", action="done", summary="ok")
    frame = ScreenFrame(image_bytes=b"x", width=1920, height=1080, left=0, top=0)
    agent = MagicMock()
    agent.scratchpad = []
    agent.learned_facts = []
    agent.should_refine.return_value = False
    plans = iter([click, done])

    def next_action(**_: Any) -> AgentAction:
        act = next(plans)
        if act is click:
            with executor_mod.actuation():  # instant voice command lands mid-inference
                pass
        return act

    agent.next_action.side_effect = next_action
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory") as mem_cls,
        patch.object(main_mod, "EmergencyStopMonitor", _FakeMonitor),
        patch.object(main_mod, "capture_primary_screen", return_value=frame),
        patch.object(main_mod, "get_active_window_title", return_value="Win"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "execute_action") as exec_mock,
    ):
        mem_cls.return_value.retrieve_relevant.return_value = []
        result = main_mod.run_loop(goal="g", max_steps=3, model="m", delay=0.0, confirm_each_step=False)
    exec_mock.assert_not_called()
    assert result.success is True
