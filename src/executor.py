"""Safe desktop action execution with PyAutoGUI, compound typing, window control, and emergency abort."""

import ctypes
import logging
import math
import random
import platform
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

import pyautogui
import pyperclip
from pynput import keyboard

from src.models import AgentAction
from src.screen import ScreenFrame
from src.system_control import set_mute, set_volume
from src.window import focus_window, maximize_window, minimize_window

# Mandatory safety: moving mouse to top-left corner (0, 0) aborts immediately.
pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.04
DEFAULT_MOVE_DURATION = 0.12  # still visible to the user, ~40% faster per click

# Global mouse/keyboard actuation lock: guarantees that a visual task step and an instant
# voice command (or an orphaned visual thread) never drive the mouse/keyboard simultaneously.
# Re-entrant so helpers that already hold it can call execute_action().
ACTUATION_LOCK = threading.RLock()
_actuation_seq = 0  # incremented on every mouse/keyboard actuation (any thread)

logger = logging.getLogger(__name__)


_MODIFIER_KEYS = {
    "ctrl", "ctrlleft", "ctrlright", "alt", "altleft", "altright", "shift", "shiftleft",
    "shiftright", "win", "winleft", "winright", "command", "option", "fn",
}


class StaleScreenError(RuntimeError):
    """Something else drove the mouse/keyboard after the screenshot the action was planned on."""


class InvalidKeyError(ValueError):
    """A hotkey named a key pyautogui does not know (it would be silently ignored)."""


class ActuationBusyError(RuntimeError):
    """Mouse/keyboard stayed busy longer than the caller allowed; nothing was executed."""


@contextmanager
def actuation(timeout: Optional[float] = None, expected_seq: Optional[int] = None) -> Iterator[None]:
    """Hold the global actuation lock (optionally bounded) and bump the actuation sequence.

    `expected_seq`: abort (StaleScreenError) if anything actuated since that sequence value,
    checked atomically under the lock.
    """
    global _actuation_seq
    acquired = ACTUATION_LOCK.acquire(timeout=-1 if timeout is None else max(0.0, timeout))
    if not acquired:
        raise ActuationBusyError("Mouse/teclado ocupados por outra ação; comando não executado.")
    try:
        if expected_seq is not None and _actuation_seq != expected_seq:
            raise StaleScreenError("a tela foi alterada por outro comando antes da execução.")
        _actuation_seq += 1
        yield
    finally:
        ACTUATION_LOCK.release()


def actuation_sequence() -> int:
    """Monotonic counter: changes whenever anything drives the mouse/keyboard."""
    return _actuation_seq

_KEY_ALIASES: dict[str, str] = {
    # media keys (music/video) as the model may write them -> pyautogui names
    "mediaplaypause": "playpause", "play": "playpause",
    "medianexttrack": "nexttrack", "next": "nexttrack",
    "mediaprevioustrack": "prevtrack", "mediaprevtrack": "prevtrack", "previoustrack": "prevtrack",
    "control": "ctrl",
    "lctrl": "ctrlleft",
    "rctrl": "ctrlright",
    "return": "enter",
    "escape": "esc",
    "super": "win",
    "windows": "win",
    "cmd": "command",
    "del": "delete",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "arrowleft": "left",
    "arrowright": "right",
    "arrowup": "up",
    "arrowdown": "down",
    "leftarrow": "left",
    "rightarrow": "right",
    "uparrow": "up",
    "downarrow": "down",
    "spacebar": "space",
    "bksp": "backspace",
    "ins": "insert",
    "esquerda": "left",
    "direita": "right",
    "cima": "up",
    "baixo": "down",
}


class EmergencyAbortError(RuntimeError):
    """Raised when the user triggers the global emergency stop hotkey or voice cancel."""


class EmergencyStopMonitor:
    """Listens globally for Ctrl+Shift+Q (plus optional external cancel_event)."""

    def __init__(
        self,
        on_abort: Optional[Callable[[], None]] = None,
        external_cancel: Optional[threading.Event] = None,
    ) -> None:
        self.abort_event = threading.Event()
        self._external_cancel = external_cancel
        self._on_abort = on_abort
        self._listener: Optional[keyboard.GlobalHotKeys] = None

    def start(self) -> None:
        """Start the background global hotkey listener."""
        if self._listener is not None:
            return

        def _trigger() -> None:
            if not self.abort_event.is_set():
                self.abort_event.set()
                logger.warning("ATALHO DE EMERGÊNCIA (Ctrl+Shift+Q) ACIONADO! Abortando...")
                if self._on_abort:
                    self._on_abort()

        self._listener = keyboard.GlobalHotKeys({"<ctrl>+<shift>+q": _trigger})
        self._listener.daemon = True
        self._listener.start()

    def stop(self) -> None:
        """Stop the background hotkey listener."""
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    def check(self) -> None:
        """Raise EmergencyAbortError if global hotkey or voice cancel was triggered."""
        if self.abort_event.is_set():
            raise EmergencyAbortError(
                "Execução interrompida pelo atalho global de emergência (Ctrl+Shift+Q)."
            )
        if self._external_cancel is not None and self._external_cancel.is_set():
            raise EmergencyAbortError("Execução interrompida por novo comando/cancelamento de voz.")

    def __enter__(self) -> "EmergencyStopMonitor":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()


