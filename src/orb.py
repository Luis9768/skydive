"""Jarvis orb renderer (pure Pillow): holographic HUD rings around a dark core with voice waves.

Used by the floating status window (`src/status_overlay.py`, one frame per tick) and by
`assets/make_icons.py` (the desktop icon). No Windows calls here, so it is easy to test.
"""

import math
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SS = 2  # supersampling factor: draw at 2x, shrink once -> smooth edges


@dataclass(frozen=True)
class Look:
    color: tuple[int, int, int]
    ring_speed: float      # degrees per second, outer segmented ring
    tick_speed: float      # degrees per second, inner tick ring (opposite way)
    wave_base: float       # wave amplitude with silence (fraction of core radius)
    wave_voice: float      # extra amplitude at full microphone level
    wave_self: float       # self-driven "thinking" amplitude (no voice needed)
    wave_speed: float      # radians per second of the wave phase
    glow: float            # base glow strength 0..1
    pulse_hz: float = 0.0  # glow pulse (attention), 0 = steady breathing


LOOKS = {
    "ouvindo": Look((0, 229, 255), 24, -14, 0.11, 0.62, 0.0, 3.2, 0.55),
    "executando": Look((40, 170, 255), 150, -95, 0.10, 0.25, 0.30, 6.5, 0.80),
    "confirmar": Look((251, 179, 21), 40, -25, 0.08, 0.35, 0.12, 3.0, 0.60, pulse_hz=1.1),
    "parado": Look((220, 60, 61), 0, 0, 0.0, 0.0, 0.0, 0.0, 0.50),
    "erro": Look((220, 60, 61), 0, 0, 0.0, 0.0, 0.0, 0.0, 0.50),
    "conectando": Look((120, 150, 190), 60, -40, 0.02, 0.0, 0.03, 2.0, 0.30),
    "reconectando": Look((120, 150, 190), 60, -40, 0.02, 0.0, 0.03, 2.0, 0.30),
}


def look_for(state: str) -> Look:
    return LOOKS.get(state, LOOKS["ouvindo"])


