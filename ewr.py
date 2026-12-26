"""EWR (Epson Waste Reset): direct Epson service over USB without AdjProg windows.

Wrapper around ewr.exe 1.6.2 (Apache 2.0, https://github.com/RxNaison/Epson-Waste-Reset) from the ewr/ folder
next to the program. It reads waste-pad counters, resets them (EWR makes a backup, writes and verifies by
reading back) and runs head cleanings / power cleaning. Talks through --json (contract v1): decisions are
made only by result.error_code, messages are never parsed for logic.

While EWR runs it owns the printer's D4 channel, so usbio.d4_exclusive() is held for the whole subprocess:
the live status poller cannot cut into a session (and EWR cannot break a live query).

EWR is always started with --no-update: its own network check would delay every printer operation. Instead
update_database() refreshes database.json from the same source (main branch of the EWR repository) in the
background: validated, swapped atomically, previous copy kept as database.json.bak.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import usbio

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
EWR_DIR = HERE / "ewr"
EXE = EWR_DIR / "ewr.exe"
DATABASE = EWR_DIR / "database.json"

DB_URL = "https://raw.githubusercontent.com/RxNaison/Epson-Waste-Reset/main/database.json"
MAX_SCHEMA = 4  # newest database schema ewr.exe 1.6.2 understands (updater.h: kMaxSupportedDatabaseSchema)
MAX_DB_BYTES = 25 * 1024 * 1024

_RUN_LOCK = threading.Lock()  # one EWR subprocess at a time (it takes a printer-wide run lock anyway)
_UPDATE_LOCK = threading.Lock()  # one database update attempt at a time
_ACTIVE = 0
_ACTIVE_LOCK = threading.Lock()
_IFACE = {"key": None, "map": {}}  # EWR --list index per USB path, filled only when several Epsons are present


def available():
    return EXE.is_file() and DATABASE.is_file()


def busy():
    """True while this program runs EWR (the D4 channel is then owned by EWR)."""
    with _ACTIVE_LOCK:
        return _ACTIVE > 0


class EwrError(RuntimeError):
    """EWR stopped or failed; str(e) is a Russian message ready for the technician."""

    def __init__(self, message, code=None, result=None, events=None):
        super().__init__(message)
        self.code = code
        self.result = result or {}
        self.events = list(events or [])
        self.data = self.result.get("data") or {}


class NotSupported(EwrError):
    """EWR does not know this model or cannot do this here — the caller may fall back to AdjProg."""


class Blocked(EwrError):
    """EWR stopped before writing anything (printer busy/error, safety gate)."""


class StillRunning(EwrError):
    """EWR stopped waiting, but the printer continues the maintenance on its own."""


UNSUPPORTED = {"not_supported", "model_required", "model_unknown", "model_ambiguous", "model_mismatch",
               "database", "bad_usage"}

FALLBACK_CODES = {"device_not_found", "interface_not_found"}


def can_fallback(err):
    """True when the case is one AdjProg may still handle: model outside EWR's database, EWR files missing,
    or EWR could not find the printer. Never for a gate, a busy printer or a failed write."""
    if isinstance(err, NotSupported):
        return True
    return getattr(err, "code", None) in FALLBACK_CODES


BLOCKER_RU = {
    "PRINTER BUSY": "принтер занят (идёт прочистка или печать)",
    "PAPER JAM": "замятие бумаги",
    "COVER OPEN": "открыта крышка",
    "INK OUT": "кончились чернила",
    "NO INK CARTRIDGE": "не установлены чернила / картридж",
    "MAINTENANCE BOX FULL": "переполнен бокс обслуживания",
    "NO MAINTENANCE BOX": "не установлен бокс обслуживания",
    "WRONG CARTRIDGE": "неподходящий картридж",
    "MULTIPLE FEED": "подача двух листов",
    "SERVICE REQUEST": "требуется обслуживание (сброс памперса)",
    "CARTRIDGE OVERFLOW": "переполнение счётчика отработки (нужен сброс памперса)",
}

ERROR_RU = {
    "read_failed": "принтер не ответил на запрос",
    "device_not_found": "принтер не найден по USB",
    "interface_not_found": "USB-интерфейс принтера не найден",
    "another_run": "EWR уже работает с принтером (другая операция)",
    "write_failed": "ошибка записи в память принтера",
    "write_unverified": "запись не подтвердилась контрольным чтением",
    "timed_out": "принтер не освободился за отведённое время",
    "send_failed": "принтер не принял команду",
    "not_started": "прочистка не началась",
    "printer_error": "принтер сообщил ошибку во время работы",
    "incomplete_dump": "прочитаны не все байты памяти",
    "io_error": "ошибка записи файла",
    "failed": "ошибка EWR",
}

CLEAN_ARGS = {0: ["--head-clean", "normal"], 1: ["--head-clean", "medium"], 2: ["--head-clean", "strong"],
              3: ["--power-clean"]}
CLEAN_LABEL = {0: "прочистка normal", 1: "прочистка medium", 2: "прочистка strong", 3: "прокачка (power-clean)"}


def _blocked_message(raw):
    m = re.search(r"(?:go(?:es)? past|write past):\s*([^.]+)\.", raw or "")
    if m:  # e.g. "EWR will not go past: PRINTER BUSY. Pass --force-yes to overrule it."
        name = m.group(1).strip()
        return "EWR остановился до записи (ничего не изменено): " + BLOCKER_RU.get(name, name)
    if "confirmation" in (raw or "").lower():
        return "EWR не получил подтверждение (ничего не изменено)"
    return "EWR остановился до записи (ничего не изменено)"


def _check(result, events):
    """Result line -> data dict, or a typed exception with a Russian message."""
    if result.get("ok"):
        return result.get("data") or {}
    code = result.get("error_code") or "failed"
    raw = (result.get("error") or "").strip()
    if code in UNSUPPORTED:
        why = {
            "not_supported": "EWR не поддерживает это для данной модели",
            "model_required": "EWR не определил модель принтера",
            "model_unknown": "модели нет в базе EWR",
            "model_ambiguous": "EWR не смог однозначно определить модель",
            "model_mismatch": "модель принтера не совпала с выбранной",
            "database": "база EWR (database.json) не читается",
            "bad_usage": "EWR не понял команду",
        }[code]
        raise NotSupported(why, code, result, events)
    if code == "blocked":
        raise Blocked(_blocked_message(raw), code, result, events)
    text = ERROR_RU.get(code, "ошибка EWR")
    ver = ((result.get("data") or {}).get("verification")) or {}
    if code == "write_unverified" and ver:
        text += f" (расхождений: {ver.get('mismatches', '?')}, не прочитано: {ver.get('unread', '?')})"
    raise EwrError(text, code, result, events)


def _trim_trace():
    """EWR appends its hardware trace to ewr_trace.log — do not let it grow without limit."""
    try:
        trace = EWR_DIR / "ewr_trace.log"
        if trace.exists() and trace.stat().st_size > 2 * 1024 * 1024:
            trace.write_bytes(b"")
    except OSError:
        pass


def _run(args, timeout, log=None):
    """Run ewr.exe with --json --no-update -> (result line, events). Raises EwrError('timed_out') on timeout."""
    if not available():
        raise NotSupported("EWR не установлен (нет ewr\\ewr.exe или database.json)", "not_supported")
    cmd = [str(EXE), *args, "--json", "--no-update", "--json-version", "1"]
    global _ACTIVE
    with _RUN_LOCK, usbio.d4_exclusive():
        _trim_trace()
        with _ACTIVE_LOCK:
            _ACTIVE += 1
        try:
            p = subprocess.Popen(cmd, cwd=str(EWR_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            timed_out = False
            try:
                out, err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                p.kill()
                out, err = p.communicate()
            except Exception:
                p.kill()
                p.communicate()
                raise
            rc = p.returncode
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE -= 1
    events, result = [], None
    text = (out or b"").decode("utf-8", "replace").lstrip("\ufeff")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") == "event":
            events.append(obj)
        elif obj.get("type") == "result":
            result = obj
    if timed_out:
        raise EwrError(f"EWR не ответил за {timeout:g} с (принтер занят?)", "timed_out", result, events)
    if result is None:
        detail = (err or b"").decode("utf-8", "replace").strip().splitlines()
        tail = f" ({detail[-1][:160]})" if detail else ""
        raise EwrError(f"EWR завершился без результата, код {rc}{tail}", "failed", None, events)
    return result, events


def _iface_key(path):
    """USB interface path without the trailing #{guid} and in lower case, for comparing usbio and EWR paths."""
    p = (path or "").strip().lower()
    i = p.find("#{")
    return p[:i] if i > 0 else p


