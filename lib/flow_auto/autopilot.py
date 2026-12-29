#!/usr/bin/env python3
"""
icodex Delivery Flow Autopilot Orchestrator (`--flow-auto` / `--auto`).

Deterministic persistent state machine + Codex App Server runner for autonomous
Delivery Flow execution up to DEV audit with HARD STOP before `04-prod`:

  Stage 00 (`00-research`, read-only)
    -> MANDATORY PAUSE (`awaiting_research_approval`, default ON) for user review
    -> User confirms (`--approve` / `--resume`)
    -> Sequential multi-task loop: for each Ti in plan:
         01-task -> 02-review -> 03-dev (DEV deploy + per-task acceptance)
    -> Integrated Pre-Prod DEV Audit (`05-audit`, optional 3-angle parallel read-only App Server fan-out)
       -> Critical/High or failed mandatory goal -> fix task (`01 -> 02 -> 03 -> 05`) within circuit breakers
       -> Audit Not Verified -> STOP & Escalate with checkpoint
       -> DEV Audit Passed:
            contour == DEV-only -> Closed (DEV)
            contour == PROD     -> Consolidated `PROD Ready` summary + HARD STOP (NEVER launches stage 04)

Invariants:
  - Manual `$flow-00..05` workflows are completely unaffected.
  - NO code path can launch stage `04` (`04-prod`).
  - Persistent state stored outside Git repos/worktrees under:
      <CODEX_HOME>/flow-auto/runs/<run_id>.json  (or ICODEX_FLOW_AUTO_DIR)
    with `0700`/`0600` permissions, `flock`, atomic replace, symlink refusal, and secret rejection.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
LIB_DIR = SCRIPT_DIR.parent
PROFILE_DIR = LIB_DIR / "profile"
if str(PROFILE_DIR) not in sys.path:
    sys.path.insert(0, str(PROFILE_DIR))

from app_server import AppServerClient, AppServerError, format_progress_notification  # noqa: E402

DEFAULT_MAX_TASK_FIX_ROUNDS = 3
DEFAULT_MAX_TOTAL_FIX_ROUNDS = 6
DEFAULT_MAX_REPEAT_BUG_COUNT = 2
DEFAULT_MAX_WALL_SECONDS = 14_400
DEFAULT_MAX_TOTAL_TOKENS = 5_000_000
DEFAULT_RESUME_TOKEN_HEADROOM = 2_500_000

# Data-backed presets (167 completed Delivery Flow DEV-cycle topics: mean 2.56M, Full p95 5.01M, max 8.91M)
TOKEN_BUDGET_PRESETS: dict[str, int] = {
    "economy": 3_000_000,
    "standard": 5_000_000,
    "extended": 10_000_000,
}
FIX_CYCLES_PRESETS: dict[str, tuple[int, int]] = {
    "strict": (1, 2),
    "standard": (3, 6),
    "extended": (5, 10),
}

VALID_ENTRY_STAGES = frozenset({"00", "01"})
VALID_BLOCKING_SEVERITIES = frozenset({"critical", "high"})
TERMINAL_RUN_STATUSES = frozenset({"prod_ready", "closed_dev", "aborted"})

HARD_ESCALATION_GATES = frozenset({
    "research blocked",
    "audit not verified",
    "dev audit not verified",
    "escalated",
    "conflict blocked",
    "hard ban blocked",
})
DEV_ACCEPTED_GATES = frozenset({
    "dev task accepted",
    "prod ready",
    "dev: success (audit pending)",
    "dev accepted",
})
DEV_FAILED_GATES = frozenset({"not ready", "dev failed", "dev not ready"})
DEV_AUDIT_PASSED_GATES = frozenset({"dev audit passed", "audit passed", "passed"})
DEV_AUDIT_FAILED_GATES = frozenset({"audit failed", "dev audit failed", "failed"})

TOPIC_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_FORBIDDEN_TOPIC_RE = re.compile(
    r"^(?:(?:flow-)?0?[0-5]-(?:research|task|review|dev|prod|audit)"
    r"|(?:step|task|stage|part|item|num|no|idx|p|n|s|t)-?\d+"
    r"|delivery-flow(?:-task)?|new-task|unknown|untitled)$"
)
_RUN_ID_RE = re.compile(r"^ap-[0-9]{8}-[0-9]{6}-[a-f0-9]{6,12}$")
_FP_NON_ALNUM_RE = re.compile(r"[^a-z0-9а-яё]+", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"(?:\b(?:[a-z0-9_-]*(?:api[-_]?key|access[-_]?token|auth[-_]?token|client[-_]?secret|private[-_]?key|secret[-_]?key)"
    r"|authorization|password|passwd|credential)\b\s*[:=]\s*\S+"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:ghp|gho|glpat|sk)-[A-Za-z0-9_-]{12,})",
    re.IGNORECASE,
)

STAGE_TAG_BY_NUM: dict[str, str] = {
    "00": "flow-00-research",
    "01": "flow-01-task",
    "02": "flow-02-review",
    "03": "flow-03-dev",
    "04": "flow-04-prod",
    "05": "flow-05-audit",
}

STAGE_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "stage": {"type": "string", "enum": ["00", "01", "02", "03", "05"]},
        "gate": {"type": "string"},
        "contour": {"type": "string", "enum": ["", "PROD", "DEV-only"]},
        "mode": {"type": "string", "enum": ["", "Lite", "Full"]},
        "release_mode": {"type": "string", "enum": ["", "direct", "backport"]},
        "business_goal": {"type": "string"},
        "branch": {"type": "string"},
        "worktree": {"type": "string"},
        "mr_id": {"type": "string"},
        "commit_sha": {"type": "string"},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "title": {"type": "string"},
                    "mode": {"type": "string"},
                    "notes": {"type": "string"},
                },
                "required": ["topic"],
            },
        },
        "blocking_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "mandatory_goal_failed": {"type": "boolean"},
                    "module": {"type": "string"},
                    "summary": {"type": "string"},
                    "evidence": {"type": "string"},
                    "target_topic": {"type": "string"},
                    "fingerprint": {"type": "string"},
                },
                "required": ["severity", "summary"],
            },
        },
        "backlog_items": {"type": "array", "items": {"type": "string"}},
        "deferred_checks": {"type": "array", "items": {"type": "string"}},
        "escalation_code": {"type": "string"},
        "escalation_reason": {"type": "string"},
        "tokens_used": {"type": "integer"},
        "summary": {"type": "string"},
    },
    "required": ["stage", "gate", "summary"],
}

AUDIT_ANGLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "angle": {"type": "string"},
        "status": {"type": "string", "enum": ["passed", "failed", "not_verified"]},
        "blocking_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "high"]},
                    "mandatory_goal_failed": {"type": "boolean"},
                    "module": {"type": "string"},
                    "summary": {"type": "string"},
                    "evidence": {"type": "string"},
                    "target_topic": {"type": "string"},
                    "fingerprint": {"type": "string"},
                },
                "required": ["severity", "summary", "evidence"],
            },
        },
        "backlog_items": {"type": "array", "items": {"type": "string"}},
        "deferred_checks": {"type": "array", "items": {"type": "string"}},
        "not_verified_reason": {"type": "string"},
        "release_mode_hint": {"type": "string", "enum": ["", "direct", "backport"]},
        "summary": {"type": "string"},
    },
    "required": ["angle", "status", "blocking_findings", "backlog_items", "deferred_checks", "summary"],
}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_run_id() -> str:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"ap-{ts}-{uuid.uuid4().hex[:8]}"


def _emit_progress(event: str, **fields: object) -> None:
    if os.environ.get("ICODEX_FLOW_AUTO_PROGRESS", "1") == "0":
        return
    parts = [f"event={event}"]
    for k, v in fields.items():
        if v is not None and v != "":
            parts.append(f"{k}={str(v).replace(chr(10), ' ').strip()}")
    sys.stderr.write(f"[AUTO icodex-flow] {' '.join(parts)}\n")
    sys.stderr.flush()


def validate_topic(raw: Any) -> tuple[bool, str]:
    if not isinstance(raw, str):
        return False, "empty"
    s = raw.strip()
    if not s:
        return False, "empty"
    if len(s) < 3 or len(s) > 64:
        return False, "length_out_of_range_3_64"
    if not TOPIC_RE.fullmatch(s):
        return False, "must_be_lowercase_latin_kebab_case"
    if _FORBIDDEN_TOPIC_RE.fullmatch(s):
        return False, "forbidden_step_or_placeholder_topic"
    return True, s


def _validate_run_id(run_id: str) -> str:
    s = (run_id or "").strip()
    if not s or not _RUN_ID_RE.fullmatch(s):
        raise ValueError(f"invalid run_id: {run_id!r}")
    return s


def _normalize_stage(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return ""
    s = str(raw).strip()
    m = re.search(r"(?:^|\D)(0?[0-5])(?:\D|$)", s)
    if m:
        return m.group(1).zfill(2)
    return s.zfill(2) if s.isdigit() else s


def _normalize_contour(raw: Any, default: str = "PROD") -> str:
    s = str(raw or "").strip().lower()
    if s in ("dev-only", "dev_only", "dev only", "dev"):
        return "DEV-only"
    if s == "prod":
        return "PROD"
    return default


def _normalize_mode(raw: Any, default: str = "Full") -> str:
    s = str(raw or "").strip().lower()
    if s == "lite":
        return "Lite"
    if s == "full":
        return "Full"
    return default


def _normalize_release_mode(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return s if s in ("direct", "backport") else ""


def _positive_int(raw: Any, default: int, *, min_val: int = 1, max_val: int = 100_000_000) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return max(min_val, min(max_val, raw))
    if isinstance(raw, str) and raw.strip().isdigit():
        return max(min_val, min(max_val, int(raw.strip())))
    return default


def _clean_text(val: Any, field: str, *, required: bool = False, max_len: int = 2000) -> str:
    if val is None:
        text = ""
    elif isinstance(val, str):
        text = " ".join(val.replace("\r", " ").replace("\n", " ").split()).strip()
    else:
        raise ValueError(f"{field} must be a string")
    if required and not text:
        raise ValueError(f"{field} is required")
    if len(text) > max_len:
        raise ValueError(f"{field} exceeds max length {max_len}")
    if _SECRET_RE.search(text):
        raise ValueError(f"{field} appears to contain a secret/token; redact first")
    return text


def _clean_str_list(val: Any, field: str, *, max_items: int = 40, max_len: int = 400) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list):
        raise ValueError(f"{field} must be a list")
    out: list[str] = []
    for idx, item in enumerate(val[:max_items]):
        s = _clean_text(item, f"{field}[{idx}]", max_len=max_len)
        if s and s not in out:
            out.append(s)
    return out


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path in flow-auto state: {path}")


def _ensure_secure_dir(path: Path) -> None:
    cur = path.resolve(strict=False)
    ancestors: list[Path] = []
    while True:
        ancestors.append(cur)
        if cur.exists() or cur == cur.parent:
            break
        cur = cur.parent
    for p in reversed(ancestors):
        if p.is_symlink():
            raise ValueError(f"Refusing symlink ancestor in flow-auto state: {p}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _assert_not_symlink(path)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    _ensure_secure_dir(path.parent)
    _assert_not_symlink(path)
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ap_", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_json_strict(path: Path) -> dict[str, Any]:
    _assert_not_symlink(path)
    with path.open("r", encoding="utf-8") as fh:
        obj = json.load(fh)
    if not isinstance(obj, dict):
        raise ValueError(f"corrupted run state: {path}")
    return obj


def _with_run_lock(lock_path: Path, fn: Callable[[], Any]) -> Any:
    _ensure_secure_dir(lock_path.parent)
    _assert_not_symlink(lock_path)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def resolve_state_dir(codex_home: str = "", target_root: str = "") -> Path:
    override = os.environ.get("ICODEX_FLOW_AUTO_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve(strict=False)
    ch = (codex_home or os.environ.get("CODEX_HOME", "")).strip()
    if ch:
        return Path(ch).resolve(strict=False) / "flow-auto"
    root = Path(target_root or os.getcwd()).resolve(strict=False)
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:10]
    return Path.home() / ".codex" / "flow-auto" / f"repo-{digest}"


def resolve_run_paths(state_dir: Path, run_id: str) -> tuple[Path, Path]:
    clean_id = _validate_run_id(run_id)
    runs_dir = state_dir / "runs"
    return runs_dir / f"{clean_id}.json", runs_dir / f"{clean_id}.lock"


def format_auto_title(stage: str, topic: str, status: str, seq: int = 1) -> str:
    """Unified `[AUTO] [<stage> #<seq>] <topic> · <status>` title matching Antigravity Delivery Flow."""
    tag = STAGE_TAG_BY_NUM.get(_normalize_stage(stage), f"flow-{stage}").replace("flow-", "")
    return f"[AUTO] [{tag} #{max(1, seq)}] {topic} · {status}"


def normalize_bug_fingerprint(finding: dict[str, Any]) -> str:
    explicit = str(finding.get("fingerprint") or "").strip().lower()
    if explicit:
        norm = _FP_NON_ALNUM_RE.sub("-", explicit).strip("-")
        if norm:
            return norm[:80]
    area = str(finding.get("module") or finding.get("area") or finding.get("file") or "").strip().lower()
    summary = str(finding.get("summary") or finding.get("title") or "").strip().lower()
    parts = [_FP_NON_ALNUM_RE.sub(" ", p).strip() for p in (area, summary) if p]
    basis = " ".join("|".join(parts).split()) or "unspecified-finding"
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]
    label = _FP_NON_ALNUM_RE.sub("-", basis).strip("-")[:36] or "bug"
    return f"{label}-{digest}"


def _sanitize_findings(raw_findings: Any) -> list[dict[str, Any]]:
    if raw_findings is None:
        return []
    if not isinstance(raw_findings, list):
        raise ValueError("blocking_findings must be a list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_findings[:30]):
        if isinstance(item, str):
            summary = _clean_text(item, f"blocking_findings[{idx}]", max_len=500)
            if not summary:
                continue
            fobj: dict[str, Any] = {"severity": "high", "summary": summary, "module": "", "target_topic": ""}
        elif isinstance(item, dict):
            sev = str(item.get("severity") or "high").strip().lower()
            mandatory_fail = bool(item.get("mandatory_goal_failed"))
            if sev not in VALID_BLOCKING_SEVERITIES and not mandatory_fail:
                continue
            summary = _clean_text(item.get("summary") or item.get("title") or "", f"blocking_findings[{idx}].summary", required=True, max_len=500)
            module = _clean_text(item.get("module") or item.get("area") or "", f"blocking_findings[{idx}].module", max_len=160)
            evidence = _clean_text(item.get("evidence") or "", f"blocking_findings[{idx}].evidence", max_len=600)
            t_raw = str(item.get("target_topic") or item.get("task_topic") or "").strip().lower()
            ok_t, norm_t = validate_topic(t_raw) if t_raw else (False, "")
            fobj = {
                "id": _clean_text(item.get("id") or "", f"blocking_findings[{idx}].id", max_len=40),
                "severity": sev if sev in VALID_BLOCKING_SEVERITIES else "high",
                "mandatory_goal_failed": mandatory_fail,
                "module": module,
                "summary": summary,
                "evidence": evidence,
                "target_topic": norm_t if ok_t else "",
                "fingerprint": _clean_text(item.get("fingerprint") or "", f"blocking_findings[{idx}].fingerprint", max_len=120),
            }
        else:
            raise ValueError(f"blocking_findings[{idx}] must be string or object")
        fp = normalize_bug_fingerprint(fobj)
        fobj["fingerprint"] = fp
        if fp not in seen:
            seen.add(fp)
            out.append(fobj)
    return out


def _make_fix_topic(base_topic: str, existing_topics: set[str], seq: int) -> str:
    ok, stem = validate_topic(base_topic)
    stem = stem if ok else "dev-audit"
    for n in range(max(1, seq), max(1, seq) + 50):
        suffix = f"-{n}" if stem.endswith("-fix") else f"-fix-{n}"
        cand = f"{stem[:64 - len(suffix)].rstrip('-')}{suffix}"
        ok_c, norm_c = validate_topic(cand)
        if ok_c and norm_c not in existing_topics:
            return norm_c
    return f"audit-fix-{uuid.uuid4().hex[:6]}"


def _transition_key(stage: str, task_idx: int, gate: str, commit_sha: str, findings: list[dict[str, Any]]) -> str:
    raw = json.dumps(
        {
            "stage": stage,
            "task_idx": task_idx,
            "gate": gate.lower(),
            "sha": commit_sha[:12],
            "fps": sorted(f.get("fingerprint", "") for f in findings),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def build_parallel_audit_angles(run: dict[str, Any]) -> list[dict[str, str]]:
    """Build 3 strictly read-only DEV audit angles for parallel App Server verification."""
    master = run["master_topic"]
    goal = run.get("business_goal") or f"(read iWiki reference/tasks/{master})"
    contour = run.get("contour") or "PROD"
    merged = run.get("merged_changes") or []
    merged_txt = "\n".join(
        f"- #{m.get('order', i + 1)}: topic={m.get('topic', '')}, MR={m.get('mr_id', '-')}, SHA={str(m.get('commit_sha', '-'))[:12]}"
        for i, m in enumerate(merged[:20])
    ) or "- (inspect latest origin/dev commits and iWiki task page)"
    header = (
        f"[AUTO] Independent READ-ONLY Pre-Prod DEV Auditor for `{master}` (contour={contour}).\n"
        f"Business goal: {goal}\n"
        f"Merged DEV changes:\n{merged_txt}\n\n"
        "STRICT RULES:\n"
        "1. STRICTLY READ-ONLY: never edit files, never commit/push/merge, never touch PROD or live CRM.\n"
        "2. Report ONLY fact-backed findings with concrete evidence.\n"
        "3. Put Medium/Low/external issues into `backlog_items`, not `blocking_findings`.\n"
        "4. If a mandatory criterion cannot be verified right now on DEV, set `status: \"not_verified\"` with `not_verified_reason`.\n"
    )
    return [
        {
            "angle": "health_and_logs",
            "prompt": header + "\nANGLE 1 (HEALTH & LOGS): Verify deployed DEV SHAs, `/health`, error logs, migrations, and neighboring service regressions.",
        },
        {
            "angle": "business_and_e2e",
            "prompt": header + "\nANGLE 2 (BUSINESS & E2E): Verify end-to-end across all merged tasks that the original business goal and mandatory criteria pass on live DEV.",
        },
        {
            "angle": "contracts_and_baseline",
            "prompt": header + "\nANGLE 3 (CONTRACTS & PROD DIVERGENCE): Verify API/DB contracts, auth/PII hygiene, baseline vs actual, and `direct` vs `backport` divergence against `<prod-branch>`.",
        },
    ]


def aggregate_audit_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Fail-closed deterministic aggregation of parallel read-only audit angle results."""
    blocking: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    backlog: list[str] = []
    deferred: list[str] = []
    not_verified_reasons: list[str] = []
    release_hints: list[str] = []
    summaries: list[str] = []

    for r in results:
        if not isinstance(r, dict):
            not_verified_reasons.append("malformed_angle_result")
            continue
        angle = str(r.get("angle") or "unknown")
        st = str(r.get("status") or "not_verified").strip().lower()
        summaries.append(f"[{angle}: {st}] {r.get('summary', '')}")
        if st == "not_verified":
            reason = str(r.get("not_verified_reason") or r.get("summary") or "unspecified not_verified").strip()
            not_verified_reasons.append(f"{angle}: {reason}")
        hint = _normalize_release_mode(r.get("release_mode_hint"))
        if hint:
            release_hints.append(hint)
        angle_findings = [f for f in (r.get("blocking_findings") or []) if isinstance(f, dict)]
        if st == "failed" and not angle_findings:
            angle_findings = [{
                "severity": "high",
                "module": angle,
                "summary": str(r.get("summary") or f"Audit angle `{angle}` failed without details").strip(),
                "evidence": f"angle={angle} returned status=failed",
                "fingerprint": f"angle-failed-{angle}",
            }]
        for f in angle_findings:
            fp = normalize_bug_fingerprint(f)
            f_copy = dict(f)
            f_copy["fingerprint"] = fp
            if fp not in seen_fps:
                seen_fps.add(fp)
                blocking.append(f_copy)
        for b in r.get("backlog_items") or []:
            if isinstance(b, str) and b.strip() and b.strip() not in backlog:
                backlog.append(b.strip())
        for d in r.get("deferred_checks") or []:
            if isinstance(d, str) and d.strip() and d.strip() not in deferred:
                deferred.append(d.strip())

    if blocking:
        overall = "failed"
    elif not_verified_reasons:
        overall = "not_verified"
    else:
        overall = "passed"

    release_mode = "backport" if "backport" in release_hints else ("direct" if "direct" in release_hints else "")
    return {
        "overall_status": overall,
        "blocking_findings": blocking,
        "backlog_items": backlog,
        "deferred_checks": deferred,
        "not_verified_reasons": not_verified_reasons,
        "release_mode_hint": release_mode,
        "angle_summaries": summaries,
    }


