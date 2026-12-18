"""Draws PrinterAuto's icon: a white printer on a hot pink→orange tile with a big CMYK ink drop,
so it stands out among Windows' stock blue/grey icons."""
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

S = 1024  # draw big, downscale for crisp edges


def gradient(size, c1, c2):
    g = Image.new("RGBA", (size, size))
    px = g.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * size - 2)
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)) + (255,)
    return g


def drop(d, cx, cy, r, fill):
    """Ink drop: circle with a pointed top."""
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill)
    h = r * 1.9
    d.polygon([(cx - r * 0.86, cy - r * 0.5), (cx, cy - h), (cx + r * 0.86, cy - r * 0.5)], fill=fill)


# tile: hot pink -> orange, with a soft shadow
small = 256
bg = gradient(small, (255, 30, 120), (255, 160, 20)).resize((S, S), Image.BICUBIC)
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([30, 30, S - 30, S - 30], radius=230, fill=255)
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(shadow).rounded_rectangle([40, 55, S - 20, S - 10], radius=230, fill=(0, 0, 0, 110))
img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(18)))
img.paste(bg, (0, 0), mask)
d = ImageDraw.Draw(img)

# white printer, shifted left-up to leave room for the drop
ox, oy = -40, -30
d.rounded_rectangle([300 + ox, 170 + oy, 720 + ox, 420 + oy], radius=30, fill=(255, 255, 255, 255))  # paper in
d.rounded_rectangle([170 + ox, 360 + oy, 850 + ox, 690 + oy], radius=80, fill=(255, 255, 255, 255))  # body
d.rounded_rectangle([280 + ox, 560 + oy, 740 + ox, 610 + oy], radius=22, fill=(200, 30, 100, 255))   # slot
d.rectangle([310 + ox, 590 + oy, 710 + ox, 800 + oy], fill=(255, 255, 255, 255))                     # sheet out
for i, c in enumerate([(0, 174, 239), (236, 0, 140), (255, 205, 0), (30, 30, 30)]):                  # nozzle lines
    y = 640 + oy + i * 38
    d.rectangle([345 + ox, y, 675 + ox, y + 22], fill=c)

# big CMYK ink drop, bottom-right, with white outline
cx, cy, r = 760, 760, 150
drop(d, cx, cy, r + 26, (255, 255, 255, 255))
quarter = Image.new("RGBA", (S, S), (0, 0, 0, 0))
qd = ImageDraw.Draw(quarter)
drop(qd, cx, cy, r, (255, 255, 255, 255))
inner = quarter.split()[3]
cmyk = Image.new("RGBA", (S, S), (0, 0, 0, 0))
cd = ImageDraw.Draw(cmyk)
bands = [(0, 174, 239), (236, 0, 140), (255, 205, 0), (30, 30, 30)]
top, bottom = cy - r * 1.9 - 30, cy + r
step = (bottom - top) / 4
for i, c in enumerate(bands):
    cd.rectangle([cx - r - 10, top + i * step, cx + r + 10, top + (i + 1) * step + 1], fill=c + (255,))
img.paste(cmyk, (0, 0), inner)

out = Path(__file__).with_name("printerauto.ico")
final = img.resize((256, 256), Image.LANCZOS)
final.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
final.save(out.with_suffix(".png"))
# preview strip at real Explorer sizes
strip = Image.new("RGBA", (256 + 128 + 64 + 48 + 32 + 60, 256), (240, 240, 240, 255))
x = 0
for s in (256, 128, 64, 48, 32):
    strip.paste(final.resize((s, s), Image.LANCZOS), (x, 256 - s), final.resize((s, s), Image.LANCZOS))
    x += s + 12
strip.save(out.with_name("icon_preview.png"))
print(out)
