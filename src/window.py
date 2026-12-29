"""Deterministic Windows/desktop window inspection and control with process info."""

import ctypes
import platform
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional

import pygetwindow as gw

_IS_WINDOWS = platform.system() == "Windows"
_IGNORED_TITLES = {"program manager", "microsoft text input application", "windows input experience"}
_SW_RESTORE = 9
_DWMWA_CLOAKED = 14

if _IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.SetActiveWindow.argtypes = [wintypes.HWND]


def enable_dpi_awareness() -> None:
    """Enable Per-Monitor DPI awareness on Windows before GUI/screen capture calls."""
    if not _IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_process_name_for_hwnd(hwnd: Optional[int]) -> str:
    """Return executable name (e.g. chrome.exe) for a Win32 HWND without extra deps."""
    if not _IS_WINDOWS or not hwnd:
        return ""
    try:
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            size = ctypes.c_ulong(260)
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        pass
    return ""


def _is_cloaked(hwnd: Optional[int]) -> bool:
    """True for hidden UWP shells (e.g. duplicated 'Configurações' windows) that look visible."""
    if not _IS_WINDOWS or not hwnd:
        return False
    try:
        cloaked = ctypes.c_int(0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
        return res == 0 and cloaked.value != 0
    except Exception:
        return False


def _is_usable_window(win: gw.BaseWindow) -> bool:
    title = (win.title or "").strip()
    if not title or title.lower() in _IGNORED_TITLES:
        return False
    if not getattr(win, "visible", True):
        return False
    if _is_cloaked(getattr(win, "_hWnd", None)):
        return False
    # Minimized windows report a tiny 160x28 rect: keep them (they can be restored).
    if getattr(win, "isMinimized", False):
        return True
    return win.width > 50 and win.height > 50


def _usable_windows() -> list[gw.BaseWindow]:
    try:
        return [w for w in gw.getAllWindows() if _is_usable_window(w)]
    except Exception:
        return []


def list_visible_windows(limit: int = 12) -> list[dict[str, object]]:
    """Return a concise list of desktop windows (z-order, most recent first) with process/state."""
    active_hwnd = get_foreground_hwnd()
    results: list[dict[str, object]] = []
    seen: set[str] = set()
    for win in _usable_windows():
        title = win.title.strip()
        hwnd = getattr(win, "_hWnd", None)
        proc_name = _get_process_name_for_hwnd(hwnd)
        key = f"{title.lower()}:{proc_name.lower()}"
        if key in seen:
            continue
        seen.add(key)
        results.append(
            {
                "title": title,
                "process": proc_name,
                "profile": window_profile(hwnd),
                "active": hwnd == active_hwnd,
                "minimized": bool(getattr(win, "isMinimized", False)),
                "maximized": bool(getattr(win, "isMaximized", False)),
            }
        )
        if len(results) >= limit:
            break
    return results


def get_foreground_hwnd() -> Optional[int]:
    if not _IS_WINDOWS:
        try:
            win = gw.getActiveWindow()
            return getattr(win, "_hWnd", None) if win else None
        except Exception:
            return None
    try:
        return _user32.GetForegroundWindow() or None
    except Exception:
        return None


def get_foreground_process() -> str:
    return _get_process_name_for_hwnd(get_foreground_hwnd())


def get_active_window_title() -> str:
    """Return the current foreground window title, or empty string."""
    try:
        win = gw.getActiveWindow()
        return (win.title or "").strip() if win else ""
    except Exception:
        return ""


def format_window_context(limit: int = 10) -> str:
    """Format active and visible windows with process names for prompt injection."""
    windows = list_visible_windows(limit=limit)
    if not windows:
        return "Janelas visíveis: indisponível."
    active_title = next((str(w["title"]) for w in windows if w["active"]), "nenhuma")
    items = []
    for w in windows:
        flags = []
        if w["process"]:
            flags.append(str(w["process"]))
        if w.get("profile"):
            flags.append(f"perfil: {w['profile']}")
        if w["active"]:
            flags.append("ATIVA")
        if w["minimized"]:
            flags.append("minimizada")
        elif w["maximized"]:
            flags.append("maximizada")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        items.append(f"{w['title']}{suffix}")
    return f"Janela ativa: {active_title} | Janelas abertas: {'; '.join(items)}"


# ----------------------------------------------------------------------------- browser profiles
_BROWSER_PROCS = ("chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe")
_PROFILE_SUFFIXES = (" - Chrome", " - Google Chrome", " - Microsoft Edge", " - Edge", " - Brave")
_profile_cache: dict[int, Optional[str]] = {}


class _GUIDW(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUIDW:
    h = text.strip("{}").replace("-", "")
    return _GUIDW(int(h[0:8], 16), int(h[8:12], 16), int(h[12:16], 16), (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:])))


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUIDW), ("pid", wintypes.DWORD)]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
        ("p", ctypes.c_void_p), ("p2", ctypes.c_void_p),
    ]


