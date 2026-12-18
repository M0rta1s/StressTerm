"""Zero-dependency Windows serial port driver, enumeration, runner, and scheduled command sender."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
import sys
import threading
import time
from typing import Callable, Optional, Protocol

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes
    import winreg


PARITY_MAP = {
    "None": 0,
    "Odd": 1,
    "Even": 2,
    "Mark": 3,
    "Space": 4,
}

STOPBITS_MAP = {
    "1": 0,      # ONESTOPBIT
    "1.5": 1,    # ONE5STOPBITS
    "2": 2,      # TWOSTOPBITS
}

LINE_ENDING_MAP = {
    "\\r\\n": b"\r\n",
    "\\n": b"\n",
    "\\r": b"\r",
    "\r\n": b"\r\n",
    "\n": b"\n",
    "\r": b"\r",
    "CRLF": b"\r\n",
    "LF": b"\n",
    "CR": b"\r",
    "NONE": b"",
    "无": b"",
    "": b"",
}

COMMON_BAUDRATES = [
    "9600",
    "19200",
    "38400",
    "57600",
    "115200",
    "230400",
    "460800",
    "921600",
    "1000000",
    "1500000",
    "2000000",
    "3000000",
]


@dataclass
class SerialPortInfo:
    """Describes an available serial port."""

    device: str
    description: str = ""

    @property
    def label(self) -> str:
        if self.description and self.description != self.device:
            if f"({self.device})" in self.description:
                return self.description
            return f"{self.device} - {self.description}"
        return self.device


@dataclass
class SerialConfig:
    """Serial port connection parameters."""

    port: str = ""
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "None"
    stopbits: str = "1"
    flow_control: str = "None"  # "None", "RTS/CTS", "XON/XOFF"
    encoding: str = "utf-8"
    dtr: bool = True
    rts: bool = True

    def to_dict(self) -> dict:
        return {
            "port": self.port,
            "baudrate": self.baudrate,
            "bytesize": self.bytesize,
            "parity": self.parity,
            "stopbits": self.stopbits,
            "flow_control": self.flow_control,
            "encoding": self.encoding,
            "dtr": self.dtr,
            "rts": self.rts,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SerialConfig":
        try:
            baud = max(110, int(data.get("baudrate", 115200)))
        except (TypeError, ValueError):
            baud = 115200
        try:
            bsize = int(data.get("bytesize", 8))
            if bsize not in (5, 6, 7, 8):
                bsize = 8
        except (TypeError, ValueError):
            bsize = 8
        parity = str(data.get("parity", "None"))
        if parity not in PARITY_MAP:
            parity = "None"
        stopbits = str(data.get("stopbits", "1"))
        if stopbits not in STOPBITS_MAP:
            stopbits = "1"
        flow = str(data.get("flow_control", "None"))
        if flow not in ("None", "RTS/CTS", "XON/XOFF"):
            flow = "None"
        enc = str(data.get("encoding", "utf-8")).lower()
        if enc not in ("utf-8", "gbk", "ascii", "latin-1"):
            enc = "utf-8"
        return cls(
            port=str(data.get("port", "")),
            baudrate=baud,
            bytesize=bsize,
            parity=parity,
            stopbits=stopbits,
            flow_control=flow,
            encoding=enc,
            dtr=bool(data.get("dtr", True)),
            rts=bool(data.get("rts", True)),
        )


def extract_port_device(label_or_device: str) -> str:
    """Extract raw port name like 'COM11' from 'COM11 - USB-SERIAL CH340 (COM11)'."""
    text = (label_or_device or "").strip()
    if not text:
        return ""
    m = re.match(r"^(COM\d+)\b", text, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    m_paren = re.search(r"\((COM\d+)\)", text, re.IGNORECASE)
    if m_paren:
        return m_paren.group(1).upper()
    return text.split()[0]


def parse_hex_bytes(text: str) -> bytes:
    """Parse hex string (e.g., 'AA 55 01', '0xAA,0x55', 'AA55') into bytes."""
    cleaned = text.strip()
    if not cleaned:
        return b""
    cleaned = re.sub(r"0[xX]", "", cleaned)
    cleaned = re.sub(r"[\s,;:\-]+", "", cleaned)
    if not cleaned:
        return b""
    if not re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        raise ValueError("HEX 指令只能包含 0-9、A-F 字符及空格分隔符")
    if len(cleaned) % 2 != 0:
        raise ValueError("HEX 指令字节长度必须为偶数（如 AA 55 0D）")
    return bytes.fromhex(cleaned)


def format_hex_bytes(data: bytes) -> str:
    """Format raw bytes as space-separated uppercase hex string."""
    return " ".join(f"{b:02X}" for b in data)


def decode_serial_rx_line(raw: bytes, encoding: str = "utf-8") -> tuple[str, bool]:
    """Decode one RX line safely; fallback to GBK for Chinese logs or readable HEX for binary/garbled frames."""
    data = raw.rstrip(b"\r")
    if not data:
        return ("", False)

    enc = (encoding or "utf-8").lower()
    # Count non-printable control bytes (excluding tab, CR, LF, and ANSI ESC 0x1B)
    ctrl_count = sum(1 for b in data if (b < 0x20 and b not in (0x09, 0x0A, 0x0D, 0x1B)) or b == 0x7F)
    ctrl_ratio = ctrl_count / len(data)

    def _clean_text(s: str) -> str:
        return "".join(ch for ch in s if ch >= " " or ch in ("\t", "\x1b"))

    # If mostly control/NUL bytes (e.g., binary protocol frames or baudrate mismatch), render as HEX
    if ctrl_ratio >= 0.25 and ctrl_count >= 1:
        return (f"[HEX/{len(data)}B] {format_hex_bytes(data)}", True)

    try:
        decoded = data.decode(enc, errors="strict")
        cleaned = _clean_text(decoded)
        # Check for excessive non-ASCII garbage under latin-1 (which never raises UnicodeDecodeError)
        if enc == "latin-1":
            high_bytes = sum(1 for b in data if b >= 0x80)
            if high_bytes / len(data) >= 0.4:
                return (f"[HEX/{len(data)}B] {format_hex_bytes(data)}", True)
        return (cleaned, False)
    except UnicodeDecodeError:
        # When configured as UTF-8, try strict GBK fallback for common Chinese firmware logs
        if enc == "utf-8":
            try:
                gbk_text = data.decode("gbk", errors="strict")
                if ctrl_count == 0 and all(ch.isprintable() or ch in ("\t", "\x1b") for ch in gbk_text):
                    return (_clean_text(gbk_text), False)
            except UnicodeDecodeError:
                pass
        return (f"[HEX/{len(data)}B] {format_hex_bytes(data)}", True)


def encode_serial_payload(
    command: str,
    is_hex: bool = False,
    line_ending: str = "\\r\\n",
    encoding: str = "utf-8",
) -> bytes:
    """Convert UI command text + mode + line ending into raw bytes to transmit."""
    if is_hex:
        payload = parse_hex_bytes(command)
        if not payload:
            raise ValueError("HEX 发送内容不能为空")
        return payload

    if command == "" and line_ending in ("", "无", "NONE"):
        raise ValueError("发送内容不能为空")

    suffix = LINE_ENDING_MAP.get(line_ending, b"")
    return command.encode(encoding, errors="replace") + suffix


def _natural_port_key(port_name: str) -> tuple[int, str]:
    m = re.search(r"(\d+)$", port_name)
    if m:
        return (int(m.group(1)), port_name)
    return (99999, port_name)


def _query_win32_port_descriptions() -> dict[str, str]:
    """Query SetupAPI for friendly names of COM ports on Windows."""
    descriptions: dict[str, str] = {}
    if sys.platform != "win32":
        return descriptions

    try:
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            ]

        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("ClassGuid", GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_size_t),
            ]

        DIGCF_PRESENT = 0x00000002
        SPDRP_FRIENDLYNAME = 0x0000000C
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        # GUID_DEVCLASS_PORTS = {4d36e978-e325-11ce-bfc1-08002be10318}
        ports_guid = GUID(
            0x4D36E978,
            0xE325,
            0x11CE,
            (wintypes.BYTE * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18),
        )

        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(SP_DEVINFO_DATA),
        ]
        setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL

        setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(SP_DEVINFO_DATA),
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL

        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        h_dev_info = setupapi.SetupDiGetClassDevsW(ctypes.byref(ports_guid), None, None, DIGCF_PRESENT)
        if not h_dev_info or h_dev_info == INVALID_HANDLE_VALUE:
            return descriptions

        try:
            idx = 0
            buf = ctypes.create_unicode_buffer(512)
            req_size = wintypes.DWORD(0)
            while True:
                dev_info = SP_DEVINFO_DATA()
                dev_info.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
                if not setupapi.SetupDiEnumDeviceInfo(h_dev_info, idx, ctypes.byref(dev_info)):
                    break
                idx += 1
                if setupapi.SetupDiGetDeviceRegistryPropertyW(
                    h_dev_info,
                    ctypes.byref(dev_info),
                    SPDRP_FRIENDLYNAME,
                    None,
                    buf,
                    ctypes.sizeof(buf),
                    ctypes.byref(req_size),
                ):
                    friendly = buf.value.strip()
                    m = re.search(r"\((COM\d+)\)", friendly, re.IGNORECASE)
                    if m:
                        descriptions[m.group(1).upper()] = friendly
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(h_dev_info)
    except Exception:
        pass

    return descriptions


def list_serial_ports() -> list[SerialPortInfo]:
    """Enumerate active serial ports without external dependencies."""
    if sys.platform == "win32":
        ports: dict[str, SerialPortInfo] = {}
        descs = _query_win32_port_descriptions()
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM")
            try:
                count = winreg.QueryInfoKey(key)[1]
                for i in range(count):
                    _name, val, _vtype = winreg.EnumValue(key, i)
                    dev = str(val).strip().upper()
                    if dev:
                        ports[dev] = SerialPortInfo(device=dev, description=descs.get(dev, ""))
            finally:
                winreg.CloseKey(key)
        except OSError:
            pass
        return sorted(ports.values(), key=lambda p: _natural_port_key(p.device))

    # Optional pyserial fallback on POSIX platforms
    try:
        from serial.tools import list_ports  # type: ignore

        return [
            SerialPortInfo(device=p.device, description=p.description or "")
            for p in list_ports.comports()
        ]
    except Exception:
        return []


class SerialTransport(Protocol):
    """Minimal transport interface for SerialRunner (enables deterministic mock testing)."""

    @property
    def is_open(self) -> bool: ...

    def open(self, config: SerialConfig) -> None: ...

    def close(self) -> None: ...

    def read(self, max_bytes: int = 4096) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def set_dtr(self, enabled: bool) -> None: ...

    def set_rts(self, enabled: bool) -> None: ...


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _ERROR_IO_PENDING = 997
    _ERROR_OPERATION_ABORTED = 995
    _WAIT_OBJECT_0 = 0
    _WAIT_TIMEOUT = 0x00000102
    _PURGE_RXCLEAR = 0x0008
    _PURGE_TXCLEAR = 0x0004
    _PURGE_RXABORT = 0x0002
    _PURGE_TXABORT = 0x0001

    _SETDTR = 5
    _CLRDTR = 6
    _SETRTS = 3
    _CLRRTS = 4

    class _DCB(ctypes.Structure):
        _fields_ = [
            ("DCBlength", wintypes.DWORD),
            ("BaudRate", wintypes.DWORD),
            ("fBinary", wintypes.DWORD, 1),
            ("fParity", wintypes.DWORD, 1),
            ("fOutxCtsFlow", wintypes.DWORD, 1),
            ("fOutxDsrFlow", wintypes.DWORD, 1),
            ("fDtrControl", wintypes.DWORD, 2),
            ("fDsrSensitivity", wintypes.DWORD, 1),
            ("fTXContinueOnXoff", wintypes.DWORD, 1),
            ("fOutX", wintypes.DWORD, 1),
            ("fInX", wintypes.DWORD, 1),
            ("fErrorChar", wintypes.DWORD, 1),
            ("fNull", wintypes.DWORD, 1),
            ("fRtsControl", wintypes.DWORD, 2),
            ("fAbortOnError", wintypes.DWORD, 1),
            ("fDummy2", wintypes.DWORD, 17),
            ("wReserved", wintypes.WORD),
            ("XonLim", wintypes.WORD),
            ("XoffLim", wintypes.WORD),
            ("ByteSize", wintypes.BYTE),
            ("Parity", wintypes.BYTE),
            ("StopBits", wintypes.BYTE),
            ("XonChar", ctypes.c_char),
            ("XoffChar", ctypes.c_char),
            ("ErrorChar", ctypes.c_char),
            ("EofChar", ctypes.c_char),
            ("EvtChar", ctypes.c_char),
            ("wReserved1", wintypes.WORD),
        ]

    class _COMMTIMEOUTS(ctypes.Structure):
        _fields_ = [
            ("ReadIntervalTimeout", wintypes.DWORD),
            ("ReadTotalTimeoutMultiplier", wintypes.DWORD),
            ("ReadTotalTimeoutConstant", wintypes.DWORD),
            ("WriteTotalTimeoutMultiplier", wintypes.DWORD),
            ("WriteTotalTimeoutConstant", wintypes.DWORD),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    class _COMSTAT(ctypes.Structure):
        _fields_ = [
            ("fCtsHold", wintypes.DWORD, 1),
            ("fDsrHold", wintypes.DWORD, 1),
            ("fRlsdHold", wintypes.DWORD, 1),
            ("fXoffHold", wintypes.DWORD, 1),
            ("fXoffSent", wintypes.DWORD, 1),
            ("fEof", wintypes.DWORD, 1),
            ("fTxim", wintypes.DWORD, 1),
            ("fReserved", wintypes.DWORD, 25),
            ("cbInQue", wintypes.DWORD),
            ("cbOutQue", wintypes.DWORD),
        ]

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.SetupComm.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel32.SetupComm.restype = wintypes.BOOL

    _kernel32.GetCommState.argtypes = [wintypes.HANDLE, ctypes.POINTER(_DCB)]
    _kernel32.GetCommState.restype = wintypes.BOOL

    _kernel32.SetCommState.argtypes = [wintypes.HANDLE, ctypes.POINTER(_DCB)]
    _kernel32.SetCommState.restype = wintypes.BOOL

    _kernel32.SetCommTimeouts.argtypes = [wintypes.HANDLE, ctypes.POINTER(_COMMTIMEOUTS)]
    _kernel32.SetCommTimeouts.restype = wintypes.BOOL

    _kernel32.PurgeComm.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.PurgeComm.restype = wintypes.BOOL

    _kernel32.EscapeCommFunction.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.EscapeCommFunction.restype = wintypes.BOOL

    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE

    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL

    _kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.ResetEvent.restype = wintypes.BOOL

    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL

    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL

    _kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    _kernel32.GetOverlappedResult.restype = wintypes.BOOL

    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    _kernel32.CancelIoEx.restype = wintypes.BOOL

    _kernel32.ClearCommError.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_COMSTAT),
    ]
    _kernel32.ClearCommError.restype = wintypes.BOOL


class Win32SerialTransport:
    """Native Win32 overlapped serial port I/O with zero external dependencies."""

    def __init__(self, wait_timeout_ms: int = 2000) -> None:
        self._handle: Optional[int] = None
        self._read_event: Optional[int] = None
        self._write_event: Optional[int] = None
        self._stop_event: Optional[int] = None
        self._rx_buf = ctypes.create_string_buffer(4096)
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closing = False
        self._read_idle = threading.Event()
        self._read_idle.set()
        self._wait_timeout_ms = max(200, int(wait_timeout_ms))

    @property
    def is_open(self) -> bool:
        return self._handle is not None and not self._closing

    def open(self, config: SerialConfig) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32SerialTransport 仅支持 Windows 平台")
        if self.is_open:
            self.close()

        port_name = extract_port_device(config.port)
        if not port_name:
            raise ValueError("请选择有效的串口设备")

        dev_path = port_name if port_name.startswith("\\\\.\\") else f"\\\\.\\{port_name}"
        handle = _kernel32.CreateFileW(
            dev_path,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(err, f"无法打开串口 {port_name}: {ctypes.FormatError(err).strip()}")

        try:
            _kernel32.SetupComm(handle, 16384, 16384)

            dcb = _DCB()
            dcb.DCBlength = ctypes.sizeof(_DCB)
            if not _kernel32.GetCommState(handle, ctypes.byref(dcb)):
                err = ctypes.get_last_error()
                raise OSError(err, f"读取串口参数失败: {ctypes.FormatError(err).strip()}")

            dcb.BaudRate = int(config.baudrate)
            dcb.ByteSize = int(config.bytesize)
            dcb.Parity = PARITY_MAP.get(config.parity, 0)
            dcb.StopBits = STOPBITS_MAP.get(config.stopbits, 0)
            dcb.fBinary = 1
            dcb.fParity = 1 if dcb.Parity != 0 else 0
            dcb.fAbortOnError = 0
            dcb.fDsrSensitivity = 0
            dcb.fNull = 0
            dcb.fErrorChar = 0

            # Flow control
            if config.flow_control == "RTS/CTS":
                dcb.fOutxCtsFlow = 1
                dcb.fRtsControl = 2  # RTS_CONTROL_HANDSHAKE
                dcb.fOutX = 0
                dcb.fInX = 0
            elif config.flow_control == "XON/XOFF":
                dcb.fOutxCtsFlow = 0
                dcb.fRtsControl = 1 if config.rts else 0
                dcb.fOutX = 1
                dcb.fInX = 1
                dcb.XonChar = b"\x11"
                dcb.XoffChar = b"\x13"
            else:
                dcb.fOutxCtsFlow = 0
                dcb.fRtsControl = 1 if config.rts else 0
                dcb.fOutX = 0
                dcb.fInX = 0

            dcb.fOutxDsrFlow = 0
            dcb.fDtrControl = 1 if config.dtr else 0

            if not _kernel32.SetCommState(handle, ctypes.byref(dcb)):
                err = ctypes.get_last_error()
                raise OSError(err, f"设置串口参数失败: {ctypes.FormatError(err).strip()}")

            timeouts = _COMMTIMEOUTS(
                ReadIntervalTimeout=3,
                ReadTotalTimeoutMultiplier=0,
                ReadTotalTimeoutConstant=16,
                WriteTotalTimeoutMultiplier=0,
                WriteTotalTimeoutConstant=1500,
            )
            if not _kernel32.SetCommTimeouts(handle, ctypes.byref(timeouts)):
                err = ctypes.get_last_error()
                raise OSError(err, f"设置串口超时失败: {ctypes.FormatError(err).strip()}")

            _kernel32.PurgeComm(handle, _PURGE_RXCLEAR | _PURGE_TXCLEAR | _PURGE_RXABORT | _PURGE_TXABORT)

            read_ev = _kernel32.CreateEventW(None, True, False, None)
            write_ev = _kernel32.CreateEventW(None, True, False, None)
            stop_ev = _kernel32.CreateEventW(None, True, False, None)
            if not read_ev or not write_ev or not stop_ev:
                for ev in (read_ev, write_ev, stop_ev):
                    if ev:
                        _kernel32.CloseHandle(ev)
                raise OSError("创建串口事件句柄失败")

            self._closing = False
            self._read_idle.set()
            self._handle = handle
            self._read_event = read_ev
            self._write_event = write_ev
            self._stop_event = stop_ev

            self.set_dtr(config.dtr)
            if config.flow_control != "RTS/CTS":
                self.set_rts(config.rts)
        except Exception:
            _kernel32.CloseHandle(handle)
            raise

    def close(self) -> None:
        with self._close_lock:
            self._closing = True
            if self._stop_event:
                try:
                    _kernel32.SetEvent(self._stop_event)
                except Exception:
                    pass
            handle = self._handle
            if handle:
                try:
                    _kernel32.CancelIoEx(handle, None)
                except Exception:
                    pass

        # Wait for active read()/write() overlapped I/O to finish before closing handles
        self._read_idle.wait(timeout=1.0)
        with self._write_lock:
            with self._close_lock:
                handle = self._handle
                self._handle = None
                if handle:
                    try:
                        _kernel32.CloseHandle(handle)
                    except Exception:
                        pass
                for attr in ("_read_event", "_write_event", "_stop_event"):
                    ev = getattr(self, attr)
                    setattr(self, attr, None)
                    if ev:
                        try:
                            _kernel32.CloseHandle(ev)
                        except Exception:
                            pass

    def read(self, max_bytes: int = 4096) -> bytes:
        if max_bytes <= 0 or self._closing:
            return b""
        handle = self._handle
        read_ev = self._read_event
        stop_ev = self._stop_event
        if not handle or not read_ev or not stop_ev:
            return b""

        self._read_idle.clear()
        try:
            if self._closing or self._handle != handle:
                return b""

            # Query queued bytes first so available data reads synchronously without CancelIoEx
            errors = wintypes.DWORD(0)
            comstat = _COMSTAT()
            if not _kernel32.ClearCommError(handle, ctypes.byref(errors), ctypes.byref(comstat)):
                err = ctypes.get_last_error()
                if self._closing or not self._handle:
                    return b""
                raise OSError(err, f"串口状态查询失败: {ctypes.FormatError(err).strip()}")

            read_len = min(max_bytes, len(self._rx_buf))
            if comstat.cbInQue > 0:
                read_len = min(read_len, int(comstat.cbInQue))

            if self._closing or self._handle != handle:
                return b""

            _kernel32.ResetEvent(read_ev)
            buf = self._rx_buf
            bytes_read = wintypes.DWORD(0)
            ov = _OVERLAPPED()
            ov.hEvent = read_ev

            ok = _kernel32.ReadFile(handle, buf, read_len, ctypes.byref(bytes_read), ctypes.byref(ov))
            if ok:
                return buf.raw[: bytes_read.value]

            err = ctypes.get_last_error()
            if err != _ERROR_IO_PENDING:
                if self._closing or not self._handle:
                    return b""
                raise OSError(err, f"串口读取异常: {ctypes.FormatError(err).strip()}")

            handles = (wintypes.HANDLE * 2)(stop_ev, read_ev)
            wait_res = _kernel32.WaitForMultipleObjects(2, handles, False, self._wait_timeout_ms)
            if wait_res == _WAIT_OBJECT_0:
                # close() already called CancelIoEx(handle, None); wait briefly for IRP drain
                if _kernel32.WaitForSingleObject(read_ev, 100) == _WAIT_TIMEOUT:
                    _kernel32.CancelIoEx(handle, ctypes.byref(ov))
                    dummy = wintypes.DWORD(0)
                    _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), True)
                else:
                    dummy = wintypes.DWORD(0)
                    _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), False)
                return b""
            if wait_res == _WAIT_TIMEOUT:
                _kernel32.CancelIoEx(handle, ctypes.byref(ov))
                dummy = wintypes.DWORD(0)
                if _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), True):
                    return buf.raw[: dummy.value]
                err = ctypes.get_last_error()
                if self._closing or err == _ERROR_OPERATION_ABORTED or not self._handle:
                    return b""
                raise OSError(err, f"串口读取超时取消失败: {ctypes.FormatError(err).strip()}")

            got = wintypes.DWORD(0)
            if not _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(got), False):
                err = ctypes.get_last_error()
                if self._closing or not self._handle:
                    return b""
                raise OSError(err, f"串口读取完成失败: {ctypes.FormatError(err).strip()}")
            return buf.raw[: got.value]
        finally:
            self._read_idle.set()

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        if self._closing:
            raise OSError("串口已关闭")
        with self._write_lock:
            handle = self._handle
            write_ev = self._write_event
            if self._closing or not handle or not write_ev:
                raise OSError("串口未打开")

            _kernel32.ResetEvent(write_ev)
            written = wintypes.DWORD(0)
            ov = _OVERLAPPED()
            ov.hEvent = write_ev
            buf = ctypes.create_string_buffer(data, len(data))

            ok = _kernel32.WriteFile(handle, buf, len(data), ctypes.byref(written), ctypes.byref(ov))
            if ok:
                return written.value

            err = ctypes.get_last_error()
            if err != _ERROR_IO_PENDING:
                raise OSError(err, f"串口写入失败: {ctypes.FormatError(err).strip()}")

            wait_res = _kernel32.WaitForSingleObject(write_ev, 2000)
            if wait_res != _WAIT_OBJECT_0:
                _kernel32.CancelIoEx(handle, ctypes.byref(ov))
                dummy = wintypes.DWORD(0)
                _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(dummy), True)
                raise TimeoutError("串口写入超时")

            if not _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(written), False):
                err = ctypes.get_last_error()
                raise OSError(err, f"串口写入完成失败: {ctypes.FormatError(err).strip()}")
            return written.value

    def set_dtr(self, enabled: bool) -> None:
        if self._handle:
            _kernel32.EscapeCommFunction(self._handle, _SETDTR if enabled else _CLRDTR)

    def set_rts(self, enabled: bool) -> None:
        if self._handle:
            _kernel32.EscapeCommFunction(self._handle, _SETRTS if enabled else _CLRRTS)


class PySerialTransport:
    """Optional fallback transport using pyserial on non-Windows platforms."""

    def __init__(self) -> None:
        self._ser = None
        self._write_lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return bool(self._ser is not None and self._ser.is_open)

    def open(self, config: SerialConfig) -> None:
        import serial  # type: ignore

        parity_char = {"None": "N", "Odd": "O", "Even": "E", "Mark": "M", "Space": "S"}.get(config.parity, "N")
        stop_val = {"1": 1, "1.5": 1.5, "2": 2}.get(config.stopbits, 1)
        self._ser = serial.Serial(
            port=extract_port_device(config.port),
            baudrate=config.baudrate,
            bytesize=config.bytesize,
            parity=parity_char,
            stopbits=stop_val,
            timeout=0.016,
            write_timeout=1.5,
            rtscts=(config.flow_control == "RTS/CTS"),
            xonxoff=(config.flow_control == "XON/XOFF"),
        )
        self._ser.dtr = config.dtr
        if config.flow_control != "RTS/CTS":
            self._ser.rts = config.rts

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def read(self, max_bytes: int = 4096) -> bytes:
        if not self._ser:
            return b""
        in_waiting = getattr(self._ser, "in_waiting", 0)
        if in_waiting > 0:
            return self._ser.read(min(max_bytes, int(in_waiting)))
        return self._ser.read(max_bytes)

    def write(self, data: bytes) -> int:
        with self._write_lock:
            if not self._ser:
                raise OSError("串口未打开")
            return int(self._ser.write(data))

    def set_dtr(self, enabled: bool) -> None:
        if self._ser:
            self._ser.dtr = enabled

    def set_rts(self, enabled: bool) -> None:
        if self._ser:
            self._ser.rts = enabled


def create_default_transport() -> SerialTransport:
    if sys.platform == "win32":
        return Win32SerialTransport()
    return PySerialTransport()


class SerialRunner:
    """Threaded serial port reader/writer feeding StressTerm's log & monitoring pipeline."""

    def __init__(
        self,
        on_event: Callable[[dict], None],
        transport_factory: Optional[Callable[[], SerialTransport]] = None,
    ) -> None:
        self.on_event = on_event
        self._transport_factory = transport_factory or create_default_transport
        self._transport: Optional[SerialTransport] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()

        self.is_connected = False
        self.display_paused = False
        self.hex_display = False
        self.show_tx = True
        self.config = SerialConfig()
        self.rx_bytes = 0
        self.tx_bytes = 0
        self._garbled_warned = False

    def open(
        self,
        config: SerialConfig,
        hex_display: bool = False,
        show_tx: bool = True,
    ) -> None:
        with self._state_lock:
            if self.is_connected:
                return
            transport = self._transport_factory()
            transport.open(config)
            self._transport = transport
            self.config = SerialConfig.from_dict(config.to_dict())
            self.hex_display = hex_display
            self.show_tx = show_tx
            self.display_paused = False
            self.rx_bytes = 0
            self.tx_bytes = 0
            self._garbled_warned = False
            self._stop_event.clear()
            self.is_connected = True

            self._thread = threading.Thread(target=self._read_loop, daemon=True)
            self._thread.start()

        self.on_event({"type": "serial_opened", "config": self.config.to_dict()})

    def close(self) -> None:
        with self._state_lock:
            was_connected = self.is_connected
            self._stop_event.set()
            transport = self._transport
            self._transport = None
            self.is_connected = False

        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

        if self._thread is not None and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)
        self._thread = None

        if was_connected:
            self.on_event({"type": "serial_closed", "unexpected": False, "reason": ""})

    def send_bytes(self, data: bytes, display_label: str = "") -> bool:
        transport = self._transport
        if not self.is_connected or transport is None:
            return False
        try:
            written = transport.write(data)
            self.tx_bytes += written
            if self.show_tx and not self.display_paused:
                shown = display_label or (
                    f"[HEX] {format_hex_bytes(data)}"
                    if self.hex_display
                    else data.decode(self.config.encoding, errors="replace").rstrip("\r\n")
                )
                self.on_event({"type": "line", "stream": "tx", "text": f"TX >> {shown}"})
            return True
        except Exception as exc:
            self.on_event({"type": "serial_error", "message": f"发送失败: {exc}"})
            return False

    def set_dtr(self, enabled: bool) -> None:
        self.config.dtr = enabled
        if self._transport is not None and self.is_connected:
            try:
                self._transport.set_dtr(enabled)
            except Exception as exc:
                self.on_event({"type": "serial_error", "message": f"设置 DTR 失败: {exc}"})

    def set_rts(self, enabled: bool) -> None:
        self.config.rts = enabled
        if self._transport is not None and self.is_connected:
            try:
                self._transport.set_rts(enabled)
            except Exception as exc:
                self.on_event({"type": "serial_error", "message": f"设置 RTS 失败: {exc}"})

    def _emit_rx_line(self, text: str) -> None:
        if not self.display_paused:
            self.on_event({"type": "line", "stream": "stdout", "text": text})

    def _emit_rx_bytes(self, raw_line: bytes) -> None:
        if self.display_paused:
            return
        text, is_garbled = decode_serial_rx_line(raw_line, self.config.encoding)
        self._emit_rx_line(text)
        if is_garbled and not self._garbled_warned:
            self._garbled_warned = True
            self.on_event({
                "type": "serial_garbled_hint",
                "message": "检测到非文本/二进制字节流（疑似波特率不匹配或设备处于二进制协议模式），已自动以 HEX 安全显示；请核对波特率（如 115200 / 921600 / 1500000 / 2000000）或切换编码/HEX 模式",
            })

    def _read_loop(self) -> None:
        text_buf = bytearray()
        hex_buf = bytearray()
        last_rx_ts = time.monotonic()
        unexpected = False
        err_msg = ""

        try:
            while not self._stop_event.is_set():
                transport = self._transport
                if transport is None or not transport.is_open:
                    break

                read_start = time.monotonic()
                chunk = transport.read(4096)
                now = time.monotonic()

                if chunk:
                    self.rx_bytes += len(chunk)
                    last_rx_ts = now

                    if self.display_paused:
                        text_buf.clear()
                        hex_buf.clear()
                    elif self.hex_display:
                        if text_buf:
                            text_buf.clear()
                        hex_buf.extend(chunk)
                        while len(hex_buf) >= 32:
                            part = bytes(hex_buf[:32])
                            del hex_buf[:32]
                            self._emit_rx_line(f"RX << {format_hex_bytes(part)}")
                    else:
                        if hex_buf:
                            hex_buf.clear()
                        text_buf.extend(chunk)
                        last_nl = text_buf.rfind(b"\n")
                        if last_nl >= 0:
                            complete = bytes(text_buf[:last_nl])
                            del text_buf[: last_nl + 1]
                            for raw_line in complete.split(b"\n"):
                                self._emit_rx_bytes(raw_line)
                else:
                    # Flush partial line/hex packet after short idle gap
                    if self.hex_display and hex_buf and (now - last_rx_ts) >= 0.04:
                        part = bytes(hex_buf)
                        hex_buf.clear()
                        self._emit_rx_line(f"RX << {format_hex_bytes(part)}")
                    elif not self.hex_display and text_buf and (now - last_rx_ts) >= 0.06:
                        # If carriage return is present, split on \r first
                        if b"\r" in text_buf:
                            parts = bytes(text_buf).split(b"\r")
                            text_buf.clear()
                            for p in parts:
                                if p:
                                    self._emit_rx_bytes(p)
                        else:
                            raw_part = bytes(text_buf)
                            text_buf.clear()
                            self._emit_rx_bytes(raw_part)
                    if (now - read_start) < 0.003:
                        time.sleep(0.004)
        except Exception as exc:
            if not self._stop_event.is_set():
                unexpected = True
                err_msg = str(exc)
        finally:
            if hex_buf:
                self._emit_rx_line(f"RX << {format_hex_bytes(bytes(hex_buf))}")
            if text_buf:
                self._emit_rx_bytes(bytes(text_buf))

            if unexpected:
                with self._state_lock:
                    transport = self._transport
                    self._transport = None
                    self.is_connected = False
                if transport is not None:
                    try:
                        transport.close()
                    except Exception:
                        pass
                self.on_event({"type": "serial_error", "message": f"串口连接异常断开: {err_msg}"})
                self.on_event({"type": "serial_closed", "unexpected": True, "reason": err_msg})


