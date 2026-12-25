"""Module C: Optional local-only (127.0.0.1) MCP Server over Streamable HTTP (JSON-RPC 2.0, zero third-party deps)."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import threading
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from stressterm import __version__

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 18765
MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB


@dataclass
class MCPConfig:
    """Configuration for the optional local MCP server (disabled by default, strictly 127.0.0.1)."""

    enabled: bool = False
    port: int = DEFAULT_MCP_PORT
    auth_token: str = ""
    host: str = LOOPBACK_HOST

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        # Always enforce loopback-only binding
        self.host = LOOPBACK_HOST
        self.port = self._clamp_port(self.port)
        self.auth_token = str(self.auth_token or "").strip()

    @staticmethod
    def _clamp_port(val: Any) -> int:
        try:
            p = int(val)
        except (TypeError, ValueError):
            return DEFAULT_MCP_PORT
        if p == 0:
            return 0
        if 1024 <= p <= 65535:
            return p
        return DEFAULT_MCP_PORT

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "host": LOOPBACK_HOST,
            "port": self.port,
            "auth_token": self.auth_token,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "MCPConfig":
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            port=cls._clamp_port(data.get("port", DEFAULT_MCP_PORT)),
            auth_token=str(data.get("auth_token", "") or "").strip(),
            host=LOOPBACK_HOST,
        )


def build_mcp_tool_specs() -> list[dict[str, Any]]:
    """Return MCP tools/list schemas exposed by StressTerm."""
    return [
        {
            "name": "list_profiles",
            "description": "List saved StressTerm task profiles, current command/cwd/serial configuration, and active mode status.",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "start_preset_stress_test",
            "description": "Start a script stress test using a saved task profile name or explicit command/cwd/repeat parameters, optionally tagging the run with a version_tag.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "profile_name": {"type": "string", "description": "Saved profile name to apply before starting."},
                    "command": {"type": "string", "description": "Optional override command if not using a saved profile."},
                    "cwd": {"type": "string", "description": "Optional working directory override."},
                    "repeat": {"type": "integer", "minimum": 1, "description": "Number of execution rounds."},
                    "version_tag": {"type": "string", "description": "Version/build label recorded in Run History."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "control_stress_test",
            "description": "Control the active script stress test (pause, resume, or stop).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["pause", "resume", "stop"],
                        "description": "Lifecycle control action.",
                    }
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_telemetry_summary",
            "description": "Fetch live telemetry summary including run status, elapsed time, progress, watch metrics (mean/P50/P95/P99/min/max), anomaly clusters, and cross-channel Expect summary.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["script", "serial", "dual"],
                        "default": "dual",
                        "description": "Which workspace telemetry to summarize.",
                    }
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_anomaly_context",
            "description": "Fetch surrounding log context around a specific (or latest) anomaly line, plus millisecond-correlated logs from the opposite channel.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["script", "serial"],
                        "default": "script",
                        "description": "Channel containing the anomaly.",
                    },
                    "line_no": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Target anomaly line number; omits to inspect the latest anomaly.",
                    },
                    "before_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 200,
                        "default": 15,
                        "description": "Number of preceding log lines to include.",
                    },
                    "after_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 200,
                        "default": 15,
                        "description": "Number of following log lines to include.",
                    },
                    "cross_channel_window_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 60000,
                        "default": 500,
                        "description": "Millisecond window on opposite channel for causal correlation (0 to disable).",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "serial_send_and_wait",
            "description": "Send a command over the connected serial port (optional if wait-only) and wait for an incoming RX line matching expect_pattern within timeout_ms.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "default": "", "description": "Payload to transmit on serial port."},
                    "expect_pattern": {
                        "type": "string",
                        "default": "",
                        "description": "Substring or regex to wait for in serial RX after sending.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 50,
                        "maximum": 60000,
                        "default": 3000,
                        "description": "Maximum wait duration in milliseconds.",
                    },
                    "is_regex": {"type": "boolean", "default": False},
                    "is_hex": {"type": "boolean", "default": False},
                    "ending": {"type": "string", "default": "\\r\\n"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "capture_freeze_snapshot",
            "description": "Trigger an atomic freeze snapshot: optionally pauses the running script process tree, captures structured telemetry + recent logs/anomalies, and saves to Run History.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "version_tag": {"type": "string", "default": "", "description": "Version tag for the snapshot."},
                    "notes": {"type": "string", "default": "", "description": "Optional note attached to snapshot."},
                    "pause_script": {
                        "type": "boolean",
                        "default": True,
                        "description": "Whether to suspend/freeze the running script process tree while capturing.",
                    },
                    "save_to_history": {
                        "type": "boolean",
                        "default": True,
                        "description": "Persist structured snapshot summary into Run History.",
                    },
                    "tail_lines": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "Number of recent log lines per channel to include in snapshot output.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_run_history",
            "description": "List persisted structured Run History records (version tags, pass rates, anomaly counts, durations).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                    "mode": {"type": "string", "default": ""},
                    "tag_query": {"type": "string", "default": ""},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "diff_run_baseline",
            "description": "Compute a structured Baseline Diff comparing metric P50/P95/P99/mean changes and anomaly cluster additions/resolutions between two runs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "baseline_run_id": {"type": "string", "description": "Historical baseline run_id."},
                    "current_run_id": {"type": "string", "description": "Target/current run_id."},
                },
                "required": ["baseline_run_id", "current_run_id"],
                "additionalProperties": False,
            },
        },
    ]


def _is_allowed_origin(origin: str) -> bool:
    """Allow empty origin (native MCP clients) or strictly loopback origins (anti-DNS-rebinding)."""
    if not origin:
        return True
    low = origin.strip().lower()
    if low == "null":
        return True
    try:
        parsed = urlparse(low)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalMCPServer:
    """Local-only loopback (127.0.0.1) MCP JSON-RPC 2.0 HTTP server."""

    def __init__(
        self,
        tool_dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]],
        config: Optional[MCPConfig] = None,
    ) -> None:
        self._dispatcher = tool_dispatcher
        self.config = config or MCPConfig()
        self._lock = threading.RLock()
        self._server: Optional[_ReusableThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._bound_port: int = self.config.port
        self._request_count: int = 0
        self._last_error: str = ""
        self._tool_specs = build_mcp_tool_specs()
        self._tool_names = {t["name"] for t in self._tool_specs}

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None and self._thread is not None and self._thread.is_alive()

    @property
    def endpoint(self) -> str:
        port = self._bound_port if self.is_running else self.config.port
        return f"http://{LOOPBACK_HOST}:{port}/mcp"

    def update_config(self, settings: dict[str, Any]) -> MCPConfig:
        with self._lock:
            was_running = self.is_running
            merged = self.config.to_dict()
            if isinstance(settings, dict):
                merged.update(settings)
            new_cfg = MCPConfig.from_dict(merged)
            need_restart = was_running and (
                new_cfg.port != self.config.port or new_cfg.auth_token != self.config.auth_token
            )
            self.config = new_cfg
            if not new_cfg.enabled and was_running:
                self.stop()
            elif new_cfg.enabled and (not was_running or need_restart):
                if was_running:
                    self.stop()
                self.start(port=new_cfg.port, auth_token=new_cfg.auth_token)
            return self.config

    def start(self, port: Optional[int] = None, auth_token: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if port is not None:
                self.config.port = MCPConfig._clamp_port(port)
            if auth_token is not None:
                self.config.auth_token = str(auth_token or "").strip()
            self.config.host = LOOPBACK_HOST

            if self.is_running:
                self.config.enabled = True
                return {"ok": True, **self.status()}

            handler_cls = self._make_handler_class()
            try:
                srv = _ReusableThreadingHTTPServer((LOOPBACK_HOST, self.config.port), handler_cls)
            except OSError as exc:
                self._last_error = f"无法监听 {LOOPBACK_HOST}:{self.config.port}: {exc}"
                self.config.enabled = False
                return {"ok": False, "error": self._last_error, **self.status()}

            self._server = srv
            self._bound_port = int(srv.server_address[1])
            self._last_error = ""
            self.config.enabled = True
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.15}, name="StressTermMCP", daemon=True)
            self._thread = th
            th.start()
            return {"ok": True, **self.status()}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            srv = self._server
            th = self._thread
            self._server = None
            self._thread = None
            self.config.enabled = False
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=2.0)
        return {"ok": True, **self.status()}

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._server is not None and self._thread is not None and self._thread.is_alive()
            port = self._bound_port if running else self.config.port
            ep = f"http://{LOOPBACK_HOST}:{port}/mcp"
            snippet_obj: dict[str, Any] = {
                "mcpServers": {
                    "stressterm": {
                        "url": ep,
                    }
                }
            }
            if self.config.auth_token:
                snippet_obj["mcpServers"]["stressterm"]["headers"] = {
                    "Authorization": f"Bearer {self.config.auth_token}"
                }
            return {
                "running": running,
                "enabled": bool(self.config.enabled),
                "host": LOOPBACK_HOST,
                "port": port,
                "endpoint": ep,
                "health_url": f"http://{LOOPBACK_HOST}:{port}/health",
                "auth_required": bool(self.config.auth_token),
                "request_count": self._request_count,
                "last_error": self._last_error,
                "tools": [t["name"] for t in self._tool_specs],
                "client_config_snippet": json.dumps(snippet_obj, ensure_ascii=False, indent=2),
            }

    def handle_jsonrpc(self, message: Any) -> Optional[dict[str, Any]]:
        """Process a single JSON-RPC 2.0 request dict and return response dict (or None for notifications)."""
        if not isinstance(message, dict):
            return self._err(None, -32600, "Invalid Request: expected JSON object")

        jsonrpc = message.get("jsonrpc")
        method = message.get("method")
        req_id = message.get("id", None)
        is_notification = "id" not in message

        if jsonrpc != "2.0" or not isinstance(method, str) or not method:
            return self._err(req_id, -32600, "Invalid Request: missing jsonrpc='2.0' or method")

        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._err(req_id, -32602, "Invalid params: expected JSON object")

        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "stressterm-local-mcp", "version": __version__},
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": self._tool_specs})

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name:
                return self._err(req_id, -32602, "Invalid params: missing tool name")
            if tool_name not in self._tool_names:
                return self._err(req_id, -32602, f"Unknown tool: {tool_name}")
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return self._err(req_id, -32602, "Invalid params: tool arguments must be an object")

            try:
                result = self._dispatcher(tool_name, tool_args)
                if not isinstance(result, dict):
                    result = {"ok": True, "result": result}
                is_err = not bool(result.get("ok", True))
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "structuredContent": result,
                        "isError": is_err,
                    },
                )
            except Exception as exc:
                err_payload = {"ok": False, "error": str(exc)}
                return self._ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                )

        if is_notification:
            return None
        return self._err(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _check_auth(self, headers: Any) -> bool:
        expected = self.config.auth_token
        if not expected:
            return True
        auth = str(headers.get("Authorization", "") or "").strip()
        if not auth.lower().startswith("bearer "):
            return False
        provided = auth[7:].strip()
        return hmac.compare_digest(provided, expected)

    def _make_handler_class(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _MCPHTTPHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                # Silence stderr access logs inside desktop app / unit tests
                return

            def _send_json(self, status: int, body: Optional[Any]) -> None:
                if body is None:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _guard_security(self) -> bool:
                origin = str(self.headers.get("Origin", "") or "")
                if not _is_allowed_origin(origin):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden Origin"})
                    return False
                if not owner._check_auth(self.headers):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:
                if not self._guard_security():
                    return
                path = urlparse(self.path).path
                if path == "/health":
                    st = owner.status()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "service": "stressterm-mcp",
                            "version": __version__,
                            "host": st["host"],
                            "port": st["port"],
                            "endpoint": st["endpoint"],
                            "tools": st["tools"],
                        },
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})

            def do_POST(self) -> None:
                if not self._guard_security():
                    return
                path = urlparse(self.path).path
                if path not in ("/mcp", "/"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not Found"})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, owner._err(None, -32700, "Invalid Content-Length"))
                    return
                if length < 0 or length > MAX_BODY_BYTES:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, owner._err(None, -32600, "Payload too large"))
                    return

                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, owner._err(None, -32700, f"Parse error: {exc}"))
                    return

                with owner._lock:
                    owner._request_count += 1

                if isinstance(payload, list):
                    if not payload:
                        self._send_json(HTTPStatus.BAD_REQUEST, owner._err(None, -32600, "Empty batch"))
                        return
                    responses = []
                    for item in payload:
                        resp = owner.handle_jsonrpc(item)
                        if resp is not None:
                            responses.append(resp)
                    if not responses:
                        self._send_json(HTTPStatus.ACCEPTED, None)
                    else:
                        self._send_json(HTTPStatus.OK, responses)
                    return

                resp = owner.handle_jsonrpc(payload)
                if resp is None:
                    self._send_json(HTTPStatus.ACCEPTED, None)
                else:
                    self._send_json(HTTPStatus.OK, resp)

        return _MCPHTTPHandler
