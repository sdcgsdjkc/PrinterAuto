"""Epson Adjustment Program (AdjProg) automation: index, waste-ink counter reset, ink charge / cleaning."""
import ctypes
import ctypes.wintypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")  # pywinauto: "32-bit application should be automated using 32-bit Python"
from pywinauto import Application  # noqa: E402

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
INDEX_FILE = HERE / "adjprog_index.json"
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
STORE = HERE / "adjprog"  # AdjProgs travel with the program: copy the PrinterAuto folder to another PC and they work
COMPAT_FILE = HERE / "adjprog_compat.json"  # learned "this printer model is served by that AdjProg model" pairs


def _abs(p):
    """Config / index paths may be relative to the program folder (portable) or absolute."""
    p = Path(os.path.expandvars(str(p)))
    return p if p.is_absolute() else HERE / p


def _rel(p):
    p = Path(p)
    try:
        return str(p.relative_to(HERE))
    except ValueError:
        return str(p)
EXE_RE = re.compile(r"(adj.*|.*reset.*|L\d{3,4})\.exe$", re.I)

ID_SELECT, ID_PARTICULAR, ID_OK = 1060, 1002, 1
ID_MODEL_COMBO, ID_PORT_COMBO, ID_ITEMS_LIST = 1389, 1391, 1210
ID_WASTE_CHECKS = (1423, 1424, 1425)
ID_WASTE_VALUES = (1153, 1163, 1164)
ID_WASTE_PCT = (1564, 1571)  # main / platen pad, % of the limit (not in every build)
ID_INFO_CHECK, ID_INFO_LIST = 1342, 1729
ID_CHECK, ID_INITIALIZE = 1046, 1151
ID_CLEAN_COMBO, ID_CLEAN_BTN = 1488, 1070


def norm_model(s):
    s = re.sub(r"\(.*?\)|series|серия|epson", "", s or "", flags=re.I)
    return re.sub(r"[\s_\-]", "", s).upper()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------- index

def adjprog_running():
    """True while we drive an AdjProg (on the hidden desktop) or one is open by hand on this desktop."""
    from pywinauto import findwindows
    return bool(_active) or any(_is_main(h) for h in findwindows.find_windows(class_name="#32770", visible_only=True))


def kill_orphans():
    """AdjProgs left running from our folder (e.g. PrinterAuto was restarted mid-operation) keep the printer's
    connection busy — kill them. Called once at start, when none of them can be ours."""
    folder = str(STORE).replace("'", "''")
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    f"Get-Process | Where-Object {{ $_.Path -like '{folder}\\*' }} | Stop-Process -Force"],
                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def _candidate_exes():
    for folder in [STORE] + [_abs(f) for f in CONFIG.get("adjprog_folders", []) if _abs(f) != STORE]:
        if folder.exists():
            for p in folder.rglob("*.exe"):
                if EXE_RE.search(p.name) and "loader" not in p.name.lower():
                    yield p


_user32 = ctypes.windll.user32


def _is_main(hwnd):
    """AdjProg main window = dialog with Select + Particular adjustment mode buttons (title varies by build)."""
    return bool(_user32.GetDlgItem(hwnd, ID_SELECT) and _user32.GetDlgItem(hwnd, ID_PARTICULAR))


