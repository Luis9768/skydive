"""Tests for volume control, zoom refinement, computer-fact memory, app aliases and failover."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.genai import errors
from PIL import Image

from src.agent import ComputerUseAgent, RefinedPoint
from src.app_launcher import _find_best_match, find_app_window, normalize_app_name, open_app_or_url_locally
from src.executor import execute_action
from src.memory import EpisodicMemory
from src.models import AgentAction
from src.screen import ScreenFrame, compute_frame_diff, crop_zoom


def _frame_from_image(img: Image.Image) -> ScreenFrame:
    b = BytesIO()
    img.save(b, format="JPEG")
    return ScreenFrame(image_bytes=b.getvalue(), width=img.width, height=img.height, left=0, top=0, raw=img)


# --------------------------------------------------------------------------- volume
def test_set_volume_action_requires_percent_and_dispatches() -> None:
    with pytest.raises(Exception):
        AgentAction(thought="volume", action="set_volume")
    act = AgentAction(thought="volume 25", action="set_volume", volume_percent=25)
    frame = ScreenFrame(image_bytes=b"", width=1, height=1, left=0, top=0)
    with patch("src.executor.set_volume", return_value="Volume ajustado para 25%.") as sv:
        assert "25%" in execute_action(act, frame)
        sv.assert_called_once_with(25)


def test_set_volume_falls_back_to_keys_when_com_fails() -> None:
    import src.system_control as sc

    with (
        patch.object(sc, "_set_volume_com", side_effect=OSError("sem COM")),
        patch.object(sc, "_set_volume_keys") as keys,
    ):
        msg = sc.set_volume(25)
    keys.assert_called_once_with(25)
    assert "teclas" in msg


def test_set_volume_clamps_range() -> None:
    import src.system_control as sc

    with patch.object(sc, "_set_volume_com") as com, patch.object(sc, "get_volume", return_value=100):
        sc.set_volume(150)
    com.assert_called_once_with(100)


# --------------------------------------------------------------------------- zoom refinement
def test_crop_zoom_maps_back_to_screen_coordinates() -> None:
    img = Image.new("RGB", (1000, 500), "white")
    frame = _frame_from_image(img)
    out = crop_zoom(frame, 500, 500, span=200, zoom=2.0)
    assert out is not None
    data, (left_n, top_n, w_n, h_n) = out
    assert Image.open(BytesIO(data)).size == (400, 200)
    assert (round(left_n), round(top_n), round(w_n), round(h_n)) == (400, 400, 200, 200)
    # Corner targets stay inside the screen.
    _, (l2, t2, _, _) = crop_zoom(frame, 0, 1000, span=200)  # type: ignore[misc]
    assert l2 == 0 and round(t2) == 800


def test_should_refine_only_for_small_or_stuck_pointing_actions() -> None:
    small = AgentAction(thought="x", action="click", x=1, y=1, target_label="X", small_target=True)
    big = AgentAction(thought="x", action="click", x=1, y=1, target_label="Botão", small_target=False)
    no_label = AgentAction(thought="x", action="click", x=1, y=1, small_target=True)
    hotkey = AgentAction(thought="x", action="hotkey", keys=["ctrl", "t"], small_target=True)
    assert ComputerUseAgent.should_refine(small, escalate=False)
    assert not ComputerUseAgent.should_refine(big, escalate=False)
    assert ComputerUseAgent.should_refine(big, escalate=True)
    assert not ComputerUseAgent.should_refine(no_label, escalate=True)
    assert not ComputerUseAgent.should_refine(hotkey, escalate=True)


def test_refine_target_moves_point_and_falls_back_when_not_found() -> None:
    agent = ComputerUseAgent(api_key="test-key")
    frame = _frame_from_image(Image.new("RGB", (1000, 1000), "white"))
    action = AgentAction(thought="x", action="click", x=500, y=500, target_label="X", small_target=True)
    with patch.object(agent, "_generate_structured", return_value=RefinedPoint(found=True, x=1000, y=0)):
        refined = agent.refine_target(action, frame)
    # Crop span 220 around 500 -> [390, 610]; (1000, 0) in crop -> (610, 390) on screen.
    assert (refined.x, refined.y) == (610, 390)
    with patch.object(agent, "_generate_structured", return_value=RefinedPoint(found=False)):
        assert agent.refine_target(action, frame) is action
    with patch.object(agent, "_generate_structured", side_effect=RuntimeError("api")):
        assert agent.refine_target(action, frame) is action


# --------------------------------------------------------------------------- failover
def _api_error(code: int) -> errors.APIError:
    return errors.APIError(code, {"error": {"code": code, "message": "x", "status": "X"}})


def test_failover_switches_model_immediately_on_503() -> None:
    agent = ComputerUseAgent(api_key="test-key")
    good = AgentAction(thought="ok", action="wait")
    calls: list[str] = []

    def fake_generate(model: str, contents: Any, config: Any) -> Any:
        calls.append(model)
        if len(calls) == 1:
            raise _api_error(503)
        return SimpleNamespace(parsed=good, text=None)

    agent.client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))  # type: ignore[assignment]
    result = agent._generate_structured(["m1", "m2", "m3"], ["p"], AgentAction, None)
    assert result is good
    assert calls == ["m1", "m2"]  # no retry of the failing model


def test_failover_400_retries_same_model_without_thinking_once() -> None:
    agent = ComputerUseAgent(api_key="test-key")
    good = AgentAction(thought="ok", action="wait")
    seen: list[tuple[str, bool]] = []

    def fake_generate(model: str, contents: Any, config: Any) -> Any:
        seen.append((model, config.thinking_config is not None))
        if config.thinking_config is not None:
            raise _api_error(400)
        return SimpleNamespace(parsed=good, text=None)

    agent.client = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate))  # type: ignore[assignment]
    assert agent._generate_structured(["m1", "m2"], ["p"], AgentAction, None) is good
    assert seen == [("m1", True), ("m1", False)]


def test_failover_checks_abort_between_attempts() -> None:
    from src.executor import EmergencyAbortError

    agent = ComputerUseAgent(api_key="test-key")
    agent.client = SimpleNamespace(  # type: ignore[assignment]
        models=SimpleNamespace(generate_content=MagicMock(side_effect=_api_error(503)))
    )
    calls = {"n": 0}

    def abort_on_second() -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise EmergencyAbortError("cancelado")

    with pytest.raises(EmergencyAbortError):
        agent._generate_structured(["m1", "m2", "m3"], ["p"], AgentAction, None, abort_on_second)


def test_learned_facts_only_recorded_for_executed_steps() -> None:
    agent = ComputerUseAgent(api_key="test-key")
    a = AgentAction(thought="x", action="wait", learned_fact="Excel abre pelo atalho da Área de Trabalho")
    agent.record_step(1, a, executed=False)
    assert agent.learned_facts == []
    agent.record_step(2, a, executed=True)
    agent.record_step(3, a, executed=True)
    assert agent.learned_facts == ["Excel abre pelo atalho da Área de Trabalho"]
    agent.reset()
    assert agent.learned_facts == [] and agent.history == []


# --------------------------------------------------------------------------- memory
def test_computer_facts_dedupe_and_retrieve(tmp_path: Path) -> None:
    mem = EpisodicMemory(db_path=tmp_path / "m.db")
    assert mem.save_facts(["O VonixPhone abre pelo atalho da Área de Trabalho"], "abrir vonix") == 1
    assert mem.save_facts(["o vonixphone ABRE pelo atalho da area de trabalho"], "x") == 0  # dedupe
    mem.save_facts(["No Chrome, o perfil Pessoal é o segundo da lista"], "chrome perfil")
    assert mem.retrieve_facts("Abrir o VonixPhone agora") == ["o vonixphone ABRE pelo atalho da area de trabalho"]
    assert any("Pessoal" in f for f in mem.retrieve_facts("perfil pessoal no chrome"))
    assert mem.retrieve_facts("calculadora") == []
    assert len(mem.top_facts()) == 2


def test_episode_retrieval_is_accent_insensitive(tmp_path: Path) -> None:
    mem = EpisodicMemory(db_path=tmp_path / "m.db")
    mem.save_episode("Abrir configurações de vídeo", "ok")
    assert mem.retrieve_relevant("configuracoes do video")


def test_app_alias_memory_roundtrip(tmp_path: Path) -> None:
    mem = EpisodicMemory(db_path=tmp_path / "m.db")
    mem.remember_app("Vonix Fone", "VonixPhone", r"C:\x\VonixPhone.lnk", "shortcut")
    assert mem.lookup_app("vonix fone") == ("VonixPhone", r"C:\x\VonixPhone.lnk", "shortcut")
    mem.forget_app("Vonix Fone")
    assert mem.lookup_app("vonix fone") is None


def test_open_app_uses_and_learns_aliases(tmp_path: Path) -> None:
    shortcut = tmp_path / "VonixPhone.lnk"
    shortcut.write_text("x")
    with (
        patch("src.app_launcher.find_app_window", return_value=None),
        patch("src.app_launcher.platform.system", return_value="Windows"),
        patch(
            "src.app_launcher._scan_shortcuts",
            return_value=[("VonixPhone", normalize_app_name("VonixPhone"), shortcut)],
        ) as scan,
        patch("src.app_launcher.os.startfile", create=True) as start,
    ):
        assert "VonixPhone" in open_app_or_url_locally("Vonix Fone")
        scan.reset_mock()
        msg = open_app_or_url_locally("vonix fone")
        assert "memória" in msg
        scan.assert_not_called()  # learned alias skipped the scan
        assert start.call_count == 2


# --------------------------------------------------------------------------- matching
def test_short_shortcut_names_do_not_match_everything() -> None:
    cands = [("Go", "go", "p1"), ("Google Chrome", "googlechrome", "p2")]
    assert _find_best_match(normalize_app_name("abrir o algoritmo"), cands, "abrir o algoritmo") is None
    hit = _find_best_match(normalize_app_name("google chrome"), cands, "google chrome")
    assert hit is not None and hit[0] == "Google Chrome"


def test_find_app_window_ignores_browser_tab_titles() -> None:
    chrome_tab = SimpleNamespace(title="Como usar Excel - YouTube - Google Chrome", _hWnd=1)
    excel = SimpleNamespace(title="Pasta1 - Excel", _hWnd=2)
    procs = {1: "chrome.exe", 2: "EXCEL.EXE"}
    with (
        patch("src.window._usable_windows", return_value=[chrome_tab]),
        patch("src.window._get_process_name_for_hwnd", side_effect=lambda h: procs[h]),
    ):
        assert find_app_window("Excel") is None
    with (
        patch("src.window._usable_windows", return_value=[chrome_tab, excel]),
        patch("src.window._get_process_name_for_hwnd", side_effect=lambda h: procs[h]),
    ):
        assert find_app_window("Excel") is excel


# --------------------------------------------------------------------------- screen
def test_thumb_diff_matches_decode_diff() -> None:
    from src.screen import _make_thumb

    a = Image.new("RGB", (320, 180), "black")
    b = Image.new("RGB", (320, 180), "white")
    fa, fb = _frame_from_image(a), _frame_from_image(b)
    fa_t = ScreenFrame(fa.image_bytes, 320, 180, 0, 0, raw=a, thumb=_make_thumb(a))
    fb_t = ScreenFrame(fb.image_bytes, 320, 180, 0, 0, raw=b, thumb=_make_thumb(b))
    assert compute_frame_diff(fa_t, fb_t) > 95.0
    assert compute_frame_diff(fa_t, fa_t) == 0.0


# --------------------------------------------------------------------------- UI Automation
def test_element_id_action_validates_without_coordinates() -> None:
    act = AgentAction(thought="x", action="click", element_id=3)
    assert act.x is None and act.element_id == 3
    with pytest.raises(Exception):
        AgentAction(thought="x", action="click")


def test_resolve_element_uses_exact_center() -> None:
    from src.main import _resolve_element
    from src.ui_tree import UIElement

    frame = ScreenFrame(image_bytes=b"", width=1001, height=501, left=0, top=0)
    el = UIElement(element_id=7, name="Enviar", control_type="Botão", left=490, top=240, right=510, bottom=260)
    act = AgentAction(thought="x", action="click", element_id=7)
    out = _resolve_element(act, {7: el}, frame)
    assert out is not None and (out.x, out.y) == (500, 500) and out.target_label == "Enviar"
    assert _resolve_element(AgentAction(thought="x", action="click", element_id=99), {7: el}, frame) is None
    fallback = AgentAction(thought="x", action="click", element_id=99, x=10, y=20)
    assert _resolve_element(fallback, {7: el}, frame) is fallback
    plain = AgentAction(thought="x", action="wait")
    assert _resolve_element(plain, {}, frame) is plain


def test_element_clicks_skip_zoom_refinement() -> None:
    act = AgentAction(thought="x", action="click", element_id=1, x=1, y=1, target_label="X", small_target=True)
    assert not ComputerUseAgent.should_refine(act, escalate=True)


def test_format_elements_normalizes_and_flags() -> None:
    from src.ui_tree import UIElement, format_elements

    els = [
        UIElement(1, "Um", "Botão", 0, 0, 100, 100, enabled=True, focused=True),
        UIElement(2, "", "Campo de texto", 900, 400, 1000, 500, enabled=False),
        UIElement(3, "Fora", "Botão", 5000, 5000, 5010, 5010),  # off-screen -> dropped
    ]
    text = format_elements(els, 1001, 1001)
    assert "[1] Botão 'Um' (50,50) [foco]" in text
    assert "[2] Campo de texto (950,450) [desabilitado]" in text
    assert "[3]" not in text


def test_read_window_elements_never_raises() -> None:
    from src.ui_tree import read_window_elements

    assert read_window_elements(None) == []
    with patch("src.ui_tree._read_tree", side_effect=OSError("boom")):
        assert read_window_elements(12345) == []


def test_run_loop_clicks_element_center() -> None:
    import src.main as main_mod
    from src.ui_tree import UIElement

    frame = ScreenFrame(image_bytes=b"x", width=1001, height=1001, left=0, top=0)
    el = UIElement(element_id=4, name="Mais", control_type="Botão", left=490, top=490, right=510, bottom=510)
    agent = MagicMock()
    agent.scratchpad = []
    agent.learned_facts = []
    agent.should_refine.return_value = False
    agent.next_action.side_effect = [
        AgentAction(thought="clicar Mais", action="click", element_id=4),
        AgentAction(thought="ok", action="done", summary="ok"),
    ]
    executed: list[AgentAction] = []
    with (
        patch.object(main_mod, "ComputerUseAgent", return_value=agent),
        patch.object(main_mod, "EpisodicMemory"),
        patch.object(main_mod, "EmergencyStopMonitor") as mon,
        patch.object(main_mod, "capture_primary_screen", return_value=frame),
        patch.object(main_mod, "compute_frame_diff", return_value=5.0),
        patch.object(main_mod, "get_active_window_title", return_value="W"),
        patch.object(main_mod, "format_window_context", return_value=""),
        patch.object(main_mod, "_adaptive_wait_for_settle", return_value=frame),
        patch.object(main_mod, "read_window_elements", return_value=[el]),
        patch.object(main_mod, "execute_action", side_effect=lambda a, *x, **k: executed.append(a) or "ok"),
    ):
        mon.return_value.__enter__.return_value.check = lambda: None
        main_mod.run_loop(goal="g", max_steps=3, model="m", delay=0.0, confirm_each_step=False)
    assert len(executed) == 1 and (executed[0].x, executed[0].y) == (500, 500)
    assert "[4] Botão 'Mais'" in agent.next_action.call_args_list[0].kwargs["ui_elements"]


def test_request_timeout_never_below_api_minimum() -> None:
    """The API answers 400 'Minimum allowed deadline is 10s' below 10s (broke every call)."""
    import src.agent as ag

    with patch.object(ag.genai, "Client") as client_cls:
        ag.ComputerUseAgent.create_client(api_key="k", request_timeout_ms=8_000)
        opts = client_cls.call_args.kwargs["http_options"]
        timeout = opts.timeout if hasattr(opts, "timeout") else opts["timeout"]
        assert timeout >= 10_000


def test_scroll_small_values_are_wheel_notches() -> None:
    from src.executor import wheel_units

    assert wheel_units(-5) == -600  # was sent raw: 5/120 of a notch ("barely moves")
    assert wheel_units(None) == -7 * 120
    assert wheel_units(3) == 360
    assert wheel_units(-400) == -400  # legacy raw values untouched
    assert AgentAction(thought="x", action="scroll").scroll_amount == -7


def test_agent_sticks_to_fallback_that_worked() -> None:
    import src.agent as ag

    calls: list[str] = []

    def fake_generate(model: str, contents: Any, config: Any) -> Any:
        calls.append(model)
        if model == "primary":
            raise ag.errors.APIError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
        return SimpleNamespace(parsed=AgentAction(thought="ok", action="wait"), text=None)

    client = MagicMock()
    client.models.generate_content.side_effect = fake_generate
    agent = ag.ComputerUseAgent(model="primary", client=client)
    frame = ScreenFrame(image_bytes=b"x", width=10, height=10, left=0, top=0)
    with patch.object(ag, "FALLBACK_MODELS", ("backup",)):
        agent.next_action(goal="g", frame=frame, step_number=1, max_steps=5)
        agent.next_action(goal="g", frame=frame, step_number=2, max_steps=5)
    assert calls == ["primary", "backup", "backup"]


def test_resolve_two_chrome_profiles_by_name_side_and_other() -> None:
    import src.window as win

    a = SimpleNamespace(title="(52) WhatsApp - Google Chrome", _hWnd=1)
    b = SimpleNamespace(title="Receitas - YouTube - Google Chrome", _hWnd=2)
    term = SimpleNamespace(title="Terminal", _hWnd=3)
    profiles = {1: "Pessoal", 2: "Trabalho (empresa.com)"}
    taskbar = {"Trabalho (empresa.com) - Chrome - 1 executando": 688, "Pessoal - Chrome - 1 executando": 737}
    with (
        patch.object(win, "window_profile", side_effect=lambda h: profiles.get(h)),
        patch.object(win, "_get_process_name_for_hwnd", side_effect=lambda h: "chrome.exe" if h in (1, 2) else "wt.exe"),
        patch.object(win, "_taskbar_x_by_name", return_value=taskbar),
        patch.object(win, "get_foreground_hwnd", return_value=1),
    ):
        wins = [a, b, term]
        assert win._resolve_natural("Chrome do Pessoal", wins) is a
        assert win._resolve_natural("chrome da empresa", wins) is b
        assert win._resolve_natural("Google Chrome à esquerda", wins) is b
        assert win._resolve_natural("chrome da direita", wins) is a
        assert win._resolve_natural("vai pro outro Chrome", wins) is b  # foreground is a
        assert win._resolve_natural("Chrome do Pedro", wins) is None
