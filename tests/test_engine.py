"""Unit and integration tests for StressTerm engine and UI wiring."""

from __future__ import annotations

import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest

from stressterm.engine import (
    DEFAULT_MAX_LOG_BYTES,
    DEFAULT_MAX_LOG_MB,
    AnomalyDetector,
    AnomalyRule,
    DiskLogStore,
    FilterConfig,
    LogEntry,
    ProcessRunner,
    WatchRule,
    evaluate_threshold,
    format_duration,
    parse_progress,
    strip_ansi,
)
from stressterm.ui import DEFAULT_GITHUB_URL, SettingsDialog, StressTerminalApp


class TestProgressAndAnsi(unittest.TestCase):
    def test_strip_ansi_and_cr(self) -> None:
        raw = "\x1b[31mERROR:\x1b[0m failed"
        self.assertEqual(strip_ansi(raw), "ERROR: failed")
        cr_raw = "loading 10%\rloading 100%"
        self.assertEqual(strip_ansi(cr_raw), "loading 100%")

    def test_parse_progress_formats(self) -> None:
        self.assertEqual(parse_progress("[12/40] running test"), (12, 40, 30.0))
        self.assertEqual(parse_progress("[16:48:12][    1/50 | 总运行 00:00:05] PASS | 页面 3/3 | 平均进入 0.45s"), (1, 50, 2.0))
        self.assertEqual(parse_progress("Step 3 of 10 done"), (3, 10, 30.0))
        self.assertEqual(parse_progress("Progress: 45.5%"), (None, None, 45.5))
        self.assertEqual(parse_progress(" 75%|████████  | 15/20"), (15, 20, 75.0))
        # Should NOT misinterpret dates or unrelated percentage metrics as progress
        self.assertIsNone(parse_progress("2026/12/09 16:40:00 CPU=88%"))


class TestAnomalyDetector(unittest.TestCase):
    def test_default_rules_and_traceback(self) -> None:
        det = AnomalyDetector()
        self.assertEqual(det.check("Normal heartbeat ok"), (False, ""))
        is_anom, rule = det.check("ERROR: frame crc mismatch")
        self.assertTrue(is_anom)
        self.assertEqual(rule, "ERROR")

        is_anom, rule = det.check("TIMEOUT waiting for slave")
        self.assertTrue(is_anom)
        self.assertEqual(rule, "TIMEOUT")

        # Numeric parameter fields like timeout:1 / timeout=5000 must not false-positive
        is_anom, _ = det.check(
            "[ 1965.473800] [31] [ap] [393][pm_mgr]: pm_request_sniff, peer_addr:70:28:7D:A1:AF:A6, max:800, min:400, attempt:4, timeout:1"
        )
        self.assertFalse(is_anom)
        is_anom, _ = det.check("init_uart: baud=115200, timeout=5000")
        self.assertFalse(is_anom)
        # Zero-error status fields like "error code 0" / "fail=0" must not false-positive
        is_anom, _ = det.check("[W][BTH_LE_ADV] Delete advertiser for adv handle 57 error code 0")
        self.assertFalse(is_anom)
        is_anom, _ = det.check("sync summary: error=0, fail: 0, failed=0")
        self.assertFalse(is_anom)
        is_anom, rule = det.check("E [MO_SPP] : SPP read error/EOF: -4095")
        self.assertTrue(is_anom)
        self.assertEqual(rule, "ERROR")
        is_anom, rule = det.check("Connection timed out after 30s")
        self.assertTrue(is_anom)
        self.assertEqual(rule, "TIMEOUT")

        # Multi-line traceback tracking
        self.assertEqual(det.check("Traceback (most recent call last):"), (True, "TRACEBACK"))
        self.assertEqual(det.check('  File "x.py", line 1, in <module>'), (True, "TRACEBACK"))
        self.assertEqual(det.check("RuntimeError: boom"), (True, "TRACEBACK"))
        self.assertEqual(det.check("Next normal line"), (False, ""))

    def test_custom_rule(self) -> None:
        det = AnomalyDetector([AnomalyRule("BUS_ERR", "ARB_LOST", is_regex=False)])
        self.assertEqual(det.check("can0 ARB_LOST detected"), (True, "BUS_ERR"))


