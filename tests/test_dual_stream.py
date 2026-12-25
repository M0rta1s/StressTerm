"""Unit tests for StressTerm V3.0 Module A: Dual-stream timeline, millisecond causal correlation & Cross-Channel Expect."""

from __future__ import annotations

import os
import tempfile
import unittest

from stressterm.dual_stream import CrossChannelExpectRule, DualStreamCoordinator
from stressterm.engine import LogEntry
from stressterm.web_app import StressTermWebBridge


class TestDualStreamModuleA(unittest.TestCase):
    def test_unified_timeline_merges_and_orders_by_ts_ms(self) -> None:
        s_entries = [
            LogEntry(1, "10:00:00.100", "stdout", "script_a", ts_ms=1000),
            LogEntry(2, "10:00:00.300", "stdout", "script_b", ts_ms=1300),
        ]
        ser_entries = [
            LogEntry(1, "10:00:00.200", "stdout", "serial_1", ts_ms=1200),
            LogEntry(2, "10:00:00.250", "stdout", "serial_2", ts_ms=1250),
        ]
        timeline = DualStreamCoordinator.build_unified_timeline(s_entries, ser_entries, limit=10)
        self.assertEqual([t["text"] for t in timeline], ["script_a", "serial_1", "serial_2", "script_b"])
        self.assertEqual([t["channel"] for t in timeline], ["script", "serial", "serial", "script"])

    def test_correlate_window_finds_matches_nearest_and_closest_outside(self) -> None:
        coord = DualStreamCoordinator(window_ms=500)
        s_entries = [
            LogEntry(1, "10:00:01.000", "stdout", "start", ts_ms=10000),
            LogEntry(2, "10:00:02.000", "stderr", "ERROR: sync timeout", is_anomaly=True, anomaly_rule="TIMEOUT", ts_ms=11000),
        ]
        ser_entries = [
            LogEntry(1, "10:00:00.100", "stdout", "boot", ts_ms=9100),
            LogEntry(2, "10:00:01.850", "stdout", "dma warn", ts_ms=10850),
            LogEntry(3, "10:00:02.040", "stderr", "FIFO overflow", is_anomaly=True, anomaly_rule="ERROR", ts_ms=11040),
            LogEntry(4, "10:00:03.500", "stdout", "later", ts_ms=12500),
        ]

        res = coord.correlate_window("script", 2, s_entries, ser_entries, window_ms=500)
        self.assertTrue(res["ok"])
        self.assertEqual(res["target_channel"], "serial")
        self.assertEqual(res["match_line_nos"], [2, 3])
        self.assertEqual(res["nearest"]["line_no"], 3)
        self.assertEqual(res["nearest"]["delta_ms"], 40)
        self.assertIsNone(res["closest_outside"])

        # Tight window (20ms) should miss all and report closest_outside
        tight = coord.correlate_window("script", 2, s_entries, ser_entries, window_ms=20)
        self.assertTrue(tight["ok"])
        self.assertEqual(tight["matches"], [])
        self.assertIsNone(tight["nearest"])
        self.assertEqual(tight["closest_outside"]["line_no"], 3)
        self.assertEqual(tight["closest_outside"]["delta_ms"], 40)

    def test_cross_channel_expect_pass_timeout_regex_and_negate(self) -> None:
        coord = DualStreamCoordinator()
        r_pos = coord.add_rule(
            name="OTA握手",
            trigger_channel="script",
            trigger_pattern="send_ota",
            expect_channel="serial",
            expect_pattern=r"OTA_ACK\s+v\d+",
            timeout_ms=1000,
            is_regex=True,
        )
        r_neg = coord.add_rule(
            name="休眠无重启",
            trigger_channel="script",
            trigger_pattern="enter_sleep",
            expect_channel="serial",
            expect_pattern="WDT_RESET",
            timeout_ms=800,
            negate=True,
        )

        # Positive rule triggers and passes within 120ms
        self.assertEqual(coord.on_log("script", LogEntry(1, "10:00:00.000", "stdout", "cmd: send_ota", ts_ms=5000)), [])
        self.assertEqual(r_pos.triggered_count, 1)
        self.assertEqual(r_pos.pending_count, 1)
        passed = coord.on_log("serial", LogEntry(1, "10:00:00.120", "stdout", "MCU OTA_ACK v2", ts_ms=5120))
        self.assertEqual(len(passed), 1)
        self.assertTrue(passed[0].passed)
        self.assertEqual(passed[0].reason, "matched")
        self.assertEqual(passed[0].latency_ms, 120)
        self.assertEqual(r_pos.passed_count, 1)
        self.assertEqual(r_pos.pending_count, 0)

        # Positive rule triggers and times out
        coord.on_log("script", LogEntry(2, "10:00:02.000", "stdout", "cmd: send_ota", ts_ms=7000))
        expired = coord.check_timeouts(now_ms=8500)
        self.assertEqual(len(expired), 1)
        self.assertFalse(expired[0].passed)
        self.assertEqual(expired[0].reason, "timeout")
        self.assertEqual(r_pos.failed_count, 1)

        # Negate rule: window elapses without forbidden pattern -> PASS
        coord.on_log("script", LogEntry(3, "10:00:05.000", "stdout", "enter_sleep ok", ts_ms=10000))
        neg_ok = coord.check_timeouts(now_ms=11000)
        self.assertEqual(len(neg_ok), 1)
        self.assertTrue(neg_ok[0].passed)
        self.assertEqual(neg_ok[0].reason, "forbidden_clear")
        self.assertEqual(r_neg.passed_count, 1)

        # Negate rule: forbidden pattern arrives inside window -> FAIL
        coord.on_log("script", LogEntry(4, "10:00:07.000", "stdout", "enter_sleep ok", ts_ms=12000))
        neg_fail = coord.on_log("serial", LogEntry(2, "10:00:07.150", "stderr", "MCU WDT_RESET!", ts_ms=12150))
        self.assertEqual(len(neg_fail), 1)
        self.assertFalse(neg_fail[0].passed)
        self.assertEqual(neg_fail[0].reason, "forbidden_matched")
        self.assertEqual(r_neg.failed_count, 1)

        # Validation error on invalid regex
        with self.assertRaises(ValueError):
            CrossChannelExpectRule.from_dict(
                {
                    "name": "bad",
                    "trigger_channel": "script",
                    "trigger_pattern": "[unclosed",
                    "expect_channel": "serial",
                    "expect_pattern": "ok",
                    "is_regex": True,
                }
            )

    def test_bridge_dual_mode_correlation_expect_anomaly_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            b1 = StressTermWebBridge(config_path=cfg, session_dir=os.path.join(tmp, "sess"))
            try:
                self.assertEqual(b1.set_mode("dual")["active_mode"], "dual")
                self.assertEqual(b1.set_dual_window_ms(300)["window_ms"], 300)

                add_res = b1.add_expect_rule(
                    name="重启握手",
                    trigger_channel="script",
                    trigger_pattern="reboot_now",
                    expect_channel="serial",
                    expect_pattern="BOOT_OK",
                    timeout_ms=200,
                )
                self.assertTrue(add_res["ok"])

                # Inject synchronized logs across channels
                e_scr = b1._append_line("script", "stdout", "sending reboot_now", _ts_ms_override=20000)
                e_ser = b1._append_line("serial", "stdout", "MCU BOOT_OK ready", _ts_ms_override=20085)
                corr = b1.correlate_dual_event("script", e_scr.line_no, window_ms=300)
                self.assertTrue(corr["ok"])
                self.assertEqual(corr["match_line_nos"], [e_ser.line_no])
                self.assertEqual(corr["nearest"]["delta_ms"], 85)
                self.assertEqual(b1.dual.summary()["passed"], 1)

                # Trigger an expect timeout -> must auto-pin CROSS_EXPECT_FAIL anomaly on serial
                b1._append_line("script", "stdout", "sending reboot_now again", _ts_ms_override=30000)
                expired = b1.dual.check_timeouts(now_ms=30500)
                b1._handle_expect_results(expired)
                ser_anoms = list(b1._workspaces["serial"].anomaly_entries)
                self.assertTrue(any(a.anomaly_rule == "CROSS_EXPECT_FAIL" for a in ser_anoms))
            finally:
                b1.shutdown()

            # Re-open and verify dual mode, window_ms, and expect_rules persisted cleanly
            b2 = StressTermWebBridge(config_path=cfg, session_dir=os.path.join(tmp, "sess2"))
            try:
                init = b2.get_init_state()
                self.assertEqual(init["active_mode"], "dual")
                self.assertEqual(init["dual"]["window_ms"], 300)
                self.assertEqual(init["dual"]["rule_count"], 1)
                self.assertEqual(init["dual"]["rules"][0]["name"], "重启握手")
            finally:
                b2.shutdown()


if __name__ == "__main__":
    unittest.main()
