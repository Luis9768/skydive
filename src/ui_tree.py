"""Read the foreground window's UI structure via Windows UI Automation (like Playwright for native apps).

Pure ctypes COM (no extra dependency). One cross-process call (FindAllBuildCache with a cache
request) fetches name / control type / bounds / state of every control, so it is fast enough
to run on every agent step. The agent then clicks an element by id at the exact center of
its bounding box instead of guessing pixels from the screenshot. Apps that expose no
structure (e.g. the AnyDesk remote screen, games, canvas) simply return few/no elements and
the agent falls back to the screenshot.
"""

import ctypes
import logging
import platform
import threading
from ctypes import POINTER, byref, c_int, c_void_p, wintypes
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

_HRESULT = ctypes.c_long
_IS_WINDOWS = platform.system() == "Windows"

# Property ids (UIAutomationClient.h)
_PID_BOUNDS = 30001
_PID_CONTROL_TYPE = 30003
_PID_NAME = 30005
_PID_HAS_FOCUS = 30008
_PID_ENABLED = 30010
_PID_OFFSCREEN = 30022
_TREE_SCOPE_DESCENDANTS = 4

CONTROL_TYPES = {
    50000: "Botão", 50002: "Caixa de seleção", 50003: "Lista suspensa", 50004: "Campo de texto",
    50005: "Link", 50007: "Item de lista", 50011: "Item de menu", 50013: "Opção",
    50015: "Slider", 50016: "Spinner", 50019: "Aba", 50020: "Texto", 50024: "Item de árvore",
    50029: "Item de dados", 50031: "Botão dividido", 50035: "Cabeçalho", 50006: "Imagem",
}
# Types worth listing for the model (interactive, or short readable text).
_INTERACTIVE = {50000, 50002, 50003, 50004, 50005, 50007, 50011, 50013, 50015, 50016, 50019, 50024, 50029, 50031, 50035}


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, text: str) -> "_GUID":
        h = text.strip("{}").replace("-", "")
        return cls(int(h[0:8], 16), int(h[8:12], 16), int(h[12:16], 16), (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:])))


