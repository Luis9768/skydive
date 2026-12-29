"""CLI entrypoint for the local Gemini Computer Use agent."""

import argparse
import asyncio
import logging
from pathlib import Path
import sys
import threading
import time
from typing import Callable, Optional

# Enable Windows Per-Monitor DPI awareness before importing PyAutoGUI / mss.
from src.window import (
    enable_dpi_awareness,
    format_window_context,
    get_active_window_title,
    get_foreground_hwnd,
)

enable_dpi_awareness()

import pyautogui  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.markup import escape  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.prompt import Confirm, Prompt  # noqa: E402

from src.agent import ComputerUseAgent, DEFAULT_MODEL  # noqa: E402
from src.executor import (  # noqa: E402
    DEFAULT_MOVE_DURATION,
    EmergencyAbortError,
    EmergencyStopMonitor,
    InvalidKeyError,
    StaleScreenError,
    actuation_sequence,
    unpark_cursor_from_corner,
    execute_action,
    format_action_summary,
)
from src import telemetry  # noqa: E402
from src.memory import EpisodicMemory  # noqa: E402
from src.models import AgentAction, TaskRunResult  # noqa: E402
from src.screen import ScreenFrame, capture_primary_screen, compute_frame_diff, region_diff  # noqa: E402
from src.ui_tree import UIElement, format_elements, read_window_elements  # noqa: E402

console = Console()

# (action, human-readable description, monitor) -> approved?
# Implementations may call monitor.check() while waiting so Ctrl+Shift+Q / voice cancel still abort.
# Actions that legitimately may not change the screen (must not count as stagnation).
MAX_API_FAILURES = 5  # Google overload spikes are short; ~20s of patience before giving up
NO_VISUAL_EFFECT_ACTIONS = {"wait", "set_volume", "set_mute"}

ConfirmCallback = Callable[[AgentAction, str, EmergencyStopMonitor], bool]


def _cli_confirm(action: AgentAction, action_desc: str, monitor: EmergencyStopMonitor) -> bool:
    """Interactive terminal confirmation (CLI mode only; never used by the voice mode)."""
    return Confirm.ask("Executar esta ação?", default=not action.is_irreversible)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("google_genai").setLevel(logging.WARNING)
        logging.getLogger("httpx2").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Agente local de controle de computador (Computer Use) com Google Gemini."
    )
    parser.add_argument(
        "goal",
        nargs="?",
        help="Objetivo que o agente deve executar na tela.",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=30,
        help="Limite máximo de passos por tarefa (padrão: 30).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Modelo Gemini a utilizar (padrão: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.20,
        help="Pausa mínima pós-ação em segundos (padrão: 0.20).",
    )
    parser.add_argument(
        "--mouse-speed",
        type=float,
        default=DEFAULT_MOVE_DURATION,
        help=f"Duração do movimento visível do cursor até o alvo em segundos (padrão: {DEFAULT_MOVE_DURATION}).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--auto",
        action="store_true",
        help="Executa em modo automático sem pedir confirmação a cada passo.",
    )
    mode_group.add_argument(
        "--confirm",
        action="store_true",
        help="Pede confirmação manual antes de executar cada ação.",
    )
    parser.add_argument(
        "--voice",
        action="store_true",
        help="Inicia o modo de comandos por voz em tempo real (Gemini Live API).",
    )
    parser.add_argument(
        "--speak",
        action="store_true",
        help="Ativa respostas faladas do agente no modo voz (desativado por padrão para máxima velocidade).",
    )
    parser.add_argument(
        "--no-screen-stream",
        action="store_true",
        help=(
            "Modo voz: NÃO envia a tela ao vivo (baixa resolução, só quando muda) para o modelo de voz. "
            "Economiza tokens, mas a voz deixa de entender 'isso aqui na tela'."
        ),
    )
    parser.add_argument(
        "--no-status-indicator",
        action="store_true",
        help="Modo voz: não mostra o indicador flutuante (ouvindo/executando) na parte de baixo da tela.",
    )
    parser.add_argument(
        "--no-ui-tree",
        action="store_true",
        help="Desliga a leitura da estrutura das janelas (UI Automation); usa só a imagem.",
    )
    parser.add_argument(
        "--voice-model",
        default="gemini-live-1",
        help="Modelo Gemini Live usado no modo voz.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados.",
    )
    return parser.parse_args()


