"""Unit and UI integration tests for StressTerm serial terminal & scheduled command sender."""

from __future__ import annotations

import json
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest

from stressterm import __version__
from stressterm.serial_utils import (
    CommandScheduler,
    ScheduledCommand,
    SerialConfig,
    SerialRunner,
    encode_serial_payload,
    extract_port_device,
    format_hex_bytes,
    parse_hex_bytes,
)
from stressterm.ui import StressTerminalApp


class MockLoopbackTransport:
    """Thread-safe mock serial transport for deterministic testing without hardware."""

    def __init__(self, responder=None) -> None:
        self._open = False
        self._rx_queue: queue.Queue[bytes] = queue.Queue()
        self._responder = responder
        self.written_chunks: list[bytes] = []
        self.dtr_history: list[bool] = []
        self.rts_history: list[bool] = []
        self.opened_config: SerialConfig | None = None
        self.fail_on_read = False
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, config: SerialConfig) -> None:
        self.opened_config = config
        self._open = True
        self.dtr_history.append(config.dtr)
        self.rts_history.append(config.rts)

    def close(self) -> None:
        self._open = False

    def feed_rx(self, data: bytes) -> None:
        self._rx_queue.put(data)

    def read(self, max_bytes: int = 4096) -> bytes:
        if self.fail_on_read:
            raise OSError("Device unplugged")
        if not self._open:
            return b""
        try:
            return self._rx_queue.get(timeout=0.02)[:max_bytes]
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        if not self._open:
            raise OSError("Port closed")
        with self._lock:
            self.written_chunks.append(data)
        if self._responder is not None:
            reply = self._responder(data)
            if reply:
                self.feed_rx(reply)
        return len(data)

    def set_dtr(self, enabled: bool) -> None:
        self.dtr_history.append(enabled)

    def set_rts(self, enabled: bool) -> None:
        self.rts_history.append(enabled)


class TestSerialHelpers(unittest.TestCase):
    def test_version_is_2_0_1(self) -> None:
        self.assertEqual(__version__, "2.0.1")

    def test_hex_parse_and_format(self) -> None:
        self.assertEqual(parse_hex_bytes("AA 55 01 0d"), b"\xaa\x55\x01\x0d")
        self.assertEqual(parse_hex_bytes("0xAA, 0x00, FF"), b"\xaa\x00\xff")
        self.assertEqual(format_hex_bytes(b"\xaa\x55\x0d"), "AA 55 0D")
        with self.assertRaises(ValueError):
            parse_hex_bytes("AA 5")
        with self.assertRaises(ValueError):
            parse_hex_bytes("GG 01")

    def test_encode_payload_and_port_extract(self) -> None:
        self.assertEqual(encode_serial_payload("AT", False, "\\r\\n"), b"AT\r\n")
        self.assertEqual(encode_serial_payload("AT", False, "\\n"), b"AT\n")
        self.assertEqual(encode_serial_payload("AT", False, "无"), b"AT")
        self.assertEqual(encode_serial_payload("AA 55", True, "\\r\\n"), b"\xaa\x55")
        self.assertEqual(extract_port_device("COM11 - USB-Enhanced-SERIAL CH343 (COM11)"), "COM11")
        self.assertEqual(extract_port_device("com4"), "COM4")