def _read_relaunch_name(hwnd: int) -> Optional[str]:
    """Per-window taskbar name set by Chrome/Edge per profile, e.g. 'Pessoal - Chrome'."""
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx(None, 0)
    store = ctypes.c_void_p()
    iid = _guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")  # IPropertyStore
    if ctypes.windll.shell32.SHGetPropertyStoreForWindow(wintypes.HWND(hwnd), ctypes.byref(iid), ctypes.byref(store)) < 0 or not store:
        return None
    vtbl = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    try:
        key = _PROPERTYKEY(_guid("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"), 4)  # RelaunchDisplayNameResource
        pv = _PROPVARIANT()
        get_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(vtbl[5])
        if get_value(store, ctypes.byref(key), ctypes.byref(pv)) < 0:
            return None
        value = ctypes.wstring_at(pv.p) if pv.vt == 31 and pv.p else None  # VT_LPWSTR
        ole32.PropVariantClear(ctypes.byref(pv))
        return value
    finally:
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(store)


def window_profile(hwnd: Optional[int]) -> Optional[str]:
    """Browser profile name of a window ('Pessoal'), or None for non-browsers/unknown."""
    if not _IS_WINDOWS or not hwnd:
        return None
    if hwnd in _profile_cache:
        return _profile_cache[hwnd]
    name: Optional[str] = None
    try:
        if _get_process_name_for_hwnd(hwnd).lower() in _BROWSER_PROCS:
            raw = _read_relaunch_name(hwnd)
            if raw:
                name = raw
                for suffix in _PROFILE_SUFFIXES:
                    if name.endswith(suffix):
                        name = name[: -len(suffix)]
                        break
                name = name.strip() or None
    except Exception:
        name = None
    if len(_profile_cache) > 200:
        _profile_cache.clear()
    _profile_cache[hwnd] = name
    return name


def _taskbar_x_by_name() -> dict[str, int]:
    """Taskbar button name -> x position (left to right), via UI Automation. {} on failure."""
    try:
        from src.ui_tree import read_window_elements

        tray = _user32.FindWindowW("Shell_TrayWnd", None)
        return {el.name: el.left for el in read_window_elements(tray, max_elements=80, timeout=1.0) if el.name}
    except Exception:
        return {}


def _norm(text: str) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


_LEFT_WORDS = {"esquerda", "primeiro", "primeira", "left"}
_RIGHT_WORDS = {"direita", "segundo", "segunda", "ultimo", "ultima", "right"}
_OTHER_WORDS = {"outro", "outra", "other", "proximo", "proxima"}
_FILLER_WORDS = {
    "o", "a", "os", "as", "do", "da", "de", "dos", "das", "no", "na", "em", "pra", "para", "pro",
    "vai", "va", "ir", "janela", "perfil", "aba", "que", "esta", "ta", "la", "aquele", "aquela",
    "google", "navegador", "conta", "e", "lado", "mais",
}


def _taskbar_x(win: gw.BaseWindow, positions: dict[str, int]) -> int:
    profile = window_profile(getattr(win, "_hWnd", None))
    if profile:
        for name, x in positions.items():
            if _norm(name).startswith(_norm(profile)):
                return x
    return 10_000


def _resolve_natural(query: str, candidates: list[gw.BaseWindow]) -> Optional[gw.BaseWindow]:
    """Understand 'Chrome do Pessoal', 'o outro Chrome', 'Chrome da direita'."""
    import re

    words = re.findall(r"[a-z0-9.()@_-]+", _norm(query))
    side = "left" if _LEFT_WORDS & set(words) else "right" if _RIGHT_WORDS & set(words) else None
    other = bool(_OTHER_WORDS & set(words))
    core = [w for w in words if w not in _LEFT_WORDS | _RIGHT_WORDS | _OTHER_WORDS | _FILLER_WORDS]
    if not core:
        return None
    hits = []
    for win in candidates:
        hwnd = getattr(win, "_hWnd", None)
        hay = _norm(f"{win.title} {_get_process_name_for_hwnd(hwnd)} {window_profile(hwnd) or ''}")
        if all(tok in hay or (tok.endswith("s") and tok[:-1] in hay) for tok in core):
            hits.append(win)
    if not hits:
        return None
    if side and len(hits) > 1:
        positions = _taskbar_x_by_name()
        hits.sort(key=lambda w: _taskbar_x(w, positions))
        return hits[0] if side == "left" else hits[-1]
    if other and len(hits) > 1:
        fg = get_foreground_hwnd()
        for win in hits:
            if getattr(win, "_hWnd", None) != fg:
                return win
    if other and len(hits) == 1 and getattr(hits[0], "_hWnd", None) == get_foreground_hwnd():
        return None  # "the other one" does not exist
    return hits[0]


