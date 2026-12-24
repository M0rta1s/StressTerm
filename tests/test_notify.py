"""Unit tests for StressTerm desktop notifications (policy, severity, cooldown, mode toggles)."""

from __future__ import annotations

import unittest

from stressterm.notify_utils import DesktopNotifier, NotificationConfig, is_severe_anomaly


class TestDesktopNotifications(unittest.TestCase):
    def test_severe_anomaly_classification(self) -> None:
        self.assertTrue(is_severe_anomaly("CRASH", "Segmentation fault"))
        self.assertTrue(is_severe_anomaly("EXIT_CODE", "进程异常退出 (EXIT_CODE=1)"))
        self.assertTrue(is_severe_anomaly("EXCEPTION", "Traceback (most recent call last):"))
        self.assertTrue(is_severe_anomaly("致命/异常", "[致命] 设备无响应"))
        # Routine non-fatal firmware ERROR/failed or TIMEOUT should not spam desktop popups
        self.assertFalse(is_severe_anomaly("ERROR", "E [MO_SPP] : SPP read error/EOF: -4095"))
        self.assertFalse(is_severe_anomaly("ERROR", "E PROTO_AD: dispatch biz=45 failed, ret=1"))
        self.assertFalse(is_severe_anomaly("TIMEOUT", "pm_request_sniff timeout:1"))
        # ERROR or TIMEOUT containing FATAL/CRITICAL/PANIC/CRASH escalates as severe
        self.assertTrue(is_severe_anomaly("ERROR", "FATAL: kernel panic during eMMC write"))
        self.assertTrue(is_severe_anomaly("TIMEOUT", "FATAL: watchdog timeout panic"))

    def test_config_roundtrip_and_clamping(self) -> None:
        cfg = NotificationConfig.from_dict(
            {
                "enabled": False,
                "notify_script": True,
                "notify_serial": False,
                "on_task_done": True,
                "min_task_duration_sec": -10,
                "on_severe_anomaly": True,
                "on_serial_disconnect": False,
                "cooldown_sec": -5.0,
            }
        )
        d = cfg.to_dict()
        self.assertFalse(d["enabled"])
        self.assertTrue(d["notify_script"])
        self.assertFalse(d["notify_serial"])
        self.assertEqual(d["min_task_duration_sec"], 0)
        self.assertEqual(d["cooldown_sec"], 0.0)
        self.assertFalse(d["on_serial_disconnect"])

    def test_task_done_threshold_cooldown_and_mode_toggles(self) -> None:
        now = [100.0]
        sent: list[tuple[str, str, str]] = []

        def fake_backend(title: str, msg: str, sev: str) -> bool:
            sent.append((title, msg, sev))
            return True

        notifier = DesktopNotifier(
            config=NotificationConfig(
                enabled=True,
                notify_script=True,
                notify_serial=True,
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
        self.assertTrue(notifier.notify_severe_anomaly("script", "CRASH", 10, "Segmentation fault"))
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[-1][2], "error")

        now[0] += 5.0
        self.assertFalse(notifier.notify_severe_anomaly("script", "CRASH", 11, "Segmentation fault again"))
        self.assertEqual(len(sent), 2)

        # Different rule name still fires immediately
        self.assertTrue(notifier.notify_severe_anomaly("script", "EXIT_CODE", 12, "EXIT_CODE=1"))
        self.assertEqual(len(sent), 3)

        # After cooldown expires, CRASH fires again
        now[0] += 16.0
        self.assertTrue(notifier.notify_severe_anomaly("script", "CRASH", 13, "core dumped"))
        self.assertEqual(len(sent), 4)

        # Disable serial notifications only: serial alerts blocked, script alerts still work
        notifier.update_config({"notify_serial": False, "notify_script": True})
        self.assertFalse(notifier.notify_serial_disconnected("COM11"))
        self.assertFalse(notifier.notify_severe_anomaly("serial", "CRASH", 14, "kernel panic"))
        self.assertTrue(notifier.notify_task_finished(60.0, "00:01:00", 1, 0, "python ok.py"))
        self.assertEqual(len(sent), 5)

        # Disable script notifications only: script alerts blocked, serial alerts work
        notifier.update_config({"notify_serial": True, "notify_script": False})
        self.assertFalse(notifier.notify_task_finished(60.0, "00:01:00", 1, 0, "python ok.py"))
        self.assertFalse(notifier.notify_severe_anomaly("script", "EXCEPTION", 15, "Traceback"))
        self.assertTrue(notifier.notify_serial_disconnected("COM11"))
        self.assertEqual(len(sent), 6)
        self.assertIn("COM11", sent[-1][1])

        # Disabling master switch blocks regular triggers, while send_test still works
        notifier.update_config({"enabled": False, "notify_script": True, "notify_serial": True})
        self.assertFalse(notifier.notify_task_finished(120.0, "00:02:00", 1, 0))
        self.assertFalse(notifier.notify_serial_disconnected("COM12"))
        self.assertTrue(notifier.send_test())
        self.assertEqual(len(sent), 7)


if __name__ == "__main__":
    unittest.main()
