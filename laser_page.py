from PIL import Image, ImageDraw, ImageFont, ImageWin
import hashlib
from datetime import date
import re

from pathlib import Path

def chart(model="", printed=None):
    im = Image.new('L',(2100,2970),255)
    d = ImageDraw.Draw(im)
    def label(x,y,text,size=34,color=0):
        d.text((x,y),text,font=ImageFont.truetype('arial.ttf',size),fill=color)
    d.rectangle((65,65,2035,2905),outline=0,width=3)
    model = " ".join(model.split()) or "Лазерный принтер"
    if len(model) > 58:
        model = model[:57] + "…"
    d.text((128,100), "Образец печати", font=ImageFont.truetype("arialbd.ttf",82), fill=0)
    label(1490,140,"ЛАЗЕРНАЯ ПЕЧАТЬ",42)
    label(130,255,model,34)
    label(1700,255,(printed or date.today()).strftime("%d.%m.%Y"),34)
    d.line((130,345,1968,345),fill=0,width=2)
    label(130,410,'01    Плотность тонера',40)
    for i in range(11):
        x=130+i*168
        d.rectangle((x,500,x+157,775),fill=255-round(i*25.5),outline=0)
        label(x+25,795,str(i*10)+'%',29)
    label(130,950,'02    Равномерность заливки',40)
    for i,tone in enumerate((0,155,220)):
        y=1040+i*193
        d.rectangle((130,y,1968,y+162),fill=tone)
    label(130,1700,'03    Тонкие линии и совмещение',40)
    for i in range(4):
        x=130+464*i
        for n in range(0,428,4*(i+1)):
            d.line((x+n,1800,x+n,1980),fill=0,width=i+1)
        for n in range(0,180,4*(i+1)):
            d.line((x,2000+n,x+428,2000+n),fill=0,width=i+1)
    label(130,2270,'04    Чёткость текста',40)
    for i,size in enumerate((20,28,38,52)):
        label(130,2370+i*75,'АБВГД абвгд   ABCDE abcde   0123456789   /   PrinterAuto',size)
    d.rectangle((130,2700,1968,2820),fill=0)
    label(170,2730,'Белый текст на чёрном фоне    /    0123456789',42,255)
    return im


SPL_HASH = "5d512f46c517513a9dcd3e02a082ab95923b4ee2fe1016f132db9f811e93082f"

def protocol(info):
    commands = {re.sub(r"\s+", "", x.upper()) for x in
                (info.get("CMD") or info.get("COMMAND SET", "")).split(",")}
    model = info.get("MDL", "").upper().removeprefix("SAMSUNG ").removesuffix(" SERIES")
    if ("SAMSUNG" in info.get("MFG","").upper() or info.get("vid") == "04E8") and (
            model in {"SCX-3400", "ML-2160"} and "SPL" in commands):
        return "SPL"
    if commands & {"PCL5", "PCL5E", "PCL5C"}:
        return "PCL5"
    if commands & {"POSTSCRIPT", "POSTSCRIPT2", "POSTSCRIPT3", "PS", "PS2", "PS3"}:
        return "PostScript"
    return None


_RUNS = re.compile(rb"(.)\1{3,513}", re.DOTALL)


def _spl_header(data, page):
    # Replace only the top eight QPDL bands. Keep the calibrated halftones below.
    offset = data.index(b"QPDL\n") + 5 + 17
    result = bytearray(data[:offset])
    # Match the origin of the SpliX printable area in the stored bands.
    raster = Image.new("L", (4960, 1024), 255)
    raster.paste(page.resize((4960, 7016)), (-96, -124))
    bits = raster.convert("1", dither=Image.Dither.NONE).tobytes()
    for band in range(8):
        header = data[offset:offset+11]
        if header[:7] != bytes([12, band, 19, 96, 0, 128, 17]):
            raise ValueError("Неверная структура листа Samsung")
        offset += 11 + int.from_bytes(header[7:], "big")
        rows = bits[band*79360:(band+1)*79360]
        # SPL 0x11 stores columns of bytes. Index 0 repeats the preceding byte.
        raw = b"".join(rows[x::620] for x in range(620))
        body = bytearray(b"\xef\xcd\xab\x09")
        body.extend((64).to_bytes(4, "little"))
        for distance in range(1,65):
            body.extend(distance.to_bytes(2, "little"))
        body.extend(raw[:64])
        pos = 64
        for run in _RUNS.finditer(raw, 64):
            end = run.start()+1
            while pos < end:
                count = min(128, end-pos)
                body.append(count-1)
                body.extend(raw[pos:pos+count])
                pos += count
            length = run.end()-pos-3
            body.extend((128 | (length & 127), (length >> 7) << 6))
            pos = run.end()
        while pos < len(raw):
            count = min(128, len(raw)-pos)
            body.append(count-1)
            body.extend(raw[pos:pos+count])
            pos += count
        result.extend(header[:7])
        result.extend((len(body)+4).to_bytes(4, "big"))
        result.extend(body)
        result.extend(sum(body).to_bytes(4, "big"))
    return bytes(result) + data[offset:]


def payload(language, model=""):
    if language == "SPL":
        data = Path(__file__).with_name("samsung_a4.spl").read_bytes()
        if hashlib.sha256(data).hexdigest() != SPL_HASH:
            raise RuntimeError("Повреждён тестовый лист Samsung")
        return _spl_header(data, chart(model))
    if language == "PCL5":
        # 7.2 x 10.18 inches at 300 dpi. One bit per pixel, black = 1.
        raster = chart(model).resize((2160,3054)).convert("1").tobytes()
        data = bytearray(b"\x1bE\x1b&l26A\x1b&l0O\x1b&l0E\x1b*p90X\x1b*p150Y"
                         b"\x1b*t300R\x1b*r2160S\x1b*r3054T\x1b*r1A\x1b*b0M")
        for i in range(0,len(raster),270):
            data.extend(b"\x1b*b270W")
            data.extend(bytes(v ^ 255 for v in raster[i:i+270]))
        return bytes(data)+b"\x1b*rB\x0c\x1bE"
    if language == "PostScript":
        bits = chart(model).resize((1536,2172)).convert("1").tobytes()
        rows = b"\n".join(bits[i:i+64].hex().encode() for i in range(0,len(bits),64))
        return (b"%!PS-Adobe-3.0\n%%Pages: 1\n%%EndComments\n"
                b"36 50 translate 520 735 scale /row 192 string def\n"
                b"1536 2172 1 [1536 0 0 -2172 0 2172]\n"
                b"{currentfile row readhexstring pop} image\n"+rows+b"\nshowpage\n%%EOF\n\x04")
    raise ValueError("Нет прямой печати для этого языка")


def render(queue, page=None):
    import win32ui
    dc = win32ui.CreateDC()
    dc.CreatePrinterDC(queue)
    try:
        w,h = dc.GetDeviceCaps(8),dc.GetDeviceCaps(10)
        scale = min(w/2100,h/2970)
        x,y = int((w-2100*scale)/2),int((h-2970*scale)/2)
        dib = ImageWin.Dib(page if page is not None else chart().convert("RGB"))
        dc.StartDoc("PrinterAuto A4")
        try:
            dc.StartPage()
            dib.draw(dc.GetSafeHdc(),(x,y,w-x,h-y))
            dc.EndPage()
            dc.EndDoc()
        except Exception:
            import ctypes
            ctypes.windll.gdi32.AbortDoc(ctypes.c_void_p(dc.GetSafeHdc()))
            raise
    finally:
        dc.DeleteDC()
