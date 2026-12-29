"""Gera os ícones e a animação do emblema do Skydive.

Rodar: .venv\\Scripts\\python.exe assets\\make_icons.py
Saídas (pasta assets/):
- skydive.ico / skydive.png            atalho "Skydive Voz"
- skydive_painel.ico / skydive_painel.png  atalho "Skydive Painel"
- badge_frames.png                     quadros da animação do emblema flutuante (lado a lado)

Estilo: noite escura, paraquedas azul elétrico e grafite, brilho neon ciano.
Desenha em 1024 px e reduz (fica suave); 16-32 px usam um desenho simplificado.
"""

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent
S = 1024
INK = (6, 10, 22)
WHITE = (255, 255, 255)
CYAN = (0, 229, 255)
BLUE = (24, 110, 255)
GRAPHITE = (22, 30, 48)
BADGE_FRAMES = 40
BADGE_PX = 72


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


def night(simple: bool) -> Image.Image:
    """Céu noturno com a curva da Terra embaixo (a vista de quem salta)."""
    img = _gradient([(0.0, (12, 22, 52)), (0.6, (5, 9, 24)), (1.0, (2, 4, 12))]).convert("RGBA")
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse((170, 110, 850, 690), fill=150)
    img = Image.composite(Image.new("RGBA", (S, S), (20, 70, 160, 255)), img, glow.filter(ImageFilter.GaussianBlur(160)))
    deco = _layer()
    d = ImageDraw.Draw(deco)
    # horizonte: atmosfera ciano na borda da Terra
    d.ellipse((-420, 800, S + 420, 2200), fill=(4, 14, 34, 255))
    atmo = _layer()
    ImageDraw.Draw(atmo).arc((-420, 800, S + 420, 2200), start=200, end=340, fill=CYAN + (255,), width=10)
    deco = Image.alpha_composite(deco, atmo.filter(ImageFilter.GaussianBlur(10)))
    deco = Image.alpha_composite(deco, atmo)
    if not simple:
        sd = ImageDraw.Draw(deco)
        for x, y, r in [(160, 190, 6), (870, 160, 5), (110, 560, 4), (910, 520, 5), (300, 110, 3), (760, 300, 3), (220, 700, 3)]:
            sd.ellipse((x - r, y - r, x + r, y + r), fill=(200, 235, 255, 230))
    img = Image.alpha_composite(img, deco)
    out = _layer()
    out.paste(img, (0, 0), _squircle_mask())
    rim = _layer()
    ImageDraw.Draw(rim).rounded_rectangle((24, 24, S - 24, S - 24), radius=230, outline=(90, 160, 255, 80), width=8)
    return Image.alpha_composite(out, rim)


def canopy(img: Image.Image, cx, cy, rx, ry, panels, line_to=None, line_w=9, shine=True) -> Image.Image:
    xs = [cx - rx + 2 * rx * i / panels for i in range(panels + 1)]
    dome = [(cx - rx * math.cos(a), cy - ry * math.sin(a)) for a in [math.pi * i / 160 for i in range(161)]]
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
            ld.line([(x, cy - 4), line_to], fill=(170, 220, 255, 220), width=line_w)
        img = Image.alpha_composite(img, lines)

    stripes = _layer()
    sd = ImageDraw.Draw(stripes)
    hub = (cx, cy + ry * 1.5)
    for i in range(panels):
        x0, x1 = xs[i], xs[i + 1]
        far = 5.0
        sd.polygon([hub, (hub[0] + (x0 - hub[0]) * far, hub[1] + (cy - hub[1]) * far),
                    (hub[0] + (x1 - hub[0]) * far, hub[1] + (cy - hub[1]) * far)],
                   fill=(BLUE if i % 2 == 0 else GRAPHITE) + (255,))
    # volume: mais claro em cima
    shade = _gradient([(0.0, (255, 255, 255)), (0.45, (128, 128, 128)), (1.0, (0, 0, 0))]).convert("L")
    top_light = shade.point(lambda v: int((v - 128) * 0.5) if v > 128 else 0)
    stripes = Image.composite(Image.new("RGBA", (S, S), (180, 220, 255, 255)), stripes, top_light)
    body = _layer()
    body.paste(stripes, (0, 0), mask)
    img = Image.alpha_composite(img, body)

    edge = _layer()
    ImageDraw.Draw(edge).line(outline + [outline[0]], fill=CYAN + (255,), width=max(5, int(rx * 0.028)), joint="curve")
    img = Image.alpha_composite(img, edge)
    if shine:
        sh = _layer()
        box = (cx - rx * 0.8, cy - ry * 0.86, cx + rx * 0.8, cy + ry * 0.7)
        ImageDraw.Draw(sh).arc(box, start=205, end=245, fill=(255, 255, 255, 170), width=int(rx * 0.05))
        img = Image.alpha_composite(img, sh.filter(ImageFilter.GaussianBlur(3)))
    return img


CURSOR = [(0, 0), (0, 17), (4.2, 13.2), (7, 19.6), (9.6, 18.5), (6.9, 12.3), (12.3, 12.3)]


