"""Zero-dependency Windows desktop notification engine for StressTerm.

Uses Win32 Shell_NotifyIconW (NIF_INFO) via ctypes to render native Windows 10/11
system toast popups without any third-party packages or console window flashes.
Includes severity filtering, per-event cooldown throttling, and clean tray icon lifecycle.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import os
import queue
import re
import sys
import threading
import time
from typing import Any, Callable, Optional


# Rule names treated as severe anomalies by default
SEVERE_ANOMALY_RULES: frozenset[str] = frozenset(
    {
        "CRASH",
        "EXIT_CODE",
        "EXCEPTION",
        "FATAL",
        "CRITICAL",
        "PANIC",
        "SERIAL_ERR",
        "致命/异常",
    }
)

_SEVERE_TEXT_RE = re.compile(
    r"\b(CRITICAL|FATAL|PANIC|CRASH|ANR|Segmentation fault|core dumped|Traceback \(most recent call last\))\b|致命",
    re.IGNORECASE,
)


def is_severe_anomaly(rule_name: str, text: str = "") -> bool:
    """Return True when an anomaly rule or message indicates a severe failure."""
    norm_rule = str(rule_name or "").strip()
    if norm_rule in SEVERE_ANOMALY_RULES or norm_rule.upper() in SEVERE_ANOMALY_RULES:
        return True
    if text and _SEVERE_TEXT_RE.search(text):
        return True
    return False


@dataclass
class NotificationConfig:
    """User-configurable desktop popup notification settings."""

    enabled: bool = True
    notify_script: bool = True
    notify_serial: bool = True
    on_task_done: bool = True
    min_task_duration_sec: int = 30
    on_severe_anomaly: bool = True
    on_serial_disconnect: bool = True
    cooldown_sec: float = 15.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "notify_script": bool(self.notify_script),
            "notify_serial": bool(self.notify_serial),
            "on_task_done": bool(self.on_task_done),
            "min_task_duration_sec": max(0, int(self.min_task_duration_sec)),
            "on_severe_anomaly": bool(self.on_severe_anomaly),
            "on_serial_disconnect": bool(self.on_serial_disconnect),
            "cooldown_sec": max(0.0, float(self.cooldown_sec)),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "NotificationConfig":
        if not isinstance(data, dict):
            return cls()
        try:
            min_dur = max(0, int(data.get("min_task_duration_sec", 30)))
        except (TypeError, ValueError):
            min_dur = 30
        try:
            cooldown = max(0.0, float(data.get("cooldown_sec", 15.0)))
        except (TypeError, ValueError):
            cooldown = 15.0
        return cls(
            enabled=bool(data.get("enabled", True)),
            notify_script=bool(data.get("notify_script", True)),
            notify_serial=bool(data.get("notify_serial", True)),
            on_task_done=bool(data.get("on_task_done", True)),
            min_task_duration_sec=min_dur,
            on_severe_anomaly=bool(data.get("on_severe_anomaly", True)),
            on_serial_disconnect=bool(data.get("on_serial_disconnect", True)),
            cooldown_sec=cooldown,
        )


# ---------------- Win32 Shell_NotifyIconW Native Backend ---------------- #

_NIM_ADD = 0x00000000
_NIM_MODIFY = 0x00000001
_NIM_DELETE = 0x00000002

_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004
_NIF_INFO = 0x00000010

_NIIF_INFO = 0x00000001
_NIIF_WARNING = 0x00000002
_NIIF_ERROR = 0x00000003

_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_IDI_APPLICATION = 32512
_HWND_MESSAGE = wintypes.HWND(-3)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _truncate_text(text: str, max_chars: int) -> str:
    clean = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max(1, max_chars - 1)] + "…"


class _Win32TrayToastBackend:
    """Dedicated background worker managing a hidden Win32 tray icon for native toasts."""

    IDLE_CLEANUP_SEC = 8.0

    def __init__(self, icon_path: str = "", app_tip: str = "StressTerm") -> None:
        self.icon_path = icon_path
        self.app_tip = _truncate_text(app_tip, 120)
        self._queue: queue.Queue[Optional[tuple[str, str, str]]] = queue.Queue()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._icon_uid = (os.getpid() & 0xFFFF) + 0x2000

    def send(self, title: str, message: str, severity: str = "info") -> bool:
        if sys.platform != "win32" or self._closed:
            return False
        with self._lock:
            if self._closed:
                return False
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._worker_loop,
                    name="StressTermWin32Notifier",
                    daemon=True,
                )
                self._thread.start()
        self._queue.put((title, message, severity))
        return True

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            th = self._thread
        self._queue.put(None)
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=1.0)

    def _worker_loop(self) -> None:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32

        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        hwnd: Optional[int] = None
        hicon: Optional[int] = None
        owns_icon = False
        icon_added = False

        def ensure_resources() -> bool:
            nonlocal hwnd, hicon, owns_icon
            if not hwnd:
                hwnd = user32.CreateWindowExW(
                    0, "STATIC", "StressTermNotifyHost", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, None, None
                )
            if not hwnd:
                return False
            if not hicon:
                if self.icon_path and os.path.exists(self.icon_path):
                    loaded = user32.LoadImageW(None, self.icon_path, _IMAGE_ICON, 32, 32, _LR_LOADFROMFILE)
                    if loaded:
                        hicon = loaded
                        owns_icon = True
                if not hicon:
                    hicon = user32.LoadIconW(None, ctypes.cast(_IDI_APPLICATION, wintypes.LPCWSTR))
                    owns_icon = False
            return True

        def remove_icon() -> None:
            nonlocal icon_added
            if icon_added and hwnd:
                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = self._icon_uid
                try:
                    shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
                icon_added = False

        def cleanup_all() -> None:
            nonlocal hwnd, hicon, owns_icon
            remove_icon()
            if owns_icon and hicon:
                try:
                    user32.DestroyIcon(hicon)
                except Exception:
                    pass
                hicon = None
                owns_icon = False
            if hwnd:
                try:
                    user32.DestroyWindow(hwnd)
                except Exception:
                    pass
                hwnd = None

        try:
            while True:
                timeout = self.IDLE_CLEANUP_SEC if icon_added else 30.0
                try:
                    item = self._queue.get(timeout=timeout)
                except queue.Empty:
                    if icon_added:
                        remove_icon()
                    if self._closed:
                        break
                    continue

                if item is None:
                    break

                title, message, severity = item
                if not ensure_resources():
                    continue

                info_flag = _NIIF_INFO
                if severity == "error":
                    info_flag = _NIIF_ERROR
                elif severity == "warning":
                    info_flag = _NIIF_WARNING

                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = self._icon_uid
                nid.uFlags = _NIF_ICON | _NIF_TIP | _NIF_INFO
                nid.hIcon = hicon
                nid.szTip = self.app_tip
                nid.szInfoTitle = _truncate_text(title, 63)
                nid.szInfo = _truncate_text(message, 255)
                nid.dwInfoFlags = info_flag
                nid.uTimeoutOrVersion = 6000

                op = _NIM_MODIFY if icon_added else _NIM_ADD
                ok = bool(shell32.Shell_NotifyIconW(op, ctypes.byref(nid)))
                if not ok and op == _NIM_MODIFY:
                    ok = bool(shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)))
                if ok:
                    icon_added = True
        finally:
            cleanup_all()


class DesktopNotifier:
    """High-level notification dispatcher with policy checks and cooldown throttling."""

    def __init__(
        self,
        config: Optional[NotificationConfig] = None,
        icon_path: str = "",
        backend: Optional[Callable[[str, str, str], bool]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or NotificationConfig()
        self._clock = clock
        self._lock = threading.Lock()
        self._last_sent: dict[str, float] = {}
        self._native_backend: Optional[_Win32TrayToastBackend] = None
        if backend is not None:
            self._backend = backend
        else:
            self._native_backend = _Win32TrayToastBackend(icon_path=icon_path)
            self._backend = self._native_backend.send

    def update_config(self, data: dict[str, Any]) -> NotificationConfig:
        with self._lock:
            merged = self.config.to_dict()
            if isinstance(data, dict):
                merged.update(data)
            self.config = NotificationConfig.from_dict(merged)
            return self.config

    def _can_fire(self, dedupe_key: str, respect_cooldown: bool = True) -> bool:
        if not self.config.enabled:
            return False
        if not respect_cooldown or not dedupe_key:
            return True
        now = self._clock()
        last = self._last_sent.get(dedupe_key)
        if last is not None and (now - last) < self.config.cooldown_sec:
            return False
        self._last_sent[dedupe_key] = now
        return True

    def notify(
        self,
        title: str,
        message: str,
        severity: str = "info",
        dedupe_key: str = "",
        respect_cooldown: bool = True,
        bypass_enabled: bool = False,
    ) -> bool:
        with self._lock:
            if not bypass_enabled and not self._can_fire(dedupe_key, respect_cooldown=respect_cooldown):
                return False
            if bypass_enabled and dedupe_key and respect_cooldown:
                self._last_sent[dedupe_key] = self._clock()
            backend = self._backend
        try:
            return bool(backend(title, message, severity))
        except Exception:
            return False

    def notify_task_finished(
        self,
        elapsed_sec: float,
        elapsed_str: str,
        repeat_total: int,
        anomaly_count: int,
        command: str = "",
    ) -> bool:
        with self._lock:
            cfg = self.config
            if not cfg.enabled or not cfg.notify_script or not cfg.on_task_done:
                return False
            if elapsed_sec < cfg.min_task_duration_sec:
                return False
        severity = "warning" if anomaly_count > 0 else "info"
        round_part = f"共 {repeat_total} 轮 · " if repeat_total > 1 else ""
        cmd_part = f" · {_truncate_text(command, 60)}" if command else ""
        title = "StressTerm · 压测任务已完成"
        body = f"耗时 {elapsed_str} · {round_part}异常 {anomaly_count} 条{cmd_part}"
        return self.notify(title, body, severity=severity, dedupe_key="task_done", respect_cooldown=False)

    def notify_severe_anomaly(self, mode: str, rule_name: str, line_no: int, text: str) -> bool:
        if not is_severe_anomaly(rule_name, text):
            return False
        with self._lock:
            cfg = self.config
            mode_allowed = cfg.notify_serial if mode == "serial" else cfg.notify_script
            if not cfg.enabled or not mode_allowed or not cfg.on_severe_anomaly:
                return False
        mode_label = "串口" if mode == "serial" else "脚本"
        title = f"StressTerm · 严重异常 [{rule_name}]"
        body = f"[{mode_label}] #{line_no}: {_truncate_text(text, 160)}"
        return self.notify(
            title,
            body,
            severity="error",
            dedupe_key=f"anomaly:{mode}:{rule_name}",
            respect_cooldown=True,
        )

    def notify_serial_disconnected(self, port: str) -> bool:
        with self._lock:
            cfg = self.config
            if not cfg.enabled or not cfg.notify_serial or not cfg.on_serial_disconnect:
                return False
        port_label = port or "当前串口"
        title = "StressTerm · 串口意外断开"
        body = f"设备 {port_label} 连接已异常中断，请检查线缆或供电状态。"
        return self.notify(
            title,
            body,
            severity="warning",
            dedupe_key=f"serial_disconnect:{port_label}",
            respect_cooldown=True,
        )

    def send_test(self) -> bool:
        return self.notify(
            "StressTerm · 系统弹窗测试",
            "桌面通知工作正常：长任务完成、命中严重异常或串口意外断开时将在此提醒。",
            severity="info",
            dedupe_key="",
            respect_cooldown=False,
            bypass_enabled=True,
        )

    def shutdown(self) -> None:
        if self._native_backend is not None:
            self._native_backend.shutdown()
