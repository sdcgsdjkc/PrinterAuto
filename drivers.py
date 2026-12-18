"""Make sure a connected USB printer has a vendor driver; if not, fetch it from Microsoft Update Catalog."""
import html
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import winreg
from datetime import datetime
from pathlib import Path

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
CATALOG = "https://www.catalog.update.microsoft.com"
CLASS_DRIVERS = ("microsoft ipp class driver", "generic / text only")


def ps(cmd):
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + cmd],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout.strip()


def _iface_key(interface_path):
    return (r"SYSTEM\CurrentControlSet\Control\DeviceClasses\{28d78fad-5a12-11d1-ae5b-0000f803a8c2}"
            + "\\" + interface_path.replace("\\\\?\\", "##?#"))


def port_of(interface_path):
    """USB001-style port name for a USBPRINT interface path."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _iface_key(interface_path) + r"\#\Device Parameters") as k:
            base = winreg.QueryValueEx(k, "Base Name")[0]
            num = winreg.QueryValueEx(k, "Port Number")[0]
            return f"{base}{num:03d}"
    except OSError:
        return None


def port_number(port):
    m = re.fullmatch(r"USB(\d+)", port or "", re.I)
    return int(m.group(1)) if m else 0


def renumber_port(interface_path, status=print, timeout=120):
    """Re-detect the printer on the lowest free USBnnn port: old AdjProg builds fail with Communication error
    20000010 on high port numbers. Its queue and devnodes are removed as SYSTEM (renumber_port.ps1); Windows
    recreates the queue with the installed driver. Needs admin rights. -> new port name."""
    old = port_of(interface_path)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _iface_key(interface_path)) as k:
        instance = winreg.QueryValueEx(k, "DeviceInstance")[0]
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "run_renumber.ps1"),
                    "-Instance", instance], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    end = time.time() + timeout
    while time.time() < end:
        new = port_of(interface_path)
        if new and new != old and queues_on(new):
            return new
        time.sleep(3)
    raise TimeoutError(f"порт не сменился (был {old}, сейчас {port_of(interface_path)}), см. renumber_port.log")


def _q(s):
    """Quote a value for a single-quoted PowerShell string."""
    return str(s).replace("'", "''")


def queues_on(port):
    """[(queue name, driver name)] of printer queues on this port (direct spooler call, no PowerShell)."""
    import win32print
    res = []
    for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL, None, 2):
        if (port or "").upper() in [x.strip().upper() for x in (p["pPortName"] or "").split(",")]:
            res.append((p["pPrinterName"], p["pDriverName"]))
    return res


def hardware_ids(port):
    out = ps(f"(Get-PnpDevice | Where-Object InstanceId -like 'USBPRINT\\*{port}' | Select-Object -First 1)"
             ".HardwareID -join \"`n\"")
    return [l for l in out.splitlines() if l]


CLEANUP_SCRIPT = r"""
$brands = '%s'
$present = Get-PnpDevice -PresentOnly | Where-Object InstanceId -like 'USBPRINT\*' |
    ForEach-Object { if ($_.InstanceId -match '(USB\d{3})$') { $Matches[1] } }
Get-Printer | Where-Object { $_.Name -match "^($brands)" -and $_.PortName -match '^USB\d{3}$' -and $present -notcontains $_.PortName } |
    ForEach-Object { Remove-Printer -Name $_.Name; 'QUEUE ' + $_.Name }
Get-PnpDevice | Where-Object { $_.InstanceId -match "^USBPRINT\\($brands)" -and $_.Status -eq 'Unknown' } |
    ForEach-Object { pnputil /remove-device "$($_.InstanceId)" | Out-Null; 'DEVICE ' + $_.FriendlyName }
