#!/usr/bin/env bash
# Non-LLM live smoke test against the real pinned codex binary:
# verifies real `codex app-server --stdio` handshake, `icodex_list_models`,
# real Linux bwrap `readOnly` pass/block enforcement, `workspaceWrite` write pass,
# no `.iwiki.toml` pollution in target cwd, and zero orphan codex processes on exit.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT/tests/helpers.sh"

# Locate real codex binary in repo or main git worktree common dir
CODEX_BIN="$ROOT/.codex-isolated/bin/codex"
if [[ ! -x "$CODEX_BIN" ]]; then
  COMMON_GIT_DIR="$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  if [[ -n "$COMMON_GIT_DIR" ]]; then
    MAIN_ROOT="$(cd "$COMMON_GIT_DIR/.." 2>/dev/null && pwd || true)"
    if [[ -x "$MAIN_ROOT/.codex-isolated/bin/codex" ]]; then
      CODEX_BIN="$MAIN_ROOT/.codex-isolated/bin/codex"
    fi
  fi
fi

if [[ ! -x "$CODEX_BIN" ]]; then
  if [[ "${1:-}" == --apparmor ]]; then
    echo "Missing Codex binary for AppArmor verification" >&2
    exit 1
  fi
  echo "SKIP [live smoke]: codex binary not installed at $CODEX_BIN"
  finish
  exit 0
fi

# Keep the sibling probe outside the MCP workspace but inside the profile's write area.
if [[ "${1:-}" == --apparmor ]]; then
  scratch="$(mktemp -d "${2:?missing workspace}/.icodex-test.XXXXXXXX")" || exit 1
  WORKDIR="$scratch/work"
else
  scratch="$(mktemp -d)" || exit 1
  WORKDIR="$scratch"
fi
trap 'rm -rf "$scratch"' EXIT
mkdir -p "$WORKDIR" || exit 1

OUTPUT="$(python3 - "$ROOT" "$CODEX_BIN" "$WORKDIR" "${1:-}" <<'PY'
import json
import os
import subprocess
import sys
import time
from pathlib import Path

root, codex_bin, workdir, mode = sys.argv[1:]
env = dict(os.environ)
env["ICODEX_CA_FIX"] = "off"
env["ICODEX_USE_PII_PROXY"] = "false"

proc = subprocess.Popen(
    [
        os.path.join(root, "icodex.sh"),
        "--no-proxy",
        "--mcp-server",
        *([] if mode == "--apparmor" else ["--codex-bin", codex_bin]),
        "--allowed-root",
        workdir,
    ],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    env=env,
    cwd=workdir,
)
assert proc.stdin is not None and proc.stdout is not None

def rpc(req_id, method, params=None):
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    while True:
        line = proc.stdout.readline()
        if not line:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"EOF waiting for id={req_id}; stderr={stderr}")
        obj = json.loads(line)
        if obj.get("id") == req_id:
            return obj

r_init = rpc(1, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}})
proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
proc.stdin.flush()

r_models = rpc(2, "tools/call", {"name": "icodex_list_models", "arguments": {"cwd": workdir}})
r_ro_read = rpc(3, "tools/call", {"name": "icodex_exec_command", "arguments": {"command": ["sh", "-c", "pwd && echo READ_OK"], "cwd": workdir, "sandbox": "read-only"}})
r_ro_write = rpc(4, "tools/call", {"name": "icodex_exec_command", "arguments": {"command": ["sh", "-c", "echo blocked > ro_probe.txt"], "cwd": workdir, "sandbox": "read-only"}})
r_ww_write = rpc(5, "tools/call", {"name": "icodex_exec_command", "arguments": {"command": ["sh", "-c", "echo written > ww_probe.txt && cat ww_probe.txt"], "cwd": workdir, "sandbox": "workspace-write"}})
r_ceiling = rpc(6, "tools/call", {"name": "icodex_exec_command", "arguments": {"command": ["true"], "cwd": workdir, "sandbox": "danger-full-access"}})
r_threads = rpc(7, "tools/call", {"name": "icodex_threads", "arguments": {"action": "list", "cwd": workdir, "limit": 5}})
r_status = rpc(8, "tools/call", {"name": "icodex_status", "arguments": {}})