def _main_window(app, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        for w in app.windows():
            if w.is_visible() and w.class_name() == "#32770" and _is_main(w.handle):
                return w
        time.sleep(0.15)
    raise TimeoutError("окно Adjustment Program не появилось")


def _find(app, cls, cid, timeout=10, visible=True):
    end = time.time() + timeout
    while time.time() < end:
        for w in app.windows():
            if visible and not w.is_visible():
                continue
            for c in w.descendants():
                try:
                    if c.class_name() == cls and c.control_id() == cid and (not visible or c.is_visible()):
                        return c
                except Exception:
                    pass
        time.sleep(0.1)
    raise TimeoutError(f"не найден элемент {cls}#{cid}")


def _child(win, cls, cid):
    for c in win.descendants():
        if c.class_name() == cls and c.control_id() == cid:
            return c
    raise LookupError(f"{cls}#{cid} не найден в окне {win.window_text()!r}")


def _ok_near(ctrl):
    """OK button of the dialog that contains ctrl (nearest ancestor that has one)."""
    w = ctrl.parent()
    while w is not None:
        try:
            return _child(w, "Button", ID_OK)
        except LookupError:
            w = w.parent()
    raise LookupError("кнопка OK не найдена")


# ------------------------------------------------------------------ background (hidden desktop)
# AdjProg is started on a separate, never-shown Windows desktop: nothing appears on the technician's monitor or
# taskbar and focus is not stolen. The worker thread that drives it switches to that desktop too (window
# enumeration is per desktop); we only use window messages, which work on an invisible desktop.

BG_DESKTOP = "PrinterAutoBg"
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_desk = None
_active = set()  # pids of AdjProgs we are driving right now


class _SI(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("lpReserved", ctypes.c_wchar_p), ("lpDesktop", ctypes.c_wchar_p),
                ("lpTitle", ctypes.c_wchar_p)] + [(n, ctypes.c_ulong) for n in (
                "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars", "dwFillAttribute", "dwFlags")] + [
                ("wShowWindow", ctypes.c_ushort), ("cbReserved2", ctypes.c_ushort), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", ctypes.c_void_p), ("hStdOutput", ctypes.c_void_p), ("hStdError", ctypes.c_void_p)]


class _PI(ctypes.Structure):
    _fields_ = [("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
                ("dwProcessId", ctypes.c_ulong), ("dwThreadId", ctypes.c_ulong)]


class _Proc:
    """Minimal Popen look-alike for a process made with CreateProcessW."""

    def __init__(self, pi):
        self.pid, self._h = pi.dwProcessId, pi.hProcess
        _k32.CloseHandle(ctypes.c_void_p(pi.hThread))

    def kill(self):
        if self._h:
            _k32.TerminateProcess(ctypes.c_void_p(self._h), 1)
            _k32.CloseHandle(ctypes.c_void_p(self._h))
            self._h = None


def _enter_background():
    """Switch the calling (worker) thread to the hidden desktop. False = run AdjProg visibly instead."""
    global _desk
    if not CONFIG.get("adjprog_background", True):
        return False
    _user32.CreateDesktopW.restype = ctypes.c_void_p
    if not _desk:
        _desk = _user32.CreateDesktopW(BG_DESKTOP, None, None, 0, 0x10000000, None)  # GENERIC_ALL
    return bool(_desk) and bool(_user32.SetThreadDesktop(ctypes.c_void_p(_desk)))


def _launch(exe, background):
    if not background:
        return subprocess.Popen([str(exe)], cwd=str(Path(exe).parent))
    si = _SI(cb=ctypes.sizeof(_SI), lpDesktop=BG_DESKTOP)
    pi = _PI()
    if not _k32.CreateProcessW(str(exe), None, None, None, False, 0, None, str(Path(exe).parent),
                               ctypes.byref(si), ctypes.byref(pi)):
        raise OSError(ctypes.get_last_error(), f"не удалось запустить {exe}")
    return _Proc(pi)


def _start(exe):
    """Launch AdjProg (in the background, see _launch) and connect to whichever process owns its main window
    (protected/cracked builds often show it from a child process)."""
    from pywinauto import findwindows
    background = _enter_background()
    before = set(findwindows.find_windows(class_name="#32770"))
    p = _launch(exe, background)
    _active.add(p.pid)
    end = time.time() + 30
    while time.time() < end:
        try:
            for h in findwindows.find_windows(class_name="#32770", visible_only=True):
                if h in before:
                    continue
                app = Application(backend="win32").connect(handle=h)
                if _is_main(h):
                    return p, app
                dlg = app.window(handle=h)
                # license agreement shown by some builds before the main window
                accept = [c for c in dlg.wrapper_object().children() if c.window_text() == "Accept"]
                if accept:
                    accept[0].click()
                    before.add(h)
        except Exception:
            pass  # window vanished between enumeration and connect — look again
        time.sleep(0.15)
    _kill(p, Application(backend="win32"))
    raise TimeoutError(f"{Path(exe).name}: окно Adjustment Program не появилось")


def _models_of(exe):
    p, app = _start(exe)
    try:
        main = _main_window(app)
        _child(main, "Button", ID_SELECT).click()
        combo = _find(app, "ComboBox", ID_MODEL_COMBO)
        return [t for t in combo.item_texts() if t.strip()]
    finally:
        _kill(p, app)


_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
_k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.wintypes.UINT]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]


def _terminate(pid):
    """Kill a process by PID directly (no taskkill subprocess — saves ~0.2 s per process)."""
    h = _k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
    if h:
        _k32.TerminateProcess(h, 1)
        _k32.CloseHandle(h)


def _kill(p, app):
    try:
        for w in app.windows():
            try:
                pid = w.process_id()
                if pid and pid != p.pid:
                    _terminate(pid)  # protected builds show the main window from a child process
            except Exception:
                pass
    except Exception:
        pass
    p.kill()
    _active.discard(p.pid)


_index_lock = threading.Lock()


def build_index(force=False):
    with _index_lock:  # two printer panels may ask at once
        return _build_index(force)


def _build_index(force):
    idx = {}
    if INDEX_FILE.exists() and not force:
        idx = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    changed = False
    seen = set()
    for exe in _candidate_exes():
        key = _rel(exe)
        mtime = exe.stat().st_mtime
        if key in seen:
            continue
        seen.add(key)
        if key in idx and idx[key].get("mtime") == mtime:
            continue
        twin = next((k for k, v in idx.items() if v.get("mtime") == mtime and Path(k).name == exe.name), None)
        if twin:  # same build copied elsewhere (e.g. into adjprog\) — no need to launch it again
            idx[key] = dict(idx[twin])
            changed = True
            continue
        log(f"индексирую {exe}")
        try:
            models = _models_of(exe)
        except Exception as e:
            models = []
            log(f"  не удалось: {e}")
        idx[key] = {"mtime": mtime, "models": models}
        changed = True
        log(f"  модели: {models}")
    for key in [k for k in idx if not _abs(k).exists()]:
        del idx[key]
        changed = True
    if changed:
        INDEX_FILE.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    return idx


_compat_lock = threading.Lock()
_trial = {}  # printer model -> AdjProg model tried right now; remembered only if the whole operation succeeds


def _compat_load():
    """Learned compatibility pairs: [{'printer', 'adjprog', 'uses', 'last'}] (normalized models)."""
    try:
        data = json.loads(COMPAT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("entries", []) if isinstance(data, dict) else data
    out = []
    for e in entries if isinstance(entries, list) else []:
        try:
            printer, prog = norm_model(e["printer"]), norm_model(e["adjprog"])
        except (KeyError, TypeError):
            continue
        if printer and prog and printer != prog:
            try:
                uses = max(1, int(e.get("uses", 1)))
            except (TypeError, ValueError):
                uses = 1
            out.append({"printer": printer, "adjprog": prog, "uses": uses, "last": str(e.get("last", ""))})
    return out


def _compat_save(entries):
    data = {"version": 1, "entries": sorted(entries, key=lambda e: (e["printer"], -e["uses"], e["adjprog"]))}
    COMPAT_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def add_compat(printer, adjprog_model, uses=1, last=None):
    """Remember (or reinforce) that an AdjProg for adjprog_model works for this printer model."""
    printer, prog = norm_model(printer), norm_model(adjprog_model)
    if not printer or not prog or printer == prog:
        return None
    with _compat_lock:
        entries = _compat_load()
        stamp = last or time.strftime("%Y-%m-%dT%H:%M:%S")
        hit = next((e for e in entries if e["printer"] == printer and e["adjprog"] == prog), None)
        if hit:
            hit["uses"] += uses
            hit["last"] = max(hit["last"], stamp)
        else:
            hit = {"printer": printer, "adjprog": prog, "uses": uses, "last": stamp}
            entries.append(hit)
        _compat_save(entries)
    return hit


def begin_trial(printer, adjprog_model):
    """Use a pair for this run only: end_trial(ok=True) remembers it, ok=False forgets it."""
    _trial[norm_model(printer)] = norm_model(adjprog_model)


def end_trial(printer, ok):
    """Finish a trial: remember the pair only if the whole operation succeeded. -> AdjProg model or None."""
    prog = _trial.pop(norm_model(printer), None)
    if ok and prog:
        try:
            add_compat(printer, prog)
        except OSError as e:
            log(f"не удалось запомнить совместимость {printer} -> {prog}: {e}")
    return prog


def note_use(model, prog_model):
    """A printer was actually serviced by an AdjProg of another model: reinforce that pair."""
    if norm_model(model) in _trial:
        return  # the result is not known yet: end_trial writes it only if everything succeeds
    if norm_model(prog_model) not in _model_names(model)[1:]:
        return
    try:
        add_compat(model, prog_model)
    except OSError as e:
        log(f"не удалось запомнить совместимость {model} -> {prog_model}: {e}")


def remove_compat(printer, adjprog_model):
    """Forget a pair (e.g. it turned out not to work). -> True if it was there."""
    printer, prog = norm_model(printer), norm_model(adjprog_model)
    with _compat_lock:
        entries = _compat_load()
        left = [e for e in entries if not (e["printer"] == printer and e["adjprog"] == prog)]
        if len(left) != len(entries):
            _compat_save(left)
            return True
    return False


def compat_entries():
    return _compat_load()


def compat_export():
    return {"version": 1, "entries": _compat_load()}


def compat_import(path):
    """Merge an exported list into the local one; returns how many pairs were merged."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("entries", []) if isinstance(data, dict) else data
    n = 0
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and e.get("printer") and e.get("adjprog"):
            add_compat(e["printer"], e["adjprog"], int(e.get("uses", 1) or 1), e.get("last"))
            n += 1
    return n


def _model_names(model):
    """The model plus its equivalents, normalized: config adjprog_aliases + learned pairs,
    e.g. an AdjProg built for L3110 also serves L3100."""
    names = [norm_model(model)]
    trial = _trial.get(names[0])
    if trial and trial not in names:
        names.append(trial)
    aliases = CONFIG.get("adjprog_aliases", {})
    for key, value in aliases.items():
        if norm_model(key) != names[0]:
            continue
        for alias in (value if isinstance(value, list) else [value]):
            a = norm_model(alias)
            if a and a not in names:
                names.append(a)
    for e in _compat_load():
        if e["printer"] == names[0] and e["adjprog"] not in names:
            names.append(e["adjprog"])
    return names


def find_exe(model):
    """-> (absolute exe path, model name as AdjProg lists it); exact model first, then aliases,
    copies inside the program folder win."""
    names = _model_names(model)
    hits = [(_abs(exe), m) for exe, rec in build_index().items() for m in rec["models"]
            if norm_model(m) in names]
    hits.sort(key=lambda h: (norm_model(h[1]) != names[0], STORE not in h[0].parents))
    return (str(hits[0][0]), hits[0][1]) if hits else (None, None)


# --------------------------------------------------------------------------- download

class NoAdjProg(LookupError):
    """No Adjustment Program for this model, none could be downloaded — ask the technician for a file."""


class UnsupportedModel(LookupError):
    """The chosen AdjProg does not list this model; supported = the models it does list."""

    def __init__(self, model, supported):
        self.model, self.supported = model, supported
        super().__init__(f"выбранная программа не поддерживает {model}"
                         + (f" (она для {', '.join(supported)})" if supported else ""))


def _defender_check(file):
    defender = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"
    if defender.exists():
        res = subprocess.run([str(defender), "-Scan", "-ScanType", "3", "-File", str(file), "-DisableRemediation"],
                             capture_output=True, text=True, encoding="cp866", errors="replace",
                             creationflags=subprocess.CREATE_NO_WINDOW)
        out = ((res.stdout or "") + (res.stderr or "")).strip()
        # MpCmdRun returns 2 both for "threat found" and when Defender is disabled / the scan could not run
        failed = re.search(r"product/feature disabled|0x80004005|could not be started|failed with hr", out, re.I)
        threat = re.search(r"threat|malware|virus|trojan|hacktool|угроз|вирус", out, re.I)
        if res.returncode == 2 and threat and not failed:
            raise RuntimeError(f"Защитник Windows нашёл угрозу в {Path(file).name} — не беру")
        if res.returncode == 2:
            log(f"Защитник Windows не смог проверить {Path(file).name} (отключён?) — пропускаю проверку")


def _unpack(file, dest):
    """Extract an archive into dest (zip natively; rar/7z need 7-Zip; tries config archive_passwords)."""
    sevenzip = next((p for p in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe")
                     if Path(p).exists()), None)
    if sevenzip:
        for pw in CONFIG.get("archive_passwords", [""]):
            r = subprocess.run([sevenzip, "x", "-y", f"-p{pw}", f"-o{dest}", str(file)], capture_output=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            if r.returncode == 0:
                return
        raise RuntimeError(f"не удалось распаковать {Path(file).name} (пароль?)")
    if Path(file).suffix.lower() != ".zip":
        raise RuntimeError("для .rar/.7z нужен установленный 7-Zip")
    import zipfile
    zipfile.ZipFile(file).extractall(dest)


def import_adjprog(src, model, status=log):
    """Take an AdjProg the technician picked (its .exe — the whole folder is copied, it needs its DLLs — or an
    archive) into adjprog\\<MODEL>\\ inside the program folder, reindex, check it supports the model."""
    src = Path(src)
    dest = STORE / norm_model(model)
    _defender_check(src)
    if src.suffix.lower() in (".zip", ".rar", ".7z"):
        status(f"распаковываю {src.name} в {_rel(dest)}")
        _unpack(src, dest / src.stem)
    else:
        folder = src.parent
        size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
        if size > 300 * 2**20:  # picked an exe lying in Desktop / Downloads — copy just its own files
            raise RuntimeError(f"в папке {folder} слишком много всего ({size // 2**20} МБ) — "
                               "положите AdjProg в отдельную папку или выберите архив")
        status(f"копирую {folder} в {_rel(dest)}")
        shutil.copytree(folder, dest / folder.name, dirs_exist_ok=True)
    exe, m = find_exe(model)
    if not exe:
        supported = sorted({m for key, rec in build_index().items() for m in rec["models"]
                            if dest in _abs(key).parents})
        raise UnsupportedModel(model, supported)
    status(f"AdjProg для {model} сохранён в программе: {_rel(exe)}")
    return exe, m


def download_for(model, status=log):
    """Download an AdjProg for this model from config['adjprog_sources'], scan with Defender, unpack, reindex."""
    import urllib.request
    urls = [u for k, v in CONFIG.get("adjprog_sources", {}).items() if norm_model(k) == norm_model(model)
            for u in (v if isinstance(v, list) else [v])]
    if not urls:
        raise NoAdjProg(f"нет Adjustment program для {model}")
    dest_root = STORE / norm_model(model)
    dest_root.mkdir(parents=True, exist_ok=True)
    for url in urls:
        name = url.split("?")[0].rstrip("/").split("/")[-1] or "download.bin"
        file = dest_root / name
        status(f"скачиваю {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=120) as r, open(file, "wb") as f:
            f.write(r.read())
        _defender_check(file)
        if file.suffix.lower() in (".zip", ".rar", ".7z"):
            _unpack(file, dest_root / file.stem)
    exe, m = find_exe(model)
    if not exe:
        raise NoAdjProg(f"скачанная программа не поддерживает {model}")
    return exe, m


# --------------------------------------------------------------------------- flows

RU = [  # AdjProg message boxes -> Russian
    (r"communication error!?\s*error code\s*:?\s*(\w+)", r"нет связи с принтером (код \1)"),
    (r"this process will consume ink amount\s*(\S+)\s*for each color\.?", r"будет израсходовано \1 чернил каждого цвета."),
    (r"it takes\s*(\d+)\s*min\w*\s*for this process\.?", r"Займёт около \1 мин."),
    (r"please turn (the printer )?off( the printer)?\.?", "выключите принтер."),
    (r"please select parts", "не выбраны счётчики для сброса."),
    (r"^[^.]*\b(finished|completed|ended)\b[^.]*\.?", "завершено успешно."),
    (r"\s*\[g\]", " г"),
]


def ru(text):
    t = re.sub(r"\s+", " ", text or "").strip()
    for pat, rep in RU:
        t = re.sub(pat, rep, t, flags=re.I)
    return t


class ProbablyRunning(Exception):
    """Communication error after AdjProg already started a cleaning / flush: the printer is busy doing it
    and just doesn't answer status queries."""

    def __init__(self, minutes):
        super().__init__(f"статус принтера не читается — операция, вероятно, идёт (около {minutes} мин.)")
        self.minutes = minutes


def _popups(app, ignore, seconds, status, stop_words=()):
    """Click OK/Yes on any message box for `seconds`; return their texts."""
    texts = []
    end = time.time() + seconds
    while time.time() < end:
        for w in app.windows():
            if not w.is_visible() or w.handle in ignore:
                continue
            kids = w.children()
            if len(kids) > 8 or any(c.class_name() in ("ListBox", "SysTabControl32", "Edit") for c in kids):
                continue  # not a message box: main window / work pages / info panels
            title = w.window_text().strip()
            txt = " ".join(c.window_text() for c in w.children() if c.class_name() == "Static").strip()
            btn = next((c for c in w.children() if c.class_name() == "Button"
                        and c.window_text().replace("&", "") in ("OK", "Yes", "Да", "ОК")), None)
            if btn:
                report = f"{title}: {txt}" if title.lower() == "error" and "error" not in txt.lower() else txt
                status(f"AdjProg: {ru(report or title)}")
                texts.append(report)
                btn.click()
                ignore.add(w.handle)
                end = max(end, time.time() + 3)
                if any(s in report.lower() for s in stop_words):
                    return texts
        time.sleep(0.08)
    return texts


def _pick_port(app, port, status):
    """Choose the exact port of the connected printer instead of 'Auto selection'
    (with stale duplicate queues Auto picks a dead port -> Communication error)."""
    combo = _find(app, "ComboBox", ID_PORT_COMBO)
    items = combo.item_texts()
    status(f"AdjProg: порты в списке: {items}")
    hit = [i for i, t in enumerate(items) if port and port.upper() in t.upper()]
    if hit:
        combo.select(hit[0])
        status(f"AdjProg: выбран порт {items[hit[0]]}")
    else:
        status(f"AdjProg: порта {port} нет в списке — оставляю {combo.window_text()}")


def _open_item(model, item, status, port=None):
    exe, prog_model = find_exe(model)
    if not exe:
        status(f"нет AdjProg для {model} — пробую скачать")
        exe, prog_model = download_for(model, status)
    elif STORE not in Path(exe).parents:
        try:  # found outside the program (Desktop) — keep a copy so it travels with PrinterAuto
            exe, prog_model = import_adjprog(exe, model, status)
        except Exception as e:
            status(f"не удалось сохранить AdjProg в программу: {e}")
    status(f"запускаю {exe} ({prog_model})")
    p, app = _start(exe)
    try:  # any failure before the work page must not leave AdjProg running (it would hold the printer)
        main = _main_window(app)
        _child(main, "Button", ID_SELECT).click()
        combo = _find(app, "ComboBox", ID_MODEL_COMBO)
        if combo.window_text() != prog_model:  # single-model builds have the combo disabled and preselected
            combo.select(prog_model)
        _pick_port(app, port, status)
        _ok_near(combo).click()
        time.sleep(0.25)
        _popups(app, set(), 0.5, status)
        _child(main, "Button", ID_PARTICULAR).click()
        lb = _find(app, "ListBox", ID_ITEMS_LIST)
        items = [t.strip() for t in lb.item_texts()]
        if item not in items:
            raise LookupError(f"в этой Adjustment program нет пункта «{item}»")
        lb.select(items.index(item))
        _ok_near(lb).click()
        time.sleep(0.3)  # the work page itself is waited for by _find() of each operation's controls
        note_use(model, prog_model)
        return p, app
    except BaseException:
        _kill(p, app)
        raise


def _raise_on_error(msgs, step):
    bad = [m for m in msgs if re.search(r"error|fail|ошибк|не удалось|please select", m, re.I)]
    if bad:
        raise RuntimeError(f"{step}: {ru(bad[0])}")


def _visible_controls(app, cls):
    """{control_id: wrapper} of all visible controls of class `cls` on the work pages — one pass over the
    windows instead of a fresh search (with its timeout) for every control id."""
    out = {}
    try:
        for w in app.windows():
            try:
                if not w.is_visible():
                    continue
                for c in w.descendants():
                    try:
                        if c.class_name() == cls and c.control_id() not in out and c.is_visible():
                            out[c.control_id()] = c
                    except Exception:
                        pass
            except Exception:
                pass
    except Exception:
        pass
    return out


def _tick_counters(app, status):
    """Tick all visible waste-counter checkboxes. Pressing Check clears them again (the page then asks
    'Please select parts' if Initialize is pressed), so tick right before Initialize as well."""
    ticked = []
    buttons = _visible_controls(app, "Button")
    for cid in ID_WASTE_CHECKS:
        try:
            cb = buttons.get(cid)
            if cb is None or not cb.is_enabled():
                continue
            if cb.get_check_state() != 1:
                cb.check()
                if cb.get_check_state() != 1:
                    cb.click()
            if cb.get_check_state() == 1:
                ticked.append(cid)
        except Exception:
            pass
    status(f"AdjProg: отмечены счётчики {ticked}")
    return ticked


def _counter_values(app):
    """[(points, percent or None), ...] currently shown in the waste-counter fields."""
    edits = _visible_controls(app, "Edit")
    res = []
    for i, cid in enumerate(ID_WASTE_VALUES):
        c = edits.get(cid)
        points = c.window_text().strip() if c is not None else ""
        pct = None
        if i < len(ID_WASTE_PCT):
            cp = edits.get(ID_WASTE_PCT[i])
            pct = (cp.window_text().strip() or None) if cp is not None else None
        if points:
            res.append((points, pct))
    return res


def _check_counters(app, status, timeout=8.0):
    """Tick all waste counters, press Check -> [(points, percent or None), ...] (main, platen, ...).
    Returns as soon as the fields have been refilled and settled (instead of waiting a fixed 15 s)."""
    _tick_counters(app, status)
    status("AdjProg: читаю счётчики памперса (Check)")
    _find(app, "Button", ID_CHECK).click()
    before = _counter_values(app)  # what the page showed before the read (e.g. the old value on re-check)
    msgs, last, stable_since, saw_empty, end = [], None, 0.0, False, time.time() + timeout
    while time.time() < end:
        msgs += _popups(app, set(), 0.12, status)
        _raise_on_error(msgs, "чтение счётчиков")
        now = _counter_values(app)
        if now != last:
            last, stable_since = now, time.time()
            if not now:
                saw_empty = True  # the program cleared the fields -> a fresh read is coming
        elif now:
            settled = time.time() - stable_since
            if settled >= 0.25 and (saw_empty or not before or now != before):
                return now
            if settled >= 1.0 and now == before:
                return now  # same numbers re-read, fields never cleared
        time.sleep(0.05)
    if last:
        return last
    raise TimeoutError("AdjProg: счётчики памперса не появились (Check не ответил)")


def read_pampers(model, status=log, port=None):
    p, app = _open_item(model, "Waste ink pad counter", status, port)
    try:
        return _check_counters(app, status)
    finally:
        time.sleep(0.2)
        _kill(p, app)


def read_info(model, status=log, port=None):
    """'Printer information check' -> [(name, value)]: ROM version, page / pass / cleaning counters, ..."""
    p, app = _open_item(model, "Printer information check", status, port)
    try:
        status("AdjProg: читаю информацию о принтере")
        _find(app, "Button", ID_INFO_CHECK).click()
        lv = _find(app, "SysListView32", ID_INFO_LIST)
        rows, end = [], time.time() + 20
        while time.time() < end:
            _raise_on_error(_popups(app, set(), 1, status), "информация о принтере")
            rows = [(lv.get_item(r, 0).text().strip(), lv.get_item(r, 1).text().strip())
                    for r in range(lv.item_count())]
            if rows and any(v for _, v in rows):
                break
        return rows
    finally:
        time.sleep(0.2)
        _kill(p, app)


def _counter_points(value):
    m = re.search(r"\d+", str(value or ""))
    return int(m.group()) if m else None


def reset_pampers(model, status=log, port=None):
    """Reset waste counters. -> (before, after): both [(points, percent), ...] read back from AdjProg;
    raises if AdjProg did not confirm the reset or the counters did not go down."""
    p, app = _open_item(model, "Waste ink pad counter", status, port)
    try:
        before = _check_counters(app, status)
        status(f"счётчики до сброса: {before}")
        # Check unticks the counters; Initialize resets only the ticked ones ("Please select parts" otherwise)
        _tick_counters(app, status)
        status("AdjProg: сброс (Initialize)")
        _find(app, "Button", ID_INITIALIZE).click()
        msgs = _popups(app, set(), 40, status, stop_words=("off", "выключ", "power"))
        _raise_on_error(msgs, "сброс")
        if not any(re.search(r"off|выключ|power", m, re.I) for m in msgs):
            raise RuntimeError("сброс: AdjProg не подтвердил сброс (не появилось сообщение «выключите принтер»)")
        time.sleep(0.2)
        after = _check_counters(app, status)
        status(f"счётчики после сброса: {after}")
        if not after or len(after) < len(before):
            raise RuntimeError("сброс: не удалось перечитать счётчики после сброса")
        for i, (b, a) in enumerate(zip(before, after)):
            bp, ap = _counter_points(b[0]), _counter_points(a[0])
            if bp and (ap is None or ap >= bp):
                raise RuntimeError(f"сброс: счётчик не изменился (было {b[0]}, стало {a[0]})")
        return before, after
    finally:
        time.sleep(0.3)
        _kill(p, app)


def ink_charge_cleaning(model, level, status=log, port=None):
    """level: index in CL1/CL2/CL3/Power ink flushing."""
    p, app = _open_item(model, "Ink charge", status, port)
    try:
        combo = _find(app, "ComboBox", ID_CLEAN_COMBO)
        texts = combo.item_texts()
        key = {1: r"CL\s*2", 2: r"CL\s*3", 3: r"flush"}.get(level)  # by name: the list differs between builds
        hit = next((i for i, t in enumerate(texts) if key and re.search(key, t, re.I)), None)
        level = hit if hit is not None else level
        combo.select(level)
        status(f"AdjProg: запускаю {texts[level]}")
        _find(app, "Button", ID_CLEAN_BTN).click()
        msgs = _popups(app, set(), 420, status, stop_words=("finish", "complete", "заверш", "communication error"))
        started = [m for m in msgs if re.search(r"takes|consume", m, re.I)]
        if started and any(re.search(r"communication error", m, re.I) for m in msgs):
            mins = re.search(r"takes\s*(\d+)", " ".join(started), re.I)
            raise ProbablyRunning(int(mins.group(1)) if mins else 2)
        _raise_on_error(msgs, combo.item_texts()[level])
        return f"AdjProg: {combo.item_texts()[level]} выполнена"
    finally:
        time.sleep(0.3)
        _kill(p, app)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "index":
        for k, v in build_index(force="--force" in sys.argv).items():
            print(v["models"], "<-", k)
