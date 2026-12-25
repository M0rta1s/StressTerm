"""Native WebView2 desktop bridge for StressTerm.

Preserves 100% of StressTerm's battle-tested Python core engines
(ProcessRunner, SerialRunner, CommandScheduler, AnomalyDetector, WatchRule,
DiskLogStore, FilterConfig) while powering a modern Apple/Claude-grade HTML/CSS UI.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import base64
import json
import os
import queue
import re
import sys
import threading
import time
from typing import Any, Optional
import webbrowser

from stressterm import __version__
from stressterm.dual_stream import DualStreamCoordinator, ExpectResult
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
    evaluate_threshold,
    format_duration,
    now_timestamp,
    now_timestamp_ms,
    parse_progress,
    strip_ansi,
)
from stressterm.mcp_server import LocalMCPServer, MCPConfig
from stressterm.notify_utils import DesktopNotifier, NotificationConfig
from stressterm.run_history import (
    RunHistoryStore,
    build_run_summary,
    cluster_anomalies,
    diff_runs,
    export_interactive_html_report,
    summarize_watch_rules,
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


def _load_brand_icon_data_uri() -> str:
    icon_path = _resource_path(os.path.join("assets", "stressterm.png"))
    try:
        with open(icon_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:
        return ""


DEFAULT_CONFIG_FILE = os.path.join(_app_base_dir(), "stressterm_config.json")
DEFAULT_SESSION_DIR = os.path.join(_app_base_dir(), ".stressterm_session")
GITHUB_REPO_URL = "https://github.com/sekior11/StressTerm"


@dataclass
class _WebModeState:
    mode: str
    anomaly_detector: AnomalyDetector
    filter_config: FilterConfig
    log_store: DiskLogStore
    watch_rules: list[WatchRule] = field(default_factory=list)
    log_entries: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=6000))
    anomaly_entries: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=2000))
    next_line_no: int = 1
    current_run_pct: float = 0.0
    overall_pct: float = 0.0
    progress_detail: str = "等待启动"
    status: str = "idle"  # idle | running | paused | done | error
    started_at: float = 0.0
    elapsed_offset: float = 0.0
    run_started_at: float = 0.0
    run_elapsed_offset: float = 0.0
    run_idx: int = 1
    repeat_total: int = 1
    step_current: Optional[int] = None
    step_total: Optional[int] = None
    pending_logs: deque[dict[str, Any]] = field(default_factory=deque)
    pending_anomalies: deque[dict[str, Any]] = field(default_factory=deque)
    watch_rev: int = 0
    last_pushed_watch_rev: int = -1
    last_pushed_meta: tuple[Any, ...] = ()
    version_seq: int = 0


class StressTermWebBridge:
    """JS-callable API exposed via pywebview."""

    MAX_MEM_LINES = 6000
    PUSH_INTERVAL_S = 0.010  # Up to ~90-100Hz push so 60Hz/120Hz rAF never misses a VSync frame
    MAX_PUSH_BATCH = 400
    MAX_PENDING_LOGS = 6000
    MAX_CMD_HISTORY = 30

    def __init__(
        self,
        initial_cmd: str = "",
        initial_cwd: str = "",
        initial_mode: str = "",
        initial_port: str = "",
        initial_theme: str = "",
        config_path: Optional[str] = DEFAULT_CONFIG_FILE,
        session_dir: str = DEFAULT_SESSION_DIR,
        notifier: Optional[DesktopNotifier] = None,
        history_dir: Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._serial_rx_cond = threading.Condition(self._lock)
        self._window: Any = None
        self._push_wakeup = threading.Event()
        self._push_stop = threading.Event()
        self._push_thread: Optional[threading.Thread] = None
        self._last_pushed_sched_sig: tuple[Any, ...] = ()
        self.config_path = config_path
        self.session_dir = os.path.abspath(session_dir)
        os.makedirs(self.session_dir, exist_ok=True)

        self.theme = initial_theme or "apple"
        self.active_mode = initial_mode if initial_mode in ("script", "serial", "dual") else "script"
        self.command = initial_cmd or "python demo_stress_test.py"
        self.cwd = initial_cwd or os.getcwd()
        self.repeat = 1
        self.version_tag: str = ""
        self.active_profile_name: str = ""
        self.command_history: list[str] = []
        self.task_profiles: list[dict[str, Any]] = []
        self.max_log_size_mb = DEFAULT_MAX_LOG_MB
        self.auto_pause_on_exit = True
        self.auto_save_serial_log = True

        self.serial_port = initial_port or ""
        self.serial_baud = 115200
        self.serial_bytesize = 8
        self.serial_parity = "None"
        self.serial_stopbits = "1"
        self.serial_encoding = "utf-8"
        self.serial_ending = "\\r\\n"
        self.serial_dtr = True
        self.serial_rts = True
        self.serial_hex_display = False
        self.serial_show_tx = True
        self.scheduled_commands: list[ScheduledCommand] = []
        self._sched_source = ""
        self._sched_mode = "independent"
        self._sched_seq_rounds = 0
        self._brand_icon_uri = _load_brand_icon_data_uri()
        self.notifier = notifier or DesktopNotifier(icon_path=_resource_path(os.path.join("assets", "stressterm.ico")))
        if history_dir:
            resolved_history_dir = history_dir
        elif config_path:
            resolved_history_dir = os.path.join(os.path.dirname(os.path.abspath(config_path)), "run_history")
        else:
            resolved_history_dir = os.path.join(self.session_dir, "run_history")
        self.history_store = RunHistoryStore(resolved_history_dir)
        self._history_rev: int = 0
        self._last_pushed_history_rev: int = -1
        self.dual = DualStreamCoordinator()
        self._last_pushed_dual_rev: int = -1
        self._script_runs_completed: int = 0
        self._script_runs_passed: int = 0
        self._script_run_expect_failed_start: int = 0
        self.mcp_server = LocalMCPServer(tool_dispatcher=self._dispatch_mcp_tool, config=MCPConfig(enabled=False))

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
        if initial_mode in ("script", "serial", "dual"):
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
            encoding_getter=lambda: self.serial_encoding,
        )
        # Only auto-start local MCP server if explicitly enabled in user config
        if self.mcp_server.config.enabled:
            self.mcp_server.start()

    def bind_window(self, window: Any) -> None:
        self._window = window

    def _notify_dirty(self) -> None:
        self._push_wakeup.set()

    def start_push_stream(self) -> dict[str, Any]:
        """Enable 60Hz event-driven push from Python to WebView2."""
        with self._lock:
            if self._window is None:
                return {"ok": True, "push": False}
            if self._push_thread is not None and self._push_thread.is_alive():
                self._push_wakeup.set()
                return {"ok": True, "push": True}
            self._push_stop.clear()
            self._push_thread = threading.Thread(
                target=self._push_loop,
                name="StressTermWebPush",
                daemon=True,
            )
            self._push_thread.start()
            self._push_wakeup.set()
            return {"ok": True, "push": True}

    def stop_push_stream(self) -> None:
        self._push_stop.set()
        self._push_wakeup.set()
        th = self._push_thread
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=0.5)
        self._push_thread = None

    def _push_loop(self) -> None:
        last_push = 0.0
        while not self._push_stop.is_set():
            any_running = (
                self._workspaces["script"].status == "running"
                or self._workspaces["serial"].status == "running"
            )
            wait_s = 0.05 if any_running else 0.25
            self._push_wakeup.wait(timeout=wait_s)
            if self._push_stop.is_set():
                break
            self._push_wakeup.clear()

            # Leading-edge immediate push + ~10ms pacing using time.sleep
            # (Windows Event.wait rounds up to ~31ms, whereas time.sleep uses high-res waitable timers)
            now = time.monotonic()
            rem = self.PUSH_INTERVAL_S - (now - last_push)
            if rem > 0.001:
                time.sleep(rem)
                if self._push_stop.is_set():
                    break
                self._push_wakeup.clear()

            payload = self._build_push_delta()
            if payload is None:
                continue

            win = self._window
            if win is None or self._push_stop.is_set():
                break

            last_push = time.monotonic()
            try:
                encoded = json.dumps(payload, separators=(",", ":"))
                win.run_js(f"window.__stresstermPush&&window.__stresstermPush({encoded})")
            except Exception:
                if self._push_stop.is_set():
                    break
                time.sleep(0.05)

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
            if data.get("active_mode") in ("script", "serial", "dual"):
                self.active_mode = data["active_mode"]
            if data.get("version_tag") is not None:
                self.version_tag = str(data.get("version_tag", "")).strip()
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
            if isinstance(data.get("command_history"), list):
                seen_cmds: set[str] = set()
                hist: list[str] = []
                for item in data["command_history"]:
                    cmd_s = str(item).strip()
                    if cmd_s and cmd_s not in seen_cmds:
                        seen_cmds.add(cmd_s)
                        hist.append(cmd_s)
                        if len(hist) >= self.MAX_CMD_HISTORY:
                            break
                self.command_history = hist
            if isinstance(data.get("task_profiles"), list):
                profiles: list[dict[str, Any]] = []
                for p in data["task_profiles"]:
                    if isinstance(p, dict) and str(p.get("name", "")).strip():
                        profiles.append(
                            {
                                "name": str(p["name"]).strip(),
                                "command": str(p.get("command", "")),
                                "cwd": str(p.get("cwd", "")),
                                "repeat": max(1, int(p.get("repeat", 1) or 1)),
                                "watch_rules": list(p.get("watch_rules", [])) if isinstance(p.get("watch_rules"), list) else [],
                                "anomaly_rules": list(p.get("anomaly_rules", [])) if isinstance(p.get("anomaly_rules"), list) else [],
                            }
                        )
                self.task_profiles = profiles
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
                if sdata.get("encoding"):
                    enc = str(sdata["encoding"]).lower()
                    if enc in ("utf-8", "gbk", "ascii", "latin-1"):
                        self.serial_encoding = enc
                if sdata.get("line_ending") is not None:
                    self.serial_ending = str(sdata["line_ending"])
                if "dtr" in sdata:
                    self.serial_dtr = bool(sdata["dtr"])
                if "rts" in sdata:
                    self.serial_rts = bool(sdata["rts"])
                if sdata.get("schedule_mode") in ("independent", "sequential"):
                    self._sched_mode = str(sdata["schedule_mode"])
                if sdata.get("schedule_seq_rounds") is not None:
                    self._sched_seq_rounds = max(0, int(sdata["schedule_seq_rounds"]))
                if isinstance(sdata.get("scheduled_commands"), list):
                    self.scheduled_commands = [
                        ScheduledCommand.from_dict(x)
                        for x in sdata["scheduled_commands"]
                        if isinstance(x, dict)
                    ]
                if isinstance(sdata.get("watch_rules"), list):
                    s_rules = [WatchRule.from_dict(x) for x in sdata["watch_rules"] if isinstance(x, dict)]
                    for w in s_rules:
                        w.compile()
                    self._workspaces["serial"].watch_rules = s_rules
            if isinstance(data.get("notifications"), dict):
                self.notifier.update_config(data["notifications"])
            if isinstance(data.get("dual"), dict):
                self.dual.load_config_dict(data["dual"])
            if isinstance(data.get("mcp"), dict):
                self.mcp_server.config = MCPConfig.from_dict(data["mcp"])
        except Exception:
            pass

    def _save_config(self) -> None:
        if not self.config_path:
            return
        try:
            ws_s = self._workspaces["script"]
            ws_ser = self._workspaces["serial"]
            payload = {
                "version": __version__,
                "theme": self.theme,
                "active_mode": self.active_mode,
                "command": self.command,
                "cwd": self.cwd,
                "repeat": str(self.repeat),
                "version_tag": self.version_tag,
                "command_history": list(self.command_history[: self.MAX_CMD_HISTORY]),
                "task_profiles": list(self.task_profiles),
                "max_log_size_mb": self.max_log_size_mb,
                "notifications": self.notifier.config.to_dict(),
                "dual": self.dual.to_config_dict(),
                "mcp": self.mcp_server.config.to_dict(),
                "anomaly_rules": [r.to_dict() for r in ws_s.anomaly_detector.rules],
                "watch_rules": [w.to_dict() for w in ws_s.watch_rules],
                "serial": {
                    "port": extract_port_device(self.serial_port),
                    "baudrate": str(self.serial_baud),
                    "encoding": self.serial_encoding,
                    "line_ending": self.serial_ending,
                    "dtr": self.serial_dtr,
                    "rts": self.serial_rts,
                    "schedule_mode": self._sched_mode,
                    "schedule_seq_rounds": self._sched_seq_rounds,
                    "scheduled_commands": [t.to_dict() for t in self.scheduled_commands],
                    "watch_rules": [w.to_dict() for w in ws_ser.watch_rules],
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
            "ts_ms": entry.ts_ms,
            "stream": entry.stream,
            "text": entry.text,
            "is_anomaly": entry.is_anomaly,
            "anomaly_rule": entry.anomaly_rule,
            "matched_watches": list(entry.matched_watches),
        }

    def _serialize_watch(self, w: WatchRule) -> dict[str, Any]:
        avg_val = (w.sum_val / w.num_count) if w.num_count > 0 else None
        pcts = w.percentiles()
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
            "p50": round(pcts["p50"], 2) if pcts["p50"] is not None else None,
            "p95": round(pcts["p95"], 2) if pcts["p95"] is not None else None,
            "p99": round(pcts["p99"], 2) if pcts["p99"] is not None else None,
            "alert": w.alert_active,
            "last_line_no": w.last_line_no,
            "history": list(w.history)[-120:],
        }

    def _handle_expect_results(self, results: list[ExpectResult]) -> None:
        for res in results:
            if not res.passed:
                msg = f"[跨通道断言失败] {res.rule_name}: {res.detail} (触发 {res.trigger_channel.upper()} #{res.trigger_line_no})"
                self._append_line(
                    res.expect_channel,
                    "stderr",
                    msg,
                    force_anomaly="CROSS_EXPECT_FAIL",
                    _skip_expect=True,
                )

    def _poll_expect_timeouts(self) -> None:
        expired = self.dual.check_timeouts()
        if expired:
            self._handle_expect_results(expired)

    def _append_line(
        self,
        mode: str,
        stream: str,
        raw_text: str,
        force_anomaly: str = "",
        _skip_expect: bool = False,
        _ts_ms_override: Optional[int] = None,
    ) -> LogEntry:
        clean = strip_ansi(raw_text).rstrip("\r\n")
        ts_str, ts_ms = now_timestamp_ms()
        if _ts_ms_override is not None:
            ts_ms = int(_ts_ms_override)
        expect_results: list[ExpectResult] = []
        with self._lock:
            ws = self._workspaces[mode]
            line_no = ws.next_line_no
            ws.next_line_no += 1

            is_anom, rule_name = ws.anomaly_detector.check(clean, stream)
            if force_anomaly:
                is_anom = True
                rule_name = force_anomaly

            matched_watches: list[str] = []
            if stream != "system":
                for w in ws.watch_rules:
                    if w.enabled and w.process_line(clean, line_no):
                        matched_watches.append(w.name)
                if matched_watches:
                    ws.watch_rev += 1

                prog = parse_progress(clean)
                if prog is not None:
                    cur, total, raw_pct = prog
                    pct = max(0.0, min(100.0, float(raw_pct)))
                    ws.current_run_pct = pct
                    # Script progress tracks single-run execution progress directly, not repeat count
                    ws.overall_pct = pct
                    ws.step_current = cur
                    ws.step_total = total
                    if mode == "script":
                        round_tag = f" · 第 {ws.run_idx}/{ws.repeat_total} 轮" if ws.repeat_total > 1 else ""
                        if cur is not None and total is not None:
                            ws.progress_detail = f"单次进度 {cur} / {total}{round_tag}"
                        else:
                            ws.progress_detail = f"单次进度 {pct:.1f}%{round_tag}"
                    else:
                        if cur is not None and total is not None:
                            ws.progress_detail = f"串口进度 {cur} / {total}"
                        else:
                            ws.progress_detail = f"串口进度 {pct:.1f}%"

            entry = LogEntry(
                line_no=line_no,
                timestamp=ts_str,
                ts_ms=ts_ms,
                stream=stream,
                text=clean,
                is_anomaly=is_anom,
                anomaly_rule=rule_name,
                matched_watches=matched_watches,
            )
            ws.log_store.append(f"[{entry.timestamp}] #{entry.line_no} {entry.text}")
            ws.log_entries.append(entry)

            ser = self._serialize_entry(entry)
            if len(ws.pending_logs) >= self.MAX_PENDING_LOGS:
                ws.pending_logs.popleft()
            ws.pending_logs.append(ser)
            should_notify_anom = False
            if is_anom:
                ws.anomaly_entries.append(entry)
                if len(ws.pending_anomalies) >= 2000:
                    ws.pending_anomalies.popleft()
                ws.pending_anomalies.append(ser)
                if stream != "system" or force_anomaly in ("EXIT_CODE", "CROSS_EXPECT_FAIL"):
                    should_notify_anom = True
            if not _skip_expect:
                expect_results = self.dual.on_log(mode, entry)
            if mode == "serial":
                self._serial_rx_cond.notify_all()
        if expect_results:
            self._handle_expect_results(expect_results)
        self._notify_dirty()
        if should_notify_anom:
            self.notifier.notify_severe_anomaly(mode, rule_name, line_no, clean)
        return entry

    def _on_engine_event(self, mode: str, ev: dict[str, Any]) -> None:
        kind = ev.get("type", "")
        notify_finished: Optional[tuple[float, str, int, int, str]] = None
        notify_serial_disc: Optional[str] = None
        with self._lock:
            ws = self._workspaces[mode]
            if kind == "line":
                self._append_line(mode, ev.get("stream", "stdout"), ev.get("text", ""))
            elif kind == "run_start":
                ws.run_idx = int(ev.get("run_idx", ev.get("run_index", 1)))
                ws.repeat_total = int(ev.get("repeat_count", 1))
                ws.current_run_pct = 0.0
                ws.overall_pct = 0.0
                ws.step_current = None
                ws.step_total = None
                ws.status = "running"
                now_mono = time.monotonic()
                if ws.started_at == 0.0:
                    ws.started_at = now_mono
                ws.run_started_at = now_mono
                ws.run_elapsed_offset = 0.0
                ws.progress_detail = (
                    "脚本执行中..." if ws.repeat_total <= 1 else f"单次执行中 · 第 {ws.run_idx}/{ws.repeat_total} 轮"
                )
                self._append_line(mode, "system", f"开始第 {ws.run_idx}/{ws.repeat_total} 轮执行: {self.command}")
            elif kind in ("run_end", "run_exit"):
                rc = ev.get("returncode", 0)
                if mode == "script":
                    self._script_runs_completed += 1
                    cur_exp_fail = int(self.dual.summary().get("failed", 0))
                    round_expect_ok = cur_exp_fail == self._script_run_expect_failed_start
                    self._script_run_expect_failed_start = cur_exp_fail
                    if rc in (0, None) and round_expect_ok:
                        self._script_runs_passed += 1
                if rc not in (0, None):
                    self._append_line(mode, "stderr", f"进程异常退出 (EXIT_CODE={rc})", force_anomaly="EXIT_CODE")
                else:
                    ws.current_run_pct = 100.0
                    ws.overall_pct = 100.0
                    if ws.step_current is None:
                        round_tag = f" · 第 {ws.run_idx}/{ws.repeat_total} 轮" if ws.repeat_total > 1 else ""
                        ws.progress_detail = f"单次执行完成{round_tag}"
            elif kind == "finished":
                now_mono = time.monotonic()
                if ws.started_at > 0:
                    ws.elapsed_offset += now_mono - ws.started_at
                    ws.started_at = 0.0
                if ws.run_started_at > 0:
                    ws.run_elapsed_offset += now_mono - ws.run_started_at
                    ws.run_started_at = 0.0
                ws.status = "done"
                stopped = bool(ev.get("stopped", False))
                last_rc = int(ev.get("returncode", 0) or 0)
                ws.overall_pct = 100.0 if not stopped else ws.overall_pct
                if stopped:
                    ws.progress_detail = "已停止"
                elif ws.step_current is not None and ws.step_total is not None:
                    round_tag = f"（共 {ws.repeat_total} 轮）" if ws.repeat_total > 1 else ""
                    ws.progress_detail = f"执行完成 · {ws.step_current}/{ws.step_total}{round_tag}"
                else:
                    ws.progress_detail = "执行完成" if ws.repeat_total <= 1 else f"全部 {ws.repeat_total} 轮执行完成"
                self._append_line(mode, "system", ws.progress_detail)
                if mode == "script":
                    self._persist_run_summary_locked(
                        mode="dual" if (self.active_mode == "dual" or self.serial_runner.is_connected) else "script",
                        stopped=stopped,
                        returncode=last_rc,
                    )
                if not stopped:
                    elapsed_fmt = format_duration(ws.elapsed_offset).split(".")[0]
                    notify_finished = (ws.elapsed_offset, elapsed_fmt, ws.repeat_total, len(ws.anomaly_entries), self.command)
            elif kind == "error":
                ws.status = "error"
                self._append_line(mode, "stderr", str(ev.get("message", "执行出错")), force_anomaly="ERROR")
            elif kind in ("serial_opened", "serial_open"):
                cfg = ev.get("config") or {}
                port = cfg.get("port") or ev.get("port") or extract_port_device(self.serial_port)
                baud = cfg.get("baudrate") or ev.get("baudrate") or self.serial_baud
                ws.status = "running"
                ws.started_at = time.monotonic()
                ws.elapsed_offset = 0.0
                ws.progress_detail = f"已连接 {port} @ {baud}"
                self._append_line(mode, "system", ws.progress_detail)
            elif kind in ("serial_closed", "serial_close"):
                if ws.started_at > 0:
                    ws.elapsed_offset += time.monotonic() - ws.started_at
                    ws.started_at = 0.0
                unexpected = bool(ev.get("unexpected", False))
                if unexpected and self.scheduler.is_running:
                    self.scheduler.stop()
                ws.status = "error" if unexpected else "idle"
                ws.progress_detail = "串口连接异常断开" if unexpected else "串口已关闭"
                if not unexpected:
                    self._append_line(mode, "system", ws.progress_detail)
                else:
                    notify_serial_disc = extract_port_device(self.serial_port) or self.serial_port
            elif kind == "serial_garbled_hint":
                self._append_line(mode, "system", str(ev.get("message", "")))
            elif kind == "serial_error":
                ws.status = "error"
                self._append_line(mode, "stderr", str(ev.get("message", "串口错误")), force_anomaly="SERIAL_ERR")
            elif kind == "schedule_done":
                self._sched_source = ""
                self._append_line(mode, "system", f"定时发送任务已完成，共发送 {ev.get('total_sent', 0)} 次")
            elif kind == "schedule_stopped":
                self._sched_source = ""
                self._append_line(mode, "system", f"定时发送已停止（累计发送 {ev.get('total_sent', 0)} 次）")
        self._notify_dirty()
        if notify_finished is not None:
            self.notifier.notify_task_finished(*notify_finished)
        if notify_serial_disc is not None:
            self.notifier.notify_serial_disconnected(notify_serial_disc)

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

    def _serialize_scheduler(self) -> dict[str, Any]:
        return {
            "running": bool(self.scheduler.is_running),
            "source": self._sched_source if self.scheduler.is_running else "",
            "mode": self._sched_mode,
            "seq_rounds": self._sched_seq_rounds,
            "total_sent": int(self.scheduler.total_sent),
            "rx_bytes": int(self.serial_runner.rx_bytes),
            "tx_bytes": int(self.serial_runner.tx_bytes),
            "tasks": [
                {
                    **t.to_dict(),
                    "sent_count": int(t.sent_count),
                    "last_sent_at": str(t.last_sent_at),
                }
                for t in self.scheduled_commands
            ],
        }

    def get_init_state(self) -> dict[str, Any]:
        with self._lock:
            ports = self._format_ports()
            self._last_pushed_dual_rev = self.dual.rev
            self._last_pushed_history_rev = self._history_rev
            return {
                "version": __version__,
                "brand_icon": self._brand_icon_uri,
                "theme": self.theme,
                "active_mode": self.active_mode,
                "command": self.command,
                "cwd": self.cwd,
                "repeat": self.repeat,
                "version_tag": self.version_tag,
                "command_history": list(self.command_history),
                "task_profiles": list(self.task_profiles),
                "max_log_size_mb": self.max_log_size_mb,
                "notifications": self.notifier.config.to_dict(),
                "dual": self.dual.summary(),
                "history_count": len(self.history_store.list_runs(limit=200)),
                "mcp": self.mcp_server.status(),
                "serial_port": self.serial_port or (ports[0] if ports else ""),
                "serial_baud": self.serial_baud,
                "serial_encoding": self.serial_encoding,
                "serial_ending": self.serial_ending,
                "serial_dtr": self.serial_dtr,
                "serial_rts": self.serial_rts,
                "serial_ports": ports,
                "baudrates": list(COMMON_BAUDRATES),
                "script": self._snapshot_mode("script", full=True),
                "serial": self._snapshot_mode("serial", full=True),
            }

    def _snapshot_mode(self, mode: str, full: bool = False) -> dict[str, Any]:
        ws = self._workspaces[mode]
        now_mono = time.monotonic()
        elapsed = ws.elapsed_offset + (now_mono - ws.started_at if ws.started_at > 0 and ws.status == "running" else 0.0)
        run_elapsed = ws.run_elapsed_offset + (
            now_mono - ws.run_started_at if ws.run_started_at > 0 and ws.status == "running" else 0.0
        )
        eta_base = run_elapsed if mode == "script" and run_elapsed > 0 else elapsed
        eta_str = "--:--:--"
        if ws.status == "running" and 1.0 <= ws.overall_pct < 99.9 and eta_base > 0.5:
            rem = eta_base * (100.0 - ws.overall_pct) / ws.overall_pct
            eta_str = format_duration(rem).split(".")[0]
        if full:
            logs = [self._serialize_entry(e) for e in ws.log_entries]
            anoms = [self._serialize_entry(e) for e in ws.anomaly_entries]
            ws.pending_logs.clear()
            ws.pending_anomalies.clear()
            ws.last_pushed_watch_rev = ws.watch_rev
        else:
            logs = list(ws.pending_logs)
            anoms = list(ws.pending_anomalies)
            ws.pending_logs.clear()
            ws.pending_anomalies.clear()

        snap = {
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
        }
        if full:
            snap["anomaly_rules"] = [r.to_dict() for r in ws.anomaly_detector.rules]
        if mode == "serial":
            snap["scheduler"] = self._serialize_scheduler()
        return snap

    def _build_push_delta(self) -> Optional[dict[str, Any]]:
        """Build a minimal incremental delta for 60Hz push; returns None if nothing changed."""
        self._poll_expect_timeouts()
        with self._lock:
            now_mono = time.monotonic()
            delta: dict[str, Any] = {}
            more_pending = False

            for mode in ("script", "serial"):
                ws = self._workspaces[mode]
                elapsed = ws.elapsed_offset + (
                    now_mono - ws.started_at if ws.started_at > 0 and ws.status == "running" else 0.0
                )
                run_elapsed = ws.run_elapsed_offset + (
                    now_mono - ws.run_started_at if ws.run_started_at > 0 and ws.status == "running" else 0.0
                )
                eta_base = run_elapsed if mode == "script" and run_elapsed > 0 else elapsed
                eta_str = "--:--:--"
                if ws.status == "running" and 1.0 <= ws.overall_pct < 99.9 and eta_base > 0.5:
                    rem = eta_base * (100.0 - ws.overall_pct) / ws.overall_pct
                    eta_str = format_duration(rem).split(".")[0]

                elapsed_str = format_duration(elapsed)
                pct_val = round(ws.overall_pct, 1)
                used_b = ws.log_store.total_bytes
                max_b = ws.log_store.max_bytes
                total_lines = len(ws.log_entries)
                anom_count = len(ws.anomaly_entries)

                logs: list[dict[str, Any]] = []
                if ws.pending_logs:
                    n = min(len(ws.pending_logs), self.MAX_PUSH_BATCH)
                    logs = [ws.pending_logs.popleft() for _ in range(n)]
                    if ws.pending_logs:
                        more_pending = True

                anoms: list[dict[str, Any]] = []
                if ws.pending_anomalies:
                    n_a = min(len(ws.pending_anomalies), 100)
                    anoms = [ws.pending_anomalies.popleft() for _ in range(n_a)]
                    if ws.pending_anomalies:
                        more_pending = True

                meta_sig = (ws.status, elapsed_str, pct_val, ws.progress_detail, eta_str, used_b, max_b, total_lines, anom_count)
                meta_changed = meta_sig != ws.last_pushed_meta
                watches_changed = ws.watch_rev != ws.last_pushed_watch_rev

                sched_changed = False
                sched_payload = None
                if mode == "serial":
                    sched_sig = (
                        bool(self.scheduler.is_running),
                        self._sched_source if self.scheduler.is_running else "",
                        self._sched_mode,
                        self._sched_seq_rounds,
                        int(self.scheduler.total_sent),
                        int(self.serial_runner.rx_bytes),
                        int(self.serial_runner.tx_bytes),
                        len(self.scheduled_commands),
                    )
                    if sched_sig != self._last_pushed_sched_sig:
                        sched_changed = True
                        self._last_pushed_sched_sig = sched_sig
                        sched_payload = self._serialize_scheduler()

                if not (logs or anoms or meta_changed or watches_changed or sched_changed):
                    continue

                ws.last_pushed_meta = meta_sig
                mode_delta: dict[str, Any] = {
                    "status": ws.status,
                    "elapsed": elapsed_str,
                    "pct": pct_val,
                    "detail": ws.progress_detail,
                    "eta": eta_str,
                    "used_bytes": used_b,
                    "max_bytes": max_b,
                    "total_lines": total_lines,
                    "anomaly_count": anom_count,
                }
                if logs:
                    mode_delta["logs"] = logs
                if anoms:
                    mode_delta["anomalies"] = anoms
                if watches_changed:
                    ws.last_pushed_watch_rev = ws.watch_rev
                    mode_delta["watches"] = [self._serialize_watch(w) for w in ws.watch_rules]
                if sched_payload is not None:
                    mode_delta["scheduler"] = sched_payload
                delta[mode] = mode_delta

            if self.dual.rev != self._last_pushed_dual_rev:
                self._last_pushed_dual_rev = self.dual.rev
                delta["dual"] = self.dual.summary()
            if self._history_rev != self._last_pushed_history_rev:
                self._last_pushed_history_rev = self._history_rev
                delta["history_count"] = len(self.history_store.list_runs(limit=200))

            if more_pending:
                self._push_wakeup.set()
            return delta if delta else None

    def poll(self) -> dict[str, Any]:
        self._poll_expect_timeouts()
        with self._lock:
            return {
                "script": self._snapshot_mode("script", full=False),
                "serial": self._snapshot_mode("serial", full=False),
                "dual": self.dual.summary(),
                "history_count": len(self.history_store.list_runs(limit=200)),
            }

    def set_theme(self, theme: str) -> dict[str, Any]:
        if theme in ("apple", "claude", "obsidian"):
            self.theme = theme
            self._save_config()
        return {"ok": True, "theme": self.theme}

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode in ("script", "serial", "dual"):
            self.active_mode = mode
            self._save_config()
        return {"ok": True, "active_mode": self.active_mode}

    def set_version_tag(self, tag: str) -> dict[str, Any]:
        with self._lock:
            self.version_tag = str(tag or "").strip()
            self._save_config()
            return {"ok": True, "version_tag": self.version_tag}

    def open_github_repo(self) -> dict[str, Any]:
        try:
            webbrowser.open(GITHUB_REPO_URL)
            return {"ok": True, "url": GITHUB_REPO_URL}
        except Exception as exc:
            return {"ok": False, "url": GITHUB_REPO_URL, "error": str(exc)}

    def update_notification_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self.notifier.update_config(settings if isinstance(settings, dict) else {})
            self._save_config()
            return {"ok": True, "notifications": cfg.to_dict()}

    def test_notification(self) -> dict[str, Any]:
        ok = self.notifier.send_test()
        return {"ok": bool(ok)}

    def _record_command_history(self, cmd: str) -> None:
        c = cmd.strip()
        if not c:
            return
        self.command_history = [c] + [x for x in self.command_history if x != c]
        if len(self.command_history) > self.MAX_CMD_HISTORY:
            self.command_history = self.command_history[: self.MAX_CMD_HISTORY]

    def save_profile(self, name: str, command: str, cwd: str, repeat: int) -> dict[str, Any]:
        pname = str(name or "").strip()
        if not pname:
            return {"ok": False, "error": "请输入预设名称"}
        cmd = str(command or "").strip()
        if not cmd:
            return {"ok": False, "error": "命令不能为空"}
        with self._lock:
            ws = self._workspaces["script"]
            entry = {
                "name": pname,
                "command": cmd,
                "cwd": str(cwd or "").strip() or os.getcwd(),
                "repeat": max(1, int(repeat or 1)),
                "watch_rules": [w.to_dict() for w in ws.watch_rules],
                "anomaly_rules": [r.to_dict() for r in ws.anomaly_detector.rules],
            }
            replaced = False
            for i, existing in enumerate(self.task_profiles):
                if existing.get("name") == pname:
                    self.task_profiles[i] = entry
                    replaced = True
                    break
            if not replaced:
                self.task_profiles.append(entry)
            self._record_command_history(cmd)
            self._save_config()
            return {
                "ok": True,
                "profile": entry,
                "task_profiles": list(self.task_profiles),
                "command_history": list(self.command_history),
            }

    def apply_profile(self, name: str) -> dict[str, Any]:
        pname = str(name or "").strip()
        with self._lock:
            target = next((p for p in self.task_profiles if p.get("name") == pname), None)
            if target is None:
                return {"ok": False, "error": "未找到该场景预设"}
            self.active_profile_name = pname
            self.command = str(target.get("command", ""))
            self.cwd = str(target.get("cwd", "")) or os.getcwd()
            self.repeat = max(1, int(target.get("repeat", 1) or 1))
            ws = self._workspaces["script"]
            if isinstance(target.get("watch_rules"), list):
                rules = [WatchRule.from_dict(x) for x in target["watch_rules"] if isinstance(x, dict)]
                for w in rules:
                    w.compile()
                ws.watch_rules = rules
                ws.watch_rev += 1
            if isinstance(target.get("anomaly_rules"), list) and target["anomaly_rules"]:
                ws.anomaly_detector.set_rules(
                    [AnomalyRule.from_dict(x) for x in target["anomaly_rules"] if isinstance(x, dict)]
                )
            self._save_config()
            watches = [self._serialize_watch(w) for w in ws.watch_rules]
            anomaly_rules = [r.to_dict() for r in ws.anomaly_detector.rules]
        self._notify_dirty()
        return {
            "ok": True,
            "name": pname,
            "command": self.command,
            "cwd": self.cwd,
            "repeat": self.repeat,
            "watches": watches,
            "anomaly_rules": anomaly_rules,
        }

    def delete_profile(self, name: str) -> dict[str, Any]:
        pname = str(name or "").strip()
        with self._lock:
            before = len(self.task_profiles)
            self.task_profiles = [p for p in self.task_profiles if p.get("name") != pname]
            if len(self.task_profiles) != before:
                self._save_config()
            return {"ok": True, "task_profiles": list(self.task_profiles)}

    def start_script(self, command: str, cwd: str, repeat: int) -> dict[str, Any]:
        with self._lock:
            self.command = command.strip()
            self.cwd = cwd.strip() or os.getcwd()
            self.repeat = max(1, int(repeat or 1))
            self._record_command_history(self.command)
            self._save_config()
            ws = self._workspaces["script"]
            if ws.status == "paused":
                if self.runner.resume():
                    ws.status = "running"
                    now_mono = time.monotonic()
                    ws.started_at = now_mono
                    ws.run_started_at = now_mono
                    ws.progress_detail = (
                        f"单次进度 {ws.step_current} / {ws.step_total}"
                        if (ws.step_current is not None and ws.step_total is not None)
                        else "已恢复运行"
                    )
                    self._append_line("script", "system", "已恢复暂停中的压测进程")
                    return {"ok": True}
            now_mono = time.monotonic()
            ws.elapsed_offset = 0.0
            ws.started_at = now_mono
            ws.run_elapsed_offset = 0.0
            ws.run_started_at = now_mono
            ws.current_run_pct = 0.0
            ws.overall_pct = 0.0
            ws.step_current = None
            ws.step_total = None
            ws.status = "running"
            self._script_runs_completed = 0
            self._script_runs_passed = 0
            self._script_run_expect_failed_start = int(self.dual.summary().get("failed", 0))
            self.runner.start(self.command, repeat_count=self.repeat, cwd=self.cwd)
            return {"ok": True, "command_history": list(self.command_history)}

    def pause_script(self) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces["script"]
            if ws.status == "running":
                self.runner.pause(detach=False)
                now_mono = time.monotonic()
                if ws.started_at > 0:
                    ws.elapsed_offset += now_mono - ws.started_at
                    ws.started_at = 0.0
                if ws.run_started_at > 0:
                    ws.run_elapsed_offset += now_mono - ws.run_started_at
                    ws.run_started_at = 0.0
                ws.status = "paused"
                ws.progress_detail = "已挂起暂停（可随时继续）"
                self._append_line("script", "system", "进程树已挂起暂停")
            return {"ok": True}

    def stop_script(self) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces["script"]
            self.runner.stop()
            now_mono = time.monotonic()
            if ws.started_at > 0:
                ws.elapsed_offset += now_mono - ws.started_at
                ws.started_at = 0.0
            if ws.run_started_at > 0:
                ws.run_elapsed_offset += now_mono - ws.run_started_at
                ws.run_started_at = 0.0
            ws.status = "idle"
            ws.progress_detail = "已停止"
        self._notify_dirty()
        return {"ok": True}

    def send_stdin(self, text: str) -> dict[str, Any]:
        ok = self.runner.send_stdin(text)
        if ok:
            self._append_line("script", "tx", f"STDIN › {text}")
        return {"ok": ok}

    def refresh_ports(self) -> list[str]:
        return self._format_ports()

    def toggle_serial(
        self,
        port: str,
        baud: int,
        hex_display: bool,
        encoding: Optional[str] = None,
        dtr: Optional[bool] = None,
        rts: Optional[bool] = None,
    ) -> dict[str, Any]:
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
            if encoding is not None:
                enc = str(encoding).lower()
                if enc in ("utf-8", "gbk", "ascii", "latin-1"):
                    self.serial_encoding = enc
            if dtr is not None:
                self.serial_dtr = bool(dtr)
            if rts is not None:
                self.serial_rts = bool(rts)
            self._save_config()
            cfg = SerialConfig(
                port=dev,
                baudrate=self.serial_baud,
                bytesize=self.serial_bytesize,
                parity=self.serial_parity,
                stopbits=self.serial_stopbits,
                encoding=self.serial_encoding,
                dtr=self.serial_dtr,
                rts=self.serial_rts,
            )
            try:
                self.serial_runner.open(cfg, hex_display=self.serial_hex_display, show_tx=True)
                return {"ok": True, "connected": True}
            except Exception as exc:
                self._append_line("serial", "stderr", f"打开串口失败: {exc}", force_anomaly="SERIAL_ERR")
                return {"ok": False, "connected": False, "error": str(exc)}

    def send_serial(self, text: str, is_hex: bool = False, ending: str = "\\r\\n") -> dict[str, Any]:
        if not self.serial_runner.is_connected:
            self._append_line("serial", "stderr", "串口未打开，无法发送数据", force_anomaly="TX_ERR")
            return {"ok": False, "error": "串口未打开"}
        try:
            self.serial_ending = str(ending)
            payload = encode_serial_payload(text, is_hex=is_hex, line_ending=ending, encoding=self.serial_encoding)
            label = text if text else f"[{ending}]"
            ok = self.serial_runner.send_bytes(payload, display_label=label)
            if not ok:
                self._append_line("serial", "stderr", "串口发送失败", force_anomaly="TX_ERR")
            return {"ok": ok}
        except Exception as exc:
            self._append_line("serial", "stderr", f"发送失败: {exc}", force_anomaly="TX_ERR")
            return {"ok": False, "error": str(exc)}

    def set_serial_hex(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.serial_hex_display = bool(enabled)
            self.serial_runner.hex_display = self.serial_hex_display
            return {"ok": True, "hex_display": self.serial_hex_display}

    def set_serial_encoding(self, encoding: str) -> dict[str, Any]:
        with self._lock:
            enc = str(encoding or "utf-8").lower()
            if enc in ("utf-8", "gbk", "ascii", "latin-1"):
                self.serial_encoding = enc
                self.serial_runner.config.encoding = enc
                self._save_config()
            return {"ok": True, "encoding": self.serial_encoding}

    def set_serial_dtr(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.serial_dtr = bool(enabled)
            self.serial_runner.set_dtr(self.serial_dtr)
            self._save_config()
            return {"ok": True, "dtr": self.serial_dtr}

    def set_serial_rts(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.serial_rts = bool(enabled)
            self.serial_runner.set_rts(self.serial_rts)
            self._save_config()
            return {"ok": True, "rts": self.serial_rts}

    # ---------------- SERIAL COMMAND SCHEDULER API ---------------- #

    def toggle_single_schedule(
        self,
        command: str,
        is_hex: bool = False,
        ending: str = "\\r\\n",
        interval_ms: int = 1000,
        repeat_limit: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            if self.scheduler.is_running and self._sched_source == "single":
                self.scheduler.stop()
                self._sched_source = ""
                return {"ok": True, "running": False, "scheduler": self._serialize_scheduler()}
            if not self.serial_runner.is_connected:
                self._append_line("serial", "stderr", "请先打开串口再启动定时发送", force_anomaly="TX_ERR")
                return {"ok": False, "error": "请先打开串口", "scheduler": self._serialize_scheduler()}
            try:
                interval = max(10, int(interval_ms or 1000))
                limit = max(0, int(repeat_limit or 0))
                encode_serial_payload(command, is_hex=bool(is_hex), line_ending=ending, encoding=self.serial_encoding)
                self._sched_source = "single"
                self.scheduler.start_single(
                    command=command,
                    is_hex=bool(is_hex),
                    line_ending=ending,
                    interval_ms=interval,
                    repeat_limit=limit,
                    send_immediately=True,
                )
                desc = "无限循环" if limit == 0 else f"共 {limit} 次"
                self._append_line("serial", "system", f"已启动快捷定时发送: 每 {interval} ms 发送一次（{desc}）")
                return {"ok": True, "running": True, "scheduler": self._serialize_scheduler()}
            except Exception as exc:
                self._sched_source = ""
                self._append_line("serial", "stderr", f"定时参数有误: {exc}", force_anomaly="TX_ERR")
                return {"ok": False, "error": str(exc), "scheduler": self._serialize_scheduler()}

    def add_scheduled_command(
        self,
        name: str,
        command: str,
        is_hex: bool = False,
        ending: str = "\\r\\n",
        interval_ms: int = 1000,
        repeat_limit: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                interval = max(10, int(interval_ms or 1000))
                limit = max(0, int(repeat_limit or 0))
                encode_serial_payload(command, is_hex=bool(is_hex), line_ending=ending, encoding=self.serial_encoding)
                item = ScheduledCommand(
                    name=(name or "").strip() or (command.strip()[:20] or f"指令{len(self.scheduled_commands) + 1}"),
                    command=command,
                    is_hex=bool(is_hex),
                    line_ending=ending,
                    interval_ms=interval,
                    repeat_limit=limit,
                    enabled=True,
                )
                self.scheduled_commands.append(item)
                self._save_config()
                return {"ok": True, "scheduler": self._serialize_scheduler()}
            except Exception as exc:
                return {"ok": False, "error": str(exc), "scheduler": self._serialize_scheduler()}

    def toggle_scheduled_command_enabled(self, idx: int, enabled: bool) -> dict[str, Any]:
        with self._lock:
            if 0 <= idx < len(self.scheduled_commands):
                self.scheduled_commands[idx].enabled = bool(enabled)
                self._save_config()
            return {"ok": True, "scheduler": self._serialize_scheduler()}

    def delete_scheduled_command(self, idx: int) -> dict[str, Any]:
        with self._lock:
            if 0 <= idx < len(self.scheduled_commands):
                self.scheduled_commands.pop(idx)
                self._save_config()
            return {"ok": True, "scheduler": self._serialize_scheduler()}

    def clear_scheduled_commands(self) -> dict[str, Any]:
        with self._lock:
            if self.scheduler.is_running and self._sched_source == "multi":
                self.scheduler.stop()
                self._sched_source = ""
            self.scheduled_commands.clear()
            self._save_config()
            return {"ok": True, "scheduler": self._serialize_scheduler()}

    def send_scheduled_command_once(self, idx: int) -> dict[str, Any]:
        with self._lock:
            if not (0 <= idx < len(self.scheduled_commands)):
                return {"ok": False, "error": "指令索引无效"}
            item = self.scheduled_commands[idx]
        return self.send_serial(item.command, is_hex=item.is_hex, ending=item.line_ending)

    def toggle_multi_schedule(self, mode: str = "independent", seq_rounds: int = 0) -> dict[str, Any]:
        with self._lock:
            if self.scheduler.is_running and self._sched_source == "multi":
                self.scheduler.stop()
                self._sched_source = ""
                return {"ok": True, "running": False, "scheduler": self._serialize_scheduler()}
            if not self.serial_runner.is_connected:
                self._append_line("serial", "stderr", "请先打开串口再启动多指令定时", force_anomaly="TX_ERR")
                return {"ok": False, "error": "请先打开串口", "scheduler": self._serialize_scheduler()}
            sched_mode = mode if mode in ("independent", "sequential") else "independent"
            rounds = max(0, int(seq_rounds or 0))
            self._sched_mode = sched_mode
            self._sched_seq_rounds = rounds
            self._save_config()
            enabled_items = [t for t in self.scheduled_commands if t.enabled]
            if not enabled_items:
                self._append_line("serial", "stderr", "没有已启用的多指令定时任务", force_anomaly="TX_ERR")
                return {"ok": False, "error": "没有已启用的定时指令", "scheduler": self._serialize_scheduler()}
            try:
                self._sched_source = "multi"
                self.scheduler.start_tasks(
                    tasks=self.scheduled_commands,
                    mode=sched_mode,
                    seq_rounds=rounds,
                    send_immediately=True,
                    source="multi",
                )
                mode_desc = "独立周期" if sched_mode == "independent" else f"顺序轮询({'无限' if rounds == 0 else f'{rounds}轮'})"
                self._append_line("serial", "system", f"已启动多指令定时（{mode_desc}，启用 {len(enabled_items)} 条）")
                return {"ok": True, "running": True, "scheduler": self._serialize_scheduler()}
            except Exception as exc:
                self._sched_source = ""
                self._append_line("serial", "stderr", f"启动多指令定时失败: {exc}", force_anomaly="TX_ERR")
                return {"ok": False, "error": str(exc), "scheduler": self._serialize_scheduler()}

    def stop_schedule(self) -> dict[str, Any]:
        with self._lock:
            self.scheduler.stop()
            self._sched_source = ""
            return {"ok": True, "running": False, "scheduler": self._serialize_scheduler()}

    def clear_logs(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            ws.log_entries.clear()
            ws.pending_logs.clear()
            ws.log_store.clear()
            ws.last_pushed_meta = ()
        self._notify_dirty()
        return {"ok": True}

    def clear_anomalies(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            ws.anomaly_entries.clear()
            ws.pending_anomalies.clear()
            ws.last_pushed_meta = ()
        self._notify_dirty()
        return {"ok": True}

    def add_watch(self, mode: str, pattern: str, name: str, threshold: str, is_regex: bool) -> dict[str, Any]:
        pat = pattern.strip()
        if not pat:
            return {"ok": False, "error": "请输入监控词条"}
        use_regex = bool(is_regex)
        if use_regex:
            try:
                re.compile(pat)
            except re.error as exc:
                return {"ok": False, "error": f"正则语法错误: {exc}"}
        w = WatchRule(
            name=(name.strip() or pat),
            pattern=pat,
            is_regex=use_regex,
            threshold=threshold.strip(),
        )
        w.compile()
        with self._lock:
            ws = self._workspaces[mode]
            ws.watch_rules.append(w)
            ws.watch_rev += 1
            self._save_config()
            watches = [self._serialize_watch(x) for x in ws.watch_rules]
        self._notify_dirty()
        return {"ok": True, "watches": watches}

    def update_watch(
        self, mode: str, idx: int, pattern: str, name: str, threshold: str, is_regex: bool
    ) -> dict[str, Any]:
        pat = str(pattern or "").strip()
        if not pat:
            return {"ok": False, "error": "监控词条不能为空"}
        use_regex = bool(is_regex)
        if use_regex:
            try:
                re.compile(pat)
            except re.error as exc:
                return {"ok": False, "error": f"正则语法错误: {exc}"}
        with self._lock:
            ws = self._workspaces[mode]
            if not (0 <= idx < len(ws.watch_rules)):
                return {"ok": False, "error": "监控词条索引无效"}
            w = ws.watch_rules[idx]
            w.name = str(name or "").strip() or pat
            w.threshold = str(threshold or "").strip()
            if w.pattern != pat or w.is_regex != use_regex:
                w.pattern = pat
                w.is_regex = use_regex
                w.compile()
            if w.latest_num is not None:
                w.alert_active = evaluate_threshold(w.latest_num, w.threshold)
            elif w.hits > 0:
                w.alert_active = evaluate_threshold(float(w.hits), w.threshold)
            else:
                w.alert_active = False
            ws.watch_rev += 1
            self._save_config()
            watches = [self._serialize_watch(x) for x in ws.watch_rules]
        self._notify_dirty()
        return {"ok": True, "watches": watches}

    def delete_watch(self, mode: str, idx: int) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            if 0 <= idx < len(ws.watch_rules):
                ws.watch_rules.pop(idx)
                ws.watch_rev += 1
                self._save_config()
            watches = [self._serialize_watch(x) for x in ws.watch_rules]
        self._notify_dirty()
        return {"ok": True, "watches": watches}

    def reset_watches(self, mode: str) -> dict[str, Any]:
        with self._lock:
            ws = self._workspaces[mode]
            for w in ws.watch_rules:
                w.reset_stats()
            ws.watch_rev += 1
            watches = [self._serialize_watch(x) for x in ws.watch_rules]
        self._notify_dirty()
        return {"ok": True, "watches": watches}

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


    # ---------------- V3.0 MODULE A: DUAL-STREAM & CROSS-EXPECT ---------------- #

    def set_dual_window_ms(self, window_ms: int) -> dict[str, Any]:
        with self._lock:
            val = self.dual.set_window_ms(window_ms)
            self._save_config()
            dual_state = self.dual.summary()
        self._notify_dirty()
        return {"ok": True, "window_ms": val, "dual": dual_state}

    def correlate_dual_event(
        self, source_mode: str, line_no: int, window_ms: Optional[int] = None
    ) -> dict[str, Any]:
        with self._lock:
            s_entries = list(self._workspaces["script"].log_entries)
            ser_entries = list(self._workspaces["serial"].log_entries)
        return self.dual.correlate_window(
            anchor_channel=str(source_mode or "script"),
            anchor_line_no=int(line_no),
            script_entries=s_entries,
            serial_entries=ser_entries,
            window_ms=window_ms,
        )

    def get_unified_timeline(self, limit: int = 2000) -> dict[str, Any]:
        with self._lock:
            s_entries = list(self._workspaces["script"].log_entries)
            ser_entries = list(self._workspaces["serial"].log_entries)
        items = self.dual.build_unified_timeline(s_entries, ser_entries, limit=max(1, int(limit or 2000)))
        return {"ok": True, "entries": items}

    def add_expect_rule(
        self,
        name: str,
        trigger_channel: str,
        trigger_pattern: str,
        expect_channel: str,
        expect_pattern: str,
        timeout_ms: int = 2000,
        is_regex: bool = False,
        negate: bool = False,
    ) -> dict[str, Any]:
        try:
            rule = self.dual.add_rule(
                name=name,
                trigger_channel=trigger_channel,
                trigger_pattern=trigger_pattern,
                expect_channel=expect_channel,
                expect_pattern=expect_pattern,
                timeout_ms=timeout_ms,
                is_regex=bool(is_regex),
                negate=bool(negate),
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        with self._lock:
            self._save_config()
            dual_state = self.dual.summary()
        self._notify_dirty()
        return {"ok": True, "rule": rule.to_state_dict(), "dual": dual_state}

    def toggle_expect_rule(self, rule_id: str, enabled: bool) -> dict[str, Any]:
        ok = self.dual.toggle_rule(str(rule_id or ""), bool(enabled))
        with self._lock:
            if ok:
                self._save_config()
            dual_state = self.dual.summary()
        self._notify_dirty()
        return {"ok": ok, "dual": dual_state}

    def delete_expect_rule(self, rule_id: str) -> dict[str, Any]:
        ok = self.dual.delete_rule(str(rule_id or ""))
        with self._lock:
            if ok:
                self._save_config()
            dual_state = self.dual.summary()
        self._notify_dirty()
        return {"ok": ok, "dual": dual_state}

    def reset_expect_stats(self) -> dict[str, Any]:
        self.dual.reset_stats()
        dual_state = self.dual.summary()
        self._notify_dirty()
        return {"ok": True, "dual": dual_state}

    def get_dual_state(self) -> dict[str, Any]:
        self._poll_expect_timeouts()
        return {"ok": True, "dual": self.dual.summary()}

    # ---------------- V3.0 MODULE B: RUN HISTORY, BASELINE DIFF & HTML REPORT ---------------- #

    def _build_live_run_summary_locked(
        self,
        mode: str = "",
        version_tag: str = "",
        notes: str = "",
        stopped: bool = False,
        returncode: int = 0,
    ) -> dict[str, Any]:
        m = mode if mode in ("script", "serial", "dual") else self.active_mode
        ws_s = self._workspaces["script"]
        ws_ser = self._workspaces["serial"]
        now_mono = time.monotonic()

        def _elapsed(ws: _WebModeState) -> float:
            return ws.elapsed_offset + (now_mono - ws.started_at if ws.started_at > 0 and ws.status == "running" else 0.0)

        channels = ("script", "serial") if m == "dual" else (m,)
        anomalies_with_ch: list[tuple[str, LogEntry]] = []
        watch_metrics: list[dict[str, Any]] = []
        sample_logs: list[dict[str, Any]] = []
        total_logs = 0

        for ch in channels:
            ws = self._workspaces[ch]
            total_logs += max(ws.log_store.total_lines, len(ws.log_entries))
            anomalies_with_ch.extend((ch, e) for e in ws.anomaly_entries)
            watch_metrics.extend(summarize_watch_rules(ws.watch_rules, channel=ch))
            for e in list(ws.log_entries)[-120:]:
                sample_logs.append(
                    {
                        "channel": ch,
                        "line_no": e.line_no,
                        "timestamp": e.timestamp,
                        "ts_ms": e.ts_ms,
                        "stream": e.stream,
                        "text": e.text,
                        "is_anomaly": e.is_anomaly,
                    }
                )
        sample_logs.sort(key=lambda item: (int(item.get("ts_ms", 0)), int(item.get("line_no", 0))))
        dur = max(_elapsed(ws_s), _elapsed(ws_ser)) if m == "dual" else _elapsed(self._workspaces[m])
        tag = str(version_tag or "").strip() or self.version_tag or "untagged"
        return build_run_summary(
            mode=m,
            version_tag=tag,
            profile_name=self.active_profile_name,
            command=self.command if m in ("script", "dual") else "",
            cwd=self.cwd if m in ("script", "dual") else "",
            serial_port=extract_port_device(self.serial_port) or self.serial_port,
            serial_baud=self.serial_baud,
            repeat_total=self.repeat if m in ("script", "dual") else 1,
            runs_completed=self._script_runs_completed if m in ("script", "dual") else 0,
            runs_passed=self._script_runs_passed if m in ("script", "dual") else 0,
            stopped=stopped,
            returncode=returncode,
            duration_sec=dur,
            total_logs=total_logs,
            anomalies_with_channel=anomalies_with_ch,
            watch_metrics=watch_metrics,
            expect_summary=self.dual.summary(),
            notes=notes,
            sample_logs=sample_logs[-200:],
        )

    def _persist_run_summary_locked(
        self,
        mode: str = "",
        version_tag: str = "",
        notes: str = "",
        stopped: bool = False,
        returncode: int = 0,
    ) -> dict[str, Any]:
        summary = self._build_live_run_summary_locked(
            mode=mode,
            version_tag=version_tag,
            notes=notes,
            stopped=stopped,
            returncode=returncode,
        )
        saved = self.history_store.save_run(summary)
        self._history_rev += 1
        return saved

    def save_current_run_snapshot(
        self, mode: str = "", version_tag: str = "", notes: str = ""
    ) -> dict[str, Any]:
        with self._lock:
            saved = self._persist_run_summary_locked(mode=mode, version_tag=version_tag, notes=notes)
            runs = self.history_store.list_runs(limit=100)
        self._notify_dirty()
        return {"ok": True, "run": saved, "runs": runs}

    def list_run_history(self, limit: int = 100, mode: str = "", tag_query: str = "") -> dict[str, Any]:
        runs = self.history_store.list_runs(limit=limit, mode=mode, tag_query=tag_query)
        return {"ok": True, "runs": runs, "count": len(runs)}

    def get_run_detail(self, run_id: str) -> dict[str, Any]:
        run = self.history_store.get_run(run_id)
        if run is None:
            return {"ok": False, "error": f"未找到历史记录: {run_id}"}
        return {"ok": True, "run": run}

    def update_run_meta(
        self, run_id: str, version_tag: Optional[str] = None, notes: Optional[str] = None
    ) -> dict[str, Any]:
        updated = self.history_store.update_run_meta(run_id, version_tag=version_tag, notes=notes)
        if updated is None:
            return {"ok": False, "error": f"未找到历史记录: {run_id}"}
        return {"ok": True, "run": updated, "runs": self.history_store.list_runs(limit=100)}

    def delete_run_history(self, run_id: str) -> dict[str, Any]:
        ok = self.history_store.delete_run(run_id)
        if ok:
            with self._lock:
                self._history_rev += 1
            self._notify_dirty()
        return {"ok": ok, "runs": self.history_store.list_runs(limit=100)}

    def diff_run_baseline(self, baseline_run_id: str, current_run_id: str) -> dict[str, Any]:
        base = self.history_store.get_run(baseline_run_id)
        if base is None:
            return {"ok": False, "error": f"未找到基线记录: {baseline_run_id}"}
        curr = self.history_store.get_run(current_run_id)
        if curr is None:
            return {"ok": False, "error": f"未找到目标记录: {current_run_id}"}
        return {"ok": True, "baseline": base, "current": curr, "diff": diff_runs(base, curr)}

    def export_html_report(
        self, run_id: str = "", baseline_run_id: str = "", out_path: str = ""
    ) -> dict[str, Any]:
        if run_id:
            run = self.history_store.get_run(run_id)
            if run is None:
                return {"ok": False, "error": f"未找到历史记录: {run_id}"}
        else:
            with self._lock:
                run = self._build_live_run_summary_locked()

        baseline = self.history_store.get_run(baseline_run_id) if baseline_run_id else None
        target_path = str(out_path or "").strip()
        if not target_path:
            if self._window is None:
                return {"ok": False, "error": "未指定导出路径"}
            import webview

            safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run.get("version_tag", "report")))[:40]
            res = self._window.create_file_dialog(
                webview.FileDialog.SAVE,
                directory=self.cwd,
                save_filename=f"stressterm_{safe_tag}_{run.get('run_id', 'report')}.html",
            )
            if not res:
                return {"ok": False}
            target_path = res if isinstance(res, str) else res[0]
        try:
            saved_path = export_interactive_html_report(target_path, run, baseline=baseline)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": saved_path}

    # ---------------- V3.0 MODULE C: LOCAL OPTIONAL MCP SERVER ---------------- #

    def get_mcp_status(self) -> dict[str, Any]:
        return {"ok": True, "mcp": self.mcp_server.status()}

    def start_mcp_server(self, port: Optional[int] = None, auth_token: Optional[str] = None) -> dict[str, Any]:
        res = self.mcp_server.start(port=port, auth_token=auth_token)
        with self._lock:
            self._save_config()
        return {"ok": bool(res.get("ok")), "error": res.get("error", ""), "mcp": self.mcp_server.status()}

    def stop_mcp_server(self) -> dict[str, Any]:
        self.mcp_server.stop()
        with self._lock:
            self._save_config()
        return {"ok": True, "mcp": self.mcp_server.status()}

    def update_mcp_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        self.mcp_server.update_config(settings if isinstance(settings, dict) else {})
        with self._lock:
            self._save_config()
        st = self.mcp_server.status()
        ok = (not st["enabled"]) or st["running"]
        return {"ok": ok, "error": st.get("last_error", ""), "mcp": st}

    def get_telemetry_summary(self, mode: str = "dual") -> dict[str, Any]:
        self._poll_expect_timeouts()
        m = mode if mode in ("script", "serial", "dual") else "dual"
        with self._lock:
            now_mono = time.monotonic()

            def _ws_summary(ch: str) -> dict[str, Any]:
                ws = self._workspaces[ch]
                elapsed = ws.elapsed_offset + (
                    now_mono - ws.started_at if ws.started_at > 0 and ws.status == "running" else 0.0
                )
                return {
                    "status": ws.status,
                    "elapsed_sec": round(elapsed, 3),
                    "elapsed": format_duration(elapsed),
                    "progress_pct": round(ws.overall_pct, 1),
                    "detail": ws.progress_detail,
                    "total_lines": max(ws.log_store.total_lines, len(ws.log_entries)),
                    "buffered_lines": len(ws.log_entries),
                    "used_bytes": ws.log_store.total_bytes,
                    "max_bytes": ws.log_store.max_bytes,
                    "anomaly_count": len(ws.anomaly_entries),
                    "anomaly_clusters": cluster_anomalies((ch, e) for e in ws.anomaly_entries)[:20],
                    "watch_metrics": summarize_watch_rules(ws.watch_rules, channel=ch),
                }

            payload: dict[str, Any] = {
                "ok": True,
                "mode": m,
                "active_mode": self.active_mode,
                "version_tag": self.version_tag,
                "command": self.command,
                "serial_port": extract_port_device(self.serial_port) or self.serial_port,
                "serial_connected": bool(self.serial_runner.is_connected),
                "dual_expect": self.dual.summary(),
            }
            if m in ("script", "dual"):
                payload["script"] = _ws_summary("script")
            if m in ("serial", "dual"):
                payload["serial"] = _ws_summary("serial")
            return payload

    def get_anomaly_context(
        self,
        mode: str = "script",
        line_no: Optional[int] = None,
        before_lines: int = 15,
        after_lines: int = 15,
        cross_channel_window_ms: int = 500,
    ) -> dict[str, Any]:
        ch = mode if mode in ("script", "serial") else "script"
        b_cnt = max(0, min(200, int(before_lines or 0)))
        a_cnt = max(0, min(200, int(after_lines or 0)))
        win_ms = max(0, min(60000, int(cross_channel_window_ms or 0)))
        with self._lock:
            ws = self._workspaces[ch]
            logs = list(ws.log_entries)
            anoms = list(ws.anomaly_entries)
            other_ch = "serial" if ch == "script" else "script"
            other_logs = list(self._workspaces[other_ch].log_entries)

        target_line = int(line_no) if line_no is not None else (anoms[-1].line_no if anoms else 0)
        if target_line <= 0:
            return {"ok": False, "error": f"{ch.upper()} 当前无异常记录"}

        idx = -1
        for i, e in enumerate(logs):
            if e.line_no == target_line:
                idx = i
                break
        if idx < 0:
            return {"ok": False, "error": f"未在内存缓冲中找到 {ch.upper()} #{target_line}"}

        target_entry = logs[idx]
        lo = max(0, idx - b_cnt)
        hi = min(len(logs), idx + a_cnt + 1)
        context_lines = [self._serialize_entry(e) for e in logs[lo:hi]]

        cross_corr = None
        if win_ms > 0:
            script_list = logs if ch == "script" else other_logs
            serial_list = other_logs if ch == "script" else logs
            cross_corr = self.dual.correlate_window(
                anchor_channel=ch,
                anchor_line_no=target_line,
                script_entries=script_list,
                serial_entries=serial_list,
                window_ms=win_ms,
            )

        return {
            "ok": True,
            "mode": ch,
            "anomaly": self._serialize_entry(target_entry),
            "context": context_lines,
            "cross_channel": cross_corr,
        }

    def serial_send_and_wait(
        self,
        text: str = "",
        expect_pattern: str = "",
        timeout_ms: int = 3000,
        is_regex: bool = False,
        is_hex: bool = False,
        ending: str = "\r\n",
    ) -> dict[str, Any]:
        pat = str(expect_pattern or "").strip()
        timeout_s = max(0.05, min(60.0, int(timeout_ms or 3000) / 1000.0))
        compiled = None
        if pat:
            try:
                compiled = re.compile(pat if is_regex else re.escape(pat), re.IGNORECASE)
            except re.error as exc:
                return {"ok": False, "error": f"期望正则语法错误: {exc}"}

        with self._lock:
            start_line_no = self._workspaces["serial"].next_line_no

        sent = False
        if text or (not pat):
            send_res = self.send_serial(text=text, is_hex=bool(is_hex), ending=ending)
            if not send_res.get("ok"):
                return {
                    "ok": False,
                    "sent": False,
                    "matched": False,
                    "error": send_res.get("error", "串口发送失败"),
                }
            sent = True

        if compiled is None:
            return {"ok": True, "sent": sent, "matched": True, "elapsed_ms": 0, "matched_entry": None, "captured_lines": []}

        start_mono = time.monotonic()
        deadline = start_mono + timeout_s
        matched_entry: Optional[dict[str, Any]] = None
        captured: list[dict[str, Any]] = []

        with self._serial_rx_cond:
            checked_line = start_line_no - 1
            while True:
                ws = self._workspaces["serial"]
                for e in ws.log_entries:
                    if e.line_no <= checked_line:
                        continue
                    checked_line = e.line_no
                    if e.stream in ("tx", "system"):
                        continue
                    ser = self._serialize_entry(e)
                    captured.append(ser)
                    if compiled.search(e.text):
                        matched_entry = ser
                        break
                if matched_entry is not None:
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._serial_rx_cond.wait(timeout=min(0.05, rem))

        elapsed_ms = int((time.monotonic() - start_mono) * 1000)
        return {
            "ok": True,
            "sent": sent,
            "matched": matched_entry is not None,
            "elapsed_ms": elapsed_ms,
            "timeout_ms": int(timeout_s * 1000),
            "matched_entry": matched_entry,
            "captured_lines": captured[-100:],
        }

    def capture_freeze_snapshot(
        self,
        version_tag: str = "",
        notes: str = "",
        pause_script: bool = True,
        save_to_history: bool = True,
        tail_lines: int = 50,
    ) -> dict[str, Any]:
        paused_now = False
        if pause_script:
            with self._lock:
                is_running = self._workspaces["script"].status == "running"
            if is_running:
                self.pause_script()
                paused_now = True

        n_tail = max(1, min(500, int(tail_lines or 50)))
        with self._lock:
            snap_mode = "dual" if (self.active_mode == "dual" or self.serial_runner.is_connected or len(self._workspaces["serial"].log_entries) > 0) else "script"
            note_txt = str(notes or "").strip() or ("冻结快照（已暂停进程）" if paused_now else "冻结快照")
            summary = self._build_live_run_summary_locked(mode=snap_mode, version_tag=version_tag, notes=note_txt)
            if save_to_history:
                summary = self.history_store.save_run(summary)
                self._history_rev += 1
            script_tail = [self._serialize_entry(e) for e in list(self._workspaces["script"].log_entries)[-n_tail:]]
            serial_tail = [self._serialize_entry(e) for e in list(self._workspaces["serial"].log_entries)[-n_tail:]]
        self._notify_dirty()
        return {
            "ok": True,
            "snapshot_id": summary["run_id"],
            "run_id": summary["run_id"],
            "paused_script": paused_now,
            "saved_to_history": bool(save_to_history),
            "summary": summary,
            "script_tail": script_tail,
            "serial_tail": serial_tail,
        }

    def _dispatch_mcp_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "list_profiles":
            with self._lock:
                return {
                    "ok": True,
                    "active_mode": self.active_mode,
                    "version_tag": self.version_tag,
                    "command": self.command,
                    "cwd": self.cwd,
                    "repeat": self.repeat,
                    "serial_port": self.serial_port,
                    "serial_connected": bool(self.serial_runner.is_connected),
                    "profiles": [
                        {
                            "name": p.get("name", ""),
                            "command": p.get("command", ""),
                            "cwd": p.get("cwd", ""),
                            "repeat": p.get("repeat", 1),
                            "watch_count": len(p.get("watch_rules", [])),
                        }
                        for p in self.task_profiles
                    ],
                }

        if tool_name == "start_preset_stress_test":
            pname = str(args.get("profile_name", "") or "").strip()
            vtag = str(args.get("version_tag", "") or "").strip()
            if vtag:
                self.set_version_tag(vtag)
            if pname:
                applied = self.apply_profile(pname)
                if not applied.get("ok"):
                    return applied
                cmd = str(args.get("command", "") or applied.get("command", ""))
                cwd = str(args.get("cwd", "") or applied.get("cwd", ""))
                rep = int(args.get("repeat") or applied.get("repeat", 1))
            else:
                cmd = str(args.get("command", "") or self.command)
                cwd = str(args.get("cwd", "") or self.cwd)
                rep = int(args.get("repeat") or self.repeat)
            if not cmd.strip():
                return {"ok": False, "error": "未指定有效命令或预设"}
            res = self.start_script(cmd, cwd, rep)
            return {
                **res,
                "profile_name": pname,
                "command": self.command,
                "cwd": self.cwd,
                "repeat": self.repeat,
                "version_tag": self.version_tag,
            }

        if tool_name == "control_stress_test":
            action = str(args.get("action", "")).lower()
            if action == "pause":
                return self.pause_script()
            if action == "stop":
                return self.stop_script()
            if action == "resume":
                with self._lock:
                    if self._workspaces["script"].status != "paused":
                        return {"ok": False, "error": "当前脚本未处于暂停状态"}
                return self.start_script(self.command, self.cwd, self.repeat)
            return {"ok": False, "error": f"不支持的控制动作: {action}"}

        if tool_name == "get_telemetry_summary":
            return self.get_telemetry_summary(mode=str(args.get("mode", "dual")))

        if tool_name == "get_anomaly_context":
            return self.get_anomaly_context(
                mode=str(args.get("mode", "script")),
                line_no=args.get("line_no"),
                before_lines=int(args.get("before_lines", 15)),
                after_lines=int(args.get("after_lines", 15)),
                cross_channel_window_ms=int(args.get("cross_channel_window_ms", 500)),
            )

        if tool_name == "serial_send_and_wait":
            return self.serial_send_and_wait(
                text=str(args.get("text", "")),
                expect_pattern=str(args.get("expect_pattern", "")),
                timeout_ms=int(args.get("timeout_ms", 3000)),
                is_regex=bool(args.get("is_regex", False)),
                is_hex=bool(args.get("is_hex", False)),
                ending=str(args.get("ending", "\r\n")),
            )

        if tool_name == "capture_freeze_snapshot":
            return self.capture_freeze_snapshot(
                version_tag=str(args.get("version_tag", "")),
                notes=str(args.get("notes", "")),
                pause_script=bool(args.get("pause_script", True)),
                save_to_history=bool(args.get("save_to_history", True)),
                tail_lines=int(args.get("tail_lines", 50)),
            )

        if tool_name == "list_run_history":
            return self.list_run_history(
                limit=int(args.get("limit", 20)),
                mode=str(args.get("mode", "")),
                tag_query=str(args.get("tag_query", "")),
            )

        if tool_name == "diff_run_baseline":
            return self.diff_run_baseline(
                baseline_run_id=str(args.get("baseline_run_id", "")),
                current_run_id=str(args.get("current_run_id", "")),
            )

        return {"ok": False, "error": f"Unknown tool: {tool_name}"}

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
        try:
            eff_mode = mode if mode in ("script", "serial") else "script"
            with self._lock:
                ws = self._workspaces[eff_mode]
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(f"=== StressTerm V{__version__} Report ({mode.upper()}) ===\n")
                    total_logs = max(ws.log_store.total_lines, len(ws.log_entries))
                    f.write(f"Anomalies: {len(ws.anomaly_entries)} | Total Logs: {total_logs}\n\n")
                    f.write("--- WATCH METRICS ---\n")
                    for w in ws.watch_rules:
                        f.write(f"{w.name}: latest={w.latest_raw}, hits={w.hits}, min={w.min_val}, max={w.max_val}\n")
                    f.write("\n--- ANOMALIES ---\n")
                    for e in ws.anomaly_entries:
                        f.write(f"[{e.timestamp}] #{e.line_no} [{e.anomaly_rule}] {e.text}\n")
                    f.write("\n--- FULL LOGS ---\n")
                    if ws.log_store.total_bytes > 0:
                        ws.log_store.write_to(f)
                    else:
                        for e in ws.log_entries:
                            f.write(f"[{e.timestamp}] #{e.line_no} {e.text}\n")
        except OSError as exc:
            self._append_line(mode, "stderr", f"导出报告失败: {exc}")
            return {"ok": False, "error": str(exc)}
        self._append_line(mode, "system", f"报告已导出: {out_path}")
        return {"ok": True, "path": out_path}

    def shutdown(self) -> None:
        self.stop_push_stream()
        try:
            self.mcp_server.stop()
        except Exception:
            pass
        self.notifier.shutdown()
        self._window = None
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
    window.events.closing += lambda: bridge.stop_push_stream()
    window.events.closed += lambda: bridge.shutdown()
    if autorun and bridge.active_mode == "script" and bridge.command:
        window.events.loaded += lambda: bridge.start_script(bridge.command, bridge.cwd, bridge.repeat)
    webview.start(gui="edgechromium", debug=False)
