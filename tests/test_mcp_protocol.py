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
MCP_DIR = REPO_ROOT / "icodex-mcp"
for _p in (str(MCP_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import toml_lite
from app_server_client import AppServerPool
from jobs import JobManager
from protocol import MCPProtocol
from security import SecurityConfig
from tools import RuntimeContext, get_tool_definitions
from transport_http import StreamableHttpTransport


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
            "icodex_job_steer",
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
        mcp_dir = REPO_ROOT / "icodex-mcp"
        py_files = sorted(mcp_dir.rglob("*.py"))
        self.assertGreater(len(py_files), 0)
        for py_file in py_files:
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
    def test_portable_plugin_preserves_server_and_workspace(self) -> None:
        servers = json.loads((MCP_DIR / "mcp_config.json").read_text())["mcpServers"]
        self.assertEqual(list(servers), ["mcp"])
        entry = servers["mcp"]
        self.assertNotIn("PATH", entry["env"])
        with tempfile.TemporaryDirectory(prefix="portable home ") as td:
            home = Path(td).resolve()
            documents = home / "Documents"
            documents.mkdir()
            link = home / ".local/bin/icodex"
            link.parent.mkdir(parents=True)
            link.write_text('#!/bin/sh\n[ "$PWD" = "$HOME/Documents" ] || exit 7\n'
                            'exec "$WRAPPER" --no-proxy "$@" --codex-bin /bin/true\n')
            link.chmod(0o755)
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "icodex_status", "arguments": {}}}
            env = dict(os.environ, **entry["env"])
            env.update(HOME=str(home), ICODEX_USE_PII_PROXY="false", ICODEX_CA_FIX="off",
                       ICODEX_MCP_ALLOWED_ROOTS="", WRAPPER=str(REPO_ROOT / "icodex.sh"))
            proc = subprocess.run(
                [entry["command"], *entry["args"]], cwd=home, env=env, check=True,
                input=json.dumps(request) + "\n", capture_output=True, text=True, timeout=15,
            )
            status = json.loads(proc.stdout)["result"]["structuredContent"]
            self.assertEqual(status["policy"]["allowed_roots"], [str(documents)])
            self.assertEqual(status["policy"]["max_sandbox"], "workspace-write")

    @unittest.skipUnless(sys.platform == "linux", "Linux sandbox only")
    def test_managed_bwrap_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bundled = bin_dir / "codex-resources" / "bwrap"
            bundled.parent.mkdir(parents=True)
            (bin_dir / "codex").touch(mode=0o755)

            def startup() -> str:
                result = subprocess.run(
                    [sys.executable, str(MCP_DIR / "server.py")],
                    env=dict(os.environ, PATH=td, ICODEX_SHARED_DIR=td),
                    input="", capture_output=True, text=True, timeout=10, check=True,
                )
                self.assertEqual(result.stdout, "")
                return result.stderr

            self.assertIn("bwrap missing", startup())
            bundled.touch(mode=0o644)
            self.assertIn("--install", startup())
            bundled.chmod(0o755)
            self.assertNotIn("bwrap missing", startup())
            bundled.unlink()
            (root / "bwrap").touch(mode=0o755)
            self.assertNotIn("bwrap missing", startup())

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
            self.assertEqual(len(by_id[3]["result"]["tools"]), 12)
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

        # 11. Chunked Transfer-Encoding POST works on /mcp (including chunk trailers)
        ping_bytes = json.dumps({"jsonrpc": "2.0", "id": 55, "method": "ping"}).encode("utf-8")
        chunked_body = (
            f"{len(ping_bytes):x}\r\n".encode("ascii")
            + ping_bytes
            + b"\r\n0\r\nX-Trailer: ok\r\n\r\n"
        )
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

        # 12. Negative/malformed chunk size and negative Content-Length -> 400 (never 500 or 413)
        for bad_chunk in (b"-1\r\n\r\n", b"zz\r\n\r\n"):
            status, _, _ = await asyncio.to_thread(
                self._raw_http,
                "POST",
                "/mcp",
                {
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",
                    "Authorization": f"Bearer {self.token}",
                },
                bad_chunk,
            )
            self.assertEqual(status, 400, f"bad chunk {bad_chunk!r} must return 400")

        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Content-Length": "-5",
                "Authorization": f"Bearer {self.token}",
            },
            b"",
        )
        self.assertEqual(status, 400)

        # 13. JSON-RPC batch array supported over Streamable HTTP (empty batch -> 400)
        batch_bytes = json.dumps(
            [
                {"jsonrpc": "2.0", "id": 71, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 72, "method": "ping"},
            ]
        ).encode("utf-8")
        status, _, data = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            batch_bytes,
        )
        self.assertEqual(status, 200)
        batch_resps = json.loads(data)
        self.assertIsInstance(batch_resps, list)
        self.assertEqual([r["id"] for r in batch_resps], [71, 72])

        status, _, _ = await asyncio.to_thread(
            self._raw_http,
            "POST",
            "/mcp",
            {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            b"[]",
        )
        self.assertEqual(status, 400)


class TestStdioResilienceAndPiiIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_oversized_line_returns_error_and_recovers(self) -> None:
        from transport_stdio import StdioTransport

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pool = AppServerPool(Path("/bin/true"))
            ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=base / "shared",
                homes_dir=base / "homes",
                codex_bin=Path("/bin/true"),
                startup_cwd=base,
                security=SecurityConfig(),
                pool=pool,
                jobs=JobManager(),
                base_env={},
            )
            proto = MCPProtocol(ctx)
            r_fd, w_fd = os.pipe()
            out_r_fd, out_w_fd = os.pipe()
            in_stream = os.fdopen(r_fd, "rb", buffering=0)
            out_stream = os.fdopen(out_w_fd, "wb", buffering=0)
            try:
                transport = StdioTransport(
                    proto, in_stream=in_stream, out_stream=out_stream, stream_limit=256
                )
                big_line = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (b"x" * 1024) + b'"}\n'
                ok_line = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
                os.write(w_fd, big_line + ok_line)
                os.close(w_fd)
                w_fd = -1
                await transport.serve_forever()
            finally:
                if w_fd >= 0:
                    os.close(w_fd)
                in_stream.close()
                out_stream.close()
            with os.fdopen(out_r_fd, "rb") as out_reader:
                raw_out = out_reader.read().decode("utf-8")
            lines = [json.loads(ln) for ln in raw_out.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2, f"expected 2 responses, got {lines}")
            self.assertEqual(lines[0]["error"]["code"], -32600)
            self.assertEqual(lines[1]["id"], 2)
            self.assertEqual(lines[1]["result"], {})

    def test_mcp_sh_isolated_pii_proxy_wiring_no_fd3_leak_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            venv_bin = base / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            os.symlink(sys.executable, venv_bin / "python3")
            fd3_report = base / "fd3.txt"
            pid_report = base / "pii.pid"
            fake_pii = base / "fake_pii.py"
            fake_pii.write_text(
                "import argparse, os, pathlib, signal, socket, sys, time\n"
                "ap = argparse.ArgumentParser()\n"
                "ap.add_argument('--port', type=int, default=0)\n"
                "ap.add_argument('--log-dir', required=True)\n"
                "a = ap.parse_args()\n"
                "fd3_open = False\n"
                "try:\n"
                "    os.fstat(3)\n"
                "    fd3_open = True\n"
                "except OSError:\n"
                "    fd3_open = False\n"
                f"pathlib.Path({str(fd3_report)!r}).write_text('open' if fd3_open else 'closed')\n"
                f"pathlib.Path({str(pid_report)!r}).write_text(str(os.getpid()))\n"
                "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                "s.bind(('127.0.0.1', a.port)); s.listen(5)\n"
                "pathlib.Path(a.log_dir, 'server.port').write_text(str(s.getsockname()[1]))\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "while True:\n"
                "    time.sleep(0.1)\n",
                encoding="utf-8",
            )
            script = (
                f'set -euo pipefail\n'
                f'ICODEX_ROOT="{REPO_ROOT}"\n'
                f'source "$ICODEX_ROOT/lib/core/logging.sh"\n'
                f'source "$ICODEX_ROOT/lib/core/init.sh"\n'
                f'source "$ICODEX_ROOT/lib/config/env.sh"\n'
                f'source "$ICODEX_ROOT/lib/pii-proxy/detect.sh"\n'
                f'source "$ICODEX_ROOT/lib/launcher/launch.sh"\n'
                f'source "$ICODEX_ROOT/icodex-mcp/mcp.sh"\n'
                f'ICODEX_PII_PROXY_VENV="{base / "venv"}"\n'
                f'ICODEX_PII_PROXY_SERVER_SCRIPT="{fake_pii}"\n'
                f'ICODEX_USE_PII_PROXY_FLAG=1\n'
                f'ICODEX_MCP_ARGS=(--codex-bin /bin/true)\n'
                f'exec 3>&1 1>&2\n'
                f'run_mcp_server\n'
            )
            req = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}}
            ) + "\n"
            proc = subprocess.run(
                ["bash", "-c", script],
                input=req,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"stdout polluted: {proc.stdout!r}")
            sc = json.loads(lines[0])["result"]["structuredContent"]
            self.assertTrue(sc["auth"]["pii_proxy_active"])
            self.assertEqual(fd3_report.read_text(encoding="utf-8"), "closed")
            pii_pid = int(pid_report.read_text(encoding="utf-8"))
            # Verify PII proxy process was terminated on exit
            import time

            for _ in range(20):
                try:
                    os.kill(pii_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    break
            else:
                self.fail(f"PII proxy PID {pii_pid} leaked after MCP server exit")

    def test_supported_protocol_versions_cli_flags_and_debug_logging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "fake-codex"
            fake_bin.write_text("#!/bin/sh\necho 'codex-cli 0.177.4-mock'\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "icodex_status", "arguments": {}}},
            ]
            stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
            env = dict(os.environ)
            env["ICODEX_CA_FIX"] = "off"
            env["ICODEX_USE_PII_PROXY"] = "false"
            env["ICODEX_MCP_DEBUG_PROTOCOL"] = "1"
            env["OPENAI_API_KEY"] = "sk-super-secret-value-999"

            proc = subprocess.run(
                [
                    str(REPO_ROOT / "icodex.sh"),
                    "--no-proxy",
                    "--mcp-server",
                    "--codex-bin",
                    str(fake_bin),
                    "--default-timeout",
                    "60",
                    "--max-wait-timeout",
                    "150",
                    "--heartbeat-interval",
                    "5",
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
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 5, f"stdout={proc.stdout!r}")
            by_id = {json.loads(ln)["id"]: json.loads(ln) for ln in lines}
            self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-11-25")
            self.assertEqual(by_id[2]["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(by_id[3]["result"]["protocolVersion"], "2024-11-05")
            self.assertEqual(by_id[4]["result"]["protocolVersion"], "2025-03-26")

            status_sc = by_id[5]["result"]["structuredContent"]
            self.assertEqual(status_sc["policy"]["default_timeout_seconds"], 60.0)
            self.assertEqual(status_sc["policy"]["max_wait_timeout_seconds"], 150.0)
            self.assertEqual(status_sc["policy"]["heartbeat_interval_seconds"], 5.0)
            # Debug logging went to stderr only and never leaked secrets
            self.assertIn("[icodex-mcp:proto] tool_call_start", proc.stderr)
            self.assertIn("[icodex-mcp:proto] tool_call_done", proc.stderr)
            self.assertNotIn("sk-super-secret-value-999", proc.stderr)

    async def test_stdio_broken_pipe_cancels_active_tasks_promptly(self) -> None:
        from transport_stdio import StdioTransport

        task_cancelled = asyncio.Event()
        task_started = asyncio.Event()

        class _SlowProto(MCPProtocol):
            async def handle_message(self, message, *, send_notification=None):
                task_started.set()
                try:
                    if send_notification is not None:
                        await asyncio.sleep(0.05)
                        await send_notification({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": "p", "progress": 1}})
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    task_cancelled.set()
                    raise
                return None

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pool = AppServerPool(Path("/bin/true"))
            ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=base / "shared",
                homes_dir=base / "homes",
                codex_bin=Path("/bin/true"),
                startup_cwd=base,
                security=SecurityConfig(),
                pool=pool,
                jobs=JobManager(),
                base_env={},
            )
            proto = _SlowProto(ctx)
            in_r, in_w = os.pipe()
            out_r, out_w = os.pipe()
            in_stream = os.fdopen(in_r, "rb", buffering=0)
            out_stream = os.fdopen(out_w, "wb", buffering=0)
            try:
                transport = StdioTransport(proto, in_stream=in_stream, out_stream=out_stream)
                serve_task = asyncio.create_task(transport.serve_forever())
                os.write(in_w, b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
                await asyncio.wait_for(task_started.wait(), timeout=2.0)
                # Close reader end of stdout while stdin is STILL OPEN -> BrokenPipeError on write!
                os.close(out_r)
                out_r = -1
                await asyncio.wait_for(serve_task, timeout=3.0)
                self.assertTrue(task_cancelled.is_set(), "Active task must be cancelled on BrokenPipeError")
            finally:
                if out_r >= 0:
                    os.close(out_r)
                os.close(in_w)
                in_stream.close()
                out_stream.close()

    async def test_protocol_log_notification_level_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pool = AppServerPool(Path("/bin/true"))
            ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=base / "shared",
                homes_dir=base / "homes",
                codex_bin=Path("/bin/true"),
                startup_cwd=base,
                security=SecurityConfig(),
                pool=pool,
                jobs=JobManager(),
                base_env={"OPENAI_API_KEY": "sk-redact-me-123"},
            )
            proto = MCPProtocol(ctx)
            sent: list[dict] = []

            async def _send(msg: dict) -> None:
                sent.append(msg)

            await proto.emit_log(_send, "info", "phase=starting sk-redact-me-123")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["method"], "notifications/message")
            self.assertEqual(sent[0]["params"]["level"], "info")
            self.assertNotIn("sk-redact-me-123", str(sent[0]["params"]["data"]))

            await proto.handle_message({"jsonrpc": "2.0", "id": 10, "method": "logging/setLevel", "params": {"level": "warning"}})
            await proto.emit_log(_send, "info", "should-be-filtered")
            await proto.emit_log(_send, "warning", "should-pass")
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]["params"]["level"], "warning")

            # Invalid logging level must be rejected with -32602
            bad_lvl = await proto.handle_message(
                {"jsonrpc": "2.0", "id": 11, "method": "logging/setLevel", "params": {"level": "bogus"}}
            )
            self.assertEqual(bad_lvl["error"]["code"], -32602)
            self.assertEqual(proto.log_level, "warning")

    async def test_stdio_broken_pipe_after_eof_cancels_draining_tasks(self) -> None:
        from transport_stdio import StdioTransport

        task_cancelled = asyncio.Event()
        task_started = asyncio.Event()

        class _SlowEofProto(MCPProtocol):
            async def handle_message(self, message, *, send_notification=None):
                task_started.set()
                try:
                    await asyncio.sleep(0.12)
                    if send_notification is not None:
                        await send_notification(
                            {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": "p", "progress": 1}}
                        )
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    task_cancelled.set()
                    raise
                return None

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=base / "shared",
                homes_dir=base / "homes",
                codex_bin=Path("/bin/true"),
                startup_cwd=base,
                security=SecurityConfig(),
                pool=AppServerPool(Path("/bin/true")),
                jobs=JobManager(),
                base_env={},
            )
            proto = _SlowEofProto(ctx)
            in_r, in_w = os.pipe()
            out_r, out_w = os.pipe()
            in_stream = os.fdopen(in_r, "rb", buffering=0)
            out_stream = os.fdopen(out_w, "wb", buffering=0)
            try:
                transport = StdioTransport(proto, in_stream=in_stream, out_stream=out_stream)
                serve_task = asyncio.create_task(transport.serve_forever())
                os.write(in_w, b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
                await asyncio.wait_for(task_started.wait(), timeout=2.0)
                # Close stdin (clean EOF) FIRST so serve_forever enters EOF task drain
                os.close(in_w)
                in_w = -1
                await asyncio.sleep(0.04)
                # Now close stdout reader AFTER stdin EOF -> BrokenPipeError mid-drain!
                os.close(out_r)
                out_r = -1
                await asyncio.wait_for(serve_task, timeout=2.0)
                self.assertTrue(task_cancelled.is_set(), "Draining task must be cancelled on BrokenPipeError after EOF")
            finally:
                if out_r >= 0:
                    os.close(out_r)
                if in_w >= 0:
                    os.close(in_w)
                in_stream.close()
                out_stream.close()

    async def test_http_sse_streaming_heartbeat_phase_logs_and_disconnect(self) -> None:
        from transport_http import StreamableHttpTransport

        gate = asyncio.Event()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = JobManager(heartbeat_interval=0.1)
            ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=base / "shared",
                homes_dir=base / "homes",
                codex_bin=Path("/bin/true"),
                startup_cwd=base,
                security=SecurityConfig(),
                pool=AppServerPool(Path("/bin/true")),
                jobs=jobs,
                base_env={},
            )
            proto = MCPProtocol(ctx)
            token = "sse-test-token-123"
            http = StreamableHttpTransport(proto, host="127.0.0.1", port=0, auth_token=token)
            host, port = await http.start()

            async def _bg_runner(job):
                job.set_phase("running", message="working")
                await job.emit_phase_log("running", "working", force=True)
                job.started_event.set()
                await gate.wait()
                return {"status": "completed", "text": "ok"}

            try:
                # Start a background job so we can wait on it over real Streamable HTTP SSE
                started = await jobs.start_and_await(
                    kind="run",
                    metadata={},
                    runner=_bg_runner,
                    timeout_seconds=0.05,
                    async_mode=True,
                )
                job_id = started["job_id"]

                # 1. Open SSE request for icodex_job_wait -> expect heartbeat notifications/progress + final promoted frame
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 21,
                        "method": "tools/call",
                        "params": {
                            "name": "icodex_job_wait",
                            "arguments": {"job_id": job_id, "timeout_seconds": 0.3},
                            "_meta": {"progressToken": "sse-tok"},
                        },
                    }
                ).encode("utf-8")
                req = (
                    f"POST /mcp HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {token}\r\n"
                    f"Accept: text/event-stream\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"\r\n"
                ).encode("latin-1") + body
                r1, w1 = await asyncio.open_connection(host, port)
                w1.write(req)
                await w1.drain()
                raw1 = await asyncio.wait_for(r1.read(), timeout=3.0)
                w1.close()
                await w1.wait_closed()
                text1 = raw1.decode("utf-8", errors="replace")
                self.assertIn("Content-Type: text/event-stream", text1)
                frames = [
                    json.loads(ln[6:])
                    for ln in text1.splitlines()
                    if ln.startswith("data: ")
                ]
                progress_frames = [f for f in frames if f.get("method") == "notifications/progress"]
                self.assertGreaterEqual(len(progress_frames), 1, f"Expected SSE heartbeats in {frames}")
                self.assertTrue(
                    any("heartbeat:" in str(f["params"].get("message", "")) for f in progress_frames),
                    progress_frames,
                )
                final_resp = [f for f in frames if f.get("id") == 21]
                self.assertEqual(len(final_resp), 1)
                self.assertEqual(final_resp[0]["result"]["structuredContent"]["status"], "running")

                # 2. Client disconnect mid-SSE stream detaches promptly without killing the background job
                body2 = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 22,
                        "method": "tools/call",
                        "params": {
                            "name": "icodex_job_wait",
                            "arguments": {"job_id": job_id, "timeout_seconds": 15.0},
                            "_meta": {"progressToken": "sse-disc"},
                        },
                    }
                ).encode("utf-8")
                req2 = (
                    f"POST /mcp HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {token}\r\n"
                    f"Accept: text/event-stream\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body2)}\r\n"
                    f"\r\n"
                ).encode("latin-1") + body2
                r2, w2 = await asyncio.open_connection(host, port)
                w2.write(req2)
                await w2.drain()
                # Read headers + first heartbeat then abruptly disconnect
                head = await asyncio.wait_for(r2.readuntil(b"\r\n\r\n"), timeout=2.0)
                self.assertIn(b"200 OK", head)
                first_chunk = await asyncio.wait_for(r2.readuntil(b"\n\n"), timeout=2.0)
                self.assertIn(b"notifications/progress", first_chunk)
                w2.close()
                await w2.wait_closed()
                # Server's client handler task must finish promptly once next heartbeat hits broken pipe
                for _ in range(30):
                    if not http._client_tasks:
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(len(http._client_tasks), 0, "Disconnected SSE client task leaked")
                # Background job itself MUST still be running (not killed by SSE disconnect)
                self.assertEqual(jobs.get(job_id).status, "running")  # type: ignore[union-attr]
                gate.set()
                done = await jobs.wait_job(job_id, timeout_seconds=2.0)
                self.assertEqual(done["status"], "completed")
            finally:
                gate.set()
                await http.close()
                await jobs.shutdown_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
