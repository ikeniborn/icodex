#!/usr/bin/env python3
"""CLI entrypoint for `icodex --mcp-server` (pure Python 3.10+ stdlib)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import os
import secrets
import shutil
import signal
import sys
from pathlib import Path

# Support direct execution (`python3 icodex-mcp/server.py`) by adding icodex-mcp/ to sys.path
_MCP_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _MCP_DIR.parent
if str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from version import __version__
from app_server_client import AppServerPool
from jobs import JobManager
from protocol import MCPProtocol
from security import (
    CONTEXT_PROFILES,
    SANDBOX_MODES,
    SecurityConfig,
    is_loopback_host,
    parse_allowed_roots,
)
from tools import RuntimeContext
from transport_http import StreamableHttpTransport
from transport_stdio import StdioTransport


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="icodex --mcp-server",
        description="Local MCP server providing CLI access to icodex (Codex App Server + wrapper orchestration).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.environ.get("ICODEX_MCP_TRANSPORT", "stdio"),
        help="MCP transport: stdio (default) or loopback-only Streamable HTTP.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("ICODEX_MCP_HOST", "127.0.0.1"),
        help="HTTP bind host (loopback only: 127.0.0.1, ::1, localhost).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_int("ICODEX_MCP_PORT", 8765),
        help="HTTP bind port (default 8765; use 0 for an ephemeral port).",
    )
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("ICODEX_MCP_AUTH_TOKEN", ""),
        help="Bearer token for HTTP transport (auto-generated if omitted).",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        help="Additional allowed Origin header for HTTP transport (repeatable).",
    )
    parser.add_argument(
        "--max-sandbox",
        choices=SANDBOX_MODES,
        default=os.environ.get("ICODEX_MCP_MAX_SANDBOX", "workspace-write"),
        help="Maximum permitted sandbox level (default: workspace-write).",
    )
    parser.add_argument(
        "--default-sandbox",
        choices=SANDBOX_MODES,
        default=os.environ.get("ICODEX_MCP_DEFAULT_SANDBOX", "read-only"),
        help="Default sandbox level when omitted by caller (default: read-only).",
    )
    parser.add_argument(
        "--default-context",
        choices=CONTEXT_PROFILES,
        default=os.environ.get("ICODEX_MCP_DEFAULT_CONTEXT", "minimal"),
        help="Default CODEX_HOME context profile: minimal (default) or project.",
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        help="Restrict target cwd and writable_roots to this directory subtree (repeatable).",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=_env_int("ICODEX_MCP_MAX_DEPTH", 2),
        help="Maximum nested ICODEX_MCP_DEPTH before refusing execution (default: 2).",
    )
    parser.add_argument(
        "--default-timeout",
        type=float,
        default=_env_float("ICODEX_MCP_DEFAULT_TIMEOUT", 120.0),
        help="Default sync timeout in seconds before auto-promoting to async job_id (default: 120).",
    )
    parser.add_argument(
        "--max-wait-timeout",
        type=float,
        default=_env_float("ICODEX_MCP_MAX_WAIT_TIMEOUT", 150.0),
        help="Maximum allowed per-call sync/wait timeout in seconds; higher values are soft-clamped (default: 150).",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=_env_float("ICODEX_MCP_HEARTBEAT_INTERVAL", 10.0),
        help="Periodic MCP progress heartbeat interval in seconds during waits (default: 10; 0 disables).",
    )
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=_env_int("ICODEX_MCP_MAX_JOBS", 32),
        help="Maximum retained jobs in memory (default: 32).",
    )
    parser.add_argument(
        "--max-concurrent-runs",
        type=int,
        default=_env_int("ICODEX_MCP_MAX_CONCURRENT_RUNS", 4),
        help="Maximum concurrent active executions (default: 4).",
    )
    parser.add_argument(
        "--idle-ttl",
        type=float,
        default=_env_float("ICODEX_MCP_IDLE_TTL", 600.0),
        help="Idle seconds before evicting unused pooled codex app-server processes (default: 600).",
    )
    parser.add_argument(
        "--codex-bin",
        default=os.environ.get("ICODEX_BIN", ""),
        help="Path to the isolated codex binary (defaults to $ICODEX_BIN).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"icodex-mcp {__version__}",
    )
    return parser


def _parse_origins(cli_origins: list[str], env_value: str | None) -> tuple[str, ...]:
    items: list[str] = []
    if env_value:
        for tok in env_value.split(","):
            tok = tok.strip()
            if tok:
                items.append(tok)
    for tok in cli_origins:
        tok = tok.strip()
        if tok and tok not in items:
            items.append(tok)
    return tuple(items)


async def _run_server(args: argparse.Namespace) -> int:
    icodex_root = Path(os.environ.get("ICODEX_ROOT", str(_REPO_ROOT))).resolve()
    shared_dir = Path(
        os.environ.get("ICODEX_SHARED_DIR", str(icodex_root / ".codex-isolated"))
    ).resolve()
    homes_dir = Path(
        os.environ.get("ICODEX_HOMES_DIR", str(icodex_root / ".codex-homes"))
    ).resolve()
    codex_bin = Path(
        args.codex_bin or str(shared_dir / "bin" / "codex")
    ).resolve()

    if args.transport == "http" and not is_loopback_host(args.host):
        sys.stderr.write(
            f"[icodex-mcp] ERROR: --host '{args.host}' must be loopback (127.0.0.1, ::1, or localhost)\n"
        )
        return 2

    auth_token = args.auth_token
    if args.transport == "http" and not auth_token:
        auth_token = secrets.token_urlsafe(32)
        sys.stderr.write(
            f"[icodex-mcp] Generated ephemeral Bearer token for HTTP transport: {auth_token}\n"
        )
        sys.stderr.flush()

    allowed_roots = parse_allowed_roots(
        args.allowed_root, os.environ.get("ICODEX_MCP_ALLOWED_ROOTS")
    )
    allowed_origins = _parse_origins(
        args.allowed_origin, os.environ.get("ICODEX_MCP_ALLOWED_ORIGINS")
    )
    current_depth = _env_int("ICODEX_MCP_DEPTH", 0)

    try:
        security = SecurityConfig(
            default_sandbox=args.default_sandbox,
            max_sandbox=args.max_sandbox,
            default_context=args.default_context,
            allowed_roots=allowed_roots,
            max_depth=args.max_depth,
            current_depth=current_depth,
            allowed_origins=allowed_origins,
            auth_token=auth_token,
        )
    except ValueError as exc:
        sys.stderr.write(f"[icodex-mcp] ERROR: {exc}\n")
        return 2

    if not math.isfinite(args.default_timeout) or args.default_timeout <= 0:
        sys.stderr.write("[icodex-mcp] ERROR: --default-timeout must be a positive finite number\n")
        return 2
    if not math.isfinite(args.max_wait_timeout) or args.max_wait_timeout <= 0:
        sys.stderr.write("[icodex-mcp] ERROR: --max-wait-timeout must be a positive finite number\n")
        return 2
    if not math.isfinite(args.heartbeat_interval) or args.heartbeat_interval < 0:
        sys.stderr.write("[icodex-mcp] ERROR: --heartbeat-interval must be a non-negative finite number\n")
        return 2

    if sys.platform == "linux" and not args.codex_bin and not shutil.which("bwrap"):
        helper = codex_bin.parent / "codex-resources" / "bwrap"
        if not (helper.is_file() and os.access(helper, os.X_OK)):
            sys.stderr.write(
                "[icodex-mcp] WARNING: bwrap missing. Run icodex --install to repair "
                "the Linux sandbox, then restart the MCP server.\n"
            )

    pool = AppServerPool(codex_bin, idle_ttl=args.idle_ttl)
    jobs = JobManager(
        max_jobs=args.max_jobs,
        max_concurrent_runs=args.max_concurrent_runs,
        heartbeat_interval=args.heartbeat_interval,
    )
    ctx = RuntimeContext(
        icodex_root=icodex_root,
        shared_dir=shared_dir,
        homes_dir=homes_dir,
        codex_bin=codex_bin,
        startup_cwd=Path.cwd().resolve(),
        security=security,
        pool=pool,
        jobs=jobs,
        base_env=dict(os.environ),
        default_timeout=args.default_timeout,
        max_wait_timeout=args.max_wait_timeout,
        transport=args.transport,
    )
    protocol = MCPProtocol(ctx)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    pool.start_reaper()
    try:
        if args.transport == "http":
            transport = StreamableHttpTransport(
                protocol,
                host=args.host,
                port=args.port,
                auth_token=auth_token,
                allowed_origins=allowed_origins,
            )
            await transport.serve_forever(stop_event=stop_event)
        else:
            transport_stdio = StdioTransport(protocol)
            await transport_stdio.serve_forever(stop_event=stop_event)
    finally:
        await jobs.shutdown_all()
        await pool.close_all()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_server(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