if mode == "--apparmor":
    def probe(req_id, policy, command):
        args = {"cwd": workdir, "command": command, "sandbox": policy,
                "context_profile": "minimal", "network_access": False}
        response = rpc(req_id, "tools/call", {"name": "icodex_exec_command", "arguments": args})
        return response["result"]["structuredContent"]

    for req_id, policy in enumerate(("read-only", "workspace-write"), start=9):
        state = probe(req_id, policy, ["sh", "-c",
            "cat /proc/self/attr/current; echo; cat /proc/self/status; echo NET; cat /proc/net/dev"])
        process, _, network = state["stdout"].partition("\nNET\n")
        lines = process.splitlines()
        status = dict(line.split(":", 1) for line in lines if ":" in line)
        if (state["exit_code"] or state["context_profile"] != "minimal"
                or not lines or lines[0] != "icodex-bwrap//&unprivileged_userns (enforce)"
                or int(status["CapEff"], 16) != 0 or int(status["NoNewPrivs"]) != 1
                or int(status["Seccomp"]) != 2
                or [line.split(":")[0].strip() for line in network.splitlines()[2:]] != ["lo"]):
            raise RuntimeError(f"unexpected {policy} isolation: {lines[:1]} {state['stderr'][:200]}")
    outside = probe(11, "workspace-write", ["sh", "-c", "echo blocked > ../outside"])
    if (outside["exit_code"] == 0 or "Read-only file system" not in outside["stderr"]
            or (Path(workdir).parent / "outside").exists()):
        raise RuntimeError("workspace-write did not enforce a read-only sibling")
    print("PASS [AppArmor stacking, privileges, seccomp, network and sibling isolation]", file=sys.stderr)

pooled = r_status["result"]["structuredContent"]["pooled_app_servers"]
pooled_pids = [p["pid"] for p in pooled if p.get("pid")]

proc.stdin.close()
rc = proc.wait(timeout=10)

# Give OS a tiny tick to reap child process groups
time.sleep(0.2)
orphans = []
for pid in pooled_pids:
    try:
        os.kill(pid, 0)
        orphans.append(pid)
    except ProcessLookupError:
        pass
    except PermissionError:
        orphans.append(pid)

summary = {
    "rc": rc,
    "protocol": r_init["result"]["protocolVersion"],
    "models_error": r_models["result"]["isError"],
    "ro_read_exit": r_ro_read["result"]["structuredContent"]["exit_code"],
    "ro_read_out": r_ro_read["result"]["structuredContent"]["stdout"],
    "ro_write_exit": r_ro_write["result"]["structuredContent"]["exit_code"],
    "ro_probe_exists": (Path(workdir) / "ro_probe.txt").exists(),
    "ww_write_exit": r_ww_write["result"]["structuredContent"]["exit_code"],
    "ww_write_out": r_ww_write["result"]["structuredContent"]["stdout"].strip(),
    "ww_probe_exists": (Path(workdir) / "ww_probe.txt").exists(),
    "ceiling_error": r_ceiling["result"]["isError"],
    "ceiling_code": r_ceiling["result"]["structuredContent"]["error"]["code"],
    "threads_error": r_threads["result"]["isError"],
    "status_has_search": "search" in r_status["result"]["structuredContent"],
    "status_has_iwiki": "iwiki" in r_status["result"]["structuredContent"],
    "iwiki_polluted": (Path(workdir) / ".iwiki.toml").exists(),
    "pooled_count": len(pooled_pids),
    "orphans": orphans,
}
print(json.dumps(summary))
PY
)" || exit 1

assert_contains "live smoke JSON produced" "$OUTPUT" '"protocol": "2025-03-26"'
assert_contains "server clean exit 0" "$OUTPUT" '"rc": 0'
assert_contains "model/list succeeded" "$OUTPUT" '"models_error": false'
assert_contains "bwrap read-only read passed" "$OUTPUT" '"ro_read_exit": 0'
assert_contains "bwrap read-only read output" "$OUTPUT" 'READ_OK'
assert_contains "bwrap read-only blocked write file" "$OUTPUT" '"ro_probe_exists": false'
RO_WRITE_EXIT="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["ro_write_exit"])' "$OUTPUT")"
if [[ "$RO_WRITE_EXIT" != "0" ]]; then
  assert_eq "bwrap read-only write exited non-zero" "nonzero" "nonzero"
else
  assert_eq "bwrap read-only write exited non-zero" "nonzero" "0"
fi
assert_contains "bwrap workspace-write passed" "$OUTPUT" '"ww_write_exit": 0'
assert_contains "bwrap workspace-write created file" "$OUTPUT" '"ww_probe_exists": true'
assert_contains "sandbox ceiling blocked danger-full-access" "$OUTPUT" '"ceiling_code": "sandbox_ceiling_exceeded"'
assert_contains "icodex_threads list succeeded" "$OUTPUT" '"threads_error": false'
assert_contains "icodex_status exposes search summary" "$OUTPUT" '"status_has_search": true'
assert_contains "icodex_status exposes iwiki summary" "$OUTPUT" '"status_has_iwiki": true'
assert_contains "target cwd not polluted with .iwiki.toml" "$OUTPUT" '"iwiki_polluted": false'
assert_contains "zero orphan codex processes" "$OUTPUT" '"orphans": []'

finish
