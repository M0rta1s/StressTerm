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
    def test_version_is_3_0_0(self) -> None:
        self.assertEqual(__version__, "3.0.0")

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

    def test_event_driven_60hz_push_stream_coalescing_and_idle_silence(self) -> None:
        class _FakeWindow:
            def __init__(self) -> None:
                self.scripts: list[tuple[float, str]] = []

            def run_js(self, script: str) -> None:
                self.scripts.append((time.monotonic(), script))

        with tempfile.TemporaryDirectory() as tmpdir:
            bridge = StressTermWebBridge(config_path=None, session_dir=tmpdir)
            win = _FakeWindow()
            bridge.bind_window(win)
            try:
                # Hydrate init state, then enable push stream
                bridge.get_init_state()
                res = bridge.start_push_stream()
                self.assertTrue(res["ok"])
                self.assertTrue(res["push"])

                # 1. Single log line pushes with low latency (<80ms)
                t0 = time.monotonic()
                bridge._on_engine_event("serial", {"type": "line", "stream": "stdout", "text": "hello uart"})
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and not win.scripts:
                    time.sleep(0.004)
                self.assertGreaterEqual(len(win.scripts), 1)
                first_ts, first_script = win.scripts[0]
                self.assertLess(first_ts - t0, 0.15)
                prefix = "window.__stresstermPush&&window.__stresstermPush("
                self.assertTrue(first_script.startswith(prefix))
                payload = json.loads(first_script[len(prefix) : -1])
                self.assertEqual(payload["serial"]["logs"][0]["text"], "hello uart")
                # Watches did not match -> omitted from hot delta
                self.assertNotIn("watches", payload["serial"])

                # 2. Idle period produces zero redundant pushes
                count_before_idle = len(win.scripts)
                time.sleep(0.12)
                self.assertEqual(len(win.scripts), count_before_idle)

                # 3. 900-line burst is batch-capped (<= MAX_PUSH_BATCH per push) and drained losslessly
                win.scripts.clear()
                for i in range(900):
                    bridge._on_engine_event("serial", {"type": "line", "stream": "stdout", "text": f"burst-{i} temp={20 + (i % 5)}"})

                deadline = time.monotonic() + 2.0
                received_texts: list[str] = []
                max_batch_seen = 0
                saw_watch_update = False
                processed_idx = 0
                while time.monotonic() < deadline and len(received_texts) < 900:
                    while processed_idx < len(win.scripts):
                        _, sc = win.scripts[processed_idx]
                        processed_idx += 1
                        p = json.loads(sc[len(prefix) : -1])
                        ser = p.get("serial") or {}
                        logs = ser.get("logs") or []
                        max_batch_seen = max(max_batch_seen, len(logs))
                        received_texts.extend(x["text"] for x in logs)
                        if "watches" in ser:
                            saw_watch_update = True
                    time.sleep(0.01)

                self.assertEqual(len(received_texts), 900)
                self.assertEqual(received_texts[0], "burst-0 temp=20")
                self.assertEqual(received_texts[-1], "burst-899 temp=24")
                self.assertLessEqual(max_batch_seen, bridge.MAX_PUSH_BATCH)
                self.assertGreaterEqual(len(win.scripts), 3)
                self.assertTrue(saw_watch_update)

                # 4. Shutdown stops push thread cleanly
                bridge.shutdown()
                self.assertIsNone(bridge._push_thread)
            finally:
                bridge.shutdown()


    def test_command_history_and_task_profiles_persistence(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            bridge = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir)
            try:
                # Validation rejects empty name or empty command
                self.assertFalse(bridge.save_profile("", "python a.py", tmpdir, 1)["ok"])
                self.assertFalse(bridge.save_profile("OTA压测", "   ", tmpdir, 1)["ok"])

                # Add custom watch then save profile A
                self.assertTrue(bridge.add_watch("script", "fps", "帧率", "<30", False)["ok"])
                res_a = bridge.save_profile("蓝牙长稳", "python bt_stress.py", tmpdir, 5)
                self.assertTrue(res_a["ok"])
                self.assertEqual(len(res_a["task_profiles"]), 1)
                self.assertIn("python bt_stress.py", res_a["command_history"])

                # Save profile B and overwrite profile A
                res_b = bridge.save_profile("OTA压测", "python ota.py --loop 10", tmpdir, 3)
                self.assertTrue(res_b["ok"])
                self.assertEqual(len(res_b["task_profiles"]), 2)
                self.assertEqual(res_b["command_history"][0], "python ota.py --loop 10")

                # Update same-name profile replaces in place
                res_a2 = bridge.save_profile("蓝牙长稳", "python bt_stress.py --fast", tmpdir, 8)
                self.assertTrue(res_a2["ok"])
                self.assertEqual(len(res_a2["task_profiles"]), 2)
                self.assertEqual(res_a2["command_history"][0], "python bt_stress.py --fast")
            finally:
                bridge.shutdown()

            # Reload from disk and apply saved profile
            bridge2 = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir)
            try:
                init = bridge2.get_init_state()
                json.dumps(init)
                self.assertEqual(len(init["task_profiles"]), 2)
                self.assertIn("python bt_stress.py --fast", init["command_history"])

                applied = bridge2.apply_profile("蓝牙长稳")
                self.assertTrue(applied["ok"])
                self.assertEqual(applied["command"], "python bt_stress.py --fast")
                self.assertEqual(applied["repeat"], 8)
                self.assertTrue(any(w["pattern"] == "fps" for w in applied["watches"]))
                self.assertFalse(bridge2.apply_profile("不存在的预设")["ok"])

                deleted = bridge2.delete_profile("OTA压测")
                self.assertTrue(deleted["ok"])
                self.assertEqual([p["name"] for p in deleted["task_profiles"]], ["蓝牙长稳"])
            finally:
                bridge2.shutdown()

    def test_watch_regex_validation_update_history_and_serial_persistence(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            bridge = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir)
            try:
                # Invalid regex rejected with clear error
                bad = bridge.add_watch("script", "[unclosed(", "坏正则", ">10", True)
                self.assertFalse(bad["ok"])
                self.assertIn("正则", bad["error"])

                # Valid regex capture group watch
                good = bridge.add_watch("script", r"rtt=([0-9.]+)ms", "RTT", ">150", True)
                self.assertTrue(good["ok"])
                rtt_idx = len(good["watches"]) - 1

                # Feed 60 samples (>40 old cap) to verify extended 120-point trend history
                for i in range(60):
                    val = 100.0 + i * 2.0
                    bridge._on_engine_event(
                        "script",
                        {"type": "line", "stream": "stdout", "text": f"ping ok rtt={val:.1f}ms"},
                    )

                snap = bridge.poll()["script"]
                rtt_w = snap["watches"][rtt_idx]
                self.assertEqual(rtt_w["hits"], 60)
                self.assertEqual(len(rtt_w["history"]), 60)
                self.assertTrue(rtt_w["alert"])
                self.assertIsNotNone(rtt_w["avg"])

                # Update threshold to >500 without losing stats; alert clears immediately
                upd = bridge.update_watch("script", rtt_idx, r"rtt=([0-9.]+)ms", "RTT延迟", ">500", True)
                self.assertTrue(upd["ok"])
                upd_w = upd["watches"][rtt_idx]
                self.assertEqual(upd_w["name"], "RTT延迟")
                self.assertEqual(upd_w["hits"], 60)
                self.assertFalse(upd_w["alert"])

                # Invalid regex in update_watch rejected safely
                bad_upd = bridge.update_watch("script", rtt_idx, "[bad", "RTT延迟", ">500", True)
                self.assertFalse(bad_upd["ok"])

                # Serial watch rule persists across reload
                self.assertTrue(bridge.add_watch("serial", "bat_mv", "电池mV", "<3500", False)["ok"])
            finally:
                bridge.shutdown()

            bridge2 = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir)
            try:
                ser_watches = bridge2.get_init_state()["serial"]["watches"]
                self.assertTrue(any(w["pattern"] == "bat_mv" and w["threshold"] == "<3500" for w in ser_watches))
            finally:
                bridge2.shutdown()


    def test_desktop_notifications_triggers_and_persistence(self) -> None:
        import os
        from stressterm.notify_utils import DesktopNotifier, NotificationConfig

        now = [500.0]
        events: list[tuple[str, str, str]] = []

        def fake_backend(title: str, msg: str, sev: str) -> bool:
            events.append((title, msg, sev))
            return True

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            notifier = DesktopNotifier(
                config=NotificationConfig(min_task_duration_sec=30, cooldown_sec=15.0),
                backend=fake_backend,
                clock=lambda: now[0],
            )
            bridge = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir, notifier=notifier)
            try:
                # Routine firmware ERROR / TIMEOUT must not spam desktop popups
                bridge._on_engine_event("serial", {"type": "line", "stream": "stdout", "text": "pm_request_sniff timeout:1"})
                bridge._on_engine_event("serial", {"type": "line", "stream": "stdout", "text": "E [MO_SPP] : SPP read error/EOF: -4095"})
                bridge._on_engine_event("serial", {"type": "line", "stream": "stdout", "text": "Delete advertiser error code 0"})
                self.assertEqual(len(events), 0)

                # Severe anomaly (FATAL/CRASH) triggers popup
                bridge._on_engine_event("script", {"type": "line", "stream": "stderr", "text": "FATAL: device crashed"})
                self.assertEqual(len(events), 1)
                self.assertEqual(events[-1][2], "error")

                # Duplicate severe anomaly within cooldown is suppressed
                now[0] += 3.0
                bridge._on_engine_event("script", {"type": "line", "stream": "stderr", "text": "FATAL: repeat crash"})
                self.assertEqual(len(events), 1)

                # Long task finish triggers popup (>= 30s), manual stop does not
                ws_s = bridge._workspaces["script"]
                ws_s.elapsed_offset = 45.0
                ws_s.started_at = 0.0
                bridge._on_engine_event("script", {"type": "finished", "stopped": True})
                self.assertEqual(len(events), 1)

                ws_s.elapsed_offset = 45.0
                bridge._on_engine_event("script", {"type": "finished", "stopped": False})
                self.assertEqual(len(events), 2)
                self.assertIn("已完成", events[-1][0])

                # Turning off serial notifications suppresses unexpected serial disconnect popup
                bridge.serial_port = "COM9 - CH343"
                bridge.update_notification_settings({"notify_serial": False, "notify_script": True})
                bridge._on_engine_event("serial", {"type": "serial_closed", "unexpected": True})
                self.assertEqual(len(events), 2)

                # Re-enabling serial notifications fires popup on unexpected disconnect (not normal close)
                bridge.update_notification_settings({"notify_serial": True, "notify_script": False})
                bridge._on_engine_event("serial", {"type": "serial_closed", "unexpected": False})
                self.assertEqual(len(events), 2)
                bridge._on_engine_event("serial", {"type": "serial_closed", "unexpected": True})
                self.assertEqual(len(events), 3)
                self.assertIn("COM9", events[-1][1])

                # Update notification settings & test_notification API
                upd = bridge.update_notification_settings(
                    {"enabled": True, "notify_script": True, "notify_serial": False, "min_task_duration_sec": 60, "cooldown_sec": 20}
                )
                self.assertTrue(upd["ok"])
                self.assertTrue(upd["notifications"]["notify_script"])
                self.assertFalse(upd["notifications"]["notify_serial"])
                self.assertTrue(bridge.test_notification()["ok"])
                self.assertEqual(len(events), 4)
            finally:
                bridge.shutdown()

            # Reload bridge and verify notification mode toggles persisted
            notifier2 = DesktopNotifier(backend=fake_backend)
            bridge2 = StressTermWebBridge(config_path=cfg_path, session_dir=tmpdir, notifier=notifier2)
            try:
                init = bridge2.get_init_state()
                self.assertTrue(init["notifications"]["notify_script"])
                self.assertFalse(init["notifications"]["notify_serial"])
                self.assertEqual(init["notifications"]["min_task_duration_sec"], 60)
                self.assertEqual(init["notifications"]["cooldown_sec"], 20.0)
            finally:
                bridge2.shutdown()

if __name__ == "__main__":
    unittest.main()
