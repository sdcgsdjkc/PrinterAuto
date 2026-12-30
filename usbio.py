"""Low-level USB access to printers on Windows (no drivers from vendors required).

- enumerate connected USB printers (GUID_DEVINTERFACE_USBPRINT)
- read IEEE-1284 device ID (MFG/MDL/SN/status)
- write raw bytes straight to the printer (bypassing the spooler)
- HP LEDM over WinUSB (HTTP over the vendor-specific USB interface)
"""
import ctypes
import ctypes.wintypes as wt
import re
import threading
import time
import uuid
import winreg

GUID_USBPRINT = "{28d78fad-5a12-11d1-ae5b-0000f803a8c2}"

setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
winusb = ctypes.WinDLL("winusb", use_last_error=True)

INVALID_HANDLE = ctypes.c_void_p(-1).value
GENERIC_RW = 0xC0000000
FILE_SHARE_RW = 3
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000
IOCTL_USBPRINT_GET_1284_ID = 0x220034


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_str(cls, s):
        u = uuid.UUID(s)
        g = cls()
        g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
        g.Data4[:] = list(u.bytes[8:])
        return g


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", GUID), ("Flags", wt.DWORD), ("Reserved", ctypes.c_size_t)]


setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID), wt.DWORD,
                                                 ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                      ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                     ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]


def interface_paths(guid_str):
    """Device paths of all PRESENT interfaces of the given class."""
    guid = GUID.from_str(guid_str)
    h = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x02 | 0x10)  # PRESENT | DEVICEINTERFACE
    if not h or h == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    paths = []
    try:
        i = 0
        while True:
            data = SP_DEVICE_INTERFACE_DATA()
            data.cbSize = ctypes.sizeof(data)
            if not setupapi.SetupDiEnumDeviceInterfaces(h, None, ctypes.byref(guid), i, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error != 259:  # ERROR_NO_MORE_ITEMS
                    raise ctypes.WinError(error)
                break
            i += 1
            need = wt.DWORD()
            setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(data), None, 0, ctypes.byref(need), None)
            if not need.value:
                raise ctypes.WinError(ctypes.get_last_error())
            buf = ctypes.create_string_buffer(need.value)
            ctypes.c_uint32.from_buffer(buf).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(data), buf, need, None, None):
                paths.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
            else:
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(h)
    return paths


def _open(path, flags=0):
    h = kernel32.CreateFileW(path, GENERIC_RW, FILE_SHARE_RW, None, OPEN_EXISTING, flags, None)
    if not h or h == INVALID_HANDLE:
        raise OSError(ctypes.get_last_error(), f"cannot open {path}")
    return h


def parse_1284(s):
    out = {}
    for part in s.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().upper()] = v.strip()
    out["MFG"] = out.get("MFG") or out.get("MANUFACTURER", "")
    out["MDL"] = out.get("MDL") or out.get("MODEL", "")
    return out


def get_1284(path):
    h = _open(path)
    try:
        buf = ctypes.create_string_buffer(4096)
        got = wt.DWORD()
        if not kernel32.DeviceIoControl(h, IOCTL_USBPRINT_GET_1284_ID, None, 0, buf, 4096, ctypes.byref(got), None):
            raise OSError(ctypes.get_last_error(), "1284 id ioctl failed")
        return buf.raw[2:got.value].decode("latin-1")
    finally:
        kernel32.CloseHandle(h)


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wt.DWORD),
                ("OffsetHigh", wt.DWORD), ("hEvent", ctypes.c_void_p)]


kernel32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
kernel32.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL]
kernel32.CancelIo.argtypes = [ctypes.c_void_p]
kernel32.CreateEventW.restype = ctypes.c_void_p
kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]


def _overlapped_write(h, ev, data, timeout):
    """WriteFile with a timeout; a printer that stopped taking data (paper out, error) must not hang us."""
    ov = _OVERLAPPED(hEvent=ev)
    n = wt.DWORD()
    buf = ctypes.create_string_buffer(data, len(data))
    if not kernel32.WriteFile(h, buf, len(data), ctypes.byref(n), ctypes.byref(ov)) \
            and ctypes.get_last_error() != 997:  # ERROR_IO_PENDING
        raise OSError(ctypes.get_last_error(), "запись в принтер не удалась")
    if kernel32.WaitForSingleObject(ev, int(timeout * 1000)) != 0:
        kernel32.CancelIo(h)
        kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), True)  # wait until really cancelled
        raise TimeoutError("принтер не принимает данные (занят, нет бумаги или ошибка)")
    if not kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False) or n.value != len(data):
        raise OSError(ctypes.get_last_error(), f"запись в принтер не удалась ({n.value}/{len(data)})")


