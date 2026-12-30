"""PrinterAuto — печать и обслуживание USB-принтеров."""
import ctypes
import json
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import ttk, scrolledtext

import drivers
import ewr
import usbio
import vendors

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
AUTHOR = "Разработчик: Владислав Артемьев"
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
LOG_FILE = HERE / "printer_auto.log"
PAD_NAMES = ("Памперс основной", "Памперс платена (поля)", "Памперс 3")
BANNER = {"ok": "#2e7d32", "busy": "#1565c0", "error": "#c62828", "warn": "#ef6c00"}  # status dot colours
OPEN = {}  # interface path -> open Session
_log_lock = threading.Lock()


def file_log(msg):
    try:
        with _log_lock, open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass  # a log that can't be written must not break printer work


def _number(s):
    try:
        return float((s or "").replace(",", ".").strip(" %"))
    except ValueError:
        return None


BG = "#fafafa"  # sv-ttk light background; frames/labels/windows get it too, else grey patches show


def apply_theme(root):
    """Windows 11 look (sv-ttk)."""
    try:
        import sv_ttk
        sv_ttk.set_theme("light")
    except Exception:
        return
    s = ttk.Style(root)
    s.configure("TFrame", background=BG)
    s.configure("TLabel", background=BG)
    root.configure(bg=BG)


def configure_taskbar():
    # Give pythonw launches their own Windows taskbar group before Tk creates any HWND.
    set_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
    set_id.argtypes = [ctypes.c_wchar_p]
    set_id.restype = ctypes.c_long
    result = set_id("VladislavArtemyev.PrinterAuto.Desktop")
    if result:
        file_log(f"AppUserModelID: {result:#x}")


def set_icon(win):
    try:
        icon = str(HERE / "printerauto.ico")
        if isinstance(win, tk.Tk):
            win.iconbitmap(default=icon)
        win.iconbitmap(icon)
    except tk.TclError as exc:
        file_log(f"Иконка окна: {exc}")


