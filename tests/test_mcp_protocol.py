#!/usr/bin/env python3
"""Deterministic tests for MCP protocol, flat schemas, TOML parser, stdio FD-3 purity, and HTTP security."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lib.mcp import toml_lite
from lib.mcp.app_server_client import AppServerPool
from lib.mcp.jobs import JobManager
from lib.mcp.protocol import MCPProtocol
from lib.mcp.security import SecurityConfig
from lib.mcp.tools import RuntimeContext, get_tool_definitions
from lib.mcp.transport_http import StreamableHttpTransport


class TestSchemaAndStdlibInvariants(unittest.TestCase):
    def test_all_tool_schemas_have_flat_root_object(self) -> None:
        tools = get_tool_definitions()
        names = {t["name"] for t in tools}
        expected = {
            "icodex_run",
            "icodex_exec_command",
            "icodex_review",
            "icodex_run_task",
            "icodex_orchestrate",
            "icodex_list_models",
            "icodex_threads",
            "icodex_job_status",
            "icodex_job_wait",
            "icodex_job_cancel",
            "icodex_status",
        }
        self.assertEqual(names, expected)
        for tool in tools:
            schema = tool["inputSchema"]
            self.assertEqual(schema.get("type"), "object", f"{tool['name']} root type must be object")
            for forbidden in ("anyOf", "oneOf", "allOf"):
                self.assertNotIn(
                    forbidden,
                    schema,
                    f"{tool['name']} must not have root {forbidden} (dropped by Claude Code)",
                )
            self.assertIsInstance(schema.get("properties"), dict)
            for req in schema.get("required", []):
                self.assertIn(req, schema["properties"], f"{tool['name']} required {req} missing from properties")

    def test_no_tomllib_or_third_party_imports(self) -> None:
        mcp_dir = REPO_ROOT / "lib" / "mcp"
        for py_file in sorted(mcp_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^\s*(?:import|from)\s+tomllib\b", text, re.MULTILINE),
                f"{py_file.name} must not import tomllib (Python 3.10 compatibility)",
            )

    def test_toml_lite_parses_router_example_and_config(self) -> None:
        router_example = REPO_ROOT / ".codex-isolated" / "router.toml.example"
        parsed = toml_lite.load_file(router_example)
        fw = parsed["presets"]["framework"]
        self.assertEqual(fw["model"], "ollama-glm-5-3-cloud")
        self.assertEqual(fw["model_provider"], "framework-api-gpu")
        prov = fw["providers"]["framework-api-gpu"]
        self.assertEqual(prov["wire_api"], "responses")
        self.assertIs(prov["requires_openai_auth"], False)
        self.assertIs(prov["supports_websockets"], False)

        config_example = REPO_ROOT / ".codex-isolated" / "config.toml"
        cfg = toml_lite.load_file(config_example)
        self.assertEqual(cfg["sandbox_mode"], "danger-full-access")
        self.assertEqual(cfg["features"]["multi_agent"], True)


class TestStdioBootstrapAndPurity(unittest.TestCase):
    def test_bash_wrapper_stdio_purity_and_pipelined_eof(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "fake-codex"
            fake_bin.write_text("#!/bin/sh\necho 'codex-cli 0.176.0-mock'\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 5, "method": "nonexistent/method"},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
            ]
            stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n{bad json\n"

            env = dict(os.environ)
            env["ICODEX_CA_FIX"] = "off"
            env["ICODEX_USE_PII_PROXY"] = "false"
            proc = subprocess.run(
                [
                    str(REPO_ROOT / "icodex.sh"),
                    "--no-proxy",
                    "--mcp-server",
                    "--codex-bin",
                    str(fake_bin),
                ],
                input=stdin_payload,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(td),
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
            # Verify target cwd was NOT polluted with .iwiki.toml
            self.assertFalse((Path(td) / ".iwiki.toml").exists())

            # Every single stdout line must be strictly valid JSON-RPC (FD-3 purity)
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertGreaterEqual(len(lines), 7, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            by_id = {}
            parse_errors = 0
            for ln in lines:
                obj = json.loads(ln)
                self.assertEqual(obj.get("jsonrpc"), "2.0")
                if obj.get("id") is None and obj.get("error", {}).get("code") == -32700:
                    parse_errors += 1
                else:
                    by_id[obj["id"]] = obj

            self.assertEqual(parse_errors, 1)
            self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(by_id[2]["result"], {})
            self.assertEqual(len(by_id[3]["result"]["tools"]), 11)
            status_sc = by_id[4]["result"]["structuredContent"]
            self.assertFalse(by_id[4]["result"]["isError"])
            self.assertEqual(status_sc["codex_version"], "codex-cli 0.176.0-mock")
            self.assertEqual(status_sc["policy"]["default_sandbox"], "read-only")
            self.assertEqual(status_sc["policy"]["max_sandbox"], "workspace-write")
            self.assertEqual(status_sc["policy"]["default_context"], "minimal")
            self.assertEqual(by_id[5]["error"]["code"], -32601)
            self.assertTrue(by_id[6]["result"]["isError"])

    def test_sigterm_exits_promptly_while_stdin_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "fake-codex"
            fake_bin.write_text("#!/bin/sh\necho 'codex-cli 0.176.0-mock'\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            env = dict(os.environ)
            env["ICODEX_CA_FIX"] = "off"
            env["ICODEX_USE_PII_PROXY"] = "false"
            proc = subprocess.Popen(
                [
                    str(REPO_ROOT / "icodex.sh"),
                    "--no-proxy",
                    "--mcp-server",
                    "--codex-bin",
                    str(fake_bin),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=str(td),
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
                proc.stdin.flush()
                resp_line = proc.stdout.readline()
                self.assertEqual(json.loads(resp_line)["id"], 1)

                # Send SIGTERM while stdin is STILL OPEN — must exit cleanly without hanging!
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=5)
                self.assertIn(rc, (0, 143))
            finally:
                for fh in (proc.stdin, proc.stdout, proc.stderr):
                    if fh is not None:
                        fh.close()

    def test_runtime_dir_isolated_and_cleaned_up_per_instance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            marker_file = Path(td) / "runtime_dirs.txt"
            fake_bin = Path(td) / "fake-codex"
            fake_bin.write_text(
                f"#!/bin/sh\necho \"$ICODEX_MCP_RUNTIME_DIR\" >> {marker_file}\necho 'codex-cli 0.176.0-mock'\n",
                encoding="utf-8",
            )
            fake_bin.chmod(0o755)

            req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}}) + "\n"
            env = dict(os.environ)
            env["ICODEX_CA_FIX"] = "off"
            env["ICODEX_USE_PII_PROXY"] = "false"

            for _ in range(2):
                p = subprocess.run(
                    [str(REPO_ROOT / "icodex.sh"), "--no-proxy", "--mcp-server", "--codex-bin", str(fake_bin)],
                    input=req,
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=str(td),
                    timeout=10,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)

            dirs = [ln.strip() for ln in marker_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(dirs), 2)
            self.assertNotEqual(dirs[0], dirs[1], "Each MCP server instance must get a distinct runtime dir")
            for d in dirs:
                self.assertFalse(Path(d).exists(), f"Runtime dir {d} should be cleaned up on exit")


class TestStreamableHttpTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        fake_bin = self.base / "fake-codex"
        fake_bin.write_text("#!/bin/sh\necho 'codex-cli 0.176.0-mock'\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        self.token = "test-secret-token-12345"
        self.pool = AppServerPool(fake_bin)
        self.jobs = JobManager()
        self.ctx = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=REPO_ROOT / ".codex-isolated",
            homes_dir=REPO_ROOT / ".codex-homes",
            codex_bin=fake_bin,
            startup_cwd=self.base,
            security=SecurityConfig(
                auth_token=self.token,
                allowed_origins=("https://harness.local",),
            ),
            pool=self.pool,
            jobs=self.jobs,
            base_env=dict(os.environ),
            transport="http",
        )
        self.protocol = MCPProtocol(self.ctx)
        self.transport = StreamableHttpTransport(
            self.protocol,
            host="127.0.0.1",
            port=0,
            auth_token=self.token,
            allowed_origins=("https://harness.local",),
            max_body_bytes=4096,
        )
        self.host, self.port = await self.transport.start()

    async def asyncTearDown(self) -> None:
        await self.transport.close()
        await self.jobs.shutdown_all()
        await self.pool.close_all()
        self._td.cleanup()

    def _raw_http(self, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    async def test_http_rejects_non_loopback_bind_host(self) -> None:
        with self.assertRaises(ValueError):
            StreamableHttpTransport(self.protocol, host="0.0.0.0", port=0, auth_token="abc")

    async def test_http_auth_origin_host_session_and_sse(self) -> None:
        init_body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        ).encode("utf-8")

        # 1. Missing bearer token -> 401
        status, _, _ = await asyncio.to_thread(
            self._raw_http, "POST", "/mcp", {"Content-Type": "application/json"}, init_body
        )
        self.assertEqual(status, 401)

        # 2. Wrong bearer token -> 401
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
            init_body,
        )
        self.assertEqual(status, 401)

        # 3. Evil Host header -> 403
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Host": "evil.example:8765",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            init_body,
        )
        self.assertEqual(status, 403)

        # 4. Evil Origin header -> 403
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Origin": "https://evil.example",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            init_body,
        )
        self.assertEqual(status, 403)

        # 5. Oversized body -> 413
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            b"x" * 5000,
        )
        self.assertEqual(status, 413)

        # 6. Valid initialize with allowlisted Origin -> 200 + Mcp-Session-Id
        status, hdrs, data = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Origin": "https://harness.local",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            init_body,
        )
        self.assertEqual(status, 200)
        sid = hdrs.get("mcp-session-id")
        self.assertTrue(sid)
        self.assertEqual(json.loads(data)["result"]["serverInfo"]["name"], "icodex-mcp")

        # 7. Notification returns 202 Accepted
        notif_body = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Session-Id": sid,
            },
            notif_body,
        )
        self.assertEqual(status, 202)

        # 8. SSE response when Accept: text/event-stream
        call_body = json.dumps(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}}
        ).encode("utf-8")
        status, hdrs, data = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Accept": "text/event-stream",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Session-Id": sid,
            },
            call_body,
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs.get("content-type", ""))
        self.assertIn(b"event: message\ndata: ", data)
        sse_json_line = [ln[6:] for ln in data.decode("utf-8").splitlines() if ln.startswith("data: ")][-1]
        self.assertEqual(json.loads(sse_json_line)["id"], 9)

        # 9. DELETE closes session, subsequent request with old session -> 404
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "DELETE",
            "/mcp",
            {"Authorization": f"Bearer {self.token}", "Mcp-Session-Id": sid},
        )
        self.assertEqual(status, 200)
        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Mcp-Session-Id": sid,
            },
            call_body,
        )
        self.assertEqual(status, 404)

        # 10. Health endpoint works on loopback
        status, _, data = await asyncio.to_thread(self._raw_http, "GET", "/health", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["status"], "ok")

        # 11. Chunked Transfer-Encoding POST works on /mcp
        ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 55, "method": "ping"}).encode("utf-8")
        chunked_body = f"{len(ping_bytes):x}\r\n".encode("ascii") + ping_bytes + b"\r\n0\r\n\r\n"
        status, _, data = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Transfer-Encoding": "chunked",
                "Authorization": f"Bearer {self.token}",
            },
            chunked_body,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["id"], 55)


if __name__ == "__main__":
    unittest.main(verbosity=2)
