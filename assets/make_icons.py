"""Gera os ícones do Skydive (assets/skydive.ico e assets/skydive_painel.ico).

Rodar: .venv\\Scripts\\python.exe assets\\make_icons.py
Desenha em 1024 px e reduz (fica suave); os tamanhos pequenos (16-32 px) usam um desenho simplificado.
"""

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent
S = 1024
NAVY = (28, 22, 66)
WHITE = (255, 255, 255)
RAINBOW = [(239, 51, 64), (255, 166, 0), (255, 214, 10), (46, 196, 182), (61, 155, 255), (142, 107, 255)]


def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def _layer() -> Image.Image:
    return Image.new("RGBA", (S, S), (0, 0, 0, 0))


def _gradient(stops) -> Image.Image:
    col = Image.new("RGB", (1, S))
    for y in range(S):
        t = y / (S - 1)
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                col.putpixel((0, y), _lerp(c0, c1, (t - t0) / (t1 - t0)))
                break
    return col.resize((S, S))


def _squircle_mask() -> Image.Image:
    m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(m).rounded_rectangle((24, 24, S - 24, S - 24), radius=230, fill=255)
    return m


def _sparkle(d: ImageDraw.ImageDraw, x: float, y: float, r: float, fill) -> None:
    """Estrelinha de 4 pontas."""
    k = r * 0.28
    d.polygon([(x, y - r), (x + k, y - k), (x + r, y), (x + k, y + k), (x, y + r), (x - k, y + k), (x - r, y), (x - k, y - k)], fill=fill)


def _cloud(d: ImageDraw.ImageDraw, x: float, y: float, w: float, fill) -> None:
    h = w * 0.42
    for cx, cy, rr in [(0.22, 0.62, 0.22), (0.45, 0.42, 0.3), (0.7, 0.55, 0.24), (0.86, 0.7, 0.16)]:
        r = rr * w
        d.ellipse((x + cx * w - r, y + cy * h - r, x + cx * w + r, y + cy * h + r), fill=fill)
    d.rounded_rectangle((x + 0.05 * w, y + 0.55 * h, x + 0.98 * w, y + h), radius=h * 0.45, fill=fill)


def sky(simple: bool) -> Image.Image:
    """Céu de fim de tarde: violeta -> rosa -> pêssego, com nuvens fofas e brilhos."""
    img = _gradient([(0.0, (98, 75, 255)), (0.5, (255, 99, 170)), (1.0, (255, 190, 110))]).convert("RGBA")
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse((180, 90, 840, 640), fill=120)
    img = Image.composite(Image.new("RGBA", (S, S), (255, 235, 250, 255)), img, glow.filter(ImageFilter.GaussianBlur(140)))
    if not simple:
        clouds = _layer()
        cd = ImageDraw.Draw(clouds)
        _cloud(cd, 40, 760, 430, (255, 255, 255, 150))
        _cloud(cd, 600, 820, 400, (255, 255, 255, 120))
        _cloud(cd, 690, 250, 250, (255, 255, 255, 90))
        img = Image.alpha_composite(img, clouds.filter(ImageFilter.GaussianBlur(2)))
        sp = _layer()
        sd = ImageDraw.Draw(sp)
        for x, y, r in [(175, 200, 34), (860, 150, 26), (120, 520, 18), (905, 560, 22), (300, 110, 14)]:
            _sparkle(sd, x, y, r, (255, 255, 255, 235))
        img = Image.alpha_composite(img, sp)
    out = _layer()
    out.paste(img, (0, 0), _squircle_mask())
    # brilho de vidro na borda de cima
    gloss = _layer()
    ImageDraw.Draw(gloss).rounded_rectangle((24, 24, S - 24, S - 24), radius=230, outline=(255, 255, 255, 70), width=10)
    return Image.alpha_composite(out, gloss)


def canopy_points(cx, cy, rx, ry, panels):
    xs = [cx - rx + 2 * rx * i / panels for i in range(panels + 1)]
    dome = [(cx - rx * math.cos(a), cy - ry * math.sin(a)) for a in [math.pi * i / 160 for i in range(161)]]
    return xs, dome


def canopy(img: Image.Image, cx, cy, rx, ry, panels, line_to=None, line_w=9, shine=True) -> Image.Image:
    xs, dome = canopy_points(cx, cy, rx, ry, panels)
    scallop = ry * 0.17
    bottom = []
    for i in range(panels, 0, -1):
        x0, x1 = xs[i], xs[i - 1]
        for k in range(1, 24):
            t = k / 24
            bottom.append((x0 + (x1 - x0) * t, cy - scallop * math.sin(math.pi * t)))
    outline = dome + bottom
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).polygon(outline, fill=255)

    if line_to is not None:
        lines = _layer()
        ld = ImageDraw.Draw(lines)
        for x in xs:
            ld.line([(x, cy - 4), line_to], fill=(255, 255, 255, 230), width=line_w)
        img = Image.alpha_composite(img, lines)

    # sombra macia embaixo do velame
    shadow = _layer()
    shadow.paste((60, 20, 90, 70), (0, 22), mask)
    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(22)))

    # gomos arco-íris (setores a partir de um ponto abaixo)
    stripes = _layer()
    sd = ImageDraw.Draw(stripes)
    hub = (cx, cy + ry * 1.5)
    for i in range(panels):
        x0, x1 = xs[i], xs[i + 1]
        far = 5.0
        sd.polygon([hub, (hub[0] + (x0 - hub[0]) * far, hub[1] + (cy - hub[1]) * far),
                    (hub[0] + (x1 - hub[0]) * far, hub[1] + (cy - hub[1]) * far)],
                   fill=RAINBOW[i % len(RAINBOW)] + (255,))
    # leve degradê: mais claro em cima
    light = _gradient([(0.0, (255, 255, 255)), (1.0, (0, 0, 0))]).convert("L").point(lambda v: int(v * 0.28) if v > 128 else 0)
    stripes = Image.composite(Image.new("RGBA", (S, S), (255, 255, 255, 255)), stripes, light)
    body = _layer()
    body.paste(stripes, (0, 0), mask)
    img = Image.alpha_composite(img, body)

    edge = _layer()
    ImageDraw.Draw(edge).line(outline + [outline[0]], fill=(255, 255, 255, 255), width=max(6, int(rx * 0.035)), joint="curve")
    img = Image.alpha_composite(img, edge)
    if shine:
        sh = _layer()
        box = (cx - rx * 0.8, cy - ry * 0.86, cx + rx * 0.8, cy + ry * 0.7)
        ImageDraw.Draw(sh).arc(box, start=200, end=250, fill=(255, 255, 255, 210), width=int(rx * 0.07))
        img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(3)))
    return img


