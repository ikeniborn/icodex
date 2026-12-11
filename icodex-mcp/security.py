"""Security policies, sandbox ceilings, allowed roots, recursion guard, and HTTP validation."""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
SANDBOX_RANK = {
    "read-only": 0,
    "workspace-write": 1,
    "danger-full-access": 2,
}

CONTEXT_PROFILES = ("minimal", "project")

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}

_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE),
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,})\b"),
    re.compile(r"((?:OPENAI_API_KEY|FRAMEWORK_WEBSEARCH_TOKEN|IWIKI_[A-Z0-9_]*(?:KEY|TOKEN|PASSWORD|SECRET)|ICODEX_[A-Z0-9_]*(?:KEY|TOKEN|PASSWORD|SECRET))=)\S+"),
]

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


class PolicyError(Exception):
    """Structured fail-closed policy violation."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SecurityConfig:
    default_sandbox: str = "read-only"
    max_sandbox: str = "workspace-write"
    default_context: str = "minimal"
    allowed_roots: tuple[Path, ...] = ()
    max_depth: int = 2
    current_depth: int = 0
    allowed_origins: tuple[str, ...] = ()
    auth_token: str = ""

    def __post_init__(self) -> None:
        if self.default_sandbox not in SANDBOX_RANK:
            raise ValueError(f"Invalid default_sandbox: {self.default_sandbox}")
        if self.max_sandbox not in SANDBOX_RANK:
            raise ValueError(f"Invalid max_sandbox: {self.max_sandbox}")
        if SANDBOX_RANK[self.default_sandbox] > SANDBOX_RANK[self.max_sandbox]:
            raise ValueError(
                f"default_sandbox ({self.default_sandbox}) exceeds max_sandbox ({self.max_sandbox})"
            )
        if self.default_context not in CONTEXT_PROFILES:
            raise ValueError(f"Invalid default_context: {self.default_context}")
        if self.max_depth < 1:
            raise ValueError("max_depth must be >= 1")
        if self.current_depth < 0:
            raise ValueError("current_depth must be >= 0")

    def resolve_sandbox(self, requested: str | None) -> str:
        mode = requested if requested is not None else self.default_sandbox
        if mode not in SANDBOX_RANK:
            raise PolicyError(
                "invalid_sandbox",
                f"Invalid sandbox '{mode}'; allowed: {', '.join(SANDBOX_MODES)}",
            )
        if SANDBOX_RANK[mode] > SANDBOX_RANK[self.max_sandbox]:
            raise PolicyError(
                "sandbox_ceiling_exceeded",
                f"Requested sandbox '{mode}' exceeds server ceiling '{self.max_sandbox}'. "
                f"Restart server with --max-sandbox {mode} to permit it.",
            )
        return mode

    def resolve_context_profile(self, requested: str | None) -> str:
        profile = requested if requested is not None else self.default_context
        if profile not in CONTEXT_PROFILES:
            raise PolicyError(
                "invalid_context_profile",
                f"Invalid context_profile '{profile}'; allowed: {', '.join(CONTEXT_PROFILES)}",
            )
        return profile

    def validate_cwd(self, cwd: str | Path | None, fallback: Path) -> Path:
        target = Path(cwd) if cwd is not None else fallback
        if not target.is_absolute():
            target = fallback / target
        try:
            resolved = target.resolve(strict=True)
        except OSError as exc:
            raise PolicyError("invalid_cwd", f"Working directory does not exist: {target}") from exc
        if not resolved.is_dir():
            raise PolicyError("invalid_cwd", f"Working directory is not a directory: {resolved}")
        if self.allowed_roots:
            if not any(_is_within(resolved, root) for root in self.allowed_roots):
                allowed_str = ", ".join(str(r) for r in self.allowed_roots)
                raise PolicyError(
                    "cwd_outside_allowed_roots",
                    f"Working directory '{resolved}' is outside allowed roots: {allowed_str}",
                )
        return resolved

    def validate_writable_roots(self, roots: list[str] | None, cwd: Path) -> list[str]:
        if not roots:
            return []
        validated: list[str] = []
        for raw in roots:
            p = Path(raw)
            if not p.is_absolute():
                p = cwd / p
            try:
                resolved = p.resolve(strict=False)
            except OSError as exc:
                raise PolicyError("invalid_writable_root", f"Invalid writable root: {raw}") from exc
            if self.allowed_roots and not any(_is_within(resolved, root) for root in self.allowed_roots):
                raise PolicyError(
                    "writable_root_outside_allowed_roots",
                    f"Writable root '{resolved}' is outside allowed roots",
                )
            validated.append(str(resolved))
        return validated

    def validate_images(self, images: Any, cwd: Path) -> list[dict[str, str]]:
        """Validate multimodal image inputs (local files or http(s)/data:image URLs).

        Returns Codex App Server v2 UserInput dicts (`localImage` or `image`).
        Local image paths are strictly resolved with symlink-safe allowed_roots enforcement.
        """
        if images is None:
            return []
        if not isinstance(images, list):
            raise PolicyError("invalid_arguments", "'images' must be an array of file paths or URLs")
        items: list[dict[str, str]] = []
        for raw in images:
            if not isinstance(raw, str) or not raw.strip():
                raise PolicyError("invalid_arguments", "Each item in 'images' must be a non-empty string")
            if any(ch in raw for ch in ("\x00", "\r", "\n")):
                raise PolicyError("invalid_image", "Image path or URL must not contain control characters")
            low = raw.lower()
            if low.startswith(("https://", "http://")):
                try:
                    parsed = urlparse(raw)
                    _ = parsed.port
                except ValueError as exc:
                    raise PolicyError("invalid_image", f"Invalid image URL: '{raw}'") from exc
                if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                    raise PolicyError("invalid_image", f"Invalid image URL: '{raw}'")
                items.append({"type": "image", "url": raw})
                continue
            if low.startswith("data:"):
                if not low.startswith("data:image/") or "," not in raw:
                    raise PolicyError(
                        "invalid_image",
                        "Data URL images must start with 'data:image/' and contain a comma separator",
                    )
                header, payload = raw.split(",", 1)
                subtype = header[len("data:image/") :].split(";", 1)[0].strip()
                if not subtype or not payload.strip():
                    raise PolicyError(
                        "invalid_image",
                        "Data URL images must include a non-empty image subtype and data payload",
                    )
                items.append({"type": "image", "url": raw})
                continue
            if _URL_SCHEME_RE.match(raw):
                raise PolicyError("invalid_image", f"Unsupported image URL scheme: '{raw}'")

            p = Path(raw)
            if not p.is_absolute():
                p = cwd / p
            try:
                resolved = p.resolve(strict=True)
            except OSError as exc:
                raise PolicyError("invalid_image", f"Image file does not exist: '{raw}'") from exc
            if not resolved.is_file():
                raise PolicyError("invalid_image", f"Image path is not a regular file: '{resolved}'")
            if self.allowed_roots and not any(_is_within(resolved, root) for root in self.allowed_roots):
                allowed_str = ", ".join(str(r) for r in self.allowed_roots)
                raise PolicyError(
                    "image_outside_allowed_roots",
                    f"Image path '{resolved}' is outside allowed roots: {allowed_str}",
                )
            items.append({"type": "localImage", "path": str(resolved)})
        return items

    def check_recursion(self) -> None:
        if self.current_depth >= self.max_depth:
            raise PolicyError(
                "recursion_limit_exceeded",
                f"ICODEX_MCP_DEPTH ({self.current_depth}) reached ICODEX_MCP_MAX_DEPTH ({self.max_depth}); "
                "refusing nested invocation to prevent recursive MCP loops.",
            )

    def child_recursion_env(self) -> dict[str, str]:
        return {
            "ICODEX_MCP_DEPTH": str(self.current_depth + 1),
            "ICODEX_MCP_MAX_DEPTH": str(self.max_depth),
        }


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def build_sandbox_policy(
    sandbox_mode: str,
    cwd: Path,
    *,
    network_access: bool = False,
    writable_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Map SandboxMode string to Codex app-server v2 SandboxPolicy JSON object."""
    if sandbox_mode == "read-only":
        return {"type": "readOnly", "networkAccess": bool(network_access)}
    if sandbox_mode == "workspace-write":
        roots = [str(cwd)]
        if writable_roots:
            for item in writable_roots:
                if item not in roots:
                    roots.append(item)
        return {
            "type": "workspaceWrite",
            "writableRoots": roots,
            "networkAccess": bool(network_access),
        }
    if sandbox_mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    raise PolicyError("invalid_sandbox", f"Unsupported sandbox mode: {sandbox_mode}")


