"""Client-facing A4 print sample, 300 dpi."""
import colorsys
from datetime import date
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def chart(model="", printed=None):
    im=Image.new('RGB',(2480,3508),'white')
    d=ImageDraw.Draw(im)
    ink='#111e29'; muted='#445564'; teal='#00736e'
    def t(x,y,s,n=38,b=False,c=ink,a='lt'):
        d.text((x,y),s,font=ImageFont.truetype('segoeuib.ttf' if b else 'segoeui.ttf',n),anchor=a,fill=c)
    def line(y):
        d.line((154,y,2326,y),fill='#b0bcc1',width=3)
    def title(x,y,i,s):
        t(x,y+9,i,39,True,teal)
        t(x+93,y,s,54,True)
    for i,col in enumerate(['#00bbdf','#ec277b','#ffce00',ink]):
        x=155+i*39
        d.rounded_rectangle((x,144,x+30,203),14,col)
    t(338,141,'PrinterAuto',58,True)
    t(2326,159,'СТРУЙНАЯ ПЕЧАТЬ     /     A4',34,True,teal,'rt')
    line(254)
    t(148,303,'Образец печати',114,True)
    t(156,475,'Модель',36,False,muted)
    model = " ".join(model.split()) or "Струйный принтер"
    size = 42
    while size > 30 and d.textlength(model, font=ImageFont.truetype("segoeuib.ttf", size)) > 1240:
        size -= 2
    font = ImageFont.truetype("segoeuib.ttf", size)
    if d.textlength(model, font=font) > 1240:
        while d.textlength(model + "…", font=font) > 1240:
            model = model[:-1]
        model += "…"
    t(330,470,model,size,True)
    t(1640,475,'Дата',36,False,muted)
    t(2326,470,(printed or date.today()).strftime("%d.%m.%Y"),42,True,ink,"rt")
    with Image.open(Path(__file__).parent / "assets" / "bee-eater.png") as photo:
        im.paste(photo, (154,574))
    t(154,1337,'Золотистая щурка',38,True)
    t(2326,1339,'На светлом фоне легче заметить полосы и пропуски цвета.',35,False,muted,'rt')
    line(1428)
    title(154,1486,'01','Оттенки и плотность')
    t(2326,1503,'Сравните соседние оттенки в каждом ряду.',35,False,muted,'rt')
    for i,(name,clr) in enumerate(zip(['Голубой','Пурпурный','Жёлтый','Чёрный'],[(0,255,255),(255,0,255),(255,255,0),(0,0,0)])):
        y=1658+i*115
        t(155,y+26,name,37,True)
        for j in range(10):
            x=450+188*j
            if i==0:t(x+90,1596,str(10*(j+1))+' %',31,False,muted,'mt')
            d.rectangle((x,y,x+182,y+103),tuple(round(255-(255-v)*(j+1)/10) for v in clr))
    title(154,2194,'02','Плавность переходов')
    t(2326,2210,'Проверьте, нет ли полос и резких границ.',35,False,muted,'rt')
    for x in range(2172):
        u=x/2171
        d.line((154+x,2300,154+x,2423),tuple(round(v*255) for v in colorsys.hsv_to_rgb(u,1,1)))
        d.line((154+x,2438,154+x,2522),(round(u*255),)*3)
    line(2608)
    title(154,2672,'03','Тонкие линии')
    title(1280,2672,'04','Чёткость текста')
    for i in range(3):
        x=154+i*335
        for k in range(0,300,4*(i+1)):
            d.line((x+k,2796,x+k,2915),'black',i+1)
        for k in range(0,119,4*(i+1)):
            d.line((x,2930+k,x+298,2930+k),'black',i+1)
        t(x+150,3090,['1 пиксель','2 пикселя','3 пикселя'][i],32,False,muted,'mt')
    for i,n in enumerate([6,8,10,12]):
        t(1280,2792+i*78,str(n)+' пт',31,True,teal)
        d.text((1420,2792+i*78),'Аа Бб Вв   •   Abc   0123456789',font=ImageFont.truetype('arial.ttf',round(n*300/72)),anchor='lt',fill='black')
    d.rectangle((1280,3100,2326,3190),'black')
    t(1330,3124,'Белый текст на чёрном фоне   0123456789',38,False,'white')
    line(3260)
    t(154,3301,'PrinterAuto',37,True)
    t(2326,3301,'Цветопередача зависит от бумаги, чернил и настроек печати.',34,False,muted,'rt')
    return im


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