class TestWatchRule(unittest.TestCase):
    def test_smart_numeric_extraction_and_threshold(self) -> None:
        w = WatchRule(name="延迟", pattern="latency", is_regex=False, threshold=">100")
        w.compile()

        self.assertFalse(w.process_line("qps=1200", 1))
        self.assertTrue(w.process_line("[1/10] latency=42.5ms qps=1200", 2))
        self.assertEqual(w.hits, 1)
        self.assertEqual(w.latest_num, 42.5)
        self.assertFalse(w.alert_active)

        self.assertTrue(w.process_line("[2/10] latency: 157.5ms", 3))
        self.assertEqual(w.hits, 2)
        self.assertEqual(w.latest_num, 157.5)
        self.assertEqual(w.min_val, 42.5)
        self.assertEqual(w.max_val, 157.5)
        self.assertAlmostEqual(w.avg_val, 100.0)
        self.assertTrue(w.alert_active)

    def test_regex_capture_group_and_count_only(self) -> None:
        w = WatchRule(name="Heap", pattern=r"free_heap=(\d+)KB", is_regex=True, threshold="<100")
        w.compile()
        self.assertTrue(w.process_line("mem status free_heap=80KB", 1))
        self.assertEqual(w.latest_num, 80.0)
        self.assertTrue(w.alert_active)

        w_cnt = WatchRule(name="重传", pattern="RETRY", is_regex=False)
        w_cnt.compile()
        self.assertTrue(w_cnt.process_line("WARN: RETRY packet", 2))
        self.assertEqual(w_cnt.hits, 1)
        self.assertEqual(w_cnt.latest_raw, "#1")

    def test_evaluate_threshold(self) -> None:
        self.assertTrue(evaluate_threshold(101, ">100"))
        self.assertFalse(evaluate_threshold(100, ">100"))
        self.assertTrue(evaluate_threshold(100, ">=100"))
        self.assertTrue(evaluate_threshold(5, "<10"))
        self.assertTrue(evaluate_threshold(0, "==0"))
        self.assertTrue(evaluate_threshold(1, "!=0"))


class TestLogFilter(unittest.TestCase):
    def test_include_exclude_and_quick_modes(self) -> None:
        entries = [
            LogEntry(1, "10:00:00", "stdout", "PASS latency=20ms", False, "", ["延迟"]),
            LogEntry(2, "10:00:01", "stdout", "[DEBUG] heartbeat ok", False, "", []),
            LogEntry(3, "10:00:02", "stderr", "ERROR: timeout", True, "ERROR", []),
        ]

        cfg = FilterConfig(include_text="", exclude_text="heartbeat", is_regex=False, ignore_case=True)
        self.assertEqual(cfg.compile(), "")
        filtered = [e.line_no for e in entries if cfg.matches(e)]
        self.assertEqual(filtered, [1, 3])

        cfg_regex = FilterConfig(include_text=r"PASS|ERROR", is_regex=True)
        self.assertEqual(cfg_regex.compile(), "")
        self.assertEqual([e.line_no for e in entries if cfg_regex.matches(e)], [1, 3])

        cfg_anom = FilterConfig(quick_mode="anomaly")
        self.assertEqual(cfg_anom.compile(), "")
        self.assertEqual([e.line_no for e in entries if cfg_anom.matches(e)], [3])

        cfg_watch = FilterConfig(quick_mode="watch")
        self.assertEqual(cfg_watch.compile(), "")
        self.assertEqual([e.line_no for e in entries if cfg_watch.matches(e)], [1])