def start_run(
    *,
    state_dir: Path,
    target_root: Path,
    topic: str,
    entry_stage: str = "00",
    contour: str = "PROD",
    mode: str = "Full",
    problem_statement: str = "",
    business_goal: str = "",
    max_task_fix_rounds: int = DEFAULT_MAX_TASK_FIX_ROUNDS,
    max_total_fix_rounds: int = DEFAULT_MAX_TOTAL_FIX_ROUNDS,
    max_repeat_bug_count: int = DEFAULT_MAX_REPEAT_BUG_COUNT,
    max_wall_seconds: int = DEFAULT_MAX_WALL_SECONDS,
    max_total_tokens: int = DEFAULT_MAX_TOTAL_TOKENS,
    enable_parallel_audit: bool = True,
    pause_after_research: bool = True,
) -> dict[str, Any]:
    ok_t, norm_topic = validate_topic(topic)
    if not ok_t:
        return {"ok": False, "error": "invalid_topic", "reason": norm_topic}
    st = _normalize_stage(entry_stage) or "00"
    if st not in VALID_ENTRY_STAGES:
        return {"ok": False, "error": "invalid_entry_stage"}

    norm_contour = _normalize_contour(contour)
    norm_mode = _normalize_mode(mode)
    clean_problem = _clean_text(problem_statement, "problem_statement", max_len=2000)
    clean_goal = _clean_text(business_goal, "business_goal", max_len=1000)

    run_id = _new_run_id()
    run_path, lock_path = resolve_run_paths(state_dir, run_id)
    now_iso = _utc_now()

    initial_tasks: list[dict[str, Any]] = []
    initial_phase = "research"
    initial_task_idx = -1
    if st == "01":
        initial_phase = "task_loop"
        initial_task_idx = 0
        initial_tasks = [{
            "topic": norm_topic,
            "title": clean_goal or norm_topic,
            "iwiki_slug": f"reference/tasks/{norm_topic}",
            "mode": norm_mode,
            "origin": "direct_01",
            "status": "in_progress",
            "fix_rounds": 0,
            "branch": "",
            "worktree": "",
            "mr_id": "",
            "commit_sha": "",
            "dev_verified_sha": "",
            "notes": "",
        }]

    run_obj: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "target_root": str(target_root.resolve(strict=False)),
        "master_topic": norm_topic,
        "title": format_auto_title(st, norm_topic, "Авто", seq=1),
        "iwiki_slug": f"reference/tasks/{norm_topic}",
        "entry_stage": st,
        "contour": norm_contour,
        "mode": norm_mode,
        "status": "running",
        "phase": initial_phase,
        "current_stage": st,
        "current_task_index": initial_task_idx,
        "step_seq": 1,
        "problem_statement": clean_problem,
        "business_goal": clean_goal,
        "limits": {
            "max_task_fix_rounds": _positive_int(max_task_fix_rounds, DEFAULT_MAX_TASK_FIX_ROUNDS, min_val=1, max_val=20),
            "max_total_fix_rounds": _positive_int(max_total_fix_rounds, DEFAULT_MAX_TOTAL_FIX_ROUNDS, min_val=1, max_val=50),
            "max_repeat_bug_count": _positive_int(max_repeat_bug_count, DEFAULT_MAX_REPEAT_BUG_COUNT, min_val=2, max_val=10),
            "max_wall_seconds": _positive_int(max_wall_seconds, DEFAULT_MAX_WALL_SECONDS, min_val=60, max_val=172_800),
            "max_total_tokens": _positive_int(max_total_tokens, DEFAULT_MAX_TOTAL_TOKENS, min_val=50_000, max_val=50_000_000),
            "enable_parallel_audit": bool(enable_parallel_audit),
            "pause_after_research": bool(pause_after_research),
        },
        "counters": {
            "total_fix_rounds": 0,
            "total_stages_executed": 0,
            "cumulative_tokens": 0,
            "started_at_ts": time.time(),
            "bug_fingerprints": {},
        },
        "tasks": initial_tasks,
        "merged_changes": [],
        "backlog_items": [],
        "deferred_checks": [],
        "prod_handoff": {
            "release_mode": "",
            "consolidated_runbook_ready": False,
            "next_command": "$flow-04-prod",
        },
        "escalation": None,
        "last_findings": [],
        "history": [],
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    _with_run_lock(lock_path, lambda: _atomic_write_json_0600(run_path, run_obj))
    return {
        "ok": True,
        "run_id": run_id,
        "run_path": str(run_path),
        "master_topic": norm_topic,
        "title": run_obj["title"],
        "entry_stage": st,
        "contour": norm_contour,
        "mode": norm_mode,
        "status": "running",
    }