def write_raw(path, data: bytes, timeout=20):
    """Send bytes straight to the printer class bulk-out endpoint."""
    h = _open(path, FILE_FLAG_OVERLAPPED)
    ev = kernel32.CreateEventW(None, True, False, None)
    try:
        _overlapped_write(h, ev, data, timeout)
    finally:
        kernel32.CloseHandle(ev)
        kernel32.CloseHandle(h)


def read_raw(path, seconds=3.0, done=None):
    """Read whatever the printer sends on its bulk-in endpoint for up to `seconds` (stop early once
    done(data) is true). Epson inkjets push '@BDC ST2' status blocks there on their own."""
    h = _open(path, FILE_FLAG_OVERLAPPED)
    ev = kernel32.CreateEventW(None, True, False, None)
    got = b""
    try:
        end = time.time() + seconds
        while time.time() < end and not (done and done(got)):
            ov = _OVERLAPPED(hEvent=ev)
            buf = ctypes.create_string_buffer(4096)
            n = wt.DWORD()
            ok = kernel32.ReadFile(h, buf, 4096, ctypes.byref(n), ctypes.byref(ov))
            if not ok and ctypes.get_last_error() != 997:  # ERROR_IO_PENDING
                break
            if kernel32.WaitForSingleObject(ev, max(1, int((end - time.time()) * 1000))) != 0:
                kernel32.CancelIo(h)
                kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), True)
                break
            if kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False):
                got += buf.raw[:n.value]
    finally:
        kernel32.CloseHandle(ev)
        kernel32.CloseHandle(h)
    return got