class TestSerialRunnerAndScheduler(unittest.TestCase):
    def test_serial_runner_text_and_idle_flush(self) -> None:
        ev_q: queue.Queue[dict] = queue.Queue()
        transport = MockLoopbackTransport(
            responder=lambda data: b"OK: " + data if b"PING" in data else b""
        )
        runner = SerialRunner(on_event=ev_q.put, transport_factory=lambda: transport)
        cfg = SerialConfig(port="COM11", baudrate=115200)
        runner.open(cfg, hex_display=False, show_tx=True)

        self.assertTrue(runner.is_connected)
        self.assertTrue(runner.send_bytes(b"PING\r\n", display_label="PING"))

        # Also feed a partial line without \n to test idle flush
        transport.feed_rx(b"uart:~$")

        deadline = time.monotonic() + 2.0
        lines: list[tuple[str, str]] = []
        while time.monotonic() < deadline:
            try:
                ev = ev_q.get(timeout=0.05)
                if ev["type"] == "line":
                    lines.append((ev["stream"], ev["text"]))
                    if any("uart:~$" in txt for _s, txt in lines):
                        break
            except queue.Empty:
                pass

        runner.close()
        self.assertIn(("tx", "TX >> PING"), lines)
        self.assertIn(("stdout", "OK: PING"), lines)
        self.assertIn(("stdout", "uart:~$"), lines)
        self.assertGreater(runner.rx_bytes, 0)
        self.assertEqual(runner.tx_bytes, 6)

    def test_serial_runner_hex_display_and_unplug(self) -> None:
        ev_q: queue.Queue[dict] = queue.Queue()
        transport = MockLoopbackTransport()
        runner = SerialRunner(on_event=ev_q.put, transport_factory=lambda: transport)
        runner.open(SerialConfig(port="COM5"), hex_display=True, show_tx=True)

        transport.feed_rx(b"\xaa\x55\x01\x02")
        time.sleep(0.16)
        transport.fail_on_read = True

        deadline = time.monotonic() + 2.0
        events = []
        while time.monotonic() < deadline:
            try:
                ev = ev_q.get(timeout=0.05)
                events.append(ev)
                if ev["type"] == "serial_closed":
                    break
            except queue.Empty:
                pass

        self.assertFalse(runner.is_connected)
        lines = [e["text"] for e in events if e["type"] == "line"]
        self.assertTrue(any("RX << AA 55 01 02" in x for x in lines))
        self.assertTrue(any(e["type"] == "serial_closed" and e.get("unexpected") for e in events))

    def test_command_scheduler_single_and_sequential(self) -> None:
        sent_log: list[tuple[bytes, str]] = []
        ev_q: queue.Queue[dict] = queue.Queue()

        def send_cb(payload: bytes, label: str) -> bool:
            sent_log.append((payload, label))
            return True

        sched = CommandScheduler(send_callback=send_cb, on_event=ev_q.put)
        sched.start_single("AT+PING", is_hex=False, line_ending="\\r\\n", interval_ms=25, repeat_limit=3)

        deadline = time.monotonic() + 2.0
        while sched.is_running and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(sched.is_running)
        self.assertEqual(len(sent_log), 3)
        self.assertEqual(sent_log[0][0], b"AT+PING\r\n")

        # Test sequential multi-command rounds
        sent_log.clear()
        tasks = [
            ScheduledCommand(name="A", command="CMD_A", is_hex=False, line_ending="\\n", interval_ms=20),
            ScheduledCommand(name="B", command="AA 55", is_hex=True, line_ending="无", interval_ms=20),
            ScheduledCommand(name="SKIP", command="CMD_SKIP", enabled=False, interval_ms=20),
        ]
        sched.start_tasks(tasks=tasks, mode="sequential", seq_rounds=2, send_immediately=True)
        deadline = time.monotonic() + 2.0
        while sched.is_running and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(sched.is_running)
        self.assertEqual([x[0] for x in sent_log], [b"CMD_A\n", b"\xaa\x55", b"CMD_A\n", b"\xaa\x55"])