def _iface_args(path):
    """['--interface', 'N'] when several Epson printers are connected: EWR's --list index of our USB path.
    With a single Epson no --list is needed — EWR finds it itself (and --list also scans the network)."""
    try:
        epsons = [p for p in usbio.list_printers() if (p.get("vid") or "").upper() == "04B8"]
    except Exception:
        epsons = []
    if len(epsons) <= 1:
        return []
    key = tuple(sorted(_iface_key(p["path"]) for p in epsons))
    if _IFACE["key"] != key:
        try:
            result, events = _run(["--list"], 20.0)
            data = _check(result, events)
            ifaces = data.get("interfaces") or []
        except Exception:
            return []
        _IFACE["key"] = key
        _IFACE["map"] = {_iface_key(i.get("path")): i.get("index") for i in ifaces if i.get("index")}
    idx = _IFACE["map"].get(_iface_key(path))
    return ["--interface", str(idx)] if idx else []


def _read_retry(fn, log=None):
    """A read-only query that met a silent printer is tried once more after a second: a printer just switched
    on (or waking up) often misses the very first status query, the next one goes through."""
    try:
        return fn()
    except EwrError as e:
        if e.code != "read_failed":
            raise
        if log:
            log("EWR: принтер не ответил с первого раза — повторяю запрос")
        time.sleep(1.0)
        return fn()


