"""End-to-end tests for StressTermWebBridge (JSON serialization, subprocess, watches, anomalies, serial safety)."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest

from stressterm.web_app import StressTermWebBridge


class TestWebBridge(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