def _choose_mode(args: argparse.Namespace) -> bool:
    """Return True for manual confirmation mode, False for automatic mode."""
    if args.auto:
        return False
    if args.confirm:
        return True

    console.print("\n[bold cyan]Escolha o modo de execução:[/bold cyan]")
    console.print("  [1] Modo Automático (executa os passos continuamente)")
    console.print("  [2] Modo com Confirmação Manual (pergunta antes de cada ação)")
    choice = Prompt.ask("Modo", choices=["1", "2"], default="2")
    return choice == "2"


_INSTANCE_MUTEX: Optional[int] = None


def _acquire_single_instance(name: str) -> bool:
    """Windows named mutex: False if another Jarvis voice session is already running."""
    global _INSTANCE_MUTEX
    if sys.platform != "win32":
        return True
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, f"Local\\{name}")
    if not handle:
        return True  # can't tell: don't block the user
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _INSTANCE_MUTEX = handle  # held until the process exits
    return True


def _resolve_element(action: AgentAction, elements: dict[int, UIElement], frame: ScreenFrame) -> Optional[AgentAction]:
    """Turn `element_id` into exact normalized x/y (center of the UI Automation bounds).

    Returns the updated action, the same action if it has no element_id, or None if the id
    is unknown and there is no x/y fallback.
    """
    if action.element_id is None:
        return action
    el = elements.get(action.element_id)
    if el is None:
        return action if (action.x is not None and action.y is not None) else None
    cx, cy = el.center
    nx = round((cx - frame.left) / max(1, frame.width - 1) * 1000)
    ny = round((cy - frame.top) / max(1, frame.height - 1) * 1000)
    return action.model_copy(
        update={
            "x": max(0, min(1000, nx)),
            "y": max(0, min(1000, ny)),
            "target_label": action.target_label or el.name or el.control_type,
        }
    )


def _element_at(action: AgentAction, elements: list[UIElement], frame: ScreenFrame) -> Optional[UIElement]:
    """The (smallest) UI Automation element under the action's target point, if any."""
    if action.x is None or action.y is None or not elements:
        return None
    px = frame.left + round(action.x / 1000 * max(1, frame.width - 1))
    py = frame.top + round(action.y / 1000 * max(1, frame.height - 1))
    hits = [e for e in elements if e.name and e.left <= px <= e.right and e.top <= py <= e.bottom]
    return min(hits, key=lambda e: (e.right - e.left) * (e.bottom - e.top)) if hits else None


def _screen_still_matches(
    frame_before: ScreenFrame,
    fg_hwnd_before: Optional[int],
    action: Optional[AgentAction] = None,
    target: Optional[UIElement] = None,
) -> bool:
    """After a (possibly 30s) voice confirmation, is it still safe to act?

    Same foreground window, and:
    - with a known target control: it is still there, same name and place (a chat input named
      "Digite uma mensagem para Ana" changes name if the conversation changes; new incoming
      messages scrolling the chat do NOT count as a change);
    - otherwise: the pixels around the target point are mostly unchanged.
    """
    if get_foreground_hwnd() != fg_hwnd_before:
        return False
    if target is not None:
        for el in read_window_elements(fg_hwnd_before):
            if (
                el.name == target.name
                and el.control_type == target.control_type
                and abs(el.center[0] - target.center[0]) <= 25
                and abs(el.center[1] - target.center[1]) <= 25
            ):
                return True
        return False
    now = capture_primary_screen()
    if action is not None and action.x is not None and action.y is not None:
        return region_diff(frame_before, now, action.x, action.y) <= 8.0
    return compute_frame_diff(frame_before, now) <= 5.0


def _adaptive_wait_for_settle(
    action: AgentAction,
    frame_before: ScreenFrame,
    base_delay: float,
    monitor: EmergencyStopMonitor,
) -> ScreenFrame:
    """Wait briefly and let heavy transitions settle before taking the post-action screenshot."""
    min_wait = max(0.10, min(base_delay, 0.25))
    deadline = time.monotonic() + min_wait
    while time.monotonic() < deadline:
        monitor.check()
        time.sleep(min(0.06, max(0.0, deadline - time.monotonic())))

    needs_settle = (
        action.action in {"hotkey", "double_click", "focus_window", "maximize_window", "open_app"}
        or (action.action == "type" and action.press_enter)
    )
    curr = capture_primary_screen()
    if not needs_settle:
        return curr

    # Launching an app needs longer for its window to appear and paint.
    settle_deadline = time.monotonic() + (1.6 if action.action == "open_app" else 0.55)
    while time.monotonic() < settle_deadline:
        monitor.check()
        time.sleep(0.15)
        nxt = capture_primary_screen()
        if compute_frame_diff(curr, nxt) < 0.5:  # <0.5% pixels changing = settled
            return nxt
        curr = nxt
    return curr


