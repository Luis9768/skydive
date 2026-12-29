"""Gera os ícones do Skydive (assets/skydive.ico e assets/skydive_painel.ico).

Rodar: .venv\\Scripts\\python.exe assets\\make_icons.py
Desenha em 1024 px e reduz; os tamanhos pequenos (16-32 px) usam um desenho simplificado.
"""

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent
S = 1024
NAVY = (11, 18, 48)
ORANGE = (255, 122, 69)
WHITE = (255, 255, 255)


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def background() -> Image.Image:
    """Squircle com céu ao entardecer: azul-noite em cima, azul vivo embaixo."""
    stops = [(0.0, (14, 20, 58)), (0.55, (37, 99, 235)), (1.0, (56, 189, 248))]
    grad = Image.new("RGB", (S, S))
    px = grad.load()
    for y in range(S):
        t = y / (S - 1)
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                col = _lerp(c0, c1, (t - t0) / (t1 - t0))
                break
        for x in range(S):
            px[x, y] = col
    # brilho suave atrás do paraquedas
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse((212, 120, 812, 620), fill=110)
    glow = glow.filter(ImageFilter.GaussianBlur(120))
    grad = Image.composite(Image.new("RGB", (S, S), (147, 197, 253)), grad, glow)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((24, 24, S - 24, S - 24), radius=230, fill=255)
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out


def canopy(img: Image.Image, cx: int, cy: int, rx: int, ry: int, panels: int, lines_to=None, line_w=10) -> None:
    """Velame com gomos brancos/laranja e borda inferior recortada."""
    pts = [(cx + rx * math.cos(a), cy - ry * math.sin(a)) for a in [math.pi * i / 120 for i in range(121)]]
    xs = [cx + rx - 2 * rx * i / panels for i in range(panels + 1)]
    scallop = ry * 0.16
    for i in range(panels):
        x0, x1 = xs[i], xs[i + 1]
        for k in range(1, 20):
            t = k / 20
            pts.append((x0 + (x1 - x0) * t, cy - scallop * math.sin(math.pi * t)))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).polygon(pts, fill=255)

    # gomos: setores a partir de um ponto abaixo do velame
    stripes = Image.new("RGB", (S, S), WHITE)
    d = ImageDraw.Draw(stripes)
    hub = (cx, cy + ry * 1.6)
    for i in range(panels):
        if i % 2 == 1:
            continue
        x0, x1 = xs[i], xs[i + 1]
        far = 4.0
        poly = [hub, (hub[0] + (x0 - hub[0]) * far, hub[1] + (cy - hub[1]) * far),
                (hub[0] + (x1 - hub[0]) * far, hub[1] + (cy - hub[1]) * far)]
        d.polygon(poly, fill=ORANGE)

    if lines_to is not None:
        ld = ImageDraw.Draw(img)
        for x in xs:
            ld.line([(x, cy - (0 if x in (xs[0], xs[-1]) else 0)), lines_to], fill=(255, 255, 255, 200), width=line_w)

    img.paste(stripes, (0, 0), mask)


def cursor(img: Image.Image, tip: tuple[int, int], scale: float, outline: int) -> None:
    """Seta de mouse (o 'paraquedista'): branca com contorno azul-noite."""
    shape = [(0, 0), (0, 17), (4.2, 13.2), (7, 19.6), (9.6, 18.5), (6.9, 12.3), (12.3, 12.3)]
    pts = [(tip[0] + x * scale, tip[1] + y * scale) for x, y in shape]
    d = ImageDraw.Draw(img)
    d.polygon(pts, fill=WHITE, outline=NAVY, width=outline)


def stars(img: Image.Image) -> None:
    d = ImageDraw.Draw(img)
    for x, y, r in [(170, 190, 9), (850, 230, 7), (790, 120, 5), (250, 300, 5), (900, 380, 6)]:
        d.ellipse((x - r, y - r, x + r, y + r), fill=(255, 255, 255, 210))


def skydive_icon(simple: bool) -> Image.Image:
    img = background()
    if simple:
        canopy(img, 512, 470, 400, 330, panels=4)
        cursor(img, (452, 560), 24, outline=34)
    else:
        stars(img)
        tip = (500, 652)
        canopy(img, 512, 420, 330, 250, panels=6, lines_to=(tip[0] + 6, tip[1] + 6), line_w=9)
        cursor(img, tip, 14.5, outline=20)
    return img


def panel_icon(simple: bool) -> Image.Image:
    """Ícone do painel de consumo: barras subindo + linha laranja."""
    img = background()
    d = ImageDraw.Draw(img)
    base = 800
    bars = [(200, 520), (370, 400), (540, 600), (710, 300)]
    w = 130 if not simple else 150
    for x, top in bars:
        d.rounded_rectangle((x, top, x + w, base), radius=26, fill=WHITE)
    if not simple:
        pts = [(x + w / 2, top - 80) for x, top in bars]
        d.line(pts, fill=ORANGE, width=34, joint="curve")
        for p in pts:
            d.ellipse((p[0] - 30, p[1] - 30, p[0] + 30, p[1] + 30), fill=ORANGE, outline=NAVY, width=10)
    return img


def save_ico(make, name: str) -> Path:
    big = make(False)
    small = make(True)
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    frames = [(small if s <= 32 else big).resize((s, s), Image.LANCZOS) for s in sizes]
    path = OUT / name
    frames[-1].save(path, format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[:-1])
    big.resize((256, 256), Image.LANCZOS).save(OUT / name.replace(".ico", ".png"))
    return path


if __name__ == "__main__":
    print(save_ico(skydive_icon, "skydive.ico"))
    print(save_ico(panel_icon, "skydive_painel.ico"))
