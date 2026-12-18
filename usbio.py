"""Low-level USB access to printers on Windows (no drivers from vendors required).

- enumerate connected USB printers (GUID_DEVINTERFACE_USBPRINT)
- read IEEE-1284 device ID (MFG/MDL/SN/status)
- write raw bytes straight to the printer (bypassing the spooler)
- HP LEDM over WinUSB (HTTP over the vendor-specific USB interface)
"""
import ctypes
import ctypes.wintypes as wt
import re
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
        return []
    paths = []
    try:
        i = 0
        while True:
            data = SP_DEVICE_INTERFACE_DATA()
            data.cbSize = ctypes.sizeof(data)
            if not setupapi.SetupDiEnumDeviceInterfaces(h, None, ctypes.byref(guid), i, ctypes.byref(data)):
                break
            i += 1
            need = wt.DWORD()
            setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(data), None, 0, ctypes.byref(need), None)
            buf = ctypes.create_string_buffer(need.value)
            ctypes.c_uint32.from_buffer(buf).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(data), buf, need, None, None):
                paths.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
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
    """Minimal IEEE 1284.4 (D4) client for Epson inkjets, as gutenprint's d4lib: enter packet mode, open the
    EPSON-CTRL channel, exchange one command, close, exit. Used for the 'st' status query."""

    ENTER = b"\x00\x00\x00\x1b\x01@EJL 1284.4\n@EJL\n@EJL\n"

    def __init__(self, path):
        self.h = _open(path, FILE_FLAG_OVERLAPPED)
        self.ev = kernel32.CreateEventW(None, True, False, None)
        self.buf = b""

    def close(self):
        kernel32.CloseHandle(self.ev)
        kernel32.CloseHandle(self.h)

    def _write(self, data):
        _overlapped_write(self.h, self.ev, data, 3)

    def _fill(self, timeout):
        ov = _OVERLAPPED(hEvent=self.ev)
        n = wt.DWORD()
        b = ctypes.create_string_buffer(4096)
        if not kernel32.ReadFile(self.h, b, 4096, ctypes.byref(n), ctypes.byref(ov)) \
                and ctypes.get_last_error() != 997:
            return
        if kernel32.WaitForSingleObject(self.ev, int(timeout * 1000)) != 0:
            kernel32.CancelIo(self.h)
            kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), True)
            return
        if kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), False):
            self.buf += b.raw[:n.value]

    def packet(self, sock, timeout=4.0):
        """Next D4 packet for socket `sock` -> payload (other packets / stray status text are dropped)."""
        end = time.time() + timeout
        while time.time() < end:
            while len(self.buf) >= 6:
                ln = self.buf[2] << 8 | self.buf[3]
                if ln < 6 or self.buf[0] != self.buf[1] or self.buf[0] not in (0, sock):
                    self.buf = self.buf[1:]  # resync: not a packet header
                    continue
                if len(self.buf) < ln:
                    break
                pkt, self.buf = self.buf[:ln], self.buf[ln:]
                if pkt[0] == sock:
                    return pkt[6:]
            self._fill(max(0.05, end - time.time()))
        raise TimeoutError("принтер не ответил")

    def send(self, sock, payload, credit=0):
        self._write(bytes([sock, sock, (len(payload) + 6) >> 8, (len(payload) + 6) & 0xFF, credit, 0]) + payload)

    def transact(self, payload):
        self.send(0, payload, credit=1)
        reply = self.packet(0)
        if not reply or reply[0] != payload[0] | 0x80:
            raise OSError(f"D4: неожиданный ответ {reply[:4].hex()}")
        if len(reply) > 1 and reply[1] != 0:
            raise OSError(f"D4: команда {payload[0]:02X} отклонена ({reply[1]:02X})")
        return reply

    def query(self, service, command, timeout=4.0):
        """Open `service`, send `command`, return the reply bytes; always leaves packet mode."""
        self.buf = b""
        self._fill(0.2)  # drop anything pending
        self.buf = b""
        self._write(self.ENTER)
        try:  # from here on the printer may be in packet mode: always send Exit, even if Init fails
            self._fill(1.0)
            self.buf = b""
            self.transact(bytes([0x00, 0x10]))  # Init
            sock = self.transact(bytes([0x09]) + service.encode())[2]  # GetSocketID
            # OpenChannel; result 05 = "use my packet sizes" (reply carries them) -> retry with those
            open_cmd = bytes([0x01, sock, sock, 0x02, 0x00, 0x02, 0x00, 0x00, 0x00])
            self.send(0, open_cmd, credit=1)
            r = self.packet(0)
            if len(r) >= 8 and r[1] == 0x05:
                self.send(0, bytes([0x01, sock, sock]) + r[4:8] + b"\x00\x00", credit=1)
                r = self.packet(0)
            if len(r) < 2 or r[0] != 0x81 or r[1] != 0:
                raise OSError(f"D4: канал не открылся ({r[:2].hex()})")
            credit = r[10] << 8 | r[11] if len(r) >= 12 else 0
            if not credit:
                self.transact(bytes([0x04, sock, sock, 0x00, 0x01]))  # CreditRequest
            self.transact(bytes([0x03, sock, sock, 0x00, 0x08]))  # give the printer credit to answer
            self.send(sock, command)
            data, end = b"", time.time() + timeout
            while time.time() < end:
                try:
                    data += self.packet(sock, timeout=min(1.0, end - time.time()))
                except TimeoutError:
                    if data:
                        break
            self.transact(bytes([0x02, sock, sock, 0x00]))  # CloseChannel
            return data
        finally:
            try:
                self.transact(bytes([0x08]))  # Exit packet mode
            except Exception:
                pass


def d4_query(path, service, command, timeout=4.0):
    d = D4(path)
    try:
        return d.query(service, command, timeout)
    finally:
        d.close()


def vid_pid(path):
    m = re.search(r"vid_([0-9a-f]{4})&pid_([0-9a-f]{4})", path, re.I)
    return (m.group(1).upper(), m.group(2).upper()) if m else (None, None)


def list_printers():
    """[{path, vid, pid, id1284, MFG, MDL, SN, ...}] for every connected USB printer."""
    res = []
    for p in interface_paths(GUID_USBPRINT):
        vid, pid = vid_pid(p)
        try:
            raw = get_1284(p)
        except OSError:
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