class TestProcessRunner(unittest.TestCase):
    def test_repeat_execution_and_output_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            q: queue.Queue[dict] = queue.Queue()
            runner = ProcessRunner(on_event=q.put, session_dir=tmpdir)
            cmd = f'"{sys.executable}" -c "print(\'[1/2] latency=12.5\'); print(\'ERROR: test\')"'
            runner.start(command=cmd, repeat_count=2)

            deadline = time.monotonic() + 10.0
            events = []
            while time.monotonic() < deadline:
                try:
                    ev = q.get(timeout=0.2)
                    events.append(ev)
                    if ev["type"] == "finished":
                        break
                except queue.Empty:
                    pass

            types = [e["type"] for e in events]
            self.assertEqual(types.count("run_start"), 2)
            self.assertEqual(types.count("run_end"), 2)
            self.assertIn("finished", types)
            lines = [e["text"] for e in events if e["type"] == "line"]
            self.assertEqual(lines.count("[1/2] latency=12.5"), 2)
            self.assertEqual(lines.count("ERROR: test"), 2)

    def test_pause_detach_and_resume_across_runners(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            q1: queue.Queue[dict] = queue.Queue()
            r1 = ProcessRunner(on_event=q1.put, session_dir=tmpdir)
            script = "import time; [print(f'[{i}/8] val={i}', flush=True) or time.sleep(0.12) for i in range(1, 9)]"
            r1.start(command=f'"{sys.executable}" -c "{script}"', repeat_count=1)

            seen_before_pause = []
            deadline = time.monotonic() + 6.0
            while len(seen_before_pause) < 2 and time.monotonic() < deadline:
                try:
                    ev = q1.get(timeout=0.2)
                    if ev["type"] == "line":
                        seen_before_pause.append(ev["text"])
                except queue.Empty:
                    pass

            self.assertGreaterEqual(len(seen_before_pause), 2)
            snap = r1.pause(detach=True)
            self.assertIsNotNone(snap)

            # Drain any lines captured during pause
            while True:
                try:
                    ev = q1.get_nowait()
                    if ev["type"] == "line":
                        seen_before_pause.append(ev["text"])
                except queue.Empty:
                    break

            # Verify child process is frozen (no new lines appended while paused)
            size_paused = os.path.getsize(snap["stdout_path"])
            time.sleep(0.35)
            self.assertEqual(os.path.getsize(snap["stdout_path"]), size_paused)

            # A brand new ProcessRunner resumes the suspended process and gets remaining lines
            q2: queue.Queue[dict] = queue.Queue()
            r2 = ProcessRunner(on_event=q2.put, session_dir=tmpdir)
            self.assertTrue(r2.resume_from_snapshot(snap))

            seen_after_resume = []
            deadline2 = time.monotonic() + 8.0
            finished = False
            while time.monotonic() < deadline2:
                try:
                    ev = q2.get(timeout=0.2)
                    if ev["type"] == "line":
                        seen_after_resume.append(ev["text"])
                    elif ev["type"] == "finished":
                        finished = True
                        break
                except queue.Empty:
                    pass

            self.assertTrue(finished)
            combined = seen_before_pause + seen_after_resume
            self.assertEqual(len(combined), 8)
            self.assertEqual(combined[-1], "[8/8] val=8")


class TestDurationFormat(unittest.TestCase):
    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(0), "00:00:00.0")
        self.assertEqual(format_duration(3661.4), "01:01:01.4")