def status(path, timeout=25.0, log=None):
    """Read-only status + counters -> EWR 'status' data."""
    args = ["--status", *_iface_args(path)]
    return _read_retry(lambda: _check(*_run(args, timeout, log)), log)


def dry_run(path, timeout=25.0, log=None):
    """Read-only preview of what a waste-pad reset would write -> EWR 'dry-run' data."""
    args = ["--dry-run", *_iface_args(path)]
    return _read_retry(lambda: _check(*_run(args, timeout, log)), log)


def info(path, timeout=25.0, log=None):
    """Read-only: firmware, serial, the printer's own counters and fatal error slots -> EWR 'info' data."""
    args = ["--info", *_iface_args(path)]
    return _read_retry(lambda: _check(*_run(args, timeout, log)), log)


def _pads_list(data):
    """EWR pads -> [(points, percent or None), ...] in PrinterAuto's pad order: main, platen, the rest."""
    pads = list(data.get("pads") or [])
    order = {"main": 0, "platen": 1}
    pads.sort(key=lambda p: order.get(p.get("kind"), 2))
    out = []
    for p in pads:
        used, pct = p.get("used"), p.get("percent")
        out.append((str(used) if used is not None else "", None if pct is None else str(pct)))
    return out


def read_pads(path, timeout=25.0, log=None):
    """Waste-pad fill -> [(points, percent or None), ...], like adjprog.read_pampers()."""
    data = status(path, timeout, log)
    pads = _pads_list(data)
    total = data.get("pads_total")
    if not pads:
        if total == 0:
            raise NotSupported("EWR не читает счётчики памперса этой модели (только сбрасывает)", "not_supported")
        raise EwrError("EWR прочитал принтер, но счётчики памперса не вернулись", "read_failed")
    if log and isinstance(total, int) and len(pads) < total:
        log(f"EWR: прочитано счётчиков памперса {len(pads)} из {total}")
    return pads


