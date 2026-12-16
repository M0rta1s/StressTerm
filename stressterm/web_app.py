"""Native WebView2 desktop bridge for StressTerm.

Preserves 100% of StressTerm's battle-tested Python core engines
(ProcessRunner, SerialRunner, CommandScheduler, AnomalyDetector, WatchRule,
DiskLogStore, FilterConfig) while powering a modern Apple/Claude-grade HTML/CSS UI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import queue
import sys
import threading
import time
from typing import Any, Optional

from stressterm import __version__
from stressterm.engine import (
    DEFAULT_MAX_LOG_MB,
    AnomalyDetector,
    AnomalyRule,
    DiskLogStore,
    FilterConfig,
    LogEntry,
    ProcessRunner,
    WatchRule,
    default_anomaly_rules,
    format_duration,
    now_timestamp,
    parse_progress,
    strip_ansi,
)
from stressterm.serial_utils import (
    COMMON_BAUDRATES,
    CommandScheduler,
    ScheduledCommand,
    SerialConfig,
    SerialRunner,
    encode_serial_payload,
    extract_port_device,
    list_serial_ports,
)


def _app_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(".")


def _resource_path(rel_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel_path)


DEFAULT_CONFIG_FILE = os.path.join(_app_base_dir(), "stressterm_config.json")
DEFAULT_SESSION_DIR = os.path.join(_app_base_dir(), ".stressterm_session")


@dataclass
class _WebModeState:
    mode: str
    anomaly_detector: AnomalyDetector
    filter_config: FilterConfig
    log_store: DiskLogStore
    watch_rules: list[WatchRule] = field(default_factory=list)
    log_entries: list[LogEntry] = field(default_factory=list)
    anomaly_entries: list[LogEntry] = field(default_factory=list)
    next_line_no: int = 1
    current_run_pct: float = 0.0
    overall_pct: float = 0.0
    progress_detail: str = "等待启动"
    status: str = "idle"  # idle | running | paused | done | error
    started_at: float = 0.0
    elapsed_offset: float = 0.0
    run_idx: int = 1
    repeat_total: int = 1
    pending_logs: list[dict[str, Any]] = field(default_factory=list)
    pending_anomalies: list[dict[str, Any]] = field(default_factory=list)
    version_seq: int = 0


class StressTermWebBridge:
    """JS-callable API exposed via pywebview."""

    MAX_MEM_LINES = 6000

    def __init__(
        self,
        initial_cmd: str = "",
        initial_cwd: str = "",
        initial_mode: str = "",
        initial_port: str = "",
        initial_theme: str = "",
        config_path: Optional[str] = DEFAULT_CONFIG_FILE,
        session_dir: str = DEFAULT_SESSION_DIR,
    ) -> None:
        self._lock = threading.RLock()
        self._window: Any = None
        self.config_path = config_path
        self.session_dir = os.path.abspath(session_dir)
        os.makedirs(self.session_dir, exist_ok=True)

        self.theme = initial_theme or "apple"
        self.active_mode = initial_mode if initial_mode in ("script", "serial") else "script"
        self.command = initial_cmd or "python demo_stress_test.py"
        self.cwd = initial_cwd or os.getcwd()
        self.repeat = 1
        self.max_log_size_mb = DEFAULT_MAX_LOG_MB
        self.auto_pause_on_exit = True
        self.auto_save_serial_log = True

        self.serial_port = initial_port or ""
        self.serial_baud = 115200
        self.serial_bytesize = 8
        self.serial_parity = "N"
        self.serial_stopbits = 1.0
        self.serial_hex_display = False
        self.serial_show_tx = True

        tag = f"web_{os.getpid()}_{id(self)}"
        max_bytes = self.max_log_size_mb * 1024 * 1024
        self._workspaces: dict[str, _WebModeState] = {
            "script": _WebModeState(
                mode="script",
                anomaly_detector=AnomalyDetector(),
                filter_config=FilterConfig(),
                log_store=DiskLogStore(os.path.join(self.session_dir, f"logstore_script_{tag}"), max_bytes=max_bytes),
                progress_detail="等待启动脚本",
            ),
            "serial": _WebModeState(
                mode="serial",
                anomaly_detector=AnomalyDetector(),
                filter_config=FilterConfig(),
                log_store=DiskLogStore(os.path.join(self.session_dir, f"logstore_serial_{tag}"), max_bytes=max_bytes),
                progress_detail="等待打开串口",
            ),
        }

        self._init_default_watches()
        self._load_config()
        if initial_cmd:
            self.command = initial_cmd
        if initial_cwd:
            self.cwd = initial_cwd
        if initial_mode in ("script", "serial"):
            self.active_mode = initial_mode
        if initial_port:
            self.serial_port = initial_port
        if initial_theme in ("apple", "claude", "obsidian"):
            self.theme = initial_theme

        self.runner = ProcessRunner(
            on_event=lambda ev: self._on_engine_event("script", ev),
            session_dir=self.session_dir,
            max_stream_bytes=max_bytes,
        )
        self.serial_runner = SerialRunner(
            on_event=lambda ev: self._on_engine_event("serial", ev),
        )
        self.scheduler = CommandScheduler(
            send_callback=self._scheduled_send_cb,
            on_event=lambda ev: self._on_engine_event("serial", ev),
        )

    def bind_window(self, window: Any) -> None:
        self._window = window

    def _init_default_watches(self) -> None:
        self._workspaces["script"].watch_rules = [
            WatchRule(name="延迟(ms)", pattern="latency", is_regex=False, threshold=">150"),
            WatchRule(name="QPS", pattern="qps", is_regex=False, threshold=""),
            WatchRule(name="温度(C)", pattern="temp", is_regex=False, threshold=">85"),
        ]
        self._workspaces["serial"].watch_rules = [
            WatchRule(name="温度(C)", pattern="temp", is_regex=False, threshold=">85"),
            WatchRule(name="电压(mV)", pattern="volt", is_regex=False, threshold=""),
            WatchRule(name="RSSI", pattern="rssi", is_regex=False, threshold=""),
        ]
        for ws in self._workspaces.values():
            for w in ws.watch_rules:
                w.compile()

    def _load_config(self) -> None:
        if not self.config_path or not os.path.exists(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("theme") in ("apple", "claude", "obsidian"):
                self.theme = data["theme"]
            if data.get("active_mode") in ("script", "serial"):
                self.active_mode = data["active_mode"]
            if data.get("command"):
                self.command = str(data["command"])
            if data.get("cwd"):
                self.cwd = str(data["cwd"])
            if data.get("repeat"):
                self.repeat = max(1, int(data["repeat"]))
            if data.get("max_log_size_mb"):
                self.max_log_size_mb = max(1, int(data["max_log_size_mb"]))
            if isinstance(data.get("anomaly_rules"), list):
                self._workspaces["script"].anomaly_detector.set_rules(
                    [AnomalyRule.from_dict(x) for x in data["anomaly_rules"]]
                )
            if isinstance(data.get("watch_rules"), list):
                rules = [WatchRule.from_dict(x) for x in data["watch_rules"]]
                for w in rules:
                    w.compile()
                self._workspaces["script"].watch_rules = rules
            sdata = data.get("serial")
            if isinstance(sdata, dict):
                if sdata.get("port"):
                    self.serial_port = str(sdata["port"])
                if sdata.get("baudrate"):
                    self.serial_baud = int(sdata["baudrate"])
        except Exception:
            pass

    def _save_config(self) -> None:
        if not self.config_path:
            return
        try:
            ws_s = self._workspaces["script"]
            payload = {
                "version": __version__,
                "theme": self.theme,
                "active_mode": self.active_mode,
                "command": self.command,
                "cwd": self.cwd,
                "repeat": str(self.repeat),
                "max_log_size_mb": self.max_log_size_mb,
                "anomaly_rules": [r.to_dict() for r in ws_s.anomaly_detector.rules],
                "watch_rules": [w.to_dict() for w in ws_s.watch_rules],
                "serial": {
                    "port": extract_port_device(self.serial_port),
                    "baudrate": str(self.serial_baud),
                },
            }
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _serialize_entry(self, entry: LogEntry) -> dict[str, Any]:
        return {
            "line_no": entry.line_no,
            "timestamp": entry.timestamp,
            "stream": entry.stream,
            "text": entry.text,
            "is_anomaly": entry.is_anomaly,
            "anomaly_rule": entry.anomaly_rule,
            "matched_watches": list(entry.matched_watches),
        }

    def _serialize_watch(self, w: WatchRule) -> dict[str, Any]:
        avg_val = (w.sum_val / w.num_count) if w.num_count > 0 else None
        return {
            "name": w.name,
            "pattern": w.pattern,
            "is_regex": w.is_regex,
            "threshold": w.threshold,
            "hits": w.hits,
            "latest": w.latest_raw,
            "min": round(w.min_val, 2) if w.min_val is not None else None,
            "max": round(w.max_val, 2) if w.max_val is not None else None,
            "avg": round(avg_val, 2) if avg_val is not None else None,
            "alert": w.alert_active,
            "history": list(w.history)[-20:],
        }

    def _append_line(self, mode: str, stream: str, raw_text: str, force_anomaly: str = "") -> None:
        clean = strip_ansi(raw_text).rstrip("\r\n")
        with self._lock:
            ws = self._workspaces[mode]
            line_no = ws.next_line_no
            ws.next_line_no += 1

            is_anom, rule_name = ws.anomaly_detector.check(clean, stream)
            if force_anomaly:
                is_anom = True
                rule_name = force_anomaly

            matched_watches: list[str] = []
            for w in ws.watch_rules:
                if w.enabled and w.process_line(clean, line_no):
                    matched_watches.append(w.name)

            prog = parse_progress(clean)
            if prog is not None:
                if isinstance(prog, tuple):
                    pct = float(prog[0])
                    detail_txt = str(prog[2]) if len(prog) >= 3 and isinstance(prog[2], str) else ""
                else:
                    pct = float(prog)
                    detail_txt = ""
                ws.current_run_pct = pct
                done_runs = max(0, ws.run_idx - 1)
                ws.overall_pct = min(100.0, ((done_runs + ws.current_run_pct / 100.0) / max(1, ws.repeat_total)) * 100.0)
                if detail_txt:
                    ws.progress_detail = detail_txt

            entry = LogEntry(
                line_no=line_no,
                timestamp=now_timestamp(),
                stream=stream,
                text=clean,
                is_anomaly=is_anom,
                anomaly_rule=rule_name,
                matched_watches=matched_watches,
            )
            ws.log_store.append(f"[{entry.timestamp}] #{entry.line_no} {entry.text}")
            ws.log_entries.append(entry)
            if len(ws.log_entries) > self.MAX_MEM_LINES:
                del ws.log_entries[: len(ws.log_entries) - self.MAX_MEM_LINES]

            ser = self._serialize_entry(entry)
            ws.pending_logs.append(ser)
            if is_anom:
                ws.anomaly_entries.append(entry)
                if len(ws.anomaly_entries) > 2000:
                    del ws.anomaly_entries[: len(ws.anomaly_entries) - 2000]
                ws.pending_anomalies.append(ser)

    def _on_engine_event(self, mode: str, ev: dict[str, Any]) -> None:
        kind = ev.get("type", "")
        with self._lock:
            ws = self._workspaces[mode]
            if kind == "line":
                self._append_line(mode, ev.get("stream", "stdout"), ev.get("text", ""))
            elif kind == "run_start":
                ws.run_idx = int(ev.get("run_idx", ev.get("run_index", 1)))
                ws.repeat_total = int(ev.get("repeat_count", 1))
                ws.current_run_pct = 0.0
                ws.status = "running"
                if ws.started_at == 0.0:
                    ws.started_at = time.monotonic()
                ws.progress_detail = f"第 {ws.run_idx} / {ws.repeat_total} 轮运行中"
                self._append_line(mode, "system", f"开始第 {ws.run_idx}/{ws.repeat_total} 轮执行: {self.command}")
            elif kind == "run_exit":
                rc = ev.get("returncode", 0)
                if rc not in (0, None):
                    self._append_line(mode, "stderr", f"进程异常退出 (EXIT_CODE={rc})", force_anomaly="EXIT_CODE")
                else:
                    ws.current_run_pct = 100.0
                    ws.overall_pct = min(100.0, (ws.run_idx / max(1, ws.repeat_total)) * 100.0)
            elif kind == "finished":
                if ws.started_at > 0:
                    ws.elapsed_offset += time.monotonic() - ws.started_at
                    ws.started_at = 0.0
                ws.status = "done"
                ws.overall_pct = 100.0 if not ev.get("stopped") else ws.overall_pct
                ws.progress_detail = "已停止" if ev.get("stopped") else "全部轮次执行完成"
                self._append_line(mode, "system", ws.progress_detail)
            elif kind == "error":
                ws.status = "error"
                self._append_line(mode, "stderr", str(ev.get("message", "执行出错")), force_anomaly="ERROR")
            elif kind == "serial_open":
                ws.status = "running"
                ws.started_at = time.monotonic()
                ws.elapsed_offset = 0.0
                ws.progress_detail = f"已连接 {ev.get('port', '')} @ {ev.get('baudrate', '')}"
                self._append_line(mode, "system", ws.progress_detail)
            elif kind == "serial_close":
                if ws.started_at > 0:
                    ws.elapsed_offset += time.monotonic() - ws.started_at
                    ws.started_at = 0.0
                ws.status = "idle"
                ws.progress_detail = "串口已关闭"
                self._append_line(mode, "system", ws.progress_detail)
            elif kind == "serial_error":
                ws.status = "error"
                self._append_line(mode, "stderr", str(ev.get("message", "串口错误")), force_anomaly="SERIAL_ERR")

    def _scheduled_send_cb(self, payload: bytes, label: str) -> bool:
        return self.serial_runner.send_bytes(payload, display_label=label)

    # ---------------- JS API METHODS ---------------- #

    @staticmethod
    def _format_ports() -> list[str]:
        result: list[str] = []
        for p in list_serial_ports():
            if isinstance(p, str):
                result.append(p)
            else:
                desc = getattr(p, "description", "") or ""
                dev = getattr(p, "device", str(p))
                result.append(f"{dev} - {desc}" if desc and desc != dev else dev)
        return result

    def get_init_state(self) -> dict[str, Any]:
        with self._lock:
            ports = self._format_ports()
            return {
                "version": __version__,
                "theme": self.theme,
                "active_mode": self.active_mode,
                "command": self.command,
                "cwd": self.cwd,
                "repeat": self.repeat,
                "max_log_size_mb": self.max_log_size_mb,
                "serial_port": self.serial_port or (ports[0] if ports else ""),
                "serial_baud": self.serial_baud,
                "serial_ports": ports,
                "baudrates": list(COMMON_BAUDRATES),
                "script": self._snapshot_mode("script", full=True),
                "serial": self._snapshot_mode("serial", full=True),
            }

    def _snapshot_mode(self, mode: str, full: bool = False) -> dict[str, Any]:
        ws = self._workspaces[mode]
        elapsed = ws.elapsed_offset + (time.monotonic() - ws.started_at if ws.started_at > 0 and ws.status == "running" else 0.0)
        eta_str = "--:--:--"
        if ws.status == "running" and 1.0 <= ws.overall_pct < 99.9 and elapsed > 0.5:
            rem = elapsed * (100.0 - ws.overall_pct) / ws.overall_pct
            eta_str = format_duration(rem).split(".")[0]
        if full:
            logs = [self._serialize_entry(e) for e in ws.log_entries]
            anoms = [self._serialize_entry(e) for e in ws.anomaly_entries]
            ws.pending_logs.clear()
            ws.pending_anomalies.clear()
        else:
            logs = list(ws.pending_logs)
            anoms = list(ws.pending_anomalies)
            ws.pending_logs.clear()
            ws.pending_anomalies.clear()

        return {
            "status": ws.status,
            "elapsed": format_duration(elapsed),
            "pct": round(ws.overall_pct, 1),
            "detail": ws.progress_detail,
            "eta": eta_str,
            "used_bytes": ws.log_store.total_bytes,
            "max_bytes": ws.log_store.max_bytes,
            "total_lines": len(ws.log_entries),
            "anomaly_count": len(ws.anomaly_entries),
            "logs": logs,
            "anomalies": anoms,
            "watches": [self._serialize_watch(w) for w in ws.watch_rules],
            "anomaly_rules": [r.to_dict() for r in ws.anomaly_detector.rules],
        }

    def poll(self) -> dict[str, Any]:
        with self._lock:
            return {
                "script": self._snapshot_mode("script", full=False),
                "serial": self._snapshot_mode("serial", full=False),
            }

    def set_theme(self, theme: str) -> dict[str, Any]:
        if theme in ("apple", "claude", "obsidian"):
            self.theme = theme
            self._save_config()
        return {"ok": True, "theme": self.theme}

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode in ("script", "serial"):
            self.active_mode = mode
            self._save_config()
        return {"ok": True, "active_mode": self.active_mode}

    def start_script(self, command: str, cwd: str, repeat: int) -> dict[str, Any]:
        with self._lock:
            self.command = command.strip()
            self.cwd = cwd.strip() or os.getcwd()
            self.repeat = max(1, int(repeat or 1))
            self._save_config()
            ws = self._workspaces["script"]
            if ws.status == "paused":
                if self.runner.resume():
                    ws.status = "running"
                    ws.started_at = time.monotonic()
                    ws.progress_detail = f"第 {ws.run_idx} / {ws.repeat_total} 轮恢复运行"
                    self._append_line("script", "system", "已恢复暂停中的压测进程")
                    return {"ok": True}
            ws.elapsed_offset = 0.0
            ws.started_at = time.monotonic()
            ws.current_run_pct = 0.0
            ws.overall_pct = 0.0
            ws.status = "running"
            self.runner.start(self.command, repeat_count=self.repeat, cwd=self.cwd)
            return {"ok": True}

    def pause_script(self) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces["script"]
            if ws.status == "running":
                self.runner.pause(detach=False)
                if ws.started_at > 0:
                    ws.elapsed_offset += time.monotonic() - ws.started_at
                    ws.started_at = 0.0
                ws.status = "paused"
                ws.progress_detail = "已挂起暂停（可随时继续）"
                self._append_line("script", "system", "进程树已挂起暂停")
            return {"ok": True}

    def stop_script(self) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces["script"]
            self.runner.stop()
            if ws.started_at > 0:
                ws.elapsed_offset += time.monotonic() - ws.started_at
                ws.started_at = 0.0
            ws.status = "idle"
            ws.progress_detail = "已停止"
            return {"ok": True}

    def send_stdin(self, text: str) -> dict[str, Any]:
        ok = self.runner.send_stdin(text)
        if ok:
            self._append_line("script", "tx", f"STDIN › {text}")
        return {"ok": ok}

    def refresh_ports(self) -> list[str]:
        return self._format_ports()

    def toggle_serial(self, port: str, baud: int, hex_display: bool) -> dict[str, Any]:
        with self._lock:
            if self.serial_runner.is_connected:
                self.scheduler.stop()
                self.serial_runner.close()
                return {"ok": True, "connected": False}
            dev = extract_port_device(port)
            if not dev or "未检测到" in port:
                self._append_line("serial", "stderr", "请先选择有效的串口设备", force_anomaly="SERIAL_ERR")
                return {"ok": False, "connected": False, "error": "请选择有效的串口设备"}
            self.serial_port = port
            self.serial_baud = int(baud or 115200)
            self.serial_hex_display = bool(hex_display)
            self._save_config()
            cfg = SerialConfig(
                port=dev,
                baudrate=self.serial_baud,
                bytesize=self.serial_bytesize,
                parity=self.serial_parity,
                stopbits=self.serial_stopbits,
            )
            try:
                self.serial_runner.open(cfg, hex_display=self.serial_hex_display, show_tx=True)
                return {"ok": True, "connected": True}
            except Exception as exc:
                self._append_line("serial", "stderr", f"打开串口失败: {exc}", force_anomaly="SERIAL_ERR")
                return {"ok": False, "connected": False, "error": str(exc)}

    def send_serial(self, text: str, is_hex: bool = False, ending: str = "CRLF") -> dict[str, Any]:
        try:
            payload = encode_serial_payload(text, is_hex=is_hex, line_ending=ending)
            ok = self.serial_runner.send_bytes(payload, display_label=text)
            return {"ok": ok}
        except Exception as exc:
            self._append_line("serial", "stderr", f"发送失败: {exc}", force_anomaly="TX_ERR")
            return {"ok": False, "error": str(exc)}

    def clear_logs(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            ws.log_entries.clear()
            ws.pending_logs.clear()
            ws.log_store.clear()
            return {"ok": True}

    def clear_anomalies(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            ws.anomaly_entries.clear()
            ws.pending_anomalies.clear()
            return {"ok": True}

    def add_watch(self, mode: str, pattern: str, name: str, threshold: str, is_regex: bool) -> dict[str, Any]:
        pat = pattern.strip()
        if not pat:
            return {"ok": False, "error": "请输入监控词条"}
        w = WatchRule(
            name=(name.strip() or pat),
            pattern=pat,
            is_regex=bool(is_regex),
            threshold=threshold.strip(),
        )
        w.compile()
        with self._lock:
            ws = self._workspaces[mode]
            ws.watch_rules.append(w)
            self._save_config()
            return {"ok": True, "watches": [self._serialize_watch(x) for x in ws.watch_rules]}

    def delete_watch(self, mode: str, idx: int) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            if 0 <= idx < len(ws.watch_rules):
                ws.watch_rules.pop(idx)
                self._save_config()
            return {"ok": True, "watches": [self._serialize_watch(x) for x in ws.watch_rules]}

    def reset_watches(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            for w in ws.watch_rules:
                w.reset_stats()
            return {"ok": True, "watches": [self._serialize_watch(x) for x in ws.watch_rules]}

    def save_anomaly_rules(self, mode: str, rules: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            ws.anomaly_detector.set_rules([AnomalyRule.from_dict(r) for r in rules])
            self._save_config()
            return {"ok": True, "anomaly_rules": [r.to_dict() for r in ws.anomaly_detector.rules]}

    def browse_file(self) -> str:
        if self._window is None:
            return ""
        import webview

        res = self._window.create_file_dialog(webview.FileDialog.OPEN, directory=self.cwd)
        if res and len(res) > 0:
            chosen = res[0]
            if chosen.lower().endswith(".py"):
                return f'python "{chosen}"'
            return f'"{chosen}"'
        return ""

    def browse_folder(self) -> str:
        if self._window is None:
            return ""
        import webview

        res = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=self.cwd)
        if res and len(res) > 0:
            self.cwd = res[0]
            return res[0]
        return ""

    def export_report(self, mode: str) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False}
        import webview

        res = self._window.create_file_dialog(
            webview.FileDialog.SAVE,
            directory=self.cwd,
            save_filename=f"stressterm_{mode}_report.txt",
        )
        if not res:
            return {"ok": False}
        out_path = res if isinstance(res, str) else res[0]
        with self._lock:
            ws = self._workspaces[mode]
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(f"=== StressTerm V{__version__} Report ({mode.upper()}) ===\n")
                f.write(f"Anomalies: {len(ws.anomaly_entries)} | Total Logs: {len(ws.log_entries)}\n\n")
                f.write("--- WATCH METRICS ---\n")
                for w in ws.watch_rules:
                    f.write(f"{w.name}: latest={w.latest_raw}, hits={w.hits}, min={w.min_val}, max={w.max_val}\n")
                f.write("\n--- ANOMALIES ---\n")
                for e in ws.anomaly_entries:
                    f.write(f"[{e.timestamp}] #{e.line_no} [{e.anomaly_rule}] {e.text}\n")
                f.write("\n--- FULL LOGS ---\n")
                for chunk in ws.log_store.iter_text_chunks():
                    f.write(chunk)
        self._append_line(mode, "system", f"报告已导出: {out_path}")
        return {"ok": True, "path": out_path}

    def shutdown(self) -> None:
        self._save_config()
        try:
            self.scheduler.stop()
            self.serial_runner.close()
            self.runner.stop()
        except Exception:
            pass
        for ws in self._workspaces.values():
            try:
                ws.log_store.close(cleanup=True)
            except Exception:
                pass


def run_web_app(
    initial_cmd: str = "",
    initial_cwd: str = "",
    autorun: bool = False,
    initial_mode: str = "",
    initial_port: str = "",
    initial_theme: str = "",
) -> None:
    import webview

    bridge = StressTermWebBridge(
        initial_cmd=initial_cmd,
        initial_cwd=initial_cwd,
        initial_mode=initial_mode,
        initial_port=initial_port,
        initial_theme=initial_theme,
    )
    ui_html = _resource_path(os.path.join("stressterm", "web_ui", "index.html"))
    window = webview.create_window(
        title=f"StressTerm · 自动化脚本与串口压测终端",
        url=ui_html,
        js_api=bridge,
        width=1440,
        height=880,
        min_size=(1120, 680),
        background_color="#eef0f5",
    )
    bridge.bind_window(window)
    window.events.closed += lambda: bridge.shutdown()
    if autorun and bridge.active_mode == "script" and bridge.command:
        window.events.loaded += lambda: bridge.start_script(bridge.command, bridge.cwd, bridge.repeat)
    webview.start(gui="edgechromium", debug=False)
