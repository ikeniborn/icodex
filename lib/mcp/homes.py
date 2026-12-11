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
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import toml_lite
from .security import PolicyError

_PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TEMPLATE_MANAGED_KEYS = ("model", "model_provider", "model_reasoning_effort", "web_search")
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


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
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
) -> Path:
    """Prepare an opt-in project-context CODEX_HOME serialized with flock.

    Lives under $ICODEX_HOMES_DIR/_mcp/project/<name>-<hash>/ so it never
    clobbers a live interactive session's approval_policy/rules/caveman state,
    never auto-creates .iwiki.toml in target cwd, suppresses caveman & prompt.rules
    conflicts, and stays outside /tmp so Linux bwrap sandboxing works cleanly.
    """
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

        # Sync config.toml from shared template while preserving any existing [projects.*] trust blocks
        config_path = home_dir / "config.toml"
        template_path = shared_dir / "config.toml"
        existing_trust_blocks: list[str] = []
        if config_path.is_file():
            existing_text = config_path.read_text(encoding="utf-8")
            cur_header: str | None = None
            cur_lines: list[str] = []
            for line in existing_text.splitlines():
                if re.match(r"^\s*\[", line):
                    if cur_header is not None:
                        existing_trust_blocks.append("\n".join(cur_lines))
                    if re.match(r'^\s*\[projects\.', line):
                        cur_header = line.strip()
                        cur_lines = [line]
                    else:
                        cur_header = None
                        cur_lines = []
                elif cur_header is not None:
                    cur_lines.append(line)
            if cur_header is not None:
                existing_trust_blocks.append("\n".join(cur_lines))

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
    )