CURSOR = [(0, 0), (0, 17), (4.2, 13.2), (7, 19.6), (9.6, 18.5), (6.9, 12.3), (12.3, 12.3)]


def cursor(img: Image.Image, tip, scale, outline, face: bool) -> Image.Image:
    """Seta do mouse como personagem: o paraquedista sorridente."""
    pts = [(tip[0] + x * scale, tip[1] + y * scale) for x, y in CURSOR]
    sh = _layer()
    ImageDraw.Draw(sh).polygon([(x + 10, y + 16) for x, y in pts], fill=(60, 20, 90, 110))
    img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(14)))
    layer = _layer()
    d = ImageDraw.Draw(layer)
    d.polygon(pts, fill=WHITE + (255,), outline=NAVY + (255,), width=outline)
    if face:
        u = lambda x, y: (tip[0] + x * scale, tip[1] + y * scale)  # noqa: E731
        er = scale * 0.85
        for ex, ey in [(2.3, 8.6), (5.2, 9.9)]:
            x, y = u(ex, ey)
            d.ellipse((x - er, y - er * 1.25, x + er, y + er * 1.25), fill=NAVY + (255,))
            d.ellipse((x - er * 0.15, y - er * 0.95, x + er * 0.45, y - er * 0.35), fill=WHITE + (255,))
        cr = scale * 0.85
        for ex, ey in [(1.4, 11.2), (6.9, 12.0)]:
            x, y = u(ex, ey)
            d.ellipse((x - cr, y - cr * 0.6, x + cr, y + cr * 0.6), fill=(255, 120, 150, 200))
        x0, y0 = u(2.6, 10.6)
        x1, y1 = u(5.4, 12.6)
        d.arc((x0, y0, x1, y1), start=20, end=160, fill=NAVY + (255,), width=max(4, int(scale * 0.42)))
    return Image.alpha_composite(img, layer)


def aura(fg: Image.Image, strength: float) -> Image.Image:
    """Brilho suave em volta do desenho (uma aura clarinha, atrás dele)."""
    alpha = fg.getchannel("A")
    glow = _layer()
    for radius, amount in [(70, 0.45), (26, 0.55)]:
        a = alpha.filter(ImageFilter.GaussianBlur(radius)).point(lambda v, k=amount * strength: int(min(255, v * k * 1.6)))
        layer = Image.new("RGBA", (S, S), (255, 246, 252, 0))
        layer.putalpha(a)
        glow = Image.alpha_composite(glow, layer)
    return glow


def skydive_icon(simple: bool) -> Image.Image:
    bg = sky(simple)
    fg = _layer()
    if simple:
        fg = canopy(fg, 512, 450, 410, 330, panels=5, shine=False)
        fg = cursor(fg, (440, 520), 25, outline=36, face=False)
    else:
        tip = (470, 560)
        fg = canopy(fg, 512, 405, 345, 265, panels=6, line_to=(tip[0] + 40, tip[1] + 40), line_w=8)
        fg = cursor(fg, tip, 21, outline=22, face=True)
    halo = _layer()
    halo.paste(aura(fg, 0.6 if simple else 1.0), (0, 0), _squircle_mask())
    return Image.alpha_composite(Image.alpha_composite(bg, halo), fg)


def panel_icon(simple: bool) -> Image.Image:
    """Ícone do painel de consumo: barras arco-íris subindo + linha com pontos."""
    img = sky(True)
    d = ImageDraw.Draw(img)
    base = 810
    bars = [(190, 540), (360, 420), (530, 600), (700, 300)]
    w = 134 if not simple else 150
    for i, (x, top) in enumerate(bars):
        d.rounded_rectangle((x, top, x + w, base), radius=28, fill=WHITE + (255,))
        d.rounded_rectangle((x, top, x + w, top + 46), radius=28, fill=RAINBOW[i + 1] + (255,))
        d.rectangle((x, top + 24, x + w, top + 46), fill=RAINBOW[i + 1] + (255,))
    if not simple:
        pts = [(x + w / 2, top - 90) for x, top in bars]
        d.line(pts, fill=NAVY + (255,), width=30, joint="curve")
        for p in pts:
            d.ellipse((p[0] - 32, p[1] - 32, p[0] + 32, p[1] + 32), fill=WHITE + (255,), outline=NAVY + (255,), width=12)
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