def _escalate(
    run: dict[str, Any],
    *,
    code: str,
    reason: str,
    stage: str,
    task_topic: str,
    findings: list[dict[str, Any]],
    t_key: str,
    t_stage_key: str,
) -> dict[str, Any]:
    now_iso = _utc_now()
    run["status"] = "escalated"
    run["title"] = format_auto_title(stage, task_topic, "Требует решения", seq=int(run.get("step_seq") or 1))
    run["escalation"] = {
        "code": code,
        "reason": reason,
        "stage": stage,
        "task_topic": task_topic,
        "findings": findings,
        "escalated_at": now_iso,
    }
    run["last_findings"] = findings
    run["updated_at"] = now_iso
    run.setdefault("history", []).append({
        "seq": len(run.get("history") or []) + 1,
        "ts": now_iso,
        "stage": stage,
        "task_topic": task_topic,
        "gate": code,
        "action": "escalate",
        "transition_key": t_key,
        "transition_stage_key": t_stage_key,
        "reason": reason,
    })
    return {
        "ok": True,
        "action": "escalate",
        "status": "escalated",
        "run_id": run["run_id"],
        "title": run["title"],
        "escalation": run["escalation"],
        "resume_command": f"icodex --flow-auto --resume --run-id {run['run_id']}",
    }