class TestTkAppSmoke(unittest.TestCase):
    def test_ui_instantiation_and_log_pipeline(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            app = StressTerminalApp(
                root,
                initial_cmd="echo ok",
                initial_cwd=".",
                config_path=None,
                session_path=None,
            )
            app._handle_log_line("stdout", "[5/10] latency=200ms qps=900")
            app._handle_log_line("stderr", "ERROR: packet loss")
            app._handle_log_line("stderr", "[致命] 前后台切换: 蓝牙未连接")
            self.assertEqual(len(app.log_entries), 3)
            self.assertEqual(len(app.anomaly_entries), 2)
            self.assertAlmostEqual(app.overall_pct, 50.0)
            # Latency watch rule (>150) should be alerted
            latency_rule = next(w for w in app.watch_rules if w.pattern == "latency")
            self.assertTrue(latency_rule.alert_active)
            self.assertEqual(latency_rule.latest_num, 200.0)
            # Filter to anomaly only
            app.quick_mode_var.set("anomaly")
            app._apply_filter_now()
            self.assertEqual(app.visible_count, 2)
        finally:
            app._cancel_scheduled_callbacks()
            root.destroy()

    def test_ui_exit_pauses_and_reopen_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            sess_path = os.path.join(tmpdir, "sess.json")
            sess_dir = os.path.join(tmpdir, "streams")

            script = "import time; [print(f'[{i}/6] latency={10*i}', flush=True) or time.sleep(0.12) for i in range(1, 7)]"
            cmd = f'"{sys.executable}" -c "{script}"'

            # 1. Start app1, let it emit >=2 lines, then close app1 -> auto-pauses & saves checkpoint
            r1 = tk.Tk()
            r1.withdraw()
            app1 = StressTerminalApp(
                r1,
                initial_cmd=cmd,
                initial_cwd=".",
                config_path=cfg_path,
                session_path=sess_path,
                session_dir=sess_dir,
            )
            app1.start_run()
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                app1._drain_pending_events_sync()
                r1.update()
                if any("[2/6]" in e.text for e in app1.log_entries):
                    break
                time.sleep(0.05)

            self.assertGreater(app1.overall_pct, 0.0)
            app1._on_close()
            self.assertTrue(os.path.exists(sess_path))

            # 2. Open app2 -> restores progress & resumes suspended process until completion
            r2 = tk.Tk()
            r2.withdraw()
            try:
                app2 = StressTerminalApp(
                    r2,
                    config_path=cfg_path,
                    session_path=sess_path,
                    session_dir=sess_dir,
                )
                app2._restore_session_on_startup()
                self.assertEqual(app2.run_status, "running")
                self.assertGreater(len(app2.log_entries), 0)

                deadline2 = time.monotonic() + 8.0
                while time.monotonic() < deadline2:
                    app2._drain_pending_events_sync()
                    r2.update()
                    if app2.run_status in ("done", "error"):
                        break
                    time.sleep(0.05)

                self.assertEqual(app2.run_status, "done")
                self.assertAlmostEqual(app2.overall_pct, 100.0)
                self.assertTrue(any("[6/6]" in e.text for e in app2.log_entries))
                latency_rule = next(w for w in app2.watch_rules if w.pattern == "latency")
                self.assertEqual(latency_rule.hits, 6)
                self.assertEqual(latency_rule.latest_num, 60.0)
            finally:
                if app2.runner.is_running:
                    app2.runner.stop()
                app2._cancel_scheduled_callbacks()
                r2.destroy()

    def test_settings_dialog_and_github_link(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            app = StressTerminalApp(
                root,
                initial_cmd="echo ok",
                config_path=None,
                session_path=None,
            )
            self.assertEqual(app.github_url, DEFAULT_GITHUB_URL)
            dlg = SettingsDialog(
                root,
                auto_pause_on_exit=app.auto_pause_on_exit,
                max_log_entries=app.max_log_entries,
                github_url=app.github_url,
                on_open_anomaly_rules=lambda: None,
                on_save=app._apply_settings,
            )
            self.assertIsNotNone(dlg._github_icon_img)
            self.assertEqual(dlg.link_lbl.cget("text"), "https://github.com/sekior11")
            dlg.auto_pause_var.set(False)
            dlg.max_logs_var.set("25000")
            dlg.github_url_var.set("https://github.com/sekior11/stressterm")
            dlg._save()
            self.assertFalse(app.auto_pause_on_exit)
            self.assertEqual(app.max_log_entries, 25000)
            self.assertEqual(app.github_url, "https://github.com/sekior11/stressterm")
        finally:
            app._cancel_scheduled_callbacks()
            root.destroy()



class TestDiskLogStoreAndCaps(unittest.TestCase):
    def test_default_cap_is_1gb(self) -> None:
        self.assertEqual(DEFAULT_MAX_LOG_MB, 1024)
        self.assertEqual(DEFAULT_MAX_LOG_BYTES, 1024 * 1024 * 1024)

    def test_disk_log_store_ring_eviction_and_utf8_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store_dir = os.path.join(tmpdir, "ring_store")
            store = DiskLogStore(storage_dir=store_dir, max_bytes=4096, segment_bytes=1024)
            try:
                for i in range(1, 201):
                    store.append(f"[12:00:00.000] #{i} 中文压测日志 payload_{i:04d}_" + ("X" * 32))

                self.assertLessEqual(store.total_bytes, 4096)
                self.assertGreater(store.dropped_lines, 0)
                self.assertGreater(store.total_lines, 0)

                text = store.read_text()
                self.assertIn("payload_0200_", text)
                self.assertNotIn("payload_0001_", text)
                self.assertIn("中文压测日志", text)

                # Verify streaming to text file with tiny chunk_size preserves multi-byte UTF-8
                out_txt = os.path.join(tmpdir, "out.txt")
                with open(out_txt, "w", encoding="utf-8") as f:
                    written = store.write_to(f, chunk_size=17)
                self.assertEqual(written, store.total_bytes)
                with open(out_txt, "r", encoding="utf-8") as f:
                    self.assertEqual(f.read(), text)

                # Lowering max_bytes immediately evicts oldest segments
                store.set_max_bytes(2048)
                self.assertLessEqual(store.total_bytes, 2048)

                store.clear()
                self.assertEqual(store.total_bytes, 0)
                self.assertEqual(store.total_lines, 0)
            finally:
                store.close(cleanup=True)
            self.assertFalse(os.path.exists(store_dir))

    def test_process_runner_stream_file_cap(self) -> None:
        events: list[dict] = []
        done = threading.Event()

        def on_event(ev: dict) -> None:
            events.append(ev)
            if ev.get("type") == "finished":
                done.set()

        with tempfile.TemporaryDirectory() as tmpdir:
            runner = ProcessRunner(on_event=on_event, session_dir=tmpdir, max_stream_bytes=2048)
            script = "import time; [print(f'line_{i:03d}_' + 'A'*80, flush=True) or time.sleep(0.005) for i in range(60)]"
            runner.start(f'"{sys.executable}" -c "{script}"', repeat_count=1, cwd=".")
            self.assertTrue(done.wait(timeout=10.0))

            lines = [e["text"] for e in events if e.get("type") == "line"]
            self.assertEqual(len(lines), 60)
            self.assertTrue(lines[-1].startswith("line_059_"))
            # Stream file was trimmed once consumed past max_stream_bytes
            self.assertLess(os.path.getsize(runner._stdout_path), 2048)

    def test_ui_dual_mode_1gb_default_and_disk_export_beyond_memory_limit(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            sess_dir = os.path.join(tmpdir, "streams")
            serial_dir = os.path.join(tmpdir, "serial_logs")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=cfg_path,
                    session_path=None,
                    session_dir=sess_dir,
                    serial_log_dir=serial_dir,
                )
                # Both script & serial modes default to 1 GB (1024 MB)
                self.assertEqual(app.max_log_size_mb, 1024)
                self.assertEqual(app.max_log_bytes, 1024 * 1024 * 1024)
                self.assertEqual(app._ws("script").log_store.max_bytes, 1024 * 1024 * 1024)
                self.assertEqual(app._ws("serial").log_store.max_bytes, 1024 * 1024 * 1024)
                self.assertEqual(app.runner.max_stream_bytes, 1024 * 1024 * 1024)

                # Set small in-memory display cap (50 lines) and emit 120 lines in each mode
                app.max_log_entries = 50
                for i in range(1, 121):
                    app._handle_log_line("stdout", f"script_entry_{i:03d}", mode="script")
                    app._handle_log_line("serial_rx", f"serial_entry_{i:03d}", mode="serial")

                # Memory buffer trimmed to 50, but DiskLogStore retains all 120 lines
                self.assertEqual(len(app._ws("script").log_entries), 50)
                self.assertEqual(len(app._ws("serial").log_entries), 50)
                self.assertEqual(app._ws("script").log_store.total_lines, 120)
                self.assertEqual(app._ws("serial").log_store.total_lines, 120)

                # Export script report -> contains both oldest (#1) and newest (#120)
                script_report = os.path.join(tmpdir, "script_report.txt")
                app._write_report_to_file("script", script_report)
                with open(script_report, "r", encoding="utf-8") as f:
                    sc_content = f.read()
                self.assertIn("script_entry_001", sc_content)
                self.assertIn("script_entry_120", sc_content)
                self.assertIn("1.00 GB", sc_content)

                # Auto-save serial log -> contains both oldest (#1) and newest (#120)
                app._serial_unsaved = True
                saved_serial = app._auto_save_serial_log()
                self.assertIsNotNone(saved_serial)
                with open(saved_serial, "r", encoding="utf-8") as f:
                    sr_content = f.read()
                self.assertIn("serial_entry_001", sr_content)
                self.assertIn("serial_entry_120", sr_content)

                # SettingsDialog updates max_log_size_mb for both modes and persists on close
                dlg = SettingsDialog(
                    root,
                    auto_pause_on_exit=app.auto_pause_on_exit,
                    max_log_entries=app.max_log_entries,
                    github_url=app.github_url,
                    on_open_anomaly_rules=lambda: None,
                    on_save=app._apply_settings,
                    max_log_size_mb=app.max_log_size_mb,
                    on_save_log_limit=app._apply_log_limit,
                )
                dlg.max_log_mb_var.set("512")
                dlg._save()
                self.assertEqual(app.max_log_size_mb, 512)
                self.assertEqual(app._ws("script").log_store.max_bytes, 512 * 1024 * 1024)
                self.assertEqual(app._ws("serial").log_store.max_bytes, 512 * 1024 * 1024)
                self.assertEqual(app.runner.max_stream_bytes, 512 * 1024 * 1024)

                app._on_close()
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                self.assertEqual(cfg["max_log_size_mb"], 512)
            finally:
                try:
                    if root.winfo_exists():
                        app._cancel_scheduled_callbacks()
                        root.destroy()
                except Exception:
                    pass


    def test_unlimited_line_cap_evicts_by_byte_size_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sess_dir = os.path.join(tmpdir, "streams")
            root = tk.Tk()
            root.withdraw()
            try:
                app = StressTerminalApp(
                    root,
                    config_path=None,
                    session_path=None,
                    session_dir=sess_dir,
                )
                # Default is 0 (no fixed line cap, governed by byte size cap)
                self.assertEqual(app.max_log_entries, 0)

                # Shrink byte cap to 4096 bytes for fast verification
                ws_script = app._ws("script")
                ws_script.log_store.set_max_bytes(4096)

                for i in range(1, 151):
                    app._handle_log_line("stdout", f"row_{i:03d}_" + ("Z" * 48), mode="script")

                self.assertLessEqual(ws_script.log_store.total_bytes, 4096)
                self.assertGreater(ws_script.log_store.dropped_lines, 0)
                # Memory entries and terminal widget stayed synced with byte-size eviction
                self.assertEqual(len(ws_script.log_entries), ws_script.log_store.total_lines)
                self.assertTrue(ws_script.log_entries[-1].text.startswith("row_150_"))
                self.assertFalse(ws_script.log_entries[0].text.startswith("row_001_"))
                term_content = ws_script.term_text.get("1.0", "end")
                self.assertIn("row_150_", term_content)
                self.assertNotIn("row_001_", term_content)

                # SettingsDialog accepts 0 (unlimited)
                dlg = SettingsDialog(
                    root,
                    auto_pause_on_exit=app.auto_pause_on_exit,
                    max_log_entries=25000,
                    github_url=app.github_url,
                    on_open_anomaly_rules=lambda: None,
                    on_save=app._apply_settings,
                    max_log_size_mb=app.max_log_size_mb,
                    on_save_log_limit=app._apply_log_limit,
                )
                dlg.max_logs_var.set("0")
                dlg._save()
                self.assertEqual(app.max_log_entries, 0)
            finally:
                try:
                    if root.winfo_exists():
                        app._cancel_scheduled_callbacks()
                        root.destroy()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
