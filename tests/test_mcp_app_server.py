#!/usr/bin/env python3
"""Deterministic tests for App Server multiplexing, inline router presets, timeout promotion,
cancellation, fail-closed declines, security guards, minimal/project homes, worktrees, and orchestration."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "icodex-mcp"
for _p in (str(MCP_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from icodex_mcp.app_server_client import AppServerPool, AppServerProcess, TurnCollector
from icodex_mcp.homes import prepare_minimal_home, prepare_project_home, resolve_router_preset
from icodex_mcp.jobs import JobManager
from icodex_mcp.protocol import MCPProtocol
from icodex_mcp.security import PolicyError, SecurityConfig
from icodex_mcp.tools import RuntimeContext

MOCK_CODEX_SCRIPT = r'''#!/usr/bin/env python3
"""Deterministic mock codex binary supporting --version, exec --json, and app-server --stdio."""
import json
import os
import sys
import threading
import time

args = sys.argv[1:]
if "--version" in args:
    print("codex-cli 0.176.0-mock")
    sys.exit(0)

if "exec" in args:
    prompt = args[-1]
    if "SLOW_EXEC" in prompt:
        time.sleep(5)
    print(json.dumps({"type": "thread.started", "thread_id": "exec-thr-1"}), flush=True)
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": f"EXEC_OK cwd={os.getcwd()} args={' '.join(args[:-1])} prompt={prompt}",
                },
            }
        ),
        flush=True,
    )
    sys.exit(0)

if "app-server" not in args:
    sys.exit(2)

write_lock = threading.Lock()
server_req_responses = {}
server_req_events = {}
interrupted_turns = set()
threads = {}
thread_counter = 0
turn_counter = 0
srv_req_counter = 1000


def send(obj):
    with write_lock:
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def ask_client(method, params):
    global srv_req_counter
    srv_req_counter += 1
    rid = f"srv-{srv_req_counter}"
    ev = threading.Event()
    server_req_events[rid] = ev
    send({"id": rid, "method": method, "params": params})
    ev.wait(timeout=5.0)
    return server_req_responses.get(rid)


def run_turn_async(thread_id, turn_id, prompt, model, effort, sandbox_policy, thread_meta):
    if "TRIGGER_APPROVALS" in prompt:
        methods = [
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/tool/requestUserInput",
            "mcpServer/elicitation/request",
            "item/permissions/requestApproval",
            "item/tool/call",
            "applyPatchApproval",
            "execCommandApproval",
            "unknown/customRequest",
        ]
        results = {}
        for m in methods:
            if m in ("applyPatchApproval", "execCommandApproval"):
                # Real Codex sends conversationId rather than threadId for legacy patch/exec approvals
                results[m] = ask_client(m, {"conversationId": thread_id, "callId": "c1"})
            else:
                results[m] = ask_client(m, {"threadId": thread_id, "turnId": turn_id})
        text = json.dumps({"declines": results}, sort_keys=True)
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "i1", "delta": text}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "text": text}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

    if "SLOW_COMPLETE" in prompt:
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "i1", "delta": "part-1 "}})
        time.sleep(0.6)
        if turn_id in interrupted_turns:
            send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "interrupted"}}})
            return
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "i1", "delta": "part-2"}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "text": "part-1 part-2"}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

    if "WAIT_INTERRUPT" in prompt:
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "i1", "delta": "working..."}})
        for _ in range(100):
            if turn_id in interrupted_turns:
                send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "interrupted"}}})
                return
            time.sleep(0.05)
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

    if "CRASH_NOW" in prompt:
        os._exit(99)

    if "CONCURRENT_SLEEP" in prompt:
        time.sleep(0.25)

    summary = {
        "pid": os.getpid(),
        "codex_home": os.environ.get("CODEX_HOME"),
        "depth": os.environ.get("ICODEX_MCP_DEPTH"),
        "prompt": prompt,
        "model": model or thread_meta.get("model"),
        "effort": effort,
        "provider": thread_meta.get("modelProvider"),
        "config": thread_meta.get("config"),
        "cwd": thread_meta.get("cwd"),
        "sandbox_policy": sandbox_policy,
    }
    text = json.dumps(summary, sort_keys=True)
    send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "i1", "delta": text}})
    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"type": "agentMessage", "text": text}}})
    send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    # Response from client to one of our ServerRequests
    if "id" in msg and "method" not in msg:
        rid = msg["id"]
        server_req_responses[rid] = msg
        ev = server_req_events.get(rid)
        if ev is not None:
            ev.set()
        continue

    if "id" not in msg:
        continue

    req_id = msg["id"]
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"id": req_id, "result": {"serverInfo": {"name": "mock-codex-app-server", "version": "0.176.0"}}})
    elif method == "model/list":
        send({"id": req_id, "result": {"data": [{"id": "gpt-5.4", "displayName": "GPT-5.4"}], "nextCursor": None}})
    elif method == "command/exec":
        cmd = params.get("command") or []
        sp = params.get("sandboxPolicy") or {}
        send({"id": req_id, "result": {"exitCode": 0, "stdout": f"CMD={cmd} SP={sp.get('type')}", "stderr": ""}})
    elif method in ("thread/start", "thread/resume", "thread/fork"):
        if method == "thread/resume":
            tid = params["threadId"]
        else:
            thread_counter += 1
            tid = f"thr-{thread_counter}"
        meta = {
            "id": tid,
            "model": params.get("model") or "gpt-5.4",
            "modelProvider": params.get("modelProvider") or "openai",
            "config": params.get("config") or {},
            "cwd": params.get("cwd") or os.getcwd(),
            "sandbox": params.get("sandbox") or "read-only",
            "archived": False,
        }
        threads[tid] = meta
        send({"id": req_id, "result": {"thread": {"id": tid}, "model": meta["model"], "modelProvider": meta["modelProvider"], "cwd": meta["cwd"], "sandbox": meta["sandbox"], "approvalPolicy": "never", "approvalsReviewer": "user"}})
    elif method == "thread/list":
        send({"id": req_id, "result": {"data": list(threads.values()), "nextCursor": None}})
    elif method == "thread/read":
        tid = params["threadId"]
        send({"id": req_id, "result": {"thread": threads.get(tid, {"id": tid})}})
    elif method == "thread/archive":
        tid = params["threadId"]
        if tid in threads:
            threads[tid]["archived"] = True
        send({"id": req_id, "result": {"archived": True}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn-{turn_counter}"
        tid = params["threadId"]
        prompt = params["input"][0]["text"]
        send({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        t = threading.Thread(
            target=run_turn_async,
            args=(tid, turn_id, prompt, params.get("model"), params.get("effort"), params.get("sandboxPolicy"), threads.get(tid, {})),
            daemon=True,
        )
        t.start()
    elif method == "turn/interrupt":
        turn_id = params.get("turnId")
        interrupted_turns.add(turn_id)
        send({"id": req_id, "result": {"interrupted": True}})
    elif method == "review/start":
        turn_counter += 1
        turn_id = f"rev-turn-{turn_counter}"
        tid = params["threadId"]
        rev_tid = f"rev-{tid}"
        target = params.get("target") or {}
        send({"id": req_id, "result": {"reviewThreadId": rev_tid, "turn": {"id": turn_id, "status": "inProgress"}}})
        def _finish_review(rtid=rev_tid, t_id=turn_id, tgt=target, meta=threads.get(tid, {})):
            effort = (meta.get("config") or {}).get("model_reasoning_effort", "")
            txt = f"REVIEW_OK target={tgt.get('type')} branch={tgt.get('branch', '')} sha={tgt.get('sha', '')} effort={effort}"
            send({"method": "item/completed", "params": {"threadId": rtid, "turnId": t_id, "item": {"type": "agentMessage", "text": txt}}})
            send({"method": "turn/completed", "params": {"threadId": rtid, "turnId": t_id, "turn": {"id": t_id, "status": "completed"}}})
        threading.Thread(target=_finish_review, daemon=True).start()
    else:
        send({"id": req_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})
'''

MOCK_RUNNER_SCRIPT = r'''#!/usr/bin/env python3
"""Deterministic mock lib/profile/runner.py for orchestration tool tests."""
import json
import os
import sys
import time

args = sys.argv[1:]
if "slow-topic" in args:
    print("step-1", flush=True)
    time.sleep(5)
print(
    json.dumps(
        {
            "ok": True,
            "argv": args,
            "codex_home": os.environ.get("CODEX_HOME"),
            "depth": os.environ.get("ICODEX_MCP_DEPTH"),
            "profiles_is_symlink": os.path.islink(os.path.join(os.environ.get("CODEX_HOME", ""), "profiles")),
        }
    ),
    flush=True,
)
'''


class TestMcpAppServerIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Place homes_dir OUTSIDE /tmp (under a private test dir inside repo .codex-homes/_test_*)
        # so Linux /tmp guard is satisfied while staying completely isolated and cleaned up!
        self._test_parent = REPO_ROOT / ".codex-homes" / f"_test_mcp_{os.getpid()}_{id(self)}"
        self._test_parent.mkdir(parents=True, exist_ok=True)
        self.homes_dir = self._test_parent / "homes"
        self.shared_dir = self._test_parent / "shared"
        self.workspace = self._test_parent / "workspace"
        self.outside_dir = self._test_parent / "outside"
        for d in (self.homes_dir, self.shared_dir, self.workspace, self.outside_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Populate minimal shared store fixture
        (self.shared_dir / "auth.json").write_text('{"token":"fake"}', encoding="utf-8")
        (self.shared_dir / "rules-no-prompt").mkdir()
        (self.shared_dir / "profiles").mkdir()
        (self.shared_dir / "skills").mkdir()
        (self.shared_dir / "plugins").mkdir()
        (self.shared_dir / "hooks").mkdir()
        (self.shared_dir / "hooks.json").write_text('{"hooks":{}}', encoding="utf-8")
        (self.shared_dir / "AGENTS.md").write_text(
            "Base project rules.\n<!-- icodex:caveman:start -->\ncaveman compress!\n<!-- icodex:caveman:end -->\n",
            encoding="utf-8",
        )
        (self.shared_dir / "config.toml").write_text(
            'model = "gpt-5.4"\nmodel_reasoning_effort = "low"\n[mcp_servers.iwiki]\ncommand = "iwiki-mcp"\n',
            encoding="utf-8",
        )
        (self.shared_dir / "router.toml").write_text(
            '[presets.my-gpu]\nmodel = "glm-5"\nmodel_provider = "gpu_edge"\n'
            '[presets.my-gpu.providers.gpu_edge]\nbase_url = "https://gpu.example/v1"\n'
            'env_key = "ICODEX_TEST_GPU_TOKEN"\nwire_api = "responses"\nrequires_openai_auth = false\n',
            encoding="utf-8",
        )

        self.mock_codex = self._test_parent / "mock-codex"
        self.mock_codex.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
        self.mock_codex.chmod(0o755)

        self.mock_runner = self._test_parent / "mock-runner.py"
        self.mock_runner.write_text(MOCK_RUNNER_SCRIPT, encoding="utf-8")
        self.mock_runner.chmod(0o755)

        self.base_env = dict(os.environ)
        self.base_env["ICODEX_TEST_GPU_TOKEN"] = "super-secret-gpu-token-value"
        self.base_env["ICODEX_CAVEMAN_MODE"] = "full"

        self.pool = AppServerPool(self.mock_codex, idle_ttl=60.0)
        self.jobs = JobManager(max_jobs=16, max_concurrent_runs=4)
        self.ctx = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=self.shared_dir,
            homes_dir=self.homes_dir,
            codex_bin=self.mock_codex,
            startup_cwd=self.workspace,
            security=SecurityConfig(
                default_sandbox="read-only",
                max_sandbox="workspace-write",
                default_context="minimal",
                allowed_roots=(self.workspace,),
                max_depth=2,
                current_depth=0,
            ),
            pool=self.pool,
            jobs=self.jobs,
            base_env=self.base_env,
            default_timeout=10.0,
            runner_script=self.mock_runner,
        )
        self.proto = MCPProtocol(self.ctx)

    async def asyncTearDown(self) -> None:
        await self.jobs.shutdown_all()
        await self.pool.close_all()
        shutil.rmtree(self._test_parent, ignore_errors=True)

    async def _call(self, name: str, arguments: dict, *, req_id: int = 1, progress_token: str | None = None, notifications: list | None = None):
        params = {"name": name, "arguments": arguments}
        if progress_token is not None:
            params["_meta"] = {"progressToken": progress_token}

        async def _send_notif(n):
            if notifications is not None:
                notifications.append(n)

        resp = await self.proto.handle_message(
            {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": params},
            send_notification=_send_notif if notifications is not None else None,
        )
        assert resp is not None
        return resp["result"]["structuredContent"], resp["result"]["isError"]

    async def test_multiplexed_concurrent_runs_share_single_warm_process(self) -> None:
        r1_task = asyncio.create_task(
            self._call("icodex_run", {"prompt": "CONCURRENT_SLEEP one", "model": "gpt-5.4", "reasoning_effort": "high"}, req_id=1)
        )
        r2_task = asyncio.create_task(
            self._call("icodex_run", {"prompt": "CONCURRENT_SLEEP two", "model": "o3", "reasoning_effort": "low"}, req_id=2)
        )
        (sc1, err1), (sc2, err2) = await asyncio.gather(r1_task, r2_task)
        self.assertFalse(err1, sc1)
        self.assertFalse(err2, sc2)
        p1 = json.loads(sc1["text"])
        p2 = json.loads(sc2["text"])
        # Same pooled app-server PID served both concurrent turns!
        self.assertEqual(p1["pid"], p2["pid"])
        self.assertEqual(p1["effort"], "high")
        self.assertEqual(p2["effort"], "low")
        self.assertEqual(p1["depth"], "1")
        self.assertEqual(p1["sandbox_policy"]["type"], "readOnly")

    async def test_router_preset_inline_and_missing_env_key_fails_closed(self) -> None:
        sc, err = await self._call(
            "icodex_run",
            {"prompt": "routed prompt", "router_preset": "my-gpu", "reasoning_effort": "medium"},
        )
        self.assertFalse(err, sc)
        parsed = json.loads(sc["text"])
        self.assertEqual(parsed["model"], "glm-5")
        self.assertEqual(parsed["provider"], "gpu_edge")
        self.assertEqual(parsed["config"]["model_providers"]["gpu_edge"]["base_url"], "https://gpu.example/v1")

        # Missing env_key must fail closed
        self.ctx.base_env = {k: v for k, v in self.base_env.items() if k != "ICODEX_TEST_GPU_TOKEN"}
        sc_fail, err_fail = await self._call("icodex_run", {"prompt": "x", "router_preset": "my-gpu"})
        self.assertTrue(err_fail)
        self.assertEqual(sc_fail["error"]["code"], "missing_provider_env_key")

    async def test_list_models_exposes_presets_without_secrets(self) -> None:
        sc, err = await self._call("icodex_list_models", {})
        self.assertFalse(err, sc)
        self.assertEqual(sc["models"][0]["id"], "gpt-5.4")
        self.assertEqual(sc["router_presets"][0]["name"], "my-gpu")
        self.assertTrue(sc["router_presets"][0]["ready"])
        self.assertNotIn("super-secret-gpu-token-value", json.dumps(sc))

    async def test_threads_resume_fork_list_read_archive(self) -> None:
        sc1, err1 = await self._call("icodex_run", {"prompt": "first"})
        self.assertFalse(err1)
        tid = sc1["thread_id"]

        sc_res, err_res = await self._call("icodex_run", {"prompt": "second", "thread_id": tid})
        self.assertFalse(err_res)
        self.assertEqual(sc_res["thread_id"], tid)

        sc_fork, err_fork = await self._call("icodex_run", {"prompt": "branched", "fork_from_thread_id": tid})
        self.assertFalse(err_fork)
        self.assertNotEqual(sc_fork["thread_id"], tid)

        sc_list, err_list = await self._call("icodex_threads", {"action": "list"})
        self.assertFalse(err_list)
        self.assertGreaterEqual(len(sc_list["threads"]), 2)

        sc_read, err_read = await self._call("icodex_threads", {"action": "read", "thread_id": tid})
        self.assertFalse(err_read)
        self.assertEqual(sc_read["thread"]["id"], tid)

        sc_arch, err_arch = await self._call("icodex_threads", {"action": "archive", "thread_id": tid})
        self.assertFalse(err_arch)
        self.assertTrue(sc_arch["result"]["archived"])

    async def test_hybrid_timeout_promotion_progress_and_wait(self) -> None:
        notifs: list = []
        sc, err = await self._call(
            "icodex_run",
            {"prompt": "SLOW_COMPLETE", "timeout_seconds": 0.25},
            progress_token="tok-1",
            notifications=notifs,
        )
        self.assertFalse(err, sc)
        self.assertEqual(sc["status"], "running")
        self.assertTrue(sc["promoted"])
        self.assertEqual(sc["promotion_reason"], "timeout_promoted")
        self.assertIn("part-1", sc["partial_text"])
        self.assertTrue(any(n.get("method") == "notifications/progress" for n in notifs))

        # Background task keeps running and finishes via icodex_job_wait!
        waited, err_w = await self._call("icodex_job_wait", {"job_id": sc["job_id"], "timeout_seconds": 5.0})
        self.assertFalse(err_w, waited)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["text"], "part-1 part-2")

    async def test_cancel_via_job_cancel_and_mcp_cancelled_notification(self) -> None:
        sc, err = await self._call("icodex_run", {"prompt": "WAIT_INTERRUPT", "async_mode": True})
        self.assertFalse(err, sc)
        self.assertEqual(sc["status"], "running")
        cancelled, err_c = await self._call("icodex_job_cancel", {"job_id": sc["job_id"]})
        self.assertFalse(err_c, cancelled)
        self.assertEqual(cancelled["status"], "cancelled")

        # Also test MCP notifications/cancelled interrupting an in-flight sync request
        call_task = asyncio.create_task(
            self._call("icodex_run", {"prompt": "WAIT_INTERRUPT", "timeout_seconds": 10.0}, req_id=77)
        )
        await asyncio.sleep(0.2)
        await self.proto.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 77}}
        )
        sc_int, _ = await call_task
        self.assertIn(sc_int["status"], ("cancelled", "interrupted"))

    async def test_fail_closed_server_request_declines(self) -> None:
        sc, err = await self._call("icodex_run", {"prompt": "TRIGGER_APPROVALS"})
        self.assertFalse(err, sc)
        declines = json.loads(sc["text"])["declines"]
        self.assertEqual(declines["item/commandExecution/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(declines["item/fileChange/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(declines["item/tool/requestUserInput"]["result"], {"answers": {}})
        self.assertEqual(declines["mcpServer/elicitation/request"]["result"], {"action": "decline"})
        self.assertEqual(declines["item/permissions/requestApproval"]["result"], {"permissions": {}, "scope": "turn"})
        self.assertFalse(declines["item/tool/call"]["result"]["success"])
        self.assertIn("denied", declines["applyPatchApproval"]["result"]["decision"])
        self.assertIn("denied", declines["execCommandApproval"]["result"]["decision"])
        self.assertEqual(declines["unknown/customRequest"]["error"]["code"], -32601)
        self.assertEqual(len(sc["declined_server_requests"]), 9)

    async def test_security_guards_sandbox_allowed_roots_and_recursion(self) -> None:
        # 1. Sandbox ceiling blocks danger-full-access when max is workspace-write
        sc, err = await self._call("icodex_run", {"prompt": "hi", "sandbox": "danger-full-access"})
        self.assertTrue(err)
        self.assertEqual(sc["error"]["code"], "sandbox_ceiling_exceeded")

        # 2. Allowed roots blocks outside directory AND symlink escape
        sc_out, err_out = await self._call("icodex_run", {"prompt": "hi", "cwd": str(self.outside_dir)})
        self.assertTrue(err_out)
        self.assertEqual(sc_out["error"]["code"], "cwd_outside_allowed_roots")

        escape_link = self.workspace / "escape_link"
        os.symlink(self.outside_dir, escape_link)
        sc_sym, err_sym = await self._call("icodex_run", {"prompt": "hi", "cwd": str(escape_link)})
        self.assertTrue(err_sym)
        self.assertEqual(sc_sym["error"]["code"], "cwd_outside_allowed_roots")

        # 3. Recursion depth guard
        self.ctx.security = SecurityConfig(
            allowed_roots=(self.workspace,),
            max_depth=2,
            current_depth=2,
        )
        sc_rec, err_rec = await self._call("icodex_run", {"prompt": "hi"})
        self.assertTrue(err_rec)
        self.assertEqual(sc_rec["error"]["code"], "recursion_limit_exceeded")

    async def test_minimal_and_project_homes_isolation_and_tmp_rejection(self) -> None:
        # /tmp CODEX_HOME must be rejected!
        with self.assertRaises(PolicyError) as ctx_err:
            prepare_minimal_home(Path("/tmp/bad-homes"), self.shared_dir, self.mock_codex)
        self.assertEqual(ctx_err.exception.code, "invalid_codex_home")

        min_home = prepare_minimal_home(self.homes_dir, self.shared_dir, self.mock_codex)
        self.assertFalse((min_home / "AGENTS.md").exists())
        self.assertFalse((min_home / "hooks.json").exists())
        self.assertTrue((min_home / "auth.json").is_symlink())
        self.assertEqual(os.readlink(min_home / "rules"), str(self.shared_dir / "rules-no-prompt"))

        proj_home = prepare_project_home(self.homes_dir, self.shared_dir, self.workspace, self.mock_codex)
        self.assertTrue((proj_home / "AGENTS.md").is_file())
        agents_text = (proj_home / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Base project rules.", agents_text)
        self.assertNotIn("caveman compress", agents_text)
        self.assertEqual(os.readlink(proj_home / "rules"), str(self.shared_dir / "rules-no-prompt"))
        self.assertFalse((self.workspace / ".iwiki.toml").exists())

        # Calling icodex_run with project profile disables nested MCP servers by default
        sc, err = await self._call("icodex_run", {"prompt": "proj check", "context_profile": "project"})
        self.assertFalse(err, sc)
        parsed = json.loads(sc["text"])
        self.assertEqual(parsed["config"]["mcp_servers"]["iwiki"]["enabled"], False)
        self.assertFalse((self.workspace / ".iwiki.toml").exists())

    async def test_exec_command_review_exec_fallback_worktree_and_orchestration(self) -> None:
        # 1. icodex_exec_command
        sc_cmd, err_cmd = await self._call("icodex_exec_command", {"command": ["echo", "hello"]})
        self.assertFalse(err_cmd, sc_cmd)
        self.assertEqual(sc_cmd["exit_code"], 0)
        self.assertIn("SP=readOnly", sc_cmd["stdout"])

        # 2. icodex_review
        sc_rev, err_rev = await self._call("icodex_review", {"target_type": "baseBranch", "branch": "master"})
        self.assertFalse(err_rev, sc_rev)
        self.assertIn("REVIEW_OK target=baseBranch branch=master", sc_rev["text"])

        # 3. backend="exec" fallback
        sc_exec, err_exec = await self._call(
            "icodex_run",
            {"prompt": "hello exec", "backend": "exec", "model": "gpt-5.4", "reasoning_effort": "low"},
        )
        self.assertFalse(err_exec, sc_exec)
        self.assertEqual(sc_exec["backend"], "exec")
        self.assertIn("EXEC_OK", sc_exec["text"])

        # 4. worktree=true (with real temp git repo inside allowed workspace)
        repo_dir = self.workspace / "sample-repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
        (repo_dir / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)

        sc_wt, err_wt = await self._call(
            "icodex_run",
            {"prompt": "in wt", "cwd": str(repo_dir), "worktree": True, "keep_worktree": False},
        )
        self.assertFalse(err_wt, sc_wt)
        self.assertTrue(sc_wt["worktree_path"])
        self.assertFalse(Path(sc_wt["worktree_path"]).exists(), "keep_worktree=False must clean up")

        # 5. Wrapper orchestration: icodex_run_task & icodex_orchestrate
        sc_rt, err_rt = await self._call(
            "icodex_run_task", {"topic": "demo-topic", "task_id": "t1", "cwd": str(self.workspace)}
        )
        self.assertFalse(err_rt, sc_rt)
        self.assertTrue(sc_rt["parsed"]["ok"])
        self.assertTrue(sc_rt["parsed"]["profiles_is_symlink"])
        self.assertEqual(sc_rt["parsed"]["depth"], "1")
        self.assertIn("run-task", sc_rt["parsed"]["argv"])
        self.assertFalse((self.workspace / ".iwiki.toml").exists())

        sc_orch, err_orch = await self._call(
            "icodex_orchestrate", {"topic": "demo-topic", "cwd": str(self.workspace)}
        )
        self.assertFalse(err_orch, sc_orch)
        self.assertIn("orchestrate", sc_orch["parsed"]["argv"])

        # Async cancel on slow orchestration
        sc_slow, err_slow = await self._call(
            "icodex_orchestrate", {"topic": "slow-topic", "cwd": str(self.workspace), "async_mode": True}
        )
        self.assertFalse(err_slow, sc_slow)
        self.assertEqual(sc_slow["status"], "running")
        sc_can, err_can = await self._call("icodex_job_cancel", {"job_id": sc_slow["job_id"]})
        self.assertFalse(err_can, sc_can)
        self.assertEqual(sc_can["status"], "cancelled")

    async def test_app_server_crash_auto_recovers_and_invalid_timeouts_rejected(self) -> None:
        # Invalid timeouts rejected cleanly
        for bad in (-1, 0, True, "fast"):
            sc_bad, err_bad = await self._call("icodex_run", {"prompt": "hi", "timeout_seconds": bad})
            self.assertTrue(err_bad, f"timeout={bad!r} must fail")
            self.assertEqual(sc_bad["error"]["code"], "invalid_arguments")

        # Establish initial warm PID
        sc1, err1 = await self._call("icodex_run", {"prompt": "before crash"})
        self.assertFalse(err1)
        pid1 = json.loads(sc1["text"])["pid"]

        # Trigger hard crash of app-server mid-turn
        sc_crash, err_crash = await self._call("icodex_run", {"prompt": "CRASH_NOW"})
        self.assertTrue(err_crash)
        self.assertEqual(sc_crash["status"], "failed")

        # Next call must auto-recover by spawning a fresh warm app-server with new PID
        sc2, err2 = await self._call("icodex_run", {"prompt": "after crash"})
        self.assertFalse(err2, sc2)
        pid2 = json.loads(sc2["text"])["pid"]
        self.assertNotEqual(pid1, pid2)

    async def test_exec_fallback_flag_injection_and_option_forwarding(self) -> None:
        extra_dir = self.workspace / "extra-writable"
        extra_dir.mkdir()
        # Prompt starting with `--` must be separated by `--` and never treated as a CLI flag
        sc, err = await self._call(
            "icodex_run",
            {
                "prompt": "--dangerously-bypass-approvals-and-sandbox",
                "backend": "exec",
                "sandbox": "workspace-write",
                "network_access": True,
                "writable_roots": [str(extra_dir)],
                "developer_instructions": "Be terse",
                "context_profile": "project",
                "disable_nested_mcp": True,
            },
        )
        self.assertFalse(err, sc)
        text = sc["text"]
        self.assertIn(" -- ", text)
        self.assertIn(f"--add-dir {extra_dir}", text)
        self.assertIn("sandbox_workspace_write.network_access=true", text)
        self.assertIn('developer_instructions="Be terse"', text)
        self.assertIn("mcp_servers.iwiki.enabled=false", text)
        self.assertTrue(text.endswith("prompt=--dangerously-bypass-approvals-and-sandbox"))

    async def test_review_effort_int_validation_env_guard_and_thread_safety(self) -> None:
        # 1. icodex_review forwards reasoning_effort via thread config
        sc_rev, err_rev = await self._call(
            "icodex_review",
            {"target_type": "baseBranch", "branch": "main", "reasoning_effort": "xhigh"},
        )
        self.assertFalse(err_rev, sc_rev)
        self.assertEqual(sc_rev["reasoning_effort"], "xhigh")
        self.assertIn("effort=xhigh", sc_rev["text"])

        # 2. Boolean/negative integer args and reserved env overrides rejected fail-closed
        for bad_args in (
            {"command": ["true"], "timeout_ms": True},
            {"command": ["true"], "timeout_ms": -5},
            {"command": ["true"], "output_bytes_cap": False},
            {"command": ["true"], "env": {"ICODEX_MCP_DEPTH": "0"}},
            {"command": ["true"], "env": {"ICODEX_MCP_MAX_DEPTH": "99"}},
            {"command": ["true"], "env": {"CODEX_HOME": "/tmp/evil"}},
            {"command": ["true"], "env": {"BAD_VAL": 123}},
        ):
            sc_b, err_b = await self._call("icodex_exec_command", bad_args)
            self.assertTrue(err_b, f"expected error for {bad_args}")
            self.assertIn(sc_b["error"]["code"], ("invalid_arguments", "forbidden_env_override"))

        sc_ml, err_ml = await self._call("icodex_list_models", {"limit": True})
        self.assertTrue(err_ml)
        self.assertEqual(sc_ml["error"]["code"], "invalid_arguments")

        sc_th, err_th = await self._call("icodex_threads", {"action": "list", "limit": False})
        self.assertTrue(err_th)
        self.assertEqual(sc_th["error"]["code"], "invalid_arguments")

        # 3. Stale early events on a resumed thread do not prematurely finish the next turn,
        # and concurrent turns on the same thread_id fail closed with thread_busy.
        sc_seed, err_seed = await self._call("icodex_run", {"prompt": "seed thread"})
        self.assertFalse(err_seed, sc_seed)
        tid = sc_seed["thread_id"]
        proc = next(iter(self.pool._processes.values()))
        await proc._dispatch_message(
            {
                "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": "stale-old-turn", "status": "completed"}},
            }
        )
        # Start a slow turn on tid in async mode; stale event must NOT complete it immediately
        sc_slow, err_slow = await self._call(
            "icodex_run",
            {"prompt": "SLOW_COMPLETE", "thread_id": tid, "async_mode": True},
        )
        self.assertFalse(err_slow, sc_slow)
        self.assertEqual(sc_slow["status"], "running")

        # Concurrent run on the same active thread_id must fail closed with thread_busy
        sc_busy, err_busy = await self._call(
            "icodex_run",
            {"prompt": "second concurrent turn", "thread_id": tid},
        )
        self.assertTrue(err_busy, sc_busy)
        self.assertEqual(sc_busy["error"]["code"], "thread_busy")

        # Finish the original slow turn cleanly
        sc_done, err_done = await self._call(
            "icodex_job_wait", {"job_id": sc_slow["job_id"], "timeout_seconds": 5.0}
        )
        self.assertFalse(err_done, sc_done)
        self.assertEqual(sc_done["status"], "completed")
        self.assertEqual(sc_done["text"], "part-1 part-2")

    async def test_start_cancellation_cleans_up_process_and_homes_sync(self) -> None:
        # 1. Cancelling AppServerProcess.start() via CancelledError must terminate child process
        slow_script = self.workspace / "hang_init.py"
        slow_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        proc = AppServerProcess(["python3", str(slow_script)], cwd=self.workspace, env=dict(os.environ))
        task = asyncio.create_task(proc.start(init_timeout=10.0))
        await asyncio.sleep(0.15)
        pid = proc.pid
        self.assertIsNotNone(pid)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

        # 2. prepare_minimal_home removes real unwanted dirs; prepare_project_home syncs shared config
        min_home = prepare_minimal_home(self.homes_dir, self.shared_dir, self.mock_codex)
        rogue_dir = min_home / "hooks"
        rogue_dir.mkdir(exist_ok=True)
        (rogue_dir / "x.py").write_text("# rogue\n", encoding="utf-8")
        prepare_minimal_home(self.homes_dir, self.shared_dir, self.mock_codex)
        self.assertFalse(rogue_dir.exists())

        proj_home = prepare_project_home(self.homes_dir, self.shared_dir, self.workspace, self.mock_codex)
        (self.shared_dir / "config.toml").write_text(
            (self.shared_dir / "config.toml").read_text(encoding="utf-8")
            + '\n[model_providers.new_prov]\nbase_url = "https://example.invalid/v1"\n',
            encoding="utf-8",
        )
        prepare_project_home(self.homes_dir, self.shared_dir, self.workspace, self.mock_codex)
        synced = (proj_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[model_providers.new_prov]", synced)
        self.assertIn(f'[projects."{self.workspace.resolve()}"]', synced)

        # 3. resolve_router_preset fails closed on missing env_http_headers variable
        (self.shared_dir / "router.toml").write_text(
            (self.shared_dir / "router.toml").read_text(encoding="utf-8")
            + '\n[presets.hdr-only]\nmodel = "m1"\nmodel_provider = "hp"\n'
            + '[presets.hdr-only.providers.hp]\nbase_url = "https://example.invalid/v1"\n'
            + 'env_http_headers = { "X-Api-Key" = "MISSING_HDR_TOKEN" }\n',
            encoding="utf-8",
        )
        with self.assertRaises(PolicyError) as ctx_err:
            resolve_router_preset(self.shared_dir, "hdr-only", {})
        self.assertEqual(ctx_err.exception.code, "missing_provider_env_key")


if __name__ == "__main__":
    unittest.main(verbosity=2)