class Session(ttk.Frame):
    """Panel of one connected printer inside the main window."""

    def __init__(self, parent, printer: vendors.Printer):
        super().__init__(parent)
        self.p = printer
        OPEN[printer.path] = self
        self.bind("<Destroy>", self.on_destroy)
        self.cleanings = 0
        self.busy = False
        self.q = queue.Queue()

        ttk.Label(self, text=printer.title(), font=("Segoe UI", 16, "bold")).pack(anchor="w", padx=12, pady=(10, 0))
        self.facts = ttk.Label(self, text=f"Серийный номер: {printer.serial or '—'}")
        self.facts.pack(anchor="w", padx=12)
        line = ttk.Frame(self)
        line.pack(anchor="w", padx=12, pady=4)
        self.dot = ttk.Label(line, text="●", font=("Segoe UI", 11), foreground=BANNER["busy"])
        self.dot.pack(side="left")
        self.state_lbl = ttk.Label(line, text="", font=("Segoe UI", 11))
        self.state_lbl.pack(side="left", padx=(4, 0))
        self.idle_text = "Готов к работе"
        self.printing = False
        self._live = None
        self._polling = False
        ttk.Label(self, text=AUTHOR, foreground="#888").pack(side="bottom", anchor="e", padx=12, pady=(0, 6))

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        side = ttk.Frame(body, width=230)
        side.pack(side="left", fill="y", padx=(0, 10))
        self.log = scrolledtext.ScrolledText(body, height=16, font=("Consolas", 10), state="disabled", wrap="word")
        self.log.pack(side="left", fill="both", expand=True)
        self.details = []  # everything, incl. EWR step-by-step — shown only in the «Логи» window
        self.details_box = None

        # PrintHelp-style action column
        self.buttons = []

        def button(text, fn, *a):
            b = ttk.Button(side, text=text, command=lambda: self.run(fn, *a))
            b.pack(fill="x", pady=2)
            self.buttons.append(b)

        def section(text):
            ttk.Label(side, text=text, foreground="#666").pack(anchor="w", pady=(10, 0))

        if isinstance(printer, vendors.Laser):
            section("Лазерная печать · A4")
            button("Образец печати A4", self.do_laser)
        else:
            section("Тесты")
            button("Печать теста дюз", self.do_nozzle)
            button("Образец печати A4", self.do_inkjet)
            button("Протяжка листа", self.do_feed)
            section("Обслуживание")
            levels = printer.clean_levels[:printer.flush_level] if printer.flush_level else printer.clean_levels
            self.level = ttk.Combobox(side, values=levels, state="readonly")
            self.level.current(0)
            self.level.pack(fill="x", pady=2)
            b = ttk.Button(side, text="Прочистка", command=lambda: self.run(self.do_clean, self.level.current()))
            b.pack(fill="x", pady=2)
            self.buttons.append(b)
            if printer.flush_level is not None:
                button("Прокачка", self.do_clean, printer.flush_level)
            if printer.has_pampers:
                section("Памперс")
                button("Заполненность памперса", self.do_pampers)
                button("Сбросить памперс", self.do_reset)
        section("Принтер")
        button("Статус", self.do_status)
        if printer.has_pampers:
            button("Отчёт", self.do_report)
        ttk.Button(side, text="Логи", command=self.show_details).pack(side="bottom", fill="x", pady=2)

        self.after(100, self.pump)
        self.after(700, self.watch_state)
        self.run(self.start_flow)

    # ---- plumbing
    def on_destroy(self, e):
        if e.widget is not self:
            return
        OPEN.pop(self.p.path, None)

    def say(self, msg):
        """Main window: short, for the technician."""
        self.detail(msg)
        self.q.put(("log", time.strftime("%H:%M:%S  ") + msg))

    def block(self, lines):
        """Main window: a formatted block (report) without timestamps."""
        for line in lines:
            self.detail(line)
        self.q.put(("log", "\n".join(lines)))

    def detail(self, msg):
        """Only the «Логи» window + log file: EWR steps, ports, downloads."""
        file_log(f"[{self.p.title()} {self.p.serial}] {msg}")
        self.q.put(("detail", time.strftime("%H:%M:%S  ") + msg))

    def show_details(self):
        if self.details_box and self.details_box.winfo_exists():
            self.details_box.winfo_toplevel().lift()
            return
        win = tk.Toplevel(self)
        win.title(f"Логи — {self.p.title()}")
        set_icon(win)
        win.geometry("900x500")
        self.details_box = scrolledtext.ScrolledText(win, font=("Consolas", 9), wrap="word")
        self.details_box.pack(fill="both", expand=True)
        self.details_box.insert("end", "\n".join(self.details) + "\n")
        self.details_box.see("end")
        self.details_box.configure(state="disabled")

    def set_state(self, msg, kind="busy"):
        """kind: ok (green, idle), busy (blue), warn (orange), error (red)."""
        if kind in ("ok", "error", "warn"):
            self.idle_text, self.idle_kind = msg, kind
        self.q.put(("state", (msg, kind)))

    ST2_LIVE = {
        "готов": ("Готов к работе", "ok"),
        "прочистка": ("Идёт прочистка…", "busy"),
        "занят": ("Принтер занят", "busy"),
        "самопечать": ("Идёт самопечать…", "busy"),
        "ожидание": ("Принтер ожидает…", "busy"),
        "пауза": ("Пауза печати", "warn"),
        "ошибка": ("Ошибка принтера", "error"),
        "заводской режим (транспортировка)": ("Заводской режим", "busy"),
    }

    @classmethod
    def st2_label(cls, state):
        return cls.ST2_LIVE.get(state, (f"Принтер: {state}", "busy"))

    def watch_state(self):
        """Every 1.5 s: the Windows print queue + the printer's own live status (@BDC ST2 over D4, ~30 ms,
        the same direct channel PrintHelp uses). Makes «Идёт печать» / «Идёт прочистка» appear immediately.
        Paused while EWR works with the printer: our D4 query would cut into its session."""
        if not self.winfo_exists():
            return
        if not self.busy and not self._polling and self.p.port:
            if not ewr.busy():
                self._polling = True
                threading.Thread(target=self._poll_thread, daemon=True).start()
        self.after(1500, self.watch_state)

    def _poll_thread(self):
        try:
            self._check_state()
        finally:
            self._polling = False

    def _check_state(self):
        jobs = []
        try:
            import win32print
            for name, _ in drivers.queues_on(self.p.port):
                h = win32print.OpenPrinter(name)
                try:
                    jobs += win32print.EnumJobs(h, 0, 10, 1)
                finally:
                    win32print.ClosePrinter(h)
        except Exception as e:
            self.detail(f"очередь печати: {e}")
        if jobs:
            docs = tuple(j["pDocument"] for j in jobs)
            text = f"Идёт печать: {docs[0]}" + (f"  (+{len(docs) - 1} в очереди)" if len(docs) > 1 else "")
            self.q.put(("live", (("print",) + docs, text, "busy")))
            return
        st = None
        if self.p.brand == "Epson" and hasattr(self.p, "st2"):
            if ewr.busy():
                return  # EWR owns the printer right now — do not cut into its D4 session
            try:
                st = self.p.st2()
            except Exception as e:
                self.detail(f"статус принтера: {e}")
        if not st:
            self.q.put(("live", (None, None, None)))
            return
        err, state = st.get("error"), st.get("state", "")
        if err:
            self.q.put(("live", (("err", err), f"⚠ {err}", "error")))
        elif state:
            text, kind = self.st2_label(state)
            self.q.put(("live", (("st", state), text, kind)))
        else:
            self.q.put(("live", (None, None, None)))

    def pump(self):
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, msg = self.q.get_nowait()
                if kind == "level":
                    self.level.current(msg)
                elif kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", msg + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind == "detail":
                    self.details.append(msg)
                    box = self.details_box
                    if box and box.winfo_exists():
                        box.configure(state="normal")
                        box.insert("end", msg + "\n")
                        box.see("end")
                        box.configure(state="disabled")
                elif kind == "state":
                    text, k = msg
                    self.dot.configure(foreground=BANNER.get(k, BANNER["busy"]))
                    self.state_lbl.configure(text=text, foreground=BANNER["error"] if k == "error" else "")
                elif kind == "live":
                    sig, text, k = msg
                    if sig and sig != self._live and text is not None:
                        was, self._live = self._live, sig
                        self.printing = sig[0] == "print"
                        self.set_state(text, k)
                        if k != "ok" or was is not None:
                            self.say(f"Статус: {text}")
                elif kind == "facts":
                    self.facts.configure(text=msg)
                elif kind == "buttons":
                    for b in self.buttons:
                        b.state(["!disabled"] if msg else ["disabled"])
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(150, self.pump)

    def run(self, fn, *a):
        if self.busy:
            return
        self.busy = True
        self.q.put(("buttons", False))

        def wrap():
            try:
                fn(*a)
            except Exception as e:
                self.say(f"ОШИБКА: {str(e).strip()}")
                self.set_state(f"⚠ {str(e).strip()[:90]}", "error")
                self.detail(traceback.format_exc())
            finally:
                self.busy = False
                self.q.put(("buttons", True))
        threading.Thread(target=wrap, daemon=True).start()

    # ---- steps
    def start_flow(self):
        self.say(f"Подключён {self.p.title()}")
        self.detail(f"{self.p.brand}, VID/PID {self.p.info['vid']}/{self.p.info['pid']}, {self.p.path}")
        port = drivers.port_of(self.p.path)
        if isinstance(self.p, vendors.Laser):
            self.p.port = port
            self.facts_text = f"Порт: {port or 'USB'}    Язык: {self.p.info.get('CMD') or 'не указан'}"
            self.q.put(("facts", self.facts_text))
            self.say("Тест A4: плотность тонера, заливка, линии и текст.")
            self.say("Прямая печать USB · " + self.p.protocol if self.p.protocol else
                     "Для этой модели нужна готовая очередь Windows. Автоустановка отключена.")
            self.set_state("Выберите тестовую печать", "ok")
            return
        self.p.port = port
        self.set_state("Проверяю драйвер…")
        if port:
            need, q = drivers.needs_driver(port)
            if need:
                self.say("Нет драйвера производителя — ищу и ставлю…")
                self.detail(f"порт {port}, очереди: {q or 'нет'}")
                try:
                    self.say(drivers.install_driver(self.p.info.get("MFG", ""), self.p.model, port, self.detail))
                except Exception as e:
                    self.say(f"Драйвер не установлен: {e}")
            else:
                self.detail(f"порт {port}, очереди: {q}")
                self.q.put(("facts", f"Серийный номер: {self.p.serial or '—'}    Порт: {port}    Драйвер: {q[0][1]}"))
        self.set_state("Готов к работе", "ok")
        self.do_status(quiet=True)

    def _pads(self):
        return ewr.read_pads(self.p.path, log=self.detail)

    @staticmethod
    def _pad_text(pads):
        return ", ".join(f"{name.lower()} {pct + ' %' if pct else f'{points} точек'}"
                         for name, (points, pct) in zip(PAD_NAMES, pads))

    def do_pampers(self):
        self.set_state("Читаю памперс…")
        pads = self._pads()
        self.say("Памперс: " + self._pad_text(pads))
        pcts = [x for x in (_number(pct) for _, pct in pads) if x is not None]
        self.set_state(f"Памперс заполнен на {max(pcts):g} %" if pcts else "Памперс прочитан",
                       "warn" if pcts and max(pcts) >= 90 else "ok")

    EWR_COUNTER_NAMES = {
        "total_print_page_counter": "Напечатано страниц",
        "total_print_pass_counter": "Проходов головы",
        "total_print_page_counter_duplex": "Страниц с двух сторон",
        "total_scan_counter": "Отсканировано страниц",
        "total_scan_counter_adf": "Сканировано из автоподатчика",
        "manual_cleaning_counter": "Прочисток вручную",
        "timer_cleaning_counter": "Прочисток по таймеру",
        "power_cleaning_counter": "Прокачек",
        "ink_replacement_cleaning_counter": "Прочисток после замены чернил",
        "maintenance_box_replacement_counter": "Замен бокса обслуживания",
        "total_print_cd_r_counter": "Печать на CD/DVD",
        "maintenance_required_level_main": "Порог основного памперса",
        "maintenance_required_level_platen": "Порог памперса полей",
    }

    def _report_ewr(self, info, pads):
        w = 27
        serial = info.get("serial") or self.p.serial or "—"
        lines = ["", f"══ Отчёт: {self.p.title()}   SN {serial} ══"]
        for name, (points, pct) in zip(PAD_NAMES, pads):
            lines.append(f"  {name:<{w}} {pct + ' %' if pct else '—'}  ({points} точек)")
        if info.get("firmware"):
            lines.append(f"  {'Прошивка':<{w}} {info['firmware']}")
        for c in info.get("counters") or []:
            if c.get("value") is None:
                continue
            lines.append(f"  {self.EWR_COUNTER_NAMES.get(c.get('key'), c.get('key')):<{w}} {c['value']}")
        fatal = next((f for f in reversed(info.get("fatal_errors") or []) if (f.get("code") or 0)), None)
        if fatal:
            code = int(fatal["code"])
            lines.append(f"  Последняя фатальная ошибка: 0x{code:02X}")
        lines.append("")
        self.block(lines)
        self.set_state("Отчёт готов", "ok")

    def do_report(self):
        self.set_state("Готовлю отчёт…")
        info = ewr.info(self.p.path, log=self.detail)
        self._report_ewr(info, self._pads())

    def do_status(self, quiet=False):
        """Ask the printer what it is doing (button «Статус»; quietly once on connect)."""
        if ewr.busy():
            if not quiet:
                self.say("Статус: принтер сейчас занят (EWR) — спросите чуть позже")
            return
        if not quiet:
            self.set_state("Спрашиваю статус…")
        try:
            problems = self.p.status()
        except Exception as e:
            problems = []
            self.detail(f"статус: {e}")
        bad = [t for s, t in problems if s.lower() in ("error", "warning")]
        only_warn = bad and not any(s.lower() == "error" for s, _ in problems)
        state = next((t.split(":", 1)[1].strip() for s, t in problems if t.startswith("состояние:")), None)
        for s, t in problems:
            (self.say if bad or not quiet else self.detail)(f"Статус: {t}")
        if bad:
            self.set_state("⚠ Принтер сообщает: " + "; ".join(bad), "warn" if only_warn else "error")
        elif state:
            text, k = self.st2_label(state)
            if quiet and state == "готов":
                return
            self._live = ("st", state)  # the live poller will not announce the same state again
            self.set_state(text, k)
            if quiet:
                self.say(f"Статус: {text}")
        elif quiet:
            return
        else:
            sp = drivers.spooler_status(self.p.port) if self.p.port else None
            if sp:
                text, problem = sp
                self.say(f"Статус (по данным Windows): {text}")
                self.set_state(f"Принтер: {text}", "error" if problem else "ok" if text == "готов" else "busy")
            else:
                self.say("Статус: принтер не ответил (занят печатью / прочисткой или не поддерживает запрос)")
                self.set_state("Статус не читается — принтер, вероятно, занят", "warn")

    def do_inkjet(self):
        import inkjet_page
        self.set_state("Отправляю цветной тест…")
        name = inkjet_page.print_page(self.p)
        self.say(f"Цветная страница A4 отправлена в очередь {name}")
        self.set_state("Задание отправлено", "ok")

    def do_laser(self):
        self.set_state("Отправляю тестовый лист…")
        route = self.p.test_page()
        self.say(f"Тестовая страница A4 отправлена ({route})")
        self.set_state("Задание отправлено", "ok")

    def do_nozzle(self):
        self.set_state("Печатаю тест дюз…")
        self.p.nozzle_check()
        self.say("Тест дюз отправлен на печать")
        self.set_state("Тест дюз напечатан", "ok")

    def do_feed(self):
        q = drivers.queues_on(self.p.port) if self.p.port else []
        if not q:
            raise RuntimeError("нет очереди печати для этого принтера — протяжка идёт через драйвер")
        self.set_state("Протяжка листа…")
        self.p.feed_sheet(q[0][0])
        self.say(f"Протяжка листа отправлена ({q[0][0]})")
        self.set_state("Лист протянут", "ok")

    def _clean_done(self, level, name):
        self.cleanings += 1
        if level != self.p.flush_level:  # suggest the next stronger cleaning for the next round
            self.q.put(("level", min(level + 1, (self.p.flush_level or len(self.p.clean_levels)) - 1)))
        self.say(f"{name}: готово")
        self.set_state(f"{name}: готово — напечатайте тест дюз", "ok")

    def do_clean(self, level):
        name = self.p.clean_levels[level]
        self.say(f"Запускаю: {name}")
        self.set_state(f"{name}…")
        if self.p.brand == "Epson":
            try:
                info = ewr.clean(self.p.path, level, log=self.detail)
                self.detail(f"EWR: {name}: {info.get('phase')}, {info.get('seconds')} с, "
                            f"памперс до {info.get('pads_before')} после {info.get('pads_after')}")
                self._clean_done(level, name)
                return
            except ewr.StillRunning as e:
                self.detail(str(e))
                self.cleanings += 1
                self.say(f"{name}: команда отправлена, принтер ещё работает")
                self.set_state(f"Идёт: {name.lower()}…", "busy")
                return
        self.p.clean(level, self.detail)
        self.set_state(f"Идёт: {name.lower()}…")
        time.sleep(CONFIG.get("cleaning_wait_seconds", {}).get(self.p.brand, 90))
        self._clean_done(level, name)

    def do_reset(self):
        self.set_state("Сбрасываю памперс…")
        before, after, info = ewr.reset_pampers(self.p.path, log=self.detail)
        writes = info.get("writes") or {}
        check = info.get("verification") or {}
        if (not writes.get("total") or writes.get("verified") != writes["total"]
                or check.get("mismatches") or check.get("unread")):
            raise RuntimeError("EWR не подтвердил все записи. Проверьте счётчики перед повторным сбросом.")
        self.say("Сброс через EWR подтверждён контрольным чтением.")
        if before:
            self.say("Было: " + self._pad_text(before))
        if after:
            self.say("Стало: " + self._pad_text(after))
        self.set_state("Памперс сброшен — выключите и включите принтер", "ok")


