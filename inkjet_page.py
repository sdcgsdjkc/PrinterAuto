"""RGB reference page for Windows inkjet drivers. Colour separation is driver-specific."""
import colorsys
from datetime import date
from PIL import Image, ImageDraw, ImageFont


def chart(model="", printed=None):
    page = Image.new("RGB", (2100, 2970), "white")
    draw = ImageDraw.Draw(page)
    black = "#151515"
    inks = ["#00ffff", "#ff00ff", "#ffff00", "#000000"]

    def text(x, y, value, size=32, bold=False, color=black):
        font = ImageFont.truetype("arialbd.ttf" if bold else "arial.ttf", size)
        draw.text((x, y), value, font=font, fill=color, anchor="lt")

    def heading(y, title):
        text(120, y, title, 44, True)
        draw.line((120, y+70, 1980, y+70), black, 2)

    text(120, 105, "Образец печати", 82, True)
    model = " ".join(model.split()) or "Струйный принтер"
    if len(model) > 58:
        model = model[:57] + "…"
    text(122, 226, model, 34, True)
    text(1580, 226, (printed or date.today()).strftime("%d.%m.%Y"), 34)
    for i, ink in enumerate(inks):
        draw.rectangle((1580+i*102, 104, 1673+i*102, 190), ink)

    heading(335, "01    Оттенки и заливка")
    for i, (name, ink) in enumerate(zip("CMYK", inks)):
        y = 495 + i*190
        text(123, y+48, name, 48, True)
        for j in range(10):
            x = 218+j*177
            if not i:
                text(x+36, 436, f"{10*(j+1)}%", 27)
            rgb = tuple(round(255*(1-(j+1)/10)) if c == "0" else 255 for c in ink[1::2])
            draw.rectangle((x, y, x+167, y+84), rgb)
        draw.rectangle((218, y+95, 1978, y+150), ink)

    heading(1300, "02    Плавность переходов")
    for x in range(1860):
        t = x/1859
        rgb = tuple(round(v*255) for v in colorsys.hsv_to_rgb(t, 1, 1))
        draw.line((120+x, 1410, 120+x, 1540), rgb)
        draw.line((120+x, 1555, 120+x, 1655), (round(t*255),)*3)

    heading(1740, "03    Линии и детали")
    for i, ink in enumerate(inks):
        x = 120 + i*470
        for n in range(55):
            draw.line((x+8*n, 1850, x+8*n, 1970), ink, 1+n//14)
        for n in range(16):
            draw.line((x, 1985+8*n, x+432, 1985+8*n), ink, 1+n//4)
        for n in range(4):
            cx = x+54+n*108
            for r, color in zip((42, 32, 22, 12), inks):
                draw.ellipse((cx-r, 2180-r, cx+r, 2180+r), outline=color, width=4)
            draw.line((cx-48, 2180, cx+48, 2180), "black", 2)
            draw.line((cx, 2132, cx, 2228), "black", 2)

    heading(2310, "04    Чёткость текста")
    for i, size in enumerate((21, 30, 44)):
        text(122, 2420+i*59, "АБВГД абвгд    ABCDE abcde    0123456789    /    PrinterAuto", size)
    draw.rectangle((120, 2620, 1979, 2720), "black")
    text(155, 2652, "Белый текст на чёрном фоне    /    0123456789", 36, True, "white")
    draw.line((120, 2780, 1980, 2780), "#cccccc", 2)
    text(120, 2815, "PrinterAuto", 31, True)
    text(1530, 2815, "Струйная печать   /   A4", 30)
    return page


def print_page(printer):
    import drivers
    from laser_page import render
    port = drivers.port_of(printer.path)
    if not port or port != printer.port:
        raise RuntimeError("USB-порт изменился или недоступен. Переподключите принтер.")
    queues = [(name, driver) for name, driver in drivers.queues_on(port)
              if driver and driver.lower() != "generic / text only"]
    native = [name for name, driver in queues if driver.lower() not in drivers.CLASS_DRIVERS]
    names = native or [name for name, _ in queues]
    if len(names) != 1:
        raise RuntimeError(f"Для цветного теста нужна одна подходящая очередь Windows на {port}. Найдено: {len(names)}")
    render(names[0], chart(printer.title()))
    return names[0]