WHEEL_DELTA = 120  # Windows: one wheel notch = 120 units (pyautogui passes the raw value)
DEFAULT_SCROLL_NOTCHES = -7  # about one screen on a 768px-tall display


def wheel_units(amount: Optional[int]) -> int:
    """Convert a scroll request to raw wheel units.

    Models naturally say "-5" meaning 5 notches; sent raw, that is 5/120 of a notch (the
    "barely moves" bug). Small values are notches; large ones (legacy -400 style) are raw.
    """
    if amount is None or amount == 0:
        amount = DEFAULT_SCROLL_NOTCHES
    if abs(amount) <= 50:
        return amount * WHEEL_DELTA
    return amount


def unpark_cursor_from_corner() -> bool:
    """Called once when a task STARTS: a cursor merely resting in a corner (e.g. left there by
    the user) would make PyAutoGUI's FAILSAFE abort the very first click. Move it inward 40px.

    FAILSAFE itself stays on: moving the mouse to a corner *during* the task still aborts.
    """
    try:
        pos = pyautogui.position()
        corners = [tuple(pt) for pt in pyautogui.FAILSAFE_POINTS]
        if (pos.x, pos.y) not in corners:
            return False
        w, h = pyautogui.size()
        nx = pos.x + 40 if pos.x < w / 2 else pos.x - 40
        ny = pos.y + 40 if pos.y < h / 2 else pos.y - 40
        if platform.system() == "Windows":
            ctypes.windll.user32.SetCursorPos(int(nx), int(ny))  # no failsafe check on purpose
        else:
            return False
        logger.info("Cursor estava parado no canto %s; movido para (%s, %s).", (pos.x, pos.y), nx, ny)
        return True
    except Exception:
        return False


def normalized_to_screen(x: int, y: int, frame: ScreenFrame) -> tuple[int, int]:
    """Convert normalized 0..1000 coordinates to real primary-monitor pixel coordinates.

    Keeps 1px away from every screen edge: PyAutoGUI's FAILSAFE triggers on ALL FOUR corners,
    so e.g. a maximized window's close "X" at x=1000,y=0 must not park the cursor on a corner.
    """
    clamped_x = max(0, min(1000, x))
    clamped_y = max(0, min(1000, y))
    px = frame.left + round((clamped_x / 1000.0) * max(1, frame.width - 1))
    py = frame.top + round((clamped_y / 1000.0) * max(1, frame.height - 1))
    if frame.width > 2:
        px = max(frame.left + 1, min(frame.left + frame.width - 2, px))
    if frame.height > 2:
        py = max(frame.top + 1, min(frame.top + frame.height - 2, py))
    return px, py


def _normalize_key(key: str) -> str:
    """Map a model-written key name to a pyautogui name ('page_down', 'Page Down' -> 'pagedown')."""
    cleaned = key.strip().lower()
    if cleaned in _KEY_ALIASES:
        return _KEY_ALIASES[cleaned]
    if cleaned in pyautogui.KEYBOARD_KEYS:
        return cleaned
    squashed = cleaned.replace("_", "").replace("-", "").replace(" ", "")
    return _KEY_ALIASES.get(squashed, squashed)


def _check_keys(keys: list[str]) -> None:
    """pyautogui silently IGNORES unknown key names; refuse them so nothing half-runs."""
    unknown = [k for k in keys if k not in pyautogui.KEYBOARD_KEYS]
    if unknown:
        raise InvalidKeyError(
            f"Tecla(s) desconhecida(s): {', '.join(unknown)}. Use nomes como 'pagedown', 'pageup', "
            "'tab', 'left', 'right', 'up', 'down', 'enter', 'esc', 'f5'."
        )


def _type_text_safely(text: str) -> None:
    """Type text safely; uses clipboard paste for accents, symbols, and ABNT2 punctuation."""
    is_simple_alnum = all(ch.isascii() and (ch.isalnum() or ch == " ") for ch in text)
    if is_simple_alnum and len(text) <= 24:  # long text is faster via clipboard paste
        pyautogui.write(text, interval=0.015)
        return

    previous_clipboard: Optional[str] = None
    try:
        previous_clipboard = pyperclip.paste()
    except Exception:
        previous_clipboard = None

    pyperclip.copy(text)
    time.sleep(0.05)
    paste_modifier = "command" if platform.system() == "Darwin" else "ctrl"
    pyautogui.hotkey(paste_modifier, "v")
    time.sleep(0.12)

    if previous_clipboard is not None:
        try:
            pyperclip.copy(previous_clipboard)
        except Exception:
            pass


