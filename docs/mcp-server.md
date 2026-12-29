# icodex Local MCP Server (`icodex --mcp-server`)

`icodex --mcp-server` exposes isolated Codex CLI capabilities to any local MCP-compatible harness (Claude Code, Codex, Cursor, Gemini CLI, Windsurf, custom agents) over **stdio** (default) or **loopback-only Streamable HTTP**.

> For a detailed Russian local setup guide and functional documentation, see [`icodex-mcp/README.md`](../icodex-mcp/README.md) and [`icodex-mcp/docs/`](../icodex-mcp/docs/).

## Architecture

- **Backend:** Pooled, multiplexed `codex app-server --stdio` processes (pure Python 3.10+ stdlib `asyncio`, zero third-party packages, no `tomllib`), with an opt-in `backend="exec"` fallback (`codex exec --json`).
- **FD-3 stdout isolation:** The Bash entrypoint (`icodex.sh` + `icodex-mcp/mcp.sh`) moves original stdout to FD 3 (`exec 3>&1 1>&2`) before bootstrap so zero non-JSON bytes can ever corrupt MCP stdio.
- **Directory layout:** The MCP server implementation lives flat in `icodex-mcp/` (`mcp.sh`, `server.py`, and pure-stdlib modules `app_server_client.py`, `homes.py`, `jobs.py`, `protocol.py`, `security.py`, `toml_lite.py`, `tools.py`, `transport_http.py`, `transport_stdio.py`, `version.py`).
- **Per-instance helper isolation:** PII proxy and Langfuse helper PID/log/state files live in a private per-server-instance temp dir cleaned up on exit, preventing multi-harness collisions.
- **Linux sandbox dependency:** With the managed CLI, MCP warns on stderr if neither `bwrap` on PATH nor an executable `.codex-isolated/bin/codex-resources/bwrap` is present. For an existing installation, run `./icodex.sh --install` and restart MCP. The installer checks the helper archive against `bwrap_sha256` from the Linux lockfile. Legacy pins without that field retain their previous behavior. With `--codex-bin`, provide a compatible system or bundled helper for that CLI.
- **Host restrictions:** If `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` appears, the helper started. Ask the host administrator to check namespace permissions and security audit logs. Keep the sandbox policy enabled. For confirmed Ubuntu 24.04 AppArmor denials, see the [optional scoped helper, live checks and rollback](apparmor.md).
- **Linux `bwrap` sandbox preservation:** All MCP `CODEX_HOME` directories live under `$ICODEX_HOMES_DIR/_mcp/` (never `/tmp`, which breaks Linux `bwrap` with `bwrap: execvp codex-linux-sandbox: No such file or directory`).

## Tools (v1)

All 12 tool schemas use flat root `{"type": "object", "properties": ...}` definitions (zero root `anyOf`/`oneOf`/`allOf`) for full compatibility with Claude Code and other strict harnesses.

