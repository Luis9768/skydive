"""Floating status pill ("Skydive ouvindo / executando / confirme"), always on top.

Runs in its OWN process (`python -m src.status_overlay`), fed JSON lines on stdin by
`StatusIndicator` in the voice process, so a crash or hang here can never affect voice or
the agent. It exits by itself when the voice process goes away (stdin closes).

It is a small animated emblem (the parachuting cursor) that the user can drag anywhere;
the position is remembered in `.skydive_overlay.json`. It never interferes with the agent:
- never takes focus; while a task runs or waits for confirmation it is click-through, so the
  agent's clicks and scrolls reach the app underneath;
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
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRAMES_PATH = os.path.join(ROOT_DIR, "assets", "badge_frames.png")
POS_PATH = os.path.join(ROOT_DIR, ".skydive_overlay.json")
BADGE = 72            # emblem size (px), must match assets/make_icons.py BADGE_PX
PAD = 7               # room for the state ring around the emblem
BOX = BADGE + 2 * PAD
# Ring/accent colour per state (status colours always come with a text label).
RING = {
    "conectando": "#8b93a7", "reconectando": "#8b93a7", "ouvindo": "#00e5ff",
    "executando": "#00e5ff", "confirmar": "#fbb315", "parado": "#dc3c3d", "erro": "#dc3c3d",
}
# Seconds per sway loop: calm when listening, lively while working.
LOOP_SECONDS = {"ouvindo": 2.6, "conectando": 2.6, "reconectando": 2.6, "executando": 1.2, "confirmar": 1.8}
PILL_ENTER, PILL_EXIT = 0.22, 0.15  # exit faster than enter


def _user32():
    import ctypes

    u = ctypes.windll.user32
    u.GetWindowLongW.restype = ctypes.c_long
    return u


def _apply_window_styles(hwnd: int) -> None:
    """No focus, no taskbar/Alt-Tab, always on top, invisible to screen capture."""
    import ctypes

    user32 = _user32()
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80000, 0x80, 0x08000000, 0x8
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST)
    user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0020)
    if os.environ.get("SKYDIVE_OVERLAY_CAPTURABLE") == "1":  # only for taking a preview picture
        return
    try:
        user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE (Win10 2004+)
    except Exception:
        pass


def _set_click_through(hwnd: int, on: bool) -> None:
    """While the agent acts, clicks and wheel must pass through the emblem to the app below."""
    user32 = _user32()
    style = user32.GetWindowLongW(hwnd, -20)
    new = (style | 0x20) if on else (style & ~0x20)
    if new != style:
        user32.SetWindowLongW(hwnd, -20, new)


def _work_area() -> tuple[int, int, int, int]:
    import ctypes
    from ctypes import wintypes

    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def _animations_enabled() -> bool:
    """Respect Windows 'Show animations' (reduced motion)."""
    import ctypes

    flag = ctypes.c_int(1)
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(flag), 0)  # SPI_GETCLIENTAREAANIMATION
    except Exception:
        return True
    return bool(flag.value)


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


def _ease_out(t: float) -> float:
    return 1 - (1 - t) ** 3


def _ease_in(t: float) -> float:
    return t ** 3


def run_overlay() -> None:
    import tkinter as tk
    import tkinter.font as tkfont

    KEY = "#010203"
    root = tk.Tk()
    root.title("")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-transparentcolor", KEY)
    root.configure(bg=KEY)
    canvas = tk.Canvas(root, bg=KEY, highlightthickness=0, bd=0, width=BOX, height=BOX, cursor="fleur")
    canvas.pack(fill="both", expand=True)
    font = tkfont.Font(family="Segoe UI", size=10, weight="bold")
    small = tkfont.Font(family="Segoe UI", size=10)

    frames: list[tk.PhotoImage] = []
    try:
        sheet = tk.PhotoImage(file=FRAMES_PATH)
        for i in range(sheet.width() // BADGE):
            f = tk.PhotoImage(width=BADGE, height=BADGE)
            f.tk.call(f, "copy", sheet, "-from", i * BADGE, 0, (i + 1) * BADGE, BADGE)
            frames.append(f)
    except Exception:
        frames = []
    animate = _animations_enabled()

    inbox: "queue.Queue[dict[str, object]]" = queue.Queue()

    def reader() -> None:
        for raw in sys.stdin.buffer:
            try:
                inbox.put(json.loads(raw.decode("utf-8")))
            except Exception:
                continue
        inbox.put({"quit": True})  # parent closed the pipe / died

    threading.Thread(target=reader, daemon=True).start()

    l, t, r, b = _work_area()
    pos = _load_pos() or (r - BOX - 28, b - BOX - 18)
    st: dict[str, object] = {
        "state": "conectando", "detail": "", "since": time.monotonic(), "level": 0.0, "pending": None,
        "x": pos[0], "y": pos[1], "phase": 0.0, "last": time.monotonic(),
        "pill": 0.0, "pill_from": 0.0, "pill_to": 0.0, "pill_t0": 0.0, "pill_text": ("", ""),
        "drag": None, "geom": None, "hwnd": None, "through": None,
    }

    def clamp_pos() -> None:
        l, t, r, b = _work_area()
        st["x"] = max(l, min(int(st["x"]), r - BOX))  # type: ignore[arg-type]
        st["y"] = max(t, min(int(st["y"]), b - BOX))  # type: ignore[arg-type]

    clamp_pos()

    def text_for(state: str, detail: str) -> tuple[str, str]:
        label = STATES.get(state, STATES["ouvindo"])[1]
        if detail and state in ("executando", "confirmar", "erro", "reconectando"):
            d = detail if len(detail) <= MAX_TEXT else detail[: MAX_TEXT - 1] + "…"
            return (label + (":" if state == "executando" else " ·"), d)
        return (label, "")

    def pill_target(state: str) -> float:
        if state == "ouvindo":
            return 0.0  # idle: just the emblem, nothing to read
        head, tail = text_for(state, str(st["detail"]))
        return float(28 + font.measure(head) + (small.measure(" " + tail) if tail else 0))

    def retarget_pill() -> None:
        now = time.monotonic()
        st["pill_from"], st["pill_to"], st["pill_t0"] = current_pill(now), pill_target(str(st["state"])), now
        if st["pill_to"]:
            st["pill_text"] = text_for(str(st["state"]), str(st["detail"]))

    def current_pill(now: float) -> float:
        a, z = float(st["pill_from"]), float(st["pill_to"])  # type: ignore[arg-type]
        if a == z:
            return z
        dur = PILL_ENTER if z > a else PILL_EXIT
        k = min(1.0, (now - float(st["pill_t0"])) / dur)  # type: ignore[arg-type]
        if not animate:
            k = 1.0
        return a + (z - a) * (_ease_out(k) if z > a else _ease_in(k))

    def set_state(state: str, detail: str) -> None:
        st.update(state=state, detail=detail, since=time.monotonic(), pending=None)
        retarget_pill()
        hwnd = st["hwnd"]
        through = state in ("executando", "confirmar")
        if hwnd and st["through"] != through:
            _set_click_through(int(hwnd), through)  # type: ignore[arg-type]
            st["through"] = through

    def apply(msg: dict[str, object]) -> None:
        if "level" in msg:
            st["level"] = 0.6 * float(st["level"]) + 0.4 * float(msg["level"])  # type: ignore[arg-type]
            return
        state = str(msg.get("state", "ouvindo"))
        detail = str(msg.get("detail", ""))
        hold = MIN_HOLD.get(str(st["state"]), 0.0)
        urgent = state in ("confirmar", "parado", "erro", "executando")
        if not urgent and time.monotonic() - float(st["since"]) < hold:  # type: ignore[arg-type]
            st["pending"] = (state, detail)
            return
        set_state(state, detail)

    # ---- drag to move (position remembered between sessions)
    def on_press(ev: "tk.Event") -> None:
        if st["through"]:
            return
        st["drag"] = (ev.x_root - int(st["x"]), ev.y_root - int(st["y"]))  # type: ignore[arg-type]

    def on_motion(ev: "tk.Event") -> None:
        if st["drag"] is None:
            return
        dx, dy = st["drag"]  # type: ignore[misc]
        st["x"], st["y"] = ev.x_root - dx, ev.y_root - dy
        clamp_pos()
        place()

    def on_release(_ev: "tk.Event") -> None:
        if st["drag"] is not None:
            st["drag"] = None
            _save_pos(int(st["x"]), int(st["y"]))  # type: ignore[arg-type]

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_motion)
    canvas.bind("<ButtonRelease-1>", on_release)

    def layout(pill: float) -> tuple[int, int, int, bool]:
        """(window x, width, badge x inside window, pill on the right?)"""
        _l, _t, r, _b = _work_area()
        pw = int(round(pill))
        right = int(st["x"]) + BOX + pw <= r  # type: ignore[arg-type]
        if right or pw == 0:
            return int(st["x"]), BOX + pw, 0, True  # type: ignore[arg-type]
        return int(st["x"]) - pw, BOX + pw, pw, False  # type: ignore[arg-type]

    def place() -> None:
        wx, width, _bx, _right = layout(current_pill(time.monotonic()))
        geom = (wx, int(st["y"]), width)  # type: ignore[arg-type]
        if geom != st["geom"]:
            st["geom"] = geom
            canvas.config(width=width)
            root.geometry(f"{width}x{BOX}+{wx}+{int(st['y'])}")  # type: ignore[arg-type]

    def draw(now: float) -> None:
        state = str(st["state"])
        ring = RING.get(state, "#00e5ff")
        pill = current_pill(now)
        place()
        _wx, width, bx, right = layout(pill)
        canvas.delete("all")
        cx, cy = bx + BOX // 2, BOX // 2
        # pill (behind the emblem), sliding out of it
        pw = int(round(pill))
        if pw > 8:
            h = 34
            y0, y1 = cy - h // 2, cy + h // 2
            x0, x1 = (cx, cx + BOX // 2 + pw) if right else (cx - BOX // 2 - pw, cx)
            fill, border = "#0b1224", "#1f3a66"
            cap = (x1 - h, x1) if right else (x0, x0 + h)          # rounded end away from the emblem
            body = (x0, x1 - h // 2) if right else (x0 + h // 2, x1)
            canvas.create_oval(cap[0], y0, cap[1], y1, fill=fill, outline=border)
            canvas.create_rectangle(body[0], y0, body[1], y1, fill=fill, outline="")
            canvas.create_line(body[0], y0, body[1], y0, fill=border)
            canvas.create_line(body[0], y1, body[1], y1, fill=border)
            if pill >= float(st["pill_to"]) - 0.5 and st["pill_to"]:
                head, tail = st["pill_text"]  # type: ignore[misc]
                tx = (cx + BOX // 2 + 10) if right else (x0 + 4)
                canvas.create_text(tx, cy, text=head, anchor="w", fill="#eaf6ff", font=font)
                if tail:
                    canvas.create_text(tx + font.measure(head) + small.measure(" "), cy, text=tail, anchor="w", fill="#9fb3cc", font=small)
        # state ring
        rr = BADGE // 2 + 4
        box = (cx - rr, cy - rr, cx + rr, cy + rr)
        if state == "executando":
            canvas.create_oval(*box, outline="#123058", width=3)
            spin = (now * 360) % 360 if animate else 0  # constant rate -> linear
            canvas.create_arc(*box, start=-spin, extent=110, style="arc", outline=ring, width=3)
        elif state == "confirmar":
            pulse = 0.5 + 0.5 * math.sin(now * 2 * math.pi * 1.1) if animate else 1.0
            canvas.create_oval(*box, outline=ring if pulse > 0.45 else "#7a5a10", width=2 + int(2 * pulse))
        elif state in ("conectando", "reconectando"):
            for i in range(3):
                a = (now * 3 if animate else 0) + i * 2.1
                px, py = cx + rr * math.cos(a), cy + rr * math.sin(a)
                canvas.create_oval(px - 3, py - 3, px + 3, py + 3, fill=ring, outline="")
        elif state == "ouvindo":
            lvl = float(st["level"])  # type: ignore[arg-type]
            w = 1 + int(round(4 * lvl))  # the ring follows the voice
            canvas.create_oval(*box, outline=ring if lvl > 0.08 else "#1d6f8c", width=w)
        else:
            canvas.create_oval(*box, outline=ring, width=3)
        # emblem
        if frames:
            idx = 0
            if animate and state not in ("parado", "erro"):
                idx = int(float(st["phase"]) * len(frames)) % len(frames)  # type: ignore[arg-type]
            canvas.create_image(cx, cy, image=frames[idx])
        else:
            canvas.create_oval(cx - 30, cy - 30, cx + 30, cy + 30, fill="#0b1224", outline=ring, width=2)
        if state in ("parado", "erro"):
            canvas.create_oval(cx + 14, cy + 14, cx + 32, cy + 32, fill=ring, outline="#0b1224", width=2)
            canvas.create_text(cx + 23, cy + 23, text="■" if state == "parado" else "!", fill="#0b1224", font=small)
        elif state == "confirmar":
            canvas.create_oval(cx + 14, cy + 14, cx + 32, cy + 32, fill=ring, outline="#0b1224", width=2)
            canvas.create_text(cx + 23, cy + 23, text="?", fill="#0b1224", font=font)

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
        now = time.monotonic()
        if st["pending"] and now - float(st["since"]) >= MIN_HOLD.get(str(st["state"]), 0.0):  # type: ignore[arg-type]
            s, d = st["pending"]  # type: ignore[misc]
            set_state(s, d)
        loop = LOOP_SECONDS.get(str(st["state"]), 2.6)
        st["phase"] = (float(st["phase"]) + (now - float(st["last"])) / loop) % 1.0  # type: ignore[arg-type]
        st["last"] = now
        st["level"] = float(st["level"]) * 0.85  # type: ignore[arg-type]
        draw(now)
        root.after(40, tick)

    retarget_pill()
    place()
    draw(time.monotonic())
    root.update_idletasks()
    try:
        hwnd = int(root.wm_frame(), 16)
        _apply_window_styles(hwnd)
        st["hwnd"] = hwnd
        st["through"] = False
    except Exception:
        pass
    root.after(40, tick)
    root.mainloop()


if __name__ == "__main__":
    run_overlay()