MOVE_FRAME_SECONDS = 1 / 120  # cursor updates per second while it travels


def move_time(distance: float, base: float = DEFAULT_MOVE_DURATION) -> float:
    """Short hops are quick, long ones take a little longer (like a hand): 0.08-0.30 s."""
    return max(0.08, min(0.30, base * 0.6 + distance / 6000.0))


def human_path(x0: float, y0: float, x1: float, y1: float, t: float, bend: float) -> tuple[float, float]:
    """Point at time fraction t (0..1) of a gentle curve from (x0,y0) to (x1,y1): ease in and
    out (smootherstep) along a quadratic Bezier bowed sideways by `bend` pixels. t=1 is
    exactly the target."""
    e = t * t * t * (t * (t * 6 - 15) + 10)
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy) or 1.0
    cx, cy = mx - dy / length * bend, my + dx / length * bend  # control point, off to one side
    u = 1 - e
    return u * u * x0 + 2 * u * e * cx + e * e * x1, u * u * y0 + 2 * u * e * cy + e * e * y1


def _move_cursor_visibly(px: int, py: int, move_duration: float) -> None:
    """Glide the cursor to the target so the user can follow where the agent acts.

    pyautogui.moveTo(duration=0.12) moved in ~2 jumps (it never sleeps less than 50 ms per
    step), which looked like teleporting. Here the cursor is updated ~120 times a second along
    a slightly curved, accelerating-then-braking path, and always ends exactly on the target.
    Each step goes through pyautogui, so the FAILSAFE corner still aborts mid-move."""
    if move_duration <= 0:
        pyautogui.moveTo(px, py)
        return
    x0, y0 = pyautogui.position()
    distance = math.hypot(px - x0, py - y0)
    if distance < 3:
        pyautogui.moveTo(px, py)
        return
    duration = move_time(distance, move_duration)
    bend = random.choice((-1, 1)) * min(40.0, distance * 0.08)
    width, height = pyautogui.size()
    start = time.perf_counter()
    while True:
        t = (time.perf_counter() - start) / duration
        if t >= 1:
            break
        x, y = human_path(x0, y0, px, py, t, bend)
        # In-between points stay 2 px inside the screen: the curve itself never touches a
        # FAILSAFE corner; a user flicking the mouse to a corner is still caught next step.
        x = min(max(round(x), 2), width - 3)
        y = min(max(round(y), 2), height - 3)
        pyautogui.moveTo(x, y, _pause=False)
        time.sleep(MOVE_FRAME_SECONDS)
    pyautogui.moveTo(px, py, _pause=False)
    time.sleep(0.03)


def format_action_summary(action: AgentAction, frame: ScreenFrame) -> str:
    """Return a human-readable description of the planned action."""
    if action.action in {"click", "double_click", "right_click"}:
        assert action.x is not None and action.y is not None
        px, py = normalized_to_screen(action.x, action.y, frame)
        return f"{action.action} em norm=({action.x}, {action.y}) -> px=({px}, {py})"
    if action.action == "type":
        coord_info = ""
        if action.x is not None and action.y is not None:
            px, py = normalized_to_screen(action.x, action.y, frame)
            coord_info = f" em ({px}, {py})"
        clear_info = " [limpar]" if action.clear_before_typing else ""
        enter_suffix = " + Enter" if action.press_enter else ""
        return f"type '{action.text}'{coord_info}{clear_info}{enter_suffix}"
    if action.action == "hotkey":
        return f"hotkey {action.keys}"
    if action.action == "scroll":
        return f"scroll {action.scroll_amount}"
    if action.action == "wait":
        return f"wait {action.wait_seconds}s"
    if action.action in {"focus_window", "minimize_window", "maximize_window"}:
        return f"{action.action} '{action.window_title}'"
    if action.action == "open_app":
        return f"open_app '{action.text}'"
    if action.action == "set_volume":
        return f"set_volume {action.volume_percent}%"
    if action.action == "set_mute":
        return "set_mute on" if action.mute_on else "set_mute off"
    if action.action == "done":
        return f"done: {action.summary or 'tarefa concluída'}"
    return action.action


