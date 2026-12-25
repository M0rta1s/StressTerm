"""Unit tests for StressTerm V3.0 Module B: Run History, P50/P95/P99, Anomaly Clustering, Baseline Diff & HTML Reports."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

from stressterm.engine import LogEntry, WatchRule
from stressterm.run_history import (
    RunHistoryStore,
    build_run_summary,
    cluster_anomalies,
    diff_runs,
    export_interactive_html_report,
    normalize_anomaly_signature,
    render_interactive_html_report,
    summarize_watch_rules,
)
from stressterm.web_app import StressTermWebBridge


class TestRunHistoryModuleB(unittest.TestCase):
    def test_watch_rule_percentiles_exact_and_reservoir(self) -> None:
        w = WatchRule(name="延迟(ms)", pattern="latency", threshold=">90")
        w.compile()
        for i in range(1, 101):
            self.assertTrue(w.process_line(f"step={i} latency={i}.0ms", i))
        pcts = w.percentiles()
        self.assertAlmostEqual(pcts["mean"], 50.5, places=3)
        self.assertAlmostEqual(pcts["p50"], 50.5, places=3)
        self.assertAlmostEqual(pcts["p95"], 95.05, places=2)
        self.assertAlmostEqual(pcts["p99"], 99.01, places=2)

        # Reservoir size must stay bounded for large streams
        w2 = WatchRule(name="qps", pattern="qps")
        w2.compile()
        for i in range(10500):
            w2.process_line(f"qps={i % 500}", i + 1)
        self.assertEqual(w2.num_count, 10500)
        self.assertEqual(len(w2._samples), WatchRule.SAMPLE_RESERVOIR_MAX)
        w2.reset_stats()
        self.assertEqual(len(w2._samples), 0)
        self.assertIsNone(w2.percentiles()["p95"])

    def test_anomaly_clustering_normalizes_dynamic_tokens(self) -> None:
        sig1 = normalize_anomaly_signature("[12/50] 14:40:15.120 ERROR: Timeout at 0x7ff0a1 (latency=184.7ms, retry=1/3)", "TIMEOUT")
        sig2 = normalize_anomaly_signature("[49/50] 14:42:01.999 ERROR: Timeout at 0x800bc2 (latency=212.3ms, retry=2/3)", "TIMEOUT")
        self.assertEqual(sig1, sig2)

        entries = [
            ("script", LogEntry(10, "14:40:15.120", "stderr", "[12/50] ERROR: Timeout at 0x7ff0a1 latency=184.7ms", True, "TIMEOUT", ts_ms=1000)),
            ("script", LogEntry(42, "14:42:01.999", "stderr", "[49/50] ERROR: Timeout at 0x800bc2 latency=212.3ms", True, "TIMEOUT", ts_ms=2000)),
            ("serial", LogEntry(5, "14:42:02.010", "stderr", "DMA RX overflow code=0x14", True, "ERROR", ts_ms=2010)),
        ]
        clusters = cluster_anomalies(entries)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["count"], 2)
        self.assertEqual(clusters[0]["first_line_no"], 10)
        self.assertEqual(clusters[0]["last_line_no"], 42)
        self.assertEqual(clusters[1]["channel"], "serial")
        self.assertEqual(clusters[1]["count"], 1)

    def test_store_crud_filtering_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunHistoryStore(tmp, max_runs=10)
            for idx in range(12):
                s = build_run_summary(
                    mode="script" if idx % 2 == 0 else "dual",
                    version_tag=f"v3.0.{idx}",
                    runs_completed=5,
                    runs_passed=5,
                    duration_sec=10.0 + idx,
                    run_id=f"run_{idx:03d}",
                )
                s["created_ts_ms"] = 1000000 + idx * 1000
                store.save_run(s)
                time.sleep(0.005)

            all_runs = store.list_runs(limit=50)
            self.assertEqual(len(all_runs), 10)  # retention capped at max_runs=10
            self.assertEqual(all_runs[0]["run_id"], "run_011")

            dual_only = store.list_runs(mode="dual")
            self.assertTrue(all(r["mode"] == "dual" for r in dual_only))

            tagged = store.list_runs(tag_query="v3.0.10")
            self.assertEqual(len(tagged), 1)

            updated = store.update_run_meta("run_011", version_tag="v3.0-release", notes="gold")
            self.assertIsNotNone(updated)
            self.assertEqual(store.get_run("run_011")["version_tag"], "v3.0-release")
            self.assertTrue(store.delete_run("run_011"))
            self.assertIsNone(store.get_run("run_011"))

    def test_baseline_diff_and_interactive_html_report(self) -> None:
        w_base_lat = WatchRule("延迟(ms)", "latency", threshold=">150")
        w_base_qps = WatchRule("QPS", "qps", threshold="<300")
        for v_lat, v_qps in [(20, 400), (25, 410), (30, 420), (40, 430), (50, 440)]:
            w_base_lat.process_line(f"latency={v_lat}", 1)
            w_base_qps.process_line(f"qps={v_qps}", 1)

        w_curr_lat = WatchRule("延迟(ms)", "latency", threshold=">150")
        w_curr_qps = WatchRule("QPS", "qps", threshold="<300")
        for v_lat, v_qps in [(40, 320), (55, 310), (80, 300), (120, 290), (190, 280)]:
            w_curr_lat.process_line(f"latency={v_lat}", 1)
            w_curr_qps.process_line(f"qps={v_qps}", 1)

        base_run = build_run_summary(
            mode="script",
            version_tag="v2.0-base",
            runs_completed=5,
            runs_passed=5,
            duration_sec=50.0,
            total_logs=100,
            anomalies_with_channel=[
                ("script", LogEntry(5, "10:00:01.000", "stderr", "OLD_WARN_RESOLVED code=1", True, "ERROR", ts_ms=1000))
            ],
            watch_metrics=summarize_watch_rules([w_base_lat, w_base_qps], "script"),
            run_id="base_001",
        )
        curr_run = build_run_summary(
            mode="script",
            version_tag="v3.0-cand",
            runs_completed=5,
            runs_passed=4,
            duration_sec=62.5,
            total_logs=120,
            anomalies_with_channel=[
                ("script", LogEntry(8, "10:01:01.000", "stderr", "NEW_CRASH </script><script>alert(1)</script> at 0x10", True, "CRASH", ts_ms=2000)),
                ("script", LogEntry(9, "10:01:02.000", "stderr", "NEW_CRASH </script><script>alert(1)</script> at 0x20", True, "CRASH", ts_ms=3000)),
            ],
            watch_metrics=summarize_watch_rules([w_curr_lat, w_curr_qps], "script"),
            run_id="curr_002",
        )

        diff = diff_runs(base_run, curr_run)
        self.assertEqual(diff["pass_rate"]["delta"], -20.0)
        self.assertEqual(diff["anomalies"]["delta"], 1)
        self.assertEqual(diff["anomalies"]["new_count"], 1)
        self.assertEqual(diff["anomalies"]["resolved_count"], 1)
        self.assertEqual(diff["metric_regressions"], 2)  # latency up & QPS down are both regressions!

        lat_diff = next(m for m in diff["metrics_diff"] if m["name"] == "延迟(ms)")
        self.assertEqual(lat_diff["trend"], "regressed")
        self.assertGreater(lat_diff["p95"]["delta"], 0)
        qps_diff = next(m for m in diff["metrics_diff"] if m["name"] == "QPS")
        self.assertTrue(qps_diff["higher_is_better"])
        self.assertEqual(qps_diff["trend"], "regressed")
        self.assertLess(qps_diff["mean"]["delta"], 0)

        # Render and export single-file interactive HTML report
        html_doc = render_interactive_html_report(curr_run, baseline=base_run, diff=diff)
        self.assertIn("<!DOCTYPE html>", html_doc)
        self.assertIn("v3.0-cand", html_doc)
        self.assertIn("v2.0-base", html_doc)
        # Ensure inline script escape prevented raw </script> injection
        self.assertNotIn("NEW_CRASH </script>", html_doc)
        self.assertIn("NEW_CRASH <\\/script>", html_doc)
        # Zero external CDN links
        self.assertNotIn("https://cdn", html_doc)

        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "report.html")
            written = export_interactive_html_report(out_file, curr_run, baseline=base_run)
            self.assertTrue(os.path.exists(written))
            self.assertGreater(os.path.getsize(written), 5000)

    def test_bridge_auto_persists_run_history_and_exports_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            bridge = StressTermWebBridge(config_path=cfg, session_dir=os.path.join(tmp, "sess"))
            try:
                bridge.set_version_tag("fw-3.0.0-alpha")
                cmd = (
                    f'"{sys.executable}" -c '
                    '"print(\'[1/2] latency=22.5 qps=500\'); '
                    'print(\'[2/2] latency=35.0 qps=520\')"'
                )
                bridge.start_script(cmd, tmp, 2)
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if bridge._workspaces["script"].status == "done":
                        break
                    time.sleep(0.05)
                self.assertEqual(bridge._workspaces["script"].status, "done")

                hist = bridge.list_run_history()
                self.assertTrue(hist["ok"])
                self.assertEqual(hist["count"], 1)
                run_id = hist["runs"][0]["run_id"]
                detail = bridge.get_run_detail(run_id)["run"]
                self.assertEqual(detail["version_tag"], "fw-3.0.0-alpha")
                self.assertEqual(detail["runs_completed"], 2)
                self.assertEqual(detail["runs_passed"], 2)
                self.assertEqual(detail["pass_rate"], 100.0)
                lat_m = next(m for m in detail["watch_metrics"] if m["name"] == "延迟(ms)")
                self.assertEqual(lat_m["num_count"], 4)
                self.assertIsNotNone(lat_m["p95"])
                self.assertIsNotNone(lat_m["p99"])

                html_out = os.path.join(tmp, "auto_report.html")
                exp = bridge.export_html_report(run_id=run_id, out_path=html_out)
                self.assertTrue(exp["ok"])
                self.assertTrue(os.path.exists(html_out))
            finally:
                bridge.shutdown()


if __name__ == "__main__":
    unittest.main()
