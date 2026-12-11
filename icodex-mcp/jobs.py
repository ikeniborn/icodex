"""Hybrid sync-with-timeout and background async job manager for icodex MCP."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

ProgressSender = Callable[[float, float | None, str], Awaitable[None]]
CancelHook = Callable[[], Awaitable[None]]
SteerHook = Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]]


@dataclass
class Job:
    job_id: str
    kind: str
    status: str = "running"  # running | completed | failed | cancelled | interrupted
    created_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    partial_text: str = ""
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    started_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    cancel_hook: CancelHook | None = None
    steer_hook: SteerHook | None = None
    _progress_listeners: list[ProgressSender] = field(default_factory=list)
    progress_count: int = 0

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round(max(0.0, end - self.started_at), 3)

    def add_progress_listener(self, sender: ProgressSender | None) -> None:
        if sender is not None and sender not in self._progress_listeners:
            self._progress_listeners.append(sender)

    def remove_progress_listener(self, sender: ProgressSender | None) -> None:
        if sender is not None and sender in self._progress_listeners:
            self._progress_listeners.remove(sender)

    async def emit_progress(self, message: str) -> None:
        self.progress_count += 1
        for sender in list(self._progress_listeners):
            with contextlib.suppress(Exception):
                await sender(float(self.progress_count), None, message)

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
        if include_result and self.result is not None:
            snap["result"] = self.result
        if self.error is not None:
            snap["error"] = self.error
        return snap


class JobManager:
    """Manages bounded concurrent jobs with sync-to-async auto-promotion."""

    def __init__(self, *, max_jobs: int = 32, max_concurrent_runs: int = 4):
        self.max_jobs = max(1, max_jobs)
        self.max_concurrent_runs = max(1, max_concurrent_runs)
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

    async def start_and_await(
        self,
        *,
        kind: str,
        metadata: dict[str, Any],
        runner: Callable[[Job], Awaitable[dict[str, Any]]],
        timeout_seconds: float = 120.0,
        async_mode: bool = False,
        progress_sender: ProgressSender | None = None,
        on_register_cancel: Callable[[CancelHook], None] | None = None,
    ) -> dict[str, Any]:
        self._evict_finished_if_needed()
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        job = Job(job_id=job_id, kind=kind, metadata=dict(metadata))
        self._jobs[job_id] = job
        job.add_progress_listener(progress_sender)

        async def _execute() -> None:
            try:
                async with self._semaphore:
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
                job.finished_at = time.monotonic()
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
                        timeout=min(2.0, max(0.2, timeout_seconds)),
                    )
                if job.done_event.is_set():
                    return self._format_terminal(job)
                return self._format_promoted(job, reason="async_requested")

            try:
                await asyncio.wait_for(
                    asyncio.shield(job.done_event.wait()),
                    timeout=max(0.05, float(timeout_seconds)),
                )
                return self._format_terminal(job)
            except asyncio.TimeoutError:
                # Hybrid auto-promotion: DO NOT kill the running task!
                return self._format_promoted(job, reason="timeout_promoted")
        finally:
            job.remove_progress_listener(progress_sender)

    async def wait_job(
        self,
        job_id: str,
        *,
        timeout_seconds: float = 60.0,
        progress_sender: ProgressSender | None = None,
    ) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.done_event.is_set():
            return self._format_terminal(job)
        job.add_progress_listener(progress_sender)
        try:
            try:
                await asyncio.wait_for(
                    asyncio.shield(job.done_event.wait()),
                    timeout=max(0.05, float(timeout_seconds)),
                )
                return self._format_terminal(job)
            except asyncio.TimeoutError:
                return self._format_promoted(job, reason="wait_timeout")
        finally:
            job.remove_progress_listener(progress_sender)

    async def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.done_event.is_set():
            snap = self._format_terminal(job)
            snap["already_finished"] = True
            return snap

        job.status = "cancelled"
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
    def _format_promoted(job: Job, *, reason: str) -> dict[str, Any]:
        return {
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

    @staticmethod
    def _format_terminal(job: Job) -> dict[str, Any]:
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
        return payload