def execute_action(
    action: AgentAction,
    frame: ScreenFrame,
    monitor: Optional[EmergencyStopMonitor] = None,
    move_duration: float = DEFAULT_MOVE_DURATION,
    lock_timeout: Optional[float] = None,
    expected_seq: Optional[int] = None,
) -> str:
    """Execute a validated AgentAction on the desktop with safety checks.

    `lock_timeout`: max seconds to wait for the mouse/keyboard; on expiry raises
    ActuationBusyError WITHOUT acting (so a timed-out voice command never fires late).
    """
    if monitor:
        monitor.check()
    if action.action in {"wait", "done", "set_volume", "set_mute"}:
        # Does not touch mouse/keyboard: never hold the actuation lock while sleeping.
        return _execute_action_locked(action, frame, monitor, move_duration)
    with actuation(lock_timeout, expected_seq):
        # Re-check after (possibly) waiting for the lock: a cancel may have arrived meanwhile.
        if monitor:
            monitor.check()
        return _execute_action_locked(action, frame, monitor, move_duration)


def _execute_action_locked(
    action: AgentAction,
    frame: ScreenFrame,
    monitor: Optional[EmergencyStopMonitor],
    move_duration: float,
) -> str:
    summary = format_action_summary(action, frame)
    if action.is_irreversible:
        logger.warning("[AÇÃO IRREVERSÍVEL] Preparando para executar: %s", summary)
    else:
        logger.info("Executando ação: %s", summary)

    if action.action == "click":
        assert action.x is not None and action.y is not None
        px, py = normalized_to_screen(action.x, action.y, frame)
        _move_cursor_visibly(px, py, move_duration)
        pyautogui.click(px, py)
        return f"Clique executado em ({px}, {py})."

    if action.action == "double_click":
        assert action.x is not None and action.y is not None
        px, py = normalized_to_screen(action.x, action.y, frame)
        _move_cursor_visibly(px, py, move_duration)
        pyautogui.doubleClick(px, py)
        return f"Duplo clique executado em ({px}, {py})."

    if action.action == "right_click":
        assert action.x is not None and action.y is not None
        px, py = normalized_to_screen(action.x, action.y, frame)
        _move_cursor_visibly(px, py, move_duration)
        pyautogui.rightClick(px, py)
        return f"Clique direito executado em ({px}, {py})."

    if action.action == "type":
        assert action.text is not None
        if action.x is not None and action.y is not None:
            px, py = normalized_to_screen(action.x, action.y, frame)
            _move_cursor_visibly(px, py, move_duration)
            pyautogui.click(px, py)
            time.sleep(0.06)
        if action.clear_before_typing:
            mod = "command" if platform.system() == "Darwin" else "ctrl"
            pyautogui.hotkey(mod, "a")
            pyautogui.press("backspace")
        _type_text_safely(action.text)
        if action.press_enter:
            pyautogui.press("enter")
            return f"Texto digitado ({len(action.text)} caracteres) + Enter."
        return f"Texto digitado ({len(action.text)} caracteres)."

    if action.action == "hotkey":
        assert action.keys is not None
        normalized_keys = [_normalize_key(k) for k in action.keys]
        _check_keys(normalized_keys)
        if len(normalized_keys) == 1:
            pyautogui.press(normalized_keys[0])
        elif not any(k in _MODIFIER_KEYS for k in normalized_keys):
            # ['1', '2', '+', '3'] is a key SEQUENCE, not a chord: press one after another.
            pyautogui.press(normalized_keys, interval=0.03)
            return f"Teclas pressionadas em sequência: {' '.join(normalized_keys)}."
        else:
            pyautogui.hotkey(*normalized_keys)
        return f"Atalho executado: {'+'.join(normalized_keys)}."

    if action.action == "scroll":
        amount = wheel_units(action.scroll_amount)
        if action.x is not None and action.y is not None:
            px, py = normalized_to_screen(action.x, action.y, frame)
            _move_cursor_visibly(px, py, move_duration)
        pyautogui.scroll(amount)
        return f"Scroll executado ({amount / WHEEL_DELTA:+.0f} cliques da roda)."

    if action.action == "wait":
        seconds = action.wait_seconds if action.wait_seconds is not None else 1.5
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if monitor:
                monitor.check()
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        return f"Aguardou {seconds:.1f}s."

    if action.action == "focus_window":
        assert action.window_title is not None
        return focus_window(action.window_title)

    if action.action == "minimize_window":
        assert action.window_title is not None
        return minimize_window(action.window_title)

    if action.action == "maximize_window":
        assert action.window_title is not None
        return maximize_window(action.window_title)

    if action.action == "open_app":
        assert action.text is not None
        from src.app_launcher import open_app_or_url_locally

        try:
            return open_app_or_url_locally(action.text)
        except FileNotFoundError as exc:
            return f"{exc} Tente pelo Menu Iniciar (tecla win + digitar o nome)."

    if action.action == "set_volume":
        assert action.volume_percent is not None
        return set_volume(action.volume_percent)

    if action.action == "set_mute":
        return set_mute(bool(action.mute_on))

    if action.action == "done":
        return action.summary or "Tarefa finalizada pelo agente."

    raise ValueError(f"Ação desconhecida: {action.action}")
