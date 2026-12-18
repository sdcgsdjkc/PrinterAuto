"""Decoding Epson error codes.

- Fatal error codes ('Printer fatal error code' in AdjProg) come from ErrorDetail.dat shipped next to each
  Adjustment Program (the table differs per model); meanings get a Russian heading, causes are translated.
- Live status (@BDC ST2 block the printer sends over USB): state + error code (table as in gutenprint escputil).
"""
import re
from pathlib import Path

CAUSES = {
    "encoder failure (dirty scale / scale come-off, encoder sensor failure)":
        "энкодер: грязная или слетевшая лента энкодера, неисправен датчик энкодера",
    "main board failure": "неисправна главная плата",
    "timing belt step-out": "ремень каретки проскочил по зубьям",
    "timing belt tension": "слабое натяжение ремня каретки",
    "paper jam": "замятие бумаги",
    "foreign material": "посторонний предмет внутри",
    "harness come-off": "отошёл шлейф / кабель",
    "cr motor failure": "неисправен мотор каретки",
    "pf motor failure": "неисправен мотор подачи бумаги",
    "print head failure": "неисправна печатающая головка",
    "pw sensor failure": "неисправен датчик ширины бумаги (PW)",
    "main frame transformation": "деформирована рама принтера",
}

# (keyword in the English meaning, Russian heading) — first match wins
TOPICS = [
    ("x-hot", "Печатающая головка (короткое замыкание / нагрев)"),
    ("head temperature", "Перегрев печатающей головки"),
    ("transistor temperature", "Перегрев транзисторов на главной плате"),
    ("eeprom", "Память EEPROM"),
    ("home position", "Каретка не находит исходную позицию"),
    ("cr lock", "Фиксатор каретки"),
    ("apg", "Механизм зазора головки (APG)"),
    ("pw sensor", "Датчик ширины бумаги (PW)"),
    ("pe sensor", "Датчик наличия бумаги (PE)"),
    ("tray", "Лоток CD/DVD"),
    ("contact", "Нет контакта (чипы / картриджи)"),
    ("card", "Ошибка карты / чипа"),
    ("adf", "Сканер: автоподатчик (ADF)"),
    ("scanner", "Сканер"),
    ("cr ", "Каретка (CR)"),
    ("cr(", "Каретка (CR)"),
    ("pf ", "Подача бумаги (PF)"),
    ("pf(", "Подача бумаги (PF)"),
]


def _translate_cause(line):
    line = line.strip().lstrip("-").strip()
    parts = [p.strip() for p in line.split(",")]
    out = [CAUSES.get(p.lower(), p) for p in parts]
    # keep the encoder phrase (it has commas inside) whole
    if line.lower() in CAUSES:
        out = [CAUSES[line.lower()]]
    return ", ".join(out)


def load_table(folder):
    """{'0C': (meaning, [causes])} from ErrorDetail.dat in an AdjProg folder; {} if there is none."""
    f = Path(folder) / "ErrorDetail.dat"
    if not f.exists():
        return {}
    text = f.read_bytes().decode("cp1252", "replace")
    table = {}
    for m in re.finditer(r'\[PRN_([0-9A-F]+)H\]\s*MEANING="(.*?)"\s*DESCRIPTION="(.*?)"', text, re.S | re.I):
        causes = [c for c in m.group(3).split("\\r\\n") if c.strip()]
        table[m.group(1).upper().zfill(2)] = (m.group(2), causes)
    return table


def describe_fatal(code, table):
    """'0C H' -> ['0CH: Каретка (CR) — CR PID lock error', '   причины: ...']."""
    c = re.sub(r"[^0-9A-F]", "", (code or "").upper().replace("H", " ").strip())
    if not c or int(c, 16) == 0:
        return ["нет"]
    c = c.zfill(2)
    if c not in table:
        return [f"{c}H — нет в таблице этой модели"]
    meaning, causes = table[c]
    low = meaning.lower() + " "
    topic = next((ru for key, ru in TOPICS if key in low), "")
    lines = [f"{c}H: {topic} — {meaning}" if topic else f"{c}H: {meaning}"]
    for cause in causes:
        lines.append("   • " + _translate_cause(cause))
    return lines


# ---------------------------------------------------------------- live status (@BDC ST2)

ST2_STATE = {0x00: "ошибка", 0x01: "самопечать", 0x02: "занят", 0x03: "ожидание", 0x04: "готов",
             0x05: "пауза", 0x07: "прочистка", 0x08: "заводской режим (транспортировка)"}
ST2_ERROR = {
    0x00: "фатальная ошибка", 0x01: "выбран другой интерфейс", 0x02: "открыта крышка",
    0x04: "замятие бумаги", 0x05: "кончились чернила", 0x06: "нет бумаги",
    0x0C: "неверный размер / тип / путь бумаги", 0x10: "переполнен памперс (Ink overflow) — нужен сброс",
    0x11: "ожидание возврата бумаги", 0x12: "подача двух листов", 0x1A: "открыта крышка картриджей",
    0x1C: "ошибка резака", 0x1D: "ошибка, связанная с резаком", 0x22: "нет ёмкости для отработки",
    0x25: "открыта задняя крышка", 0x29: "выдвинут лоток CD/DVD", 0x2A: "ошибка карты памяти",
    0x2B: "открыта крышка лотка", 0x2C: "переполнение картриджа", 0x33: "невозможна начальная заправка",
    0x36: "открыта крышка ёмкости для отработки", 0x37: "открыта крышка сканера / передняя крышка",
    0x41: "требуется обслуживание", 0x47: "печать запрещена", 0x4A: "ёмкость для отработки почти полная",
    0x4B: "драйвер не подходит",
}


def parse_st2(data):
    """Raw bytes containing a whole '@BDC ST2' block -> {'state': .., 'error': ..}; None if not (yet) complete."""
    i = data.find(b"@BDC ST2\r\n")
    if i < 0 or len(data) < i + 12:
        return None
    n = data[i + 10] | data[i + 11] << 8
    if len(data) < i + 12 + n:
        return None
    body = data[i + 12:i + 12 + n]
    res, p = {}, 0
    while p + 2 <= len(body):
        t, ln = body[p], body[p + 1]
        v = body[p + 2:p + 2 + ln]
        if t == 0x01 and v:
            res["state"] = ST2_STATE.get(v[0], f"код {v[0]:02X}")
        elif t == 0x02 and v:
            res["error"] = ST2_ERROR.get(v[0], f"код ошибки {v[0]:02X}H")
        p += 2 + ln
    return res
