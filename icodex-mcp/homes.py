"""CODEX_HOME preparation (minimal vs project) and router.toml preset resolution.

Critical Linux sandbox invariant:
CODEX_HOME MUST NOT live under /tmp because bubblewrap (bwrap) inside codex
fails with `bwrap: execvp codex-linux-sandbox: No such file or directory` when
CODEX_HOME is inside /tmp. All MCP homes live under $ICODEX_HOMES_DIR/_mcp/.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit

import toml_lite
from security import PolicyError

_PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEMPLATE_MANAGED_KEYS = ("model", "model_provider", "model_reasoning_effort", "web_search")
SEARCH_MODES = ("inherit", "native", "framework", "disabled")
WEB_SEARCH_MODES = ("live", "cached", "disabled")
IWIKI_SERVER_NAMES = frozenset({"iwiki", "iwiki-local", "iwiki-remote"})
IWIKI_READ_ONLY_TOOLS = (
    "wiki_bind",
    "wiki_status",
    "wiki_list_domains",
    "wiki_list_pages",
    "wiki_read_page",
    "wiki_search",
    "wiki_related",
    "wiki_lint",
    "wiki_spec_search",
    "wiki_spec_context",
    "wiki_spec_resolve",
    "wiki_code_status",
    "wiki_code_search",
    "wiki_code_context",
    "wiki_list_domain_grants",
    "wiki_code_publish_inspect",
    "wiki_remediation_plan",
)
IWIKI_ADMIN_PROMPT_TOOLS = (
    "wiki_set_domain_grant",
    "wiki_revoke_domain_grant",
)


def _format_toml_key_segment(name: str) -> str:
    return name if re.match(r"^[A-Za-z0-9_-]+$", name) else toml_lite.format_toml_value(name)


def build_iwiki_approval_config(
    sandbox_mode: str,
    *,
    existing_tools: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build per-thread Codex MCP approval config for an explicitly enabled iwiki server.

    Under `approvalPolicy="never"`, codex-cli 0.176+ rejects unannotated MCP tools
    unless their effective approval mode is `"approve"`.
    - `sandbox="read-only"`: keeps `default_tools_approval_mode="auto"` (fail-closed for
      mutating/unknown unannotated tools), explicitly approves only read-only + session-bind
      tools, clamps any non-read-only tool already present in `config.toml` to `"prompt"`
      (preventing `config.toml` deep-merge bypasses), and forces domain-grant admin mutations
      to `"prompt"`.
    - `sandbox in ("workspace-write", "danger-full-access")`: sets
      `default_tools_approval_mode="approve"` so wiki read/write/index tools execute cleanly
      while keeping high-privilege domain-grant admin tools forced to `"prompt"`.
    """
    if sandbox_mode == "read-only":
        read_only_set = frozenset(IWIKI_READ_ONLY_TOOLS)
        tools_cfg: dict[str, dict[str, str]] = {
            name: {"approval_mode": "approve"} for name in IWIKI_READ_ONLY_TOOLS
        }
        if isinstance(existing_tools, Mapping):
            for raw_tool in existing_tools:
                tname = str(raw_tool)
                if tname and tname not in read_only_set:
                    tools_cfg[tname] = {"approval_mode": "prompt"}
        for admin_tool in IWIKI_ADMIN_PROMPT_TOOLS:
            tools_cfg[admin_tool] = {"approval_mode": "prompt"}
        return {
            "default_tools_approval_mode": "auto",
            "tools": tools_cfg,
        }
    return {
        "default_tools_approval_mode": "approve",
        "tools": {admin_tool: {"approval_mode": "prompt"} for admin_tool in IWIKI_ADMIN_PROMPT_TOOLS},
    }


def format_mcp_approval_cli_overrides(server_key: str, cfg: Mapping[str, Any]) -> list[str]:
    """Serialize `default_tools_approval_mode` and `tools.*.approval_mode` into `-c` flags."""
    args: list[str] = []
    default_mode = cfg.get("default_tools_approval_mode")
    if isinstance(default_mode, str) and default_mode:
        args.extend(
            [
                "-c",
                (
                    f"mcp_servers.{server_key}.default_tools_approval_mode="
                    f"{toml_lite.format_toml_value(default_mode)}"
                ),
            ]
        )
    tools_map = cfg.get("tools")
    if isinstance(tools_map, Mapping):
        for tool_name, tcfg in tools_map.items():
            if not isinstance(tcfg, Mapping):
                continue
            mode = tcfg.get("approval_mode")
            if isinstance(mode, str) and mode:
                tkey = _format_toml_key_segment(str(tool_name))
                args.extend(
                    [
                        "-c",
                        (
                            f"mcp_servers.{server_key}.tools.{tkey}.approval_mode="
                            f"{toml_lite.format_toml_value(mode)}"
                        ),
                    ]
                )
    return args


