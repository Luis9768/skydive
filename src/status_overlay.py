"""Jarvis floating orb: an animated, draggable status window ("ouvindo / executando / confirme").

Runs in its OWN process (`python -m src.status_overlay --parent-pid N`), fed JSON lines on
stdin by `StatusIndicator` in the voice process, so a crash or hang here can never affect the
voice or the agent. It closes by itself as soon as the voice process is gone: stdin closes, and
it also watches the parent process every frame (closing the terminal ends both at once).

The orb (see `src/orb.py`) has holographic HUD rings and voice waves that follow the
microphone. Drag it anywhere; the position is saved in `.skydive_overlay.json`. It never
interferes with the agent:
- never takes focus; only the orb itself catches the mouse, and only while Jarvis is idle;
  while a task runs or waits for confirmation it is fully click-through;
- excluded from screen capture (WDA_EXCLUDEFROMCAPTURE), so Gemini never sees it;
- no title, no taskbar button, no Alt-Tab entry (ignored by the agent's window lists).
"""

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Optional

# state -> (unused legacy colour, label, icon)
STATES = {
    "conectando": ("", "Jarvis conectando…", ""),
    "reconectando": ("", "Reconectando…", ""),
    "ouvindo": ("", "Jarvis ouvindo", ""),
    "executando": ("", "Executando", ""),
    "confirmar": ("", "Diga “confirma” ou “não”", "?"),
    "parado": ("", "Parado", "■"),
    "erro": ("", "Erro", "!"),
}
MIN_HOLD = {"parado": 2.5, "erro": 2.5, "executando": 0.8}
MAX_TEXT = 46


