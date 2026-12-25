"""Unit tests for StressTerm V3.0 Module C: Optional Local-Only (127.0.0.1) MCP Server."""

from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from stressterm.mcp_server import LOOPBACK_HOST, LocalMCPServer, MCPConfig
from stressterm.serial_utils import SerialRunner
from stressterm.web_app import StressTermWebBridge


def _post_json(url: str, body: dict, headers: dict | None = None) -> tuple[int, dict | None]:
    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read().decode("utf-8").strip()
            return resp.status, (json.loads(data) if data else None)
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read().decode("utf-8").strip()
            return exc.code, (json.loads(data) if data else None)
        finally:
            exc.close()


class _EchoFakeSerialTransport:
    """In-memory fake serial transport that replies to TX commands asynchronously for serial_send_and_wait testing."""

    def __init__(self, rx_q: queue.Queue) -> None:
        self.rx_q = rx_q
        self.sent: list[bytes] = []
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, _cfg) -> None:
        self._open = True

    def read(self, size: int = 4096) -> bytes:
        try:
            return self.rx_q.get(timeout=0.02)[:size]
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        if not self._open:
            raise OSError("not open")
        self.sent.append(data)
        if b"AT+PING" in data:
            threading.Timer(0.05, lambda: self.rx_q.put(b"OK PONG rssi=-48\r\n")).start()
        return len(data)

    def set_dtr(self, enabled: bool) -> None:
        pass

    def set_rts(self, enabled: bool) -> None:
        pass

    def close(self) -> None:
        self._open = False


