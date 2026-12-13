"""MCP JSON-RPC 2.0 protocol dispatcher (supports 2025-11-25, 2025-06-18, 2025-03-26, and 2024-11-05)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
from typing import Any, Awaitable, Callable

from version import __version__
from jobs import CancelHook
from tools import RuntimeContext, dispatch_tool, get_tool_definitions

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

_LOG_LEVEL_SEVERITY: dict[str, int] = {
    "debug": 10,
    "info": 20,
    "notice": 25,
    "warning": 30,
    "error": 40,
    "critical": 50,
    "alert": 60,
    "emergency": 70,
}

NotificationSender = Callable[[dict[str, Any]], Awaitable[None]]


class MCPProtocol:
    """Stateless/session-aware MCP JSON-RPC 2.0 request dispatcher."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        self._in_flight_cancels: dict[str | int, CancelHook] = {}
        self._in_flight_tasks: dict[str | int, asyncio.Task[Any]] = {}
        self._client_cancelled_ids: set[str | int] = set()
        self.log_level: str = "info"

    def _debug_enabled(self) -> bool:
        return (
            os.environ.get("ICODEX_MCP_DEBUG_PROTOCOL") == "1"
            or self.ctx.base_env.get("ICODEX_MCP_DEBUG_PROTOCOL") == "1"
        )

    def _debug_log(self, event: str, **fields: Any) -> None:
        if not self._debug_enabled():
            return
        parts = [f"{k}={v}" for k, v in fields.items() if v is not None]
        line = f"[icodex-mcp:proto] {event}" + (" " + " ".join(parts) if parts else "")
        with contextlib.suppress(Exception):
            sys.stderr.write(self.ctx.redact(line) + "\n")
            sys.stderr.flush()

    def _should_emit_log(self, level: str) -> bool:
        return _LOG_LEVEL_SEVERITY.get(level, 20) >= _LOG_LEVEL_SEVERITY.get(self.log_level, 20)

    async def emit_log(
        self,
        send_notification: NotificationSender | None,
        level: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        if send_notification is None or not self._should_emit_log(level):
            return
        payload_data: Any = dict(data) if data is not None else self.ctx.redact(message)
        if isinstance(payload_data, dict) and isinstance(payload_data.get("message"), str):
            payload_data["message"] = self.ctx.redact(payload_data["message"])
        await send_notification(
            {
                "jsonrpc": "2.0",
                "method": "notifications/message",
                "params": {
                    "level": level,
                    "logger": "icodex-mcp",
                    "data": payload_data,
                },
            }
        )

    async def handle_message(
        self,
        message: Any,
        *,
        send_notification: NotificationSender | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request: JSON-RPC message must be an object")

        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params")

        if not isinstance(method, str) or not method:
            if has_id:
                return self._error(req_id, -32600, "Invalid Request: missing or invalid method")
            return None

        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                return self._error(req_id, -32602, "Invalid params: expected object")
            return None

        # Notifications (no id)
        if not has_id:
            self._debug_log("recv_notification", method=method)
            await self._handle_notification(method, params)
            return None

        self._debug_log("recv_request", id=req_id, method=method)

        # Requests (with id)
        if method == "initialize":
            client_ver = params.get("protocolVersion")
            negotiated = (
                client_ver
                if isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            self._debug_log("initialize", requested=client_ver, negotiated=negotiated)
            return self._result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "logging": {},
                    },
                    "serverInfo": {
                        "name": "icodex-mcp",
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return self._result(req_id, {})

        if method == "logging/setLevel":
            level = params.get("level")
            if not isinstance(level, str) or level not in _LOG_LEVEL_SEVERITY:
                return self._error(req_id, -32602, f"Invalid params: unsupported logging level {level!r}")
            self.log_level = level
            return self._result(req_id, {})

        if method == "tools/list":
            return self._result(req_id, {"tools": get_tool_definitions()})

        if method == "tools/call":
            return await self._handle_tool_call(req_id, params, send_notification)

        return self._error(req_id, -32601, f"Method not found: {method}")

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method in ("notifications/initialized", "initialized"):
            return
        if method == "notifications/cancelled":
            target_id = params.get("requestId")
            if target_id is not None:
                self._debug_log("client_cancelled", request_id=target_id)
                await self.cancel_request(target_id)
            return

    async def cancel_request(self, request_id: str | int) -> bool:
        hook = self._in_flight_cancels.get(request_id)
        task = self._in_flight_tasks.get(request_id)
        cancelled = False
        if hook is not None or (task is not None and not task.done()):
            self._client_cancelled_ids.add(request_id)
        if hook is not None:
            cancelled = True
            with contextlib.suppress(Exception):
                await hook()
        if task is not None and not task.done():
            cancelled = True
            task.cancel()
        return cancelled

    async def _handle_tool_call(
        self,
        req_id: str | int,
        params: dict[str, Any],
        send_notification: NotificationSender | None,
    ) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or not name:
            return self._error(req_id, -32602, "Invalid params: 'name' must be a non-empty string")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return self._error(req_id, -32602, "Invalid params: 'arguments' must be an object")

        meta = params.get("_meta")
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        started = time.monotonic()
        self._debug_log(
            "tool_call_start",
            id=req_id,
            tool=name,
            has_progress_token=progress_token is not None,
        )

        progress_sender = None
        if progress_token is not None and send_notification is not None:

            async def _send_progress(progress: float, total: float | None, message: str) -> None:
                notif_params: dict[str, Any] = {
                    "progressToken": progress_token,
                    "progress": progress,
                    "message": self.ctx.redact(message),
                }
                if total is not None:
                    notif_params["total"] = total
                self._debug_log(
                    "send_progress",
                    id=req_id,
                    tool=name,
                    progress=progress,
                )
                await send_notification(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": notif_params,
                    }
                )

            progress_sender = _send_progress

        log_sender = None
        if send_notification is not None:

            async def _send_log(level: str, message: str, data: dict[str, Any] | None = None) -> None:
                self._debug_log("send_log", id=req_id, tool=name, level=level)
                await self.emit_log(send_notification, level, message, data)

            log_sender = _send_log

        def _register_cancel(hook: CancelHook) -> None:
            self._in_flight_cancels[req_id] = hook

        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._in_flight_tasks[req_id] = cur_task

        try:
            payload, is_error = await dispatch_tool(
                self.ctx,
                name,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
                on_register_cancel=_register_cancel,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err_code = (
                payload.get("error", {}).get("code")
                if isinstance(payload.get("error"), dict)
                else None
            )
            self._debug_log(
                "tool_call_done",
                id=req_id,
                tool=name,
                status=payload.get("status"),
                is_error=bool(is_error),
                error_code=err_code,
                elapsed_ms=elapsed_ms,
            )
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            return self._result(
                req_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "structuredContent": payload,
                    "isError": bool(is_error),
                },
            )
        except asyncio.CancelledError:
            if req_id not in self._client_cancelled_ids:
                raise
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self._debug_log("tool_call_cancelled", id=req_id, tool=name, elapsed_ms=elapsed_ms)
            payload = {
                "status": "cancelled",
                "error": {"code": "request_cancelled", "message": "Request cancelled by client"},
            }
            return self._result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "structuredContent": payload,
                    "isError": True,
                },
            )
        finally:
            self._in_flight_cancels.pop(req_id, None)
            self._in_flight_tasks.pop(req_id, None)
            self._client_cancelled_ids.discard(req_id)

    @staticmethod
    def _result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