class D4:
    """IEEE 1284.4 (D4) client for Epson inkjets (same handshake as open-source EWR / gutenprint d4lib):
    EJL enter -> Init -> GetSocketID(service) -> OpenChannel -> one command -> reply -> CloseChannel -> Exit.

    Unlike the old version it frames packets by their length field and returns as soon as a whole reply has
    arrived (end-of-message bit or a packet shorter than the negotiated MTU): a status query takes ~30 ms."""

    ENTER = b"\x00\x00\x00\x1b\x01@EJL 1284.4\n@EJL\n@EJL\n"
    SOCKET_CTRL = 0x02  # well-known EPSON-CTRL socket if GetSocketID is not answered

    def __init__(self, path, reply_timeout=1.2):
        self.h = _open(path, FILE_FLAG_OVERLAPPED)
        self.ev = kernel32.CreateEventW(None, True, False, None)
        self.buf = b""
        self.closed = False
        self.reply_timeout = reply_timeout
        self.sock = 0
        self.mtu_to_printer = 256
        self.mtu_to_host = 256
        self.send_credit = 0
        self.started = False
        self.channel = False

    def close(self):
        if not self.closed:
            self.closed = True
            kernel32.CloseHandle(self.ev)
            kernel32.CloseHandle(self.h)

    def _write(self, data, timeout=2.0):
        _overlapped_write(self.h, self.ev, data, timeout)

    def _read(self, timeout):
        """One chunk from bulk-in; None on timeout."""
        ov = _OVERLAPPED(hEvent=self.ev)
        n = wt.DWORD()
        b = ctypes.create_string_buffer(4096)
        ok = kernel32.ReadFile(self.h, b, 4096, ctypes.byref(n), ctypes.byref(ov))
        if not ok and ctypes.get_last_error() != 997:  # ERROR_IO_PENDING
            raise OSError(ctypes.get_last_error(), "чтение из принтера не удалось")
        if kernel32.WaitForSingleObject(self.ev, max(1, int(timeout * 1000))) != 0:
            kernel32.CancelIo(self.h)
            kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), True)
            return None
        if kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), False):
            return b.raw[:n.value]
        return None

    def _packet(self, timeout):
        """Next whole D4 packet (6-byte header + payload) or None on timeout. Framing is by the length field."""
        end = time.time() + timeout
        while True:
            while len(self.buf) >= 2 and self.buf[0] != self.buf[1]:
                self.buf = self.buf[1:]  # stray byte before a header (Epson opens sock -> sock)
            if len(self.buf) >= 4:
                ln = self.buf[2] << 8 | self.buf[3]
                if ln < 6:
                    self.buf = self.buf[1:]
                    continue
                if len(self.buf) >= ln:
                    pkt, self.buf = self.buf[:ln], self.buf[ln:]
                    return pkt
            left = end - time.time()
            if left <= 0:
                return None
            data = self._read(left)
            if data:
                self.buf += data

    @staticmethod
    def _frame(payload, credit=1, psid=0, ssid=0):
        total = len(payload) + 6
        return bytes([psid, ssid, total >> 8, total & 0xFF, credit, 0]) + payload

    def _transact(self, payload, timeout=None):
        """Transaction on the control socket (Init, GetSocketID, OpenChannel, credit, CloseChannel, Exit).
        Returns the reply payload: [cmd|0x80, status, ...]; raises if the printer rejects or doesn't answer."""
        self._write(self._frame(payload, credit=1))
        end = time.time() + (timeout or self.reply_timeout)
        while True:
            pkt = self._packet(max(0.001, end - time.time()))
            if pkt is None:
                raise TimeoutError("принтер не ответил")
            if pkt[0] != 0 or pkt[1] != 0 or len(pkt) < 8 or pkt[6] != (payload[0] | 0x80):
                continue  # data / unrelated transaction packet
            if pkt[7] != 0:
                raise OSError(f"D4: команда {payload[0]:02X} отклонена ({pkt[7]:02X})")
            return pkt[6:]

    def _credit(self, payload, timeout=None):
        r = self._transact(payload, timeout)
        return (r[4] << 8 | r[5]) if len(r) >= 6 else 0

    def query(self, service, command, timeout=1.2):
        """Enter packet mode, open `service`, send `command`, return the reply bytes; always leaves packet mode."""
        data = b""
        try:
            self._write(self.ENTER)
            self._packet(0.15)  # some firmware answers EJL enter with a short pre-session packet: absorb it
            self._transact(b"\x00\x10")  # Init
            self.started = True
            r = self._transact(bytes([0x09]) + service.encode())  # GetSocketID
            self.sock = r[2] if len(r) >= 3 and r[2] else self.SOCKET_CTRL
            sock = self.sock
            # OpenChannel: propose MTU 256/256, zero initial credit, unlimited outstanding
            r = self._transact(bytes([0x01, sock, sock, 0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00]))
            if len(r) >= 8:
                self.mtu_to_printer = (r[4] << 8 | r[5]) or 256
                self.mtu_to_host = (r[6] << 8 | r[7]) or 256
            self.send_credit = (r[8] << 8 | r[9]) if len(r) >= 10 else 0
            self.channel = True
            # Give the printer one credit so it may send its reply, ask for send credit if we have none
            self._transact(bytes([0x03, sock, sock, 0x00, 0x01]))
            if self.send_credit <= 0:
                self.send_credit += self._credit(bytes([0x04, sock, sock, 0xFF, 0xFF, 0x00, 0x01]))
            if self.send_credit <= 0:
                raise OSError("D4: принтер не выдал кредит на отправку")
            chunk = max(1, self.mtu_to_printer - 6)
            rest = command
            while True:
                if self.send_credit <= 0:
                    self.send_credit += self._credit(bytes([0x04, sock, sock, 0xFF, 0xFF, 0x00, 0x01]))
                    if self.send_credit <= 0:
                        raise OSError("D4: принтер не выдал кредит на отправку")
                self._write(self._frame(rest[:chunk], credit=0, psid=sock, ssid=sock))
                self.send_credit -= 1
                rest = rest[chunk:]
                if not rest:
                    break
            # Read reply fragments until end-of-message, a packet shorter than the MTU, or silence
            mtu_payload = max(1, self.mtu_to_host - 6)
            end = time.time() + timeout
            while True:
                left = end - time.time()
                if left <= 0:
                    break
                pkt = self._packet(left)
                if pkt is None:
                    if data:
                        break
                    raise TimeoutError("принтер не ответил")
                if pkt[0] != sock:
                    continue  # transaction packet (credit reply etc.), not data
                part = pkt[6:]
                data += part
                if not part:
                    continue
                if (pkt[5] & 0x01) or len(part) < mtu_payload:
                    break  # end-of-message or short packet = whole reply
                try:  # reply continues in another fragment: grant the printer one more credit
                    self._transact(bytes([0x03, sock, sock, 0x00, 0x01]))
                except Exception:
                    break
            return data
        finally:
            self._close_session()

    def _close_session(self):
        if self.channel:
            try:
                self._transact(bytes([0x02, self.sock, self.sock, 0x00]), timeout=0.3)  # CloseChannel
            except Exception:
                pass
            self.channel = False
        if self.started:
            try:
                self._transact(bytes([0x08]), timeout=0.3)  # Exit packet mode
            except Exception:
                pass
            self.started = False