@dataclass
class ScheduledCommand:
    """Single scheduled/preset command entry for periodic or sequential execution."""

    name: str
    command: str
    is_hex: bool = False
    line_ending: str = "\\r\\n"
    interval_ms: int = 1000
    repeat_limit: int = 0  # 0 = unlimited
    enabled: bool = True

    # Runtime counters
    sent_count: int = 0
    last_sent_at: str = "-"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "command": self.command,
            "is_hex": self.is_hex,
            "line_ending": self.line_ending,
            "interval_ms": self.interval_ms,
            "repeat_limit": self.repeat_limit,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ScheduledCommand":
        try:
            interval = max(10, int(data.get("interval_ms", 1000)))
        except (TypeError, ValueError):
            interval = 1000
        try:
            limit = max(0, int(data.get("repeat_limit", 0)))
        except (TypeError, ValueError):
            limit = 0
        ending = str(data.get("line_ending", "\\r\\n"))
        if ending not in LINE_ENDING_MAP:
            ending = "\\r\\n"
        return cls(
            name=str(data.get("name", "")),
            command=str(data.get("command", "")),
            is_hex=bool(data.get("is_hex", False)),
            line_ending=ending,
            interval_ms=interval,
            repeat_limit=limit,
            enabled=bool(data.get("enabled", True)),
        )


