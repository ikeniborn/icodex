"""Pure-stdlib asyncio multiplexed JSON-RPC client and pool for `codex app-server --stdio`."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import json
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from version import __version__

ProgressCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]
ReconcileCallback = Callable[[str], Awaitable[dict[str, Any] | None]]

_MILESTONE_EVENTS = frozenset(
    {
        "turn_started",
        "item_started",
        "item_completed",
        "plan_updated",
        "thread_status_changed",
        "mcp_tool_progress",
        "error",
        "turn_completed",
        "thread_closed",
        "turn_reconciled",
    }
)


def _extract_status_type(raw: Any) -> str | None:
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, dict):
        t = raw.get("type")
        if isinstance(t, str) and t:
            return t
    return None


def _summarize_item(item: dict[str, Any]) -> str:
    itype = str(item.get("type") or "unknown")
    if itype in ("commandExecution", "command_execution"):
        cmd = item.get("command")
        if isinstance(cmd, str) and cmd:
            return cmd[:120]
        if isinstance(cmd, list):
            return " ".join(str(x) for x in cmd)[:120]
    if itype in ("mcpToolCall", "mcp_tool_call"):
        srv = item.get("server") or ""
        tool = item.get("tool") or item.get("name") or ""
        if srv or tool:
            return f"{srv}:{tool}" if srv else str(tool)
    if itype in ("fileChange", "file_change"):
        changes = item.get("changes")
        if isinstance(changes, list):
            return f"{len(changes)} file(s)"
    phase = item.get("phase")
    if isinstance(phase, str) and phase:
        return f"{itype} ({phase})"
    return itype


def _phase_for_item(item: dict[str, Any]) -> str | None:
    itype = item.get("type")
    if itype == "enteredReviewMode":
        return "reviewing"
    if itype == "exitedReviewMode":
        return "finalizing"
    if itype in ("commandExecution", "command_execution"):
        return "executing_command"
    if itype in ("mcpToolCall", "mcp_tool_call"):
        return "calling_tool"
    if itype == "reasoning":
        return "reasoning"
    if itype in ("fileChange", "file_change"):
        return "editing_files"
    if itype in ("agentMessage", "agent_message"):
        return "commentary" if item.get("phase") == "commentary" else "responding"
    return None


class AppServerError(Exception):
    """Error raised when communicating with codex app-server."""

    def __init__(self, message: str, *, code: str = "app_server_error", rpc_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.rpc_code = rpc_code


def build_fail_closed_response(request_id: str | int, method: str) -> dict[str, Any]:
    """Build a schema-valid fail-closed response for any Codex App Server ServerRequest."""
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"id": request_id, "result": {"decision": "decline"}}
    if method == "item/tool/requestUserInput":
        return {"id": request_id, "result": {"answers": {}}}
    if method == "mcpServer/elicitation/request":
        return {"id": request_id, "result": {"action": "decline"}}
    if method == "item/permissions/requestApproval":
        return {"id": request_id, "result": {"permissions": {}, "scope": "turn"}}
    if method == "item/tool/call":
        return {
            "id": request_id,
            "result": {
                "success": False,
                "errorMessage": "Dynamic tool calls are disabled by icodex MCP server",
            },
        }
    if method in ("applyPatchApproval", "execCommandApproval"):
        return {
            "id": request_id,
            "result": {
                "decision": {
                    "denied": {
                        "rejection": "Declined automatically by non-interactive icodex MCP server"
                    }
                }
            },
        }
    return {
        "id": request_id,
        "error": {
            "code": -32601,
            "message": f"Unsupported server request declined by icodex MCP server: {method}",
        },
    }


@dataclass
class TurnCollector:
    """Collects streaming notifications, telemetry, and terminal outcome for a single turn."""

    thread_id: str
    turn_id: str | None = None
    progress_cb: ProgressCallback | None = None
    reconcile_fn: ReconcileCallback | None = None
    delta_throttle_seconds: float = 0.5
    reconcile_grace_seconds: float = 2.5
    accept_first_started_turn: bool = False
    delta_chunks: list[str] = field(default_factory=list)
    final_delta_chunks: list[str] = field(default_factory=list)
    completed_agent_messages: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    declined_requests: list[dict[str, Any]] = field(default_factory=list)
    token_usage: dict[str, Any] | None = None
    terminal_turn: dict[str, Any] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    progress_steps: int = 0
    root_turn_id: str | None = None
    active_turn_id: str | None = None
    accepted_turn_ids: set[str] = field(default_factory=set)
    last_event_at: float = field(default_factory=time.monotonic)
    last_event_method: str | None = None
    thread_status: str | None = None
    phase: str = "starting"
    active_item: dict[str, Any] | None = None
    items_started: int = 0
    items_completed: int = 0
    commands_executed: int = 0
    recent_events: collections.deque[dict[str, Any]] = field(
        default_factory=lambda: collections.deque(maxlen=10)
    )
    _explicit_commentary_messages: list[str] = field(default_factory=list)
    _final_answer_messages: list[str] = field(default_factory=list)
    _agent_messages: list[tuple[str, str | None]] = field(default_factory=list)
    _non_commentary_messages: list[str] = field(default_factory=list)
    _after_last_non_agent_messages: list[str] = field(default_factory=list)
    _had_non_agent_after_agent: bool = False
    _review_fallback_text: str | None = None
    _item_phases: dict[str, str] = field(default_factory=dict)
    _recorded_item_ids: set[str] = field(default_factory=set)
    _counted_command_ids: set[str] = field(default_factory=set)
    _delta_len: int = 0
    _completed_agent_len: int = 0
    _saw_turn_started: bool = False
    _saw_active_status: bool = False
    _last_delta_emit_at: float = 0.0
    _pending_throttled_event: tuple[str, dict[str, Any]] | None = None
    _throttle_timer: asyncio.Task[None] | None = None
    _reconcile_task: asyncio.Task[None] | None = None
    _progress_queue: collections.deque[tuple[str, dict[str, Any]]] = field(
        default_factory=lambda: collections.deque(maxlen=256)
    )
    _progress_pump: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.turn_id, str) and self.turn_id:
            if self.root_turn_id is None:
                self.root_turn_id = self.turn_id
            if self.active_turn_id is None:
                self.active_turn_id = self.turn_id
            self.accepted_turn_ids.add(self.turn_id)

    def register_turn_id(self, turn_id: str, *, active: bool = True) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            return
        self.accepted_turn_ids.add(turn_id)
        if self.root_turn_id is None:
            self.root_turn_id = turn_id
        if active or self.active_turn_id is None:
            self.active_turn_id = turn_id
            self.turn_id = turn_id

    def _sync_turn_id(self) -> None:
        if isinstance(self.turn_id, str) and self.turn_id and self.turn_id not in self.accepted_turn_ids:
            self.register_turn_id(self.turn_id, active=True)

    @property
    def partial_text_length(self) -> int:
        if self._delta_len > 0:
            return self._delta_len
        if self.completed_agent_messages:
            return self._completed_agent_len + max(0, len(self.completed_agent_messages) - 1) * 2
        if self._review_fallback_text:
            return len(self._review_fallback_text)
        return 0

    @property
    def partial_text(self) -> str:
        if self.delta_chunks:
            return "".join(self.delta_chunks)
        if self.completed_agent_messages:
            return "\n\n".join(self.completed_agent_messages)
        if self._review_fallback_text:
            return self._review_fallback_text
        return ""

    @property
    def all_text(self) -> str:
        if self.completed_agent_messages:
            return "\n\n".join(self.completed_agent_messages)
        if self.delta_chunks:
            return "".join(self.delta_chunks)
        if self._review_fallback_text:
            return self._review_fallback_text
        return ""

    @property
    def commentary(self) -> list[str]:
        if self._final_answer_messages:
            return [text for text, phase in self._agent_messages if phase != "final_answer"]
        if (
            self._non_commentary_messages
            and self._had_non_agent_after_agent
            and self._after_last_non_agent_messages
        ):
            cut = len(self._non_commentary_messages) - len(self._after_last_non_agent_messages)
            return list(self._explicit_commentary_messages) + list(self._non_commentary_messages[:cut])
        return list(self._explicit_commentary_messages)

    @property
    def final_text(self) -> str:
        if self._final_answer_messages:
            return "\n\n".join(self._final_answer_messages)
        if self._non_commentary_messages:
            if self._had_non_agent_after_agent and self._after_last_non_agent_messages:
                return "\n\n".join(self._after_last_non_agent_messages)
            return "\n\n".join(self._non_commentary_messages)
        if self.final_delta_chunks:
            return "".join(self.final_delta_chunks)
        if self.delta_chunks:
            return "".join(self.delta_chunks)
        if self._review_fallback_text:
            return self._review_fallback_text
        if self._explicit_commentary_messages:
            return "\n\n".join(self._explicit_commentary_messages)
        return ""

    def _record_recent(self, event: str, detail: str = "") -> None:
        entry: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "event": event,
        }
        if detail:
            entry["detail"] = detail[:160]
        self.recent_events.append(entry)

    def activity_snapshot(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "thread_status": self.thread_status,
            "active_item": dict(self.active_item) if self.active_item is not None else None,
            "activity_summary": {
                "items_started": self.items_started,
                "items_completed": self.items_completed,
                "commands_executed": self.commands_executed,
                "delta_chars": self._delta_len,
                "errors": len(self.errors),
                "declined_requests": len(self.declined_requests),
                "last_event_method": self.last_event_method,
            },
            "recent_activity": list(self.recent_events),
        }

    def _count_command_item(self, item: dict[str, Any]) -> None:
        itype = item.get("type")
        if itype not in ("commandExecution", "command_execution"):
            return
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            if item_id in self._counted_command_ids:
                return
            self._counted_command_ids.add(item_id)
        self.commands_executed += 1

    def _record_completed_item(self, item: dict[str, Any]) -> None:
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            if item_id in self._recorded_item_ids:
                return
            self._recorded_item_ids.add(item_id)
        self.items.append(item)
        itype = item.get("type")
        if itype in ("commandExecution", "command_execution"):
            self._count_command_item(item)
        if itype == "enteredReviewMode":
            self.phase = "reviewing"
        elif itype == "exitedReviewMode":
            self.phase = "finalizing"
            review_text = item.get("review")
            if not isinstance(review_text, str) or not review_text.strip():
                review_text = item.get("text")
            if isinstance(review_text, str) and review_text.strip():
                self._review_fallback_text = review_text
        if itype in ("agentMessage", "agent_message"):
            text = item.get("text")
            phase = item.get("phase")
            if phase is None and isinstance(item_id, str):
                phase = self._item_phases.get(item_id)
            if isinstance(text, str) and text:
                norm_phase = phase if isinstance(phase, str) else None
                self.completed_agent_messages.append(text)
                self._completed_agent_len += len(text)
                self._agent_messages.append((text, norm_phase))
                if norm_phase == "commentary":
                    self._explicit_commentary_messages.append(text)
                else:
                    self._non_commentary_messages.append(text)
                    self._after_last_non_agent_messages.append(text)
                    if norm_phase == "final_answer":
                        self._final_answer_messages.append(text)
            return
        if itype not in ("userMessage", "user_message", "reasoning", "error", "enteredReviewMode", "exitedReviewMode"):
            if self._non_commentary_messages:
                self._had_non_agent_after_agent = True
                self._after_last_non_agent_messages.clear()

    def _cancel_reconcile_timer(self) -> None:
        task = self._reconcile_task
        if task is not None and not task.done():
            task.cancel()
        self._reconcile_task = None

    def _schedule_reconcile(self, status_type: str) -> None:
        self._cancel_reconcile_timer()
        try:
            self._reconcile_task = asyncio.create_task(self._reconcile_after_grace(status_type))
        except RuntimeError:
            self._reconcile_task = None

    async def _reconcile_after_grace(self, status_type: str) -> None:
        try:
            await asyncio.sleep(max(0.05, float(self.reconcile_grace_seconds)))
            if self.done.is_set():
                return
            if self.reconcile_fn is not None:
                try:
                    thread_obj = await self.reconcile_fn(self.thread_id)
                except Exception:
                    thread_obj = None
                if self.done.is_set():
                    return
                if isinstance(thread_obj, dict):
                    remote_status = _extract_status_type(thread_obj.get("status"))
                    if remote_status == "active":
                        self.thread_status = "active"
                        return
                    turns = thread_obj.get("turns")
                    if isinstance(turns, list) and turns:
                        matched: dict[str, Any] | None = None
                        for candidate in reversed(turns):
                            if not isinstance(candidate, dict):
                                continue
                            cid = candidate.get("id")
                            croot = candidate.get("rootTurnId")
                            if not self.accepted_turn_ids or (
                                (isinstance(cid, str) and cid in self.accepted_turn_ids)
                                or (isinstance(croot, str) and croot in self.accepted_turn_ids)
                            ):
                                matched = candidate
                                break
                        if matched is not None:
                            t_status = matched.get("status")
                            if t_status in ("inProgress", "running"):
                                return
                            if t_status in ("completed", "failed", "interrupted"):
                                turn_items = matched.get("items")
                                if isinstance(turn_items, list):
                                    had_prior_items = bool(self.items)
                                    for item in turn_items:
                                        if not isinstance(item, dict):
                                            continue
                                        item_id = item.get("id")
                                        if isinstance(item_id, str) and item_id:
                                            self._record_completed_item(item)
                                        elif not had_prior_items:
                                            self._record_completed_item(item)
                                term = dict(matched)
                                term["reconciled"] = True
                                self.terminal_turn = term
                                self.phase = str(t_status)
                                self.active_item = None
                                self._record_recent("turn_reconciled", f"status={t_status} source=thread/read")
                                self.done.set()
                                self._emit_progress(
                                    "turn_reconciled",
                                    {"status": str(t_status), "source": "thread/read"},
                                )
                                return
                    effective_remote = remote_status or status_type
                    has_collected = bool(
                        self.completed_agent_messages
                        or self._review_fallback_text
                        or self.delta_chunks
                    )
                    unmatched_persistent = isinstance(turns, list) and bool(turns)
                    if (
                        effective_remote == "systemError"
                        or self.errors
                        or (effective_remote == "notLoaded" and not has_collected)
                        or (unmatched_persistent and not has_collected)
                    ):
                        final_status = "failed"
                    else:
                        final_status = "completed"
                    term_ephem: dict[str, Any] = {
                        "id": self.active_turn_id or self.root_turn_id or "",
                        "status": final_status,
                        "reconciled": True,
                    }
                    if final_status == "failed":
                        err_code = (
                            "thread_not_loaded"
                            if effective_remote == "notLoaded"
                            else "thread_system_error"
                        )
                        term_ephem["error"] = (
                            self.errors[-1]
                            if self.errors
                            else {
                                "code": err_code,
                                "message": f"Thread transitioned to {effective_remote} without turn/completed",
                            }
                        )
                    self.terminal_turn = term_ephem
                    self.phase = final_status
                    self.active_item = None
                    self._record_recent(
                        "turn_reconciled",
                        f"status={final_status} thread_status={effective_remote}",
                    )
                    self.done.set()
                    self._emit_progress(
                        "turn_reconciled",
                        {"status": final_status, "thread_status": effective_remote},
                    )
                    return

                # thread/read failed or returned None
                has_collected = bool(self.completed_agent_messages or self._review_fallback_text)
                final_status = (
                    "failed"
                    if (status_type == "systemError" or self.errors or not has_collected)
                    else "completed"
                )
                term_err: dict[str, Any] = {
                    "id": self.active_turn_id or self.root_turn_id or "",
                    "status": final_status,
                    "reconciled": True,
                }
                if final_status == "failed":
                    term_err["error"] = (
                        self.errors[-1]
                        if self.errors
                        else {
                            "code": "thread_reconcile_failed",
                            "message": f"Thread transitioned to {status_type} and could not be reconciled",
                        }
                    )
                self.terminal_turn = term_err
                self.phase = final_status
                self.active_item = None
                self._record_recent("turn_reconciled", f"status={final_status} thread_status={status_type}")
                self.done.set()
                self._emit_progress(
                    "turn_reconciled",
                    {"status": final_status, "thread_status": status_type},
                )
                return

            # No reconcile_fn attached (e.g. direct unit test)
            final_status = "failed" if (status_type == "systemError" or self.errors) else "completed"
            term_bare: dict[str, Any] = {
                "id": self.active_turn_id or self.root_turn_id or "",
                "status": final_status,
                "reconciled": True,
            }
            if final_status == "failed":
                term_bare["error"] = (
                    self.errors[-1]
                    if self.errors
                    else {
                        "code": "thread_system_error",
                        "message": f"Thread transitioned to {status_type} without turn/completed",
                    }
                )
            self.terminal_turn = term_bare
            self.phase = final_status
            self.active_item = None
            self._record_recent("turn_reconciled", f"status={final_status} thread_status={status_type}")
            self.done.set()
            self._emit_progress(
                "turn_reconciled",
                {"status": final_status, "thread_status": status_type},
            )
        except asyncio.CancelledError:
            return

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        self._sync_turn_id()
        if self.done.is_set():
            return
        now = time.monotonic()

        # Thread-scoped lifecycle notifications (may not carry turnId)
        if method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            if isinstance(usage, dict):
                self.token_usage = usage
                self.last_event_at = now
                self.last_event_method = method
            return

        if method == "thread/status/changed":
            status_type = _extract_status_type(params.get("status"))
            if status_type:
                self.last_event_at = now
                self.last_event_method = method
                self.thread_status = status_type
                self._record_recent("thread_status", status_type)
                self.progress_steps += 1
                self._emit_progress("thread_status_changed", {"status": status_type})
                if status_type == "active":
                    self._saw_active_status = True
                    self._cancel_reconcile_timer()
                elif (
                    status_type in ("idle", "systemError", "notLoaded")
                    and (self._saw_active_status or self._saw_turn_started)
                    and not self.done.is_set()
                ):
                    self._schedule_reconcile(status_type)
            return

        if method == "thread/closed":
            self.last_event_at = now
            self.last_event_method = method
            self.thread_status = "closed"
            self._cancel_reconcile_timer()
            self._record_recent("thread_closed", self.thread_id)
            self.progress_steps += 1
            if not self.done.is_set():
                has_collected = bool(self.completed_agent_messages or self._review_fallback_text)
                final_status = "completed" if (has_collected and not self.errors) else "failed"
                term_closed: dict[str, Any] = {
                    "id": self.active_turn_id or self.root_turn_id or "",
                    "status": final_status,
                    "reconciled": True,
                }
                if final_status == "failed":
                    term_closed["error"] = (
                        self.errors[-1]
                        if self.errors
                        else {
                            "code": "thread_closed",
                            "message": "Thread closed before turn/completed",
                        }
                    )
                self.terminal_turn = term_closed
                self.phase = final_status
                self.active_item = None
                self.done.set()
                self._emit_progress("thread_closed", {"status": final_status})
            return

        # Dual turn.id handling on turn/started (e.g. review/start rootTurnId -> child turn.id)
        if method == "turn/started":
            turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            started_id = turn_obj.get("id") if isinstance(turn_obj.get("id"), str) else params.get("turnId")
            root_id = (
                turn_obj.get("rootTurnId")
                if isinstance(turn_obj.get("rootTurnId"), str)
                else params.get("rootTurnId")
            )
            matches = (
                not self.accepted_turn_ids
                or (isinstance(started_id, str) and started_id in self.accepted_turn_ids)
                or (
                    isinstance(root_id, str)
                    and bool(root_id)
                    and (root_id == self.root_turn_id or root_id in self.accepted_turn_ids)
                )
                or (
                    self.accept_first_started_turn
                    and not self._saw_turn_started
                    and not root_id
                    and isinstance(started_id, str)
                    and bool(started_id)
                )
            )
            if not matches:
                return
            if isinstance(started_id, str) and started_id:
                self.register_turn_id(started_id, active=True)
            self._saw_turn_started = True
            self.last_event_at = now
            self.last_event_method = method
            if self.thread_status is None:
                self.thread_status = "active"
            if self.phase in ("queued", "starting"):
                self.phase = "running"
            self._record_recent("turn_started", str(started_id or ""))
            self.progress_steps += 1
            self._emit_progress(
                "turn_started",
                {
                    "turn_id": self.active_turn_id,
                    "root_turn_id": self.root_turn_id,
                },
            )
            return

        # Filter turn-scoped notifications against accepted_turn_ids
        if self.accepted_turn_ids:
            notif_turn = params.get("turnId")
            if notif_turn is None and isinstance(params.get("turn"), dict):
                notif_turn = params["turn"].get("id")
            if isinstance(notif_turn, str) and notif_turn and notif_turn not in self.accepted_turn_ids:
                return

        self.last_event_at = now
        self.last_event_method = method

        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                self.delta_chunks.append(delta)
                self._delta_len += len(delta)
                item_id = params.get("itemId")
                is_commentary = isinstance(item_id, str) and self._item_phases.get(item_id) == "commentary"
                if not is_commentary:
                    self.final_delta_chunks.append(delta)
                self.phase = "commentary" if is_commentary else "responding"
                self.progress_steps += 1
                self._emit_progress(
                    "delta",
                    {"delta_len": len(delta), "partial_length": self.partial_text_length},
                )
            return

        if method == "item/commandExecution/outputDelta":
            delta = params.get("delta")
            delta_len = len(delta) if isinstance(delta, str) else 0
            self.phase = "executing_command"
            self.progress_steps += 1
            self._emit_progress("command_output_delta", {"delta_len": delta_len})
            return

        if method.startswith("item/reasoning/"):
            delta = params.get("delta")
            delta_len = len(delta) if isinstance(delta, str) else 0
            self.phase = "reasoning"
            self.progress_steps += 1
            self._emit_progress("reasoning_delta", {"method": method, "delta_len": delta_len})
            return

        if method == "item/mcpToolCall/progress":
            self.phase = "calling_tool"
            msg = str(params.get("message") or "")[:160]
            self._record_recent("mcp_tool_progress", msg)
            self.progress_steps += 1
            self._emit_progress("mcp_tool_progress", {"message": msg})
            return

        if method == "turn/plan/updated":
            explanation = str(params.get("explanation") or "")[:120]
            plan = params.get("plan")
            steps_count = len(plan) if isinstance(plan, list) else 0
            detail = explanation or f"{steps_count} step(s)"
            self._record_recent("plan_updated", detail)
            self.progress_steps += 1
            self._emit_progress("plan_updated", {"steps": steps_count, "detail": detail})
            return

        if method == "item/started":
            item = params.get("item")
            if isinstance(item, dict):
                item_id = item.get("id")
                phase = item.get("phase")
                if isinstance(item_id, str) and item_id and isinstance(phase, str) and phase:
                    self._item_phases[item_id] = phase
                self.items_started += 1
                self._count_command_item(item)
                item_type = str(item.get("type") or "unknown")
                summary = _summarize_item(item)
                self.active_item = {
                    "id": item_id if isinstance(item_id, str) else None,
                    "type": item_type,
                    "phase": phase if isinstance(phase, str) else None,
                    "summary": summary,
                }
                new_phase = _phase_for_item(item)
                if new_phase:
                    self.phase = new_phase
                self._record_recent("item_started", f"{item_type}: {summary}")
                self.progress_steps += 1
                self._emit_progress("item_started", {"item_type": item_type, "summary": summary})
            return

        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict):
                self._record_completed_item(item)
                self.items_completed += 1
                item_type = str(item.get("type") or "unknown")
                summary = _summarize_item(item)
                item_id = item.get("id")
                if self.active_item is not None and (
                    not item_id or self.active_item.get("id") in (None, item_id)
                ):
                    self.active_item = None
                self._record_recent("item_completed", f"{item_type}: {summary}")
                self.progress_steps += 1
                self._emit_progress("item_completed", {"item_type": item_type, "summary": summary})
            return

        if method == "error":
            self.errors.append(params)
            err_obj = params.get("error")
            detail = (
                str(err_obj.get("message") or err_obj)
                if isinstance(err_obj, dict)
                else str(err_obj or params.get("message") or "error")
            )
            self._record_recent("error", detail)
            self._emit_progress("error", {"error": err_obj})
            return

        if method == "turn/completed":
            self._cancel_reconcile_timer()
            turn = params.get("turn")
            if isinstance(turn, dict):
                self.terminal_turn = turn
                turn_items = turn.get("items")
                if isinstance(turn_items, list):
                    had_prior_items = bool(self.items)
                    for item in turn_items:
                        if not isinstance(item, dict):
                            continue
                        item_id = item.get("id")
                        if isinstance(item_id, str) and item_id:
                            self._record_completed_item(item)
                        elif not had_prior_items:
                            self._record_completed_item(item)
            else:
                self.terminal_turn = {"id": self.active_turn_id or self.root_turn_id or "", "status": "completed"}
            final_status = str(self.terminal_turn.get("status") or "completed")
            self.phase = final_status
            self.active_item = None
            self._record_recent("turn_completed", final_status)
            self.done.set()
            self._emit_progress("turn_completed", {"status": final_status})

    def _enqueue_progress(self, event: str, payload: dict[str, Any]) -> None:
        if self.progress_cb is None:
            return
        self._progress_queue.append((event, payload))
        if self._progress_pump is None or self._progress_pump.done():
            try:
                self._progress_pump = asyncio.create_task(self._drain_progress_queue())
            except RuntimeError:
                self._progress_queue.clear()

    def _emit_progress(self, event: str, payload: dict[str, Any]) -> None:
        if self.progress_cb is None:
            return
        if event in _MILESTONE_EVENTS or self.delta_throttle_seconds <= 0:
            self._pending_throttled_event = None
            self._enqueue_progress(event, payload)
            return
        now = time.monotonic()
        elapsed = now - self._last_delta_emit_at
        if self._last_delta_emit_at == 0.0 or elapsed >= self.delta_throttle_seconds:
            self._last_delta_emit_at = now
            self._pending_throttled_event = None
            self._enqueue_progress(event, payload)
            return
        self._pending_throttled_event = (event, payload)
        if self._throttle_timer is None or self._throttle_timer.done():
            delay = max(0.01, self.delta_throttle_seconds - elapsed)
            try:
                self._throttle_timer = asyncio.create_task(self._flush_throttled_after(delay))
            except RuntimeError:
                self._throttle_timer = None

    async def _flush_throttled_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            pending = self._pending_throttled_event
            self._pending_throttled_event = None
            if pending is not None and not self.done.is_set():
                self._last_delta_emit_at = time.monotonic()
                self._enqueue_progress(pending[0], pending[1])
        except asyncio.CancelledError:
            return

    async def _drain_progress_queue(self) -> None:
        while self._progress_queue:
            event, payload = self._progress_queue.popleft()
            if self.progress_cb is None:
                continue
            try:
                res = self.progress_cb(event, payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    def cancel_timers(self) -> None:
        self._cancel_reconcile_timer()
        timer = self._throttle_timer
        if timer is not None and not timer.done():
            timer.cancel()
        self._throttle_timer = None
        self._pending_throttled_event = None
        self._progress_queue.clear()
        pump = self._progress_pump
        if pump is not None and not pump.done():
            pump.cancel()
        self._progress_pump = None

    async def flush_progress(self) -> None:
        self._cancel_reconcile_timer()
        timer = self._throttle_timer
        if timer is not None and not timer.done():
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await timer
        self._throttle_timer = None
        pending = self._pending_throttled_event
        self._pending_throttled_event = None
        if pending is not None:
            self._enqueue_progress(pending[0], pending[1])
        pump = self._progress_pump
        if pump is not None and not pump.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(pump), timeout=2.0)


class AppServerProcess:
    """Single multiplexed `codex app-server --stdio` subprocess."""

    def __init__(
        self,
        command: list[str],
        cwd: Path,
        env: Mapping[str, str],
        *,
        stream_limit: int = 16 * 1024 * 1024,
    ):
        self.command = list(command)
        self.cwd = cwd
        self.env = dict(env)
        self._stream_limit = stream_limit
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._collectors: dict[str, TurnCollector] = {}
        self._early_events: dict[str, collections.deque[tuple[str, dict[str, Any]]]] = {}
        self._thread_states: dict[str, tuple[str, bool]] = {}
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=200)
        self._closed = False
        self._reader_failed = False
        self.initialized = False
        self.active_turns = 0
        self.declined_requests_total = 0
        self.last_used = time.monotonic()

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def is_alive(self) -> bool:
        return (
            not self._closed
            and not self._reader_failed
            and self._process is not None
            and self._process.returncode is None
            and (self._reader_task is None or not self._reader_task.done())
        )

    @property
    def has_in_flight(self) -> bool:
        return self.active_turns > 0 or bool(self._pending)

    def mark_activity(self) -> None:
        self.last_used = time.monotonic()

    @property
    def stderr_tail(self) -> str:
        return "".join(self._stderr_lines).strip()

    async def start(self, init_timeout: float = 15.0) -> None:
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=str(self.cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env,
                limit=self._stream_limit,
                start_new_session=True,
            )
        except OSError as exc:
            raise AppServerError(f"Failed to start codex app-server: {exc}") from exc

        self._reader_task = asyncio.create_task(self._read_stdout_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())

        try:
            await self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "icodex-mcp",
                        "title": "icodex MCP Server",
                        "version": __version__,
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=init_timeout,
            )
            await self.notify("initialized", {})
            self.initialized = True
            self.last_used = time.monotonic()
        except BaseException:
            await self.close()
            raise

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None or self._closed:
            raise AppServerError("codex app-server stdin is closed")
        line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            if self._process is None or self._process.stdin is None or self._closed:
                raise AppServerError("codex app-server stdin is closed")
            try:
                self._process.stdin.write(line)
                await self._process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                detail = f": {self.stderr_tail}" if self.stderr_tail else ""
                raise AppServerError(f"Failed writing to codex app-server{detail}") from exc

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send_raw({"method": method, "params": params})

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        if not self.is_alive:
            detail = f": {self.stderr_tail}" if self.stderr_tail else ""
            raise AppServerError(f"codex app-server is not running{detail}")
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        self.last_used = time.monotonic()
        try:
            await self._send_raw({"id": req_id, "method": method, "params": params or {}})
            result = await asyncio.wait_for(fut, timeout=timeout)
            self.last_used = time.monotonic()
            return result
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise AppServerError(
                f"codex app-server request '{method}' timed out after {timeout}s",
                code="app_server_timeout",
            ) from exc
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    def has_active_collector(self, thread_id: str) -> bool:
        existing = self._collectors.get(thread_id)
        return existing is not None and not existing.done.is_set()

    def clear_early_events(self, thread_id: str) -> None:
        self._early_events.pop(thread_id, None)

    def attach_collector(self, thread_id: str, collector: TurnCollector) -> None:
        existing = self._collectors.get(thread_id)
        if existing is not None and not existing.done.is_set():
            raise AppServerError(
                f"Thread '{thread_id}' already has an active turn collector",
                code="thread_busy",
            )
        self._collectors[thread_id] = collector
        early = self._early_events.pop(thread_id, None)
        if early:
            for method, params in early:
                collector.handle_notification(method, params)

    def detach_collector(self, thread_id: str, collector: TurnCollector) -> None:
        if self._collectors.get(thread_id) is collector:
            self._collectors.pop(thread_id, None)

    async def _read_stderr_loop(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        try:
            while True:
                raw = await self._process.stderr.readline()
                if not raw:
                    break
                self._stderr_lines.append(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass

    async def _read_stdout_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                raw = await self._process.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                await self._dispatch_message(msg)
        except asyncio.CancelledError:
            self._reader_failed = True
            raise
        except Exception as exc:
            self._reader_failed = True
            self._fail_all_pending(AppServerError(f"codex app-server read error: {exc}"))
        finally:
            self._reader_failed = True
            detail = f": {self.stderr_tail}" if self.stderr_tail else ""
            err = AppServerError(f"codex app-server exited unexpectedly{detail}")
            self._fail_all_pending(err)
            if not self._closed:
                with contextlib.suppress(Exception):
                    await self.close()

    async def _dispatch_message(self, msg: dict[str, Any]) -> None:
        self.last_used = time.monotonic()
        has_id = "id" in msg
        has_method = "method" in msg

        # Response to one of our requests
        if has_id and not has_method:
            req_id = msg.get("id")
            fut = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
            if fut is None or fut.done():
                return
            if "error" in msg and isinstance(msg["error"], dict):
                err = msg["error"]
                message = err.get("message") if isinstance(err.get("message"), str) else str(err)
                rpc_code = err.get("code") if isinstance(err.get("code"), int) else None
                fut.set_exception(AppServerError(message, rpc_code=rpc_code))
                return
            result = msg.get("result")
            fut.set_result(result if isinstance(result, dict) else {"value": result})
            return

        # ServerRequest (approval, user input, elicitation, dynamic tool call): FAIL CLOSED!
        if has_id and has_method:
            req_id = msg["id"]
            method = str(msg.get("method", ""))
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            self.declined_requests_total += 1
            thread_id = params.get("threadId") or params.get("conversationId")
            if isinstance(thread_id, str) and thread_id in self._collectors:
                self._collectors[thread_id].declined_requests.append(
                    {"id": req_id, "method": method}
                )
            response = build_fail_closed_response(req_id, method)
            try:
                await self._send_raw(response)
            except AppServerError:
                pass
            return

        # ServerNotification
        if not has_id and has_method:
            method = str(msg.get("method", ""))
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            thread_id = params.get("threadId")
            if isinstance(thread_id, str) and thread_id:
                collector = self._collectors.get(thread_id)
                if collector is not None:
                    collector.handle_notification(method, params)
                else:
                    buf = self._early_events.setdefault(
                        thread_id, collections.deque(maxlen=256)
                    )
                    buf.append((method, params))
                    # Bound total keys to prevent memory growth from unrelated threads
                    while len(self._early_events) > 64:
                        oldest_key = next(iter(self._early_events))
                        self._early_events.pop(oldest_key, None)

    def _fail_all_pending(self, exc: AppServerError) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)
        for collector in list(self._collectors.values()):
            collector.cancel_timers()
            if not collector.done.is_set():
                collector.errors.append({"message": exc.message})
                collector.terminal_turn = {
                    "id": collector.active_turn_id or collector.root_turn_id or collector.turn_id or "",
                    "status": "failed",
                    "error": {"message": exc.message},
                }
                collector.phase = "failed"
                collector.active_item = None
                collector.done.set()

    def record_thread_state(
        self, thread_id: str, config_fingerprint: str, *, ephemeral: bool
    ) -> None:
        self._thread_states[thread_id] = (config_fingerprint, ephemeral)

    def get_thread_state(self, thread_id: str) -> tuple[str, bool] | None:
        return self._thread_states.get(thread_id)

    def forget_thread_state(self, thread_id: str) -> None:
        self._thread_states.pop(thread_id, None)

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._thread_states.clear()
            proc = self._process
            if proc is not None:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    with contextlib.suppress(Exception):
                        proc.stdin.close()
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        with contextlib.suppress(ProcessLookupError, OSError):
                            os.killpg(proc.pid, signal.SIGTERM)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            with contextlib.suppress(ProcessLookupError, OSError):
                                os.killpg(proc.pid, signal.SIGKILL)
                            with contextlib.suppress(asyncio.TimeoutError):
                                await asyncio.wait_for(proc.wait(), timeout=1.0)
            current = asyncio.current_task()
            for task in (self._reader_task, self._stderr_task):
                if task is not None and not task.done() and task is not current:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task


class AppServerPool:
    """Pool of warm multiplexed AppServerProcess instances keyed by (codex_home, env)."""

    def __init__(
        self,
        codex_bin: Path,
        *,
        idle_ttl: float = 600.0,
        command_factory: Callable[[Path, Path], list[str]] | None = None,
    ):
        self.codex_bin = codex_bin
        self.idle_ttl = idle_ttl
        self._command_factory = command_factory
        self._processes: dict[str, AppServerProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._reaper_task: asyncio.Task[None] | None = None

    def _pool_key(self, codex_home: Path, extra_env: Mapping[str, str] | None) -> str:
        env_items = sorted((extra_env or {}).items())
        h = hashlib.sha256(
            json.dumps([str(codex_home), env_items], separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        return f"{codex_home.name}:{h}"

    def _build_command(self, codex_home: Path) -> list[str]:
        if self._command_factory is not None:
            return self._command_factory(self.codex_bin, codex_home)
        return [
            str(self.codex_bin),
            "--dangerously-bypass-hook-trust",
            "app-server",
            "--stdio",
        ]

    def start_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(min(30.0, max(1.0, self.idle_ttl / 4.0)))
            await self.evict_idle()

    async def evict_idle(self) -> int:
        evicted = 0
        for key in list(self._processes.keys()):
            lock = self._locks.setdefault(key, asyncio.Lock())
            async with lock:
                proc = self._processes.get(key)
                if proc is None:
                    continue
                now = time.monotonic()
                if not proc.is_alive or (
                    not proc.has_in_flight and (now - proc.last_used) > self.idle_ttl
                ):
                    self._processes.pop(key, None)
                    await proc.close()
                    evicted += 1
        return evicted

    async def acquire(
        self,
        codex_home: Path,
        cwd: Path,
        base_env: Mapping[str, str],
        extra_env: Mapping[str, str] | None = None,
    ) -> AppServerProcess:
        key = self._pool_key(codex_home, extra_env)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            existing = self._processes.get(key)
            if existing is not None and existing.is_alive:
                existing.last_used = time.monotonic()
                return existing
            if existing is not None:
                await existing.close()
                self._processes.pop(key, None)

            proc_env = dict(base_env)
            proc_env["CODEX_HOME"] = str(codex_home)
            # Suppress caveman hooks/injection inside MCP child processes
            proc_env.pop("ICODEX_CAVEMAN_MODE", None)
            if extra_env:
                proc_env.update(extra_env)

            cmd = self._build_command(codex_home)
            proc = AppServerProcess(cmd, cwd=cwd, env=proc_env)
            await proc.start()
            self._processes[key] = proc
            return proc

    def has_active_thread(self, thread_id: str) -> bool:
        """Return True if any pooled AppServerProcess currently has an active turn on thread_id."""
        return any(
            proc.is_alive and proc.has_active_collector(thread_id)
            for proc in list(self._processes.values())
        )

    def stats(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        now = time.monotonic()
        for key, proc in list(self._processes.items()):
            out.append(
                {
                    "key": key,
                    "pid": proc.pid,
                    "alive": proc.is_alive,
                    "active_turns": proc.active_turns,
                    "declined_requests": proc.declined_requests_total,
                    "idle_seconds": round(max(0.0, now - proc.last_used), 2),
                }
            )
        return out

    async def close_all(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reaper_task
        procs = list(self._processes.values())
        self._processes.clear()
        await asyncio.gather(*(p.close() for p in procs), return_exceptions=True)
