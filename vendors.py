"""Brand-specific service commands: nozzle check, cleaning, ink flush, status.

Epson: ESC/P remote-mode commands (as in Gutenprint escputil, GPL).
Canon: IVEC maintenance XML (as in taktekhq/canon-ij-maint and AdrianBonpin/canon-g1010-ivec, MIT).
HP:    LEDM internal print jobs over the HP USB service interface.
"""
import re
import xml.etree.ElementTree as ET

import usbio


class Printer:
    brand = "?"
    has_pampers = False
    clean_levels = ["Прочистка"]
    flush_level = None  # index in clean() levels that is the ink flush ("Прокачка"); None = not available

    def __init__(self, info):
        self.info = info
        self.path = info["path"]
        self.model = info.get("MDL", "")
        self.serial = info.get("SN", "")
        self.port = None  # Windows USBnnn port, filled in by the session

    def title(self):
        return f"{self.info.get('MFG', '')} {self.model}".strip()

    def status(self):
        """-> list of (severity, text) problems; empty list = no errors reported."""
        return []

    def nozzle_check(self):
        raise NotImplementedError

    def clean(self, level=0):
        raise NotImplementedError

    def feed_sheet(self, queue):
        """Pull one sheet through via the Windows queue (works with any vendor driver). A single light dot is
        printed because drivers skip completely blank pages."""
        import win32ui
        dc = win32ui.CreateDC()
        dc.CreatePrinterDC(queue)
        try:
            dc.StartDoc("PrinterAuto: протяжка листа")
            dc.StartPage()
            dc.SetTextColor(0xC0C0C0)
            dc.TextOut(100, 100, ".")
            dc.EndPage()
            dc.EndDoc()
        finally:
            dc.DeleteDC()


# ------------------------------------------------------------------------- Epson

EJL_EXIT_PACKET = b"\x00\x00\x00\x1b\x01@EJL 1284.4\n@EJL     \n\x1b@"
REMOTE_START = b"\x1b@\x1b(R\x08\x00\x00REMOTE1"
REMOTE_END = b"\x1b\x00\x00\x00\x1b\x00"
PRINT_END = b"\x0c\x1b\x00\x1b\x00"


def _rc(cmd, *args):
    return cmd.encode() + bytes([len(args) & 0xFF, len(args) >> 8]) + bytes(args)


class Epson(Printer):
    brand = "Epson"
    has_pampers = True
    clean_levels = ["Прочистка (CL1)", "Прочистка (CL2)", "Прочистка (CL3)", "Прокачка (Power ink flushing)"]
    flush_level = 3

    def _send(self, body):
        usbio.write_raw(self.path, EJL_EXIT_PACKET + REMOTE_START + body + REMOTE_END + PRINT_END)

    def nozzle_check(self):
        self._send(_rc("VI", 0, 0) + _rc("NC", 0, 0x10) + _rc("NC", 0, 0))

    def clean(self, level=0, status=print):
        import ewr
        return ewr.clean(self.path, level, log=status)

    def st2(self):
        """Live status {'state': .., 'error': ..} from the '@BDC ST2' block, or None.
        The D4 query (EPSON-CTRL 'st' command) takes ~30 ms on a healthy USB printer; the short raw read
        is only a fallback for devices that push status blocks on their own."""
        import errors
        try:
            st = errors.parse_st2(usbio.d4_query(self.path, "EPSON-CTRL", b"st\x01\x00\x01", timeout=1.0))
        except Exception:
            st = None
        if not st and not usbio.d4_busy():  # do not touch the raw channel while EWR is talking to the printer
            try:
                st = errors.parse_st2(usbio.read_raw(self.path, 0.4,
                                                      done=lambda d: errors.parse_st2(d) is not None))
            except Exception:
                st = None
        return st

    def status(self):
        st = self.st2()
        if not st:
            return []
        res = [("Info", f"состояние: {st.get('state', '?')}")]
        if "error" in st:
            res.append(("Error", st["error"]))
        return res


# ------------------------------------------------------------------------- Canon

CANON_NS = 'xmlns:ivec="http://www.canon.com/ns/cmd/2008/07/common/"'
X1 = '<?xml version="1.0" encoding="utf-8" ?>'
X2 = '<?xml version="1.0" encoding="utf-8"?>'
CL = "</ivec:param_set></ivec:contents></cmd>"