class TestLocalMCPServerModuleC(unittest.TestCase):
    def test_mcp_disabled_by_default_and_strictly_loopback(self) -> None:
        cfg_default = MCPConfig()
        self.assertFalse(cfg_default.enabled)
        self.assertEqual(cfg_default.host, LOOPBACK_HOST)

        # Even if someone passes 0.0.0.0 in config, loopback host is strictly enforced
        cfg_forced = MCPConfig.from_dict({"enabled": False, "host": "0.0.0.0", "port": 19999})
        self.assertEqual(cfg_forced.host, "127.0.0.1")
        self.assertEqual(cfg_forced.port, 19999)

    def test_mcp_http_protocol_lifecycle_and_security_guards(self) -> None:
        srv = LocalMCPServer(
            tool_dispatcher=lambda name, args: {"ok": True, "echo_tool": name, "echo_args": args},
            config=MCPConfig(enabled=False, port=0, auth_token="secret-local-token"),
        )
        self.assertFalse(srv.is_running)
        try:
            st = srv.start(port=0)
            self.assertTrue(st["ok"])
            self.assertTrue(srv.is_running)
            self.assertEqual(st["host"], "127.0.0.1")
            ep = st["endpoint"]

            # 1. Missing bearer token -> 401
            code, _ = _post_json(ep, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(code, 401)

            # 2. Foreign Origin -> 403 (DNS-rebinding defense)
            code, _ = _post_json(
                ep,
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": "Bearer secret-local-token", "Origin": "https://evil.example"},
            )
            self.assertEqual(code, 403)

            # 3. Valid token + loopback Origin -> initialize / notifications / tools/list / ping
            auth_hdr = {"Authorization": "Bearer secret-local-token", "Origin": "http://127.0.0.1:3000"}
            code, init_resp = _post_json(ep, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, headers=auth_hdr)
            self.assertEqual(code, 200)
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "stressterm-local-mcp")

            code, notif_resp = _post_json(ep, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=auth_hdr)
            self.assertEqual(code, 202)
            self.assertIsNone(notif_resp)

            code, tools_resp = _post_json(ep, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=auth_hdr)
            self.assertEqual(code, 200)
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            for required in (
                "start_preset_stress_test",
                "get_telemetry_summary",
                "get_anomaly_context",
                "serial_send_and_wait",
                "capture_freeze_snapshot",
            ):
                self.assertIn(required, tool_names)

            # Unknown method returns JSON-RPC -32601
            code, err_resp = _post_json(ep, {"jsonrpc": "2.0", "id": 3, "method": "no/such/method"}, headers=auth_hdr)
            self.assertEqual(code, 200)
            self.assertEqual(err_resp["error"]["code"], -32601)
        finally:
            srv.stop()
            self.assertFalse(srv.is_running)

    def test_mcp_tools_end_to_end_with_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            bridge = StressTermWebBridge(config_path=cfg, session_dir=os.path.join(tmp, "sess"))
            try:
                # Default state: MCP server must be OFF
                self.assertFalse(bridge.get_mcp_status()["mcp"]["running"])

                # Start MCP server on ephemeral loopback port
                start_res = bridge.start_mcp_server(port=0, auth_token="")
                self.assertTrue(start_res["ok"])
                ep = start_res["mcp"]["endpoint"]
                self.assertTrue(ep.startswith("http://127.0.0.1:"))

                def call_tool(name: str, arguments: dict) -> dict:
                    code, resp = _post_json(
                        ep,
                        {"jsonrpc": "2.0", "id": name, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                    )
                    self.assertEqual(code, 200)
                    return resp["result"]["structuredContent"]

                # 1. Save a profile and invoke start_preset_stress_test via MCP
                preset_cmd = (
                    f'"{sys.executable}" -c '
                    '"import time; '
                    'print(\'[1/3] latency=33.2 qps=480\', flush=True); '
                    'print(\'ERROR: simulated failure\', flush=True); '
                    'time.sleep(0.15); '
                    'print(\'[3/3] latency=41.8 qps=510\', flush=True)"'
                )
                bridge.save_profile("mcp_demo", preset_cmd, tmp, 1)
                profiles = call_tool("list_profiles", {})
                self.assertTrue(any(p["name"] == "mcp_demo" for p in profiles["profiles"]))

                started = call_tool("start_preset_stress_test", {"profile_name": "mcp_demo", "version_tag": "mcp-v3.0"})
                self.assertTrue(started["ok"])
                self.assertEqual(started["version_tag"], "mcp-v3.0")

                # Wait for script completion
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if bridge._workspaces["script"].status == "done":
                        break
                    time.sleep(0.05)
                self.assertEqual(bridge._workspaces["script"].status, "done")

                # 2. Pull telemetry summary via MCP
                tele = call_tool("get_telemetry_summary", {"mode": "dual"})
                self.assertTrue(tele["ok"])
                self.assertEqual(tele["script"]["status"], "done")
                self.assertGreaterEqual(tele["script"]["anomaly_count"], 1)
                lat_w = next(w for w in tele["script"]["watch_metrics"] if w["name"] == "延迟(ms)")
                self.assertIsNotNone(lat_w["p95"])

                # 3. Pull anomaly context (including millisecond cross-channel correlation!)
                anom_line = bridge._workspaces["script"].anomaly_entries[-1]
                bridge._append_line("serial", "stdout", "[MCU] correlated serial frame", _ts_ms_override=anom_line.ts_ms + 25)
                ctx = call_tool(
                    "get_anomaly_context",
                    {"mode": "script", "before_lines": 5, "after_lines": 5, "cross_channel_window_ms": 500},
                )
                self.assertTrue(ctx["ok"])
                self.assertIn("simulated failure", ctx["anomaly"]["text"])
                self.assertGreaterEqual(len(ctx["context"]), 2)
                self.assertEqual(len(ctx["cross_channel"]["matches"]), 1)
                self.assertEqual(ctx["cross_channel"]["matches"][0]["delta_ms"], 25)

                # 4. Serial send and wait via MCP with fake serial transport
                rx_q: queue.Queue = queue.Queue()
                fake_t = _EchoFakeSerialTransport(rx_q)
                bridge.serial_runner = SerialRunner(
                    on_event=lambda ev: bridge._on_engine_event("serial", ev),
                    transport_factory=lambda: fake_t,
                )
                open_res = bridge.toggle_serial("COM99", 115200, False)
                self.assertTrue(open_res["ok"])
                sw = call_tool(
                    "serial_send_and_wait",
                    {"text": "AT+PING", "expect_pattern": r"PONG\s+rssi=-\d+", "timeout_ms": 2000, "is_regex": True},
                )
                self.assertTrue(sw["ok"])
                self.assertTrue(sw["sent"])
                self.assertTrue(sw["matched"])
                self.assertIn("PONG", sw["matched_entry"]["text"])

                # 5. Capture freeze snapshot via MCP & verify persisted run history + baseline diff
                snap = call_tool(
                    "capture_freeze_snapshot",
                    {"version_tag": "mcp-freeze-2", "notes": "agent capture", "pause_script": False, "save_to_history": True},
                )
                self.assertTrue(snap["ok"])
                self.assertTrue(snap["saved_to_history"])
                self.assertGreaterEqual(len(snap["script_tail"]), 1)

                hist = call_tool("list_run_history", {"limit": 10})
                self.assertGreaterEqual(hist["count"], 2)
                diff = call_tool(
                    "diff_run_baseline",
                    {"baseline_run_id": hist["runs"][1]["run_id"], "current_run_id": hist["runs"][0]["run_id"]},
                )
                self.assertTrue(diff["ok"])
                self.assertIn("verdict", diff["diff"])

                # 6. Live running script freeze snapshot with pause_script=True + MCP stop
                long_cmd = f'"{sys.executable}" -c "import time; print(\'[1/10] running\', flush=True); time.sleep(30)"'
                start_long = call_tool("start_preset_stress_test", {"command": long_cmd, "cwd": tmp, "repeat": 1, "version_tag": "live-freeze"})
                self.assertTrue(start_long["ok"])
                t0 = time.time() + 5.0
                while time.time() < t0 and bridge._workspaces["script"].status != "running":
                    time.sleep(0.03)
                time.sleep(0.2)
                frozen = call_tool("capture_freeze_snapshot", {"version_tag": "live-freeze", "pause_script": True, "save_to_history": True})
                self.assertTrue(frozen["ok"])
                self.assertTrue(frozen["paused_script"])
                self.assertEqual(bridge._workspaces["script"].status, "paused")
                stopped = call_tool("control_stress_test", {"action": "stop"})
                self.assertTrue(stopped["ok"])
                self.assertEqual(bridge._workspaces["script"].status, "idle")
            finally:
                bridge.shutdown()
                self.assertFalse(bridge.mcp_server.is_running)


if __name__ == "__main__":
    unittest.main()