class TestSerialUiIntegration(unittest.TestCase):
    def test_serial_mode_tx_rx_scheduled_send_and_config(self) -> None:
        def responder(data: bytes) -> bytes:
            txt = data.decode("utf-8", errors="ignore").strip()
            if txt == "GET_TEMP":
                return b"[1/2] temp=90.5\nERROR: sensor crc fail\n"
            if txt == "TICK":
                return b"ACK\n"
            return b""

        transport = MockLoopbackTransport(responder=responder)
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=cfg_path,
                    session_path=None,
                    initial_mode="serial",
                    initial_port="COM11",
                    serial_transport_factory=lambda: transport,
                )
                self.assertEqual(app.active_mode, "serial")
                app.open_serial()
                self.assertTrue(app.serial_runner.is_connected)

                # Manual send triggers anomaly + watch threshold alert
                app.serial_tx_var.set("GET_TEMP")
                app._send_serial_manual()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    app._drain_pending_events_sync()
                    root.update()
                    if len(app.anomaly_entries) >= 1:
                        break
                    time.sleep(0.02)

                self.assertTrue(any(e.stream == "tx" and "TX >> GET_TEMP" in e.text for e in app.log_entries))
                self.assertEqual(len(app.anomaly_entries), 1)
                self.assertIn("sensor crc fail", app.anomaly_entries[0].text)
                temp_watch = next(w for w in app.watch_rules if w.pattern == "temp")
                self.assertTrue(temp_watch.alert_active)
                self.assertEqual(temp_watch.latest_num, 90.5)

                # Single-command timed send (3 times, 25ms)
                app.serial_tx_var.set("TICK")
                app.serial_timer_ms_var.set("25")
                app.serial_timer_count_var.set("3")
                app._toggle_single_timer()
                deadline = time.monotonic() + 2.0
                while app.command_scheduler.is_running and time.monotonic() < deadline:
                    app._drain_pending_events_sync()
                    root.update()
                    time.sleep(0.02)
                app._drain_pending_events_sync()
                self.assertEqual(app.command_scheduler.total_sent, 3)

                # Multi-command drawer add + toggle + config save
                app._toggle_sched_drawer()
                self.assertTrue(app._sched_drawer_visible)
                app.sched_add_name_var.set("心跳")
                app.sched_add_cmd_var.set("AT+HB")
                app.sched_add_ms_var.set("500")
                app._add_sched_from_inputs()
                self.assertEqual(len(app.scheduled_commands), 1)

                app._on_close()
                self.assertFalse(app.serial_runner.is_connected)
                self.assertTrue(os.path.exists(cfg_path))
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["version"], "2.0.1")
                self.assertEqual(saved["active_mode"], "serial")
                self.assertEqual(saved["serial"]["port"], "COM11")
                self.assertEqual(len(saved["serial"]["scheduled_commands"]), 1)
            finally:
                try:
                    if root.winfo_exists():
                        app._cancel_scheduled_callbacks()
                        root.destroy()
                except Exception:
                    pass

    def test_script_and_serial_workspaces_are_isolated(self) -> None:
        transport = MockLoopbackTransport(
            responder=lambda _d: b"[1/4] temp=95.0\nERROR: uart crc\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=cfg_path,
                    session_path=None,
                    initial_mode="script",
                    initial_port="COM11",
                    serial_transport_factory=lambda: transport,
                )

                # 1. Populate script workspace
                app.filter_inc_var.set("latency")
                app._apply_filter_now()
                app._handle_log_line("stdout", "[3/10] latency=220ms")
                app._handle_log_line("stderr", "ERROR: script timeout")
                self.assertEqual(len(app.log_entries), 2)
                self.assertEqual(len(app.anomaly_entries), 1)
                self.assertAlmostEqual(app.overall_pct, 30.0)
                script_text_snapshot = app.term_text.get("1.0", "end").strip()
                self.assertIn("latency=220ms", script_text_snapshot)

                # 2. Switch to serial mode -> completely clean & isolated
                app._switch_mode("serial")
                self.assertEqual(len(app.log_entries), 0)
                self.assertEqual(len(app.anomaly_entries), 0)
                self.assertAlmostEqual(app.overall_pct, 0.0)
                self.assertEqual(app.filter_inc_var.get(), "")
                self.assertEqual(app.term_text.get("1.0", "end").strip(), "")
                self.assertEqual(app.anom_text.get("1.0", "end").strip(), "")
                self.assertEqual(app.line_count_lbl.cget("text"), "0 / 0 行")

                # 3. Open serial & generate serial logs + anomalies while also receiving a background script event
                app.open_serial()
                app.serial_tx_var.set("PING")
                app._send_serial_manual()
                app._enqueue_mode_event("script", {"type": "line", "stream": "stdout", "text": "[6/10] latency=80ms"})

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    app._drain_pending_events_sync()
                    root.update()
                    if len(app.anomaly_entries) >= 1 and len(app._ws("script").log_entries) >= 3:
                        break
                    time.sleep(0.02)

                # Serial workspace only has serial lines; script workspace got the background script line
                serial_texts = [e.text for e in app.log_entries]
                self.assertTrue(any("uart crc" in t for t in serial_texts))
                self.assertFalse(any("latency=80ms" in t for t in serial_texts))
                self.assertAlmostEqual(app.overall_pct, 25.0)

                # 4. Clearing serial logs & anomalies must not affect script workspace
                app.clear_logs()
                app._clear_anomalies()
                self.assertEqual(len(app.log_entries), 0)
                self.assertEqual(len(app.anomaly_entries), 0)

                app._switch_mode("script")
                self.assertEqual(len(app.log_entries), 3)
                self.assertEqual(len(app.anomaly_entries), 1)
                self.assertAlmostEqual(app.overall_pct, 60.0)
                self.assertEqual(app.filter_inc_var.get(), "latency")
                self.assertIn("latency=80ms", app.term_text.get("1.0", "end"))

                # 5. Config saves separate script and serial filters/watches/rules
                app._on_close()
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["filter"]["include"], "latency")
                self.assertEqual(saved["serial"]["filter"]["include"], "")
                self.assertNotEqual(
                    [w["pattern"] for w in saved["watch_rules"]],
                    [w["pattern"] for w in saved["serial"]["watch_rules"]],
                )
            finally:
                try:
                    if root.winfo_exists():
                        app._cancel_scheduled_callbacks()
                        root.destroy()
                except Exception:
                    pass

    def test_high_throughput_dual_mode_batch_drain_and_trim(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            app = StressTerminalApp(
                root,
                config_path=None,
                session_path=None,
                initial_mode="script",
            )
            app.max_log_entries = 1200

            for i in range(1500):
                app._enqueue_mode_event("script", {"type": "line", "stream": "stdout", "text": f"[{i+1}/1500] latency={10 + (i % 50)}"})
                app._enqueue_mode_event("serial", {"type": "line", "stream": "stdout", "text": f"rx frame seq={i} temp={30 + (i % 20)}"})

            t0 = time.monotonic()
            while not app.event_queue.empty():
                app._drain_pending_events_sync(max_batch=800, max_duration_sec=0.05)
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 3.0)
            self.assertEqual(len(app._ws("script").log_entries), 1200)
            self.assertEqual(len(app._ws("serial").log_entries), 1200)
            self.assertEqual(app._ws("script").next_line_no, 1501)
            self.assertEqual(app._ws("serial").next_line_no, 1501)
            self.assertEqual(app._ws("script").watch_rules[0].hits, 1500)
            self.assertEqual(app._ws("serial").watch_rules[0].hits, 1500)
        finally:
            try:
                if root.winfo_exists():
                    app._cancel_scheduled_callbacks()
                    root.destroy()
            except Exception:
                pass