@lru_cache(maxsize=16)
def _core(size: int, color: tuple[int, int, int]) -> Image.Image:
    """Dark glassy core with a faint tint of the state colour (cached)."""
    r = size // 2
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    steps = 24
    for i in range(steps):
        t = i / (steps - 1)
        rr = r * (1 - t * 0.98)
        c = tuple(int(a + (b - a) * t) for a, b in zip((3, 8, 20), (10 + color[0] // 14, 26 + color[1] // 14, 52 + color[2] // 12)))
        d.ellipse((r - rr, r - rr, r + rr, r + rr), fill=c + (255,))
    return img.filter(ImageFilter.GaussianBlur(size / 60))


@lru_cache(maxsize=16)
def _glow(size: int, color: tuple[int, int, int]) -> Image.Image:
    """Soft round halo, full strength (scaled per frame)."""
    img = Image.new("RGBA", (size, size), color + (0,))
    a = Image.new("L", (size, size), 0)
    r = size // 2
    ImageDraw.Draw(a).ellipse((r * 0.42, r * 0.42, size - r * 0.42, size - r * 0.42), fill=255)
    img.putalpha(a.filter(ImageFilter.GaussianBlur(size / 9)))
    return img


@lru_cache(maxsize=256)
def _glow_at(size: int, color: tuple[int, int, int], step: int) -> Image.Image:
    """Halo at strength step/20 (cached: no per-frame pixel work)."""
    halo = _glow(size, color).copy()
    halo.putalpha(halo.getchannel("A").point(lambda v: int(v * step / 20)))
    return halo


@lru_cache(maxsize=4)
def _disc_mask(size: int, radius: float) -> Image.Image:
    m = Image.new("L", (size, size), 0)
    c = size / 2
    ImageDraw.Draw(m).ellipse((c - radius, c - radius, c + radius, c + radius), fill=255)
    return m


def render_orb(
    px: int,
    state: str,
    t: float,
    level: float = 0.0,
    animate: bool = True,
    glow_scale: float = 1.0,
) -> Image.Image:
    """One frame of the orb, px x px RGBA (transparent outside the halo).

    t: seconds (drives rotation/phase); level: microphone level 0..1.
    """
    look = look_for(state)
    if not animate:
        t = 0.0
    S = px * SS
    c = S / 2
    core_r = S * 0.30
    u = S / 150  # line-width unit: 2 px at the 150 px window size, grows with the icon
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # halo: breathes, follows the voice, pulses when asking for confirmation
    breathe = 0.5 + 0.5 * math.sin(t * 1.6)
    strength = look.glow + 0.12 * breathe + 0.35 * level
    if look.pulse_hz:
        strength = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(t * 2 * math.pi * look.pulse_hz))
    strength = max(0.0, min(1.0, strength * glow_scale))
    img.alpha_composite(_glow_at(S, look.color, round(strength * 20)))

    # core
    core = _core(int(core_r * 2), look.color)
    img.alpha_composite(core, (int(c - core_r), int(c - core_r)))

    d = ImageDraw.Draw(img)
    col = look.color
    # thin rim of the core
    d.ellipse((c - core_r, c - core_r, c + core_r, c + core_r), outline=col + (170,), width=max(2, round(u)))

    # inner tick ring (rotates one way)
    r_tick = core_r * 1.16
    spin2 = t * look.tick_speed
    for i in range(48):
        a = math.radians(spin2 + i * 7.5)
        long_tick = i % 6 == 0
        r0 = r_tick - (S * 0.018 if long_tick else S * 0.008)
        alpha = 200 if long_tick else 110
        d.line(
            [(c + r0 * math.cos(a), c + r0 * math.sin(a)), (c + r_tick * math.cos(a), c + r_tick * math.sin(a))],
            fill=col + (alpha,),
            width=max(1, round(u)),
        )

    # outer segmented ring (rotates the other way): three arcs of different length
    r_ring = core_r * 1.34
    box = (c - r_ring, c - r_ring, c + r_ring, c + r_ring)
    spin = t * look.ring_speed
    for start, length, alpha, width in ((0, 78, 235, 3), (130, 46, 190, 3), (215, 22, 150, 2), (262, 60, 90, 2)):
        d.arc(box, start=spin + start, end=spin + start + length, fill=col + (alpha,), width=max(1, round(width * u)))
    # faint full guide circle
    d.ellipse(box, outline=col + (40,), width=max(1, round(u)))

    # voice waves inside the core, clipped to it
    waves = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    wd = ImageDraw.Draw(waves)
    amp = core_r * (look.wave_base + look.wave_voice * level + look.wave_self * (0.6 + 0.4 * math.sin(t * 2.3)))
    half = core_r * 0.86
    n = 48
    specs = (
        (1.0, 0.0, 1.00, (255, 255, 255), 230, 2.2),
        (1.6, 1.9, 0.75, col, 220, 3.0),
        (0.7, 3.6, 0.55, tuple(int(v * 0.6) for v in col), 170, 2.4),
    )
    for k, off, scale, wcol, alpha, w in specs:
        pts = []
        for i in range(n + 1):
            x = -half + 2 * half * i / n
            env = math.cos(math.pi * x / (2 * half)) ** 2  # taper to the edges
            y = amp * scale * env * math.sin(k * 2.4 * x / half * math.pi / 2 + t * look.wave_speed + off)
            pts.append((c + x, c + y))
        wd.line(pts, fill=wcol + (alpha,), width=max(2, round(w * u)), joint="curve")
    waves.putalpha(Image.composite(waves.getchannel("A"), Image.new("L", (S, S), 0), _disc_mask(S, core_r * 0.97)))
    img.alpha_composite(waves)

    # glass highlight on the core
    hl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(hl).arc((c - core_r * 0.8, c - core_r * 0.8, c + core_r * 0.8, c + core_r * 0.8),
                           start=200, end=250, fill=(255, 255, 255, 90), width=max(2, round(2 * u)))
    img.alpha_composite(hl)

    return img.reduce(SS) if img.size[0] == px * SS else img.resize((px, px), Image.LANCZOS)


def premultiplied_bgra(img: Image.Image) -> bytes:
    """RGBA -> premultiplied BGRA bytes (what UpdateLayeredWindow expects)."""
    a = np.asarray(img.convert("RGBA"), dtype=np.uint16)
    alpha = a[..., 3:4]
    rgb = (a[..., :3] * alpha + 127) // 255
    out = np.empty(a.shape, dtype=np.uint8)
    out[..., 0] = rgb[..., 2]
    out[..., 1] = rgb[..., 1]
    out[..., 2] = rgb[..., 0]
    out[..., 3] = alpha[..., 0]
    return out.tobytes()


def pill_image(head: str, tail: str, color: tuple[int, int, int], max_width: int) -> Optional[Image.Image]:
    """Rounded label shown under the orb ("Executando: abre a calculadora")."""
    if not head:
        return None
    try:
        bold = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 13)
        reg = ImageFont.truetype("C:/Windows/Fonts/segoeui.ttf", 13)
    except Exception:
        bold = reg = ImageFont.load_default()
    pad, h = 14, 28
    hw = bold.getlength(head)
    room = max_width - 2 * pad - hw - 6
    if tail:
        while tail and reg.getlength(" " + tail) > room:
            tail = tail[:-2] + "…" if len(tail) > 2 else ""
    tw = reg.getlength(" " + tail) if tail else 0
    w = int(2 * pad + hw + tw)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2, fill=(9, 15, 30, 238), outline=color + (150,), width=1)
    d.text((pad, h / 2), head, font=bold, fill=(236, 246, 255, 255), anchor="lm")
    if tail:
        d.text((pad + hw, h / 2), " " + tail, font=reg, fill=(160, 180, 205, 255), anchor="lm")
    return img