| Tool | Purpose |
|------|---------|
| `icodex_run` | Run an LLM task with explicit `model`, `reasoning_effort`, `router_preset`, `sandbox`, `context_profile` (`minimal`/`project`), `enable_iwiki`, `search_mode` / `web_search`, multimodal `images` (local files or URLs), `thread_id` (resume), `fork_from_thread_id`, `worktree`, `output_schema` (returns clean `final_text`, `commentary`, parsed `structured_output`, plus backward-compatible `text`), `backend` (`app-server`/`exec`), `timeout_seconds`, and `async_mode`. |
| `icodex_exec_command` | Direct sandboxed shell command via App Server `command/exec` (zero LLM tokens; enforces `read-only`/`workspace-write` sandbox). |
| `icodex_review` | Code review via App Server `review/start` (`uncommittedChanges`, `baseBranch`, `commit`, `custom`) with optional `enable_iwiki`, `search_mode`, `web_search`, and clean `final_text`. |
| `icodex_run_task` | Wrapper orchestration (`--run-task <topic> <task-id>`) via `lib/profile/runner.py` in the isolated MCP project home (never creates `.iwiki.toml`) with optional `model`, `reasoning_effort`, and `router_preset` overrides. |
| `icodex_orchestrate` | Wrapper orchestration (`--orchestrate <topic>`) with hybrid sync/async job tracking, cancellation, and optional `model`, `reasoning_effort`, and `router_preset` overrides. |
| `icodex_list_models` | Query Codex `model/list` plus configured presets from `.codex-isolated/router.toml` (including `search_mode`, `ready`, `missing_env_keys`; secret values are never exposed). |
| `icodex_threads` | Manage threads (`list`, `read`, `archive`, `delete`). |
| `icodex_job_status` | Inspect one job by `job_id` or list all active/recent jobs. |
| `icodex_job_wait` | Wait up to `timeout_seconds` for a promoted/async job, streaming `notifications/progress`. |
| `icodex_job_steer` | Steer an active running App Server job via `turn/steer` (appending new instructions or images without cancelling the turn). |
| `icodex_job_cancel` | Cancel a running job via `turn/interrupt` or subprocess group termination. |
| `icodex_status` | Diagnostics: versions, policy ceilings, pooled processes, job counters, auth readiness, `iwiki` & `search` readiness, and router presets. |

## Context Profiles, `iwiki`, and Web Search Policy

- **`minimal` (default):** Lightweight `CODEX_HOME` under `$ICODEX_HOMES_DIR/_mcp/minimal/` with `auth.json`, `rules -> rules-no-prompt`, and a minimal `config.toml` (no 54 KB `AGENTS.md`, no hooks, plugins, skills, apps, or nested MCP servers, and never wires `iwiki`).
- **`project` (opt-in):** Pass `context_profile="project"` per call or `--default-context project` at server startup. Uses a flock-serialized home under `$ICODEX_HOMES_DIR/_mcp/project/<project>-<hash>/` with skills/plugins/AGENTS.md, `rules-no-prompt`, caveman stripped, never auto-creating `.iwiki.toml` in target `cwd`, and never colliding with live interactive sessions.
  - When `ICODEX_IWIKI_*` env vars are configured (from `.codex_config` or environment), `prepare_project_home` wires `[mcp_servers.iwiki-remote]` and (when configured) `[mcp_servers.iwiki-local]` / `[mcp_servers.iwiki]` with `IWIKI_PROJECT_DIR=<project_root>` and forwards secret tokens via env vars only. Use `enable_iwiki=true` (or `disable_nested_mcp=false`) on `icodex_run`/`icodex_review` to keep `iwiki` enabled while other nested MCPs stay disabled; domain scope comes strictly from an existing `<cwd>/.iwiki.toml`.
  - **Headless MCP tool approval (`codex-cli 0.176+`):** Under `approvalPolicy="never"`, `prepare_project_home` writes a safe read-only approval baseline (`default_tools_approval_mode="auto"`, read-only + `wiki_bind` tools set to `"approve"`, grant-admin tools set to `"prompt"`) so headless `icodex_run_task`/`icodex_orchestrate` runs can read iwiki safely. On `icodex_run`/`icodex_review`, explicitly enabled `iwiki` servers receive per-thread sandbox-scoped MCP approval rules (`sandbox="read-only"` clamps any non-read-only `config.toml` per-tool overrides to `"prompt"`; `sandbox="workspace-write"`/`"danger-full-access"` sets `default_tools_approval_mode="approve"` while keeping `wiki_set_domain_grant`/`wiki_revoke_domain_grant` fail-closed at `"prompt"`). Resuming a persistent thread (`icodex_run` or `icodex_review` with `thread_id`) with a changed sandbox or MCP config unloads cached in-memory thread state via `thread/unsubscribe` before `thread/resume` so `codex-cli` applies the new overrides; changing sandbox/MCP config on an `ephemeral=true` thread fails closed with `ephemeral_thread_config_immutable`.