class App:
    """One main window: printer picker + «Обновить список принтеров» on top, the selected printer's panel below."""

    def __init__(self):
        configure_taskbar()
        self.root = tk.Tk()
        apply_theme(self.root)
        self.root.title("PrinterAuto")
        set_icon(self.root)
        self.root.geometry("980x640")

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=12, pady=(10, 0))
        ttk.Label(bar, text="Принтер:").pack(side="left")
        self.pick = ttk.Combobox(bar, state="readonly", width=45)
        self.pick.pack(side="left", padx=6)
        self.pick.bind("<<ComboboxSelected>>",
                       lambda e: self.pick.current() >= 0 and self.show(self.order[self.pick.current()]))
        ttk.Button(bar, text="Обновить список принтеров", command=self.refresh).pack(side="left", padx=6)
        self.status = ttk.Label(bar, text="", foreground="#888")
        self.status.pack(side="left", padx=6)

        self.content = ttk.Frame(self.root)
        self.content.pack(fill="both", expand=True)
        self.empty = ttk.Label(self.content, font=("Segoe UI", 12), foreground="#666", justify="center",
                               text="Принтер не найден.\n\nПодключите принтер по USB и включите его —\n"
                                    "он появится сам, или нажмите «Обновить список принтеров».")
        self.empty.pack(expand=True)
        self.order = []  # interface paths in the picker
        self.current = None

        self.scan_failed = False
        self.seen = {}
        self.refresh_requested = threading.Event()
        self.new = queue.Queue()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.ewr_updates, daemon=True).start()
        self.root.after(300, self.check_new)

    def ewr_updates(self):
        """In the background: once a day pick up a fresh EWR printer database (database.json) from the EWR
        repository — the same file EWR's own updater downloads. Errors never touch the working copy."""
        delay = 5
        while True:
            time.sleep(delay)
            delay = 6 * 3600  # re-check a long-running window now and then
            if not CONFIG.get("ewr_auto_update", True):
                continue
            if not ewr.available():
                continue
            try:
                hours = max(1.0, float(CONFIG.get("ewr_update_hours", 24)))
                state, text = ewr.update_database(min_interval=hours * 3600)
            except Exception as e:
                file_log(f"EWR: ошибка проверки обновления базы: {e}")
                continue
            if state == "updated":
                file_log("EWR: " + text)
                self.new.put(("status", text))
            elif state == "failed":
                file_log("EWR: " + text)

    # ---- picker / panels
    def show(self, path):
        if self.current in OPEN:
            OPEN[self.current].pack_forget()
        self.empty.pack_forget()
        self.current = path
        OPEN[path].pack(fill="both", expand=True)
        self.pick.current(self.order.index(path))

    def _sync_picker(self):
        self.pick["values"] = [OPEN[p].p.title() + (f"  SN {OPEN[p].p.serial}" if OPEN[p].p.serial else "")
                               for p in self.order]
        if not self.order:
            self.pick.set("")
            if self.current in OPEN:
                OPEN[self.current].pack_forget()
            self.current = None
            self.empty.pack(expand=True)

    def add(self, info):
        path = info["path"]
        if path in self.order:
            return
        model = f"{info.get('MFG', '')} {info.get('MDL', '')}"
        if any(x.lower() in model.lower() for x in CONFIG.get("ignore_models", [])):
            return
        if path not in OPEN:  # replugged while its panel was still busy -> reuse it
            p = vendors.make(info)
            if not p:
                self.status.configure(text=f"неизвестная марка: {model}")
                return
            Session(self.content, p)
        self.order.append(path)
        self._sync_picker()
        self.show(path)

    def gone(self, path):
        if path not in self.order:
            return
        self.order.remove(path)
        s = OPEN.get(path)
        if s and not s.busy:
            s.destroy()
        elif s:
            s.pack_forget()
        if self.current == path:
            self.current = None
            if self.order:
                self._sync_picker()
                self.show(self.order[-1])
                return
        self._sync_picker()

    def refresh(self):
        self.status.configure(text="ищу…")
        self.refresh_requested.set()

    def watch(self):
        cleanup_at = time.monotonic() + 20
        while True:
            manual = self.refresh_requested.is_set()
            if manual:
                self.refresh_requested.clear()
            try:
                if ewr.busy():
                    if manual:
                        self.new.put(("status", "обновление после завершения EWR"))
                        self.refresh_requested.set()
                    time.sleep(3)
                    continue
                if self.scan(manual):
                    cleanup_at = time.monotonic() + 15
                if cleanup_at and time.monotonic() >= cleanup_at:
                    cleanup_at = 0
                    self.cleanup()
            except Exception as e:
                self.scan_failed = True
                file_log(f"watch error: {e}")
                self.new.put(("status", "ошибка опроса USB, повторяю…"))
            self.refresh_requested.wait(3)

    def scan(self, manual=False):
        now = {p["path"]: p for p in usbio.list_printers(self.seen)}
        for path, info in now.items():
            if manual or path not in self.seen:
                self.new.put(("add", info))
        gone = self.seen.keys() - now.keys()
        for path in gone:
            self.new.put(("gone", path))
        changed = self.seen.keys() != now.keys()
        self.seen = now
        if manual or changed or self.scan_failed:
            self.new.put(("count", len(now)))
        self.scan_failed = False
        return bool(gone)

    def cleanup(self):
        try:
            removed = drivers.cleanup_stale_queues(CONFIG.get("cleanup_queues_brands", []))
        except Exception as e:
            file_log(f"cleanup error: {e}")
            return
        for line in removed:
            file_log("уборка: " + line)

    def check_new(self):
        while not self.new.empty():
            kind, arg = self.new.get()
            if kind == "add":
                self.add(arg)
            elif kind == "gone":
                self.gone(arg)
            elif kind == "status":
                self.status.configure(text=arg)
            elif kind == "count":
                self.status.configure(text="" if arg else "ничего не найдено")
        self.root.after(500, self.check_new)


