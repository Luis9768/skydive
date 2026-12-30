"""Internet drops: Jarvis waits for the connection and comes back by itself, keeping the
voice model and the conversation (resumption handle)."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

import src.voice as voice
from src.models import TaskRunResult
from src.voice import VoiceAssistant
from tests.test_phase1_voice_stability import _FakeSession


def _runner(*_: Any) -> TaskRunResult:
    return TaskRunResult(exit_code=0, success=True, steps_used=1, summary="ok")


class _FakeMonitor:
    def __init__(self, **_: Any) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


@pytest.fixture
def offline_world(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """run() without microphone, hotkeys or network; `net` scripts what internet_ok returns."""
    monkeypatch.setattr(voice.sd, "InputStream", lambda **_: nullcontext())
    monkeypatch.setattr(voice.sd, "query_devices", lambda **_: {"name": "fake"})
    monkeypatch.setattr(voice, "EmergencyStopMonitor", _FakeMonitor)
    monkeypatch.setattr(voice, "prewarm_caches", lambda: None)
    monkeypatch.setattr(voice, "NET_WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(VoiceAssistant, "_install_console_close_handler", lambda self: None)
    net: list[bool] = []

    async def _internet_ok() -> bool:
        return net.pop(0) if net else True

    monkeypatch.setattr(voice, "internet_ok", _internet_ok)
    return net


def _assistant() -> VoiceAssistant:
    a = VoiceAssistant(task_runner=_runner, api_key="k", speak_replies=False, show_status=False, stream_screen=False)
    a._session_handle = "conversa-123"
    return a


def test_internet_drop_keeps_model_and_conversation_and_comes_back(offline_world: list[bool]) -> None:
    a = _assistant()
    model = a.voice_model
    sessions: list[str] = []

    async def _session(_: Any) -> None:
        sessions.append(a._session_handle or "")
        if len(sessions) == 1:
            a._connected = True
            raise ConnectionError("Sem internet.")
        a._stop_event.set()  # second session = back online: end the test

    a._run_session = _session  # type: ignore[method-assign]
    offline_world.extend([False, False, False, True])  # down for a while, then back
    asyncio.run(a.run())
    assert sessions == ["conversa-123", "conversa-123"]
    assert a.voice_model == model and a._connect_failures == 0


def test_offline_connect_failures_never_switch_to_the_backup_model(offline_world: list[bool]) -> None:
    a = _assistant()
    model = a.voice_model
    calls = {"n": 0}

    async def _session(_: Any) -> None:
        calls["n"] += 1
        if calls["n"] <= 5:  # starting Jarvis with no internet: every connect fails
            raise OSError("getaddrinfo failed")
        a._stop_event.set()

    a._run_session = _session  # type: ignore[method-assign]
    offline_world.extend([False, True] * 5)  # each failure: offline, then it comes back
    asyncio.run(a.run())
    assert calls["n"] == 6
    assert a.voice_model == model and a._session_handle == "conversa-123" and a._connect_failures == 0


def test_real_errors_with_internet_up_still_use_the_old_recovery(offline_world: list[bool]) -> None:
    a = _assistant()
    calls = {"n": 0}

    async def _session(_: Any) -> None:
        calls["n"] += 1
        if calls["n"] <= 3:
            raise RuntimeError("modelo indisponível")
        a._stop_event.set()

    a._run_session = _session  # type: ignore[method-assign]
    asyncio.run(a.run())
    assert a.voice_model == voice.FALLBACK_VOICE_MODEL  # internet fine: the model is the problem


def test_session_notices_a_silent_drop_in_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice, "NET_WATCH_INTERVAL_SECONDS", 0.02)
    answers = [True, False, False]

    async def _internet_ok() -> bool:
        return answers.pop(0) if answers else False

    monkeypatch.setattr(voice, "internet_ok", _internet_ok)
    a = VoiceAssistant(task_runner=_runner, api_key="k", show_status=False, stream_screen=False)

    async def _silent(_: _FakeSession) -> None:
        await asyncio.sleep(5)  # socket open, nothing arrives (Wi-Fi dropped)

    session = _FakeSession([_silent])
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _connect(**_: Any):  # noqa: ANN202
        yield session

    a.client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))
    with pytest.raises(ConnectionError, match="Sem internet"):
        asyncio.run(asyncio.wait_for(a._run_session(asyncio.Queue()), 2))


def test_watcher_never_fires_where_the_probe_never_worked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Behind a proxy the direct probe may always fail: never kill a healthy session for it."""
    monkeypatch.setattr(voice, "NET_WATCH_INTERVAL_SECONDS", 0.02)

    async def _never() -> bool:
        return False

    monkeypatch.setattr(voice, "internet_ok", _never)
    a = VoiceAssistant(task_runner=_runner, api_key="k", show_status=False, stream_screen=False)

    async def _short_silence(_: _FakeSession) -> None:
        await asyncio.sleep(0.3)

    session = _FakeSession([_short_silence])
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _connect(**_: Any):  # noqa: ANN202
        yield session

    a.client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect)))
    with pytest.raises(ConnectionError) as err:  # the script ending, not the watcher
        asyncio.run(asyncio.wait_for(a._run_session(asyncio.Queue()), 2))
    assert "Sem internet" not in str(err.value)


def test_visual_time_limit_stops_a_task_going_in_circles() -> None:
    import threading
    import time as _time

    def _circles(goal: str, cancel_event: threading.Event, confirm: Any) -> TaskRunResult:
        cancel_event.wait(5)  # would run 5 s; the limit stops it first
        return TaskRunResult(exit_code=130, success=False, steps_used=9, summary="Interrompido.")

    a = VoiceAssistant(task_runner=_circles, api_key="k", show_status=False, stream_screen=False)
    from src.voice import _CallBatch

    started = _time.monotonic()
    payload = asyncio.run(a._run_visual_task("clicar", _CallBatch([]), asyncio.Lock(), None, time_limit=0.3))
    assert _time.monotonic() - started < 2
    assert payload["ok"] is False and "cancelled" not in payload and "Parei depois de" in str(payload["summary"])
