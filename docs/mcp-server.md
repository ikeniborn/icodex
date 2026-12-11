# icodex Local MCP Server (`icodex --mcp-server`)

`icodex --mcp-server` exposes isolated Codex CLI capabilities to any local MCP-compatible harness (Claude Code, Codex, Cursor, Gemini CLI, Windsurf, custom agents) over **stdio** (default) or **loopback-only Streamable HTTP**.

> For a detailed Russian local setup guide and functional documentation, see [`icodex-mcp/README.md`](../icodex-mcp/README.md) and [`icodex-mcp/docs/`](../icodex-mcp/docs/).

## Architecture

- **Backend:** Pooled, multiplexed `codex app-server --stdio` processes (pure Python 3.10+ stdlib `asyncio`, zero third-party packages, no `tomllib`), with an opt-in `backend="exec"` fallback (`codex exec --json`).
- **FD-3 stdout isolation:** The Bash entrypoint (`icodex.sh` + `icodex-mcp/mcp.sh`) moves original stdout to FD 3 (`exec 3>&1 1>&2`) before bootstrap so zero non-JSON bytes can ever corrupt MCP stdio.
- **Directory layout:** The MCP server implementation lives flat in `icodex-mcp/` (`mcp.sh`, `server.py`, and pure-stdlib modules `app_server_client.py`, `homes.py`, `jobs.py`, `protocol.py`, `security.py`, `toml_lite.py`, `tools.py`, `transport_http.py`, `transport_stdio.py`, `version.py`).
- **Per-instance helper isolation:** PII proxy and Langfuse helper PID/log/state files live in a private per-server-instance temp dir cleaned up on exit, preventing multi-harness collisions.
- **Linux `bwrap` sandbox preservation:** All MCP `CODEX_HOME` directories live under `$ICODEX_HOMES_DIR/_mcp/` (never `/tmp`, which breaks Linux `bwrap` with `bwrap: execvp codex-linux-sandbox: No such file or directory`).

## Tools (v1)

All tool schemas use flat root `{"type": "object", "properties": ...}` definitions (zero root `anyOf`/`oneOf`/`allOf`) for full compatibility with Claude Code and other strict harnesses.

| Tool | Purpose |
|------|---------|
| `icodex_run` | Run an LLM task with explicit `model`, `reasoning_effort`, `router_preset`, `sandbox`, `context_profile` (`minimal`/`project`), `thread_id` (resume), `fork_from_thread_id`, `worktree`, `output_schema`, `backend` (`app-server`/`exec`), `timeout_seconds`, and `async_mode`. |
| `icodex_exec_command` | Direct sandboxed shell command via App Server `command/exec` (zero LLM tokens; enforces `read-only`/`workspace-write` sandbox). |
| `icodex_review` | Code review via App Server `review/start` (`uncommittedChanges`, `baseBranch`, `commit`, `custom`). |
| `icodex_run_task` | Wrapper orchestration (`--run-task <topic> <task-id>`) via `lib/profile/runner.py` in the isolated MCP project home (never creates `.iwiki.toml`). |
| `icodex_orchestrate` | Wrapper orchestration (`--orchestrate <topic>`) with hybrid sync/async job tracking and cancellation. |
| `icodex_list_models` | Query Codex `model/list` plus configured presets from `.codex-isolated/router.toml` (secret values are never exposed). |
| `icodex_threads` | Manage threads (`list`, `read`, `archive`). |
| `icodex_job_status` | Inspect one job by `job_id` or list all active/recent jobs. |
| `icodex_job_wait` | Wait up to `timeout_seconds` for a promoted/async job, streaming `notifications/progress`. |
| `icodex_job_cancel` | Cancel a running job via `turn/interrupt` or subprocess group termination. |
| `icodex_status` | Diagnostics: versions, policy ceilings, pooled processes, job counters, auth readiness, router presets. |

## Context Profiles

- **`minimal` (default):** Lightweight `CODEX_HOME` under `$ICODEX_HOMES_DIR/_mcp/minimal/` with `auth.json`, `rules -> rules-no-prompt`, and a minimal `config.toml` (no 54 KB `AGENTS.md`, no hooks, plugins, skills, apps, or nested MCP servers).
- **`project` (opt-in):** Pass `context_profile="project"` per call or `--default-context project` at server startup. Uses a flock-serialized home under `$ICODEX_HOMES_DIR/_mcp/project/<project>-<hash>/` with skills/plugins/AGENTS.md, `rules-no-prompt`, caveman stripped, never auto-creating `.iwiki.toml` in target `cwd`, and never colliding with live interactive sessions.

## Security Defaults & Controls

- **Sandbox default & ceiling:** Default `sandbox="read-only"` with `approvalPolicy="never"`; server ceiling `--max-sandbox workspace-write` by default. `danger-full-access` requires an explicit `--max-sandbox danger-full-access`.
- **Allowed roots:** Restrict target `cwd` and `writable_roots` (resolving symlinks) via repeatable `--allowed-root <path>` or `ICODEX_MCP_ALLOWED_ROOTS` (`:`-separated).
- **Recursion guard:** `ICODEX_MCP_DEPTH` / `ICODEX_MCP_MAX_DEPTH` (default max depth `2`) prevents nested MCP invocation loops.
- **Fail-closed approvals:** Any unexpected App Server `ServerRequest` (command/file/patch/permission approval, user input, elicitation, dynamic tool call) receives an immediate schema-valid decline response.
- **Loopback HTTP hardening:** `--transport http` refuses non-loopback bind hosts, enforces loopback `Host` header, validates `Origin`, requires constant-time `Authorization: Bearer <token>` (auto-generated if omitted), and caps request bodies at 4 MiB.

## Hybrid Sync / Async Execution

When `icodex_run`, `icodex_review`, `icodex_run_task`, or `icodex_orchestrate` runs:

1. If it finishes within `timeout_seconds` (default `120`), the tool returns the final result synchronously while streaming `notifications/progress` when `_meta.progressToken` is set.
2. If `timeout_seconds` elapses (or `async_mode=true`), the server **does not kill the task** — it promotes the execution and returns `status="running"`, `job_id`, `thread_id`, and `partial_text`.
3. Poll with `icodex_job_status`, block with `icodex_job_wait`, or stop cleanly with `icodex_job_cancel` (or MCP `notifications/cancelled`).

## Harness Configuration Examples

### Stdio (Claude Code / Cursor / Codex / Gemini CLI)

```json
{
  "mcpServers": {
    "icodex": {
      "command": "/home/<user>/.local/bin/icodex",
      "args": [
        "--mcp-server",
        "--max-sandbox", "workspace-write",
        "--allowed-root", "/home/<user>/Documents"
      ]
    }
  }
}
```

### Loopback Streamable HTTP

```bash
ICODEX_MCP_AUTH_TOKEN="$(openssl rand -hex 24)" \
  icodex --mcp-server --transport http --host 127.0.0.1 --port 8765 \
  --max-sandbox workspace-write
```

Endpoint: `http://127.0.0.1:8765/mcp` with header `Authorization: Bearer <token>`.