def build_iwiki_approval_cli_overrides(
    server_key: str,
    sandbox_mode: str,
    *,
    existing_tools: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return `-c key=val` overrides mirroring `build_iwiki_approval_config` for `codex exec`."""
    cfg = build_iwiki_approval_config(sandbox_mode, existing_tools=existing_tools)
    return format_mcp_approval_cli_overrides(server_key, cfg)

_IWIKI_REGION_START = "# icodex:iwiki:start"
_IWIKI_REGION_END = "# icodex:iwiki:end"
_IWIKI_REMOTE_SCOPE_START = "<!-- icodex:iwiki-remote-scope:start -->"
_IWIKI_REMOTE_SCOPE_END = "<!-- icodex:iwiki-remote-scope:end -->"
_IWIKI_STALE_HEADER_RE = re.compile(r"^\[mcp_servers\.iwiki(?:-(?:local|remote))?(?:\]|\.)")
_IWIKI_ENV_VARS = (
    "IWIKI_LLM_KEY",
    "IWIKI_DB_PASSWORD",
    "IWIKI_SYSTEM1_KEY",
    "IWIKI_CODE_GRAPH_MCP_TOKEN",
)
_IWIKI_SECRET_ENV_MAP = (
    ("ICODEX_IWIKI_LLM_KEY", "IWIKI_LLM_KEY"),
    ("ICODEX_IWIKI_DB_PASSWORD", "IWIKI_DB_PASSWORD"),
    ("ICODEX_IWIKI_SYSTEM1_KEY", "IWIKI_SYSTEM1_KEY"),
    ("ICODEX_IWIKI_REMOTE_TOKEN", "IWIKI_REMOTE_TOKEN"),
    ("ICODEX_IWIKI_CODE_GRAPH_MCP_TOKEN", "IWIKI_CODE_GRAPH_MCP_TOKEN"),
)
_IWIKI_OPTIONAL_VARS = (
    "EMBED_MODEL",
    "EMBED_DIMENSIONS",
    "TOP_K",
    "SCORE_THRESHOLD",
    "SEARCH_MODE",
    "RERANK_MODEL",
    "IDLE_TIMEOUT_SECONDS",
    "GRAPH_DEPTH",
    "SEED_TOP_K",
    "BFS_TOP_K",
    "SEED_THRESHOLD",
    "WRITE_SEED_THRESHOLD",
    "CHAT_MODEL",
    "SYSTEM1_SHADOW",
    "SYSTEM1_BASE_URL",
    "SYSTEM1_MODEL",
    "SYSTEM1_GUIDANCE",
    "SYSTEM1_SEARCH_BOOST",
    "SYSTEM1_MIN_CONFIDENCE",
    "SYSTEM1_ASSIGN_TYPE",
    "SYSTEM1_DECISION_LOG",
    "CHUNK_SIZE",
    "CHUNK_OVERLAP",
    "SUMMARY_MAX_CHARS",
    "CODE_GRAPH_ENABLED",
    "CODE_GRAPH_MAX_FILE_BYTES",
    "CODE_GRAPH_MAX_FILES",
    "CODE_GRAPH_AUTO_REBUILD",
    "CODE_GRAPH_MCP_URL",
)
_IWIKI_REMOTE_SCOPE_TEXT = """<!-- icodex:iwiki-remote-scope:start -->

## Remote iwiki project scope

Before the first wiki call, load `read`, `write`, `primary`, and optional `[specifications].mode` / `[code_graph].max_snapshot_age_seconds` from the project-root `.iwiki.toml`.
Preserve the exact spelling and letter case of every configured domain name (never lowercase or casefold).
Normalize only the scope representation (such as a scalar `write` into a list). Never pass raw TOML text, paths, `iwiki_id`, tokens, or other credentials.
Call `wiki_bind` with the exact normalized `read`, `write`, `primary`, and `project_policy` (when configured), and confirm `wiki_status` reports `binding_source: session` before reading or mutating wiki pages.
When `iwiki-local` is registered beside `iwiki-remote`, route Markdown, domain, and specification calls to `iwiki-remote` and local checkout code-graph calls (`wiki_code_index`, `wiki_code_status`, `wiki_code_search`, `wiki_code_context`) to `iwiki-local`.

<!-- icodex:iwiki-remote-scope:end -->"""
_PROVIDER_KEYS = (
    "name",
    "base_url",
    "env_key",
    "wire_api",
    "requires_openai_auth",
    "supports_websockets",
    "query_params",
    "http_headers",
    "env_http_headers",
)


@dataclass(frozen=True)
class RouterPreset:
    name: str
    model: str | None
    model_provider: str | None
    providers: dict[str, dict[str, Any]]
    search_mode: str | None = None

    def to_thread_config(self) -> dict[str, Any]:
        """Return inline config dict suitable for app-server thread/start `config`."""
        if not self.providers:
            return {}
        return {"model_providers": {pid: dict(cfg) for pid, cfg in self.providers.items()}}

    def to_cli_overrides(self) -> list[str]:
        """Return `-c key=val` flags suitable for `codex exec` fallback."""
        args: list[str] = []
        if self.model:
            args.extend(["-c", f"model={toml_lite.format_toml_value(self.model)}"])
        if self.model_provider:
            args.extend(["-c", f"model_provider={toml_lite.format_toml_value(self.model_provider)}"])
        for pid, pcfg in self.providers.items():
            for key, val in pcfg.items():
                args.extend(["-c", f"model_providers.{pid}.{key}={toml_lite.format_toml_value(val)}"])
        return args


@dataclass(frozen=True)
class SearchPolicy:
    """Resolved session-only web search policy (mirrors lib/search/search.sh)."""

    mode: str  # inherit | native | framework | disabled
    web_search: str | None = None  # live | cached | disabled | None
    framework_command: str | None = None
    framework_env: dict[str, str] | None = None

    def to_thread_config_patch(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Return (top_level_overrides, framework_search_mcp_entry_or_None)."""
        top: dict[str, Any] = {}
        if self.web_search is not None:
            top["web_search"] = self.web_search
        mcp_entry = None
        if self.mode == "framework" and self.framework_command:
            mcp_entry = {
                "enabled": True,
                "command": self.framework_command,
                "env_vars": ["FRAMEWORK_WEBSEARCH_URL", "FRAMEWORK_WEBSEARCH_TOKEN"],
                "default_tools_approval_mode": "approve",
            }
        return top, mcp_entry

    def to_cli_overrides(self) -> list[str]:
        """Return `-c key=val` overrides suitable for `codex exec` fallback."""
        args: list[str] = []
        if self.web_search is not None:
            args.extend(["-c", f"web_search={toml_lite.format_toml_value(self.web_search)}"])
        if self.mode == "framework" and self.framework_command:
            args.extend(
                [
                    "-c",
                    "mcp_servers.framework-search.enabled=true",
                    "-c",
                    f"mcp_servers.framework-search.command={toml_lite.format_toml_value(self.framework_command)}",
                    "-c",
                    'mcp_servers.framework-search.env_vars=["FRAMEWORK_WEBSEARCH_URL","FRAMEWORK_WEBSEARCH_TOKEN"]',
                    "-c",
                    'mcp_servers.framework-search.default_tools_approval_mode="approve"',
                ]
            )
        return args

    def extra_env(self) -> dict[str, str]:
        return dict(self.framework_env) if self.framework_env else {}


_DEFAULT_FILE_LOCK_TIMEOUT = 15.0


@contextlib.contextmanager
def _file_lock(lock_path: Path, *, timeout: float | None = None) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if timeout is None:
        raw_env = os.environ.get("ICODEX_MCP_HOME_LOCK_TIMEOUT")
        try:
            parsed = float(raw_env) if raw_env else _DEFAULT_FILE_LOCK_TIMEOUT
            effective_timeout = parsed if (math.isfinite(parsed) and parsed > 0) else _DEFAULT_FILE_LOCK_TIMEOUT
        except ValueError:
            effective_timeout = _DEFAULT_FILE_LOCK_TIMEOUT
    else:
        parsed = float(timeout)
        effective_timeout = parsed if (math.isfinite(parsed) and parsed > 0) else _DEFAULT_FILE_LOCK_TIMEOUT
    effective_timeout = max(0.05, effective_timeout)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + effective_timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PolicyError(
                        "home_lock_timeout",
                        f"Timed out after {effective_timeout:.2f}s waiting for CODEX_HOME lock: {lock_path}",
                    )
                time.sleep(min(0.05, max(0.005, remaining)))
        yield
    finally:
        try:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink():
        try:
            if os.readlink(link_path) == str(target):
                return
        except OSError:
            pass
        link_path.unlink(missing_ok=True)
    elif link_path.exists():
        if link_path.is_dir():
            shutil.rmtree(link_path)
        else:
            link_path.unlink()
    os.symlink(str(target), str(link_path))


def _write_if_changed(path: Path, content: str) -> None:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return
        except OSError:
            pass
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _extract_template_managed_settings(shared_config_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Extract top-level model settings and [model_providers.*] from shared config.toml."""
    if not shared_config_path.is_file():
        return {}, {}
    try:
        data = toml_lite.load_file(shared_config_path)
    except Exception:
        return {}, {}
    top: dict[str, Any] = {}
    for key in _TEMPLATE_MANAGED_KEYS:
        if key in data and not isinstance(data[key], dict):
            top[key] = data[key]
    providers: dict[str, dict[str, Any]] = {}
    raw_providers = data.get("model_providers")
    if isinstance(raw_providers, dict):
        for pid, pval in raw_providers.items():
            if isinstance(pval, dict):
                providers[pid] = dict(pval)
    return top, providers


def _render_minimal_config(shared_dir: Path, codex_bin: Path | None) -> str:
    top, providers = _extract_template_managed_settings(shared_dir / "config.toml")
    lines = [
        "# Auto-generated lightweight CODEX_HOME for icodex --mcp-server (minimal profile).",
        "# No AGENTS.md, hooks, plugins, skills, or nested MCP servers are loaded.",
        'sandbox_mode = "read-only"',
        'approval_policy = "never"',
    ]
    for key in _TEMPLATE_MANAGED_KEYS:
        if key in top:
            lines.append(f"{key} = {toml_lite.format_toml_value(top[key])}")
    lines.extend(
        [
            "",
            "[features]",
            "apps = false",
            "multi_agent = false",
        ]
    )
    for pid, pcfg in sorted(providers.items()):
        pid_key = pid if re.match(r"^[A-Za-z0-9_-]+$", pid) else toml_lite.format_toml_value(pid)
        lines.append("")
        lines.append(f"[model_providers.{pid_key}]")
        for k, v in pcfg.items():
            lines.append(f"{k} = {toml_lite.format_toml_value(v)}")
    if codex_bin is not None:
        lines.append("")
        lines.append("# Launcher binary read path for managed sandboxes if referenced.")
        lines.append(f"# codex_bin = {toml_lite.format_toml_value(str(codex_bin))}")
    return "\n".join(lines) + "\n"


def _resolve_git_root(cwd: Path) -> Path:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve(strict=False)
    except OSError:
        pass
    return cwd.resolve(strict=False)


def _strip_section_region(text: str, start_marker: str, end_marker: str) -> str:
    out: list[str] = []
    skip = False
    for line in text.splitlines():
        if line == start_marker:
            skip = True
            continue
        if line == end_marker:
            skip = False
            continue
        if not skip:
            out.append(line)
    return "\n".join(out) + ("\n" if out else "")


def _upsert_toml_toplevel_key(text: str, key: str, value_toml: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    done = False
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for line in lines:
        if not done and re.match(r"^\s*\[", line):
            out.append(f"{key} = {value_toml}")
            done = True
            out.append(line)
            continue
        if not done and key_re.match(line):
            out.append(f"{key} = {value_toml}")
            done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key} = {value_toml}")
    return "\n".join(out) + "\n"


def _ensure_project_trust_in_text(text: str, project_root: Path) -> str:
    escaped = str(project_root).replace("\\", "\\\\").replace('"', '\\"')
    header = f'[projects."{escaped}"]'
    if header in text:
        return text
    suffix = f'\n{header}\ntrust_level = "trusted"\n'
    return text.rstrip("\n") + "\n" + suffix


def _assert_not_in_tmp(path: Path) -> None:
    resolved = path.resolve(strict=False)
    if resolved == Path("/tmp") or Path("/tmp") in resolved.parents:
        raise PolicyError(
            "invalid_codex_home",
            f"MCP CODEX_HOME '{resolved}' must not reside under /tmp (breaks Linux bwrap sandbox).",
        )


def resolve_iwiki_child_env(env: Mapping[str, str]) -> dict[str, str]:
    """Map ICODEX_IWIKI_* secret wrappers to IWIKI_* for child processes (ambient IWIKI_* wins)."""
    out: dict[str, str] = {}
    for src_key, dst_key in _IWIKI_SECRET_ENV_MAP:
        if not env.get(dst_key) and env.get(src_key):
            out[dst_key] = env[src_key]
    return out


def _project_iwiki_uses_postgres(project_root: Path) -> bool:
    toml_path = project_root / ".iwiki.toml"
    if not toml_path.is_file():
        return False
    try:
        parsed = toml_lite.load_file(toml_path)
    except Exception:
        return False
    storage = parsed.get("storage")
    return isinstance(storage, dict) and storage.get("type") == "postgres"


def _strip_existing_iwiki_wiring(text: str) -> str:
    out: list[str] = []
    in_region = False
    in_stale = False
    for line in text.splitlines():
        if line == _IWIKI_REGION_START:
            in_region = True
            continue
        if line == _IWIKI_REGION_END:
            in_region = False
            continue
        if in_region:
            continue
        if _IWIKI_STALE_HEADER_RE.match(line):
            in_stale = True
            continue
        if line.startswith("["):
            in_stale = False
        if not in_stale:
            out.append(line)
    return "\n".join(out) + ("\n" if out else "")


def _render_iwiki_readonly_approval_toml(server_name: str) -> list[str]:
    """Render safe read-only MCP approval baseline for managed project-home iwiki blocks.

    Ensures headless runners that inherit config.toml directly (such as icodex_run_task /
    icodex_orchestrate under approval_policy="never", sandbox_mode="read-only") can call
    read-only iwiki tools while keeping mutating and admin tools fail-closed.
    """
    cfg = build_iwiki_approval_config("read-only")
    lines = [
        f'default_tools_approval_mode = {toml_lite.format_toml_value(cfg["default_tools_approval_mode"])}'
    ]
    for tool_name, tcfg in cfg["tools"].items():
        tkey = _format_toml_key_segment(tool_name)
        lines.append(f"[mcp_servers.{server_name}.tools.{tkey}]")
        lines.append(f'approval_mode = {toml_lite.format_toml_value(tcfg["approval_mode"])}')
    return lines


def _render_iwiki_wiring(
    project_root: Path,
    env: Mapping[str, str],
) -> tuple[str | None, bool, bool]:
    """Build managed iwiki MCP blocks mirroring lib/iwiki/iwiki.sh:ensure_iwiki_wiring.

    Returns (region_body_or_None, has_remote, has_local). Never creates .iwiki.toml.
    """
    remote_url = (env.get("ICODEX_IWIKI_REMOTE_URL") or "").strip()
    remote_token = env.get("ICODEX_IWIKI_REMOTE_TOKEN") or env.get("IWIKI_REMOTE_TOKEN") or ""
    remote_lines: list[str] = []
    if remote_url and remote_token:
        remote_lines = [
            "[mcp_servers.iwiki-remote]",
            f"url = {toml_lite.format_toml_value(remote_url)}",
            'bearer_token_env_var = "IWIKI_REMOTE_TOKEN"',
            *_render_iwiki_readonly_approval_toml("iwiki-remote"),
        ]

    cmd = env.get("ICODEX_IWIKI_COMMAND") or shutil.which("iwiki-mcp", path=env.get("PATH")) or ""
    base_dir = env.get("ICODEX_IWIKI_BASE_DIR") or ""
    llm_base_url = env.get("ICODEX_IWIKI_LLM_BASE_URL") or ""
    llm_key = env.get("ICODEX_IWIKI_LLM_KEY") or env.get("IWIKI_LLM_KEY") or ""
    db_password = env.get("ICODEX_IWIKI_DB_PASSWORD") or env.get("IWIKI_DB_PASSWORD") or ""
    uses_postgres = _project_iwiki_uses_postgres(project_root)

    local_ready = bool(cmd and llm_base_url and llm_key and str(project_root))
    if local_ready:
        if uses_postgres and not db_password:
            local_ready = False
        elif not uses_postgres and not base_dir:
            local_ready = False

    local_lines: list[str] = []
    if local_ready:
        server_name = "iwiki-local" if remote_lines else "iwiki"
        ro_lines = _render_iwiki_readonly_approval_toml(server_name)
        local_lines = [
            f"[mcp_servers.{server_name}]",
            f"command = {toml_lite.format_toml_value(cmd)}",
            f"env_vars = {toml_lite.format_toml_value(list(_IWIKI_ENV_VARS))}",
            ro_lines[0],
            f"[mcp_servers.{server_name}.env]",
        ]
        if base_dir:
            local_lines.append(f"IWIKI_BASE_DIR = {toml_lite.format_toml_value(base_dir)}")
        local_lines.append(f"IWIKI_LLM_BASE_URL = {toml_lite.format_toml_value(llm_base_url)}")
        local_lines.append(f"IWIKI_PROJECT_DIR = {toml_lite.format_toml_value(str(project_root))}")
        for name in _IWIKI_OPTIONAL_VARS:
            val = env.get(f"ICODEX_IWIKI_{name}")
            if val:
                local_lines.append(f"IWIKI_{name} = {toml_lite.format_toml_value(val)}")
        local_lines.extend(ro_lines[1:])

    blocks: list[str] = []
    if remote_lines:
        blocks.append("\n".join(remote_lines))
    if local_lines:
        blocks.append("\n".join(local_lines))
    if not blocks:
        return None, False, False
    return "\n".join(blocks), bool(remote_lines), bool(local_lines)


def iwiki_config_summary(env: Mapping[str, str], project_root: Path | None = None) -> dict[str, Any]:
    """Return non-secret diagnostics describing whether iwiki MCP servers can be wired."""
    remote_url = (env.get("ICODEX_IWIKI_REMOTE_URL") or "").strip()
    remote_token = bool(env.get("ICODEX_IWIKI_REMOTE_TOKEN") or env.get("IWIKI_REMOTE_TOKEN"))
    cmd = env.get("ICODEX_IWIKI_COMMAND") or shutil.which("iwiki-mcp", path=env.get("PATH")) or ""
    base_dir = bool(env.get("ICODEX_IWIKI_BASE_DIR"))
    llm_base_url = bool(env.get("ICODEX_IWIKI_LLM_BASE_URL"))
    llm_key = bool(env.get("ICODEX_IWIKI_LLM_KEY") or env.get("IWIKI_LLM_KEY"))
    db_password = bool(env.get("ICODEX_IWIKI_DB_PASSWORD") or env.get("IWIKI_DB_PASSWORD"))
    uses_postgres = _project_iwiki_uses_postgres(project_root) if project_root is not None else False
    local_ready = bool(cmd and llm_base_url and llm_key and (db_password if uses_postgres else base_dir))
    return {
        "remote_configured": bool(remote_url and remote_token),
        "local_configured": local_ready,
    }


def prepare_minimal_home(
    homes_dir: Path,
    shared_dir: Path,
    codex_bin: Path | None = None,
) -> Path:
    """Prepare the lightweight minimal CODEX_HOME under $ICODEX_HOMES_DIR/_mcp/minimal/."""
    home_dir = homes_dir / "_mcp" / "minimal"
    _assert_not_in_tmp(home_dir)
    lock_path = homes_dir / "_mcp" / "minimal.lock"
    with _file_lock(lock_path):
        home_dir.mkdir(parents=True, exist_ok=True)
        auth_src = shared_dir / "auth.json"
        if auth_src.exists() or auth_src.is_symlink():
            _ensure_symlink(home_dir / "auth.json", auth_src)
        rules_no_prompt = shared_dir / "rules-no-prompt"
        if rules_no_prompt.is_dir():
            _ensure_symlink(home_dir / "rules", rules_no_prompt)
        # Ensure heavy files/dirs from any prior layout are never present in minimal home
        for unwanted in ("AGENTS.md", "hooks.json", "hooks", "plugins", "skills", "agents", "profiles"):
            p = home_dir / unwanted
            if p.is_symlink() or p.is_file():
                p.unlink(missing_ok=True)
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        config_text = _render_minimal_config(shared_dir, codex_bin)
        _write_if_changed(home_dir / "config.toml", config_text)
    return home_dir


def prepare_project_home(
    homes_dir: Path,
    shared_dir: Path,
    cwd: Path,
    codex_bin: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Prepare an opt-in project-context CODEX_HOME serialized with flock.

    Lives under $ICODEX_HOMES_DIR/_mcp/project/<name>-<hash>/ so it never
    clobbers a live interactive session's approval_policy/rules/caveman state,
    never auto-creates .iwiki.toml in target cwd, suppresses caveman & prompt.rules
    conflicts, wires iwiki-remote/iwiki-local when ICODEX_IWIKI_* is configured,
    and stays outside /tmp so Linux bwrap sandboxing works cleanly.
    """
    eff_env: Mapping[str, str] = env if env is not None else {}
    project_root = _resolve_git_root(cwd)
    digest = hashlib.sha256(str(project_root).encode("utf-8")).hexdigest()[:12]
    home_id = f"{project_root.name or 'root'}-{digest}"
    home_dir = homes_dir / "_mcp" / "project" / home_id
    _assert_not_in_tmp(home_dir)
    lock_path = homes_dir / "_mcp" / "project" / f"{home_id}.lock"
    with _file_lock(lock_path):
        home_dir.mkdir(parents=True, exist_ok=True)
        for name in ("plugins", "profiles", "hooks", "hooks.json", "auth.json", "skills", "agents"):
            src = shared_dir / name
            if src.exists() or src.is_symlink():
                _ensure_symlink(home_dir / name, src)
        # Always wire rules-no-prompt so approvalPolicy="never" never hits prompt.rules conflicts
        rules_src = shared_dir / "rules-no-prompt"
        if not rules_src.is_dir():
            rules_src = shared_dir / "rules"
        if rules_src.is_dir():
            _ensure_symlink(home_dir / "rules", rules_src)

        # Symlink an ALREADY-EXISTING project .iwiki.toml without ever auto-creating one in cwd.
        project_iwiki_toml = project_root / ".iwiki.toml"
        home_iwiki_link = home_dir / ".iwiki.toml"
        if project_iwiki_toml.is_file():
            _ensure_symlink(home_iwiki_link, project_iwiki_toml)
        elif home_iwiki_link.is_symlink() or home_iwiki_link.exists():
            home_iwiki_link.unlink(missing_ok=True)

        # Sync config.toml from shared template while preserving any existing [projects.*] trust blocks
        config_path = home_dir / "config.toml"
        template_path = shared_dir / "config.toml"
        existing_trust_blocks: list[str] = []
        if config_path.is_file():
            existing_text = _strip_section_region(
                config_path.read_text(encoding="utf-8"),
                _IWIKI_REGION_START,
                _IWIKI_REGION_END,
            )
            cur_header: str | None = None
            cur_lines: list[str] = []
            for line in existing_text.splitlines():
                if re.match(r"^\s*\[", line):
                    if cur_header is not None:
                        existing_trust_blocks.append("\n".join(cur_lines).rstrip())
                    if re.match(r'^\s*\[projects\.', line):
                        cur_header = line.strip()
                        cur_lines = [line]
                    else:
                        cur_header = None
                        cur_lines = []
                elif cur_header is not None:
                    cur_lines.append(line)
            if cur_header is not None:
                existing_trust_blocks.append("\n".join(cur_lines).rstrip())

        if template_path.is_file():
            config_text = template_path.read_text(encoding="utf-8")
        elif config_path.is_file():
            config_text = config_path.read_text(encoding="utf-8")
        else:
            config_text = ""

        for block in existing_trust_blocks:
            first_line = block.splitlines()[0].strip()
            if first_line and first_line not in config_text:
                config_text = config_text.rstrip("\n") + "\n\n" + block + "\n"

        # Enforce non-interactive baseline (per-call sandboxPolicy overrides at turn level)
        config_text = _upsert_toml_toplevel_key(config_text, "sandbox_mode", '"read-only"')
        config_text = _upsert_toml_toplevel_key(config_text, "approval_policy", '"never"')
        config_text = _ensure_project_trust_in_text(config_text, project_root)
        if cwd.resolve(strict=False) != project_root:
            config_text = _ensure_project_trust_in_text(config_text, cwd.resolve(strict=False))

        # Wire [mcp_servers.iwiki-remote] and/or [mcp_servers.iwiki-local] from ICODEX_IWIKI_*
        # Always strip any prior managed iwiki region so unsetting ICODEX_IWIKI_* cleans it up;
        # strip unmarked legacy [mcp_servers.iwiki*] only when replacing with managed wiring
        # (mirroring lib/iwiki/iwiki.sh:ensure_iwiki_wiring).
        config_text = _strip_section_region(config_text, _IWIKI_REGION_START, _IWIKI_REGION_END)
        iwiki_body, has_remote_iwiki, _has_local_iwiki = _render_iwiki_wiring(project_root, eff_env)
        if iwiki_body:
            config_text = _strip_existing_iwiki_wiring(config_text)
            config_text = (
                config_text.rstrip("\n")
                + "\n\n"
                + f"{_IWIKI_REGION_START}\n{iwiki_body}\n{_IWIKI_REGION_END}\n"
            )
        _write_if_changed(config_path, config_text)

        # Sync shared AGENTS.md without caveman region (suppress caveman compression conflicts)
        shared_agents = shared_dir / "AGENTS.md"
        if shared_agents.is_file():
            agents_text = shared_agents.read_text(encoding="utf-8")
            agents_text = _strip_section_region(
                agents_text,
                "<!-- icodex:caveman:start -->",
                "<!-- icodex:caveman:end -->",
            )
            agents_text = _strip_section_region(
                agents_text,
                _IWIKI_REMOTE_SCOPE_START,
                _IWIKI_REMOTE_SCOPE_END,
            )
            if has_remote_iwiki:
                agents_text = agents_text.rstrip("\n") + "\n\n" + _IWIKI_REMOTE_SCOPE_TEXT + "\n"
            _write_if_changed(home_dir / "AGENTS.md", agents_text)
    return home_dir


def list_router_presets(shared_dir: Path, env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return metadata for all presets in router.toml without revealing any secret values."""
    router_file = shared_dir / "router.toml"
    if not router_file.is_file():
        return []
    try:
        parsed = toml_lite.load_file(router_file)
    except Exception:
        return []
    presets_table = parsed.get("presets")
    if not isinstance(presets_table, dict):
        return []
    items: list[dict[str, Any]] = []
    for name, raw in sorted(presets_table.items()):
        if not isinstance(raw, dict):
            continue
        model = raw.get("model") if isinstance(raw.get("model"), str) else None
        model_provider = raw.get("model_provider") if isinstance(raw.get("model_provider"), str) else None
        search_mode = raw.get("search_mode") if isinstance(raw.get("search_mode"), str) and raw.get("search_mode") else None
        providers_raw = raw.get("providers")
        env_keys: list[str] = []
        missing_env_keys: list[str] = []
        if isinstance(providers_raw, dict):
            for pval in providers_raw.values():
                if isinstance(pval, dict):
                    ek = pval.get("env_key")
                    if isinstance(ek, str) and ek:
                        if ek not in env_keys:
                            env_keys.append(ek)
                        if not env.get(ek) and ek not in missing_env_keys:
                            missing_env_keys.append(ek)
                    ehh = pval.get("env_http_headers")
                    if isinstance(ehh, dict):
                        for h_env in ehh.values():
                            if isinstance(h_env, str) and h_env:
                                if h_env not in env_keys:
                                    env_keys.append(h_env)
                                if not env.get(h_env) and h_env not in missing_env_keys:
                                    missing_env_keys.append(h_env)
        items.append(
            {
                "name": name,
                "model": model,
                "model_provider": model_provider,
                "search_mode": search_mode,
                "env_keys": env_keys,
                "ready": len(missing_env_keys) == 0,
                "missing_env_keys": missing_env_keys,
            }
        )
    return items


def resolve_router_preset(
    shared_dir: Path,
    preset_name: str,
    env: Mapping[str, str],
) -> RouterPreset:
    """Resolve one named preset from router.toml and verify required env_key variables."""
    if not _PRESET_NAME_RE.match(preset_name):
        raise PolicyError("invalid_router_preset", f"Invalid router preset name '{preset_name}'")
    router_file = shared_dir / "router.toml"
    if not router_file.is_file():
        raise PolicyError(
            "router_file_missing",
            f"Router presets file missing: {router_file} (see router.toml.example)",
        )
    parsed = toml_lite.load_file(router_file)
    presets_table = parsed.get("presets")
    if not isinstance(presets_table, dict) or preset_name not in presets_table:
        defined = sorted(presets_table.keys()) if isinstance(presets_table, dict) else []
        raise PolicyError(
            "unknown_router_preset",
            f"Unknown router preset '{preset_name}' (defined: {', '.join(defined) or 'none'})",
        )
    entry = presets_table[preset_name]
    if not isinstance(entry, dict):
        raise PolicyError("invalid_router_preset", f"Malformed preset table '{preset_name}'")

    model = entry.get("model") if isinstance(entry.get("model"), str) and entry.get("model") else None
    model_provider = (
        entry.get("model_provider")
        if isinstance(entry.get("model_provider"), str) and entry.get("model_provider")
        else None
    )
    search_mode = (
        entry.get("search_mode")
        if isinstance(entry.get("search_mode"), str) and entry.get("search_mode")
        else None
    )

    providers: dict[str, dict[str, Any]] = {}
    providers_raw = entry.get("providers")
    if isinstance(providers_raw, dict):
        for pid, pval in providers_raw.items():
            if not isinstance(pval, dict):
                continue
            filtered = {k: pval[k] for k in _PROVIDER_KEYS if k in pval}
            if filtered:
                providers[pid] = filtered

    # Fail closed if any provider's env_key or env_http_headers variable is unset in the environment
    for pid, pcfg in providers.items():
        ek = pcfg.get("env_key")
        if isinstance(ek, str) and ek and not env.get(ek):
            raise PolicyError(
                "missing_provider_env_key",
                f"Router preset '{preset_name}': provider '{pid}' requires environment variable {ek} to be set",
            )
        ehh = pcfg.get("env_http_headers")
        if isinstance(ehh, dict):
            for header_name, env_name in ehh.items():
                if isinstance(env_name, str) and env_name and not env.get(env_name):
                    raise PolicyError(
                        "missing_provider_env_key",
                        f"Router preset '{preset_name}': provider '{pid}' header '{header_name}' requires environment variable {env_name} to be set",
                    )

    return RouterPreset(
        name=preset_name,
        model=model,
        model_provider=model_provider,
        providers=providers,
        search_mode=search_mode,
    )


def _has_competing_framework_search(node: Any) -> bool:
    if isinstance(node, list):
        return any(_has_competing_framework_search(v) for v in node)
    if not isinstance(node, dict):
        return False
    servers = node.get("mcp_servers")
    if isinstance(servers, dict) and "framework-search" in servers:
        return True
    return any(_has_competing_framework_search(v) for v in node.values())


def _validate_framework_search_url(raw_url: str) -> None:
    try:
        parsed = urlsplit(raw_url)
        _ = parsed.port
    except ValueError as exc:
        raise PolicyError(
            "invalid_framework_search_config",
            "Framework search requires a valid HTTPS /v1/websearch endpoint",
        ) from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != "/v1/websearch"
    ):
        raise PolicyError(
            "invalid_framework_search_config",
            "Framework search requires a valid HTTPS /v1/websearch endpoint",
        )


def resolve_search_policy(
    codex_home: Path,
    env: Mapping[str, str],
    *,
    preset: RouterPreset | None = None,
    requested_search_mode: str | None = None,
    requested_web_search: str | None = None,
) -> SearchPolicy:
    """Resolve effective web search policy (pure Python 3.10 stdlib, zero tomllib).

    Precedence:
    1. Per-call `search_mode` / `web_search` overrides
    2. Router preset `search_mode` (when routed and set, including explicit 'inherit')
    3. `ICODEX_ROUTER_SEARCH_MODE` (when routed) or `ICODEX_SEARCH_MODE` (unrouted)
    4. Default 'inherit'
    """
    if requested_search_mode is not None:
        if not isinstance(requested_search_mode, str) or requested_search_mode not in SEARCH_MODES:
            raise PolicyError(
                "invalid_search_mode",
                f"Invalid search_mode '{requested_search_mode}'; allowed: {', '.join(SEARCH_MODES)}",
            )
    if requested_web_search is not None:
        if not isinstance(requested_web_search, str) or requested_web_search not in WEB_SEARCH_MODES:
            raise PolicyError(
                "invalid_arguments",
                f"Invalid web_search '{requested_web_search}'; allowed: {', '.join(WEB_SEARCH_MODES)}",
            )

    # Check explicit per-call conflict between search_mode and web_search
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

    if requested_search_mode is not None:
        mode = requested_search_mode
    elif requested_web_search is not None:
        # Caller explicitly overrode native web_search without requesting framework-search
        mode = "disabled" if requested_web_search == "disabled" else "native"
    elif preset is not None:
        mode = preset.search_mode if preset.search_mode else (env.get("ICODEX_ROUTER_SEARCH_MODE") or "inherit")
    else:
        mode = env.get("ICODEX_SEARCH_MODE") or "inherit"

    if mode not in SEARCH_MODES:
        raise PolicyError(
            "invalid_search_mode",
            f"Invalid launcher search mode '{mode}'; allowed: {', '.join(SEARCH_MODES)}",
        )

    if mode == "inherit":
        return SearchPolicy(mode="inherit", web_search=requested_web_search)

    # Non-inherit policy rejects competing [mcp_servers.framework-search] or default `profile` in config.toml
    config_file = codex_home / "config.toml"
    if config_file.is_file():
        try:
            parsed_cfg = toml_lite.load_file(config_file, strict=True)
        except Exception as exc:
            raise PolicyError(
                "search_config_conflict",
                f"Search configuration cannot be validated in {config_file}",
            ) from exc
        if _has_competing_framework_search(parsed_cfg) or parsed_cfg.get("profile"):
            raise PolicyError(
                "search_config_conflict",
                "Search configuration conflicts with launcher search mode (found framework-search or profile in config.toml)",
            )

    if mode == "disabled":
        return SearchPolicy(mode="disabled", web_search="disabled")

    if mode == "native":
        ws_val = requested_web_search if requested_web_search in ("live", "cached") else "live"
        return SearchPolicy(mode="native", web_search=ws_val)

    # mode == "framework"
    command = env.get("ICODEX_SEARCH_MCP_COMMAND") or ""
    api_url = env.get("ICODEX_SEARCH_API_URL") or ""
    env_key = env.get("ICODEX_SEARCH_API_ENV_KEY") or ""
    token = env.get(env_key, "") if _ENV_KEY_RE.match(env_key) else ""
    if (
        not _ENV_KEY_RE.match(env_key)
        or not token
        or not command.startswith("/")
        or not os.path.isfile(command)
        or not os.access(command, os.X_OK)
        or not api_url
    ):
        raise PolicyError(
            "invalid_framework_search_config",
            "Framework search requires executable ICODEX_SEARCH_MCP_COMMAND, valid ICODEX_SEARCH_API_URL, and populated ICODEX_SEARCH_API_ENV_KEY",
        )
    _validate_framework_search_url(api_url)
    return SearchPolicy(
        mode="framework",
        web_search="disabled",
        framework_command=command,
        framework_env={
            "FRAMEWORK_WEBSEARCH_URL": api_url,
            "FRAMEWORK_WEBSEARCH_TOKEN": token,
        },
    )


def search_config_summary(env: Mapping[str, str]) -> dict[str, Any]:
    """Return non-secret diagnostics for configured search policy."""
    command = env.get("ICODEX_SEARCH_MCP_COMMAND") or ""
    api_url = env.get("ICODEX_SEARCH_API_URL") or ""
    env_key = env.get("ICODEX_SEARCH_API_ENV_KEY") or ""
    token_set = bool(_ENV_KEY_RE.match(env_key) and env.get(env_key))
    url_ok = False
    if api_url:
        try:
            _validate_framework_search_url(api_url)
            url_ok = True
        except PolicyError:
            url_ok = False
    framework_ready = bool(
        command.startswith("/")
        and os.path.isfile(command)
        and os.access(command, os.X_OK)
        and url_ok
        and token_set
    )
    return {
        "search_mode": env.get("ICODEX_SEARCH_MODE") or "inherit",
        "router_search_mode": env.get("ICODEX_ROUTER_SEARCH_MODE") or "inherit",
        "framework_search_ready": framework_ready,
    }