def find_window(title_query: str) -> Optional[gw.BaseWindow]:
    """Find the best matching window by title or process name.

    Candidates come in z-order (most recently used first), so among several Chrome windows
    (e.g. different profiles) the one the user used last wins.
    """
    query = title_query.strip().lower()
    if not query:
        return None
    candidates = _usable_windows()
    if not candidates:
        return None

    exact = [w for w in candidates if w.title.strip().lower() == query]
    if exact:
        return exact[0]

    # Multi-word requests may name a browser profile or a position ("Chrome do Pessoal",
    # "o outro Chrome", "Chrome da direita"): resolve those before plain substring matching.
    if " " in query.strip():
        natural = _resolve_natural(query, candidates)
        if natural is not None:
            return natural

    partial = [w for w in candidates if query in w.title.strip().lower()]
    proc_query = query if query.endswith(".exe") else query.replace(" ", "")
    proc_hits = [
        w
        for w in candidates
        if proc_query in _get_process_name_for_hwnd(getattr(w, "_hWnd", None)).lower()
    ]
    # An app name ("chrome", "edge") means the program, not a tab whose title mentions it
    # (an Edge tab titled "... Chrome ..." must not win over the real Chrome window).
    if proc_hits and (" " not in query or query.endswith(".exe")):
        return proc_hits[0]
    if partial:
        return partial[0]
    return proc_hits[0] if proc_hits else None


def _force_foreground(hwnd: int) -> bool:
    """Bring hwnd to the foreground without sending keystrokes (no Alt tap: it opened Chrome's menu).

    Uses the AttachThreadInput technique, then verifies with GetForegroundWindow().
    """
    if not _IS_WINDOWS:
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, _SW_RESTORE)
    fg = _user32.GetForegroundWindow()
    if fg == hwnd:
        return True
    # Windows only lets the process that produced the last input steal focus (e.g. while the
    # Start menu is open). A zero-distance relative mouse move counts as input and is harmless.
    try:
        _user32.mouse_event(0x0001, 0, 0, 0, 0)  # MOUSEEVENTF_MOVE, dx=dy=0
    except Exception:
        pass
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = _user32.GetWindowThreadProcessId(hwnd, None)
    attached: list[int] = []
    try:
        for tid in {fg_tid, tgt_tid}:
            if tid and tid != cur_tid and _user32.AttachThreadInput(cur_tid, tid, True):
                attached.append(tid)
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
        _user32.SetActiveWindow(hwnd)
    finally:
        for tid in attached:
            _user32.AttachThreadInput(cur_tid, tid, False)
    return _user32.GetForegroundWindow() == hwnd


def activate_window(win: gw.BaseWindow) -> bool:
    """Restore and focus a specific window; returns True only if it is really in front."""
    hwnd = getattr(win, "_hWnd", None)
    try:
        if getattr(win, "isMinimized", False):
            win.restore()
            time.sleep(0.12)
    except Exception:
        pass

    if _IS_WINDOWS and hwnd:
        for _ in range(3):
            if _force_foreground(hwnd):
                time.sleep(0.05)
                return True
            time.sleep(0.06)
        # Last resort: minimize + restore usually grants foreground rights.
        try:
            win.minimize()
            time.sleep(0.1)
            win.restore()
            time.sleep(0.15)
        except Exception:
            pass
        return get_foreground_hwnd() == hwnd

    try:
        win.activate()
        time.sleep(0.1)
        return True
    except Exception:
        return False


def focus_window(title_query: str) -> str:
    """Restore (if minimized) and bring a window to the foreground, verifying the result."""
    win = find_window(title_query)
    if win is None:
        return f"Janela '{title_query}' não encontrada. {format_window_context(limit=8)}"
    if activate_window(win):
        return f"Janela focada: '{win.title}'."
    return f"Falha ao focar '{win.title}': o Windows não trouxe a janela para frente."


def minimize_window(title_query: str) -> str:
    """Minimize a window by title or process name."""
    win = find_window(title_query)
    if win is None:
        return f"Janela '{title_query}' não encontrada para minimizar."
    try:
        win.minimize()
        time.sleep(0.12)
        return f"Janela minimizada: '{win.title}'."
    except Exception as exc:
        return f"Erro ao minimizar '{win.title}': {exc}"


def maximize_window(title_query: str) -> str:
    """Maximize and focus a window by title or process name."""
    win = find_window(title_query)
    if win is None:
        return f"Janela '{title_query}' não encontrada. {format_window_context(limit=8)}"
    focused = activate_window(win)
    try:
        if not getattr(win, "isMaximized", False):
            win.maximize()
            time.sleep(0.12)
        suffix = "" if focused else " (mas não ficou em primeiro plano)"
        return f"Janela maximizada: '{win.title}'{suffix}."
    except Exception as exc:
        return f"Erro ao maximizar '{win.title}': {exc}"