- **Web search policy:** Supports `ICODEX_SEARCH_MODE` (unrouted), `ICODEX_ROUTER_SEARCH_MODE` (routed), preset-level `search_mode` in `.codex-isolated/router.toml`, and per-call `search_mode` (`inherit` | `native` | `framework` | `disabled`) or `web_search` (`live` | `cached` | `disabled`) overrides. When `framework` is selected, injects inline `[mcp_servers.framework-search]` with `FRAMEWORK_WEBSEARCH_URL`/`FRAMEWORK_WEBSEARCH_TOKEN` env forwarding (never written to `config.toml`), sets `default_tools_approval_mode="approve"` for headless execution, and disables native `web_search`.

## Security Defaults & Controls

- **Sandbox default & ceiling:** Default `sandbox="read-only"` with `approvalPolicy="never"`; server ceiling `--max-sandbox workspace-write` by default. `danger-full-access` requires an explicit `--max-sandbox danger-full-access`.
- **Allowed roots:** Restrict target `cwd`, `writable_roots`, and local `images` paths (resolving symlinks) via repeatable `--allowed-root <path>` or `ICODEX_MCP_ALLOWED_ROOTS` (`:`-separated).
- **Recursion guard:** `ICODEX_MCP_DEPTH` / `ICODEX_MCP_MAX_DEPTH` (default max depth `2`) prevents nested MCP invocation loops.
- **Fail-closed approvals:** Any unexpected App Server `ServerRequest` (command/file/patch/permission approval, user input, elicitation, dynamic tool call) receives an immediate schema-valid decline response.
- **Loopback HTTP hardening:** `--transport http` refuses non-loopback bind hosts, enforces loopback `Host` header, validates `Origin`, requires constant-time `Authorization: Bearer <token>` (auto-generated if omitted), and caps request bodies at 4 MiB.

## Hybrid Sync / Async Execution

When `icodex_run`, `icodex_review`, `icodex_run_task`, or `icodex_orchestrate` runs:

1. If it finishes within `timeout_seconds` (default `120`), the tool returns the final result synchronously while streaming `notifications/progress` when `_meta.progressToken` is set.
2. If `timeout_seconds` elapses (or `async_mode=true`), the server **does not kill the task** — it promotes the execution and returns `status="running"`, `job_id`, `thread_id`, and `partial_text`.
3. Poll with `icodex_job_status`, block with `icodex_job_wait`, steer in-flight App Server turns with `icodex_job_steer`, or stop cleanly with `icodex_job_cancel` (or MCP `notifications/cancelled`).

## Harness Configuration Examples

### Existing Antigravity plugin

Use [the portable configuration](../icodex-mcp/mcp_config.json) for the existing `icodex` plugin.
The server key stays `mcp`. Keep its tool rules and register only one instance.
The template uses the default installation link in `~/.local/bin` and requires `~/Documents`.
The shell resolves the home directory and sets the working directory.
The server expands the allowed root. No user name, editor installation path or PATH snapshot is needed.

1. Install the updated wrapper on each host. Check the installer output for Linux sandbox diagnostics.
2. If the host requires a dedicated profile, follow the [administrator procedure](apparmor.md).
3. After the updated wrapper is active, replace the existing plugin's `mcp_config.json` entry with the template.
   Preserve any custom timeouts and narrower allowed roots. Remove the old server-specific PATH.
4. Validate the plugin and reconnect it. Test the intended workspace.
   The protected profile permits project writes only within the administrator-selected directory.

For managed CLI and MCP launches, the wrapper selects a verified local helper on restricted hosts.
Otherwise Codex selects an available system or bundled helper. An explicit `--codex-bin` retains its own environment.

### Stdio (Claude Code / Cursor / Codex / Gemini CLI)

```json
{
  "mcpServers": {
    "icodex": {
      "command": "icodex",
      "args": [
        "--mcp-server",
        "--max-sandbox", "workspace-write",
        "--allowed-root", "~/Documents"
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