def cursor(img: Image.Image, tip, scale, outline) -> Image.Image:
    """Seta do mouse: o paraquedista."""
    pts = [(tip[0] + x * scale, tip[1] + y * scale) for x, y in CURSOR]
    layer = _layer()
    ImageDraw.Draw(layer).polygon(pts, fill=WHITE + (255,), outline=INK + (255,), width=outline)
    return Image.alpha_composite(img, layer)


def neon(fg: Image.Image, strength: float) -> Image.Image:
    """Brilho neon ciano em volta do desenho (atrás dele)."""
    alpha = fg.getchannel("A")
    glow = _layer()
    for radius, amount in [(70, 0.5), (24, 0.6)]:
        a = alpha.filter(ImageFilter.GaussianBlur(radius)).point(lambda v, k=amount * strength: int(min(255, v * k * 1.6)))
        layer = Image.new("RGBA", (S, S), (0, 190, 255, 0))
        layer.putalpha(a)
        glow = Image.alpha_composite(glow, layer)
    return glow


def jumper(simple: bool) -> Image.Image:
    """Paraquedas + cursor numa camada transparente."""
    fg = _layer()
    if simple:
        fg = canopy(fg, 512, 450, 410, 330, panels=4, shine=False)
        fg = cursor(fg, (440, 520), 25, outline=36)
    else:
        tip = (480, 575)
        fg = canopy(fg, 512, 400, 345, 265, panels=6, line_to=(tip[0] + 6, tip[1] + 6), line_w=8)
        fg = cursor(fg, tip, 19, outline=24)
    return fg


def skydive_icon(simple: bool) -> Image.Image:
    bg = night(simple)
    fg = jumper(simple)
    halo = _layer()
    halo.paste(neon(fg, 0.6 if simple else 1.0), (0, 0), _squircle_mask())
    return Image.alpha_composite(Image.alpha_composite(bg, halo), fg)


def panel_icon(simple: bool) -> Image.Image:
    """Ícone do painel de consumo: barras azuis + linha neon."""
    img = night(True)
    d = ImageDraw.Draw(img)
    base = 790
    bars = [(190, 540), (360, 420), (530, 600), (700, 300)]
    w = 134 if not simple else 150
    for x, top in bars:
        d.rounded_rectangle((x, top, x + w, base), radius=26, fill=BLUE + (255,))
        d.rounded_rectangle((x, top, x + w, top + 40), radius=26, fill=(120, 190, 255, 255))
        d.rectangle((x, top + 20, x + w, top + 40), fill=(120, 190, 255, 255))
    if not simple:
        line = _layer()
        ld = ImageDraw.Draw(line)
        pts = [(x + w / 2, top - 90) for x, top in bars]
        ld.line(pts, fill=CYAN + (255,), width=26, joint="curve")
        for p in pts:
            ld.ellipse((p[0] - 30, p[1] - 30, p[0] + 30, p[1] + 30), fill=INK + (255,), outline=CYAN + (255,), width=12)
        img = Image.alpha_composite(img, line.filter(ImageFilter.GaussianBlur(14)))
        img = Image.alpha_composite(img, line)
    return img


def badge_frames(n: int = BADGE_FRAMES, px: int = BADGE_PX) -> Image.Image:
    """Quadros do emblema flutuante: o paraquedista balança e o neon pulsa.

    Cada quadro é um círculo escuro de px x px, com borda dura (a janela recorta
    por cor-chave, sem transparência parcial); todos ficam lado a lado.
    """
    fg = jumper(False)
    pivot = (512, 600)
    disc = Image.new("L", (S, S), 0)
    ImageDraw.Draw(disc).ellipse((8, 8, S - 8, S - 8), fill=255)
    base = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bgc = _gradient([(0.0, (14, 26, 60)), (1.0, (3, 6, 16))]).convert("RGBA")
    base.paste(bgc, (0, 0), disc)
    ring = _layer()
    ImageDraw.Draw(ring).ellipse((14, 14, S - 14, S - 14), outline=(60, 120, 220, 255), width=14)
    base = Image.alpha_composite(base, ring)
    sheet = Image.new("RGBA", (px * n, px), (0, 0, 0, 0))
    for i in range(n):
        t = i / n
        angle = 7 * math.sin(2 * math.pi * t)
        bob = 14 * math.sin(2 * math.pi * t + math.pi / 2)
        moved = fg.rotate(angle, resample=Image.BICUBIC, center=pivot, translate=(0, bob))
        moved = moved.transform((S, S), Image.AFFINE, (1 / 1.12, 0, 512 - 512 / 1.12, 0, 1 / 1.12, 470 - 512 / 1.12),
                                resample=Image.BICUBIC)
        glow = neon(moved, 0.65 + 0.35 * (0.5 + 0.5 * math.sin(4 * math.pi * t)))
        frame = Image.alpha_composite(Image.alpha_composite(base, glow), moved)
        clipped = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        clipped.paste(frame, (0, 0), disc)
        small = clipped.resize((px, px), Image.LANCZOS)
        small.putalpha(small.getchannel("A").point(lambda v: 255 if v >= 128 else 0))
        sheet.paste(small, (i * px, 0))
    return sheet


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
    badge_frames().save(OUT / "badge_frames.png")
    print(OUT / "badge_frames.png")
