"""Gera os ícones dos atalhos do Jarvis no mesmo estilo do orbe animado (src/orb.py).

Rodar: .venv\\Scripts\\python.exe assets\\make_icons.py
Saídas (pasta assets/):
- jarvis.ico / jarvis.png                atalho "Jarvis"
- jarvis_painel.ico / jarvis_painel.png  atalho "Jarvis Painel"

Estilo: fundo escuro arredondado, orbe de HUD ciano com anéis segmentados e ondas de voz.
16-32 px usam um desenho simplificado (só o anel e uma onda), que continua legível.
"""

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(OUT.parent))
from src.orb import render_orb  # noqa: E402

CYAN = (0, 229, 255)
S = 1024


def _tile(size: int) -> Image.Image:
    """Dark rounded square with a soft cyan glow in the middle."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.22), fill=255)
    bg = Image.new("RGBA", (size, size), (5, 9, 20, 255))
    d = ImageDraw.Draw(bg)
    for i in range(30):
        t = i / 29
        r = size * 0.75 * (1 - t)
        c = tuple(int(a + (b - a) * t) for a, b in zip((5, 9, 20), (8, 30, 52)))
        d.ellipse((size / 2 - r, size / 2 - r, size / 2 + r, size / 2 + r), fill=c + (255,))
    bg = bg.filter(ImageFilter.GaussianBlur(size / 40))
    img.paste(bg, (0, 0), mask)
    return img


def jarvis_icon(px: int) -> Image.Image:
    if px <= 32:
        return _simple(px)
    tile = _tile(S)
    orb = render_orb(int(S * 1.12), "ouvindo", 0.55, level=0.55, animate=True, glow_scale=0.9)
    off = (orb.width - S) // 2
    tile.alpha_composite(orb.crop((off, off, off + S, off + S)))
    return tile.resize((px, px), Image.LANCZOS)


def _simple(px: int) -> Image.Image:
    """Tiny sizes: thick ring + one bold wave on the dark tile."""
    s = 256
    img = _tile(s)
    d = ImageDraw.Draw(img)
    c, r = s / 2, s * 0.33
    d.ellipse((c - r, c - r, c + r, c + r), outline=CYAN + (255,), width=int(s * 0.07))
    pts = [(c - r * 0.7 + i * (1.4 * r) / 40,
            c + r * 0.32 * math.sin(i / 40 * 2 * math.pi) * math.cos((i / 40 - 0.5) * math.pi))
           for i in range(41)]
    d.line(pts, fill=(255, 255, 255, 255), width=int(s * 0.07), joint="curve")
    return img.resize((px, px), Image.LANCZOS)


def panel_icon(px: int) -> Image.Image:
    """Dashboard: same tile, three rising bars inside the cyan ring."""
    small = px <= 32
    s = 256 if small else S
    img = _tile(s)
    d = ImageDraw.Draw(img)
    c, r = s / 2, s * 0.36
    d.ellipse((c - r, c - r, c + r, c + r), outline=CYAN + (230,), width=max(3, int(s * (0.06 if small else 0.022))))
    if not small:
        rr = r * 1.12
        d.arc((c - rr, c - rr, c + rr, c + rr), start=200, end=290, fill=CYAN + (170,), width=int(s * 0.014))
    bw = s * (0.11 if small else 0.09)
    for i, h in enumerate((0.30, 0.48, 0.66)):
        x0 = c - bw * 1.75 + i * bw * 1.25
        d.rounded_rectangle((x0, c + r * 0.45 - r * h, x0 + bw * 0.9, c + r * 0.45), radius=int(bw * 0.3),
                            fill=(255, 255, 255, 255) if i == 2 else CYAN + (255,))
    out = Image.alpha_composite(img.filter(ImageFilter.GaussianBlur(s / 80)), img)
    return out.resize((px, px), Image.LANCZOS)


def save_ico(make, name: str) -> Path:
    sizes = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]
    frames = {px: make(px) for px in sizes}
    path = OUT / name
    frames[256].save(path, format="ICO", sizes=[(px, px) for px in sizes],
                     append_images=[frames[px] for px in sizes if px != 256])
    frames[256].save(path.with_suffix(".png"))
    return path


if __name__ == "__main__":
    print(save_ico(jarvis_icon, "jarvis.ico"))
    print(save_ico(panel_icon, "jarvis_painel.ico"))