def reset_pampers(path, log=None, timeout=150.0):
    """Reset waste ink pad counters. -> (before, after, info).
    EWR makes a backup, writes and reads back to verify; raises NotSupported if the model is not in its
    database, Blocked if a safety gate stopped it (nothing written), EwrError on any other failure."""
    log = log or (lambda m: None)
    iface = _iface_args(path)
    before = []
    try:
        before = read_pads(path, timeout=25.0, log=log)
    except EwrError as e:  # unreadable counters do not stop the reset itself — the preflight decides
        log(f"EWR: до сброса памперс не прочитался: {e} ({e.code})")
    result, events = _run(["--yes", *iface], timeout, log)
    data = _check(result, events)
    writes = data.get("writes") or {}
    ver = data.get("verification") or {}
    backup = data.get("backup") or {}
    info = {
        "model": data.get("model"),
        "target": data.get("target"),
        "phase": data.get("phase"),
        "writes": writes,
        "verification": ver,
        "backup": backup.get("file"),
        "overrides": data.get("overrides") or [],
    }
    for ev in events:
        if ev.get("code") == "session.backup_saved":
            f = ev.get("fields") or {}
            log(f"EWR: резервная копия счётчиков: {f.get('file') or backup.get('file')} "
                f"(байтов счётчиков: {f.get('bytes', '?')})")
    log(f"EWR: сброс {info['model']}: фаза {info['phase']}, записано {writes.get('verified')}/{writes.get('total')}, "
        f"контрольное чтение — расхождений {ver.get('mismatches', 0)}, не прочитано {ver.get('unread', 0)}")
    if data.get("target") not in (None, "waste"):
        log(f"EWR: внимание — цель сброса {data.get('target')}")
    after = []
    try:
        after = read_pads(path, timeout=25.0, log=log)
    except Exception as e:
        log(f"EWR: сброс выполнен, но сразу перечитать заполненность не удалось: {e}")
    return before, after, info


def clean(path, level, log=None, timeout=900.0):
    """Head cleaning (levels 0..2 = CL1..CL3) or power cleaning (level 3) through EWR; waits until the
    printer is idle again. -> EWR result data."""
    log = log or (lambda m: None)
    args = CLEAN_ARGS.get(level)
    if args is None:
        raise NotSupported("EWR не умеет такой уровень прочистки", "not_supported")
    iface = _iface_args(path)
    try:
        result, events = _run([*args, "--yes", *iface], timeout, log)
        data = _check(result, events)
    except EwrError as e:
        if e.code == "timed_out":
            raise StillRunning(f"EWR перестал ждать ({CLEAN_LABEL[level]}) — принтер, вероятно, ещё работает",
                               "timed_out", e.result, e.events)
        raise
    route = data.get("route")
    log(f"EWR: {CLEAN_LABEL[level]} — {data.get('seconds')} с, фаза {data.get('phase')}, маршрут {route}"
        + (f", запасной {data.get('fallback_from')}" if data.get("fallback_from") else ""))
    return data


# ------------------------------------------------------------------ database.json updates

def _writable_dir(path):
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".pa_write_test_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def database_path():
    """database.json that the bundled ewr.exe reads and updates (EWR's ChooseDataLocation: beside ewr.exe
    when that folder is writable, else %LOCALAPPDATA%\\EWR). None when neither is writable."""
    if _writable_dir(EWR_DIR):
        return DATABASE
    base = os.environ.get("LOCALAPPDATA")
    if base:
        user = Path(base) / "EWR"
        if _writable_dir(user):
            return user / "database.json"
    return None


def _database_info(data):
    """Validate database.json bytes the way ewr.exe 1.6.2 does -> {'models': n, 'schema': s} or None."""
    try:
        root = json.loads(data.decode("utf-8-sig"))
    except Exception:
        return None
    if not isinstance(root, dict):
        return None
    schema = root.get("schema_version")
    if schema is not None and (isinstance(schema, bool) or not isinstance(schema, int) or schema > MAX_SCHEMA):
        return None
    models = root.get("models", root)
    if not isinstance(models, dict) or not models:
        return None
    if not any(isinstance(v, dict) and "wkey" in v for v in models.values()):
        return None
    named = sum(1 for v in models.values() if isinstance(v, dict))
    return {"models": named, "schema": schema}


