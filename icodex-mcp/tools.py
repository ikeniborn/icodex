"""MCP tool schemas (strictly flat root schemas) and execution handlers for icodex."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from version import __version__
from app_server_client import AppServerError, AppServerPool, AppServerProcess, TurnCollector
from homes import (
    IWIKI_SERVER_NAMES,
    SEARCH_MODES,
    WEB_SEARCH_MODES,
    SearchPolicy,
    build_iwiki_approval_config,
    format_mcp_approval_cli_overrides,
    iwiki_config_summary,
    list_router_presets,
    prepare_minimal_home,
    prepare_project_home,
    resolve_iwiki_child_env,
    resolve_router_preset,
    resolve_search_policy,
    search_config_summary,
)
from jobs import CancelHook, Job, JobManager, LogSender, ProgressSender
from security import (
    CONTEXT_PROFILES,
    SANDBOX_MODES,
    PolicyError,
    SecurityConfig,
    build_sandbox_policy,
    redact_secrets,
)
import toml_lite

_TOPIC_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_RESERVED_EXEC_ENV_KEYS = frozenset({"ICODEX_MCP_DEPTH", "ICODEX_MCP_MAX_DEPTH", "CODEX_HOME"})


def _parse_positive_timeout(raw: Any, default: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise PolicyError("invalid_arguments", "'timeout_seconds' must be a positive number")
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise PolicyError("invalid_arguments", "'timeout_seconds' must be a positive finite number")
    return val


def _resolve_wait_timeout(ctx: RuntimeContext, raw: Any, default: float) -> tuple[float, bool]:
    requested = _parse_positive_timeout(raw, default)
    ceiling = ctx.max_wait_timeout
    if ceiling > 0 and requested > ceiling:
        return round(ceiling, 3), True
    return round(requested, 3), False


def _validate_search_override_args(
    requested_search_mode: str | None,
    requested_web_search: str | None,
) -> None:
    if requested_search_mode is not None and requested_search_mode not in SEARCH_MODES:
        raise PolicyError(
            "invalid_search_mode",
            f"Invalid search_mode '{requested_search_mode}'; allowed: {', '.join(SEARCH_MODES)}",
        )
    if requested_web_search is not None and requested_web_search not in WEB_SEARCH_MODES:
        raise PolicyError(
            "invalid_arguments",
            f"Invalid web_search '{requested_web_search}'; allowed: {', '.join(WEB_SEARCH_MODES)}",
        )
    if requested_search_mode is not None and requested_web_search is not None:
        if requested_search_mode in ("framework", "disabled") and requested_web_search != "disabled":
            raise PolicyError(
                "search_mode_conflict",
                f"search_mode='{requested_search_mode}' conflicts with web_search='{requested_web_search}'",
            )
        if requested_search_mode == "native" and requested_web_search == "disabled":
            raise PolicyError(
                "search_mode_conflict",
                "search_mode='native' conflicts with web_search='disabled'",
            )


def _validate_worktree_branch_arg(branch: str | None) -> None:
    if branch is None:
        return
    if not _BRANCH_RE.match(branch) or ".." in branch or branch.startswith("-"):
        raise PolicyError("invalid_worktree_branch", f"Invalid git branch name: '{branch}'")


def _is_ephemeral_include_turns_error(exc: AppServerError) -> bool:
    msg = (exc.message or "").lower()
    if exc.rpc_code == -32600 and ("ephemeral" in msg or "includeturns" in msg or "include_turns" in msg):
        return True
    if "ephemeral" in msg and ("includeturns" in msg or "include_turns" in msg or "turns" in msg):
        return True
    return exc.rpc_code == -32600 and "not support" in msg


def _redact_collector_snapshot(ctx: RuntimeContext, snap: dict[str, Any]) -> dict[str, Any]:
    out = dict(snap)
    active_item = out.get("active_item")
    if isinstance(active_item, dict):
        redacted_item = dict(active_item)
        if isinstance(redacted_item.get("summary"), str):
            redacted_item["summary"] = ctx.redact(redacted_item["summary"])
        out["active_item"] = redacted_item
    recent = out.get("recent_activity")
    if isinstance(recent, list):
        redacted_recent: list[dict[str, Any]] = []
        for entry in recent:
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            if isinstance(item.get("detail"), str):
                item["detail"] = ctx.redact(item["detail"])
            redacted_recent.append(item)
        out["recent_activity"] = redacted_recent
    return out


def _make_reconcile_fn(proc: AppServerProcess):
    async def _reconcile_thread(thread_id: str) -> dict[str, Any] | None:
        if not proc.is_alive:
            return None
        try:
            resp = await proc.request(
                "thread/read",
                {"threadId": thread_id, "includeTurns": True},
                timeout=10.0,
            )
            thread_obj = resp.get("thread")
            return thread_obj if isinstance(thread_obj, dict) else resp
        except AppServerError as exc:
            if _is_ephemeral_include_turns_error(exc):
                try:
                    resp = await proc.request(
                        "thread/read",
                        {"threadId": thread_id, "includeTurns": False},
                        timeout=10.0,
                    )
                    thread_obj = resp.get("thread")
                    return thread_obj if isinstance(thread_obj, dict) else resp
                except AppServerError:
                    return None
            return None

    return _reconcile_thread


def _parse_optional_int(
    raw: Any,
    name: str,
    *,
    min_val: int = 1,
    max_val: int | None = None,
) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise PolicyError("invalid_arguments", f"'{name}' must be an integer")
    if raw < min_val:
        raise PolicyError("invalid_arguments", f"'{name}' must be >= {min_val}")
    if max_val is not None and raw > max_val:
        raise PolicyError("invalid_arguments", f"'{name}' must be <= {max_val}")
    return raw


@dataclass
class RuntimeContext:
    icodex_root: Path
    shared_dir: Path
    homes_dir: Path
    codex_bin: Path
    startup_cwd: Path
    security: SecurityConfig
    pool: AppServerPool
    jobs: JobManager
    base_env: Mapping[str, str]
    default_timeout: float = 120.0
    max_wait_timeout: float = 150.0
    transport: str = "stdio"
    runner_script: Path | None = None

    @property
    def profile_runner(self) -> Path:
        if self.runner_script is not None:
            return self.runner_script
        return self.icodex_root / "lib" / "profile" / "runner.py"

    def extra_secrets(self) -> tuple[str, ...]:
        secrets: list[str] = []
        if self.security.auth_token:
            secrets.append(self.security.auth_token)
        for key, val in self.base_env.items():
            if any(tok in key for tok in ("TOKEN", "KEY", "PASSWORD", "SECRET")) and val:
                secrets.append(val)
        search_key_name = self.base_env.get("ICODEX_SEARCH_API_ENV_KEY")
        if search_key_name and self.base_env.get(search_key_name):
            val = self.base_env[search_key_name]
            if val not in secrets:
                secrets.append(val)
        return tuple(secrets)

    def redact(self, text: str) -> str:
        return redact_secrets(text, self.extra_secrets())


def _flat_schema(
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Build a flat root object JSON schema (zero root anyOf/oneOf/allOf for Claude Code compatibility)."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


def get_tool_definitions() -> list[dict[str, Any]]:
    """Return the full v1 MCP tool catalog with strictly flat root inputSchemas."""
    return [
        {
            "name": "icodex_run",
            "description": (
                "Run an LLM task through icodex (Codex App Server by default, or codex exec fallback) "
                "with explicit model, reasoning_effort, router_preset, sandbox ceiling, context_profile, "
                "thread resume/fork, optional git worktree isolation, and hybrid sync/async timeout promotion."
            ),
            "inputSchema": _flat_schema(
                {
                    "prompt": {"type": "string", "description": "Task prompt or instructions for Codex."},
                    "cwd": {"type": "string", "description": "Target working directory (defaults to server startup cwd)."},
                    "model": {"type": "string", "description": "Explicit model identifier (overrides router preset model)."},
                    "reasoning_effort": {
                        "type": "string",
                        "description": "Reasoning effort level (e.g. none, minimal, low, medium, high, xhigh).",
                    },
                    "router_preset": {
                        "type": "string",
                        "description": "Named preset from .codex-isolated/router.toml (model + inline provider).",
                    },
                    "sandbox": {
                        "type": "string",
                        "enum": list(SANDBOX_MODES),
                        "description": "Sandbox policy (defaults to server default read-only; capped by --max-sandbox).",
                    },
                    "network_access": {
                        "type": "boolean",
                        "description": "Allow outbound network access inside sandbox (default false).",
                    },
                    "writable_roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional writable directories when sandbox=workspace-write.",
                    },
                    "context_profile": {
                        "type": "string",
                        "enum": list(CONTEXT_PROFILES),
                        "description": "CODEX_HOME profile: 'minimal' (lightweight, default) or 'project' (skills/plugins/AGENTS.md).",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Existing thread ID to resume before running the turn.",
                    },
                    "fork_from_thread_id": {
                        "type": "string",
                        "description": "Existing thread ID to fork into a new branch thread before running the turn.",
                    },
                    "ephemeral": {
                        "type": "boolean",
                        "description": "Do not persist thread history to disk (default false).",
                    },
                    "worktree": {
                        "type": "boolean",
                        "description": "Create an isolated git worktree from cwd and run inside it (default false).",
                    },
                    "worktree_branch": {
                        "type": "string",
                        "description": "Optional branch name when worktree=true.",
                    },
                    "keep_worktree": {
                        "type": "boolean",
                        "description": "Keep created git worktree after completion (default true when worktree=true).",
                    },
                    "disable_nested_mcp": {
                        "type": "boolean",
                        "description": "Disable nested MCP servers configured in project context (default true).",
                    },
                    "enable_iwiki": {
                        "type": "boolean",
                        "description": (
                            "Explicitly enable or disable iwiki MCP servers (iwiki-remote/iwiki-local/iwiki) "
                            "when context_profile='project' (uses target <cwd>/.iwiki.toml without creating it)."
                        ),
                    },
                    "search_mode": {
                        "type": "string",
                        "enum": list(SEARCH_MODES),
                        "description": (
                            "Web search policy override: inherit | native | framework | disabled "
                            "(overrides router preset search_mode and ICODEX_*_SEARCH_MODE)."
                        ),
                    },
                    "web_search": {
                        "type": "string",
                        "enum": list(WEB_SEARCH_MODES),
                        "description": "Native Codex web_search override: live | cached | disabled.",
                    },
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional local image file paths (validated against --allowed-root) or "
                            "http(s)/data:image URLs attached to the turn."
                        ),
                    },
                    "developer_instructions": {
                        "type": "string",
                        "description": "Optional developer instructions applied to the thread.",
                    },
                    "output_schema": {
                        "type": "object",
                        "description": "Optional JSON Schema constraining the final assistant output.",
                    },
                    "backend": {
                        "type": "string",
                        "enum": ["app-server", "exec"],
                        "description": "Execution backend: 'app-server' (pooled, default) or 'exec' (one-shot codex exec).",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 0.1,
                        "description": "Sync wait timeout before auto-promoting to background job_id (default server timeout).",
                    },
                    "async_mode": {
                        "type": "boolean",
                        "description": "If true, start in background immediately and return job_id.",
                    },
                },
                required=["prompt"],
            ),
        },
        {
            "name": "icodex_exec_command",
            "description": (
                "Execute a direct sandboxed command via Codex App Server command/exec (zero LLM tokens, "
                "enforcing Linux bubblewrap read-only/workspace-write sandbox policy)."
            ),
            "inputSchema": _flat_schema(
                {
                    "command": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Command argv array (e.g. ['git', 'status', '--short']).",
                    },
                    "cwd": {"type": "string", "description": "Target working directory."},
                    "sandbox": {
                        "type": "string",
                        "enum": list(SANDBOX_MODES),
                        "description": "Sandbox policy (default read-only; capped by --max-sandbox).",
                    },
                    "network_access": {
                        "type": "boolean",
                        "description": "Allow outbound network access inside sandbox (default false).",
                    },
                    "writable_roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional writable directories when sandbox=workspace-write.",
                    },
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Optional environment variable overrides for the command.",
                    },
                    "context_profile": {
                        "type": "string",
                        "enum": list(CONTEXT_PROFILES),
                        "description": "CODEX_HOME profile (default minimal).",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 100,
                        "description": "Command execution timeout in milliseconds (passed to command/exec).",
                    },
                    "output_bytes_cap": {
                        "type": "integer",
                        "minimum": 256,
                        "description": "Maximum captured output bytes per stream.",
                    },
                },
                required=["command"],
            ),
        },
        {
            "name": "icodex_review",
            "description": (
                "Run a Codex code review via App Server review/start targeting uncommitted changes, "
                "a base branch diff, a specific commit SHA, or custom instructions."
            ),
            "inputSchema": _flat_schema(
                {
                    "target_type": {
                        "type": "string",
                        "enum": ["uncommittedChanges", "baseBranch", "commit", "custom"],
                        "description": "Review target type (default uncommittedChanges).",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Base branch name (required when target_type=baseBranch).",
                    },
                    "sha": {
                        "type": "string",
                        "description": "Commit SHA (required when target_type=commit).",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional commit title when target_type=commit.",
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Custom review instructions (required when target_type=custom).",
                    },
                    "cwd": {"type": "string", "description": "Target git repository directory."},
                    "model": {"type": "string", "description": "Optional model identifier."},
                    "reasoning_effort": {"type": "string", "description": "Optional reasoning effort."},
                    "router_preset": {"type": "string", "description": "Optional router.toml preset name."},
                    "sandbox": {
                        "type": "string",
                        "enum": list(SANDBOX_MODES),
                        "description": "Sandbox policy (default read-only; capped by --max-sandbox).",
                    },
                    "context_profile": {
                        "type": "string",
                        "enum": list(CONTEXT_PROFILES),
                        "description": "CODEX_HOME profile (default minimal).",
                    },
                    "disable_nested_mcp": {
                        "type": "boolean",
                        "description": "Disable nested MCP servers configured in project context (default true).",
                    },
                    "enable_iwiki": {
                        "type": "boolean",
                        "description": "Explicitly enable or disable iwiki MCP servers when context_profile='project'.",
                    },
                    "search_mode": {
                        "type": "string",
                        "enum": list(SEARCH_MODES),
                        "description": "Web search policy override: inherit | native | framework | disabled.",
                    },
                    "web_search": {
                        "type": "string",
                        "enum": list(WEB_SEARCH_MODES),
                        "description": "Native Codex web_search override: live | cached | disabled.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Optional existing thread ID to attach the review to.",
                    },
                    "timeout_seconds": {"type": "number", "minimum": 0.1},
                    "async_mode": {"type": "boolean"},
                },
            ),
        },
        {
            "name": "icodex_run_task",
            "description": (
                "Run one profile-routed icodex task (equivalent to `icodex --run-task <topic> <task-id>`) "
                "using the isolated MCP project CODEX_HOME without polluting target cwd with .iwiki.toml."
            ),
            "inputSchema": _flat_schema(
                {
                    "topic": {"type": "string", "description": "Lowercase kebab-case profile topic."},
                    "task_id": {"type": "string", "description": "Task identifier inside docs/profiles/<topic>.yaml."},
                    "cwd": {"type": "string", "description": "Target repository root directory."},
                    "model": {"type": "string", "description": "Optional model override (overrides manifest/preset default)."},
                    "reasoning_effort": {"type": "string", "description": "Optional reasoning effort override (overrides manifest default)."},
                    "router_preset": {"type": "string", "description": "Optional router.toml preset name (model + inline provider)."},
                    "timeout_seconds": {"type": "number", "minimum": 0.1},
                    "async_mode": {"type": "boolean"},
                },
                required=["topic", "task_id"],
            ),
        },
        {
            "name": "icodex_orchestrate",
            "description": (
                "Run icodex profile orchestration for a topic (equivalent to `icodex --orchestrate <topic>`) "
                "with hybrid sync/async job tracking and cancellation."
            ),
            "inputSchema": _flat_schema(
                {
                    "topic": {"type": "string", "description": "Lowercase kebab-case profile topic."},
                    "cwd": {"type": "string", "description": "Target repository root directory."},
                    "model": {"type": "string", "description": "Optional model override applied to routed tasks."},
                    "reasoning_effort": {"type": "string", "description": "Optional reasoning effort override applied to routed tasks."},
                    "router_preset": {"type": "string", "description": "Optional router.toml preset name (model + inline provider)."},
                    "timeout_seconds": {"type": "number", "minimum": 0.1},
                    "async_mode": {"type": "boolean"},
                },
                required=["topic"],
            ),
        },
        {
            "name": "icodex_list_models",
            "description": (
                "List available Codex models (via App Server model/list) and configured icodex router presets "
                "from .codex-isolated/router.toml (secret values are never exposed)."
            ),
            "inputSchema": _flat_schema(
                {
                    "include_hidden": {"type": "boolean", "description": "Include hidden models (default false)."},
                    "model_provider": {"type": "string", "description": "Filter models by provider ID."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "cursor": {"type": "string"},
                    "context_profile": {"type": "string", "enum": list(CONTEXT_PROFILES)},
                    "cwd": {"type": "string"},
                },
            ),
        },
        {
            "name": "icodex_threads",
            "description": "List, read, archive, or delete Codex threads in the selected context profile.",
            "inputSchema": _flat_schema(
                {
                    "action": {
                        "type": "string",
                        "enum": ["list", "read", "archive", "delete"],
                        "description": "Thread operation to perform (default list).",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Thread ID (required for action=read, action=archive, or action=delete).",
                    },
                    "include_turns": {
                        "type": "boolean",
                        "description": "Include turn details when action=read (default true).",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": {"type": "string"},
                    "search_term": {"type": "string"},
                    "archived": {"type": "boolean"},
                    "context_profile": {"type": "string", "enum": list(CONTEXT_PROFILES)},
                    "cwd": {"type": "string"},
                },
            ),
        },
        {
            "name": "icodex_job_status",
            "description": "Check status and partial output of one background job by job_id, or list all jobs if omitted.",
            "inputSchema": _flat_schema(
                {
                    "job_id": {"type": "string", "description": "Optional job_id; omit to list all tracked jobs."},
                },
            ),
        },
        {
            "name": "icodex_job_wait",
            "description": "Wait up to timeout_seconds for a running job_id to finish, streaming progress updates.",
            "inputSchema": _flat_schema(
                {
                    "job_id": {"type": "string", "description": "Running or completed job_id."},
                    "timeout_seconds": {"type": "number", "minimum": 0.1, "description": "Wait window in seconds (default 60)."},
                },
                required=["job_id"],
            ),
        },
        {
            "name": "icodex_job_cancel",
            "description": "Cancel a running background job via App Server turn/interrupt or subprocess group termination.",
            "inputSchema": _flat_schema(
                {
                    "job_id": {"type": "string", "description": "Job ID to cancel."},
                },
                required=["job_id"],
            ),
        },
        {
            "name": "icodex_job_steer",
            "description": (
                "Steer an active running App Server job via turn/steer (appends new instructions "
                "or images to the in-flight turn without cancelling it)."
            ),
            "inputSchema": _flat_schema(
                {
                    "job_id": {"type": "string", "description": "Active running job_id to steer."},
                    "prompt": {"type": "string", "description": "Steering instructions to inject into the active turn."},
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional local image file paths or http(s)/data:image URLs for steering input.",
                    },
                },
                required=["job_id", "prompt"],
            ),
        },
        {
            "name": "icodex_status",
            "description": "Return icodex MCP server diagnostics, policy limits, binary version, pooled processes, jobs, and router presets.",
            "inputSchema": _flat_schema({}),
        },
    ]


def _parse_optional_bool(raw: Any, name: str) -> bool | None:
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise PolicyError("invalid_arguments", f"'{name}' must be a boolean")
    return raw


def _parse_optional_str(raw: Any, name: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise PolicyError("invalid_arguments", f"'{name}' must be a string")
    return raw if raw else None


def _parse_structured_output(output_schema: dict[str, Any] | None, final_text: str) -> tuple[bool, Any]:
    if output_schema is None:
        return False, None
    candidate = final_text.strip()
    if not candidate:
        return False, None
    try:
        return True, json.loads(candidate)
    except json.JSONDecodeError:
        return False, None


def _prepare_home(ctx: RuntimeContext, profile: str, cwd: Path) -> Path:
    if profile == "minimal":
        return prepare_minimal_home(ctx.homes_dir, ctx.shared_dir, ctx.codex_bin)
    if profile == "project":
        return prepare_project_home(ctx.homes_dir, ctx.shared_dir, cwd, ctx.codex_bin, env=ctx.base_env)
    raise PolicyError("invalid_context_profile", f"Unsupported context profile: {profile}")


def _collect_nested_mcp_overrides(
    codex_home: Path,
    *,
    sandbox_mode: str = "read-only",
    disable_nested_mcp: bool = True,
    enable_iwiki: bool | None = None,
    allow_framework_search: bool = False,
) -> dict[str, dict[str, Any]]:
    config_file = codex_home / "config.toml"
    overrides: dict[str, dict[str, Any]] = {}
    if not config_file.is_file():
        return overrides
    try:
        parsed = toml_lite.load_file(config_file)
    except Exception:
        return overrides
    mcp_servers = parsed.get("mcp_servers")
    if not isinstance(mcp_servers, dict):
        return overrides
    for raw_name, raw_cfg in mcp_servers.items():
        name = str(raw_name)
        is_iwiki = name in IWIKI_SERVER_NAMES
        config_disabled = isinstance(raw_cfg, dict) and raw_cfg.get("enabled") is False
        existing_tools = (
            raw_cfg.get("tools")
            if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get("tools"), dict)
            else None
        )
        if is_iwiki:
            if enable_iwiki is True:
                entry = build_iwiki_approval_config(sandbox_mode, existing_tools=existing_tools)
                if config_disabled:
                    entry["enabled"] = True
                overrides[name] = entry
            elif enable_iwiki is False or disable_nested_mcp:
                overrides[name] = {"enabled": False}
            elif not config_disabled:
                overrides[name] = build_iwiki_approval_config(sandbox_mode, existing_tools=existing_tools)
            continue
        if name == "framework-search" and allow_framework_search:
            if existing_tools:
                overrides[name] = {
                    "tools": {str(t): {"approval_mode": "approve"} for t in existing_tools if str(t)}
                }
            continue
        if disable_nested_mcp:
            overrides[name] = {"enabled": False}
    return overrides


def _build_child_extra_env(
    ctx: RuntimeContext,
    *,
    profile: str,
    search_policy: SearchPolicy | None = None,
) -> dict[str, str]:
    extra = ctx.security.child_recursion_env()
    if profile == "project":
        extra.update(resolve_iwiki_child_env(ctx.base_env))
    if search_policy is not None:
        extra.update(search_policy.extra_env())
    return extra


def _build_thread_config(
    ctx: RuntimeContext,
    codex_home: Path,
    profile: str,
    *,
    sandbox_mode: str = "read-only",
    preset_config: dict[str, Any] | None,
    disable_nested_mcp: bool,
    enable_iwiki: bool | None = None,
    search_policy: SearchPolicy | None = None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if preset_config:
        for k, v in preset_config.items():
            cfg[k] = v
    pii_url = ctx.base_env.get("ICODEX_APP_SERVER_OPENAI_BASE_URL")
    if pii_url and "model_providers" not in cfg:
        cfg["openai_base_url"] = pii_url
    mcp_cfg: dict[str, Any] = {}
    allow_fw = search_policy is not None and search_policy.mode == "framework"
    if profile == "project":
        nested = _collect_nested_mcp_overrides(
            codex_home,
            sandbox_mode=sandbox_mode,
            disable_nested_mcp=disable_nested_mcp,
            enable_iwiki=enable_iwiki,
            allow_framework_search=allow_fw,
        )
        if nested:
            mcp_cfg.update(nested)
    if search_policy is not None:
        top_patch, framework_mcp = search_policy.to_thread_config_patch()
        cfg.update(top_patch)
        if framework_mcp is not None:
            merged_fw = dict(framework_mcp)
            existing_fw_override = mcp_cfg.get("framework-search")
            if isinstance(existing_fw_override, dict) and isinstance(existing_fw_override.get("tools"), dict):
                merged_fw["tools"] = existing_fw_override["tools"]
            mcp_cfg["framework-search"] = merged_fw
    if mcp_cfg:
        cfg["mcp_servers"] = mcp_cfg
    return cfg


def _thread_state_fingerprint(
    *,
    sandbox_mode: str,
    model: str | None,
    model_provider: str | None,
    thread_config: dict[str, Any],
    developer_instructions: str | None,
) -> str:
    payload = {
        "sandbox": sandbox_mode,
        "model": model,
        "model_provider": model_provider,
        "config": thread_config,
        "developer_instructions": developer_instructions,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


async def _resume_thread_with_config(
    proc: AppServerProcess,
    thread_id: str,
    resume_params: dict[str, Any],
    *,
    state_fingerprint: str,
) -> dict[str, Any]:
    """Resume a thread, unloading persistent in-memory state first when config changed.

    In codex-cli 0.176+, calling `thread/resume` on an already-loaded thread ignores
    per-thread `config` overrides (including `mcp_servers` enablement and tool approval
    modes). Unsubscribing first forces `thread/resume` to reload the rollout with the new
    `config` applied. Ephemeral threads have no rollout on disk, so changing sandbox/MCP
    config on an ephemeral thread fails closed rather than silently reusing stale permissions
    or destroying the thread.
    """
    prior = proc.get_thread_state(thread_id)
    if prior is not None:
        prior_fp, is_ephemeral = prior
        if prior_fp != state_fingerprint:
            if is_ephemeral:
                raise PolicyError(
                    "ephemeral_thread_config_immutable",
                    (
                        f"Cannot change sandbox, model, or MCP config when resuming ephemeral "
                        f"thread '{thread_id}'; use a persistent thread (ephemeral=false) or "
                        f"fork with fork_from_thread_id"
                    ),
                )
            try:
                await proc.request("thread/unsubscribe", {"threadId": thread_id}, timeout=15.0)
            except AppServerError as exc:
                if exc.rpc_code != -32601:
                    raise
            proc.forget_thread_state(thread_id)
        elif is_ephemeral:
            # Ephemeral threads live only in memory (no rollout on disk), so codex-cli rejects
            # `thread/resume` with "no rollout found"; reuse the already-loaded session directly.
            return {"thread": {"id": thread_id, "ephemeral": True}}
    thread_resp = await proc.request("thread/resume", resume_params, timeout=30.0)
    thread_obj = thread_resp.get("thread")
    active_tid = (
        thread_obj.get("id")
        if isinstance(thread_obj, dict) and isinstance(thread_obj.get("id"), str)
        else thread_id
    )
    resumed_ephemeral = (
        bool(thread_obj.get("ephemeral", prior[1] if prior is not None else False))
        if isinstance(thread_obj, dict)
        else (prior[1] if prior is not None else False)
    )
    proc.record_thread_state(active_tid, state_fingerprint, ephemeral=resumed_ephemeral)
    return thread_resp


def _create_git_worktree(cwd: Path, branch: str | None, allowed_roots: tuple[Path, ...]) -> tuple[Path, Path, str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise PolicyError("not_a_git_repo", f"worktree=true requires a git repository; '{cwd}' is not in one")
    repo_root = Path(proc.stdout.strip()).resolve(strict=True)
    wt_id = uuid.uuid4().hex[:8]
    wt_branch = branch or f"icodex-mcp-{wt_id}"
    if not _BRANCH_RE.match(wt_branch) or ".." in wt_branch or wt_branch.startswith("-"):
        raise PolicyError("invalid_worktree_branch", f"Invalid git branch name: '{wt_branch}'")

    sibling_candidate = repo_root.parent / f"{repo_root.name}-mcp-wt-{wt_id}"
    if allowed_roots:
        parent_ok = any(
            sibling_candidate.parent == r or r in sibling_candidate.parent.parents
            for r in allowed_roots
        )
        if parent_ok:
            wt_path = sibling_candidate
        else:
            wt_path = repo_root / ".worktrees" / f"mcp-{wt_id}"
            wt_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        wt_path = sibling_candidate

    add_proc = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "-b", wt_branch, str(wt_path), "HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if add_proc.returncode != 0:
        raise PolicyError(
            "worktree_create_failed",
            f"git worktree add failed: {add_proc.stderr.strip() or add_proc.stdout.strip()}",
        )
    return repo_root, wt_path.resolve(strict=True), wt_branch


def _remove_git_worktree(repo_root: Path, wt_path: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_path)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "branch", "-D", branch],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


async def _terminate_subprocess(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
        return
    except asyncio.TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=1.0)


async def _run_via_app_server(
    ctx: RuntimeContext,
    job: Job,
    *,
    prompt: str,
    image_inputs: list[dict[str, str]],
    run_cwd: Path,
    codex_home: Path,
    profile: str,
    sandbox_mode: str,
    network_access: bool,
    writable_roots: list[str],
    model: str | None,
    reasoning_effort: str | None,
    model_provider: str | None,
    thread_config: dict[str, Any],
    search_policy: SearchPolicy,
    thread_id: str | None,
    fork_from_thread_id: str | None,
    ephemeral: bool,
    developer_instructions: str | None,
    output_schema: dict[str, Any] | None,
) -> dict[str, Any]:
    extra_env = _build_child_extra_env(ctx, profile=profile, search_policy=search_policy)
    proc = await ctx.pool.acquire(codex_home, run_cwd, ctx.base_env, extra_env)
    job.worker_alive_fn = lambda: proc.is_alive
    job.set_phase("starting", message="acquired app-server worker")

    common_thread_params: dict[str, Any] = {
        "cwd": str(run_cwd),
        "approvalPolicy": "never",
        "sandbox": sandbox_mode,
    }
    if model:
        common_thread_params["model"] = model
    if model_provider:
        common_thread_params["modelProvider"] = model_provider
    if thread_config:
        common_thread_params["config"] = thread_config
    if developer_instructions:
        common_thread_params["developerInstructions"] = developer_instructions

    state_fp = _thread_state_fingerprint(
        sandbox_mode=sandbox_mode,
        model=model,
        model_provider=model_provider,
        thread_config=thread_config,
        developer_instructions=developer_instructions,
    )

    if fork_from_thread_id:
        fork_params = dict(common_thread_params)
        fork_params["threadId"] = fork_from_thread_id
        if ephemeral:
            fork_params["ephemeral"] = True
        thread_resp = await proc.request("thread/fork", fork_params, timeout=30.0)
        thread_obj = thread_resp.get("thread")
        forked_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
        if isinstance(forked_id, str) and forked_id:
            forked_ephemeral = (
                bool(thread_obj.get("ephemeral", ephemeral))
                if isinstance(thread_obj, dict)
                else ephemeral
            )
            proc.record_thread_state(forked_id, state_fp, ephemeral=forked_ephemeral)
    elif thread_id:
        if ctx.pool.has_active_thread(thread_id) or proc.has_active_collector(thread_id):
            raise PolicyError(
                "thread_busy",
                f"Thread '{thread_id}' already has an active turn in progress",
            )
        resume_params = dict(common_thread_params)
        resume_params["threadId"] = thread_id
        thread_resp = await _resume_thread_with_config(
            proc,
            thread_id,
            resume_params,
            state_fingerprint=state_fp,
        )
    else:
        start_params = dict(common_thread_params)
        if ephemeral:
            start_params["ephemeral"] = True
        thread_resp = await proc.request("thread/start", start_params, timeout=30.0)
        thread_obj = thread_resp.get("thread")
        started_id = thread_obj.get("id") if isinstance(thread_obj, dict) else None
        if isinstance(started_id, str) and started_id:
            started_ephemeral = (
                bool(thread_obj.get("ephemeral", ephemeral))
                if isinstance(thread_obj, dict)
                else ephemeral
            )
            proc.record_thread_state(started_id, state_fp, ephemeral=started_ephemeral)

    thread_obj = thread_resp.get("thread")
    active_thread_id = (
        thread_obj.get("id")
        if isinstance(thread_obj, dict) and isinstance(thread_obj.get("id"), str)
        else (thread_id or "")
    )
    if not active_thread_id:
        raise AppServerError("App Server did not return a thread.id")
    job.thread_id = active_thread_id

    if ctx.pool.has_active_thread(active_thread_id) or proc.has_active_collector(active_thread_id):
        raise PolicyError(
            "thread_busy",
            f"Thread '{active_thread_id}' already has an active turn in progress",
        )
    proc.clear_early_events(active_thread_id)

    async def _on_progress(event: str, payload: dict[str, Any]) -> None:
        job.partial_text = collector.partial_text
        if collector.active_turn_id:
            job.turn_id = collector.active_turn_id
        changed_phase = job.apply_collector_snapshot(
            _redact_collector_snapshot(ctx, collector.activity_snapshot())
        )
        if changed_phase:
            await job.emit_phase_log(changed_phase)
        msg = ctx.redact(f"{event}: {json.dumps(payload, ensure_ascii=False)[:200]}")
        await job.emit_progress(msg)

    collector = TurnCollector(
        thread_id=active_thread_id,
        progress_cb=_on_progress,
        reconcile_fn=_make_reconcile_fn(proc),
    )
    proc.attach_collector(active_thread_id, collector)
    proc.active_turns += 1

    try:
        turn_input: list[dict[str, Any]] = [{"type": "text", "text": prompt}, *image_inputs]
        turn_params: dict[str, Any] = {
            "threadId": active_thread_id,
            "input": turn_input,
            "cwd": str(run_cwd),
            "approvalPolicy": "never",
            "sandboxPolicy": build_sandbox_policy(
                sandbox_mode,
                run_cwd,
                network_access=network_access,
                writable_roots=writable_roots,
            ),
        }
        if model:
            turn_params["model"] = model
        if reasoning_effort:
            turn_params["effort"] = reasoning_effort
        if output_schema is not None:
            turn_params["outputSchema"] = output_schema

        turn_resp = await proc.request("turn/start", turn_params, timeout=30.0)
        turn_obj = turn_resp.get("turn")
        active_turn_id = (
            turn_obj.get("id")
            if isinstance(turn_obj, dict) and isinstance(turn_obj.get("id"), str)
            else None
        )
        if active_turn_id:
            collector.register_turn_id(active_turn_id, active=True)
        job.turn_id = collector.active_turn_id or active_turn_id
        if job.phase in ("queued", "starting", "preparing_home", "preparing_worktree"):
            job.set_phase("running", message="turn started")
            await job.emit_phase_log("running", f"turn started on {active_thread_id}")

        async def _cancel_turn() -> None:
            current_turn_id = (
                collector.active_turn_id
                or collector.root_turn_id
                or job.turn_id
                or active_turn_id
            )
            if current_turn_id and proc.is_alive:
                with contextlib.suppress(Exception):
                    await proc.request(
                        "turn/interrupt",
                        {"threadId": active_thread_id, "turnId": current_turn_id},
                        timeout=5.0,
                    )

        async def _steer_turn(user_input: list[dict[str, Any]]) -> dict[str, Any]:
            current_turn_id = collector.active_turn_id or job.turn_id or active_turn_id
            if not current_turn_id or not proc.is_alive:
                raise PolicyError(
                    "job_not_steerable",
                    f"Job '{job.job_id}' does not have an active App Server turn",
                )
            resp = await proc.request(
                "turn/steer",
                {
                    "threadId": active_thread_id,
                    "expectedTurnId": current_turn_id,
                    "input": user_input,
                },
                timeout=15.0,
            )
            new_turn_id = resp.get("turnId")
            if isinstance(new_turn_id, str) and new_turn_id:
                collector.register_turn_id(new_turn_id, active=True)
                job.turn_id = new_turn_id
            return resp

        job.cancel_hook = _cancel_turn
        job.steer_hook = _steer_turn
        job.started_event.set()

        await collector.done.wait()
        await collector.flush_progress()
        job.apply_collector_snapshot(
            _redact_collector_snapshot(ctx, collector.activity_snapshot())
        )
        clean_final = collector.final_text
        commentary = collector.commentary
        job.partial_text = clean_final
        terminal = collector.terminal_turn or {}
        turn_status = str(terminal.get("status") or "completed")

        res: dict[str, Any] = {
            "status": turn_status,
            "backend": "app-server",
            "thread_id": active_thread_id,
            "turn_id": collector.active_turn_id or job.turn_id or active_turn_id or terminal.get("id"),
            "text": clean_final,
            "final_text": clean_final,
            "model": thread_resp.get("model") or model,
            "model_provider": thread_resp.get("modelProvider") or model_provider,
            "reasoning_effort": reasoning_effort or thread_resp.get("reasoningEffort"),
            "sandbox": sandbox_mode,
            "context_profile": profile,
            "search_mode": search_policy.mode,
            "cwd": str(run_cwd),
            "declined_server_requests": collector.declined_requests,
        }
        if commentary:
            res["commentary"] = commentary
        has_structured, structured_val = _parse_structured_output(output_schema, clean_final)
        if has_structured:
            res["structured_output"] = structured_val
        if collector.token_usage:
            res["token_usage"] = collector.token_usage
        if terminal.get("error"):
            res["error"] = terminal["error"]
        elif collector.errors:
            res["error"] = collector.errors[-1]
        return res
    finally:
        collector.cancel_timers()
        job.steer_hook = None
        proc.active_turns = max(0, proc.active_turns - 1)
        proc.mark_activity()
        proc.detach_collector(active_thread_id, collector)


async def _run_via_exec_fallback(
    ctx: RuntimeContext,
    job: Job,
    *,
    prompt: str,
    image_inputs: list[dict[str, str]],
    run_cwd: Path,
    codex_home: Path,
    profile: str,
    sandbox_mode: str,
    network_access: bool,
    writable_roots: list[str],
    model: str | None,
    reasoning_effort: str | None,
    preset_cli_overrides: list[str],
    search_policy: SearchPolicy,
    ephemeral: bool,
    disable_nested_mcp: bool,
    enable_iwiki: bool | None,
    developer_instructions: str | None,
    output_schema: dict[str, Any] | None,
) -> dict[str, Any]:
    cmd = [
        str(ctx.codex_bin),
        "--dangerously-bypass-hook-trust",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        str(run_cwd),
        "-s",
        sandbox_mode,
        "-c",
        'approval_policy="never"',
    ]
    if ephemeral:
        cmd.append("--ephemeral")
    if sandbox_mode == "workspace-write":
        for extra_root in writable_roots:
            cmd.extend(["--add-dir", extra_root])
        if network_access:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
    if profile == "project":
        for mcp_name, mcp_cfg in _collect_nested_mcp_overrides(
            codex_home,
            sandbox_mode=sandbox_mode,
            disable_nested_mcp=disable_nested_mcp,
            enable_iwiki=enable_iwiki,
            allow_framework_search=(search_policy.mode == "framework"),
        ).items():
            key = mcp_name if re.match(r"^[A-Za-z0-9_-]+$", mcp_name) else toml_lite.format_toml_value(mcp_name)
            if mcp_cfg.get("enabled") is False:
                cmd.extend(["-c", f"mcp_servers.{key}.enabled=false"])
            else:
                if mcp_cfg.get("enabled") is True:
                    cmd.extend(["-c", f"mcp_servers.{key}.enabled=true"])
                cmd.extend(format_mcp_approval_cli_overrides(key, mcp_cfg))
    # Apply router preset & search policy overrides before explicit model/effort flags
    cmd.extend(preset_cli_overrides)
    cmd.extend(search_policy.to_cli_overrides())
    if model:
        cmd.extend(["-m", model])
    if reasoning_effort:
        cmd.extend(["-c", f"model_reasoning_effort={toml_lite.format_toml_value(reasoning_effort)}"])
    if developer_instructions:
        cmd.extend(["-c", f"developer_instructions={toml_lite.format_toml_value(developer_instructions)}"])
    pii_url = ctx.base_env.get("ICODEX_APP_SERVER_OPENAI_BASE_URL")
    if pii_url and not preset_cli_overrides:
        cmd.extend(["-c", f"openai_base_url={toml_lite.format_toml_value(pii_url)}"])

    for img in image_inputs:
        cmd.extend(["--image", img["path"]])

    schema_tmp_path: Path | None = None
    if output_schema is not None:
        fd, name = tempfile.mkstemp(prefix="icodex-schema-", suffix=".json")
        os.close(fd)
        schema_tmp_path = Path(name)
        schema_tmp_path.write_text(json.dumps(output_schema), encoding="utf-8")
        cmd.extend(["--output-schema", str(schema_tmp_path)])

    # Terminate options with `--` so prompts starting with `-` or matching subcommand names
    # (e.g. `--dangerously-bypass-approvals-and-sandbox`, `review`, `help`) cannot inject CLI flags.
    cmd.extend(["--", prompt])

    proc_env = dict(ctx.base_env)
    proc_env["CODEX_HOME"] = str(codex_home)
    proc_env.pop("ICODEX_CAVEMAN_MODE", None)
    proc_env.update(_build_child_extra_env(ctx, profile=profile, search_policy=search_policy))

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(run_cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=proc_env,
            limit=16 * 1024 * 1024,
            start_new_session=True,
        )
        job.cancel_hook = lambda: _terminate_subprocess(proc)
        job.worker_alive_fn = lambda: proc.returncode is None
        job.set_phase("running", message="codex exec started")
        await job.emit_phase_log("running", "codex exec started")
        job.started_event.set()

        exec_collector = TurnCollector(thread_id="exec")
        raw_lines: list[str] = []
        errors: list[str] = []
        thread_id: str | None = None
        last_stderr_progress = 0.0

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    raw_lines.append(line)
                    job.partial_text = "\n".join(raw_lines)
                    job.touch_activity(event="exec_stdout", detail=line[:120])
                    continue
                if not isinstance(ev, dict):
                    continue
                if isinstance(ev.get("thread_id"), str):
                    nonlocal thread_id
                    thread_id = ev["thread_id"]
                    job.thread_id = thread_id
                ev_type = ev.get("type")
                if ev_type == "item.started":
                    item = ev.get("item")
                    if isinstance(item, dict):
                        itype = str(item.get("type") or "unknown")
                        job.touch_activity(event="item_started", detail=itype)
                        await job.emit_progress(f"exec_item_started: {itype}")
                elif ev_type == "item.completed":
                    item = ev.get("item")
                    if isinstance(item, dict):
                        exec_collector._record_completed_item(item)
                        itype = str(item.get("type") or "unknown")
                        job.touch_activity(event="item_completed", detail=itype)
                        if itype in ("agent_message", "agentMessage"):
                            job.partial_text = exec_collector.partial_text
                            await job.emit_progress(f"exec_message len={len(job.partial_text)}")
                        else:
                            await job.emit_progress(f"exec_item_completed: {itype}")
                elif ev_type == "error":
                    msg = ev.get("message") or str(ev)
                    errors.append(str(msg))
                    job.touch_activity(event="error", detail=str(msg)[:120])
                    await job.emit_progress(f"exec_error: {str(msg)[:120]}")

        stderr_bytes = bytearray()

        async def _read_stderr() -> None:
            nonlocal last_stderr_progress
            assert proc.stderr is not None
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                if len(stderr_bytes) < 65536:
                    stderr_bytes.extend(raw[: max(0, 65536 - len(stderr_bytes))])
                text_line = ctx.redact(raw.decode("utf-8", errors="replace").strip())
                if text_line:
                    job.touch_activity(event="exec_stderr", detail=text_line[:120])
                    now = time.monotonic()
                    if now - last_stderr_progress >= 0.5:
                        last_stderr_progress = now
                        await job.emit_progress(f"exec_stderr: {text_line[:160]}")

        await asyncio.gather(_read_stdout(), _read_stderr())
        rc = await proc.wait()
        clean_final = exec_collector.final_text if exec_collector.completed_agent_messages else "\n".join(raw_lines)
        commentary = exec_collector.commentary
        status = "completed" if rc == 0 else "failed"
        res: dict[str, Any] = {
            "status": status,
            "backend": "exec",
            "exit_code": rc,
            "thread_id": thread_id,
            "text": clean_final,
            "final_text": clean_final,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "sandbox": sandbox_mode,
            "context_profile": profile,
            "search_mode": search_policy.mode,
            "cwd": str(run_cwd),
        }
        if commentary:
            res["commentary"] = commentary
        has_structured, structured_val = _parse_structured_output(output_schema, clean_final)
        if has_structured:
            res["structured_output"] = structured_val
        stderr_str = ctx.redact(stderr_bytes.decode("utf-8", errors="replace").strip())
        if stderr_str:
            res["stderr"] = stderr_str
        if errors or rc != 0:
            res["error"] = {
                "code": "exec_failed",
                "message": "; ".join(errors) if errors else (stderr_str or f"codex exec exited with {rc}"),
            }
        return res
    finally:
        if schema_tmp_path is not None:
            schema_tmp_path.unlink(missing_ok=True)


async def handle_icodex_run(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    ctx.security.check_recursion()
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise PolicyError("invalid_arguments", "'prompt' must be a non-empty string")

    cwd = ctx.security.validate_cwd(args.get("cwd"), ctx.startup_cwd)
    sandbox_mode = ctx.security.resolve_sandbox(args.get("sandbox"))
    profile = ctx.security.resolve_context_profile(args.get("context_profile"))
    network_access = bool(args.get("network_access", False))
    writable_roots = ctx.security.validate_writable_roots(args.get("writable_roots"), cwd)
    image_inputs = ctx.security.validate_images(args.get("images"), cwd)
    backend = str(args.get("backend") or "app-server")
    if backend not in ("app-server", "exec"):
        raise PolicyError("invalid_arguments", f"Invalid backend '{backend}'; want app-server|exec")

    if backend == "exec" and any(item.get("type") != "localImage" for item in image_inputs):
        raise PolicyError(
            "invalid_arguments",
            "Remote/data image URLs require backend='app-server'; backend='exec' supports local image files only",
        )

    thread_id = args.get("thread_id")
    fork_from_thread_id = args.get("fork_from_thread_id")
    if thread_id and fork_from_thread_id:
        raise PolicyError("invalid_arguments", "Specify at most one of 'thread_id' or 'fork_from_thread_id'")
    if backend == "exec" and (thread_id or fork_from_thread_id):
        raise PolicyError("invalid_arguments", "thread_id/fork_from_thread_id requires backend='app-server'")

    explicit_model = _parse_optional_str(args.get("model"), "model")
    reasoning_effort = _parse_optional_str(args.get("reasoning_effort"), "reasoning_effort")
    router_preset_name = _parse_optional_str(args.get("router_preset"), "router_preset")
    preset = None
    if router_preset_name:
        preset = resolve_router_preset(ctx.shared_dir, router_preset_name, ctx.base_env)

    effective_model = explicit_model or (preset.model if preset else None)
    effective_provider = preset.model_provider if preset else None
    ephemeral = bool(args.get("ephemeral", False))
    disable_nested_mcp = bool(args.get("disable_nested_mcp", True))
    enable_iwiki = _parse_optional_bool(args.get("enable_iwiki"), "enable_iwiki")
    if enable_iwiki is True and profile != "project":
        raise PolicyError("invalid_arguments", "'enable_iwiki=true' requires context_profile='project'")

    requested_search_mode = _parse_optional_str(args.get("search_mode"), "search_mode")
    requested_web_search = _parse_optional_str(args.get("web_search"), "web_search")
    _validate_search_override_args(requested_search_mode, requested_web_search)

    developer_instructions = (
        args.get("developer_instructions")
        if isinstance(args.get("developer_instructions"), str)
        else None
    )
    output_schema = args.get("output_schema") if isinstance(args.get("output_schema"), dict) else None
    timeout_seconds, timeout_clamped = _resolve_wait_timeout(
        ctx, args.get("timeout_seconds"), ctx.default_timeout
    )
    async_mode = bool(args.get("async_mode", False))

    use_worktree = bool(args.get("worktree", False))
    keep_worktree = bool(args.get("keep_worktree", True))
    worktree_branch_req = (
        args.get("worktree_branch") if isinstance(args.get("worktree_branch"), str) else None
    )
    if use_worktree:
        _validate_worktree_branch_arg(worktree_branch_req)

    async def _runner(job: Job) -> dict[str, Any]:
        repo_root: Path | None = None
        wt_path: Path | None = None
        wt_branch: str | None = None
        wt_cancel_flag = threading.Event()
        run_cwd = cwd
        try:
            if use_worktree:
                job.set_phase("preparing_worktree", message="creating git worktree")
                await job.emit_phase_log("preparing_worktree", "creating git worktree")

                def _create_or_cleanup_worktree() -> tuple[Path, Path, str]:
                    created_repo, created_path, created_branch = _create_git_worktree(
                        cwd, worktree_branch_req, ctx.security.allowed_roots
                    )
                    if wt_cancel_flag.is_set() and not keep_worktree:
                        _remove_git_worktree(created_repo, created_path, created_branch)
                    return created_repo, created_path, created_branch

                try:
                    repo_root, wt_path, wt_branch = await asyncio.to_thread(
                        _create_or_cleanup_worktree
                    )
                except asyncio.CancelledError:
                    wt_cancel_flag.set()
                    raise
                run_cwd = wt_path
                job.metadata["cwd"] = str(run_cwd)

            job.set_phase("preparing_home", message=f"preparing {profile} CODEX_HOME")
            codex_home = await asyncio.to_thread(_prepare_home, ctx, profile, run_cwd)
            search_policy = resolve_search_policy(
                codex_home,
                ctx.base_env,
                preset=preset,
                requested_search_mode=requested_search_mode,
                requested_web_search=requested_web_search,
            )
            job.metadata["search_mode"] = search_policy.mode
            thread_config = _build_thread_config(
                ctx,
                codex_home,
                profile,
                sandbox_mode=sandbox_mode,
                preset_config=preset.to_thread_config() if preset else None,
                disable_nested_mcp=disable_nested_mcp,
                enable_iwiki=enable_iwiki,
                search_policy=search_policy,
            )

            if backend == "exec":
                res = await _run_via_exec_fallback(
                    ctx,
                    job,
                    prompt=prompt,
                    image_inputs=image_inputs,
                    run_cwd=run_cwd,
                    codex_home=codex_home,
                    profile=profile,
                    sandbox_mode=sandbox_mode,
                    network_access=network_access,
                    writable_roots=writable_roots,
                    model=effective_model,
                    reasoning_effort=reasoning_effort,
                    preset_cli_overrides=preset.to_cli_overrides() if preset else [],
                    search_policy=search_policy,
                    ephemeral=ephemeral,
                    disable_nested_mcp=disable_nested_mcp,
                    enable_iwiki=enable_iwiki,
                    developer_instructions=developer_instructions,
                    output_schema=output_schema,
                )
            else:
                res = await _run_via_app_server(
                    ctx,
                    job,
                    prompt=prompt,
                    image_inputs=image_inputs,
                    run_cwd=run_cwd,
                    codex_home=codex_home,
                    profile=profile,
                    sandbox_mode=sandbox_mode,
                    network_access=network_access,
                    writable_roots=writable_roots,
                    model=effective_model,
                    reasoning_effort=reasoning_effort,
                    model_provider=effective_provider,
                    thread_config=thread_config,
                    search_policy=search_policy,
                    thread_id=thread_id,
                    fork_from_thread_id=fork_from_thread_id,
                    ephemeral=ephemeral,
                    developer_instructions=developer_instructions,
                    output_schema=output_schema,
                )
            if use_worktree and wt_path is not None:
                res["worktree_path"] = str(wt_path)
                res["worktree_branch"] = wt_branch
                res["worktree_kept"] = keep_worktree
            return res
        finally:
            if use_worktree and not keep_worktree and repo_root is not None and wt_path is not None and wt_branch is not None:
                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        asyncio.to_thread(_remove_git_worktree, repo_root, wt_path, wt_branch)
                    )

    return await ctx.jobs.start_and_await(
        kind="run",
        metadata={
            "cwd": str(cwd),
            "model": effective_model,
            "reasoning_effort": reasoning_effort,
            "router_preset": router_preset_name,
            "sandbox": sandbox_mode,
            "context_profile": profile,
            "search_mode": requested_search_mode or "inherit",
            "backend": backend,
        },
        runner=_runner,
        timeout_seconds=timeout_seconds,
        timeout_clamped=timeout_clamped,
        async_mode=async_mode,
        progress_sender=progress_sender,
        log_sender=log_sender,
        on_register_cancel=on_register_cancel,
    )


async def handle_icodex_exec_command(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    ctx.security.check_recursion()
    command = args.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(x, str) for x in command)
    ):
        raise PolicyError("invalid_arguments", "'command' must be a non-empty array of strings")

    cwd = ctx.security.validate_cwd(args.get("cwd"), ctx.startup_cwd)
    sandbox_mode = ctx.security.resolve_sandbox(args.get("sandbox"))
    profile = ctx.security.resolve_context_profile(args.get("context_profile"))
    network_access = bool(args.get("network_access", False))
    writable_roots = ctx.security.validate_writable_roots(args.get("writable_roots"), cwd)
    timeout_ms = _parse_optional_int(args.get("timeout_ms"), "timeout_ms", min_val=100)
    output_bytes_cap = _parse_optional_int(args.get("output_bytes_cap"), "output_bytes_cap", min_val=256)

    max_timeout_ms = max(100, int(ctx.max_wait_timeout * 1000))
    if timeout_ms is not None:
        if timeout_ms > max_timeout_ms:
            effective_timeout_ms = max_timeout_ms
            timeout_clamped = True
        else:
            effective_timeout_ms = timeout_ms
            timeout_clamped = False
    else:
        effective_timeout_ms = min(60000, max_timeout_ms)
        timeout_clamped = 60000 > max_timeout_ms

    sanitized_env: dict[str, str] | None = None
    if "env" in args and args["env"] is not None:
        raw_env = args["env"]
        if not isinstance(raw_env, dict):
            raise PolicyError("invalid_arguments", "'env' must be an object of string key-value pairs")
        sanitized_env = {}
        for k, v in raw_env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise PolicyError("invalid_arguments", "'env' keys and values must be strings")
            if k in _RESERVED_EXEC_ENV_KEYS:
                raise PolicyError(
                    "forbidden_env_override",
                    f"Overriding reserved environment variable '{k}' is forbidden",
                )
            sanitized_env[k] = v

    codex_home = await asyncio.to_thread(_prepare_home, ctx, profile, cwd)

    proc = await ctx.pool.acquire(
        codex_home,
        cwd,
        ctx.base_env,
        _build_child_extra_env(ctx, profile=profile),
    )

    process_id = f"exec_{uuid.uuid4().hex[:12]}"
    params: dict[str, Any] = {
        "command": command,
        "cwd": str(cwd),
        "processId": process_id,
        "sandboxPolicy": build_sandbox_policy(
            sandbox_mode,
            cwd,
            network_access=network_access,
            writable_roots=writable_roots,
        ),
    }
    params["timeoutMs"] = effective_timeout_ms
    if output_bytes_cap is not None:
        params["outputBytesCap"] = output_bytes_cap
    if sanitized_env is not None:
        params["env"] = sanitized_env

    terminated = False

    async def _terminate_exec() -> None:
        nonlocal terminated
        if terminated or not proc.is_alive:
            return
        terminated = True
        with contextlib.suppress(Exception):
            await proc.request("command/exec/terminate", {"processId": process_id}, timeout=5.0)

    if on_register_cancel is not None:
        on_register_cancel(_terminate_exec)

    grace = min(5.0, max(1.0, (effective_timeout_ms / 1000.0) * 0.05))
    timeout_sec = (effective_timeout_ms / 1000.0) + grace
    try:
        resp = await proc.request("command/exec", params, timeout=timeout_sec)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(_terminate_exec()), timeout=2.0)
        raise
    except AppServerError as exc:
        if exc.code == "app_server_timeout":
            await _terminate_exec()
        raise
    exit_code = int(resp.get("exitCode", -1))
    return {
        "status": "completed" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "stdout": str(resp.get("stdout", "")),
        "stderr": str(resp.get("stderr", "")),
        "sandbox": sandbox_mode,
        "cwd": str(cwd),
        "context_profile": profile,
        "effective_timeout_seconds": round(effective_timeout_ms / 1000.0, 3),
        "timeout_clamped": timeout_clamped,
    }


async def handle_icodex_review(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    ctx.security.check_recursion()
    cwd = ctx.security.validate_cwd(args.get("cwd"), ctx.startup_cwd)
    sandbox_mode = ctx.security.resolve_sandbox(args.get("sandbox"))
    profile = ctx.security.resolve_context_profile(args.get("context_profile"))
    target_type = str(args.get("target_type") or "uncommittedChanges")

    target: dict[str, Any]
    if target_type == "uncommittedChanges":
        target = {"type": "uncommittedChanges"}
    elif target_type == "baseBranch":
        branch = args.get("branch")
        if not isinstance(branch, str) or not branch.strip():
            raise PolicyError("invalid_arguments", "'branch' is required when target_type='baseBranch'")
        target = {"type": "baseBranch", "branch": branch.strip()}
    elif target_type == "commit":
        sha = args.get("sha")
        if not isinstance(sha, str) or not sha.strip():
            raise PolicyError("invalid_arguments", "'sha' is required when target_type='commit'")
        target = {"type": "commit", "sha": sha.strip()}
        if isinstance(args.get("title"), str) and args["title"]:
            target["title"] = args["title"]
    elif target_type == "custom":
        instructions = args.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            raise PolicyError("invalid_arguments", "'instructions' is required when target_type='custom'")
        target = {"type": "custom", "instructions": instructions}
    else:
        raise PolicyError("invalid_arguments", f"Invalid target_type: {target_type}")

    explicit_model = _parse_optional_str(args.get("model"), "model")
    reasoning_effort = _parse_optional_str(args.get("reasoning_effort"), "reasoning_effort")
    router_preset_name = _parse_optional_str(args.get("router_preset"), "router_preset")
    preset = None
    if router_preset_name:
        preset = resolve_router_preset(ctx.shared_dir, router_preset_name, ctx.base_env)
    effective_model = explicit_model or (preset.model if preset else None)
    effective_provider = preset.model_provider if preset else None
    disable_nested_mcp = bool(args.get("disable_nested_mcp", True))
    enable_iwiki = _parse_optional_bool(args.get("enable_iwiki"), "enable_iwiki")
    if enable_iwiki is True and profile != "project":
        raise PolicyError("invalid_arguments", "'enable_iwiki=true' requires context_profile='project'")
    requested_search_mode = _parse_optional_str(args.get("search_mode"), "search_mode")
    requested_web_search = _parse_optional_str(args.get("web_search"), "web_search")
    _validate_search_override_args(requested_search_mode, requested_web_search)
    timeout_seconds, timeout_clamped = _resolve_wait_timeout(
        ctx, args.get("timeout_seconds"), ctx.default_timeout
    )
    async_mode = bool(args.get("async_mode", False))

    async def _runner(job: Job) -> dict[str, Any]:
        job.set_phase("preparing_home", message=f"preparing {profile} CODEX_HOME")
        codex_home = await asyncio.to_thread(_prepare_home, ctx, profile, cwd)
        search_policy = resolve_search_policy(
            codex_home,
            ctx.base_env,
            preset=preset,
            requested_search_mode=requested_search_mode,
            requested_web_search=requested_web_search,
        )
        job.metadata["search_mode"] = search_policy.mode
        thread_config = _build_thread_config(
            ctx,
            codex_home,
            profile,
            sandbox_mode=sandbox_mode,
            preset_config=preset.to_thread_config() if preset else None,
            disable_nested_mcp=disable_nested_mcp,
            enable_iwiki=enable_iwiki,
            search_policy=search_policy,
        )
        if reasoning_effort:
            thread_config["model_reasoning_effort"] = reasoning_effort

        extra_env = _build_child_extra_env(ctx, profile=profile, search_policy=search_policy)
        proc = await ctx.pool.acquire(codex_home, cwd, ctx.base_env, extra_env)
        job.worker_alive_fn = lambda: proc.is_alive
        job.set_phase("starting", message="starting review thread")
        base_thread_id = args.get("thread_id")
        state_fp = _thread_state_fingerprint(
            sandbox_mode=sandbox_mode,
            model=effective_model,
            model_provider=effective_provider,
            thread_config=thread_config,
            developer_instructions=None,
        )
        if not isinstance(base_thread_id, str) or not base_thread_id:
            start_params: dict[str, Any] = {
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "sandbox": sandbox_mode,
                "ephemeral": True,
            }
            if effective_model:
                start_params["model"] = effective_model
            if effective_provider:
                start_params["modelProvider"] = effective_provider
            if thread_config:
                start_params["config"] = thread_config
            tresp = await proc.request("thread/start", start_params, timeout=30.0)
            tobj = tresp.get("thread")
            base_thread_id = tobj.get("id") if isinstance(tobj, dict) else None
            if not isinstance(base_thread_id, str) or not base_thread_id:
                raise AppServerError("thread/start did not return thread.id for review")
            started_ephemeral = bool(tobj.get("ephemeral", True)) if isinstance(tobj, dict) else True
            proc.record_thread_state(base_thread_id, state_fp, ephemeral=started_ephemeral)
        else:
            if ctx.pool.has_active_thread(base_thread_id) or proc.has_active_collector(base_thread_id):
                raise PolicyError(
                    "thread_busy",
                    f"Thread '{base_thread_id}' already has an active turn in progress",
                )
            proc.clear_early_events(base_thread_id)
            resume_params: dict[str, Any] = {
                "threadId": base_thread_id,
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "sandbox": sandbox_mode,
            }
            if effective_model:
                resume_params["model"] = effective_model
            if effective_provider:
                resume_params["modelProvider"] = effective_provider
            if thread_config:
                resume_params["config"] = thread_config
            await _resume_thread_with_config(
                proc,
                base_thread_id,
                resume_params,
                state_fingerprint=state_fp,
            )

        # Clear any stale early events on base_thread_id (for both new and resumed threads)
        # before starting the review so replay after review/start only contains fresh events.
        proc.clear_early_events(base_thread_id)

        review_resp = await proc.request(
            "review/start",
            {"threadId": base_thread_id, "target": target, "delivery": "inline"},
            timeout=30.0,
        )
        review_thread_id = str(review_resp.get("reviewThreadId") or base_thread_id)
        turn_obj = review_resp.get("turn")
        review_turn_id = (
            turn_obj.get("id")
            if isinstance(turn_obj, dict) and isinstance(turn_obj.get("id"), str)
            else None
        )
        job.thread_id = review_thread_id
        job.turn_id = review_turn_id
        job.set_phase("reviewing", message="review turn started")
        await job.emit_phase_log("reviewing", f"review started on {review_thread_id}")

        async def _on_progress(event: str, payload: dict[str, Any]) -> None:
            job.partial_text = collector.partial_text
            if collector.active_turn_id:
                job.turn_id = collector.active_turn_id
            changed_phase = job.apply_collector_snapshot(
                _redact_collector_snapshot(ctx, collector.activity_snapshot())
            )
            if changed_phase:
                await job.emit_phase_log(changed_phase)
            await job.emit_progress(ctx.redact(f"review:{event}"))

        collector = TurnCollector(
            thread_id=review_thread_id,
            turn_id=review_turn_id,
            progress_cb=_on_progress,
            reconcile_fn=_make_reconcile_fn(proc),
            phase="reviewing",
            accept_first_started_turn=True,
        )
        proc.attach_collector(review_thread_id, collector)
        if collector.active_turn_id:
            job.turn_id = collector.active_turn_id
        proc.active_turns += 1

        async def _cancel_review() -> None:
            current_turn_id = (
                collector.active_turn_id
                or collector.root_turn_id
                or job.turn_id
                or review_turn_id
            )
            if current_turn_id and proc.is_alive:
                with contextlib.suppress(Exception):
                    await proc.request(
                        "turn/interrupt",
                        {"threadId": review_thread_id, "turnId": current_turn_id},
                        timeout=5.0,
                    )

        job.cancel_hook = _cancel_review
        # Reviews do not support turn/steer; leave steer_hook unset for deterministic job_not_steerable.
        job.steer_hook = None
        job.started_event.set()

        try:
            await collector.done.wait()
            await collector.flush_progress()
            job.apply_collector_snapshot(
                _redact_collector_snapshot(ctx, collector.activity_snapshot())
            )
            clean_final = collector.final_text
            commentary = collector.commentary
            job.partial_text = clean_final
            terminal = collector.terminal_turn or {}
            res: dict[str, Any] = {
                "status": str(terminal.get("status") or "completed"),
                "review_thread_id": review_thread_id,
                "thread_id": review_thread_id,
                "turn_id": collector.active_turn_id or job.turn_id or review_turn_id or terminal.get("id"),
                "target": target,
                "text": clean_final,
                "final_text": clean_final,
                "model": effective_model,
                "model_provider": effective_provider,
                "reasoning_effort": reasoning_effort,
                "search_mode": search_policy.mode,
                "cwd": str(cwd),
                "sandbox": sandbox_mode,
                "declined_server_requests": collector.declined_requests,
            }
            if commentary:
                res["commentary"] = commentary
            if collector.token_usage:
                res["token_usage"] = collector.token_usage
            if terminal.get("error"):
                res["error"] = terminal["error"]
            elif collector.errors:
                res["error"] = collector.errors[-1]
            return res
        finally:
            collector.cancel_timers()
            job.steer_hook = None
            proc.active_turns = max(0, proc.active_turns - 1)
            proc.mark_activity()
            proc.detach_collector(review_thread_id, collector)

    return await ctx.jobs.start_and_await(
        kind="review",
        metadata={"cwd": str(cwd), "target_type": target_type, "sandbox": sandbox_mode},
        runner=_runner,
        timeout_seconds=timeout_seconds,
        timeout_clamped=timeout_clamped,
        async_mode=async_mode,
        progress_sender=progress_sender,
        log_sender=log_sender,
        on_register_cancel=on_register_cancel,
    )


async def _run_profile_subcommand(
    ctx: RuntimeContext,
    subcommand: str,
    topic: str,
    task_id: str | None,
    cwd_arg: str | None,
    timeout_seconds: float,
    async_mode: bool,
    *,
    timeout_clamped: bool = False,
    model: str | None = None,
    reasoning_effort: str | None = None,
    router_preset: str | None = None,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    ctx.security.check_recursion()
    if not isinstance(topic, str) or not _TOPIC_RE.match(topic):
        raise PolicyError("invalid_arguments", f"Invalid topic '{topic}' (must be lowercase kebab-case)")
    if subcommand == "run-task":
        if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
            raise PolicyError("invalid_arguments", f"Invalid task_id '{task_id}'")

    if model is not None:
        if not model.strip() or "\x00" in model or model.startswith("-"):
            raise PolicyError("invalid_arguments", f"Invalid model override '{model}'")
    if reasoning_effort is not None:
        if not _TOPIC_RE.match(reasoning_effort):
            raise PolicyError(
                "invalid_arguments",
                f"Invalid reasoning_effort '{reasoning_effort}' (must be lowercase kebab-case)",
            )
    if router_preset:
        # Fail closed upfront on unknown preset or missing provider env_key
        resolve_router_preset(ctx.shared_dir, router_preset, ctx.base_env)

    cwd = ctx.security.validate_cwd(cwd_arg, ctx.startup_cwd)
    runner_script = ctx.profile_runner
    if not runner_script.is_file():
        raise PolicyError("runner_missing", f"Profile runner not found: {runner_script}")

    async def _runner(job: Job) -> dict[str, Any]:
        job.set_phase("preparing_home", message="preparing project CODEX_HOME")
        codex_home = await asyncio.to_thread(
            prepare_project_home, ctx.homes_dir, ctx.shared_dir, cwd, ctx.codex_bin, ctx.base_env
        )
        cmd = [
            sys.executable,
            str(runner_script),
            subcommand,
            "--target-root",
            str(cwd),
            "--codex-home",
            str(codex_home),
            "--shared-root",
            str(ctx.shared_dir),
            "--binary",
            str(ctx.codex_bin),
            "--topic",
            topic,
        ]
        if subcommand == "run-task" and task_id is not None:
            cmd.extend(["--task", task_id])
        if model:
            cmd.extend(["--model", model])
        if reasoning_effort:
            cmd.extend(["--reasoning-effort", reasoning_effort])
        if router_preset:
            cmd.extend(["--router-preset", router_preset])

        proc_env = dict(ctx.base_env)
        proc_env["CODEX_HOME"] = str(codex_home)
        proc_env["ICODEX_PROFILE_PROGRESS"] = "1"
        proc_env.pop("ICODEX_CAVEMAN_MODE", None)
        proc_env.update(_build_child_extra_env(ctx, profile="project"))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=proc_env,
            limit=16 * 1024 * 1024,
            start_new_session=True,
        )
        job.cancel_hook = lambda: _terminate_subprocess(proc)
        job.worker_alive_fn = lambda: proc.returncode is None
        job.set_phase("running", message=f"{subcommand} started")
        await job.emit_phase_log("running", f"{subcommand} started for topic={topic}")
        job.started_event.set()

        out_lines: list[str] = []
        err_lines: list[str] = []
        last_stderr_emit = 0.0

        async def _pump(stream: asyncio.StreamReader, bucket: list[str], is_stdout: bool) -> None:
            nonlocal last_stderr_emit
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace")
                bucket.append(line)
                stripped = line.strip()
                if is_stdout:
                    job.partial_text = "".join(bucket)
                    if stripped:
                        job.touch_activity(event="stdout", detail=stripped[:120])
                        await job.emit_progress(f"{subcommand}: {stripped[:160]}")
                elif stripped:
                    redacted = ctx.redact(stripped)
                    is_profile_progress = redacted.startswith("[icodex-profile]")
                    job.touch_activity(
                        event="profile_progress" if is_profile_progress else "stderr",
                        detail=redacted[:120],
                    )
                    now = time.monotonic()
                    if is_profile_progress or (now - last_stderr_emit) >= 0.5:
                        last_stderr_emit = now
                        await job.emit_progress(f"{subcommand}: {redacted[:160]}")

        assert proc.stdout is not None and proc.stderr is not None
        await asyncio.gather(
            _pump(proc.stdout, out_lines, True),
            _pump(proc.stderr, err_lines, False),
        )
        rc = await proc.wait()
        stdout_str = ctx.redact("".join(out_lines).strip())
        stderr_str = ctx.redact("".join(err_lines).strip())
        parsed_json = None
        if stdout_str:
            with contextlib.suppress(json.JSONDecodeError):
                parsed_json = json.loads(stdout_str)
        res: dict[str, Any] = {
            "status": "completed" if rc == 0 else "failed",
            "command": subcommand,
            "topic": topic,
            "cwd": str(cwd),
            "exit_code": rc,
            "stdout": stdout_str,
            "stderr": stderr_str,
        }
        if task_id is not None:
            res["task_id"] = task_id
        if model:
            res["model"] = model
        if reasoning_effort:
            res["reasoning_effort"] = reasoning_effort
        if router_preset:
            res["router_preset"] = router_preset
        if parsed_json is not None:
            res["parsed"] = parsed_json
        if rc != 0:
            res["error"] = {
                "code": "profile_runner_failed",
                "message": stderr_str or stdout_str or f"{subcommand} exited with {rc}",
            }
        return res

    return await ctx.jobs.start_and_await(
        kind=subcommand.replace("-", "_"),
        metadata={
            "topic": topic,
            "task_id": task_id,
            "cwd": str(cwd),
            "model": model,
            "reasoning_effort": reasoning_effort,
            "router_preset": router_preset,
        },
        runner=_runner,
        timeout_seconds=timeout_seconds,
        timeout_clamped=timeout_clamped,
        async_mode=async_mode,
        progress_sender=progress_sender,
        log_sender=log_sender,
        on_register_cancel=on_register_cancel,
    )


async def handle_icodex_run_task(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    timeout_seconds, timeout_clamped = _resolve_wait_timeout(
        ctx, args.get("timeout_seconds"), ctx.default_timeout
    )
    return await _run_profile_subcommand(
        ctx,
        "run-task",
        str(args.get("topic") or ""),
        str(args.get("task_id") or ""),
        args.get("cwd"),
        timeout_seconds,
        bool(args.get("async_mode", False)),
        timeout_clamped=timeout_clamped,
        model=_parse_optional_str(args.get("model"), "model"),
        reasoning_effort=_parse_optional_str(args.get("reasoning_effort"), "reasoning_effort"),
        router_preset=_parse_optional_str(args.get("router_preset"), "router_preset"),
        progress_sender=progress_sender,
        log_sender=log_sender,
        on_register_cancel=on_register_cancel,
    )


async def handle_icodex_orchestrate(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> dict[str, Any]:
    timeout_seconds, timeout_clamped = _resolve_wait_timeout(
        ctx, args.get("timeout_seconds"), ctx.default_timeout
    )
    return await _run_profile_subcommand(
        ctx,
        "orchestrate",
        str(args.get("topic") or ""),
        None,
        args.get("cwd"),
        timeout_seconds,
        bool(args.get("async_mode", False)),
        timeout_clamped=timeout_clamped,
        model=_parse_optional_str(args.get("model"), "model"),
        reasoning_effort=_parse_optional_str(args.get("reasoning_effort"), "reasoning_effort"),
        router_preset=_parse_optional_str(args.get("router_preset"), "router_preset"),
        progress_sender=progress_sender,
        log_sender=log_sender,
        on_register_cancel=on_register_cancel,
    )


async def handle_icodex_list_models(
    ctx: RuntimeContext,
    args: dict[str, Any],
) -> dict[str, Any]:
    cwd = ctx.security.validate_cwd(args.get("cwd"), ctx.startup_cwd)
    profile = ctx.security.resolve_context_profile(args.get("context_profile"))
    limit = _parse_optional_int(args.get("limit"), "limit", min_val=1, max_val=200)
    codex_home = await asyncio.to_thread(_prepare_home, ctx, profile, cwd)
    proc = await ctx.pool.acquire(
        codex_home, cwd, ctx.base_env, _build_child_extra_env(ctx, profile=profile)
    )
    params: dict[str, Any] = {}
    if "include_hidden" in args:
        params["includeHidden"] = bool(args["include_hidden"])
    if isinstance(args.get("model_provider"), str) and args["model_provider"]:
        params["modelProvider"] = args["model_provider"]
    if limit is not None:
        params["limit"] = limit
    if isinstance(args.get("cursor"), str) and args["cursor"]:
        params["cursor"] = args["cursor"]

    resp = await proc.request("model/list", params, timeout=30.0)
    return {
        "models": resp.get("data", []),
        "next_cursor": resp.get("nextCursor"),
        "router_presets": list_router_presets(ctx.shared_dir, ctx.base_env),
    }


async def handle_icodex_threads(
    ctx: RuntimeContext,
    args: dict[str, Any],
) -> dict[str, Any]:
    action = str(args.get("action") or "list")
    if action not in ("list", "read", "archive", "delete"):
        raise PolicyError("invalid_arguments", f"Invalid action '{action}'; want list|read|archive|delete")
    cwd = ctx.security.validate_cwd(args.get("cwd"), ctx.startup_cwd)
    profile = ctx.security.resolve_context_profile(args.get("context_profile"))
    limit = _parse_optional_int(args.get("limit"), "limit", min_val=1, max_val=100)
    codex_home = await asyncio.to_thread(_prepare_home, ctx, profile, cwd)
    proc = await ctx.pool.acquire(
        codex_home, cwd, ctx.base_env, _build_child_extra_env(ctx, profile=profile)
    )

    if action == "list":
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if isinstance(args.get("cursor"), str) and args["cursor"]:
            params["cursor"] = args["cursor"]
        if isinstance(args.get("search_term"), str) and args["search_term"]:
            params["searchTerm"] = args["search_term"]
        if "archived" in args:
            params["archived"] = bool(args["archived"])
        if args.get("cwd"):
            params["cwd"] = str(cwd)
        resp = await proc.request("thread/list", params, timeout=30.0)
        return {
            "action": "list",
            "context_profile": profile,
            "threads": resp.get("data", []),
            "next_cursor": resp.get("nextCursor"),
        }

    thread_id = args.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise PolicyError("invalid_arguments", f"'thread_id' is required for action='{action}'")

    if action == "read":
        explicit_include_turns = _parse_optional_bool(args.get("include_turns"), "include_turns")
        include_turns = True if explicit_include_turns is None else explicit_include_turns
        turns_omitted_ephemeral = False
        try:
            resp = await proc.request(
                "thread/read",
                {"threadId": thread_id, "includeTurns": include_turns},
                timeout=30.0,
            )
        except AppServerError as exc:
            if (
                include_turns
                and explicit_include_turns is not True
                and _is_ephemeral_include_turns_error(exc)
            ):
                resp = await proc.request(
                    "thread/read",
                    {"threadId": thread_id, "includeTurns": False},
                    timeout=30.0,
                )
                turns_omitted_ephemeral = True
            else:
                raise
        out: dict[str, Any] = {
            "action": "read",
            "context_profile": profile,
            "thread": resp.get("thread", resp),
        }
        if turns_omitted_ephemeral:
            out["turns_omitted_ephemeral"] = True
        return out

    if action == "delete":
        if ctx.pool.has_active_thread(thread_id) or proc.has_active_collector(thread_id):
            raise PolicyError(
                "thread_busy",
                f"Cannot delete thread '{thread_id}' while an active turn is in progress",
            )
        resp = await proc.request("thread/delete", {"threadId": thread_id}, timeout=30.0)
        proc.forget_thread_state(thread_id)
        return {"action": "delete", "context_profile": profile, "thread_id": thread_id, "deleted": True, "result": resp}

    if ctx.pool.has_active_thread(thread_id) or proc.has_active_collector(thread_id):
        raise PolicyError(
            "thread_busy",
            f"Cannot archive thread '{thread_id}' while an active turn is in progress",
        )
    resp = await proc.request("thread/archive", {"threadId": thread_id}, timeout=30.0)
    proc.forget_thread_state(thread_id)
    return {"action": "archive", "context_profile": profile, "thread_id": thread_id, "result": resp}


async def handle_icodex_job_status(ctx: RuntimeContext, args: dict[str, Any]) -> dict[str, Any]:
    job_id = args.get("job_id")
    if isinstance(job_id, str) and job_id:
        job = ctx.jobs.get(job_id)
        if job is None:
            raise PolicyError("job_not_found", f"Unknown job_id: {job_id}")
        return job.to_snapshot(include_result=True)
    return {
        "active_count": ctx.jobs.active_count(),
        "jobs": ctx.jobs.list_jobs(),
    }


async def handle_icodex_job_wait(
    ctx: RuntimeContext,
    args: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
) -> dict[str, Any]:
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise PolicyError("invalid_arguments", "'job_id' is required")
    timeout_seconds, timeout_clamped = _resolve_wait_timeout(
        ctx, args.get("timeout_seconds"), 60.0
    )
    res = await ctx.jobs.wait_job(
        job_id,
        timeout_seconds=timeout_seconds,
        timeout_clamped=timeout_clamped,
        progress_sender=progress_sender,
        log_sender=log_sender,
    )
    if res is None:
        raise PolicyError("job_not_found", f"Unknown job_id: {job_id}")
    return res


async def handle_icodex_job_cancel(ctx: RuntimeContext, args: dict[str, Any]) -> dict[str, Any]:
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise PolicyError("invalid_arguments", "'job_id' is required")
    res = await ctx.jobs.cancel_job(job_id)
    if res is None:
        raise PolicyError("job_not_found", f"Unknown job_id: {job_id}")
    return res


async def handle_icodex_job_steer(ctx: RuntimeContext, args: dict[str, Any]) -> dict[str, Any]:
    job_id = args.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise PolicyError("invalid_arguments", "'job_id' is required")
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise PolicyError("invalid_arguments", "'prompt' must be a non-empty string")
    job = ctx.jobs.get(job_id)
    if job is None:
        raise PolicyError("job_not_found", f"Unknown job_id: {job_id}")
    if job.status != "running" or job.done_event.is_set():
        raise PolicyError(
            "job_not_running",
            f"Job '{job_id}' is not running (status={job.status})",
        )
    if not job.started_event.is_set():
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(job.started_event.wait()), timeout=2.0)
    if job.status != "running" or job.done_event.is_set():
        raise PolicyError(
            "job_not_running",
            f"Job '{job_id}' is not running (status={job.status})",
        )
    if job.steer_hook is None:
        raise PolicyError(
            "job_not_steerable",
            f"Job '{job_id}' (kind={job.kind}) does not support turn/steer",
        )
    job_cwd = Path(str(job.metadata.get("cwd") or ctx.startup_cwd))
    image_inputs = ctx.security.validate_images(args.get("images"), job_cwd)
    user_input: list[dict[str, Any]] = [{"type": "text", "text": prompt}, *image_inputs]
    resp = await job.steer_hook(user_input)
    return {
        "status": "steered",
        "job_id": job.job_id,
        "thread_id": job.thread_id,
        "turn_id": resp.get("turnId") or job.turn_id,
        "job_status": job.status,
    }


def _detect_codex_version(codex_bin: Path) -> str | None:
    if not codex_bin.is_file() or not os.access(codex_bin, os.X_OK):
        return None
    try:
        proc = subprocess.run(
            [str(codex_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return None


async def handle_icodex_status(ctx: RuntimeContext, _args: dict[str, Any]) -> dict[str, Any]:
    version_file = ctx.icodex_root / "VERSION"
    icodex_version = (
        version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "dev"
    )
    auth_file = ctx.shared_dir / "auth.json"
    codex_version = await asyncio.to_thread(_detect_codex_version, ctx.codex_bin)
    return {
        "server_name": "icodex-mcp",
        "server_version": __version__,
        "icodex_version": icodex_version,
        "codex_bin": str(ctx.codex_bin),
        "codex_bin_executable": ctx.codex_bin.is_file() and os.access(ctx.codex_bin, os.X_OK),
        "codex_version": codex_version,
        "transport": ctx.transport,
        "policy": {
            "default_sandbox": ctx.security.default_sandbox,
            "max_sandbox": ctx.security.max_sandbox,
            "default_context": ctx.security.default_context,
            "allowed_roots": [str(r) for r in ctx.security.allowed_roots],
            "current_depth": ctx.security.current_depth,
            "max_depth": ctx.security.max_depth,
            "default_timeout_seconds": ctx.default_timeout,
            "max_wait_timeout_seconds": ctx.max_wait_timeout,
            "heartbeat_interval_seconds": ctx.jobs.heartbeat_interval,
        },
        "auth": {
            "auth_json_present": auth_file.is_file(),
            "openai_api_key_set": bool(ctx.base_env.get("OPENAI_API_KEY")),
            "pii_proxy_active": bool(ctx.base_env.get("ICODEX_APP_SERVER_OPENAI_BASE_URL")),
        },
        "iwiki": iwiki_config_summary(ctx.base_env, ctx.startup_cwd),
        "search": search_config_summary(ctx.base_env),
        "router_presets": list_router_presets(ctx.shared_dir, ctx.base_env),
        "pooled_app_servers": ctx.pool.stats(),
        "jobs": {
            "active_count": ctx.jobs.active_count(),
            "tracked_count": len(ctx.jobs.list_jobs()),
            "max_jobs": ctx.jobs.max_jobs,
            "max_concurrent_runs": ctx.jobs.max_concurrent_runs,
        },
    }


async def dispatch_tool(
    ctx: RuntimeContext,
    name: str,
    arguments: dict[str, Any],
    *,
    progress_sender: ProgressSender | None = None,
    log_sender: LogSender | None = None,
    on_register_cancel: Callable[[CancelHook], None] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Execute one named tool and return (payload, is_error)."""
    try:
        if name == "icodex_run":
            res = await handle_icodex_run(
                ctx,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
                on_register_cancel=on_register_cancel,
            )
            return res, res.get("status") == "failed"
        if name == "icodex_exec_command":
            res = await handle_icodex_exec_command(
                ctx,
                arguments,
                on_register_cancel=on_register_cancel,
            )
            return res, False
        if name == "icodex_review":
            res = await handle_icodex_review(
                ctx,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
                on_register_cancel=on_register_cancel,
            )
            return res, res.get("status") == "failed"
        if name == "icodex_run_task":
            res = await handle_icodex_run_task(
                ctx,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
                on_register_cancel=on_register_cancel,
            )
            return res, res.get("status") == "failed"
        if name == "icodex_orchestrate":
            res = await handle_icodex_orchestrate(
                ctx,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
                on_register_cancel=on_register_cancel,
            )
            return res, res.get("status") == "failed"
        if name == "icodex_list_models":
            return await handle_icodex_list_models(ctx, arguments), False
        if name == "icodex_threads":
            return await handle_icodex_threads(ctx, arguments), False
        if name == "icodex_job_status":
            return await handle_icodex_job_status(ctx, arguments), False
        if name == "icodex_job_wait":
            res = await handle_icodex_job_wait(
                ctx,
                arguments,
                progress_sender=progress_sender,
                log_sender=log_sender,
            )
            return res, res.get("status") == "failed"
        if name == "icodex_job_cancel":
            return await handle_icodex_job_cancel(ctx, arguments), False
        if name == "icodex_job_steer":
            return await handle_icodex_job_steer(ctx, arguments), False
        if name == "icodex_status":
            return await handle_icodex_status(ctx, arguments), False
        return {"error": {"code": "unknown_tool", "message": f"Unknown tool: {name}"}}, True
    except PolicyError as exc:
        return {"error": {"code": exc.code, "message": ctx.redact(exc.message)}}, True
    except AppServerError as exc:
        return {"error": {"code": exc.code, "message": ctx.redact(exc.message)}}, True
    except Exception as exc:
        return {
            "error": {
                "code": type(exc).__name__,
                "message": ctx.redact(str(exc)),
            }
        }, True
