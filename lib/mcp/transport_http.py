"""Pure-stdlib asyncio loopback-only Streamable HTTP transport for MCP.

Security invariants:
- Refuses any non-loopback bind host at startup.
- Validates HTTP Host header against loopback (prevents DNS rebinding).
- Validates Origin header when present (loopback or explicit --allowed-origin).
- Enforces constant-time Bearer token auth on /mcp.
- Enforces request body size limit (default 4 MiB).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import sys
from typing import Any

from .protocol import MCPProtocol
from .security import (
    is_loopback_host,
    validate_bearer_token,
    validate_http_host_header,
    validate_http_origin,
)

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024


class StreamableHttpTransport:
    """Minimal pure-stdlib asyncio HTTP/1.1 Streamable HTTP server for MCP."""

    def __init__(
        self,
        protocol: MCPProtocol,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        auth_token: str,
        allowed_origins: tuple[str, ...] = (),
        max_body_bytes: int = MAX_BODY_BYTES,
    ):
        if not is_loopback_host(host):
            raise ValueError(
                f"HTTP transport host '{host}' is not loopback; only 127.0.0.1, ::1, or localhost are allowed"
            )
        if not auth_token:
            raise ValueError("HTTP transport requires a non-empty bearer auth_token")
        self.protocol = protocol
        self.host = host
        self.port = port
        self.auth_token = auth_token
        self.allowed_origins = allowed_origins
        self.max_body_bytes = max_body_bytes
        self._server: asyncio.AbstractServer | None = None
        self._sessions: set[str] = set()
        self.bound_port: int | None = None

    async def start(self) -> tuple[str, int]:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
            limit=MAX_HEADER_BYTES,
        )
        sockets = self._server.sockets
        if sockets:
            sockname = sockets[0].getsockname()
            self.bound_port = int(sockname[1])
            bound_host = str(sockname[0])
        else:
            bound_host = self.host
            self.bound_port = self.port
        return bound_host, self.bound_port

    async def serve_forever(self, stop_event: asyncio.Event | None = None) -> None:
        host, port = await self.start()
        sys.stderr.write(
            f"[icodex-mcp] Streamable HTTP listening on http://{host}:{port}/mcp\n"
        )
        sys.stderr.flush()
        assert self._server is not None
        try:
            if stop_event is not None:
                await stop_event.wait()
            else:
                await self._server.serve_forever()
        finally:
            await self.close()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return

        try:
            head_text = raw_head[:-4].decode("latin-1")
            lines = head_text.split("\r\n")
            if not lines:
                await self._send_json(writer, 400, {"error": "Bad Request"})
                return
            req_parts = lines[0].split(" ", 2)
            if len(req_parts) != 3:
                await self._send_json(writer, 400, {"error": "Malformed request line"})
                return
            method, target, _version = req_parts
            path = target.split("?", 1)[0]

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

            # 1. Host header check (DNS rebinding guard)
            if not validate_http_host_header(headers.get("host")):
                await self._send_json(writer, 403, {"error": "Forbidden host header"})
                return

            # 2. Origin header check (CSRF guard)
            if not validate_http_origin(headers.get("origin"), self.allowed_origins):
                await self._send_json(writer, 403, {"error": "Forbidden Origin header"})
                return

            if path == "/health" and method == "GET":
                await self._send_json(writer, 200, {"status": "ok", "server": "icodex-mcp"})
                return

            if path != "/mcp":
                await self._send_json(writer, 404, {"error": "Not Found"})
                return

            # 3. Bearer token authentication
            if not validate_bearer_token(headers.get("authorization"), self.auth_token):
                await self._send_json(
                    writer,
                    401,
                    {"error": "Unauthorized"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="icodex-mcp"'},
                )
                return

            if method == "DELETE":
                sid = headers.get("mcp-session-id")
                if sid and sid in self._sessions:
                    self._sessions.discard(sid)
                    await self._send_json(writer, 200, {"closed": True})
                else:
                    await self._send_json(writer, 404, {"error": "Unknown session"})
                return

            if method != "POST":
                await self._send_json(
                    writer,
                    405,
                    {"error": "Method Not Allowed"},
                    extra_headers={"Allow": "POST, DELETE"},
                )
                return

            # 4. Read request body with strict byte cap (Content-Length or chunked)
            te = headers.get("transfer-encoding", "").lower()
            if "chunked" in te:
                body = await self._read_chunked_body(reader)
                if body is None:
                    await self._send_json(writer, 413, {"error": "Request body exceeds limit"})
                    return
            else:
                cl_raw = headers.get("content-length", "0")
                try:
                    content_length = int(cl_raw)
                except ValueError:
                    await self._send_json(writer, 400, {"error": "Invalid Content-Length"})
                    return
                if content_length < 0 or content_length > self.max_body_bytes:
                    await self._send_json(writer, 413, {"error": "Request body exceeds limit"})
                    return
                body = await asyncio.wait_for(reader.readexactly(content_length), timeout=30.0)
            try:
                msg = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self._send_json(
                    writer,
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                )
                return

            # Session handling
            sid = headers.get("mcp-session-id")
            is_init = isinstance(msg, dict) and msg.get("method") == "initialize"
            if is_init:
                sid = secrets.token_urlsafe(24)
                self._sessions.add(sid)
            elif sid and sid not in self._sessions:
                await self._send_json(writer, 404, {"error": "Unknown Mcp-Session-Id"})
                return

            accept = headers.get("accept", "")
            wants_sse = "text/event-stream" in accept and isinstance(msg, dict) and "id" in msg

            resp_headers: dict[str, str] = {}
            if sid:
                resp_headers["Mcp-Session-Id"] = sid

            if wants_sse:
                await self._handle_sse_request(writer, msg, resp_headers)
                return

            response = await self.protocol.handle_message(msg)
            if response is None:
                await self._send_empty(writer, 202, extra_headers=resp_headers)
            else:
                await self._send_json(writer, 200, response, extra_headers=resp_headers)
        except asyncio.IncompleteReadError:
            await self._send_json(writer, 400, {"error": "Incomplete request body"})
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._send_json(
                    writer,
                    500,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    },
                )
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _read_chunked_body(self, reader: asyncio.StreamReader) -> bytes | None:
        buf = bytearray()
        while True:
            size_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=15.0)
            size_str = size_line[:-2].split(b";", 1)[0].strip()
            chunk_size = int(size_str, 16)
            if chunk_size == 0:
                await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=15.0)
                return bytes(buf)
            if len(buf) + chunk_size > self.max_body_bytes:
                return None
            chunk = await asyncio.wait_for(reader.readexactly(chunk_size), timeout=30.0)
            buf.extend(chunk)
            crlf = await asyncio.wait_for(reader.readexactly(2), timeout=15.0)
            if crlf != b"\r\n":
                raise ValueError("Malformed chunk terminator")

    async def _handle_sse_request(
        self,
        writer: asyncio.StreamWriter,
        msg: dict[str, Any],
        extra_headers: dict[str, str],
    ) -> None:
        header_lines = [
            "HTTP/1.1 200 OK",
            "Content-Type: text/event-stream; charset=utf-8",
            "Cache-Control: no-cache",
            "Connection: close",
        ]
        for k, v in extra_headers.items():
            header_lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

        write_lock = asyncio.Lock()

        async def _send_sse(payload: dict[str, Any]) -> None:
            frame = f"event: message\ndata: {json.dumps(payload, separators=(',', ':'), ensure_ascii=False)}\n\n"
            async with write_lock:
                writer.write(frame.encode("utf-8"))
                await writer.drain()

        response = await self.protocol.handle_message(msg, send_notification=_send_sse)
        if response is not None:
            await _send_sse(response)

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        reason = _HTTP_REASONS.get(status, "OK")
        lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        await writer.drain()

    async def _send_empty(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        reason = _HTTP_REASONS.get(status, "Accepted")
        lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Length: 0",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()


_HTTP_REASONS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    500: "Internal Server Error",
}