def canon_job(op, params, job_id="00000001"):
    start = (f'{X1}<cmd {CANON_NS}><ivec:contents><ivec:operation>StartJob</ivec:operation>'
             f'<ivec:param_set servicetype="maintenance"><ivec:jobID>{job_id}</ivec:jobID><ivec:bidi>0</ivec:bidi>'
             f'<ivec:jobname/><ivec:username/><ivec:computername/>'
             f'<ivec:job_description><![CDATA[1]]></ivec:job_description>{CL}').encode()
    body = (f'{X2}<cmd {CANON_NS}><ivec:contents><ivec:operation>{op}</ivec:operation>'
            f'<ivec:param_set servicetype="maintenance">{params}<ivec:jobID>{job_id}</ivec:jobID>{CL}').encode()
    end = (f'{X1}<cmd {CANON_NS}><ivec:contents><ivec:operation>EndJob</ivec:operation>'
           f'<ivec:param_set servicetype="maintenance"><ivec:jobID>{job_id}</ivec:jobID>{CL}').encode()
    return start + b"\x00" * len(start) + body + end


class Canon(Printer):
    brand = "Canon"
    clean_levels = ["Прочистка", "Глубокая прочистка", "Прокачка (choke, G1x10-серия)"]
    flush_level = 2

    def nozzle_check(self):
        usbio.write_raw(self.path, canon_job("TestPrint", "<ivec:type>nozzle_check</ivec:type>"))

    def clean(self, level=0, status=print):
        kind = ["regular", "deep", "choke"][level]
        usbio.write_raw(self.path, canon_job(
            "Cleaning", f"<ivec:inkgroup>all</ivec:inkgroup><ivec:type>{kind}</ivec:type>"))
        return f"Команда отправлена ({kind})"


# ------------------------------------------------------------------------- HP

IPDYN_NS = "http://www.hp.com/schemas/imaging/con/ledm/internalprintdyn/2008/03/21"

HP_ALERTS = {
    "incompatibleConsumable": "Несовместимый / не распознан расходник",
    "cartridgeMissing": "Нет картриджа / печатающей головки",
    "missingPrinthead": "Нет печатающей головки",
    "printheadMissing": "Нет печатающей головки",
    "printheadFailure": "Неисправна печатающая головка",
    "inkSystemFailure": "Сбой системы подачи чернил",
    "cartridgeFailure": "Неисправен картридж / печатающая головка",
    "jam": "Замятие бумаги",
    "jamInPrinter": "Замятие бумаги",
    "outOfPaper": "Нет бумаги",
    "inputTrayEmpty": "Нет бумаги",
    "doorOpen": "Открыта крышка",
    "carriageJam": "Застряла каретка",
    "carriageStall": "Застряла каретка",
    "cartridgeLow": "Мало чернил",
    "cartridgeVeryLow": "Очень мало чернил",
    "usedConsumable": "Использованный расходник",
    "counterfeitConsumable": "Неоригинальный расходник",
    "printheadInstallationFailure": "Печатающая головка установлена неправильно",
}
HP_COLORS = {"Black": "чёрная", "CyanMagentaYellow": "цветная", "Cyan": "голубая", "Magenta": "пурпурная",
             "Yellow": "жёлтая", "Tricolor": "цветная"}


