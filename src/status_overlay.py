"""Floating status pill ("Skydive ouvindo / executando / confirme"), always on top.

Runs in its OWN process (`python -m src.status_overlay`), fed JSON lines on stdin by
`StatusIndicator` in the voice process, so a crash or hang here can never affect voice or
the agent. It exits by itself when the voice process goes away (stdin closes).

The window never interferes with the agent:
- click-through and non-activating (clicks pass to the app underneath; never takes focus);
- excluded from screen capture (WDA_EXCLUDEFROMCAPTURE), so Gemini never sees it;
- no title, no taskbar button, no Alt-Tab entry, under 50 px tall (ignored by window lists).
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

# state -> (orb color, label prefix, icon)
STATES = {
    "conectando": ("#8b93a7", "Conectando…", "…"),
    "reconectando": ("#8b93a7", "Reconectando…", "…"),
    "ouvindo": ("#338ced", "Skydive ouvindo", ""),
    "executando": ("#f47230", "Executando", ""),
    "confirmar": ("#fbb315", "Diga “confirma” ou “não”", "?"),
    "parado": ("#dc3c3d", "Parado", "■"),
    "erro": ("#dc3c3d", "Erro", "!"),
}
MIN_HOLD = {"parado": 2.5, "erro": 2.5, "executando": 0.8}
PILL_H = 40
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
                [sys.executable, "-m", "src.status_overlay"],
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
def _apply_window_styles(hwnd: int) -> None:
    import ctypes

    user32 = ctypes.windll.user32
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
    WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80, 0x08000000, 0x8
    user32.GetWindowLongW.restype = ctypes.c_long
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    HWND_TOPMOST = ctypes.c_void_p(-1)
    SWP = 0x0001 | 0x0002 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOACTIVATE|FRAMECHANGED
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP)
    if os.environ.get("SKYDIVE_OVERLAY_CAPTURABLE") == "1":  # only for taking a preview picture
        return
    try:
        user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE (Win10 2004+)
    except Exception:
        pass


def _work_area() -> tuple[int, int, int, int]:
    import ctypes
    from ctypes import wintypes

    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def run_overlay() -> None:
    import tkinter as tk
    import tkinter.font as tkfont

    KEY = "#010203"
    root = tk.Tk()
    root.title("")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-transparentcolor", KEY)
    root.attributes("-alpha", 0.95)
    root.configure(bg=KEY)
    canvas = tk.Canvas(root, bg=KEY, highlightthickness=0, bd=0, height=PILL_H)
    canvas.pack(fill="both", expand=True)
    font = tkfont.Font(family="Segoe UI", size=10, weight="bold")
    small = tkfont.Font(family="Segoe UI", size=10)

    inbox: "queue.Queue[dict[str, object]]" = queue.Queue()

    def reader() -> None:
        for raw in sys.stdin.buffer:
            try:
                inbox.put(json.loads(raw.decode("utf-8")))
            except Exception:
                continue
        inbox.put({"quit": True})  # parent closed the pipe / died

    threading.Thread(target=reader, daemon=True).start()

    st = {"state": "conectando", "detail": "", "since": time.monotonic(), "level": 0.0, "pending": None, "width": 0}

    def text_for(state: str, detail: str) -> tuple[str, str]:
        label = STATES.get(state, STATES["ouvindo"])[1]
        if detail and state in ("executando", "confirmar", "erro", "reconectando"):
            d = detail if len(detail) <= MAX_TEXT else detail[: MAX_TEXT - 1] + "…"
            return (label + (":" if state == "executando" else " ·"), d)
        return (label, "")

    def layout(width: int) -> None:
        l, _t, r, b = _work_area()
        x = l + (r - l - width) // 2
        y = b - PILL_H - 12
        root.geometry(f"{width}x{PILL_H}+{x}+{y}")

    def draw(t: float) -> None:
        state = st["state"]
        color, _label, icon = STATES.get(state, STATES["ouvindo"])
        head, tail = text_for(state, st["detail"])
        tw = font.measure(head) + (small.measure(" " + tail) if tail else 0)
        width = max(150, min(460, 52 + tw + 18))
        if width != st["width"]:
            st["width"] = width
            canvas.config(width=width)
            layout(width)
        canvas.delete("all")
        h, r = PILL_H, PILL_H // 2
        bg, border = "#15171d", "#2b303b"
        canvas.create_oval(0, 0, h - 1, h - 1, fill=bg, outline=border)
        canvas.create_oval(width - h, 0, width - 1, h - 1, fill=bg, outline=border)
        canvas.create_rectangle(r, 0, width - r, h - 1, fill=bg, outline="")
        canvas.create_line(r, 0, width - r, 0, fill=border)
        canvas.create_line(r, h - 1, width - r, h - 1, fill=border)
        cx, cy = r + 2, r
        if state == "ouvindo":
            lvl = st["level"]
            breathe = 0.5 + 0.5 * math.sin(t * 2.2)
            rad = 8 + 2 * breathe + 7 * lvl
            canvas.create_oval(cx - rad - 3, cy - rad - 3, cx + rad + 3, cy + rad + 3, outline=color, width=1)
            canvas.create_oval(cx - 8, cy - 8, cx + 8, cy + 8, fill=color, outline="")
        elif state == "executando":
            canvas.create_oval(cx - 7, cy - 7, cx + 7, cy + 7, fill=color, outline="")
            start = (t * 360) % 360
            canvas.create_arc(cx - 13, cy - 13, cx + 13, cy + 13, start=-start, extent=110, style="arc", outline=color, width=3)
        elif state == "confirmar":
            pulse = 0.5 + 0.5 * math.sin(t * 5)
            rad = 10 + 3 * pulse
            canvas.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, outline=color, width=2)
            canvas.create_oval(cx - 9, cy - 9, cx + 9, cy + 9, fill=color, outline="")
        elif state in ("conectando", "reconectando"):
            for i in range(3):
                a = t * 4 + i * 2.1
                canvas.create_oval(cx + 9 * math.cos(a) - 2.5, cy + 9 * math.sin(a) - 2.5,
                                   cx + 9 * math.cos(a) + 2.5, cy + 9 * math.sin(a) + 2.5, fill=color, outline="")
        else:
            canvas.create_oval(cx - 10, cy - 10, cx + 10, cy + 10, fill=color, outline="")
        if icon and state not in ("conectando", "reconectando"):
            canvas.create_text(cx, cy, text=icon, fill="#15171d", font=font)
        x = r + 22
        canvas.create_text(x, cy, text=head, anchor="w", fill="#f1f3f7", font=font)
        if tail:
            canvas.create_text(x + font.measure(head) + small.measure(" "), cy, text=tail, anchor="w", fill="#aab1c0", font=small)

    def apply(msg: dict[str, object]) -> None:
        if "level" in msg:
            st["level"] = 0.6 * st["level"] + 0.4 * float(msg["level"])  # type: ignore[arg-type]
            return
        state = str(msg.get("state", "ouvindo"))
        detail = str(msg.get("detail", ""))
        hold = MIN_HOLD.get(st["state"], 0.0)
        urgent = state in ("confirmar", "parado", "erro")
        if not urgent and time.monotonic() - st["since"] < hold:
            st["pending"] = (state, detail)
            return
        st.update(state=state, detail=detail, since=time.monotonic(), pending=None)

    def tick() -> None:
        try:
            while True:
                msg = inbox.get_nowait()
                if msg.get("quit"):
                    root.destroy()
                    return
                apply(msg)
        except queue.Empty:
            pass
        if st["pending"] and time.monotonic() - st["since"] >= MIN_HOLD.get(st["state"], 0.0):
            s, d = st["pending"]
            st.update(state=s, detail=d, since=time.monotonic(), pending=None)
        st["level"] *= 0.85
        draw(time.monotonic())
        root.after(40, tick)

    root.update_idletasks()
    draw(time.monotonic())
    root.update_idletasks()
    try:
        _apply_window_styles(int(root.wm_frame(), 16))
    except Exception:
        pass
    root.after(40, tick)
    root.mainloop()


if __name__ == "__main__":
    run_overlay()
