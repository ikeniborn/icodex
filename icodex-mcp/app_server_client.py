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
    """Collects streaming notifications and terminal outcome for a single turn."""

    thread_id: str
    turn_id: str | None = None
    progress_cb: ProgressCallback | None = None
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
    _explicit_commentary_messages: list[str] = field(default_factory=list)
    _final_answer_messages: list[str] = field(default_factory=list)
    _agent_messages: list[tuple[str, str | None]] = field(default_factory=list)
    _non_commentary_messages: list[str] = field(default_factory=list)
    _after_last_non_agent_messages: list[str] = field(default_factory=list)
    _had_non_agent_after_agent: bool = False
    _item_phases: dict[str, str] = field(default_factory=dict)
    _recorded_item_ids: set[str] = field(default_factory=set)
    _progress_queue: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _progress_pump: asyncio.Task[None] | None = None

    @property
    def partial_text(self) -> str:
        if self.delta_chunks:
            return "".join(self.delta_chunks)
        if self.completed_agent_messages:
            return "\n\n".join(self.completed_agent_messages)
        return ""

    @property
    def all_text(self) -> str:
        if self.completed_agent_messages:
            return "\n\n".join(self.completed_agent_messages)
        return "".join(self.delta_chunks)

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
        if self._explicit_commentary_messages:
            return "\n\n".join(self._explicit_commentary_messages)
        return ""

    def _record_completed_item(self, item: dict[str, Any]) -> None:
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            if item_id in self._recorded_item_ids:
                return
            self._recorded_item_ids.add(item_id)
        self.items.append(item)
        itype = item.get("type")
        if itype in ("agentMessage", "agent_message"):
            text = item.get("text")
            phase = item.get("phase")
            if phase is None and isinstance(item_id, str):
                phase = self._item_phases.get(item_id)
            if isinstance(text, str) and text:
                norm_phase = phase if isinstance(phase, str) else None
                self.completed_agent_messages.append(text)
                self._agent_messages.append((text, norm_phase))
                if norm_phase == "commentary":
                    self._explicit_commentary_messages.append(text)
                else:
                    self._non_commentary_messages.append(text)
                    self._after_last_non_agent_messages.append(text)
                    if norm_phase == "final_answer":
                        self._final_answer_messages.append(text)
            return
        if itype not in ("userMessage", "user_message", "reasoning", "error"):
            if self._non_commentary_messages:
                self._had_non_agent_after_agent = True
                self._after_last_non_agent_messages.clear()

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if self.turn_id is not None:
            notif_turn = params.get("turnId")
            if notif_turn is None and isinstance(params.get("turn"), dict):
                notif_turn = params["turn"].get("id")
            if isinstance(notif_turn, str) and notif_turn and notif_turn != self.turn_id:
                return

        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str) and delta:
                self.delta_chunks.append(delta)
                item_id = params.get("itemId")
                if not (isinstance(item_id, str) and self._item_phases.get(item_id) == "commentary"):
                    self.final_delta_chunks.append(delta)
                self.progress_steps += 1
                self._emit_progress("delta", {"delta": delta, "partial_length": len(self.partial_text)})
            return

        if method == "item/started":
            item = params.get("item")
            if isinstance(item, dict):
                item_id = item.get("id")
                phase = item.get("phase")
                if isinstance(item_id, str) and item_id and isinstance(phase, str) and phase:
                    self._item_phases[item_id] = phase
                self.progress_steps += 1
                self._emit_progress("item_started", {"item_type": item.get("type", "unknown")})
            return

        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict):
                self._record_completed_item(item)
                self.progress_steps += 1
                self._emit_progress("item_completed", {"item_type": item.get("type", "unknown")})
            return

        if method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            if isinstance(usage, dict):
                self.token_usage = usage
            return

        if method == "error":
            self.errors.append(params)
            self._emit_progress("error", {"error": params.get("error")})
            return

        if method == "turn/completed":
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
                self.terminal_turn = {"id": self.turn_id or "", "status": "completed"}
            self.done.set()
            self._emit_progress("turn_completed", {"status": self.terminal_turn.get("status", "completed")})

    def _emit_progress(self, event: str, payload: dict[str, Any]) -> None:
        if self.progress_cb is None:
            return
        self._progress_queue.append((event, payload))
        if self._progress_pump is None or self._progress_pump.done():
            try:
                self._progress_pump = asyncio.create_task(self._drain_progress_queue())
            except RuntimeError:
                # No running event loop
                self._progress_queue.clear()

    async def _drain_progress_queue(self) -> None:
        while self._progress_queue:
            event, payload = self._progress_queue.pop(0)
            if self.progress_cb is None:
                continue
            try:
                res = self.progress_cb(event, payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    async def flush_progress(self) -> None:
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
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._collectors: dict[str, TurnCollector] = {}
        self._early_events: dict[str, collections.deque[tuple[str, dict[str, Any]]]] = {}
        self._thread_states: dict[str, tuple[str, bool]] = {}
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=200)
        self._closed = False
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
            and self._process is not None
            and self._process.returncode is None
        )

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
        return thread_id in self._collectors

    def clear_early_events(self, thread_id: str) -> None:
        self._early_events.pop(thread_id, None)

    def attach_collector(self, thread_id: str, collector: TurnCollector) -> None:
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
        except Exception as exc:
            self._fail_all_pending(AppServerError(f"codex app-server read error: {exc}"))
        finally:
            detail = f": {self.stderr_tail}" if self.stderr_tail else ""
            err = AppServerError(f"codex app-server exited unexpectedly{detail}")
            self._fail_all_pending(err)

    async def _dispatch_message(self, msg: dict[str, Any]) -> None:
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
            if not collector.done.is_set():
                collector.errors.append({"message": exc.message})
                collector.terminal_turn = {
                    "id": collector.turn_id or "",
                    "status": "failed",
                    "error": {"message": exc.message},
                }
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
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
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
        now = time.monotonic()
        evicted = 0
        for key, proc in list(self._processes.items()):
            if not proc.is_alive or (
                proc.active_turns == 0 and (now - proc.last_used) > self.idle_ttl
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