class HP(Printer):
    brand = "HP"
    clean_levels = ["Прочистка (уровень 1)", "Прочистка (уровень 2)"]

    def __init__(self, info):
        super().__init__(info)
        self._ledm = None

    @property
    def ledm(self):
        if self._ledm is None:
            self._ledm = usbio.Ledm(self.info["vid"], self.info["pid"])
        return self._ledm

    def _job(self, job):
        xml = (f'<?xml version="1.0" encoding="UTF-8"?><ipdyn:InternalPrintDyn xmlns:ipdyn="{IPDYN_NS}">'
               f"<ipdyn:JobType>{job}</ipdyn:JobType></ipdyn:InternalPrintDyn>")
        code, body = self.ledm.post("/DevMgmt/InternalPrintDyn.xml", xml)
        if code not in (200, 201, 202, 204):
            raise RuntimeError(f"принтер отказал ({code}): {body[:200]}")

    def supported_jobs(self):
        code, body = self.ledm.get("/DevMgmt/InternalPrintCap.xml")
        return re.findall(r"<ipdyn:JobType>([^<]+)</ipdyn:JobType>", body)

    def nozzle_check(self):
        jobs = self.supported_jobs()
        self._job("pqDiagnosticsPage" if "pqDiagnosticsPage" in jobs else "diagnosticsPage")

    def clean(self, level=0, status=print):
        self._job(["cleaningPage", "cleaningPageLevel2"][level])
        return "Команда прочистки отправлена"

    def status(self):
        code, body = self.ledm.get("/DevMgmt/ProductStatusDyn.xml")
        problems = []
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return [("Warning", "не удалось прочитать статус HP")]
        for alert in root.iter():
            if not alert.tag.endswith("}Alert"):
                continue
            fields = {el.tag.split("}")[1]: (el.text or "").strip() for el in alert.iter()}
            aid = fields.get("ProductStatusAlertID", "?")
            sev = fields.get("Severity", "")
            text = HP_ALERTS.get(aid, aid)
            color = fields.get("AlertDetailsMarkerColor")
            if color:
                text += f" — {HP_COLORS.get(color, color)} ПГ/картридж"
            problems.append((sev, text))
        try:
            code, cons = self.ledm.get("/DevMgmt/ConsumableConfigDyn.xml")
            for info in re.findall(r"<ccdyn:ConsumableInfo>(.*?)</ccdyn:ConsumableInfo>", cons, re.S):
                label = re.search(r"<dd:ConsumableLabelCode>([^<]+)", info)
                state = re.search(r"<dd:ConsumableState>([^<]+)", info)
                pn = re.search(r"<dd:ConsumableSelectibilityNumber>([^<]+)", info)
                if label and state:
                    problems.append(("Info", f"Расходник {label.group(1)}: {state.group(1)}"
                                             + (f" ({pn.group(1)})" if pn else "")))
        except Exception:
            pass
        return problems


class Laser(Printer):
    brand = "Лазерный"

    def __init__(self, info):
        super().__init__(info)
        import laser_page
        self.protocol = laser_page.protocol(info)

    def test_page(self):
        import drivers
        import laser_page
        if self.protocol:
            usbio.write_raw(self.path, laser_page.payload(self.protocol, self.title()), timeout=45)
            return "USB · " + self.protocol
        port = drivers.port_of(self.path)
        if not port or port != self.port:
            raise RuntimeError("Проверьте подключение принтера и обновите список")
        queues = [name for name, driver in drivers.queues_on(port)
                  if driver.lower() not in drivers.CLASS_DRIVERS]
        if len(queues) != 1:
            raise RuntimeError(f"Для этой модели нужна одна очередь с драйвером на {port}")
        laser_page.render(queues[0], laser_page.chart(self.title()).convert("RGB"))
        return queues[0]


def is_laser(info):
    model = info.get("MDL", "").upper()
    brand = info.get("MFG", "").upper()
    return ("PANTUM" in brand or "KYOCERA" in brand or
            bool(re.search(r"\b(?:LASERJET|LASER\b|I-SENSYS|IMAGECLASS|ACULASER|PHASER|WORKCENTRE|VERSALINK|"
                           r"(?:SCX|ML|CLP|CLX|SL-M|SL-C|HL|MFC-L|DCP-L|DCP-B|MFC-B|ECOSYS|LBP|MF|SP)[ -]?\d)", model))
            or ("SAMSUNG" in brand and "SPL" in info.get("CMD","").upper())
            or ("BROTHER" in brand and bool(re.search(r"\b(?:DCP|MFC)-\d{4}(?:D|N|W|$)",model))))


def make(info):
    if is_laser(info):
        return Laser(info)

    mfg = (info.get("MFG") or "").upper()
    vid = info.get("vid")
    if "EPSON" in mfg or vid == "04B8":
        return Epson(info)
    if "CANON" in mfg or vid == "04A9":
        return Canon(info)
    if mfg.startswith("HP") or "HEWLETT" in mfg or vid == "03F0":
        return HP(info)
    return None