class StatusIndicator:
    """Client used by the voice process. Every method is best-effort and never raises/blocks."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.platform == "win32"
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._queue: "queue.Queue[Optional[dict[str, object]]]" = queue.Queue(maxsize=64)
        self._last: Optional[tuple[str, str]] = None
        self._lock = threading.Lock()
        self._last_level = 0.0

    def start(self) -> None:
        if not self.enabled or self._proc is not None:
            return
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "src.status_overlay", "--parent-pid", str(os.getpid())],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                creationflags=flags,
            )
            threading.Thread(target=self._writer, name="status-overlay-writer", daemon=True).start()
        except Exception:
            self._proc = None

    def _writer(self) -> None:
        proc = self._proc
        while proc is not None:
            msg = self._queue.get()
            if msg is None:
                break
            try:
                assert proc.stdin is not None
                proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except Exception:
                break

    def _put(self, msg: Optional[dict[str, object]]) -> None:
        if self._proc is None:
            return
        try:
            self._queue.put_nowait(msg)
        except queue.Full:
            pass

    def set(self, state: str, detail: str = "") -> None:
        detail = " ".join(str(detail or "").split())
        with self._lock:
            if self._last == (state, detail):
                return
            self._last = (state, detail)
        self._put({"state": state, "detail": detail})

    def level(self, value: float) -> None:
        """Microphone level 0..1 (throttled to ~10/s) so the orb reacts to the voice."""
        now = time.monotonic()
        if now - self._last_level < 0.1:
            return
        self._last_level = now
        self._put({"level": round(max(0.0, min(1.0, value)), 3)})

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


# --------------------------------------------------------------------------- overlay process
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POS_PATH = os.path.join(ROOT_DIR, ".skydive_overlay.json")
WIN_W, WIN_H = 300, 186      # window (transparent where nothing is drawn)
ORB = 150                    # orb image size inside the window (halo included)
ORB_CX, ORB_CY = WIN_W // 2, 78
GRAB_R = 36                  # radius around the orb centre that catches the mouse
PILL_Y = 152
PILL_ENTER, PILL_EXIT = 0.22, 0.15  # exit faster than enter
FRAME_MS = 40


def text_for(state: str, detail: str) -> tuple[str, str]:
    label = STATES.get(state, STATES["ouvindo"])[1]
    if detail and state in ("executando", "confirmar", "erro", "reconectando"):
        d = detail if len(detail) <= MAX_TEXT else detail[: MAX_TEXT - 1] + "…"
        return (label + (":" if state == "executando" else " ·"), d)
    return (label, "")


def _load_pos() -> Optional[tuple[int, int]]:
    try:
        with open(POS_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return int(d["x"]), int(d["y"])
    except Exception:
        return None


def _save_pos(x: int, y: int) -> None:
    try:
        with open(POS_PATH, "w", encoding="utf-8") as fh:
            json.dump({"x": x, "y": y}, fh)
    except Exception:
        pass


def clamp_window(x: int, y: int, area: tuple[int, int, int, int]) -> tuple[int, int]:
    """Keep the whole window (orb and its label) on screen."""
    l, t, r, b = area
    x = max(l, min(x, r - WIN_W))
    y = max(t, min(y, b - WIN_H))
    return x, y


def run_overlay(parent_pid: Optional[int] = None) -> None:
    import ctypes
    from ctypes import wintypes

    from PIL import Image

    from src.orb import look_for, pill_image, premultiplied_bgra, render_orb

    user32, gdi32, kernel32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON), ("hCursor", ctypes.c_void_p), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                    ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.GetDC.restype = ctypes.c_void_p
    user32.GetDC.argtypes = [wintypes.HWND]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateDIBSection.restype = ctypes.c_void_p
    gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD]
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.SIZE),
                                           ctypes.c_void_p, ctypes.POINTER(wintypes.POINT), wintypes.DWORD,
                                           ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, wintypes.UINT]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    def work_area() -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
        return rect.left, rect.top, rect.right, rect.bottom

    def animations_on() -> bool:
        flag = ctypes.c_int(1)
        try:
            user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(flag), 0)  # SPI_GETCLIENTAREAANIMATION
        except Exception:
            return True
        return bool(flag.value)

    parent = kernel32.OpenProcess(0x00100000, False, parent_pid) if parent_pid else None  # SYNCHRONIZE

    def parent_gone() -> bool:
        return bool(parent) and kernel32.WaitForSingleObject(parent, 0) == 0  # WAIT_OBJECT_0

    inbox: "queue.Queue[dict[str, object]]" = queue.Queue()

    def reader() -> None:
        for raw in sys.stdin.buffer:
            try:
                inbox.put(json.loads(raw.decode("utf-8")))
            except Exception:
                continue
        inbox.put({"quit": True})  # parent closed the pipe / died

    # Start reading stdin only after every import is done: on Windows a thread blocked on the
    # stdin pipe can stall a later import (numpy) until the pipe closes.
    threading.Thread(target=reader, daemon=True).start()

    animate = animations_on()
    t0 = time.monotonic()
    st: dict[str, object] = {
        "state": "conectando", "detail": "", "since": t0, "level": 0.0, "pending": None,
        "pill_img": None, "pill_alpha": 0.0, "pill_from": 0.0, "pill_to": 0.0, "pill_t0": t0, "pill_next": None,
        "through": None, "moving": False, "switching": False,
    }

    WM_DESTROY, WM_TIMER, WM_NCHITTEST, WM_MOUSEACTIVATE = 0x0002, 0x0113, 0x0084, 0x0021
    WM_NCLBUTTONDBLCLK, WM_ENTERSIZEMOVE, WM_EXITSIZEMOVE, WM_NCRBUTTONUP = 0x00A3, 0x0231, 0x0232, 0x00A5

    hwnd_box: list[int] = [0]

    def set_click_through(on: bool) -> None:
        if st["through"] == on or not hwnd_box[0]:
            return
        style = user32.GetWindowLongW(hwnd_box[0], -20)
        user32.SetWindowLongW(hwnd_box[0], -20, (style | 0x20) if on else (style & ~0x20))
        st["through"] = on

    def save_window_pos() -> None:
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd_box[0], ctypes.byref(r))
        x, y = clamp_window(r.left, r.top, work_area())
        if (x, y) != (r.left, r.top):
            user32.SetWindowPos(hwnd_box[0], None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010)  # NOSIZE|NOZORDER|NOACTIVATE
        _save_pos(x, y)

    def set_state(state: str, detail: str) -> None:
        now = time.monotonic()
        st.update(state=state, detail=detail, since=now, pending=None)
        head, tail = text_for(state, detail)  # label always on, like the old pill
        img = pill_image(head, tail, look_for(state).color, WIN_W - 8) if head else None
        # crossfade: fade the old label out (fast), then the new one in (slower)
        st["pill_next"] = img
        st["switching"] = True
        st["pill_from"], st["pill_to"], st["pill_t0"] = float(st["pill_alpha"]), 0.0, now  # type: ignore[arg-type]

    def apply(msg: dict[str, object]) -> None:
        if "level" in msg:
            st["level"] = 0.6 * float(st["level"]) + 0.4 * float(msg["level"])  # type: ignore[arg-type]
            return
        state, detail = str(msg.get("state", "ouvindo")), str(msg.get("detail", ""))
        hold = MIN_HOLD.get(str(st["state"]), 0.0)
        urgent = state in ("confirmar", "parado", "erro", "executando")
        if not urgent and time.monotonic() - float(st["since"]) < hold:  # type: ignore[arg-type]
            st["pending"] = (state, detail)
            return
        set_state(state, detail)

    def pill_step(now: float) -> None:
        """Label crossfade: old one fades out fast, then the new one fades in (eased)."""
        a0, a1 = float(st["pill_from"]), float(st["pill_to"])  # type: ignore[arg-type]
        dur = PILL_ENTER if a1 > a0 else PILL_EXIT
        k = 1.0 if (not animate or a0 == a1) else min(1.0, (now - float(st["pill_t0"])) / dur)  # type: ignore[arg-type]
        ease = (1 - (1 - k) ** 3) if a1 > a0 else k ** 3
        st["pill_alpha"] = a0 + (a1 - a0) * ease
        if st["switching"] and k >= 1.0:  # fade-out finished: swap in the new label
            st["switching"] = False
            st["pill_img"] = st["pill_next"]
            st["pill_next"] = None
            if st["pill_img"] is not None:
                st["pill_from"], st["pill_to"], st["pill_t0"] = 0.0, 1.0, now
                st["pill_alpha"] = 0.0

    def frame(now: float) -> Image.Image:
        canvas = Image.new("RGBA", (WIN_W, WIN_H), (0, 0, 0, 0))
        orb = render_orb(ORB, str(st["state"]), now - t0, float(st["level"]), animate)  # type: ignore[arg-type]
        canvas.alpha_composite(orb, (ORB_CX - ORB // 2, ORB_CY - ORB // 2))
        pill = st["pill_img"]
        alpha = float(st["pill_alpha"])  # type: ignore[arg-type]
        if pill is not None and alpha > 0.02:
            p = pill.copy()  # type: ignore[union-attr]
            if alpha < 0.99:
                p.putalpha(p.getchannel("A").point(lambda v: int(v * alpha)))
            px = max(0, min(ORB_CX - p.width // 2, WIN_W - p.width))
            slide = int(6 * (1 - alpha))
            canvas.alpha_composite(p, (px, PILL_Y - p.height // 2 + slide))
        return canvas

    hdc_screen = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), WIN_W, -WIN_H, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    gdi32.SelectObject(hdc_mem, hbmp)
    blend = BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, per-pixel alpha
    size = wintypes.SIZE(WIN_W, WIN_H)
    src = wintypes.POINT(0, 0)

    def push(img: Image.Image) -> None:
        data = premultiplied_bgra(img)
        ctypes.memmove(bits, data, len(data))
        user32.UpdateLayeredWindow(hwnd_box[0], hdc_screen, None, ctypes.byref(size), hdc_mem,
                                   ctypes.byref(src), 0, ctypes.byref(blend), 2)  # ULW_ALPHA

    def update_hit_area() -> None:
        """Only the orb catches the mouse, and only while Jarvis is idle."""
        acting = str(st["state"]) in ("executando", "confirmar")
        if st["moving"]:
            set_click_through(False)
            return
        if acting:
            set_click_through(True)
            return
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd_box[0], ctypes.byref(r))
        dx, dy = pt.x - (r.left + ORB_CX), pt.y - (r.top + ORB_CY)
        set_click_through(dx * dx + dy * dy > GRAB_R * GRAB_R)

    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    last_top_check = [0.0]

    def keep_on_top(now: float) -> None:
        """Windows sometimes demotes a topmost window (Win+D, some app switches): put it back.

        Only when a normal (non-topmost) window ended up above the orb, so other
        always-on-top apps are left alone. Never activates the orb.
        """
        if now - last_top_check[0] < 1.0 or st["moving"]:
            return
        last_top_check[0] = now
        h = user32.GetWindow(hwnd_box[0], 3)  # GW_HWNDPREV: walk up the z-order
        for _ in range(500):
            if not h:
                return
            if user32.IsWindowVisible(h) and not (user32.GetWindowLongW(h, -20) & 0x8):
                user32.SetWindowPos(hwnd_box[0], wintypes.HWND(-1), 0, 0, 0, 0,
                                    0x0001 | 0x0002 | 0x0010 | 0x0200)  # NOSIZE|NOMOVE|NOACTIVATE|NOOWNERZORDER
                return
            h = user32.GetWindow(h, 3)

    def tick() -> None:
        if parent_gone():
            user32.DestroyWindow(hwnd_box[0])
            return
        try:
            while True:
                msg = inbox.get_nowait()
                if msg.get("quit"):
                    user32.DestroyWindow(hwnd_box[0])
                    return
                apply(msg)
        except queue.Empty:
            pass
        now = time.monotonic()
        if st["pending"] and now - float(st["since"]) >= MIN_HOLD.get(str(st["state"]), 0.0):  # type: ignore[arg-type]
            s_, d_ = st["pending"]  # type: ignore[misc]
            set_state(s_, d_)
        st["level"] = float(st["level"]) * 0.86  # type: ignore[arg-type]
        pill_step(now)
        keep_on_top(now)
        update_hit_area()
        push(frame(now))

    def wndproc(hwnd, msg, wparam, lparam):  # noqa: ANN001
        try:
            if msg == WM_TIMER:
                tick()
                return 0
            if msg == WM_NCHITTEST:
                return 2  # HTCAPTION: drag the orb with the native move loop
            if msg == WM_MOUSEACTIVATE:
                return 3  # MA_NOACTIVATE
            if msg in (WM_NCLBUTTONDBLCLK, WM_NCRBUTTONUP):
                return 0  # no maximize / system menu
            if msg == WM_ENTERSIZEMOVE:
                st["moving"] = True
                return 0
            if msg == WM_EXITSIZEMOVE:
                st["moving"] = False
                save_window_pos()
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            if os.environ.get("JARVIS_OVERLAY_DEBUG") == "1":
                import traceback

                traceback.print_exc()
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(wndproc)
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = "JarvisOrb"
    wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32649))  # IDC_HAND
    user32.RegisterClassExW(ctypes.byref(wc))
    area = work_area()
    pos = _load_pos() or (area[2] - WIN_W, area[3] - WIN_H)
    x, y = clamp_window(pos[0], pos[1], area)
    dbg = os.environ.get("JARVIS_OVERLAY_DEBUG") == "1"
    ex = 0x80 | 0x08000000 | 0x8  # TOOLWINDOW | NOACTIVATE | TOPMOST (LAYERED added below)
    hwnd = user32.CreateWindowExW(ex, "JarvisOrb", "", 0x80000000, x, y, WIN_W, WIN_H, None, None, hinst, None)
    hwnd_box[0] = hwnd
    # Capture exclusion must be set BEFORE the window becomes layered (Windows refuses it after).
    if os.environ.get("JARVIS_OVERLAY_CAPTURABLE") != "1":  # only for taking a preview picture
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        ok_aff = user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE (Win10 2004+)
        if dbg:
            print("affinity", ok_aff, file=sys.stderr, flush=True)
    user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | 0x80000)  # WS_EX_LAYERED
    if os.environ.get("JARVIS_OVERLAY_DEBUG") == "1":
        print(round(time.monotonic() - t0, 2), "hwnd", hwnd, "err", kernel32.GetLastError(), file=sys.stderr, flush=True)
    set_state("conectando", "")
    if dbg:
        print(round(time.monotonic() - t0, 2), "state", file=sys.stderr, flush=True)
    first = frame(time.monotonic())
    if dbg:
        print(round(time.monotonic() - t0, 2), "frame", file=sys.stderr, flush=True)
    push(first)
    if dbg:
        print(round(time.monotonic() - t0, 2), "push", file=sys.stderr, flush=True)
    user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE (may be ignored for a console-less child...)
    # ...so show it explicitly too: topmost, no activation.
    ok = user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
    if os.environ.get("JARVIS_OVERLAY_DEBUG") == "1":
        print(round(time.monotonic() - t0, 2), "setwindowpos", ok, kernel32.GetLastError(), "visible", user32.IsWindowVisible(hwnd), file=sys.stderr, flush=True)
    user32.SetTimer(hwnd, 1, FRAME_MS, None)
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    pid: Optional[int] = None
    if "--parent-pid" in sys.argv:
        try:
            pid = int(sys.argv[sys.argv.index("--parent-pid") + 1])
        except (IndexError, ValueError):
            pid = None
    run_overlay(pid)