def is_loopback_host(host: str) -> bool:
    """Return True strictly for loopback addresses (127.0.0.0/8, ::1, localhost)."""
    h = host.strip().lower()
    if not h:
        return False
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_http_host_header(host_header: str | None) -> bool:
    """Ensure HTTP Host header points to loopback only (blocks DNS rebinding)."""
    if not host_header:
        return False
    raw = host_header.strip()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host = raw[1:end]
        rest = raw[end + 1 :]
        if rest and not re.match(r"^:[0-9]{1,5}$", rest):
            return False
    else:
        parts = raw.split(":")
        if len(parts) > 2:
            return False
        host = parts[0]
        if len(parts) == 2 and not re.match(r"^[0-9]{1,5}$", parts[1]):
            return False
    return is_loopback_host(host)


def validate_http_origin(origin_header: str | None, allowed_origins: tuple[str, ...] = ()) -> bool:
    """Validate Origin header on HTTP requests.

    Non-browser CLI harnesses omit Origin (allowed when Bearer token is valid).
    When Origin is present, it must either be explicitly allowlisted or be a
    loopback http(s) origin.
    """
    if origin_header is None or origin_header.strip() == "":
        return True
    origin = origin_header.strip()
    if origin in allowed_origins:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    return is_loopback_host(parsed.hostname)


def validate_bearer_token(auth_header: str | None, expected_token: str) -> bool:
    """Constant-time validation of Authorization: Bearer <token>."""
    if not expected_token or not auth_header:
        return False
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    supplied = parts[1].strip()
    if not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8"))


def parse_allowed_roots(cli_roots: list[str] | None, env_value: str | None) -> tuple[Path, ...]:
    raw_items: list[str] = []
    if env_value:
        for item in env_value.split(os.pathsep):
            item = item.strip()
            if item:
                raw_items.append(item)
    if cli_roots:
        for item in cli_roots:
            item = item.strip()
            if item:
                raw_items.append(item)
    resolved: list[Path] = []
    for item in raw_items:
        p = Path(item).expanduser().resolve(strict=False)
        if p not in resolved:
            resolved.append(p)
    return tuple(resolved)


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact tokens, API keys, and configured secret strings from diagnostics."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: f"{m.group(1)}[REDACTED]" if m.lastindex else "[REDACTED]", out)
    return out