def local_database_info(path=None):
    """{'models', 'schema'} of the database EWR uses on this PC, or None."""
    p = Path(path) if path else (database_path() or DATABASE)
    try:
        return _database_info(p.read_bytes())
    except Exception:
        return None


def _save_json(path, obj):
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def update_database(url=DB_URL, target=None, min_interval=86400.0, timeout=25.0):
    """Refresh database.json from the EWR repository (the source EWR's own updater takes).
    -> (state, message); state is 'updated', 'up-to-date', 'skipped' or 'failed'. Never raises; the working
    database is replaced only by a validated copy, atomically and while no EWR run is in progress. The
    previous copy is kept as database.json.bak, the check time/ETag in database.update.json."""
    if not EXE.is_file() or not DATABASE.is_file():
        return "skipped", "EWR не установлен"
    if not _UPDATE_LOCK.acquire(blocking=False):
        return "skipped", "проверка обновления уже идёт"
    try:
        db = Path(target) if target else database_path()
        if db is None:
            return "skipped", "нет прав на запись в папку EWR"
        state_file = db.with_name("database.update.json")
        state = {}
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except Exception:
            state = {}
        now = time.time()
        same = state.get("url") == url and db.is_file()
        try:
            age = now - float(state.get("checked") or 0)
        except (TypeError, ValueError):
            age = min_interval
        if same and min_interval and 0 <= age < min_interval:
            return "up-to-date", "база EWR уже проверена"
        headers = {"User-Agent": "PrinterAuto (EWR database updater)"}
        if same and state.get("etag"):
            headers["If-None-Match"] = str(state["etag"])
        etag = None
        retry = min(7200.0, max(0.0, min_interval) * 0.25)  # a failed attempt is retried in 2 hours, not a day
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                etag = r.headers.get("ETag")
                data = r.read(MAX_DB_BYTES + 1)
        except urllib.error.HTTPError as e:
            if e.code == 304:
                _save_json(state_file, {**state, "url": url, "checked": now})
                return "up-to-date", "база EWR последняя"
            _save_json(state_file, {**state, "url": url, "checked": now - min_interval + retry})
            return "failed", f"сервер EWR ответил {e.code}"
        except Exception as e:
            _save_json(state_file, {**state, "url": url, "checked": now - min_interval + retry})
            return "failed", f"нет связи с GitHub ({type(e).__name__}: {e})"
        if len(data) > MAX_DB_BYTES:
            return "failed", "файл базы EWR слишком большой"
        info = _database_info(data)
        if info is None:
            return "failed", "скачанная база не подходит (повреждена или новее ewr.exe 1.6.2)"
        with _RUN_LOCK:  # never swap the database under a running ewr.exe
            try:
                old_bytes = db.read_bytes()
            except OSError:
                old_bytes = None
            if old_bytes == data:
                _save_json(state_file, {"url": url, "checked": now, "etag": etag, "size": len(data), **info})
                return "up-to-date", f"база EWR последняя ({info['models']} моделей)"
            old = _database_info(old_bytes) if old_bytes is not None else None
            try:
                db.parent.mkdir(parents=True, exist_ok=True)
                tmp = db.with_name(db.name + ".staged")  # EWR's own staging suffix: cleans it up if left over
                tmp.write_bytes(data)
                if old_bytes is not None:
                    try:
                        shutil.copyfile(db, db.with_name(db.name + ".bak"))
                    except OSError:
                        pass
                os.replace(tmp, db)
            except OSError as e:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return "failed", f"не удалось записать database.json: {e}"
            _save_json(state_file, {"url": url, "checked": now, "etag": etag, "size": len(data), **info})
        was = f", было {old['models']}" if old and old.get("models") else ""
        return "updated", f"база EWR обновлена: {info['models']} моделей{was}"
    finally:
        _UPDATE_LOCK.release()