def run_loop(*args, **kwargs) -> TaskRunResult:  # type: ignore[no-untyped-def]
    """Run one task, recording it (goal, outcome, steps, duration) for the usage dashboard."""
    goal = kwargs.get("goal", args[0] if args else "")
    origin = "voz" if kwargs.get("confirm_callback") is not None else "cli"
    task_id = telemetry.start_task(str(goal), origin)
    result: Optional[TaskRunResult] = None
    try:
        result = _run_loop_impl(*args, **kwargs)
        return result
    finally:
        if result is not None:
            telemetry.end_task(task_id, result.success, result.exit_code, result.steps_used, result.summary)
        else:
            telemetry.end_task(task_id, False, 1, 0, "Erro interno")


def _run_loop_impl(
    goal: str,
    max_steps: int,
    model: str,
    delay: float,
    confirm_each_step: bool,
    move_duration: float = DEFAULT_MOVE_DURATION,
    cancel_event: Optional[threading.Event] = None,
    confirm_callback: Optional[ConfirmCallback] = None,
    agent: Optional[ComputerUseAgent] = None,
    use_ui_tree: bool = True,
) -> TaskRunResult:
    """Run the autonomous screenshot -> Gemini -> action loop with visual verification.

    `confirm_callback` decides manual/irreversible confirmations. When None, the terminal
    prompt (`Confirm.ask`) is used; the voice mode always injects its own non-stdin callback.
    `agent` lets long-lived callers (voice mode) reuse one Gemini client across tasks.
    """
    confirm = confirm_callback or _cli_confirm
    if agent is None:
        agent = ComputerUseAgent(model=model)
    else:
        agent.model = model
        agent.reset()
    memory = EpisodicMemory()
    memory_tips = memory.retrieve_relevant(goal)
    known_facts = memory.retrieve_facts(f"{goal} {get_active_window_title()}")
    stagnant_steps = 0
    api_failures = 0
    last_thought = ""

    console.print(
        Panel.fit(
            f"[bold]Objetivo:[/bold] {escape(goal)}\n"
            f"[bold]Modelo:[/bold] {model} | [bold]Limite:[/bold] {max_steps} passos | "
            f"[bold]Modo:[/bold] {'Confirmação Manual' if confirm_each_step else 'Automático'}\n"
            "[yellow]Segurança:[/yellow] Mova o mouse para um canto da tela "
            "ou pressione [bold]Ctrl+Shift+Q[/bold] para abortar imediatamente.",
            title="Gemini Computer Use",
            border_style="cyan",
        )
    )

    with EmergencyStopMonitor(external_cancel=cancel_event) as monitor:
        if unpark_cursor_from_corner():
            console.print("[dim]Cursor estava parado num canto da tela; afastei um pouco para não disparar o FAILSAFE.[/dim]")
        cached_frame: Optional[ScreenFrame] = None
        cached_seq = -1
        for step in range(1, max_steps + 1):
            try:
                monitor.check()
                console.rule(f"[bold blue]Passo {step}/{max_steps}[/bold blue]")
                t_step = time.perf_counter()
                # Reuse the post-action screenshot only if nothing else (e.g. an instant voice
                # command) touched the mouse/keyboard since it was taken.
                if cached_frame is not None and actuation_sequence() == cached_seq:
                    frame_before = cached_frame
                else:
                    frame_before = capture_primary_screen()
                cached_frame = None
                seq_at_capture = actuation_sequence()
                fg_at_capture = get_foreground_hwnd()
                win_before = get_active_window_title()
                win_context = format_window_context()
                # Hybrid perception: exact control structure (UI Automation) + screenshot.
                ui_list = read_window_elements(get_foreground_hwnd()) if use_ui_tree else []
                ui_map = {el.element_id: el for el in ui_list}
                ui_text = format_elements(
                    ui_list, frame_before.width, frame_before.height, frame_before.left, frame_before.top
                )

                escalate = stagnant_steps >= 2
                t_model = time.perf_counter()
                try:
                    action = agent.next_action(
                        goal=goal,
                        frame=frame_before,
                        step_number=step,
                        max_steps=max_steps,
                        window_context=win_context,
                        escalate=escalate,
                        memory_tips=memory_tips,
                        known_facts=known_facts,
                        check_abort=monitor.check,
                        ui_elements=ui_text,
                    )
                    api_failures = 0
                except EmergencyAbortError:
                    raise
                except Exception as exc:
                    # A transient API/network failure should not kill the whole task at once.
                    api_failures += 1
                    console.print(f"[yellow]Falha ao consultar o Gemini ({escape(str(exc)[:160])}).[/yellow]")
                    if api_failures >= MAX_API_FAILURES:
                        msg = f"Gemini indisponível após {api_failures} tentativas: {exc}"
                        console.print(Panel(escape(msg), title="Erro de API", border_style="red"))
                        return TaskRunResult(
                            exit_code=1,
                            success=False,
                            steps_used=step,
                            summary=msg,
                            last_thought=last_thought,
                        )
                    # Demand spikes are short: back off a little (abortable) before retrying.
                    wait_s = min(2.0 * api_failures, 6.0)
                    console.print(
                        f"[yellow]Google sobrecarregado; nova tentativa em {wait_s:.0f}s "
                        f"({api_failures}/{MAX_API_FAILURES}). Ctrl+Shift+Q cancela.[/yellow]"
                    )
                    backoff_until = time.monotonic() + wait_s
                    while time.monotonic() < backoff_until:
                        monitor.check()
                        time.sleep(0.1)
                    continue
                last_thought = action.thought
                model_s = time.perf_counter() - t_model
                perceive_s = t_model - t_step

                resolved = _resolve_element(action, ui_map, frame_before)
                if resolved is None:
                    note = (
                        f"element_id {action.element_id} não existe na lista atual; "
                        "use um id da lista mais recente ou x/y."
                    )
                    console.print(f"[yellow]{escape(note)}[/yellow]")
                    agent.record_step(step, action, executed=False, note=note)
                    continue
                action = resolved
                target_el = (
                    ui_map.get(action.element_id) if action.element_id is not None else None
                ) or _element_at(action, ui_list, frame_before)

                if agent.should_refine(action, escalate):
                    refined = agent.refine_target(action, frame_before, check_abort=monitor.check)
                    if (refined.x, refined.y) != (action.x, action.y):
                        console.print(
                            f"[dim]Mira refinada com zoom: ({action.x}, {action.y}) -> "
                            f"({refined.x}, {refined.y}) em '{escape(str(action.target_label))}'[/dim]"
                        )
                    action = refined

                console.print(f"[bold magenta]Pensamento:[/bold magenta] {escape(action.thought)}")
                action_desc = format_action_summary(action, frame_before)

                if action.is_irreversible:
                    console.print(
                        f"[bold red]\\[ALERTA - AÇÃO IRREVERSÍVEL][/bold red] {escape(action_desc)}"
                    )
                else:
                    console.print(f"[bold green]Ação planejada:[/bold green] {escape(action_desc)}")

                if action.action == "done":
                    final_summary = action.summary or "Tarefa concluída com sucesso."
                    facts = list(agent.learned_facts)
                    if action.learned_fact and action.learned_fact.strip() not in facts:
                        facts.append(action.learned_fact.strip())
                    try:
                        memory.save_episode(goal, final_summary, agent.scratchpad)
                        new_facts = memory.save_facts(facts, source_goal=goal)
                        if new_facts:
                            console.print(f"[dim]Aprendi {new_facts} fato(s) novo(s) sobre este PC.[/dim]")
                    except Exception as exc:
                        console.print(f"[yellow]Não foi possível salvar a memória: {escape(str(exc))}[/yellow]")
                    console.print(
                        Panel(
                            escape(final_summary),
                            title="Concluído",
                            border_style="green",
                        )
                    )
                    return TaskRunResult(
                        exit_code=0,
                        success=True,
                        steps_used=step,
                        summary=final_summary,
                        last_thought=last_thought,
                    )

                if confirm_each_step or action.is_irreversible:
                    if not confirm_each_step and action.is_irreversible:
                        console.print("[yellow]Confirmação obrigatória por ação irreversível.[/yellow]")
                    approved = confirm(action, action_desc, monitor)
                    # Voice mode (injected callback): a refused/unanswered irreversible action ends
                    # the task instead of letting the agent re-propose it in a loop. The CLI keeps
                    # its original behaviour (skip the step and continue).
                    if not approved and action.is_irreversible and confirm_callback is not None:
                        msg = f"Ação irreversível NÃO confirmada; tarefa interrompida: {action_desc}"
                        console.print(Panel(escape(msg), title="Ação Bloqueada", border_style="red"))
                        agent.record_step(step, action, executed=False, note=msg)
                        return TaskRunResult(
                            exit_code=1,
                            success=False,
                            steps_used=step,
                            summary=msg,
                            last_thought=last_thought,
                        )
                    if not approved:
                        console.print("[yellow]Ação pulada pelo usuário.[/yellow]")
                        agent.record_step(
                            step,
                            action,
                            executed=False,
                            note="Usuário recusou executar esta ação.",
                        )
                        continue
                    # The user may have switched windows/scrolled while deciding: never click an
                    # approved action onto a screen different from the one that was confirmed.
                    if confirm_callback is not None and not _screen_still_matches(
                        frame_before, fg_at_capture, action, target_el
                    ):
                        msg = "A tela mudou durante a confirmação; ação NÃO executada por segurança."
                        console.print(Panel(msg, title="Ação Cancelada", border_style="yellow"))
                        agent.record_step(step, action, executed=False, note=msg)
                        if action.is_irreversible:
                            return TaskRunResult(
                                exit_code=1,
                                success=False,
                                steps_used=step,
                                summary=msg + " Repita o pedido.",
                                last_thought=last_thought,
                            )
                        continue

                if actuation_sequence() != seq_at_capture:
                    # Another command (e.g. instant voice hotkey) changed the screen while the model
                    # was thinking: coordinates refer to a stale image, so re-plan instead of clicking.
                    note = "Ação descartada: a tela foi alterada por outro comando antes da execução."
                    console.print(f"[yellow]{escape(note)}[/yellow]")
                    agent.record_step(step, action, executed=False, note=note)
                    continue

                t_act = time.perf_counter()
                try:
                    result_note = execute_action(
                        action,
                        frame_before,
                        monitor=monitor,
                        move_duration=move_duration,
                        expected_seq=seq_at_capture,  # re-checked atomically under the lock
                    )
                except StaleScreenError as exc:
                    note = f"Ação descartada: {exc}"
                    console.print(f"[yellow]{escape(note)}[/yellow]")
                    agent.record_step(step, action, executed=False, note=note)
                    continue
                except InvalidKeyError as exc:
                    note = f"Ação não executada: {exc}"
                    console.print(f"[yellow]{escape(note)}[/yellow]")
                    agent.record_step(step, action, executed=False, note=note)
                    continue
                seq_after_action = actuation_sequence()

                frame_after = _adaptive_wait_for_settle(
                    action=action,
                    frame_before=frame_before,
                    base_delay=delay,
                    monitor=monitor,
                )
                cached_frame = frame_after
                cached_seq = seq_after_action
                win_after = get_active_window_title()
                diff_pct = compute_frame_diff(frame_before, frame_after)

                # One changed digit is ~0.02% of the pixels; below 0.005% nothing visibly happened.
                if action.action not in NO_VISUAL_EFFECT_ACTIONS and diff_pct < 0.005 and win_after == win_before:
                    stagnant_steps += 1
                    result_note += " (ALERTA: tela e janela ativa não mudaram após esta ação.)"
                else:
                    stagnant_steps = 0

                agent.record_step(
                    step,
                    action,
                    executed=True,
                    note=result_note,
                    visual_diff_pct=diff_pct,
                )
                console.print(f"[dim]{escape(result_note)} (diff={diff_pct:.2f}%)[/dim]")
                act_s = time.perf_counter() - t_act
                console.print(
                    f"[dim]⏱ tela+estrutura {perceive_s:.2f}s | modelo {model_s:.2f}s | "
                    f"ação+espera {act_s:.2f}s | passo {time.perf_counter() - t_step:.2f}s[/dim]"
                )

                if stagnant_steps >= 4:
                    msg = "Execução interrompida: 4 passos seguidos sem nenhuma mudança visual ou de janela."
                    console.print(Panel(msg, title="Estagnação Detectada", border_style="yellow"))
                    return TaskRunResult(
                        exit_code=1,
                        success=False,
                        steps_used=step,
                        summary=msg,
                        last_thought=last_thought,
                    )
            except EmergencyAbortError as exc:
                console.print(f"\n[bold yellow]Interrompido:[/bold yellow] {escape(str(exc))}")
                return TaskRunResult(
                    exit_code=130,
                    success=False,
                    steps_used=step,
                    summary=str(exc),
                    last_thought=last_thought,
                )
            except pyautogui.FailSafeException:
                msg = "FAILSAFE: mouse levado a um canto da tela. Execução interrompida."
                console.print(f"\n[bold red]{msg}[/bold red]")
                return TaskRunResult(
                    exit_code=130,
                    success=False,
                    steps_used=step,
                    summary=msg,
                    last_thought=last_thought,
                )

    limit_msg = f"Limite máximo de {max_steps} passos atingido antes da conclusão."
    console.print(Panel(limit_msg, title="Limite Atingido", border_style="yellow"))
    return TaskRunResult(
        exit_code=1,
        success=False,
        steps_used=max_steps,
        summary=limit_msg,
        last_thought=last_thought,
    )