_d4_lock = threading.Lock()  # one D4 session at a time: two of them would take each other's replies


def d4_exclusive():
    """The D4 channel lock: held for a whole query and for the whole run of another program that talks to the
    printer's D4 channel (EWR subprocess). Two D4 clients at once would take each other's replies."""
    return _d4_lock


def d4_busy():
    """True while another D4 client (EWR) holds the printer's channel."""
    return _d4_lock.locked()


def d4_query(path, service, command, timeout=1.2):
    if not _d4_lock.acquire(timeout=max(0.05, timeout)):
        raise TimeoutError("D4 занят другим запросом")
    try:
        d = D4(path, reply_timeout=max(timeout, 0.5))
        try:
            return d.query(service, command, timeout)
        finally:
            d.close()
    finally:
        _d4_lock.release()


def vid_pid(path):
    m = re.search(r"vid_([0-9a-f]{4})&pid_([0-9a-f]{4})", path, re.I)
    return (m.group(1).upper(), m.group(2).upper()) if m else (None, None)


def list_printers(previous=None):
    """[{path, vid, pid, id1284, MFG, MDL, SN, ...}] for every connected USB printer."""
    res = []
    for p in interface_paths(GUID_USBPRINT):
        vid, pid = vid_pid(p)
        try:
            raw = get_1284(p)
        except OSError:
            if previous and p in previous:
                res.append(previous[p])
            continue
        d = parse_1284(raw)
        d.update(path=p, vid=vid, pid=pid, id1284=raw)
        res.append(d)
    return res


# ---------------------------------------------------------------- HP LEDM over WinUSB

class _IfDesc(ctypes.Structure):
    _pack_ = 1
    _fields_ = [(n, ctypes.c_ubyte) for n in ("bLength", "bDescriptorType", "bInterfaceNumber", "bAlternateSetting",
                                              "bNumEndpoints", "bInterfaceClass", "bInterfaceSubClass",
                                              "bInterfaceProtocol", "iInterface")]


class _PipeInfo(ctypes.Structure):
    _fields_ = [("PipeType", ctypes.c_int), ("PipeId", ctypes.c_ubyte), ("MaximumPacketSize", ctypes.c_ushort),
                ("Interval", ctypes.c_ubyte)]


winusb.WinUsb_Initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
winusb.WinUsb_Free.argtypes = [ctypes.c_void_p]
winusb.WinUsb_QueryInterfaceSettings.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.POINTER(_IfDesc)]
winusb.WinUsb_QueryPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.POINTER(_PipeInfo)]
winusb.WinUsb_WritePipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG), ctypes.c_void_p]
winusb.WinUsb_ReadPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG), ctypes.c_void_p]
winusb.WinUsb_SetPipePolicy.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, wt.ULONG, wt.ULONG, ctypes.c_void_p]


def _winusb_guids(vid, pid):
    """Interface GUIDs that the WinUSB-bound interfaces of this USB device registered."""
    guids = set()
    base = r"SYSTEM\CurrentControlSet\Enum\USB"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
        i = 0
        while True:
            try:
                name = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            if not name.upper().startswith(f"VID_{vid}&PID_{pid}&MI_"):
                continue
            with winreg.OpenKey(k, name) as dk:
                j = 0
                while True:
                    try:
                        inst = winreg.EnumKey(dk, j)
                    except OSError:
                        break
                    j += 1
                    try:
                        with winreg.OpenKey(dk, inst + r"\Device Parameters") as pk:
                            for val in ("DeviceInterfaceGUID", "DeviceInterfaceGUIDs"):
                                try:
                                    v, _ = winreg.QueryValueEx(pk, val)
                                    guids.update(v if isinstance(v, list) else [v])
                                except OSError:
                                    pass
                    except OSError:
                        pass
    return guids