def selftest():
    """--selftest: check that everything the program needs loads on this PC; result in selftest.log."""
    lines = [f"PrinterAuto selftest {time.strftime('%Y-%m-%d %H:%M:%S')}  folder: {HERE}"]
    for name in ("ewr", "errors", "sv_ttk", "win32ui", "inkjet_page", "laser_page"):
        try:
            __import__(name)
            lines.append(f"ok    import {name}")
        except Exception as e:
            lines.append(f"FAIL  import {name}: {e}")
    try:
        if ewr.available():
            db = ewr.database_path() or ewr.DATABASE
            meta = ewr.local_database_info(db) or {}
            lines.append(f"ok    EWR: {ewr.EXE} + database.json ({db}, {db.stat().st_size // 1024} КБ, "
                         f"моделей {meta.get('models', '?')}, схема {meta.get('schema', '?')})")
        else:
            lines.append(f"FAIL  EWR: нет ewr\\ewr.exe или database.json в {ewr.EWR_DIR}")
    except Exception as e:
        lines.append(f"FAIL  EWR: {e}")
    try:
        lines.append(f"ok    USB-принтеры: {[p.get('MDL') for p in usbio.list_printers()]}")
    except Exception as e:
        lines.append(f"FAIL  USB: {e}")
    (HERE / "selftest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return int(any(line.startswith("FAIL") for line in lines))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    mutex = k32.CreateMutexW(None, False, "Global\\PrinterAutoSingleton")
    if ctypes.get_last_error() == 183:  # already running (e.g. desktop shortcut) -> bring it up
        h = ctypes.windll.user32.FindWindowW(None, "PrinterAuto")
        if h:
            ctypes.windll.user32.ShowWindow(h, 9)  # SW_RESTORE
            ctypes.windll.user32.SetForegroundWindow(h)
        sys.exit(0)
    App().root.mainloop()