class TestWin32SerialTransportSafety(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Win32SerialTransport tests require Windows")
    def test_normal_overlapped_read_never_calls_cancel_io(self) -> None:
        import ctypes
        from unittest.mock import patch
        from stressterm import serial_utils

        transport = serial_utils.Win32SerialTransport(wait_timeout_ms=2000)
        transport._handle = 101
        transport._read_event = 201
        transport._write_event = 202
        transport._stop_event = 203
        transport._closing = False

        calls = {"cancel": 0, "wait_timeouts": []}

        class FakeKernel32:
            def ClearCommError(self, handle, err_ptr, stat_ptr):
                stat = ctypes.cast(stat_ptr, ctypes.POINTER(serial_utils._COMSTAT)).contents
                stat.cbInQue = 0
                return 1

            def ResetEvent(self, ev):
                return 1

            def ReadFile(self, handle, buf, length, read_ptr, ov_ptr):
                return 0  # triggers ERROR_IO_PENDING

            def WaitForMultipleObjects(self, count, handles, wait_all, timeout_ms):
                calls["wait_timeouts"].append(timeout_ms)
                return serial_utils._WAIT_OBJECT_0 + 1  # read_ev signaled

            def GetOverlappedResult(self, handle, ov_ptr, got_ptr, wait):
                ctypes.cast(got_ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = 4
                return 1

            def CancelIoEx(self, handle, ov_ptr):
                calls["cancel"] += 1
                return 1

        transport._rx_buf[:4] = b"PING"
        with patch.object(serial_utils, "_kernel32", FakeKernel32()), patch.object(
            ctypes, "get_last_error", return_value=serial_utils._ERROR_IO_PENDING
        ):
            data = transport.read(4096)

        self.assertEqual(data, b"PING")
        self.assertEqual(calls["cancel"], 0)
        self.assertEqual(calls["wait_timeouts"], [2000])

    @unittest.skipUnless(os.name == "nt", "Win32SerialTransport tests require Windows")
    def test_close_drains_read_before_closing_handles_without_double_cancel(self) -> None:
        import ctypes
        from unittest.mock import patch
        from stressterm import serial_utils

        transport = serial_utils.Win32SerialTransport(wait_timeout_ms=2000)
        transport._handle = 101
        transport._read_event = 201
        transport._write_event = 202
        transport._stop_event = 203
        transport._closing = False

        order = []
        read_started = threading.Event()
        stop_signaled = threading.Event()

        class FakeKernel32:
            def ClearCommError(self, handle, err_ptr, stat_ptr):
                return 1

            def ResetEvent(self, ev):
                return 1

            def ReadFile(self, handle, buf, length, read_ptr, ov_ptr):
                read_started.set()
                return 0

            def WaitForMultipleObjects(self, count, handles, wait_all, timeout_ms):
                stop_signaled.wait(timeout=1.0)
                return serial_utils._WAIT_OBJECT_0

            def SetEvent(self, ev):
                order.append(("SetEvent", ev))
                stop_signaled.set()
                return 1

            def CancelIoEx(self, handle, ov_ptr):
                order.append(("CancelIoEx", handle, bool(ov_ptr)))
                return 1

            def WaitForSingleObject(self, ev, timeout_ms):
                return serial_utils._WAIT_OBJECT_0

            def GetOverlappedResult(self, handle, ov_ptr, got_ptr, wait):
                order.append(("DrainGetOverlappedResult", handle))
                return 0

            def CloseHandle(self, handle):
                order.append(("CloseHandle", handle))
                return 1

        read_result = []

        def run_read() -> None:
            with patch.object(ctypes, "get_last_error", return_value=serial_utils._ERROR_IO_PENDING):
                read_result.append(transport.read(4096))

        with patch.object(serial_utils, "_kernel32", FakeKernel32()):
            t = threading.Thread(target=run_read)
            t.start()
            self.assertTrue(read_started.wait(timeout=1.0))
            transport.close()
            t.join(timeout=1.0)

        self.assertEqual(read_result, [b""])
        cancel_calls = [c for c in order if c[0] == "CancelIoEx"]
        self.assertEqual(len(cancel_calls), 1)
        self.assertEqual(cancel_calls[0], ("CancelIoEx", 101, False))
        drain_idx = order.index(("DrainGetOverlappedResult", 101))
        close_idx = order.index(("CloseHandle", 101))
        self.assertLess(drain_idx, close_idx)


    def test_auto_save_serial_log_on_manual_and_unexpected_close(self) -> None:
        from stressterm.ui import SettingsDialog

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            log_dir = os.path.join(tmpdir, "custom_serial_logs")
            transport = MockLoopbackTransport(responder=lambda d: b"temp=88.5\nERROR: uart timeout\n")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=cfg_path,
                    session_path=None,
                    initial_mode="serial",
                    initial_port="COM11",
                    serial_transport_factory=lambda: transport,
                    serial_log_dir=log_dir,
                )
                self.assertTrue(app.auto_save_serial_log)

                # 1. Open, exchange data, and manually close -> should auto-save log file
                app.open_serial()
                app.serial_tx_var.set("PING")
                app._send_serial_manual()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    app._drain_pending_events_sync()
                    root.update()
                    if len(app.anomaly_entries) >= 1:
                        break
                    time.sleep(0.02)

                app.close_serial()
                saved_files = [f for f in os.listdir(log_dir) if f.endswith(".log")]
                self.assertEqual(len(saved_files), 1)
                with open(os.path.join(log_dir, saved_files[0]), "r", encoding="utf-8") as f:
                    first_log = f.read()
                self.assertIn("COM11", first_log)
                self.assertIn("TX >> PING", first_log)
                self.assertIn("ERROR: uart timeout", first_log)
                self.assertTrue(any("串口日志已自动保存至" in e.text for e in app.log_entries))

                # 2. Reopen, switch UI to script mode, trigger unexpected unplug -> still saves serial workspace logs
                app.open_serial()
                app.serial_tx_var.set("PING2")
                app._send_serial_manual()
                app._switch_mode("script")
                app._handle_log_line("stdout", "SCRIPT_ONLY_LINE")
                transport.fail_on_read = True

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    app._drain_pending_events_sync()
                    root.update()
                    if not app.serial_runner.is_connected and len([f for f in os.listdir(log_dir) if f.endswith(".log")]) >= 2:
                        break
                    time.sleep(0.02)

                saved_files = sorted(f for f in os.listdir(log_dir) if f.endswith(".log"))
                self.assertEqual(len(saved_files), 2)
                with open(os.path.join(log_dir, saved_files[1]), "r", encoding="utf-8") as f:
                    second_log = f.read()
                self.assertIn("TX >> PING2", second_log)
                self.assertNotIn("SCRIPT_ONLY_LINE", second_log)

                # 3. Disable auto-save via SettingsDialog -> closing serial does not write a 3rd file
                dlg = SettingsDialog(
                    root,
                    auto_pause_on_exit=app.auto_pause_on_exit,
                    max_log_entries=app.max_log_entries,
                    github_url=app.github_url,
                    on_open_anomaly_rules=lambda: None,
                    on_save=app._apply_settings,
                    auto_save_serial_log=app.auto_save_serial_log,
                    serial_log_dir=app.serial_log_dir,
                    on_save_serial=app._apply_serial_settings,
                )
                dlg.auto_save_serial_var.set(False)
                dlg._save()
                self.assertFalse(app.auto_save_serial_log)

                transport.fail_on_read = False
                app._switch_mode("serial")
                app.open_serial()
                app.serial_tx_var.set("PING3")
                app._send_serial_manual()
                app._on_close()
                saved_files = [f for f in os.listdir(log_dir) if f.endswith(".log")]
                self.assertEqual(len(saved_files), 2)

                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved_cfg = json.load(f)
                self.assertFalse(saved_cfg["auto_save_serial_log"])
                self.assertEqual(saved_cfg["serial_log_dir"], log_dir)
            finally:
                try:
                    if root.winfo_exists():
                        app._cancel_scheduled_callbacks()
                        root.destroy()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