"""


def cleanup_stale_queues(brands):
    """Delete queues + ghost devices of disconnected printers of these brands, so Windows doesn't pile up
    '(копия N)' queues on dead ports (AdjProg 'Auto selection' then hits a dead port -> Communication error).
    Drivers stay installed; Windows recreates the queue on the right port at next plug-in."""
    if not brands:
        return []
    out = ps(CLEANUP_SCRIPT % "|".join(re.escape(b) for b in brands))
    return [l for l in out.splitlines() if l.startswith(("QUEUE ", "DEVICE "))]


SPOOLER_STATUS = [
    (0x8, "замятие бумаги"), (0x10, "нет бумаги"), (0x40, "проблема с бумагой"), (0x400000, "открыта крышка"),
    (0x40000, "нет чернил"), (0x20000, "мало чернил"), (0x100000, "требуется вмешательство"),
    (0x2, "ошибка"), (0x80, "не в сети"), (0x1000, "недоступен"), (0x1, "пауза"),
    (0x400, "идёт печать"), (0x200, "занят"), (0x4000, "обработка задания"), (0x8000, "инициализация"),
    (0x2000, "ожидание"), (0x1000000, "энергосбережение"),
]


def spooler_status(port):
    """What Windows knows about the queue(s) on this port -> (text, is_problem) or None if there is no queue."""
    import win32print
    for name, _ in queues_on(port):
        h = win32print.OpenPrinter(name)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
        st = info["Status"]
        if (info["Attributes"] & 0x400) and not st:  # WORK_OFFLINE
            return "работа в автономном режиме", True
        words = [t for bit, t in SPOOLER_STATUS if st & bit]
        problem = any(st & bit for bit, _ in SPOOLER_STATUS[:11])
        jobs = info["cJobs"]
        text = ", ".join(words) or "готов"
        return text + (f", заданий в очереди: {jobs}" if jobs else ""), problem
    return None


def needs_driver(port):
    q = queues_on(port)
    return not q or all(d.lower() in CLASS_DRIVERS for _, d in q), q


def _get(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def catalog_search(query):
    page = _get(f"{CATALOG}/Search.aspx?q={urllib.parse.quote(query)}").decode("utf-8", "replace")
    rows = []
    for m in re.finditer(r'<tr id="([0-9a-f\-]{36})_R\d+"[\s\S]*?</tr>', page):
        uid = m.group(1)
        cells = [html.unescape(re.sub(r"<[^>]+>", " ", c)).strip()
                 for c in re.findall(r"<td[^>]*>([\s\S]*?)</td>", m.group(0))]
        cells = [re.sub(r"\s+", " ", c) for c in cells]
        if len(cells) < 6:
            continue
        title, products, klass, date = cells[1], cells[2], cells[3], cells[4]
        try:
            d = datetime.strptime(date, "%m/%d/%Y")
        except ValueError:
            d = datetime.min
        rows.append(dict(id=uid, title=title, products=products, klass=klass, date=d))
    return rows


def catalog_download_url(uid):
    body = urllib.parse.urlencode({"updateIDs": f'[{{"size":0,"languages":"","uidInfo":"{uid}","updateID":"{uid}"}}]'})
    page = _get(f"{CATALOG}/DownloadDialog.aspx", body.encode()).decode("utf-8", "replace")
    m = re.search(r"url = '([^']+)'", page)
    return m.group(1) if m else None


WU_SCRIPT = r"""
$ids = @(%s)
$s = New-Object -ComObject Microsoft.Update.Session
$se = $s.CreateUpdateSearcher()
$res = $se.Search("IsInstalled=0 and Type='Driver'")
$col = New-Object -ComObject Microsoft.Update.UpdateColl
foreach ($u in $res.Updates) { if ($ids -contains $u.DriverHardwareID) { [void]$col.Add($u); 'FOUND ' + $u.Title } }
if ($col.Count -eq 0) { 'NONE'; exit }
$d = $s.CreateUpdateDownloader(); $d.Updates = $col; [void]$d.Download()
$i = $s.CreateUpdateInstaller(); $i.Updates = $col; 'RESULT ' + $i.Install().ResultCode
"""


def windows_update_install(hwids, status=print):
    """Ask Windows Update for a driver matching this device's hardware IDs (works for Epson too)."""
    if not hwids:
        return False
    status("ищу драйвер через Windows Update…")
    out = ps(WU_SCRIPT % ",".join("'" + h.replace("'", "''") + "'" for h in hwids))
    for line in out.splitlines():
        if line.startswith("FOUND"):
            status("Windows Update: " + line[6:])
    return "RESULT 2" in out or "RESULT 3" in out  # orcSucceeded / orcSucceededWithErrors


def install_driver(mfg, model, port, status=print):
    """Find, download and install a driver for the printer on `port`. Needs admin rights."""
    hwids = hardware_ids(port)
    if windows_update_install(hwids, status):
        subprocess.run(["pnputil", "/scan-devices"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return "драйвер установлен через Windows Update"
    core = [h.split("\\", 1)[-1].upper() for h in hwids if h.upper().startswith("USBPRINT\\")]
    model_q = re.sub(r"\bseries\b", "", model, flags=re.I).strip()
    for query in (f"{mfg} {model_q}", model_q):
        rows = [r for r in catalog_search(query) if "Printers" in r["klass"] or "Printer" in r["title"]]
        rows.sort(key=lambda r: ("Windows 10" in r["products"] or "Windows 11" in r["products"], r["date"]),
                  reverse=True)
        if rows:
            break
    if not rows:
        raise LookupError(f"ни Windows Update, ни каталог Microsoft не знают драйвера для «{mfg} {model}»")
    work = Path(tempfile.mkdtemp(prefix="drv_", dir=os.environ.get("TEMP")))
    for row in rows[:3]:
        url = catalog_download_url(row["id"])
        if not url:
            continue
        status(f"скачиваю драйвер: {row['title']} ({row['date']:%d.%m.%Y})")
        cab = work / "driver.cab"
        cab.write_bytes(_get(url))
        sig = ps(f"(Get-AuthenticodeSignature '{cab}').Status")
        if sig != "Valid":
            status(f"подпись файла недействительна ({sig}) — пропускаю")
            continue
        out = work / row["id"]
        out.mkdir()
        subprocess.run(["expand.exe", str(cab), "-F:*", str(out)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        infs = []
        for inf in out.rglob("*.inf"):
            text = inf.read_bytes().decode("utf-16" if inf.read_bytes()[:2] == b"\xff\xfe" else "latin-1", "replace").upper()
            if any(c in text for c in core) or model_q.upper() in text:
                infs.append(inf)
        if not infs:
            status("в пакете нет этой модели — пробую следующий")
            continue
        for inf in infs:
            status(f"устанавливаю {inf.name}")
            subprocess.run(["pnputil", "/add-driver", str(inf), "/install"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        subprocess.run(["pnputil", "/scan-devices"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        q = queues_on(port)
        drv = ps(f"Get-PrinterDriver | Where-Object Name -like '*{_q(model_q)}*' | Select-Object -First 1 -ExpandProperty Name")
        if drv and q and all(d != drv for _, d in q):
            for name, _ in q:
                ps(f"Set-Printer -Name '{_q(name)}' -DriverName '{_q(drv)}'")
        elif drv and not q:
            ps(f"Add-Printer -Name '{_q(drv)}' -DriverName '{_q(drv)}' -PortName '{_q(port)}'")
        return f"драйвер установлен ({row['title']})"
    raise LookupError("не удалось установить драйвер ни из одного пакета")
