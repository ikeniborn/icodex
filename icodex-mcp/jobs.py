"""Hybrid sync-with-timeout and background async job manager for icodex MCP."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

ProgressSender = Callable[[float, float | None, str], Awaitable[None]]
LogSender = Callable[[str, str, dict[str, Any] | None], Awaitable[None]]
CancelHook = Callable[[], Awaitable[None]]
SteerHook = Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]]


@dataclass
class Job:
    job_id: str
    kind: str
    status: str = "running"  # running | completed | failed | cancelled | interrupted
    phase: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    thread_status: str | None = None
    partial_text: str = ""
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    started_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    cancel_hook: CancelHook | None = None
    steer_hook: SteerHook | None = None
    worker_alive_fn: Callable[[], bool] | None = None
    _progress_listeners: list[ProgressSender] = field(default_factory=list)
    _log_listeners: list[LogSender] = field(default_factory=list)
    progress_count: int = 0
    last_activity_mono: float = field(default_factory=time.monotonic)
    last_activity_at: float = field(default_factory=time.time)
    last_progress_message: str | None = None
    active_item: dict[str, Any] | None = None
    activity_summary: dict[str, Any] = field(default_factory=dict)
    recent_activity: collections.deque[dict[str, Any]] = field(
        default_factory=lambda: collections.deque(maxlen=10)
    )
    effective_timeout_seconds: float | None = None
    timeout_clamped: bool = False
    _last_log_emit_at: float = 0.0
    _last_logged_phase: str | None = None
    _log_throttle_seconds: float = 2.0

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round(max(0.0, end - self.started_at), 3)

    @property
    def seconds_since_last_activity(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round(max(0.0, end - self.last_activity_mono), 3)

    @property
    def worker_alive(self) -> bool:
        if self.status != "running" or self.done_event.is_set():
            return False
        if self.worker_alive_fn is not None:
            try:
                return bool(self.worker_alive_fn())
            except Exception:
                return False
        return self.task is not None and not self.task.done()

    def add_progress_listener(self, sender: ProgressSender | None) -> None:
        if sender is not None and sender not in self._progress_listeners:
            self._progress_listeners.append(sender)

    def remove_progress_listener(self, sender: ProgressSender | None) -> None:
        if sender is not None and sender in self._progress_listeners:
            self._progress_listeners.remove(sender)

    def add_log_listener(self, sender: LogSender | None) -> None:
        if sender is not None and sender not in self._log_listeners:
            self._log_listeners.append(sender)

    def remove_log_listener(self, sender: LogSender | None) -> None:
        if sender is not None and sender in self._log_listeners:
            self._log_listeners.remove(sender)

    def touch_activity(self, *, event: str | None = None, detail: str = "") -> None:
        self.last_activity_mono = time.monotonic()
        self.last_activity_at = time.time()
        if event:
            entry: dict[str, Any] = {"ts": round(self.last_activity_at, 3), "event": event}
            if detail:
                entry["detail"] = detail[:160]
            self.recent_activity.append(entry)

    def apply_collector_snapshot(self, snap: dict[str, Any]) -> str | None:
        if self.done_event.is_set() or self.status != "running":
            return None
        prev_phase = self.phase
        new_phase = snap.get("phase")
        if isinstance(new_phase, str) and new_phase:
            self.phase = new_phase
        if "thread_status" in snap:
            self.thread_status = snap["thread_status"]
        if "active_item" in snap:
            self.active_item = snap["active_item"]
        if isinstance(snap.get("activity_summary"), dict):
            self.activity_summary = dict(snap["activity_summary"])
        recent = snap.get("recent_activity")
        if isinstance(recent, list):
            self.recent_activity.clear()
            for item in recent[-10:]:
                if isinstance(item, dict):
                    self.recent_activity.append(item)
        self.last_activity_mono = time.monotonic()
        self.last_activity_at = time.time()
        return self.phase if self.phase != prev_phase else None

    def set_phase(self, new_phase: str, *, message: str | None = None) -> bool:
        if self.done_event.is_set() or self.status != "running":
            return False
        changed = new_phase != self.phase
        self.phase = new_phase
        self.touch_activity(event="phase", detail=f"{new_phase}: {message}" if message else new_phase)
        if message:
            self.last_progress_message = message
        return changed

    async def emit_phase_log(self, phase: str, message: str | None = None, *, force: bool = False) -> None:
        if not self._log_listeners:
            return
        now = time.monotonic()
        if not force and phase == self._last_logged_phase:
            return
        if not force and self._last_log_emit_at > 0.0 and (now - self._last_log_emit_at) < self._log_throttle_seconds:
            return
        self._last_logged_phase = phase
        self._last_log_emit_at = now
        text = message or f"job {self.job_id} ({self.kind}) phase={phase}"
        data: dict[str, Any] = {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "phase": phase,
            "elapsed_seconds": self.elapsed_seconds,
            "message": text,
        }
        if self.thread_id:
            data["thread_id"] = self.thread_id
        for sender in list(self._log_listeners):
            with contextlib.suppress(Exception):
                await sender("info", text, data)

    async def emit_progress(
        self,
        message: str,
        *,
        is_heartbeat: bool = False,
        target_sender: ProgressSender | None = None,
    ) -> None:
        self.progress_count += 1
        if not is_heartbeat:
            self.last_activity_mono = time.monotonic()
            self.last_activity_at = time.time()
            self.last_progress_message = message
        senders = [target_sender] if target_sender is not None else list(self._progress_listeners)
        for sender in senders:
            with contextlib.suppress(Exception):
                await sender(float(self.progress_count), None, message)

    def _activity_fields(
        self,
        *,
        effective_timeout_seconds: float | None = None,
        timeout_clamped: bool | None = None,
    ) -> dict[str, Any]:
        eff_timeout = (
            effective_timeout_seconds
            if effective_timeout_seconds is not None
            else self.effective_timeout_seconds
        )
        clamped = self.timeout_clamped if timeout_clamped is None else bool(timeout_clamped)
        return {
            "phase": self.phase,
            "thread_status": self.thread_status,
            "progress_count": self.progress_count,
            "last_activity_at": round(self.last_activity_at, 3),
            "seconds_since_last_activity": self.seconds_since_last_activity,
            "last_progress_message": self.last_progress_message,
            "active_item": dict(self.active_item) if self.active_item is not None else None,
            "activity_summary": dict(self.activity_summary),
            "recent_activity": list(self.recent_activity),
            "worker_alive": self.worker_alive,
            "effective_timeout_seconds": eff_timeout,
            "timeout_clamped": clamped,
        }

    def to_snapshot(self, *, include_result: bool = True) -> dict[str, Any]:
        snap: dict[str, Any] = {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "elapsed_seconds": self.elapsed_seconds,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "partial_text": self.partial_text,
            "metadata": dict(self.metadata),
        }
        snap.update(self._activity_fields())
        if include_result and self.result is not None:
            snap["result"] = self.result
        if self.error is not None:
            snap["error"] = self.error
        return snap


class JobManager:
    """Manages bounded concurrent jobs with sync-to-async auto-promotion."""

    def __init__(
        self,
        *,
        max_jobs: int = 32,
        max_concurrent_runs: int = 4,
        heartbeat_interval: float = 10.0,
    ):
        self.max_jobs = max(1, max_jobs)
        self.max_concurrent_runs = max(1, max_concurrent_runs)
        self.heartbeat_interval = max(0.0, float(heartbeat_interval))
        self._semaphore = asyncio.Semaphore(self.max_concurrent_runs)
        self._jobs: dict[str, Job] = {}

    def _evict_finished_if_needed(self) -> None:
        if len(self._jobs) < self.max_jobs:
            return
        finished = [
            j for j in self._jobs.values() if j.status != "running"
        ]
        finished.sort(key=lambda j: j.created_at)
        while len(self._jobs) >= self.max_jobs and finished:
            victim = finished.pop(0)
            self._jobs.pop(victim.job_id, None)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict[str, Any]]:
        jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return [j.to_snapshot(include_result=False) for j in jobs]

    def active_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status == "running")

    async def _await_with_heartbeat(
        self,
        job: Job,
        timeout_seconds: float,
        *,
        progress_sender: ProgressSender | None,
    ) -> bool:
        heartbeat_task: asyncio.Task[None] | None = None
        if progress_sender is not None and self.heartbeat_interval > 0:
            async def _heartbeat_loop() -> None:
                while not job.done_event.is_set():
                    await asyncio.sleep(self.heartbeat_interval)
                    if job.done_event.is_set():
                        return
                    msg = (
                        f"heartbeat: status={job.status} phase={job.phase} "
                        f"elapsed={job.elapsed_seconds:.1f}s "
                        f"idle={job.seconds_since_last_activity:.1f}s "
                        f"worker_alive={job.worker_alive}"
                    )
                    await job.emit_progress(
                        msg,
                        is_heartbeat=True,
                        target_sender=progress_sender,
                    )

            heartbeat_task = asyncio.create_task(_heartbeat_loop())

        try:
            await asyncio.wait_for(
                asyncio.shield(job.done_event.wait()),
                timeout=max(0.05, float(timeout_seconds)),
            )
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await heartbeat_task

    async def start_and_await(
        self,
        *,
        kind: str,
        metadata: dict[str, Any],
        runner: Callable[[Job], Awaitable[dict[str, Any]]],
        timeout_seconds: float = 120.0,
        timeout_clamped: bool = False,
        async_mode: bool = False,
        progress_sender: ProgressSender | None = None,
        log_sender: LogSender | None = None,
        on_register_cancel: Callable[[CancelHook], None] | None = None,
    ) -> dict[str, Any]:
        self._evict_finished_if_needed()
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        eff_timeout = round(max(0.05, float(timeout_seconds)), 3)
        job = Job(
            job_id=job_id,
            kind=kind,
            phase="queued",
            metadata=dict(metadata),
            effective_timeout_seconds=eff_timeout,
            timeout_clamped=bool(timeout_clamped),
        )
        job.touch_activity(event="queued", detail=f"kind={kind}")
        self._jobs[job_id] = job
        job.add_progress_listener(progress_sender)
        job.add_log_listener(log_sender)

        async def _execute() -> None:
            try:
                async with self._semaphore:
                    job.set_phase("starting", message=f"acquired execution slot for {kind}")
                    await job.emit_phase_log("starting", f"starting {kind} ({job_id})", force=True)
                    result = await runner(job)
                if job.status == "running":
                    final_status = str(result.get("status") or "completed")
                    if final_status not in ("completed", "failed", "cancelled", "interrupted"):
                        final_status = "completed"
                    job.status = final_status
                job.result = result
                if "thread_id" in result and result["thread_id"]:
                    job.thread_id = str(result["thread_id"])
                if "turn_id" in result and result["turn_id"]:
                    job.turn_id = str(result["turn_id"])
            except asyncio.CancelledError:
                if job.status == "running":
                    job.status = "cancelled"
                if job.error is None:
                    job.error = {"code": "cancelled", "message": "Job was cancelled"}
            except Exception as exc:
                if job.status == "running":
                    job.status = "failed"
                code = getattr(exc, "code", type(exc).__name__)
                message = getattr(exc, "message", str(exc))
                job.error = {"code": str(code), "message": str(message)}
            finally:
                job.phase = job.status
                job.active_item = None
                job.finished_at = time.monotonic()
                await job.emit_phase_log(job.status, f"finished {kind} ({job_id}): {job.status}", force=True)
                job.started_event.set()
                job.done_event.set()

        job.task = asyncio.create_task(_execute())

        if on_register_cancel is not None:
            async def _cancel_for_mcp() -> None:
                await self.cancel_job(job_id)

            on_register_cancel(_cancel_for_mcp)

        try:
            if async_mode:
                # Wait briefly for thread_id/startup or immediate validation errors
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        asyncio.shield(job.started_event.wait()),
                        timeout=min(2.0, max(0.2, eff_timeout)),
                    )
                if job.done_event.is_set():
                    return self._format_terminal(
                        job,
                        effective_timeout_seconds=eff_timeout,
                        timeout_clamped=timeout_clamped,
                    )
                return self._format_promoted(
                    job,
                    reason="async_requested",
                    effective_timeout_seconds=eff_timeout,
                    timeout_clamped=timeout_clamped,
                )

            finished = await self._await_with_heartbeat(
                job,
                eff_timeout,
                progress_sender=progress_sender,
            )
            if finished:
                return self._format_terminal(
                    job,
                    effective_timeout_seconds=eff_timeout,
                    timeout_clamped=timeout_clamped,
                )
            # Hybrid auto-promotion: DO NOT kill the running task!
            return self._format_promoted(
                job,
                reason="timeout_promoted",
                effective_timeout_seconds=eff_timeout,
                timeout_clamped=timeout_clamped,
            )
        finally:
            job.remove_progress_listener(progress_sender)
            job.remove_log_listener(log_sender)

    async def wait_job(
        self,
        job_id: str,
        *,
        timeout_seconds: float = 60.0,
        timeout_clamped: bool = False,
        progress_sender: ProgressSender | None = None,
        log_sender: LogSender | None = None,
    ) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        eff_timeout = round(max(0.05, float(timeout_seconds)), 3)
        if job.done_event.is_set():
            return self._format_terminal(
                job,
                effective_timeout_seconds=eff_timeout,
                timeout_clamped=timeout_clamped,
            )
        job.add_progress_listener(progress_sender)
        job.add_log_listener(log_sender)
        try:
            finished = await self._await_with_heartbeat(
                job,
                eff_timeout,
                progress_sender=progress_sender,
            )
            if finished:
                return self._format_terminal(
                    job,
                    effective_timeout_seconds=eff_timeout,
                    timeout_clamped=timeout_clamped,
                )
            return self._format_promoted(
                job,
                reason="wait_timeout",
                effective_timeout_seconds=eff_timeout,
                timeout_clamped=timeout_clamped,
            )
        finally:
            job.remove_progress_listener(progress_sender)
            job.remove_log_listener(log_sender)

    async def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.done_event.is_set():
            snap = self._format_terminal(job)
            snap["already_finished"] = True
            return snap

        job.status = "cancelled"
        job.phase = "cancelled"
        had_hook = job.cancel_hook is not None
        if job.cancel_hook is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(job.cancel_hook(), timeout=5.0)
        if job.task is not None and not job.task.done():
            if had_hook:
                # Give turn/interrupt or SIGTERM a short grace window to finish cleanly before hard cancel
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(job.done_event.wait()), timeout=2.0)
            if not job.task.done():
                job.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job.task
        return self._format_terminal(job)

    async def shutdown_all(self) -> None:
        running_ids = [jid for jid, j in list(self._jobs.items()) if j.status == "running"]
        await asyncio.gather(*(self.cancel_job(jid) for jid in running_ids), return_exceptions=True)

    @staticmethod
    def _format_promoted(
        job: Job,
        *,
        reason: str,
        effective_timeout_seconds: float | None = None,
        timeout_clamped: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "running",
            "promoted": True,
            "promotion_reason": reason,
            "job_id": job.job_id,
            "kind": job.kind,
            "thread_id": job.thread_id,
            "turn_id": job.turn_id,
            "elapsed_seconds": job.elapsed_seconds,
            "partial_text": job.partial_text,
            "metadata": dict(job.metadata),
            "hint": (
                "Task continues running in the background. Use icodex_job_status, "
                "icodex_job_wait, icodex_job_steer, or icodex_job_cancel with this job_id."
            ),
        }
        payload.update(
            job._activity_fields(
                effective_timeout_seconds=effective_timeout_seconds,
                timeout_clamped=timeout_clamped,
            )
        )
        return payload

    @staticmethod
    def _format_terminal(
        job: Job,
        *,
        effective_timeout_seconds: float | None = None,
        timeout_clamped: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": job.status,
            "job_id": job.job_id,
            "kind": job.kind,
            "thread_id": job.thread_id,
            "turn_id": job.turn_id,
            "elapsed_seconds": job.elapsed_seconds,
        }
        if job.result is not None:
            for k, v in job.result.items():
                if k not in payload or payload[k] is None:
                    payload[k] = v
            payload["status"] = job.status
        if job.error is not None:
            payload["error"] = job.error
        eff = (
            effective_timeout_seconds
            if effective_timeout_seconds is not None
            else job.effective_timeout_seconds
        )
        clamped = job.timeout_clamped if timeout_clamped is None else bool(timeout_clamped)
        if eff is not None:
            payload["effective_timeout_seconds"] = eff
            payload["timeout_clamped"] = clamped
        return payload