class CommandScheduler:
    """Thread-safe periodic and sequential command scheduler for SerialRunner (or STDIN)."""

    def __init__(
        self,
        send_callback: Callable[[bytes, str], bool],
        on_event: Callable[[dict], None],
        encoding_getter: Callable[[], str] = lambda: "utf-8",
    ) -> None:
        self._send_callback = send_callback
        self._on_event = on_event
        self._encoding_getter = encoding_getter
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.is_running = False
        self.mode = "independent"  # "independent" or "sequential"
        self.total_sent = 0

    def start_single(
        self,
        command: str,
        is_hex: bool,
        line_ending: str,
        interval_ms: int,
        repeat_limit: int = 0,
        send_immediately: bool = True,
    ) -> None:
        item = ScheduledCommand(
            name="快捷定时",
            command=command,
            is_hex=is_hex,
            line_ending=line_ending,
            interval_ms=max(10, interval_ms),
            repeat_limit=max(0, repeat_limit),
            enabled=True,
        )
        self.start_tasks(
            tasks=[item],
            mode="independent",
            seq_rounds=0,
            send_immediately=send_immediately,
            source="single",
        )

    def start_tasks(
        self,
        tasks: list[ScheduledCommand],
        mode: str = "independent",
        seq_rounds: int = 0,
        send_immediately: bool = True,
        source: str = "multi",
    ) -> None:
        self.stop()

        active_tasks = [t for t in tasks if t.enabled]
        if not active_tasks:
            raise ValueError("没有已启用的定时指令")

        enc = self._encoding_getter() or "utf-8"
        compiled: list[tuple[ScheduledCommand, bytes, str]] = []
        for t in active_tasks:
            payload = encode_serial_payload(t.command, t.is_hex, t.line_ending, enc)
            label = f"[HEX] {format_hex_bytes(payload)}" if t.is_hex else t.command
            t.sent_count = 0
            compiled.append((t, payload, label))

        self._stop_event.clear()
        self.mode = mode if mode in ("independent", "sequential") else "independent"
        self.total_sent = 0
        self.is_running = True

        target = self._run_sequential if self.mode == "sequential" else self._run_independent
        self._thread = threading.Thread(
            target=target,
            args=(compiled, max(0, seq_rounds), send_immediately, source),
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            was_running = self.is_running
            self._stop_event.set()
            th = self._thread
        if th is not None and threading.current_thread() is not th:
            th.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self.is_running = False
        if was_running:
            self._on_event({"type": "schedule_stopped", "total_sent": self.total_sent})

    def _emit_tick(self, source: str, task: ScheduledCommand) -> None:
        self._on_event({
            "type": "schedule_tick",
            "source": source,
            "name": task.name,
            "sent_count": task.sent_count,
            "total_sent": self.total_sent,
        })

    def _run_independent(
        self,
        compiled: list[tuple[ScheduledCommand, bytes, str]],
        _seq_rounds: int,
        send_immediately: bool,
        source: str,
    ) -> None:
        now = time.monotonic()
        next_due: list[float] = [
            now if send_immediately else (now + max(10, t.interval_ms) / 1000.0)
            for t, _, _ in compiled
        ]
        done_flags = [False] * len(compiled)

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                any_remaining = False
                soonest = now + 0.5

                for idx, (task, payload, label) in enumerate(compiled):
                    if done_flags[idx]:
                        continue
                    any_remaining = True
                    if now >= next_due[idx]:
                        if not self._send_callback(payload, label):
                            return
                        task.sent_count += 1
                        task.last_sent_at = time.strftime("%H:%M:%S")
                        self.total_sent += 1
                        self._emit_tick(source, task)

                        if task.repeat_limit > 0 and task.sent_count >= task.repeat_limit:
                            done_flags[idx] = True
                            continue

                        next_due[idx] = now + (max(10, task.interval_ms) / 1000.0)

                    if not done_flags[idx]:
                        soonest = min(soonest, next_due[idx])

                if not any_remaining or all(done_flags):
                    break

                wait_sec = max(0.002, min(0.2, soonest - time.monotonic()))
                self._stop_event.wait(wait_sec)
        finally:
            completed = not self._stop_event.is_set()
            self.is_running = False
            if completed:
                self._on_event({
                    "type": "schedule_done",
                    "source": source,
                    "total_sent": self.total_sent,
                })

    def _run_sequential(
        self,
        compiled: list[tuple[ScheduledCommand, bytes, str]],
        seq_rounds: int,
        send_immediately: bool,
        source: str,
    ) -> None:
        round_idx = 0
        try:
            if not send_immediately and compiled:
                first_wait = max(10, compiled[0][0].interval_ms) / 1000.0
                if self._stop_event.wait(first_wait):
                    return

            while not self._stop_event.is_set():
                round_idx += 1
                for task, payload, label in compiled:
                    if self._stop_event.is_set():
                        return
                    if not self._send_callback(payload, label):
                        return
                    task.sent_count += 1
                    task.last_sent_at = time.strftime("%H:%M:%S")
                    self.total_sent += 1
                    self._emit_tick(source, task)

                    wait_sec = max(10, task.interval_ms) / 1000.0
                    if self._stop_event.wait(wait_sec):
                        return

                if seq_rounds > 0 and round_idx >= seq_rounds:
                    break
        finally:
            completed = not self._stop_event.is_set()
            self.is_running = False
            if completed:
                self._on_event({
                    "type": "schedule_done",
                    "source": source,
                    "total_sent": self.total_sent,
                })
