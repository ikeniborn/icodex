#!/usr/bin/env python3
"""Synchronous newline-delimited client for the Codex App Server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TextIO


class AppServerError(Exception):
    pass


def format_progress_notification(method: str, params: dict[str, object]) -> str | None:
    """Return a compact single-line milestone description for opt-in stderr progress, or None."""
    if method == "turn/started":
        turn = params.get("turn")
        tid = turn.get("id") if isinstance(turn, dict) else params.get("turnId")
        return f"phase=running event=turn_started turn_id={tid or ''}".strip()
    if method == "item/started":
        item = params.get("item")
        itype = item.get("type", "unknown") if isinstance(item, dict) else "unknown"
        return f"event=item_started item_type={itype}"
    if method == "item/completed":
        item = params.get("item")
        itype = item.get("type", "unknown") if isinstance(item, dict) else "unknown"
        return f"event=item_completed item_type={itype}"
    if method == "thread/status/changed":
        raw_status = params.get("status")
        status_val = (
            raw_status.get("type")
            if isinstance(raw_status, dict)
            else raw_status
        )
        if isinstance(status_val, str) and status_val:
            return f"event=thread_status status={status_val}"
        return None
    if method == "turn/plan/updated":
        plan = params.get("plan")
        steps = len(plan) if isinstance(plan, list) else 0
        return f"event=plan_updated steps={steps}"
    if method == "item/mcpToolCall/progress":
        msg = str(params.get("message") or "").replace("\n", " ").strip()[:120]
        return f"event=mcp_tool_progress message={msg}" if msg else "event=mcp_tool_progress"
    if method == "error":
        err = params.get("error")
        detail = (
            str(err.get("message") or err)
            if isinstance(err, dict)
            else str(err or params.get("message") or "error")
        ).replace("\n", " ").strip()[:120]
        return f"event=error detail={detail}"
    if method == "turn/completed":
        turn = params.get("turn")
        status = turn.get("status", "completed") if isinstance(turn, dict) else "completed"
        return f"phase={status} event=turn_completed"
    return None


class AppServerClient:
    def __init__(self, command: list[str], cwd: Path, env: Mapping[str, str] | None = None):
        self.command = list(command)
        self.cwd = cwd
        self.next_request_id = 1
        try:
            self.process = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                env=dict(env) if env is not None else None,
            )
        except OSError as exc:
            raise AppServerError(f"cannot start App Server: {exc}") from exc
        if self.process.stdin is None or self.process.stdout is None or self.process.stderr is None:
            self.close()
            raise AppServerError("App Server pipes are unavailable")
        self.stdin: TextIO = self.process.stdin
        self.stdout: TextIO = self.process.stdout
        self._stderr: list[str] = []
        self._stderr_thread = threading.Thread(target=self._capture_stderr, daemon=True)
        self._stderr_thread.start()

    def _capture_stderr(self) -> None:
        assert self.process.stderr is not None
        for chunk in self.process.stderr:
            self._stderr.append(chunk)

    def _error_detail(self) -> str:
        detail = "".join(self._stderr).strip()
        return f": {detail}" if detail else ""

    def _send(self, message: dict[str, object]) -> None:
        try:
            self.stdin.write(json.dumps(message, sort_keys=True, separators=(",", ":")) + "\n")
            self.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise AppServerError(f"cannot write App Server request{self._error_detail()}") from exc

    def _read_message(self) -> dict[str, object]:
        try:
            line = self.stdout.readline()
        except OSError as exc:
            raise AppServerError(f"cannot read App Server response{self._error_detail()}") from exc
        if not line:
            self._stderr_thread.join(timeout=0.2)
            raise AppServerError(f"App Server exited before a complete response{self._error_detail()}")
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AppServerError("App Server emitted malformed JSON") from exc
        if not isinstance(message, dict):
            raise AppServerError("App Server message must be an object")
        return message

    @staticmethod
    def _validate_notification(message: dict[str, object]) -> tuple[str, dict[str, object]]:
        keys = set(message)
        if not {"method", "params"}.issubset(keys) or not keys.issubset(
            {"method", "params", "emittedAtMs"}
        ):
            raise AppServerError("App Server notification has an invalid shape")
        method = message.get("method")
        params = message.get("params")
        if not isinstance(method, str) or not method or not isinstance(params, dict):
            raise AppServerError("App Server notification has invalid method or params")
        if "emittedAtMs" in message and (
            type(message["emittedAtMs"]) is not int or message["emittedAtMs"] < 0
        ):
            raise AppServerError("App Server notification has invalid emittedAtMs metadata")
        return method, params

    def notify(self, method: str, params: dict[str, object]) -> None:
        if not isinstance(method, str) or not method or not isinstance(params, dict):
            raise AppServerError("invalid App Server notification")
        self._send({"method": method, "params": params})

    @staticmethod
    def _validate_server_request(message: dict[str, object]) -> tuple[str | int, str]:
        if set(message) != {"id", "method", "params"}:
            raise AppServerError("App Server request has an invalid shape")
        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params")
        if (
            (type(request_id) is not int and not isinstance(request_id, str))
            or isinstance(request_id, str) and not request_id
            or not isinstance(method, str)
            or not method
            or not isinstance(params, dict)
        ):
            raise AppServerError("App Server request has invalid id, method, or params")
        return request_id, method

    def _decline_server_request(self, message: dict[str, object]) -> None:
        request_id, _ = self._validate_server_request(message)
        self._send(
            {
                "id": request_id,
                "error": {"code": -32601, "message": "Unsupported server request"},
            }
        )

    def request(
        self,
        method: str,
        params: dict[str, object],
        before_send: Callable[[int, dict[str, object]], None] | None = None,
    ) -> dict[str, object]:
        """Allocate an ID, persist correlation, flush one request, and return its result."""
        if not isinstance(method, str) or not method or not isinstance(params, dict):
            raise AppServerError("invalid App Server request")
        request_id = self.next_request_id
        self.next_request_id += 1
        request: dict[str, object] = {"method": method, "id": request_id, "params": params}
        if before_send is not None:
            before_send(request_id, request)
        self._send(request)
        while True:
            message = self._read_message()
            if "id" not in message:
                self._validate_notification(message)
                continue
            if "method" in message:
                self._decline_server_request(message)
                continue
            if message.get("id") != request_id:
                raise AppServerError("App Server response ID does not match the request")
            if set(message) == {"id", "result"} and isinstance(message.get("result"), dict):
                return message["result"]  # type: ignore[return-value]
            if set(message) == {"id", "error"} and isinstance(message.get("error"), dict):
                error = message["error"]
                detail = error.get("message") if isinstance(error.get("message"), str) else "unknown error"
                raise AppServerError(
                    f"App Server request {method} failed: {detail}{self._error_detail()}"
                )
            raise AppServerError("App Server response has an invalid shape")

    def wait_for_turn(
        self,
        turn_id: str,
        *,
        on_notification: Callable[[str, dict[str, object]], None] | None = None,
    ) -> dict[str, object]:
        """Consume validated notifications until the requested turn is terminal."""
        if not isinstance(turn_id, str) or not turn_id:
            raise AppServerError("turn ID must be a non-empty string")
        emit_stderr = on_notification is None and os.environ.get("ICODEX_PROFILE_PROGRESS") == "1"
        while True:
            message = self._read_message()
            if "id" in message:
                if "method" in message:
                    self._decline_server_request(message)
                    continue
                raise AppServerError("unexpected App Server response while waiting for a turn")
            method, params = self._validate_notification(message)
            if on_notification is not None:
                on_notification(method, params)
            elif emit_stderr:
                formatted = format_progress_notification(method, params)
                if formatted:
                    sys.stderr.write(f"[icodex-profile] {formatted}\n")
                    sys.stderr.flush()
            if method != "turn/completed":
                continue
            turn = params.get("turn")
            if not isinstance(turn, dict):
                raise AppServerError("turn/completed must contain a turn object")
            notified_id = turn.get("id")
            status = turn.get("status")
            if not isinstance(notified_id, str) or not isinstance(status, str):
                raise AppServerError("turn/completed has invalid terminal fields")
            if notified_id != turn_id:
                continue
            if status not in {"completed", "interrupted", "failed"}:
                raise AppServerError("turn/completed has a non-terminal status")
            return turn

    def close(self) -> None:
        process = getattr(self, "process", None)
        if process is None:
            return
        try:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        finally:
            thread = getattr(self, "_stderr_thread", None)
            if thread is not None:
                thread.join(timeout=0.2)

    def __enter__(self) -> "AppServerClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