_CLSID_CUIAutomation = _GUID.parse("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
_IID_IUIAutomation = _GUID.parse("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")


def _vcall(obj: c_void_p, index: int, *sig_and_args):  # type: ignore[no-untyped-def]
    argtypes = sig_and_args[0::2]
    args = sig_and_args[1::2]
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(_HRESULT, c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _release(obj: c_void_p) -> None:
    if obj:
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(vtbl[2])(obj)


def _ok(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"UIA {what} falhou (0x{hr & 0xFFFFFFFF:08X})")


@dataclass(frozen=True)
class UIElement:
    """One on-screen control of the foreground window (pixel bounds in screen coordinates)."""

    element_id: int
    name: str
    control_type: str
    left: int
    top: int
    right: int
    bottom: int
    enabled: bool = True
    focused: bool = False

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2


# IUIAutomation vtable
_IUIA_ELEMENT_FROM_HANDLE = 6
_IUIA_CONTROL_VIEW_CONDITION = 18
_IUIA_CREATE_CACHE_REQUEST = 20
# IUIAutomationCacheRequest
_CR_ADD_PROPERTY = 3
# IUIAutomationElement
_EL_FIND_ALL_BUILD_CACHE = 8
_EL_CACHED_CONTROL_TYPE = 53
_EL_CACHED_NAME = 55
_EL_CACHED_HAS_FOCUS = 58
_EL_CACHED_ENABLED = 60
_EL_CACHED_OFFSCREEN = 70
_EL_CACHED_BOUNDS = 75
# IUIAutomationElementArray
_ARR_LENGTH = 3
_ARR_GET = 4


def _read_tree(hwnd: int, max_elements: int, name_limit: int = 60) -> list[UIElement]:
    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    oleaut32.SysFreeString.argtypes = [c_void_p]
    hr_init = ole32.CoInitializeEx(None, 0)  # MTA, as recommended for UIA clients
    to_release: list[c_void_p] = []
    try:
        uia = c_void_p()
        _ok(ole32.CoCreateInstance(byref(_CLSID_CUIAutomation), None, 1, byref(_IID_IUIAutomation), byref(uia)), "CoCreateInstance")
        to_release.append(uia)

        root = c_void_p()
        _ok(_vcall(uia, _IUIA_ELEMENT_FROM_HANDLE, wintypes.HWND, wintypes.HWND(hwnd), POINTER(c_void_p), byref(root)), "ElementFromHandle")
        to_release.append(root)

        cond = c_void_p()
        _ok(_vcall(uia, _IUIA_CONTROL_VIEW_CONDITION, POINTER(c_void_p), byref(cond)), "ControlViewCondition")
        to_release.append(cond)

        cache = c_void_p()
        _ok(_vcall(uia, _IUIA_CREATE_CACHE_REQUEST, POINTER(c_void_p), byref(cache)), "CreateCacheRequest")
        to_release.append(cache)
        for pid in (_PID_NAME, _PID_CONTROL_TYPE, _PID_BOUNDS, _PID_ENABLED, _PID_OFFSCREEN, _PID_HAS_FOCUS):
            _ok(_vcall(cache, _CR_ADD_PROPERTY, c_int, pid), "AddProperty")

        arr = c_void_p()
        _ok(
            _vcall(
                root, _EL_FIND_ALL_BUILD_CACHE,
                c_int, _TREE_SCOPE_DESCENDANTS, c_void_p, cond, c_void_p, cache, POINTER(c_void_p), byref(arr),
            ),
            "FindAllBuildCache",
        )
        if not arr:
            return []
        to_release.append(arr)
        length = c_int()
        _ok(_vcall(arr, _ARR_LENGTH, POINTER(c_int), byref(length)), "Length")

        out: list[UIElement] = []
        for i in range(length.value):
            el = c_void_p()
            if _vcall(arr, _ARR_GET, c_int, i, POINTER(c_void_p), byref(el)) < 0 or not el:
                continue
            try:
                ctype = c_int()
                offscreen = c_int()
                enabled = c_int()
                focused = c_int()
                rect = wintypes.RECT()
                _vcall(el, _EL_CACHED_CONTROL_TYPE, POINTER(c_int), byref(ctype))
                if ctype.value not in _INTERACTIVE:
                    continue
                _vcall(el, _EL_CACHED_OFFSCREEN, POINTER(c_int), byref(offscreen))
                if offscreen.value:
                    continue
                _vcall(el, _EL_CACHED_BOUNDS, POINTER(wintypes.RECT), byref(rect))
                if rect.right - rect.left < 3 or rect.bottom - rect.top < 3:
                    continue
                bstr = c_void_p()
                _vcall(el, _EL_CACHED_NAME, POINTER(c_void_p), byref(bstr))
                name = ""
                if bstr.value:
                    name = ctypes.wstring_at(bstr.value)
                    oleaut32.SysFreeString(bstr)
                name = " ".join(name.split())
                _vcall(el, _EL_CACHED_ENABLED, POINTER(c_int), byref(enabled))
                _vcall(el, _EL_CACHED_HAS_FOCUS, POINTER(c_int), byref(focused))
                if not name and ctype.value != 50004:  # unnamed non-edit controls are useless to the model
                    continue
                out.append(
                    UIElement(
                        element_id=len(out) + 1,
                        name=name[:name_limit],
                        control_type=CONTROL_TYPES.get(ctype.value, "Controle"),
                        left=rect.left, top=rect.top, right=rect.right, bottom=rect.bottom,
                        enabled=bool(enabled.value),
                        focused=bool(focused.value),
                    )
                )
                if len(out) >= max_elements:
                    break
            finally:
                _release(el)
        return out
    finally:
        for obj in reversed(to_release):
            _release(obj)
        if hr_init in (0, 1):
            ole32.CoUninitialize()


def read_window_elements(
    hwnd: Optional[int], max_elements: int = 80, timeout: float = 1.2, name_limit: int = 60
) -> list[UIElement]:
    """Return visible interactive controls of `hwnd`, or [] on any error/timeout.
    Names are cut at `name_limit` characters (short for the model's prompt).

    Runs in a helper thread with a hard timeout so a slow/hung app can never stall a step.
    """
    if not _IS_WINDOWS or not hwnd:
        return []
    result: list[list[UIElement]] = []

    def _work() -> None:
        try:
            result.append(_read_tree(hwnd, max_elements, name_limit))
        except Exception as exc:
            logger.debug("UIA indisponível: %s", exc)

    t = threading.Thread(target=_work, name="jarvis-uia", daemon=True)
    t.start()
    t.join(timeout)
    return result[0] if result else []


def format_elements(
    elements: list[UIElement], screen_w: int, screen_h: int, left: int = 0, top: int = 0
) -> str:
    """Compact numbered list for the prompt, with normalized (0..1000) centers."""
    lines = []
    for el in elements:
        cx, cy = el.center
        nx = round((cx - left) / max(1, screen_w - 1) * 1000)
        ny = round((cy - top) / max(1, screen_h - 1) * 1000)
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            continue
        flags = "" if el.enabled else " [desabilitado]"
        if el.focused:
            flags += " [foco]"
        label = f" '{el.name}'" if el.name else ""
        lines.append(f"[{el.element_id}] {el.control_type}{label} ({nx},{ny}){flags}")
    return "\n".join(lines)