class Ledm:
    """HTTP over the HP vendor USB interface (class FF/04/01)."""

    def __init__(self, vid, pid):
        self.path = None
        for g in _winusb_guids(vid, pid):
            for p in interface_paths(g):
                if f"vid_{vid}&pid_{pid}".lower() in p.lower():
                    self.path = p
        if not self.path:
            raise OSError("HP LEDM interface not found (HP driver package not installed?)")

    def request(self, method, url, body=b"", timeout_ms=3000):
        h = _open(self.path, FILE_FLAG_OVERLAPPED | 0x80)
        w = ctypes.c_void_p()
        try:
            if not winusb.WinUsb_Initialize(h, ctypes.byref(w)):
                raise OSError(ctypes.get_last_error(), "WinUsb_Initialize failed")
            d = _IfDesc()
            winusb.WinUsb_QueryInterfaceSettings(w, 0, ctypes.byref(d))
            pin = pout = 0
            for i in range(d.bNumEndpoints):
                pi = _PipeInfo()
                winusb.WinUsb_QueryPipe(w, 0, i, ctypes.byref(pi))
                if pi.PipeType == 2:
                    if pi.PipeId & 0x80:
                        pin = pi.PipeId
                    else:
                        pout = pi.PipeId
            to = wt.ULONG(timeout_ms)
            for p in (pin, pout):
                winusb.WinUsb_SetPipePolicy(w, p, 3, 4, ctypes.byref(to))  # PIPE_TRANSFER_TIMEOUT
            buf = ctypes.create_string_buffer(65536)
            n = wt.ULONG()
            while winusb.WinUsb_ReadPipe(w, pin, buf, 65536, ctypes.byref(n), None) and n.value:
                pass  # drain stale data
            head = f"{method} {url} HTTP/1.1\r\nHost: localhost\r\n"
            if body:
                head += f"Content-Type: text/xml\r\nContent-Length: {len(body)}\r\n"
            req = (head + "\r\n").encode() + body
            rb = ctypes.create_string_buffer(req, len(req))
            if not winusb.WinUsb_WritePipe(w, pout, rb, len(req), ctypes.byref(n), None):
                raise OSError(ctypes.get_last_error(), "LEDM write failed")
            resp = b""
            deadline = time.time() + 15
            while time.time() < deadline:
                if not winusb.WinUsb_ReadPipe(w, pin, buf, 65536, ctypes.byref(n), None):
                    if resp:
                        break
                    continue
                if n.value == 0:
                    time.sleep(0.02)
                    continue
                resp += buf.raw[:n.value]
                if _complete(resp):
                    break
            return _parse_http(resp)
        finally:
            if w:
                winusb.WinUsb_Free(w)
            kernel32.CloseHandle(h)

    def get(self, url):
        return self.request("GET", url)

    def post(self, url, xml):
        return self.request("POST", url, xml.encode())


def _complete(resp):
    if b"\r\n\r\n" not in resp:
        return False
    head, body = resp.split(b"\r\n\r\n", 1)
    if b"chunked" in head.lower():
        return body.endswith(b"0\r\n\r\n")
    m = re.search(rb"content-length:\s*(\d+)", head, re.I)
    return len(body) >= int(m.group(1)) if m else True


def _parse_http(resp):
    if b"\r\n\r\n" not in resp:
        return 0, resp.decode("utf-8", "replace")
    head, body = resp.split(b"\r\n\r\n", 1)
    status = int(head.split(b" ")[1]) if head.startswith(b"HTTP") else 0
    if b"chunked" in head.lower():
        out, rest = b"", body
        while rest:
            line, _, rest = rest.partition(b"\r\n")
            size = int(line.strip() or b"0", 16)
            if size == 0:
                break
            out, rest = out + rest[:size], rest[size + 2:]
        body = out
    return status, body.decode("utf-8", "replace")
