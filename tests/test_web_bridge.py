"""End-to-end tests for StressTermWebBridge (JSON serialization, subprocess, watches, anomalies, serial safety)."""

from __future__ import annotations

import json
import queue
import sys
import tempfile
import time
import unittest

from stressterm import __version__
from stressterm.serial_utils import SerialConfig, SerialRunner
from stressterm.web_app import StressTermWebBridge


class _MockSerialTransport:
    def __init__(self) -> None:
        self._open = False
        self.config: SerialConfig | None = None
        self.written: list[bytes] = []
        self._rx_q: queue.Queue[bytes] = queue.Queue()

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, config: SerialConfig) -> None:
        self.config = config
        self._open = True

    def close(self) -> None:
        self._open = False

    def read(self, max_bytes: int = 4096) -> bytes:
        try:
            return self._rx_q.get(timeout=0.02)[:max_bytes]
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        if not self._open:
            raise OSError("not open")
        self.written.append(data)
        return len(data)

    def set_dtr(self, enabled: bool) -> None:
        pass

    def set_rts(self, enabled: bool) -> None:
        pass

    def feed_rx(self, data: bytes) -> None:
        self._rx_q.put(data)


class TestWebBridge(unittest.TestCase):
    def test_version_is_2_0_1(self) -> None:
        self.assertEqual(__version__, "2.0.1")

    def test_serial_open_send_line_endings_and_close(self) -> None:
        mock = _MockSerialTransport()
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            bridge.serial_runner = SerialRunner(
                on_event=lambda ev: bridge._on_engine_event("serial", ev),
                transport_factory=lambda: mock,
            )
            try:
                # Sending before open returns error and logs TX_ERR
                res_closed = bridge.send_serial("reboot", False, "CRLF")
                self.assertFalse(res_closed["ok"])

                # Open serial port
                res_open = bridge.toggle_serial("COM11 - USB-Enhanced-SERIAL CH343 (COM11)", 2000000, False)
                self.assertTrue(res_open["ok"])
                self.assertTrue(res_open["connected"])
                self.assertIsNotNone(mock.config)
                assert mock.config is not None
                self.assertEqual(mock.config.port, "COM11")
                self.assertEqual(mock.config.baudrate, 2000000)
                self.assertEqual(mock.config.parity, "None")
                self.assertEqual(mock.config.stopbits, "1")

                snap = bridge.poll()["serial"]
                self.assertEqual(snap["status"], "running")
                self.assertIn("COM11", snap["detail"])
                self.assertIn("2000000", snap["detail"])

                # Send with different line ending formats (including legacy "CRLF" and "\\r\\n")
                self.assertTrue(bridge.send_serial("reboot", False, "CRLF")["ok"])
                self.assertTrue(bridge.send_serial("reboot", False, "\\r\\n")["ok"])
                self.assertTrue(bridge.send_serial("reboot", False, "\\n")["ok"])
                self.assertTrue(bridge.send_serial("reboot", False, "LF")["ok"])
                self.assertTrue(bridge.send_serial("reboot", False, "\\r")["ok"])
                self.assertTrue(bridge.send_serial("reboot", False, "无")["ok"])
                self.assertTrue(bridge.send_serial("", False, "\\r\\n")["ok"])
                self.assertTrue(bridge.send_serial("BE 60 01", True, "\\r\\n")["ok"])

                self.assertEqual(
                    mock.written,
                    [
                        b"reboot\r\n",
                        b"reboot\r\n",
                        b"reboot\n",
                        b"reboot\n",
                        b"reboot\r",
                        b"reboot",
                        b"\r\n",
                        b"\xbe\x60\x01",
                    ],
                )

                # Live toggle hex display
                bridge.set_serial_hex(True)
                self.assertTrue(bridge.serial_runner.hex_display)
                bridge.set_serial_hex(False)
                self.assertFalse(bridge.serial_runner.hex_display)

                # Receive RX line
                mock.feed_rx(b"rebooting...\r\n")
                deadline = time.monotonic() + 2.0
                rx_texts: list[str] = []
                while time.monotonic() < deadline:
                    rx_texts.extend(x["text"] for x in bridge.poll()["serial"]["logs"])
                    if any("rebooting..." in t for t in rx_texts):
                        break
                    time.sleep(0.03)
                self.assertTrue(any("rebooting..." in t for t in rx_texts))

                # Close serial port
                res_close = bridge.toggle_serial("COM11 - USB-Enhanced-SERIAL CH343 (COM11)", 2000000, False)
                self.assertTrue(res_close["ok"])
                self.assertFalse(res_close["connected"])
                self.assertEqual(bridge.poll()["serial"]["status"], "idle")
            finally:
                bridge.shutdown()

    def test_brand_icon_garbled_rx_and_scheduler_apis(self) -> None:
        mock = _MockSerialTransport()
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            bridge.serial_runner = SerialRunner(
                on_event=lambda ev: bridge._on_engine_event("serial", ev),
                transport_factory=lambda: mock,
            )
            try:
                # 1. Brand icon must be embedded data URI (never broken relative URL)
                init = bridge.get_init_state()
                self.assertTrue(init["brand_icon"].startswith("data:image/png;base64,"))
                self.assertGreater(len(init["brand_icon"]), 1000)

                # 2. Open with encoding + DTR/RTS
                res_open = bridge.toggle_serial("COM11", 2000000, False, "utf-8", False, False)
                self.assertTrue(res_open["ok"])
                self.assertIsNotNone(mock.config)
                assert mock.config is not None
                self.assertEqual(mock.config.encoding, "utf-8")
                self.assertFalse(mock.config.dtr)
                self.assertFalse(mock.config.rts)

                # 3. GBK Chinese fallback under UTF-8 + garbled binary safe HEX display
                mock.feed_rx("设备初始化成功\r\n".encode("gbk"))
                mock.feed_rx(bytes.fromhex("F8 00 4B 01 04 C0 FE") + b"\r\n")
                deadline = time.monotonic() + 2.0
                texts: list[str] = []
                while time.monotonic() < deadline:
                    texts.extend(x["text"] for x in bridge.poll()["serial"]["logs"])
                    if any("F8 00 4B 01 04 C0 FE" in t for t in texts) and any("检测到非文本/二进制字节流" in t for t in texts):
                        break
                    time.sleep(0.03)
                self.assertTrue(any("设备初始化成功" in t for t in texts), texts)
                self.assertTrue(any("[HEX/7B] F8 00 4B 01 04 C0 FE" in t for t in texts), texts)
                self.assertTrue(any("检测到非文本/二进制字节流" in t for t in texts), texts)

                # 4. Single quick scheduler (2 sends)
                r_s = bridge.toggle_single_schedule("AT", False, "\\r\\n", 20, 2)
                self.assertTrue(r_s["ok"])
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and mock.written.count(b"AT\r\n") < 2:
                    time.sleep(0.02)
                self.assertEqual(mock.written.count(b"AT\r\n"), 2)

                # 5. Multi-command scheduler queue (sequential, 1 round)
                mock.written.clear()
                self.assertTrue(bridge.add_scheduled_command("Ping", "PING", False, "\\r\\n", 15, 0)["ok"])
                self.assertTrue(bridge.add_scheduled_command("Hex", "BE 60", True, "\\r\\n", 15, 0)["ok"])
                r_m = bridge.toggle_multi_schedule("sequential", 1)
                self.assertTrue(r_m["ok"])
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and len(mock.written) < 2:
                    time.sleep(0.02)
                self.assertEqual(mock.written, [b"PING\r\n", b"\xbe\x60"])
                bridge.stop_schedule()
            finally:
                bridge.shutdown()

    def test_script_progress_tracks_single_run_not_repeat_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            try:
                # Even when repeat_count is 5, progress tracks single-run steps directly
                bridge._on_engine_event("script", {"type": "run_start", "run_idx": 1, "repeat_count": 5})
                bridge._on_engine_event("script", {"type": "line", "stream": "stdout", "text": "[15/30] PASS latency=12ms"})
                snap = bridge.poll()["script"]
                self.assertAlmostEqual(snap["pct"], 50.0, places=1)
                self.assertIn("单次进度 15 / 30", snap["detail"])
                self.assertIn("第 1/5 轮", snap["detail"])

                # Percentage-only format (cur=None, total=None, pct=65.5) must not crash
                bridge._on_engine_event("script", {"type": "line", "stream": "stdout", "text": "progress: 65.5%"})
                snap = bridge.poll()["script"]
                self.assertAlmostEqual(snap["pct"], 65.5, places=1)

                # Chinese step format
                bridge._on_engine_event("script", {"type": "line", "stream": "stdout", "text": "第 6 次 / 共 20 次"})
                snap = bridge.poll()["script"]
                self.assertAlmostEqual(snap["pct"], 30.0, places=1)
                self.assertIn("单次进度 6 / 20", snap["detail"])

                # Next round resets single-run progress to 0%, then tracks round 2 steps directly
                bridge._on_engine_event("script", {"type": "run_start", "run_idx": 2, "repeat_count": 5})
                self.assertAlmostEqual(bridge.poll()["script"]["pct"], 0.0, places=1)
                bridge._on_engine_event("script", {"type": "line", "stream": "stdout", "text": "[24/30] PASS"})
                snap = bridge.poll()["script"]
                self.assertAlmostEqual(snap["pct"], 80.0, places=1)
                self.assertIn("单次进度 24 / 30", snap["detail"])
                self.assertIn("第 2/5 轮", snap["detail"])

                # Non-zero run_end triggers EXIT_CODE anomaly
                bridge._on_engine_event("script", {"type": "run_end", "run_idx": 2, "repeat_count": 5, "returncode": 2})
                snap = bridge.poll()["script"]
                self.assertTrue(any(a["anomaly_rule"] == "EXIT_CODE" for a in snap["anomalies"]))

                # GitHub repo launcher opens repository URL
                from unittest.mock import patch

                with patch("stressterm.web_app.webbrowser.open") as mock_open:
                    res = bridge.open_github_repo()
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["url"], "https://github.com/sekior11/StressTerm")
                    mock_open.assert_called_once_with("https://github.com/sekior11/StressTerm")
            finally:
                bridge.shutdown()

    def test_init_serialization_and_script_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            try:
                init = bridge.get_init_state()
                # Must be 100% JSON serializable (including serial_ports)
                encoded = json.dumps(init)
                self.assertIn("apple", encoded)
                self.assertIsInstance(init["serial_ports"], list)
                for p in init["serial_ports"]:
                    self.assertIsInstance(p, str)

                cmd = f'"{sys.executable}" -c "print(\'[50/100] latency=188.5 qps=420 ERROR timeout\')"'
                bridge.start_script(cmd, tmpdir, 1)

                deadline = time.monotonic() + 5.0
                all_logs = []
                all_anoms = []
                latest_watches = []
                while time.monotonic() < deadline:
                    polled = bridge.poll()
                    json.dumps(polled)  # Must always serialize cleanly
                    s = polled["script"]
                    all_logs.extend(s["logs"])
                    all_anoms.extend(s["anomalies"])
                    latest_watches = s["watches"]
                    if s["status"] in ("done", "error") and all_logs:
                        break
                    time.sleep(0.08)

                self.assertGreaterEqual(len(all_logs), 2)
                self.assertGreaterEqual(len(all_anoms), 1)
                latency_w = next(w for w in latest_watches if w["pattern"] == "latency")
                self.assertEqual(latency_w["latest"], "188.5")
                self.assertTrue(latency_w["alert"])

                # Invalid serial port must fail gracefully, never raise
                res = bridge.toggle_serial("未检测到可用串口", 115200, False)
                self.assertFalse(res["ok"])
            finally:
                bridge.shutdown()

    def test_export_report_streams_disk_log_store(self) -> None:
        import os
        import types
        from unittest.mock import patch

        stub_webview = types.SimpleNamespace(FileDialog=types.SimpleNamespace(SAVE="save"))
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "script_report.txt")
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            try:
                bridge._on_engine_event(
                    "script",
                    {"type": "line", "stream": "stdout", "text": "[10/20] latency=188.5 状态正常"},
                )
                bridge._on_engine_event(
                    "script",
                    {"type": "line", "stream": "stderr", "text": "ERROR: timeout waiting for ack"},
                )

                with patch.dict(sys.modules, {"webview": stub_webview}):
                    # Cancelled dialog returns ok=False without writing
                    bridge.bind_window(types.SimpleNamespace(create_file_dialog=lambda *a, **kw: None))
                    self.assertEqual(bridge.export_report("script"), {"ok": False})
                    self.assertFalse(os.path.exists(out_path))

                    # Valid save path streams full logs via DiskLogStore.write_to
                    bridge.bind_window(types.SimpleNamespace(create_file_dialog=lambda *a, **kw: out_path))
                    res = bridge.export_report("script")
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["path"], out_path)

                with open(out_path, "r", encoding="utf-8") as f:
                    content = f.read()

                self.assertIn(f"=== StressTerm V{__version__} Report (SCRIPT) ===", content)
                self.assertIn("Anomalies: 1 | Total Logs: 2", content)
                self.assertIn("--- WATCH METRICS ---", content)
                self.assertIn("latest=188.5", content)
                self.assertIn("--- ANOMALIES ---", content)
                self.assertIn("ERROR: timeout waiting for ack", content)
                self.assertIn("--- FULL LOGS ---", content)
                self.assertIn("状态正常", content)

                snap = bridge.poll()["script"]
                self.assertTrue(any("报告已导出:" in entry["text"] for entry in snap["logs"]))
            finally:
                bridge.shutdown()


if __name__ == "__main__":
    unittest.main()
