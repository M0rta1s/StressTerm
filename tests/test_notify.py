"""Unit tests for StressTerm desktop notifications (policy, severity, cooldown)."""

from __future__ import annotations

import unittest

from stressterm.notify_utils import DesktopNotifier, NotificationConfig, is_severe_anomaly


class TestDesktopNotifications(unittest.TestCase):
    def test_severe_anomaly_classification(self) -> None:
        self.assertTrue(is_severe_anomaly("CRASH", "Segmentation fault"))
        self.assertTrue(is_severe_anomaly("EXIT_CODE", "进程异常退出 (EXIT_CODE=1)"))
        self.assertTrue(is_severe_anomaly("ERROR", "ERROR: write failed"))
        self.assertTrue(is_severe_anomaly("EXCEPTION", "Traceback (most recent call last):"))
        self.assertTrue(is_severe_anomaly("致命/异常", "[致命] 设备无响应"))
        # Routine timeout without fatal keywords should not spam as severe
        self.assertFalse(is_severe_anomaly("TIMEOUT", "pm_request_sniff timeout:1"))
        # Timeout containing FATAL/PANIC keyword still escalates as severe
        self.assertTrue(is_severe_anomaly("TIMEOUT", "FATAL: watchdog timeout panic"))

    def test_config_roundtrip_and_clamping(self) -> None:
        cfg = NotificationConfig.from_dict(
            {
                "enabled": False,
                "on_task_done": True,
                "min_task_duration_sec": -10,
                "on_severe_anomaly": True,
                "on_serial_disconnect": False,
                "cooldown_sec": -5.0,
            }
        )
        d = cfg.to_dict()
        self.assertFalse(d["enabled"])
        self.assertEqual(d["min_task_duration_sec"], 0)
        self.assertEqual(d["cooldown_sec"], 0.0)
        self.assertFalse(d["on_serial_disconnect"])

    def test_task_done_threshold_cooldown_and_serial_disconnect(self) -> None:
        now = [100.0]
        sent: list[tuple[str, str, str]] = []

        def fake_backend(title: str, msg: str, sev: str) -> bool:
            sent.append((title, msg, sev))
            return True

        notifier = DesktopNotifier(
            config=NotificationConfig(
                enabled=True,
                on_task_done=True,
                min_task_duration_sec=30,
                on_severe_anomaly=True,
                on_serial_disconnect=True,
                cooldown_sec=15.0,
            ),
            backend=fake_backend,
            clock=lambda: now[0],
        )

        # Short task (<30s) does not trigger popup
        self.assertFalse(notifier.notify_task_finished(12.4, "00:00:12", 1, 0, "python quick.py"))
        self.assertEqual(len(sent), 0)

        # Long task (>=30s) triggers popup
        self.assertTrue(notifier.notify_task_finished(45.2, "00:00:45", 3, 2, "python stress.py"))
        self.assertEqual(len(sent), 1)
        self.assertIn("已完成", sent[-1][0])
        self.assertEqual(sent[-1][2], "warning")

        # Severe anomaly fires once, then throttled within 15s cooldown
        self.assertTrue(notifier.notify_severe_anomaly("script", "ERROR", 10, "ERROR: disk full"))
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[-1][2], "error")

        now[0] += 5.0
        self.assertFalse(notifier.notify_severe_anomaly("script", "ERROR", 11, "ERROR: disk full again"))
        self.assertEqual(len(sent), 2)

        # Different rule name still fires immediately
        self.assertTrue(notifier.notify_severe_anomaly("script", "CRASH", 12, "Segmentation fault"))
        self.assertEqual(len(sent), 3)

        # After cooldown expires, ERROR fires again
        now[0] += 16.0
        self.assertTrue(notifier.notify_severe_anomaly("script", "ERROR", 13, "ERROR: still failing"))
        self.assertEqual(len(sent), 4)

        # Unexpected serial disconnect fires warning
        self.assertTrue(notifier.notify_serial_disconnected("COM11"))
        self.assertEqual(len(sent), 5)
        self.assertIn("COM11", sent[-1][1])
        self.assertEqual(sent[-1][2], "warning")

        # Disabling master switch blocks regular triggers, while send_test still works
        notifier.update_config({"enabled": False})
        self.assertFalse(notifier.notify_task_finished(120.0, "00:02:00", 1, 0))
        self.assertFalse(notifier.notify_serial_disconnected("COM12"))
        self.assertTrue(notifier.send_test())
        self.assertEqual(len(sent), 6)


if __name__ == "__main__":
    unittest.main()