def advance_run(
    *,
    state_dir: Path,
    run_id: str,
    stage_result: dict[str, Any],
    dry_run: bool = False,
    now_ts_override: float | None = None,
) -> dict[str, Any]:
    if not isinstance(stage_result, dict):
        return {"ok": False, "error": "stage_result_must_be_object"}
    try:
        run_path, lock_path = resolve_run_paths(state_dir, run_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not run_path.is_file():
        return {"ok": False, "error": "run_not_found", "run_id": run_id}

    def _locked() -> dict[str, Any]:
        run = _read_json_strict(run_path)
        run_status = str(run.get("status") or "")
        stage = _normalize_stage(stage_result.get("stage") or run.get("current_stage"))
        expected_stage = _normalize_stage(run.get("current_stage"))
        if not stage or stage not in ("00", "01", "02", "03", "05"):
            return {"ok": False, "error": f"invalid_or_forbidden_stage:{stage or 'empty'}"}

        gate = _clean_text(stage_result.get("gate") or "", "gate", required=True, max_len=120)
        gate_low = gate.lower()
        commit_sha = _clean_text(stage_result.get("commit_sha") or "", "commit_sha", max_len=64)
        mr_id = _clean_text(stage_result.get("mr_id") or "", "mr_id", max_len=64)
        branch = _clean_text(stage_result.get("branch") or "", "branch", max_len=120)
        worktree = _clean_text(stage_result.get("worktree") or "", "worktree", max_len=300)
        esc_reason = _clean_text(stage_result.get("escalation_reason") or "", "escalation_reason", max_len=1000)
        esc_code = _clean_text(stage_result.get("escalation_code") or "", "escalation_code", max_len=80)
        findings = _sanitize_findings(stage_result.get("blocking_findings"))
        backlog_items = _clean_str_list(stage_result.get("backlog_items"), "backlog_items")
        deferred_checks = _clean_str_list(stage_result.get("deferred_checks"), "deferred_checks")
        summary_note = _clean_text(stage_result.get("summary") or "", "summary", max_len=1200)
        tokens_delta = _positive_int(stage_result.get("tokens_used"), 0, min_val=0, max_val=20_000_000)

        cur_idx = int(run.get("current_task_index", -1))
        tasks: list[dict[str, Any]] = list(run.get("tasks") or [])
        cur_task = tasks[cur_idx] if 0 <= cur_idx < len(tasks) else None
        cur_topic = cur_task["topic"] if cur_task else run["master_topic"]

        # Idempotent retry guard: match ONLY the immediately preceding history entry (`history[-1]`)
        # with matching stage + gate + sha + findings (and same task_topic when still on same stage)
        # so Task 2 or a later fix round can NEVER collide with an earlier task's transition.
        t_key = _transition_key(stage, cur_idx, gate, commit_sha, findings)
        t_stage_key = _transition_key(stage, -999, gate, commit_sha, findings)
        hist = run.get("history") or []
        if hist:
            last_h = hist[-1]
            same_exact = last_h.get("transition_key") == t_key and last_h.get("task_topic") == cur_topic
            same_forward_retry = (
                last_h.get("stage") == stage
                and last_h.get("transition_stage_key") == t_stage_key
                and (expected_stage != stage or run_status in TERMINAL_RUN_STATUSES or run_status == "awaiting_research_approval")
            )
            if same_exact or same_forward_retry:
                return {
                    "ok": True,
                    "reused": True,
                    "run_id": run["run_id"],
                    "action": last_h.get("action"),
                    "status": run.get("status"),
                    "next_stage": last_h.get("next_stage", ""),
                    "next_topic": last_h.get("next_topic", ""),
                }

        if run_status in TERMINAL_RUN_STATUSES:
            return {"ok": False, "error": f"run_already_terminal:{run_status}", "run_id": run["run_id"]}
        if run_status == "awaiting_research_approval":
            return {
                "ok": False,
                "error": "run_awaiting_research_approval_use_approve_or_resume",
                "run_id": run["run_id"],
                "approve_command": f"icodex --flow-auto --approve --run-id {run['run_id']}",
            }
        if run_status == "escalated":
            return {"ok": False, "error": "run_is_escalated_use_resume", "run_id": run["run_id"]}
        if expected_stage and stage != expected_stage:
            return {"ok": False, "error": "stage_mismatch", "expected_stage": expected_stage, "got_stage": stage}

        if stage_result.get("business_goal"):
            run["business_goal"] = _clean_text(stage_result["business_goal"], "business_goal", max_len=1000)
        if stage_result.get("contour"):
            run["contour"] = _normalize_contour(stage_result["contour"], default=run.get("contour", "PROD"))
        if stage_result.get("mode"):
            run["mode"] = _normalize_mode(stage_result["mode"], default=run.get("mode", "Full"))

        limits = run.get("limits") or {}
        counters = run.setdefault("counters", {})
        counters["total_stages_executed"] = int(counters.get("total_stages_executed") or 0) + 1
        counters["cumulative_tokens"] = int(counters.get("cumulative_tokens") or 0) + tokens_delta
        for b in backlog_items:
            if b not in run.setdefault("backlog_items", []):
                run["backlog_items"].append(b)
        for d in deferred_checks:
            if d not in run.setdefault("deferred_checks", []):
                run["deferred_checks"].append(d)

        # 1. Explicit escalation / hard-ban / not-verified
        if gate_low in HARD_ESCALATION_GATES or esc_reason:
            code = esc_code or (
                "audit_not_verified" if "not verified" in gate_low
                else "research_blocked" if gate_low == "research blocked"
                else "conflict_or_hard_ban" if ("conflict" in gate_low or "hard ban" in gate_low)
                else "explicit_escalation"
            )
            res = _escalate(run, code=code, reason=esc_reason or summary_note or f"Escalated at {stage}: {gate}", stage=stage, task_topic=cur_topic, findings=findings, t_key=t_key, t_stage_key=t_stage_key)
            if not dry_run:
                _atomic_write_json_0600(run_path, run)
            return res

        # 2. Budgets (never block an already-passed final stage 05 or intentional stage 00 approval pause)
        is_clean_terminal_05 = (stage == "05" and gate_low in DEV_AUDIT_PASSED_GATES and not findings)
        is_clean_00_pause = (
            stage == "00"
            and gate_low == "research ready"
            and bool(limits.get("pause_after_research", True))
        )
        now_ts = now_ts_override if now_ts_override is not None else time.time()
        started_ts = float(counters.get("started_at_ts") or now_ts)
        max_wall = int(limits.get("max_wall_seconds") or DEFAULT_MAX_WALL_SECONDS)
        if not is_clean_terminal_05 and not is_clean_00_pause and (now_ts - started_ts) >= max_wall:
            res = _escalate(run, code="wall_clock_budget_exceeded", reason=f"Elapsed {int(now_ts - started_ts)}s >= {max_wall}s", stage=stage, task_topic=cur_topic, findings=findings, t_key=t_key, t_stage_key=t_stage_key)
            if not dry_run:
                _atomic_write_json_0600(run_path, run)
            return res
        max_tok = int(limits.get("max_total_tokens") or DEFAULT_MAX_TOTAL_TOKENS)
        if not is_clean_terminal_05 and not is_clean_00_pause and int(counters.get("cumulative_tokens") or 0) >= max_tok:
            res = _escalate(run, code="token_budget_exceeded", reason=f"Tokens {counters['cumulative_tokens']} >= {max_tok}", stage=stage, task_topic=cur_topic, findings=findings, t_key=t_key, t_stage_key=t_stage_key)
            if not dry_run:
                _atomic_write_json_0600(run_path, run)
            return res

        def _check_fix_breakers(target_task: dict[str, Any] | None, fix_findings: list[dict[str, Any]], *, check_task_cap: bool = True) -> dict[str, Any] | None:
            fp_map = counters.setdefault("bug_fingerprints", {})
            max_rep = int(limits.get("max_repeat_bug_count") or DEFAULT_MAX_REPEAT_BUG_COUNT)
            rep = []
            for f in fix_findings:
                fp = f["fingerprint"]
                cnt = int(fp_map.get(fp) or 0) + 1
                fp_map[fp] = cnt
                if cnt >= max_rep:
                    rep.append(f"{fp} ({cnt}x): {f['summary']}")
            if rep:
                return _escalate(run, code="repeat_bug_detected", reason=f"Same bug repeated >= {max_rep}x: {'; '.join(rep[:3])}", stage=stage, task_topic=cur_topic, findings=fix_findings, t_key=t_key, t_stage_key=t_stage_key)
            max_tot = int(limits.get("max_total_fix_rounds") or DEFAULT_MAX_TOTAL_FIX_ROUNDS)
            if int(counters.get("total_fix_rounds") or 0) >= max_tot:
                return _escalate(run, code="max_total_fix_rounds_exceeded", reason=f"Total fix rounds {counters['total_fix_rounds']}/{max_tot}", stage=stage, task_topic=cur_topic, findings=fix_findings, t_key=t_key, t_stage_key=t_stage_key)
            if check_task_cap and target_task is not None:
                max_t = int(limits.get("max_task_fix_rounds") or DEFAULT_MAX_TASK_FIX_ROUNDS)
                if int(target_task.get("fix_rounds") or 0) >= max_t:
                    return _escalate(run, code="max_task_fix_rounds_exceeded", reason=f"Task `{target_task['topic']}` fix rounds {target_task['fix_rounds']}/{max_t}", stage=stage, task_topic=target_task["topic"], findings=fix_findings, t_key=t_key, t_stage_key=t_stage_key)
            return None

        def _commit_transition(action_name: str, next_stage: str, next_topic: str, status_lbl: str, extra_findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
            if next_stage == "04" and run.get("status") != "prod_ready":
                return {"ok": False, "error": "autopilot_prod_stage_04_forbidden"}
            now_iso = _utc_now()
            run["step_seq"] = int(run.get("step_seq") or 1) + 1
            run["title"] = format_auto_title(next_stage or stage, next_topic, status_lbl, seq=run["step_seq"])
            run["last_findings"] = extra_findings or []
            run["updated_at"] = now_iso
            run.setdefault("history", []).append({
                "seq": len(run.get("history") or []) + 1,
                "ts": now_iso,
                "stage": stage,
                "task_topic": cur_topic,
                "gate": gate,
                "action": action_name,
                "next_stage": next_stage,
                "next_topic": next_topic,
                "transition_key": t_key,
                "transition_stage_key": t_stage_key,
                "tokens_delta": tokens_delta,
                "summary": summary_note,
            })
            if not dry_run:
                _atomic_write_json_0600(run_path, run)
            return {
                "ok": True,
                "reused": False,
                "run_id": run["run_id"],
                "action": action_name,
                "status": run["status"],
                "phase": run["phase"],
                "title": run["title"],
                "next_stage": next_stage,
                "next_topic": next_topic,
            }

        # --- Stage 00 ---
        if stage == "00":
            if gate_low != "research ready":
                return {"ok": False, "error": f"unexpected_stage_00_gate:{gate}"}
            parsed: list[dict[str, Any]] = []
            seen: set[str] = set()
            for idx_t, item in enumerate((stage_result.get("tasks") or [])[:20]):
                if isinstance(item, str):
                    t_raw, t_title, t_mode, t_notes = item.strip().lower(), item.strip(), run["mode"], ""
                elif isinstance(item, dict):
                    t_raw = str(item.get("topic") or "").strip().lower()
                    t_title = _clean_text(item.get("title") or t_raw, f"tasks[{idx_t}].title", max_len=200)
                    t_mode = _normalize_mode(item.get("mode"), default=run["mode"])
                    t_notes = _clean_text(item.get("notes") or "", f"tasks[{idx_t}].notes", max_len=600)
                else:
                    return {"ok": False, "error": f"invalid_task_entry_at_{idx_t}"}
                ok_tt, norm_tt = validate_topic(t_raw)
                if not ok_tt:
                    return {"ok": False, "error": f"invalid_plan_task_topic:{t_raw}:{norm_tt}"}
                if norm_tt in seen:
                    continue
                seen.add(norm_tt)
                parsed.append({
                    "topic": norm_tt,
                    "title": t_title,
                    "iwiki_slug": f"reference/tasks/{norm_tt}",
                    "mode": t_mode,
                    "origin": "research_plan",
                    "status": "pending",
                    "fix_rounds": 0,
                    "branch": "",
                    "worktree": "",
                    "mr_id": "",
                    "commit_sha": "",
                    "dev_verified_sha": "",
                    "notes": t_notes,
                })
            if not parsed:
                parsed.append({
                    "topic": run["master_topic"],
                    "title": run.get("business_goal") or run["master_topic"],
                    "iwiki_slug": run["iwiki_slug"],
                    "mode": run["mode"],
                    "origin": "research_plan",
                    "status": "pending",
                    "fix_rounds": 0,
                    "branch": "",
                    "worktree": "",
                    "mr_id": "",
                    "commit_sha": "",
                    "dev_verified_sha": "",
                    "notes": summary_note,
                })
            parsed[0]["status"] = "in_progress"
            run["tasks"] = parsed
            run["current_task_index"] = 0
            run["current_stage"] = "01"
            if limits.get("pause_after_research", True):
                run["status"] = "awaiting_research_approval"
                run["phase"] = "awaiting_research_approval"
                res = _commit_transition("await_research_approval", "01", parsed[0]["topic"], "Ожидает подтверждения плана")
                res["tasks"] = parsed
                res["approve_command"] = f"icodex --flow-auto --approve --run-id {run['run_id']}"
                return res
            run["phase"] = "task_loop"
            return _commit_transition("advance_to_task_01", "01", parsed[0]["topic"], "Авто")

        # --- Stage 01 ---
        if stage == "01":
            if cur_task is None:
                return {"ok": False, "error": "no_active_task_for_stage_01"}
            for k, v in (("branch", branch), ("worktree", worktree), ("mr_id", mr_id), ("commit_sha", commit_sha)):
                if v:
                    cur_task[k] = v
            if gate_low == "review ready" and not findings:
                run["current_stage"] = "02"
                run["tasks"] = tasks
                return _commit_transition("advance_to_review_02", "02", cur_task["topic"], "Авто")
            if gate_low == "review not ready" or findings:
                eff = findings or [{"severity": "high", "module": cur_task["topic"], "summary": summary_note or "Review Not Ready", "fingerprint": normalize_bug_fingerprint({"module": cur_task["topic"], "summary": summary_note or "review-not-ready"})}]
                esc = _check_fix_breakers(cur_task, eff)
                if esc is not None:
                    if not dry_run:
                        _atomic_write_json_0600(run_path, run)
                    return esc
                cur_task["fix_rounds"] = int(cur_task.get("fix_rounds") or 0) + 1
                counters["total_fix_rounds"] = int(counters.get("total_fix_rounds") or 0) + 1
                run["tasks"] = tasks
                run["current_stage"] = "01"
                return _commit_transition("retry_task_01", "01", cur_task["topic"], "Авто", extra_findings=eff)
            return {"ok": False, "error": f"unexpected_stage_01_gate:{gate}"}

        # --- Stage 02 ---
        if stage == "02":
            if cur_task is None:
                return {"ok": False, "error": "no_active_task_for_stage_02"}
            if mr_id:
                cur_task["mr_id"] = mr_id
            if commit_sha:
                cur_task["commit_sha"] = commit_sha
            if gate_low == "dev ready" and not findings:
                run["current_stage"] = "03"
                run["tasks"] = tasks
                return _commit_transition("advance_to_dev_03", "03", cur_task["topic"], "Авто")
            if gate_low == "dev not ready" or findings:
                eff = findings or [{"severity": "high", "module": cur_task["topic"], "summary": summary_note or "DEV Not Ready", "fingerprint": normalize_bug_fingerprint({"module": cur_task["topic"], "summary": summary_note or "dev-not-ready"})}]
                esc = _check_fix_breakers(cur_task, eff)
                if esc is not None:
                    if not dry_run:
                        _atomic_write_json_0600(run_path, run)
                    return esc
                cur_task["fix_rounds"] = int(cur_task.get("fix_rounds") or 0) + 1
                counters["total_fix_rounds"] = int(counters.get("total_fix_rounds") or 0) + 1
                run["tasks"] = tasks
                run["current_stage"] = "01"
                return _commit_transition("return_review_to_01", "01", cur_task["topic"], "Авто", extra_findings=eff)
            return {"ok": False, "error": f"unexpected_stage_02_gate:{gate}"}

        # --- Stage 03 ---
        if stage == "03":
            if cur_task is None:
                return {"ok": False, "error": "no_active_task_for_stage_03"}
            if mr_id:
                cur_task["mr_id"] = mr_id
            if commit_sha:
                cur_task["commit_sha"] = commit_sha
            if gate_low in DEV_FAILED_GATES or findings:
                eff = findings or [{"severity": "high", "module": cur_task["topic"], "summary": summary_note or f"DEV failed ({gate})", "fingerprint": normalize_bug_fingerprint({"module": cur_task["topic"], "summary": summary_note or "dev-failed"})}]
                esc = _check_fix_breakers(cur_task, eff)
                if esc is not None:
                    if not dry_run:
                        _atomic_write_json_0600(run_path, run)
                    return esc
                cur_task["fix_rounds"] = int(cur_task.get("fix_rounds") or 0) + 1
                counters["total_fix_rounds"] = int(counters.get("total_fix_rounds") or 0) + 1
                run["tasks"] = tasks
                run["current_stage"] = "01"
                return _commit_transition("return_dev_to_01", "01", cur_task["topic"], "Авто", extra_findings=eff)
            if gate_low not in DEV_ACCEPTED_GATES:
                return {"ok": False, "error": f"unexpected_stage_03_gate:{gate}"}

            cur_task["status"] = "dev_accepted"
            cur_task["dev_verified_sha"] = cur_task.get("commit_sha") or commit_sha
            run["tasks"] = tasks
            merged = run.setdefault("merged_changes", [])
            ck = (cur_task["topic"], cur_task.get("mr_id", ""), cur_task.get("dev_verified_sha", ""))
            if not any((m.get("topic"), m.get("mr_id", ""), m.get("commit_sha", "")) == ck for m in merged):
                merged.append({
                    "order": len(merged) + 1,
                    "topic": cur_task["topic"],
                    "mr_id": cur_task.get("mr_id", ""),
                    "commit_sha": cur_task.get("dev_verified_sha", ""),
                    "branch": cur_task.get("branch", ""),
                    "origin": cur_task.get("origin", "research_plan"),
                    "merged_at": _utc_now(),
                })
            next_idx = next((i for i, t in enumerate(tasks) if t.get("status") == "pending"), -1)
            if next_idx >= 0:
                tasks[next_idx]["status"] = "in_progress"
                run["tasks"] = tasks
                run["current_task_index"] = next_idx
                run["current_stage"] = "01"
                return _commit_transition("advance_to_next_task_01", "01", tasks[next_idx]["topic"], "Авто")
            run["phase"] = "dev_audit"
            run["current_task_index"] = -1
            run["current_stage"] = "05"
            return _commit_transition("advance_to_dev_audit_05", "05", run["master_topic"], "DEV Авто")

        # --- Stage 05: Integrated Pre-Prod DEV Audit ---
        if stage == "05":
            if gate_low in DEV_AUDIT_FAILED_GATES or findings:
                eff = findings or [{"severity": "high", "module": run["master_topic"], "summary": summary_note or "DEV Audit Failed", "fingerprint": normalize_bug_fingerprint({"module": run["master_topic"], "summary": summary_note or "dev-audit-failed"})}]
                preferred = ""
                for f in eff:
                    if f.get("target_topic"):
                        preferred = f["target_topic"]
                        break
                target_idx = next((i for i, t in enumerate(tasks) if preferred and t["topic"] == preferred), -1)
                esc = _check_fix_breakers(tasks[target_idx] if target_idx >= 0 else None, eff, check_task_cap=(target_idx >= 0))
                if esc is not None:
                    if not dry_run:
                        _atomic_write_json_0600(run_path, run)
                    return esc
                counters["total_fix_rounds"] = int(counters.get("total_fix_rounds") or 0) + 1
                if target_idx >= 0:
                    tasks[target_idx]["status"] = "in_progress"
                    tasks[target_idx]["fix_rounds"] = int(tasks[target_idx].get("fix_rounds") or 0) + 1
                    fix_topic = tasks[target_idx]["topic"]
                else:
                    existing = {t["topic"] for t in tasks} | {run["master_topic"]}
                    fix_topic = preferred if (preferred and preferred not in existing) else _make_fix_topic(run["master_topic"], existing, int(counters["total_fix_rounds"]))
                    tasks.append({
                        "topic": fix_topic,
                        "title": f"Fix DEV audit findings ({len(eff)})",
                        "iwiki_slug": f"reference/tasks/{fix_topic}",
                        "mode": "Lite" if len(eff) <= 2 else run["mode"],
                        "origin": "dev_audit_fix",
                        "status": "in_progress",
                        "fix_rounds": 1,
                        "branch": "",
                        "worktree": "",
                        "mr_id": "",
                        "commit_sha": "",
                        "dev_verified_sha": "",
                        "notes": "; ".join(f["summary"] for f in eff[:3]),
                    })
                    target_idx = len(tasks) - 1
                run["tasks"] = tasks
                run["phase"] = "task_loop"
                run["current_task_index"] = target_idx
                run["current_stage"] = "01"
                return _commit_transition("return_dev_audit_to_01", "01", fix_topic, "Авто", extra_findings=eff)

            if gate_low not in DEV_AUDIT_PASSED_GATES:
                return {"ok": False, "error": f"unexpected_stage_05_gate:{gate}"}

            if run.get("contour") == "DEV-only":
                run["status"] = "closed_dev"
                run["phase"] = "done"
                return _commit_transition("closed_dev", "", run["master_topic"], "Завершён (DEV)")

            # Contour == PROD -> Consolidated PROD Ready & HARD STOP (NEVER launches stage 04!)
            rel_mode = _normalize_release_mode(stage_result.get("release_mode")) or "backport"
            run["status"] = "prod_ready"
            run["phase"] = "awaiting_prod"
            run["prod_handoff"] = {
                "release_mode": rel_mode,
                "consolidated_runbook_ready": True,
                "merged_changes": list(run.get("merged_changes") or []),
                "next_command": "$flow-04-prod",
            }
            res = _commit_transition("stop_prod_ready", "04", run["master_topic"], "Ожидает ($flow-04-prod)")
            res["prod_handoff"] = run["prod_handoff"]
            return res

        return {"ok": False, "error": "unhandled_state"}

    return _with_run_lock(lock_path, _locked)


def list_runs(state_dir: Path) -> list[dict[str, Any]]:
    runs_dir = state_dir / "runs"
    if not runs_dir.is_dir() or runs_dir.is_symlink():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(runs_dir.glob("*.json")):
        try:
            out.append(_read_json_strict(p))
        except Exception:
            continue
    out.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return out


def approve_or_resume_run(
    *,
    state_dir: Path,
    run_id: str = "",
    note: str = "",
    stage_override: str = "",
    extend_task_rounds: int = 0,
    extend_total_rounds: int = 0,
    extend_tokens: int = 0,
    reset_repeat_bugs: bool = False,
    dry_run: bool = False,
    approve_only: bool = False,
) -> dict[str, Any]:
    resolved_id = (run_id or "").strip()
    if not resolved_id:
        allowed_st = ("awaiting_research_approval",) if approve_only else ("awaiting_research_approval", "escalated", "running")
        resumable = [r for r in list_runs(state_dir) if r.get("status") in allowed_st]
        if not resumable:
            return {"ok": False, "error": "no_awaiting_approval_run_found" if approve_only else "no_resumable_run_found"}
        resolved_id = str(resumable[0]["run_id"])
    try:
        run_path, lock_path = resolve_run_paths(state_dir, resolved_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not run_path.is_file():
        return {"ok": False, "error": "run_not_found", "run_id": resolved_id}
    clean_note = _clean_text(note, "note", max_len=1000)

    def _locked() -> dict[str, Any]:
        run = _read_json_strict(run_path)
        st = str(run.get("status") or "")
        if st in TERMINAL_RUN_STATUSES:
            return {"ok": False, "error": f"cannot_resume_terminal_run:{st}", "run_id": resolved_id}
        if approve_only and st != "awaiting_research_approval":
            hist = run.get("history") or []
            if hist and hist[-1].get("action") == "approve_research_and_launch_01":
                last_h = hist[-1]
                return {
                    "ok": True,
                    "reused": True,
                    "run_id": run["run_id"],
                    "action": "approve_research_and_launch_01",
                    "status": st,
                    "title": run.get("title", ""),
                    "resumed_stage": last_h.get("next_stage", "01"),
                    "resumed_topic": last_h.get("next_topic", ""),
                }
            return {"ok": False, "error": f"run_not_awaiting_research_approval:{st}", "run_id": resolved_id}
        limits = run.setdefault("limits", {})
        counters = run.setdefault("counters", {})
        prev_esc = run.get("escalation")
        if extend_task_rounds > 0:
            limits["max_task_fix_rounds"] = int(limits.get("max_task_fix_rounds") or DEFAULT_MAX_TASK_FIX_ROUNDS) + extend_task_rounds
        if extend_total_rounds > 0:
            limits["max_total_fix_rounds"] = int(limits.get("max_total_fix_rounds") or DEFAULT_MAX_TOTAL_FIX_ROUNDS) + extend_total_rounds
        if extend_tokens > 0:
            limits["max_total_tokens"] = int(limits.get("max_total_tokens") or DEFAULT_MAX_TOTAL_TOKENS) + extend_tokens
        elif isinstance(prev_esc, dict) and prev_esc.get("code") == "token_budget_exceeded":
            limits["max_total_tokens"] = max(int(limits.get("max_total_tokens") or DEFAULT_MAX_TOTAL_TOKENS), int(counters.get("cumulative_tokens") or 0)) + DEFAULT_RESUME_TOKEN_HEADROOM
        if reset_repeat_bugs:
            counters["bug_fingerprints"] = {}
        counters["started_at_ts"] = time.time()

        was_approval = (st == "awaiting_research_approval")
        run["status"] = "running"
        run["escalation"] = None
        if was_approval:
            run["phase"] = "task_loop"
        if stage_override.strip():
            req_st = _normalize_stage(stage_override)
            if req_st == "04":
                return {"ok": False, "error": "autopilot_prod_stage_04_forbidden"}
            if req_st not in ("00", "01", "02", "03", "05"):
                return {"ok": False, "error": f"invalid_resume_stage:{stage_override}"}
            run["current_stage"] = req_st
        target_stage = _normalize_stage(run.get("current_stage")) or "01"
        if target_stage == "04":
            return {"ok": False, "error": "autopilot_prod_stage_04_forbidden"}
        tasks = run.get("tasks") or []
        cur_idx = int(run.get("current_task_index", -1))
        if target_stage in ("01", "02", "03") and not (0 <= cur_idx < len(tasks)):
            if tasks:
                cur_idx = len(tasks) - 1
            else:
                tasks.append({
                    "topic": run["master_topic"],
                    "title": run.get("business_goal") or run["master_topic"],
                    "iwiki_slug": run["iwiki_slug"],
                    "mode": run.get("mode") or "Full",
                    "origin": "resumed_fallback",
                    "status": "in_progress",
                    "fix_rounds": 0,
                    "branch": "",
                    "worktree": "",
                    "mr_id": "",
                    "commit_sha": "",
                    "dev_verified_sha": "",
                    "notes": clean_note,
                })
                run["tasks"] = tasks
                cur_idx = 0
            run["current_task_index"] = cur_idx
        cur_task = tasks[cur_idx] if 0 <= cur_idx < len(tasks) else None
        target_topic = cur_task["topic"] if cur_task else run["master_topic"]
        action_name = "approve_research_and_launch_01" if was_approval else "resume"
        run["step_seq"] = int(run.get("step_seq") or 1) + 1
        run["title"] = format_auto_title(target_stage, target_topic, "DEV Авто" if target_stage == "05" else "Авто", seq=run["step_seq"])
        run["updated_at"] = _utc_now()
        run.setdefault("history", []).append({
            "seq": len(run.get("history") or []) + 1,
            "ts": run["updated_at"],
            "stage": target_stage,
            "task_topic": target_topic,
            "gate": "Approved" if was_approval else "Resumed",
            "action": action_name,
            "note": clean_note,
        })
        if not dry_run:
            _atomic_write_json_0600(run_path, run)
        return {
            "ok": True,
            "action": action_name,
            "run_id": resolved_id,
            "status": "running",
            "resumed_stage": target_stage,
            "resumed_topic": target_topic,
            "title": run["title"],
        }

    return _with_run_lock(lock_path, _locked)


def abort_run(*, state_dir: Path, run_id: str, reason: str = "") -> dict[str, Any]:
    try:
        run_path, lock_path = resolve_run_paths(state_dir, run_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not run_path.is_file():
        return {"ok": False, "error": "run_not_found", "run_id": run_id}
    clean_reason = _clean_text(reason or "Aborted by user", "reason", max_len=500)

    def _locked() -> dict[str, Any]:
        run = _read_json_strict(run_path)
        run["status"] = "aborted"
        run["updated_at"] = _utc_now()
        run.setdefault("history", []).append({
            "seq": len(run.get("history") or []) + 1,
            "ts": run["updated_at"],
            "stage": run.get("current_stage") or "",
            "task_topic": run.get("master_topic") or "",
            "gate": "Aborted",
            "action": "abort",
            "reason": clean_reason,
        })
        _atomic_write_json_0600(run_path, run)
        return {"ok": True, "run_id": run["run_id"], "status": "aborted", "reason": clean_reason}

    return _with_run_lock(lock_path, _locked)


def _build_stage_prompt(run: dict[str, Any], parallel_audit_summary: dict[str, Any] | None = None) -> str:
    stage = _normalize_stage(run.get("current_stage")) or "00"
    tasks = run.get("tasks") or []
    cur_idx = int(run.get("current_task_index", -1))
    cur_task = tasks[cur_idx] if 0 <= cur_idx < len(tasks) else None
    topic = cur_task["topic"] if cur_task else run["master_topic"]
    skill = STAGE_TAG_BY_NUM.get(stage, "flow-01-task")
    lines = [
        f"[AUTO] Execute `${skill}` for topic `{topic}` (master_topic=`{run['master_topic']}`, run_id=`{run['run_id']}`).",
        f"Contour: `{run['contour']}` · Mode: `{(cur_task.get('mode') if cur_task else run['mode'])}`.",
        f"Problem: {run.get('problem_statement') or '(see iWiki task page)'}",
        f"Business goal: {run.get('business_goal') or '(define in 00/01)'}",
        "RULES:",
        "1. Prefix iWiki task page H1 heading with `# [AUTO] ` while keeping canonical kebab-case `<topic>` clean.",
        "2. Strictly obey project AGENTS.md and read-only CRM / PROD bans. NEVER run `$flow-04-prod` or touch PROD.",
        "3. On conflict with foreign active branch/chat or prohibited action, stop and return `gate: \"Conflict Blocked\"` or `\"Hard Ban Blocked\"` with `escalation_reason`.",
    ]
    if cur_idx >= 0 and tasks:
        lines.append(f"Task queue position: {cur_idx + 1} of {len(tasks)} (`{topic}`).")
    if run.get("last_findings"):
        lines.append("Blocking findings to fix:")
        for idx_f, f in enumerate(run["last_findings"][:10], 1):
            lines.append(f"  {idx_f}. [{f.get('severity', 'high').upper()}] {f.get('module', '')}: {f.get('summary', '')} ({f.get('evidence', '')})")
    if stage == "03":
        lines.append("In `--auto` mode, do NOT open 04-prod directly: return `gate: \"DEV Task Accepted\"` on passing DEV acceptance, or `\"Not Ready\"` with `blocking_findings`.")
    if stage == "05":
        lines.append("This is the integrated Pre-Prod DEV Audit across all merged DEV changes:")
        for m in (run.get("merged_changes") or [])[:20]:
            lines.append(f"  - #{m.get('order')}: {m.get('topic')} MR={m.get('mr_id')} SHA={str(m.get('commit_sha', ''))[:12]}")
        if parallel_audit_summary is not None:
            lines.append("Parallel read-only audit findings (MUST independently re-verify every finding by primary source):")
            lines.append(json.dumps(parallel_audit_summary, ensure_ascii=False, indent=2))
        lines.append("Return `gate: \"DEV Audit Passed\"` (with `release_mode` and backlog recorded in iWiki), `\"DEV Audit Failed\"` (with `blocking_findings`), or `\"Audit Not Verified\"` (with `escalation_reason`).")
    lines.append("Return ONLY valid JSON matching the output schema.")
    return "\n".join(lines)


def _run_app_server_turn(
    *,
    binary: Path,
    target_root: Path,
    prompt: str,
    schema: dict[str, Any],
    sandbox: str = "read-only",
    model: str = "",
    effort: str = "",
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    cmd = [str(binary)]
    base_url = os.environ.get("ICODEX_APP_SERVER_OPENAI_BASE_URL")
    if base_url:
        cmd.extend(["-c", f'openai_base_url="{base_url}"'])
    cmd.append("app-server")
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    with AppServerClient(cmd, target_root, env=env) as client:
        client.request("initialize", {"clientInfo": {"name": "icodex-flow-auto", "title": "icodex-flow-auto", "version": "1"}})
        client.notify("initialized", {})
        t_params: dict[str, Any] = {"cwd": str(target_root), "sandbox": sandbox}
        if model:
            t_params["model"] = model
        th = client.request("thread/start", t_params)
        thread = th.get("thread") if isinstance(th, dict) else None
        tid = str((thread or {}).get("id") or "")
        if not tid:
            raise AppServerError("thread/start returned no id")
        turn_params: dict[str, Any] = {
            "threadId": tid,
            "input": [{"type": "text", "text": prompt}],
            "cwd": str(target_root),
            "outputSchema": schema,
        }
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        tr = client.request("turn/start", turn_params)
        turn_obj = tr.get("turn") if isinstance(tr, dict) else None
        turn_id = str((turn_obj or {}).get("id") or "")
        if not turn_id:
            raise AppServerError("turn/start returned no id")

        def _on_notif(method: str, params: dict[str, object]) -> None:
            msg = format_progress_notification(method, params)
            if msg:
                _emit_progress("milestone", detail=msg)

        done = client.wait_for_turn(turn_id, on_notification=_on_notif)
        if done.get("status") != "completed":
            raise AppServerError(f"turn stopped with status={done.get('status')}")
        text = None
        for item in (done.get("items") or []):
            if isinstance(item, dict) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                text = item["text"]
        if text is None:
            raise AppServerError("completed turn returned no agentMessage")
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise AppServerError("structured output must be a JSON object")
        return parsed


def execute_run(
    *,
    state_dir: Path,
    run_id: str,
    binary: Path,
    target_root: Path,
    model: str = "",
    effort: str = "",
    turn_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Drive the autonomous App Server execution loop until a stop condition is reached:
      - `awaiting_research_approval` (mandatory pause after stage 00),
      - `prod_ready` (HARD STOP before 04-prod),
      - `closed_dev` (DEV-only completion), or
      - `escalated` / `aborted`.
    """
    runner = turn_runner or _run_app_server_turn
    run_path, _ = resolve_run_paths(state_dir, run_id)
    max_steps = 80
    last_res: dict[str, Any] = {"ok": False, "error": "no_steps_executed"}

    for _ in range(max_steps):
        run = _read_json_strict(run_path)
        st = str(run.get("status") or "")
        if st in ("awaiting_research_approval", "prod_ready", "closed_dev", "escalated", "aborted"):
            return {"ok": True, "run_id": run_id, "status": st, "title": run.get("title", ""), "run": run}

        cur_stage = _normalize_stage(run.get("current_stage"))
        if cur_stage == "04":
            return {"ok": False, "error": "autopilot_prod_stage_04_forbidden", "run_id": run_id}

        _emit_progress("stage_start", run_id=run_id, stage=cur_stage, title=run.get("title", ""))
        parallel_summary: dict[str, Any] | None = None
        if cur_stage == "05" and bool((run.get("limits") or {}).get("enable_parallel_audit", True)):
            angles = build_parallel_audit_angles(run)
            angle_results: list[dict[str, Any]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(angles)) as pool:
                futs = [
                    pool.submit(
                        runner,
                        binary=binary,
                        target_root=target_root,
                        prompt=a["prompt"],
                        schema=AUDIT_ANGLE_SCHEMA,
                        sandbox="read-only",
                        model=model,
                        effort=effort,
                        extra_env={"ICODEX_FLOW_AUTO_STAGE": "05", "ICODEX_FLOW_AUTO_ANGLE": a["angle"]},
                    )
                    for a in angles
                ]
                for fut in futs:
                    try:
                        angle_results.append(fut.result())
                    except Exception as exc:
                        angle_results.append({
                            "angle": "worker_error",
                            "status": "not_verified",
                            "blocking_findings": [],
                            "backlog_items": [],
                            "deferred_checks": [],
                            "not_verified_reason": f"parallel_angle_error:{type(exc).__name__}",
                            "summary": str(exc)[:200],
                        })
            parallel_summary = aggregate_audit_results(angle_results)

        prompt = _build_stage_prompt(run, parallel_audit_summary=parallel_summary)
        sandbox = "read-only" if cur_stage == "00" else "workspace-write"
        try:
            stage_res = runner(
                binary=binary,
                target_root=target_root,
                prompt=prompt,
                schema=STAGE_RESULT_SCHEMA,
                sandbox=sandbox,
                model=model,
                effort=effort,
                extra_env={"ICODEX_FLOW_AUTO_RUN_ID": run_id, "ICODEX_FLOW_AUTO_STAGE": cur_stage},
            )
        except Exception as exc:
            stage_res = {
                "stage": cur_stage,
                "gate": "Escalated",
                "escalation_code": "app_server_error",
                "escalation_reason": f"{type(exc).__name__}: {exc}",
                "summary": f"Stage {cur_stage} execution failed",
            }
        if not stage_res.get("stage"):
            stage_res["stage"] = cur_stage

        last_res = advance_run(state_dir=state_dir, run_id=run_id, stage_result=stage_res)
        if not last_res.get("ok"):
            return last_res
        _emit_progress("stage_done", run_id=run_id, stage=cur_stage, action=last_res.get("action"), status=last_res.get("status"))
        if last_res.get("status") in ("awaiting_research_approval", "prod_ready", "closed_dev", "escalated", "aborted"):
            return last_res

    return {"ok": False, "error": "max_orchestration_steps_exceeded", "run_id": run_id, "last": last_res}


def prompt_start_limits(
    *,
    need_budget: bool,
    need_cycles: bool,
    input_fn: Callable[[str], str] = input,
    out_stream: Any = None,
) -> tuple[int, int, int]:
    """Interactive TTY selector for token budget (3 options) and fix cycles (3 options)."""
    stream = out_stream if out_stream is not None else sys.stderr
    max_tokens = DEFAULT_MAX_TOTAL_TOKENS
    task_rounds = DEFAULT_MAX_TASK_FIX_ROUNDS
    total_rounds = DEFAULT_MAX_TOTAL_FIX_ROUNDS

    if need_budget:
        stream.write(
            "\n[AUTO] Выберите бюджет токенов (по истории DEV-циклов: среднее ~2.56M, Full p95 ~5.01M):\n"
            "  1. Стандартный — 5 000 000 токенов (по умолчанию, покрывает ~96% Full-задач)\n"
            "  2. Экономный   — 3 000 000 токенов (для небольших Lite-правок)\n"
            "  3. Расширенный — 10 000 000 токенов (многозадачный план или 2-3 цикла фиксов)\n"
            "  (или введите своё число токенов, Enter = 1): "
        )
        stream.flush()
        try:
            ans = (input_fn("") or "").strip().lower()
        except EOFError:
            ans = ""
        if ans in ("", "1", "standard"):
            max_tokens = TOKEN_BUDGET_PRESETS["standard"]
        elif ans in ("2", "economy"):
            max_tokens = TOKEN_BUDGET_PRESETS["economy"]
        elif ans in ("3", "extended"):
            max_tokens = TOKEN_BUDGET_PRESETS["extended"]
        else:
            digits = re.sub(r"[\s_,]+", "", ans)
            if digits.isdigit():
                max_tokens = _positive_int(int(digits), DEFAULT_MAX_TOTAL_TOKENS, min_val=50_000, max_val=50_000_000)

    if need_cycles:
        stream.write(
            "\n[AUTO] Сколько циклов исправлений допускается до остановки:\n"
            "  1. Стандартный — до 3 на задачу / 6 всего (по умолчанию)\n"
            "  2. Строгий     — до 1 на задачу / 2 всего\n"
            "  3. Расширенный — до 5 на задачу / 10 всего\n"
            "  (или введите '<на_задачу>/<всего>', например '2/4', Enter = 1): "
        )
        stream.flush()
        try:
            ans_c = (input_fn("") or "").strip().lower()
        except EOFError:
            ans_c = ""
        if ans_c in ("", "1", "standard"):
            task_rounds, total_rounds = FIX_CYCLES_PRESETS["standard"]
        elif ans_c in ("2", "strict"):
            task_rounds, total_rounds = FIX_CYCLES_PRESETS["strict"]
        elif ans_c in ("3", "extended"):
            task_rounds, total_rounds = FIX_CYCLES_PRESETS["extended"]
        elif "/" in ans_c:
            parts = [p.strip() for p in ans_c.split("/", 1)]
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                task_rounds = _positive_int(int(parts[0]), DEFAULT_MAX_TASK_FIX_ROUNDS, min_val=1, max_val=20)
                total_rounds = _positive_int(int(parts[1]), DEFAULT_MAX_TOTAL_FIX_ROUNDS, min_val=1, max_val=50)
                if total_rounds < task_rounds:
                    total_rounds = task_rounds
        elif ans_c.isdigit():
            val = _positive_int(int(ans_c), DEFAULT_MAX_TASK_FIX_ROUNDS, min_val=1, max_val=20)
            task_rounds = val
            total_rounds = min(50, max(val, val * 2))

    return max_tokens, task_rounds, total_rounds


def main() -> int:
    parser = argparse.ArgumentParser(description="icodex Delivery Flow `--auto` orchestrator & state machine.")
    parser.add_argument("--target-root", default=".", help="Project root directory.")
    parser.add_argument("--codex-home", default="", help="Isolated CODEX_HOME directory.")
    parser.add_argument("--binary", default="", help="Path to codex binary (required for autonomous execution).")
    parser.add_argument("--model", default="", help="Optional model override.")
    parser.add_argument("--effort", default="", help="Optional reasoning effort override.")
    parser.add_argument("--dry-run", action="store_true", help="Validate transitions without mutating state.")

    mode_grp = parser.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--run", action="store_true", help="Start and execute an autonomous flow run via App Server (pauses after 00).")
    mode_grp.add_argument("--start", action="store_true", help="Initialize a persistent flow-auto run (controller-only).")
    mode_grp.add_argument("--advance", action="store_true", help="Advance state machine from stage_result JSON (controller-only).")
    mode_grp.add_argument("--approve", action="store_true", help="Approve stage 00-research plan (and execute if --binary provided).")
    mode_grp.add_argument("--resume", action="store_true", help="Resume escalated/interrupted run (and execute if --binary provided).")
    mode_grp.add_argument("--status", action="store_true", help="Show active/recent flow-auto runs.")
    mode_grp.add_argument("--abort", action="store_true", help="Abort a flow-auto run.")

    parser.add_argument("--run-id", default="")
    parser.add_argument("--topic", default="")
    parser.add_argument("--entry-stage", default="00", choices=("00", "01"))
    parser.add_argument("--contour", default="PROD")
    parser.add_argument("--mode", default="Full")
    parser.add_argument("--problem", default="")
    parser.add_argument("--business-goal", default="")
    parser.add_argument("--budget-preset", choices=tuple(TOKEN_BUDGET_PRESETS.keys()), default="", help="Token budget preset: economy (3M), standard (5M), extended (10M).")
    parser.add_argument("--cycles-preset", choices=tuple(FIX_CYCLES_PRESETS.keys()), default="", help="Fix-loop cycles preset: strict (1/2), standard (3/6), extended (5/10).")
    parser.add_argument("--max-task-rounds", type=int, default=None)
    parser.add_argument("--max-total-rounds", type=int, default=None)
    parser.add_argument("--max-repeat-bug", type=int, default=DEFAULT_MAX_REPEAT_BUG_COUNT)
    parser.add_argument("--max-wall-seconds", type=int, default=DEFAULT_MAX_WALL_SECONDS)
    parser.add_argument("--max-total-tokens", type=int, default=None)
    parser.add_argument("--non-interactive", action="store_true", help="Disable interactive TTY prompts for budget/cycle selection.")
    parser.add_argument("--no-parallel-audit", action="store_true")
    parser.add_argument("--no-pause-after-00", action="store_true")
    parser.add_argument("--result-file", default="")
    parser.add_argument("--stdin-json", action="store_true")
    parser.add_argument("--note", default="")
    parser.add_argument("--stage", default="")
    parser.add_argument("--extend-task-rounds", type=int, default=0)
    parser.add_argument("--extend-total-rounds", type=int, default=0)
    parser.add_argument("--extend-tokens", type=int, default=0)
    parser.add_argument("--reset-repeat-bugs", action="store_true")
    parser.add_argument("--controller-only", action="store_true", help="Update state only without launching App Server turns.")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()

    target_root = Path(args.target_root).resolve(strict=False)
    state_dir = resolve_state_dir(args.codex_home, str(target_root))

    try:
        if args.start or args.run:
            has_budget_opt = (args.max_total_tokens is not None) or bool(args.budget_preset)
            has_cycles_opt = (args.max_task_rounds is not None) or (args.max_total_rounds is not None) or bool(args.cycles_preset)
            preset_task_r, preset_total_r = FIX_CYCLES_PRESETS.get(
                args.cycles_preset, (DEFAULT_MAX_TASK_FIX_ROUNDS, DEFAULT_MAX_TOTAL_FIX_ROUNDS)
            )
            eff_task_rounds = args.max_task_rounds if args.max_task_rounds is not None else preset_task_r
            eff_total_rounds = args.max_total_rounds if args.max_total_rounds is not None else preset_total_r
            eff_max_tokens = (
                args.max_total_tokens
                if args.max_total_tokens is not None
                else TOKEN_BUDGET_PRESETS.get(args.budget_preset, DEFAULT_MAX_TOTAL_TOKENS)
            )
            if (
                args.run
                and not args.controller_only
                and not args.non_interactive
                and (not has_budget_opt or not has_cycles_opt)
                and sys.stdin.isatty()
                and sys.stderr.isatty()
            ):
                p_tok, p_tr, p_tot = prompt_start_limits(
                    need_budget=(not has_budget_opt),
                    need_cycles=(not has_cycles_opt),
                )
                if not has_budget_opt:
                    eff_max_tokens = p_tok
                if not has_cycles_opt:
                    eff_task_rounds = p_tr
                    eff_total_rounds = p_tot

            res = start_run(
                state_dir=state_dir,
                target_root=target_root,
                topic=args.topic,
                entry_stage=args.entry_stage,
                contour=args.contour,
                mode=args.mode,
                problem_statement=args.problem,
                business_goal=args.business_goal,
                max_task_fix_rounds=eff_task_rounds,
                max_total_fix_rounds=eff_total_rounds,
                max_repeat_bug_count=args.max_repeat_bug,
                max_wall_seconds=args.max_wall_seconds,
                max_total_tokens=eff_max_tokens,
                enable_parallel_audit=(not args.no_parallel_audit),
                pause_after_research=(not args.no_pause_after_00),
            )
            if args.run and res.get("ok") and not args.controller_only:
                if not args.binary:
                    res = {"ok": False, "error": "missing_codex_binary_for_run", "run_id": res["run_id"]}
                else:
                    res = execute_run(
                        state_dir=state_dir,
                        run_id=res["run_id"],
                        binary=Path(args.binary),
                        target_root=target_root,
                        model=args.model,
                        effort=args.effort,
                    )
        elif args.advance:
            if args.stdin_json:
                stage_result = json.loads(sys.stdin.read())
            elif args.result_file and os.path.isfile(args.result_file):
                with open(args.result_file, "r", encoding="utf-8") as fh:
                    stage_result = json.load(fh)
            else:
                res = {"ok": False, "error": "missing_result_file_or_stdin_json"}
                sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
                return 1
            res = advance_run(state_dir=state_dir, run_id=args.run_id, stage_result=stage_result, dry_run=args.dry_run)
        elif args.approve or args.resume:
            res = approve_or_resume_run(
                state_dir=state_dir,
                run_id=args.run_id,
                note=args.note,
                stage_override=args.stage,
                extend_task_rounds=args.extend_task_rounds,
                extend_total_rounds=args.extend_total_rounds,
                extend_tokens=args.extend_tokens,
                reset_repeat_bugs=args.reset_repeat_bugs,
                dry_run=args.dry_run,
                approve_only=bool(args.approve),
            )
            if res.get("ok") and not res.get("reused") and not args.dry_run and not args.controller_only and args.binary:
                res = execute_run(
                    state_dir=state_dir,
                    run_id=res["run_id"],
                    binary=Path(args.binary),
                    target_root=target_root,
                    model=args.model,
                    effort=args.effort,
                )
        elif args.status:
            runs = list_runs(state_dir)
            if args.run_id:
                runs = [r for r in runs if r.get("run_id") == args.run_id]
            elif not args.all:
                runs = [r for r in runs if r.get("status") not in TERMINAL_RUN_STATUSES][:10]
            res = {"ok": True, "count": len(runs), "runs": runs}
        elif args.abort:
            res = abort_run(state_dir=state_dir, run_id=args.run_id, reason=args.note)
        else:
            res = {"ok": False, "error": "unknown_action"}
    except Exception as exc:
        res = {"ok": False, "error": f"{type(exc).__name__}:{exc}"}

    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