def main() -> int:
    project_env = Path(__file__).resolve().parent.parent / ".env"
    load_dotenv(dotenv_path=project_env, override=True)
    load_dotenv()
    args = _parse_args()
    _configure_logging(args.verbose)

    if args.voice:
        if not _acquire_single_instance("JarvisVoice"):
            console.print(
                "[bold red]O Jarvis já está aberto em outra janela.[/bold red] "
                "Feche a outra antes (duas cópias ouvem o mesmo microfone e agem em dobro)."
            )
            return 1
        from src.voice import VoiceAssistant

        confirm_each_step = args.confirm
        shared_client = ComputerUseAgent.create_client()

        def _voice_task_runner(
            voice_goal: str,
            cancel_event: threading.Event,
            confirm: ConfirmCallback,
        ) -> TaskRunResult:
            return run_loop(
                goal=voice_goal,
                max_steps=args.max_steps,
                model=args.model,
                delay=args.delay,
                confirm_each_step=confirm_each_step,
                move_duration=args.mouse_speed,
                cancel_event=cancel_event,
                confirm_callback=confirm,
                # Fresh agent state per task, but one reused HTTP client (faster start).
                agent=ComputerUseAgent(model=args.model, client=shared_client),
                use_ui_tree=not args.no_ui_tree,
            )

        assistant = VoiceAssistant(
            task_runner=_voice_task_runner,
            voice_model=args.voice_model,
            speak_replies=args.speak,
            stream_screen=not args.no_screen_stream,
            show_status=not args.no_status_indicator,
        )
        try:
            asyncio.run(assistant.run())
            return 0
        except KeyboardInterrupt:
            console.print("\n[bold yellow]Modo voz encerrado pelo usuário.[/bold yellow]")
            return 0
        except Exception as exc:
            console.print(f"\n[bold red]Erro no modo voz:[/bold red] {escape(str(exc))}")
            return 1

    goal = args.goal or Prompt.ask("[bold cyan]Digite o objetivo para o agente[/bold cyan]").strip()
    if not goal:
        console.print("[red]Objetivo vazio. Encerrando.[/red]")
        return 1

    confirm_each_step = _choose_mode(args)

    try:
        result = run_loop(
            goal=goal,
            max_steps=args.max_steps,
            model=args.model,
            delay=args.delay,
            confirm_each_step=confirm_each_step,
            move_duration=args.mouse_speed,
            use_ui_tree=not args.no_ui_tree,
        )
        return result.exit_code
    except pyautogui.FailSafeException:
        console.print("\n[bold red]FAILSAFE ACIONADO:[/bold red] Mouse movido para um canto da tela.")
        return 130
    except KeyboardInterrupt:
        console.print("\n[bold yellow]Interrompido pelo usuário (Ctrl+C).[/bold yellow]")
        return 130
    except Exception as exc:
        console.print(f"\n[bold red]Erro:[/bold red] {escape(str(exc))}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
