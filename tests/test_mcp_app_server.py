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
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = REPO_ROOT / "icodex-mcp"
for _p in (str(MCP_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app_server_client import AppServerPool, AppServerProcess, TurnCollector
from homes import prepare_minimal_home, prepare_project_home, resolve_router_preset
from jobs import JobManager
from protocol import MCPProtocol
from security import PolicyError, SecurityConfig
from tools import RuntimeContext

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
    if "COMMENTARY_EXEC" in prompt:
        print(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "em1", "type": "agent_message", "phase": "commentary", "text": "Checking files..."},
                }
            ),
            flush=True,
        )
        print(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "em2", "type": "agent_message", "phase": "final_answer", "text": '{"ok": true, "mode": "exec"}'},
                }
            ),
            flush=True,
        )
        sys.exit(0)
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": (
                        f"EXEC_OK cwd={os.getcwd()} args={' '.join(args[:-1])} "
                        f"fw_url={os.environ.get('FRAMEWORK_WEBSEARCH_URL', '')} "
                        f"fw_tok_set={bool(os.environ.get('FRAMEWORK_WEBSEARCH_TOKEN'))} "
                        f"iwiki_tok_set={bool(os.environ.get('IWIKI_REMOTE_TOKEN'))} "
                        f"prompt={prompt}"
                    ),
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
steered_inputs = {}
steer_events = {}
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


def run_turn_async(thread_id, turn_id, prompt, full_input, model, effort, sandbox_policy, thread_meta):
    if "COMMENTARY_AND_JSON" in prompt:
        send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "c1", "type": "agentMessage", "phase": "commentary"}}})
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "c1", "delta": "Inspecting workspace..."}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "c1", "type": "agentMessage", "phase": "commentary", "text": "Inspecting workspace..."}}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "cmd1", "type": "commandExecution", "command": "ls"}}})
        final_json = json.dumps({"answer": 42, "status": "ok"})
        send({"method": "item/started", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "f1", "type": "agentMessage", "phase": "final_answer"}}})
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "f1", "delta": final_json}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "f1", "type": "agentMessage", "phase": "final_answer", "text": final_json}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

    if "LEGACY_UNPHASED" in prompt:
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "u1", "type": "agentMessage", "text": "Let me run a check first."}}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "u2", "type": "commandExecution", "command": "git status"}}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "u3", "type": "agentMessage", "text": "Final unphased answer."}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

    if "STEER_WAIT" in prompt:
        ev = steer_events.setdefault(turn_id, threading.Event())
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "s1", "delta": "waiting-for-steer"}})
        ev.wait(timeout=5.0)
        if turn_id in interrupted_turns:
            send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "interrupted"}}})
            return
        steered = steered_inputs.get(turn_id, [])
        text = json.dumps({"steered": True, "steered_inputs": steered}, sort_keys=True)
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "s2", "type": "agentMessage", "phase": "final_answer", "text": text}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turnId": turn_id, "turn": {"id": turn_id, "status": "completed"}}})
        return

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
        "input": full_input,
        "model": model or thread_meta.get("model"),
        "effort": effort,
        "provider": thread_meta.get("modelProvider"),
        "config": thread_meta.get("config"),
        "cwd": thread_meta.get("cwd"),
        "sandbox_policy": sandbox_policy,
        "fw_url": os.environ.get("FRAMEWORK_WEBSEARCH_URL"),
        "fw_tok_set": bool(os.environ.get("FRAMEWORK_WEBSEARCH_TOKEN")),
        "iwiki_remote_tok_set": bool(os.environ.get("IWIKI_REMOTE_TOKEN")),
        "iwiki_llm_key_set": bool(os.environ.get("IWIKI_LLM_KEY")),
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
    elif method == "thread/delete":
        tid = params["threadId"]
        threads.pop(tid, None)
        send({"id": req_id, "result": {}})
    elif method == "turn/start":
        turn_counter += 1
        turn_id = f"turn-{turn_counter}"
        tid = params["threadId"]
        full_input = params.get("input") or []
        prompt = full_input[0]["text"] if full_input else ""
        send({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        t = threading.Thread(
            target=run_turn_async,
            args=(tid, turn_id, prompt, full_input, params.get("model"), params.get("effort"), params.get("sandboxPolicy"), threads.get(tid, {})),
            daemon=True,
        )
        t.start()
    elif method == "turn/steer":
        expected_tid = params.get("expectedTurnId")
        steer_in = params.get("input") or []
        steered_inputs.setdefault(expected_tid, []).append(steer_in)
        ev = steer_events.setdefault(expected_tid, threading.Event())
        ev.set()
        send({"id": req_id, "result": {"turnId": expected_tid}})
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

        # Only wire the iwiki servers explicitly configured by each test.
        self.base_env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("ICODEX_IWIKI_", "IWIKI_"))
        }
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

    async def test_iwiki_wiring_in_project_profile_and_enable_iwiki(self) -> None:
        # Configure both remote and local iwiki env vars + an extra non-iwiki MCP server in shared config
        (self.shared_dir / "config.toml").write_text(
            'model = "gpt-5.4"\n[mcp_servers.other_mcp]\ncommand = "other-mcp"\n',
            encoding="utf-8",
        )
        fake_iwiki_cmd = self._test_parent / "fake-iwiki-mcp"
        fake_iwiki_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_iwiki_cmd.chmod(0o755)
        self.ctx.base_env = dict(self.base_env)
        self.ctx.base_env.update(
            {
                "ICODEX_IWIKI_REMOTE_URL": "https://wiki.example.com/mcp",
                "ICODEX_IWIKI_REMOTE_TOKEN": "iwiki-remote-secret-999",
                "ICODEX_IWIKI_COMMAND": str(fake_iwiki_cmd),
                "ICODEX_IWIKI_BASE_DIR": str(self._test_parent / "wiki-base"),
                "ICODEX_IWIKI_LLM_BASE_URL": "https://llm.example.com/v1",
                "ICODEX_IWIKI_LLM_KEY": "iwiki-llm-secret-888",
                "ICODEX_IWIKI_EMBED_MODEL": "text-embedding-3-small",
            }
        )

        # 1. minimal profile never wires iwiki and rejects enable_iwiki=True
        min_home = prepare_minimal_home(self.homes_dir, self.shared_dir, self.mock_codex)
        self.assertNotIn("iwiki", (min_home / "config.toml").read_text(encoding="utf-8"))
        sc_min_err, err_min = await self._call(
            "icodex_run",
            {"prompt": "hi", "context_profile": "minimal", "enable_iwiki": True},
        )
        self.assertTrue(err_min)
        self.assertEqual(sc_min_err["error"]["code"], "invalid_arguments")

        # 2. project profile wires [mcp_servers.iwiki-remote] and [mcp_servers.iwiki-local]
        #    with IWIKI_PROJECT_DIR=<project_root> and NEVER auto-creates .iwiki.toml in workspace!
        iwiki_proj = self.workspace / "iwiki-proj"
        iwiki_proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=iwiki_proj, check=True)
        proj_home = prepare_project_home(
            self.homes_dir, self.shared_dir, iwiki_proj, self.mock_codex, env=self.ctx.base_env
        )
        self.assertFalse((iwiki_proj / ".iwiki.toml").exists())
        self.assertFalse((proj_home / ".iwiki.toml").exists())
        cfg_text = (proj_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.iwiki-remote]", cfg_text)
        self.assertIn('url = "https://wiki.example.com/mcp"', cfg_text)
        self.assertIn('bearer_token_env_var = "IWIKI_REMOTE_TOKEN"', cfg_text)
        self.assertIn("[mcp_servers.iwiki-local]", cfg_text)
        self.assertIn(f'IWIKI_PROJECT_DIR = "{iwiki_proj.resolve()}"', cfg_text)
        self.assertIn('IWIKI_EMBED_MODEL = "text-embedding-3-small"', cfg_text)
        self.assertNotIn("iwiki-remote-secret-999", cfg_text)
        self.assertNotIn("iwiki-llm-secret-888", cfg_text)
        self.assertIn("Remote iwiki project scope", (proj_home / "AGENTS.md").read_text(encoding="utf-8"))

        # 3. Existing .iwiki.toml in workspace is symlinked (never overwritten)
        iwiki_toml = iwiki_proj / ".iwiki.toml"
        iwiki_toml.write_text('read = ["icodex"]\nwrite = ["icodex"]\nprimary = "icodex"\n', encoding="utf-8")
        prepare_project_home(
            self.homes_dir, self.shared_dir, iwiki_proj, self.mock_codex, env=self.ctx.base_env
        )
        self.assertTrue((proj_home / ".iwiki.toml").is_symlink())
        self.assertEqual(os.readlink(proj_home / ".iwiki.toml"), str(iwiki_toml.resolve()))

        # 4. disable_nested_mcp=True (default) disables iwiki + other_mcp
        sc_def, err_def = await self._call("icodex_run", {"prompt": "p1", "cwd": str(iwiki_proj), "context_profile": "project"})
        self.assertFalse(err_def, sc_def)
        p_def = json.loads(sc_def["text"])
        self.assertEqual(p_def["config"]["mcp_servers"]["iwiki-remote"]["enabled"], False)
        self.assertEqual(p_def["config"]["mcp_servers"]["iwiki-local"]["enabled"], False)
        self.assertEqual(p_def["config"]["mcp_servers"]["other_mcp"]["enabled"], False)
        self.assertTrue(p_def["iwiki_remote_tok_set"])
        self.assertTrue(p_def["iwiki_llm_key_set"])

        # 5. disable_nested_mcp=True + enable_iwiki=True keeps iwiki enabled with read-only approval allowlist while disabling other_mcp
        sc_en, err_en = await self._call(
            "icodex_run",
            {"prompt": "p2", "cwd": str(iwiki_proj), "context_profile": "project", "disable_nested_mcp": True, "enable_iwiki": True},
        )
        self.assertFalse(err_en, sc_en)
        p_en = json.loads(sc_en["text"])
        for srv_name in ("iwiki-remote", "iwiki-local"):
            srv_cfg = p_en["config"]["mcp_servers"][srv_name]
            self.assertNotEqual(srv_cfg.get("enabled"), False)
            self.assertEqual(srv_cfg["default_tools_approval_mode"], "auto")
            self.assertEqual(srv_cfg["tools"]["wiki_bind"]["approval_mode"], "approve")
            self.assertEqual(srv_cfg["tools"]["wiki_status"]["approval_mode"], "approve")
            self.assertEqual(srv_cfg["tools"]["wiki_search"]["approval_mode"], "approve")
            self.assertEqual(srv_cfg["tools"]["wiki_read_page"]["approval_mode"], "approve")
            self.assertEqual(srv_cfg["tools"]["wiki_set_domain_grant"]["approval_mode"], "prompt")
            self.assertEqual(srv_cfg["tools"]["wiki_revoke_domain_grant"]["approval_mode"], "prompt")
            self.assertNotIn("wiki_write_page", srv_cfg["tools"])
        self.assertEqual(p_en["config"]["mcp_servers"]["other_mcp"]["enabled"], False)

        # 6. disable_nested_mcp=False + enable_iwiki=False disables only iwiki*
        sc_dis, err_dis = await self._call(
            "icodex_run",
            {"prompt": "p3", "cwd": str(iwiki_proj), "context_profile": "project", "disable_nested_mcp": False, "enable_iwiki": False},
        )
        self.assertFalse(err_dis, sc_dis)
        p_dis = json.loads(sc_dis["text"])
        self.assertEqual(p_dis["config"]["mcp_servers"]["iwiki-remote"]["enabled"], False)
        self.assertEqual(p_dis["config"]["mcp_servers"]["iwiki-local"]["enabled"], False)
        self.assertNotIn("other_mcp", p_dis["config"]["mcp_servers"])

        # 7. Postgres .iwiki.toml requires ICODEX_IWIKI_DB_PASSWORD for local server
        iwiki_toml.write_text('read = ["icodex"]\n[storage]\ntype = "postgres"\n', encoding="utf-8")
        prepare_project_home(
            self.homes_dir, self.shared_dir, iwiki_proj, self.mock_codex, env=self.ctx.base_env
        )
        pg_no_pw = (proj_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.iwiki-remote]", pg_no_pw)
        self.assertNotIn("[mcp_servers.iwiki-local]", pg_no_pw)

        self.ctx.base_env["ICODEX_IWIKI_DB_PASSWORD"] = "pg-secret-777"
        prepare_project_home(
            self.homes_dir, self.shared_dir, iwiki_proj, self.mock_codex, env=self.ctx.base_env
        )
        pg_with_pw = (proj_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.iwiki-local]", pg_with_pw)
        self.assertNotIn("pg-secret-777", pg_with_pw)

    async def test_search_policy_modes_router_precedence_and_framework_search(self) -> None:
        fake_search_bin = self._test_parent / "framework-search-mcp"
        fake_search_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_search_bin.chmod(0o755)

        (self.shared_dir / "router.toml").write_text(
            '[presets.fw-search]\nmodel = "glm-5"\nmodel_provider = "gpu_edge"\nsearch_mode = "framework"\n'
            '[presets.fw-search.providers.gpu_edge]\nbase_url = "https://gpu.example/v1"\n'
            'env_key = "ICODEX_TEST_GPU_TOKEN"\nwire_api = "responses"\n'
            '\n[presets.fw-inherit]\nmodel = "glm-5"\nmodel_provider = "gpu_edge"\nsearch_mode = "inherit"\n'
            '[presets.fw-inherit.providers.gpu_edge]\nbase_url = "https://gpu.example/v1"\n'
            'env_key = "ICODEX_TEST_GPU_TOKEN"\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        self.ctx.base_env = dict(self.base_env)
        self.ctx.base_env.update(
            {
                "ICODEX_SEARCH_MODE": "disabled",
                "ICODEX_ROUTER_SEARCH_MODE": "disabled",
                "ICODEX_SEARCH_MCP_COMMAND": str(fake_search_bin),
                "ICODEX_SEARCH_API_URL": "https://search.example.com/v1/websearch",
                "ICODEX_SEARCH_API_ENV_KEY": "ICODEX_TEST_SEARCH_TOKEN",
                "ICODEX_TEST_SEARCH_TOKEN": "fw-search-secret-token-xyz",
            }
        )

        # 1. Unrouted run inherits ICODEX_SEARCH_MODE=disabled -> web_search="disabled"
        sc_dis, err_dis = await self._call("icodex_run", {"prompt": "search disabled"})
        self.assertFalse(err_dis, sc_dis)
        p_dis = json.loads(sc_dis["text"])
        self.assertEqual(sc_dis["search_mode"], "disabled")
        self.assertEqual(p_dis["config"]["web_search"], "disabled")
        self.assertFalse(p_dis["fw_tok_set"])

        # 2. Routed run with preset search_mode="framework" wires framework-search MCP + env
        sc_fw, err_fw = await self._call(
            "icodex_run",
            {"prompt": "search fw", "router_preset": "fw-search", "context_profile": "project", "disable_nested_mcp": True},
        )
        self.assertFalse(err_fw, sc_fw)
        p_fw = json.loads(sc_fw["text"])
        self.assertEqual(sc_fw["search_mode"], "framework")
        self.assertEqual(p_fw["config"]["web_search"], "disabled")
        self.assertEqual(p_fw["config"]["mcp_servers"]["framework-search"]["command"], str(fake_search_bin))
        self.assertEqual(
            p_fw["config"]["mcp_servers"]["framework-search"]["env_vars"],
            ["FRAMEWORK_WEBSEARCH_URL", "FRAMEWORK_WEBSEARCH_TOKEN"],
        )
        self.assertEqual(
            p_fw["config"]["mcp_servers"]["framework-search"]["default_tools_approval_mode"],
            "approve",
        )
        self.assertEqual(p_fw["fw_url"], "https://search.example.com/v1/websearch")
        self.assertTrue(p_fw["fw_tok_set"])

        # 3. Preset explicit search_mode="inherit" overrides ICODEX_ROUTER_SEARCH_MODE="disabled"
        sc_inh, err_inh = await self._call("icodex_run", {"prompt": "search inh", "router_preset": "fw-inherit"})
        self.assertFalse(err_inh, sc_inh)
        p_inh = json.loads(sc_inh["text"])
        self.assertEqual(sc_inh["search_mode"], "inherit")
        self.assertNotIn("web_search", p_inh["config"])

        # 4. Per-call web_search="cached" and search_mode="framework" on exec fallback
        sc_cached, err_cached = await self._call("icodex_run", {"prompt": "cached", "web_search": "cached"})
        self.assertFalse(err_cached, sc_cached)
        self.assertEqual(json.loads(sc_cached["text"])["config"]["web_search"], "cached")

        sc_exec_fw, err_exec_fw = await self._call(
            "icodex_run", {"prompt": "exec fw", "backend": "exec", "search_mode": "framework"}
        )
        self.assertFalse(err_exec_fw, sc_exec_fw)
        self.assertIn('web_search="disabled"', sc_exec_fw["text"])
        self.assertIn(f'mcp_servers.framework-search.command="{fake_search_bin}"', sc_exec_fw["text"])
        self.assertIn('mcp_servers.framework-search.default_tools_approval_mode="approve"', sc_exec_fw["text"])
        self.assertIn("fw_url=https://search.example.com/v1/websearch", sc_exec_fw["text"])
        self.assertIn("fw_tok_set=True", sc_exec_fw["text"])

        # 5. Conflicting search_mode + web_search fails closed
        sc_conf, err_conf = await self._call(
            "icodex_run", {"prompt": "bad", "search_mode": "framework", "web_search": "live"}
        )
        self.assertTrue(err_conf)
        self.assertEqual(sc_conf["error"]["code"], "search_mode_conflict")

        # 6. Invalid framework URL fails closed
        self.ctx.base_env["ICODEX_SEARCH_API_URL"] = "http://insecure.example/v1/websearch"
        sc_url, err_url = await self._call("icodex_run", {"prompt": "bad url", "search_mode": "framework"})
        self.assertTrue(err_url)
        self.assertEqual(sc_url["error"]["code"], "invalid_framework_search_config")

        # 7. icodex_list_models exposes search_mode and icodex_status exposes non-secret summary
        sc_lm, err_lm = await self._call("icodex_list_models", {})
        self.assertFalse(err_lm)
        by_name = {p["name"]: p for p in sc_lm["router_presets"]}
        self.assertEqual(by_name["fw-search"]["search_mode"], "framework")
        sc_st, err_st = await self._call("icodex_status", {})
        self.assertFalse(err_st)
        self.assertEqual(sc_st["search"]["search_mode"], "disabled")
        self.assertNotIn("fw-search-secret-token-xyz", json.dumps(sc_st))

    async def test_clean_final_text_commentary_separation_and_structured_output(self) -> None:
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "integer"}, "status": {"type": "string"}},
            "required": ["answer", "status"],
            "additionalProperties": False,
        }
        # 1. App Server phased commentary + final_answer JSON with output_schema
        sc, err = await self._call(
            "icodex_run", {"prompt": "COMMENTARY_AND_JSON", "output_schema": schema}
        )
        self.assertFalse(err, sc)
        self.assertEqual(sc["final_text"], '{"answer": 42, "status": "ok"}')
        self.assertEqual(sc["text"], '{"answer": 42, "status": "ok"}')
        self.assertEqual(sc["commentary"], ["Inspecting workspace..."])
        self.assertEqual(sc["structured_output"], {"answer": 42, "status": "ok"})

        # 2. Legacy unphased narration before tool call separated from post-tool final answer
        sc_leg, err_leg = await self._call("icodex_run", {"prompt": "LEGACY_UNPHASED"})
        self.assertFalse(err_leg, sc_leg)
        self.assertEqual(sc_leg["final_text"], "Final unphased answer.")
        self.assertEqual(sc_leg["text"], "Final unphased answer.")
        self.assertEqual(sc_leg["commentary"], ["Let me run a check first."])

        # 3. output_schema with non-JSON final answer does not crash, omits structured_output
        sc_nonjson, err_nonjson = await self._call(
            "icodex_run", {"prompt": "LEGACY_UNPHASED", "output_schema": schema}
        )
        self.assertFalse(err_nonjson, sc_nonjson)
        self.assertNotIn("structured_output", sc_nonjson)

        # 4. backend="exec" separates commentary and parses structured_output
        sc_ex, err_ex = await self._call(
            "icodex_run",
            {"prompt": "COMMENTARY_EXEC", "backend": "exec", "output_schema": schema},
        )
        self.assertFalse(err_ex, sc_ex)
        self.assertEqual(sc_ex["final_text"], '{"ok": true, "mode": "exec"}')
        self.assertEqual(sc_ex["text"], '{"ok": true, "mode": "exec"}')
        self.assertEqual(sc_ex["commentary"], ["Checking files..."])
        self.assertEqual(sc_ex["structured_output"], {"ok": True, "mode": "exec"})

    async def test_multimodal_images_validation_app_server_and_exec_fallback(self) -> None:
        img_file = self.workspace / "diagram.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        outside_img = self.outside_dir / "secret.png"
        outside_img.write_bytes(b"\x89PNG\r\n\x1a\n")
        escape_img_link = self.workspace / "escape.png"
        os.symlink(outside_img, escape_img_link)

        # 1. App Server accepts local relative path, https URL, and data:image URL
        sc, err = await self._call(
            "icodex_run",
            {
                "prompt": "inspect images",
                "images": [
                    "diagram.png",
                    "https://example.com/pic.png",
                    "data:image/png;base64,iVBORw0KGgo=",
                ],
            },
        )
        self.assertFalse(err, sc)
        parsed = json.loads(sc["text"])
        self.assertEqual(
            parsed["input"],
            [
                {"type": "text", "text": "inspect images"},
                {"type": "localImage", "path": str(img_file.resolve())},
                {"type": "image", "url": "https://example.com/pic.png"},
                {"type": "image", "url": "data:image/png;base64,iVBORw0KGgo="},
            ],
        )

        # 2. backend="exec" forwards --image for local files and rejects remote URLs
        sc_ex, err_ex = await self._call(
            "icodex_run",
            {"prompt": "exec img", "backend": "exec", "images": [str(img_file)]},
        )
        self.assertFalse(err_ex, sc_ex)
        self.assertIn(f"--image {img_file.resolve()}", sc_ex["text"])

        sc_ex_url, err_ex_url = await self._call(
            "icodex_run",
            {"prompt": "exec url", "backend": "exec", "images": ["https://example.com/a.png"]},
        )
        self.assertTrue(err_ex_url)
        self.assertEqual(sc_ex_url["error"]["code"], "invalid_arguments")

        # 3. Fail-closed security guards: outside allowed_roots, symlink escape, nonexistent, file://
        for bad_img, expected_code in (
            (str(outside_img), "image_outside_allowed_roots"),
            (str(escape_img_link), "image_outside_allowed_roots"),
            ("missing.png", "invalid_image"),
            (str(self.workspace), "invalid_image"),
            ("file:///etc/passwd", "invalid_image"),
        ):
            sc_b, err_b = await self._call("icodex_run", {"prompt": "hi", "images": [bad_img]})
            self.assertTrue(err_b, f"expected failure for {bad_img}")
            self.assertEqual(sc_b["error"]["code"], expected_code)

    async def test_job_steer_and_thread_delete(self) -> None:
        img_file = self.workspace / "steer.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")

        # 1. Start active async turn, steer it with text + image, wait for completion without cancellation
        sc_start, err_start = await self._call(
            "icodex_run", {"prompt": "STEER_WAIT", "async_mode": True}
        )
        self.assertFalse(err_start, sc_start)
        self.assertEqual(sc_start["status"], "running")
        job_id = sc_start["job_id"]
        tid = sc_start["thread_id"]

        # Deleting a thread with an active turn must fail closed with thread_busy
        sc_del_busy, err_del_busy = await self._call(
            "icodex_threads", {"action": "delete", "thread_id": tid}
        )
        self.assertTrue(err_del_busy)
        self.assertEqual(sc_del_busy["error"]["code"], "thread_busy")

        sc_steer, err_steer = await self._call(
            "icodex_job_steer",
            {"job_id": job_id, "prompt": "Focus only on parser.py", "images": ["steer.png"]},
        )
        self.assertFalse(err_steer, sc_steer)
        self.assertEqual(sc_steer["status"], "steered")
        self.assertEqual(sc_steer["job_id"], job_id)
        self.assertEqual(sc_steer["thread_id"], tid)

        sc_done, err_done = await self._call(
            "icodex_job_wait", {"job_id": job_id, "timeout_seconds": 5.0}
        )
        self.assertFalse(err_done, sc_done)
        self.assertEqual(sc_done["status"], "completed")
        steered_payload = json.loads(sc_done["final_text"])
        self.assertTrue(steered_payload["steered"])
        self.assertEqual(
            steered_payload["steered_inputs"][0],
            [
                {"type": "text", "text": "Focus only on parser.py"},
                {"type": "localImage", "path": str(img_file.resolve())},
            ],
        )

        # 2. Steer edge cases: completed job, unknown job, non-steerable exec job
        sc_fin, err_fin = await self._call(
            "icodex_job_steer", {"job_id": job_id, "prompt": "too late"}
        )
        self.assertTrue(err_fin)
        self.assertEqual(sc_fin["error"]["code"], "job_not_running")

        sc_unk, err_unk = await self._call(
            "icodex_job_steer", {"job_id": "job_does_not_exist", "prompt": "hi"}
        )
        self.assertTrue(err_unk)
        self.assertEqual(sc_unk["error"]["code"], "job_not_found")

        sc_slow_ex, err_slow_ex = await self._call(
            "icodex_run", {"prompt": "SLOW_EXEC", "backend": "exec", "async_mode": True}
        )
        self.assertFalse(err_slow_ex, sc_slow_ex)
        sc_ns, err_ns = await self._call(
            "icodex_job_steer", {"job_id": sc_slow_ex["job_id"], "prompt": "steer exec"}
        )
        self.assertTrue(err_ns)
        self.assertEqual(sc_ns["error"]["code"], "job_not_steerable")
        await self._call("icodex_job_cancel", {"job_id": sc_slow_ex["job_id"]})

        # 3. Once turn is done, action="delete" deletes the thread cleanly
        sc_del, err_del = await self._call(
            "icodex_threads", {"action": "delete", "thread_id": tid}
        )
        self.assertFalse(err_del, sc_del)
        self.assertEqual(sc_del["action"], "delete")
        self.assertTrue(sc_del["deleted"])
        sc_list, err_list = await self._call("icodex_threads", {"action": "list"})
        self.assertFalse(err_list)
        self.assertNotIn(tid, [t["id"] for t in sc_list["threads"]])

    async def test_profile_orchestration_model_effort_router_overrides(self) -> None:
        # 1. Forwarding through icodex_run_task and icodex_orchestrate
        sc_rt, err_rt = await self._call(
            "icodex_run_task",
            {
                "topic": "demo-topic",
                "task_id": "t1",
                "cwd": str(self.workspace),
                "model": "gpt-5.4-mini",
                "reasoning_effort": "high",
                "router_preset": "my-gpu",
            },
        )
        self.assertFalse(err_rt, sc_rt)
        argv_rt = sc_rt["parsed"]["argv"]
        self.assertIn("--model", argv_rt)
        self.assertIn("gpt-5.4-mini", argv_rt)
        self.assertIn("--reasoning-effort", argv_rt)
        self.assertIn("high", argv_rt)
        self.assertIn("--router-preset", argv_rt)
        self.assertIn("my-gpu", argv_rt)

        sc_orch, err_orch = await self._call(
            "icodex_orchestrate",
            {
                "topic": "demo-topic",
                "cwd": str(self.workspace),
                "reasoning_effort": "xhigh",
                "router_preset": "my-gpu",
            },
        )
        self.assertFalse(err_orch, sc_orch)
        argv_orch = sc_orch["parsed"]["argv"]
        self.assertNotIn("--model", argv_orch)
        self.assertIn("--reasoning-effort", argv_orch)
        self.assertIn("xhigh", argv_orch)
        self.assertIn("--router-preset", argv_orch)
        self.assertIn("my-gpu", argv_orch)

        # 2. Unknown router_preset fails closed before spawning runner
        sc_bad_p, err_bad_p = await self._call(
            "icodex_run_task",
            {"topic": "demo-topic", "task_id": "t1", "cwd": str(self.workspace), "router_preset": "nope"},
        )
        self.assertTrue(err_bad_p)
        self.assertEqual(sc_bad_p["error"]["code"], "unknown_router_preset")

        # 3. End-to-end test against REAL lib/profile/runner.py verifying overrides apply to thread/start & turn/start
        #    while omitted overrides preserve manifest defaults!
        shared_repo = self._test_parent / "real-shared-repo"
        shared_isolated = shared_repo / ".codex-isolated"
        target_repo = self._test_parent / "real-target"
        (shared_isolated / "profiles").mkdir(parents=True)
        (target_repo / "docs" / "profiles").mkdir(parents=True)
        for repo in (shared_repo, target_repo):
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

        registry_text = (
            "schema_version: 1\nregistry_version: 1\ndimensions:\n"
            "  capability:\n    comparator: gte\n    tiers:\n      - baseline\n      - strong\n"
            "  context:\n    comparator: gte\n    tiers:\n      - small\n      - medium\n"
            "  latency:\n    comparator: lte\n    tiers:\n      - low\n      - high\n"
            "  cost:\n    comparator: lte\n    tiers:\n      - low\n      - high\n"
            "  throughput:\n    comparator: gte\n    tiers:\n      - low\n      - high\n"
            "profiles:\n  fast:\n    model: gpt-5.4\n    effort: low\n    capacities:\n"
            "      capability: strong\n      context: medium\n      latency: low\n      cost: low\n      throughput: high\n"
        )
        registry_path = shared_isolated / "profiles" / "registry.yaml"
        registry_path.write_text(registry_text, encoding="utf-8")
        import hashlib as _hashlib

        registry_sha = _hashlib.sha256(registry_path.read_bytes()).hexdigest()
        (shared_isolated / "router.toml").write_text(
            '[presets.my-gpu]\nmodel = "glm-5"\nmodel_provider = "gpu_edge"\n'
            '[presets.my-gpu.providers.gpu_edge]\nbase_url = "https://gpu.example/v1"\n'
            'env_key = "ICODEX_TEST_GPU_TOKEN"\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=shared_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "registry"], cwd=shared_repo, check=True)

        (target_repo / "docs" / "context.md").write_text("# context\n", encoding="utf-8")
        (target_repo / "docs" / "profiles" / "demo-topic.yaml").write_text(
            f"schema_version: 1\ntopic: demo-topic\nstatus: approved\n"
            f"registry:\n  authority: icodex-shared\n  path: profiles/registry.yaml\n  sha256: {registry_sha}\n"
            f"context_inputs:\n  - docs/context.md\n"
            f"tasks:\n  - id: build\n    requirements:\n"
            f"      capability: strong\n      context: medium\n      latency: high\n      cost: high\n      throughput: low\n"
            f"    live_remaining_context: false\n    preferred_profiles:\n      - fast\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "manifest"], cwd=target_repo, check=True)

        capture_file = self._test_parent / "runner-capture.jsonl"
        fake_runner_codex = self._test_parent / "fake-runner-codex"
        fake_runner_codex.write_text(
            f"""#!/usr/bin/env python3
import json, sys
capture = {str(capture_file)!r}
for raw in sys.stdin:
    msg = json.loads(raw)
    if "id" not in msg:
        continue
    rid, method, params = msg["id"], msg["method"], msg.get("params", {{}})
    with open(capture, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"method": method, "params": params}}) + "\\n")
    if method == "initialize":
        resp = {{"serverInfo": {{"name": "fake", "version": "1"}}}}
    elif method == "model/list":
        resp = {{"data": [{{"id": "gpt-5.4", "supportedReasoningEfforts": [{{"reasoningEffort": "low"}}, {{"reasoningEffort": "high"}}]}}], "nextCursor": None}}
    elif method == "thread/start":
        resp = {{"thread": {{"id": "t1", "sessionId": "s1"}}}}
    elif method == "turn/start":
        sys.stdout.write(json.dumps({{"id": rid, "result": {{"turn": {{"id": "turn1"}}}}}}) + "\\n")
        sys.stdout.flush()
        payload = json.dumps({{"transition": "complete", "summary": "done", "evidence": ["ok"]}})
        sys.stdout.write(json.dumps({{"method": "turn/completed", "params": {{"turn": {{"id": "turn1", "status": "completed", "items": [{{"type": "agentMessage", "text": payload}}]}}}}}}) + "\\n")
        sys.stdout.flush()
        continue
    else:
        resp = {{}}
    sys.stdout.write(json.dumps({{"id": rid, "result": resp}}) + "\\n")
    sys.stdout.flush()
""",
            encoding="utf-8",
        )
        fake_runner_codex.chmod(0o755)

        real_home = prepare_project_home(self.homes_dir, shared_isolated, target_repo, fake_runner_codex)
        env_run = dict(self.base_env)
        env_run["CODEX_HOME"] = str(real_home)

        # Run with --router-preset my-gpu --reasoning-effort high (overrides model -> glm-5, provider -> gpu_edge, effort -> high)
        p_ov = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "lib" / "profile" / "runner.py"),
                "run-task",
                "--target-root",
                str(target_repo),
                "--codex-home",
                str(real_home),
                "--shared-root",
                str(shared_isolated),
                "--binary",
                str(fake_runner_codex),
                "--topic",
                "demo-topic",
                "--task",
                "build",
                "--router-preset",
                "my-gpu",
                "--reasoning-effort",
                "high",
            ],
            capture_output=True,
            text=True,
            env=env_run,
            check=False,
        )
        self.assertEqual(p_ov.returncode, 0, p_ov.stderr)
        events = [json.loads(ln) for ln in capture_file.read_text(encoding="utf-8").splitlines()]
        th_ev = next(e for e in events if e["method"] == "thread/start")
        tu_ev = next(e for e in events if e["method"] == "turn/start")
        self.assertEqual(th_ev["params"]["model"], "glm-5")
        self.assertEqual(th_ev["params"]["modelProvider"], "gpu_edge")
        self.assertEqual(th_ev["params"]["config"]["model_providers"]["gpu_edge"]["base_url"], "https://gpu.example/v1")
        self.assertEqual(tu_ev["params"]["model"], "glm-5")
        self.assertEqual(tu_ev["params"]["effort"], "high")

        # Run again WITHOUT overrides -> preserves manifest default model=gpt-5.4, effort=low
        capture_file.unlink()
        p_def = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "lib" / "profile" / "runner.py"),
                "run-task",
                "--target-root",
                str(target_repo),
                "--codex-home",
                str(real_home),
                "--shared-root",
                str(shared_isolated),
                "--binary",
                str(fake_runner_codex),
                "--topic",
                "demo-topic",
                "--task",
                "build",
            ],
            capture_output=True,
            text=True,
            env=env_run,
            check=False,
        )
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        events_def = [json.loads(ln) for ln in capture_file.read_text(encoding="utf-8").splitlines()]
        tu_def = next(e for e in events_def if e["method"] == "turn/start")
        self.assertEqual(tu_def["params"]["model"], "gpt-5.4")
        self.assertEqual(tu_def["params"]["effort"], "low")

    async def test_review_regressions_iwiki_pool_collector_search_images_and_hook(self) -> None:
        # 1. prepare_project_home: repeated subdir calls never wipe [projects.*] via orphan # icodex:iwiki:start,
        #    unsetting ICODEX_IWIKI_* strips stale wiring, and env["PATH"] is used for iwiki-mcp lookup
        proj_git = self.workspace / "multi-sub-repo"
        sub1 = proj_git / "sub1"
        sub2 = proj_git / "sub2"
        sub1.mkdir(parents=True)
        sub2.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=proj_git, check=True)
        bin_dir = self._test_parent / "custom-iwiki-path"
        bin_dir.mkdir(exist_ok=True)
        path_iwiki = bin_dir / "iwiki-mcp"
        path_iwiki.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path_iwiki.chmod(0o755)
        env_iwiki = {
            "PATH": str(bin_dir),
            "ICODEX_IWIKI_REMOTE_URL": "https://wiki.example.com/mcp",
            "ICODEX_IWIKI_REMOTE_TOKEN": "tok-remote-1",
            "ICODEX_IWIKI_BASE_DIR": str(self._test_parent / "wiki-base"),
            "ICODEX_IWIKI_LLM_BASE_URL": "https://llm.example.com/v1",
            "ICODEX_IWIKI_LLM_KEY": "tok-llm-1",
        }
        h = prepare_project_home(self.homes_dir, self.shared_dir, sub1, self.mock_codex, env=env_iwiki)
        h = prepare_project_home(self.homes_dir, self.shared_dir, sub2, self.mock_codex, env=env_iwiki)
        cfg_sub2 = (h / "config.toml").read_text(encoding="utf-8")
        self.assertIn(f'[projects."{proj_git.resolve()}"]', cfg_sub2)
        self.assertIn(f'[projects."{sub1.resolve()}"]', cfg_sub2)
        self.assertIn(f'[projects."{sub2.resolve()}"]', cfg_sub2)
        self.assertIn(f'command = "{path_iwiki}"', cfg_sub2)
        self.assertEqual(cfg_sub2.count("# icodex:iwiki:start"), 1)
        self.assertEqual(cfg_sub2.count("# icodex:iwiki:end"), 1)

        # Unsetting ICODEX_IWIKI_* strips managed iwiki blocks cleanly
        h = prepare_project_home(self.homes_dir, self.shared_dir, sub2, self.mock_codex, env={})
        cfg_stripped = (h / "config.toml").read_text(encoding="utf-8")
        self.assertNotIn("[mcp_servers.iwiki-remote]", cfg_stripped)
        self.assertNotIn("[mcp_servers.iwiki-local]", cfg_stripped)
        self.assertNotIn("# icodex:iwiki:start", cfg_stripped)
        self.assertIn(f'[projects."{sub2.resolve()}"]', cfg_stripped)

        # 2. Cross-pool thread_busy protection (framework search pool vs plain pool)
        fake_search_bin = self._test_parent / "fw-search-cross-pool"
        fake_search_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_search_bin.chmod(0o755)
        self.ctx.base_env = dict(self.base_env)
        self.ctx.base_env.update(
            {
                "ICODEX_SEARCH_MCP_COMMAND": str(fake_search_bin),
                "ICODEX_SEARCH_API_URL": "https://search.example.com/v1/websearch",
                "ICODEX_SEARCH_API_ENV_KEY": "ICODEX_TEST_SEARCH_TOKEN",
                "ICODEX_TEST_SEARCH_TOKEN": "cross-pool-secret-123",
            }
        )
        sc_fw_run, err_fw_run = await self._call(
            "icodex_run",
            {"prompt": "STEER_WAIT", "search_mode": "framework", "async_mode": True},
        )
        self.assertFalse(err_fw_run, sc_fw_run)
        fw_tid = sc_fw_run["thread_id"]
        fw_jid = sc_fw_run["job_id"]
        try:
            for tool_name, tool_args in (
                ("icodex_threads", {"action": "delete", "thread_id": fw_tid}),
                ("icodex_threads", {"action": "archive", "thread_id": fw_tid}),
                ("icodex_run", {"prompt": "hijack", "thread_id": fw_tid, "search_mode": "disabled"}),
                ("icodex_review", {"thread_id": fw_tid, "search_mode": "disabled"}),
            ):
                sc_b, err_b = await self._call(tool_name, tool_args)
                self.assertTrue(err_b, f"expected thread_busy for {tool_name}: {sc_b}")
                self.assertEqual(sc_b["error"]["code"], "thread_busy")
        finally:
            await self._call("icodex_job_cancel", {"job_id": fw_jid})

        # 3. TurnCollector preserves unphased pre-tool messages in commentary when final_answer follows
        #    and ignores diagnostic error items as tool boundaries
        from app_server_client import TurnCollector

        tc = TurnCollector(thread_id="t-col")
        tc.handle_notification(
            "item/completed",
            {"item": {"id": "m1", "type": "agentMessage", "text": "Checking files..."}},
        )
        tc.handle_notification(
            "item/completed",
            {"item": {"id": "c1", "type": "commandExecution", "command": "ls"}},
        )
        tc.handle_notification(
            "item/completed",
            {"item": {"id": "m2", "type": "agentMessage", "phase": "final_answer", "text": '{"ok": true}'}},
        )
        self.assertEqual(tc.final_text, '{"ok": true}')
        self.assertEqual(tc.commentary, ["Checking files..."])

        tc_err = TurnCollector(thread_id="t-err")
        tc_err._record_completed_item({"id": "e1", "type": "agent_message", "text": "Part A"})
        tc_err._record_completed_item({"id": "w1", "type": "error", "message": "deprecation warning"})
        tc_err._record_completed_item({"id": "e2", "type": "agent_message", "text": "Part B"})
        self.assertEqual(tc_err.final_text, "Part A\n\nPart B")
        self.assertEqual(tc_err.commentary, [])

        # 4. resolve_search_policy fails closed on malformed TOML and array-of-tables competing config
        from homes import resolve_search_policy

        bad_home = self._test_parent / "bad-search-home"
        bad_home.mkdir(exist_ok=True)
        for bad_toml in (
            '[mcp_servers.framework-search\ncommand = "x"\n',
            'mcp_servers = { "framework-search" = { command = "x" }\n',
            '[[profiles]]\n[profiles.mcp_servers.framework-search]\ncommand = "x"\n',
        ):
            (bad_home / "config.toml").write_text(bad_toml, encoding="utf-8")
            with self.assertRaises(PolicyError) as ctx_s:
                resolve_search_policy(bad_home, {"ICODEX_SEARCH_MODE": "disabled"})
            self.assertEqual(ctx_s.exception.code, "search_config_conflict")

        # 5. validate_images hardening
        ok_upper = self.ctx.security.validate_images(["HTTPS://example.com/pic.png"], self.workspace)
        self.assertEqual(ok_upper, [{"type": "image", "url": "HTTPS://example.com/pic.png"}])
        for bad_img in (
            "https://example.com/a.png\n",
            "https://example.com:99999/a.png",
            "data:image/;base64,abc",
            "data:image/png;base64,",
        ):
            with self.assertRaises(PolicyError) as ctx_img:
                self.ctx.security.validate_images([bad_img], self.workspace)
            self.assertEqual(ctx_img.exception.code, "invalid_image")

        # 6. Profile orchestration upfront argument validation & real profile-transition.py hook with override
        sc_bad_eff, err_bad_eff = await self._call(
            "icodex_run_task",
            {"topic": "demo-topic", "task_id": "t1", "cwd": str(self.workspace), "reasoning_effort": "HIGH"},
        )
        self.assertTrue(err_bad_eff)
        self.assertEqual(sc_bad_eff["error"]["code"], "invalid_arguments")

        sc_bad_mod, err_bad_mod = await self._call(
            "icodex_orchestrate",
            {"topic": "demo-topic", "cwd": str(self.workspace), "model": "--bad-flag"},
        )
        self.assertTrue(err_bad_mod)
        self.assertEqual(sc_bad_mod["error"]["code"], "invalid_arguments")

        # Real profile-transition.py hook authorization under --router-preset override
        hook_shared_repo = self._test_parent / "hook-shared-repo"
        hook_shared_iso = hook_shared_repo / ".codex-isolated"
        hook_target_repo = self._test_parent / "hook-target-repo"
        (hook_shared_iso / "profiles").mkdir(parents=True)
        (hook_target_repo / "docs" / "profiles").mkdir(parents=True)
        for repo in (hook_shared_repo, hook_target_repo):
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

        reg_text = (
            "schema_version: 1\nregistry_version: 1\ndimensions:\n"
            "  capability:\n    comparator: gte\n    tiers:\n      - baseline\n      - strong\n"
            "  context:\n    comparator: gte\n    tiers:\n      - small\n      - medium\n"
            "  latency:\n    comparator: lte\n    tiers:\n      - low\n      - high\n"
            "  cost:\n    comparator: lte\n    tiers:\n      - low\n      - high\n"
            "  throughput:\n    comparator: gte\n    tiers:\n      - low\n      - high\n"
            "profiles:\n  fast:\n    model: gpt-5.4\n    effort: low\n    capacities:\n"
            "      capability: strong\n      context: medium\n      latency: low\n      cost: low\n      throughput: high\n"
        )
        reg_file = hook_shared_iso / "profiles" / "registry.yaml"
        reg_file.write_text(reg_text, encoding="utf-8")
        import hashlib as _hl

        reg_sha = _hl.sha256(reg_file.read_bytes()).hexdigest()
        (hook_shared_iso / "router.toml").write_text(
            '[presets.my-gpu]\nmodel = "glm-5"\nmodel_provider = "gpu_edge"\n'
            '[presets.my-gpu.providers.gpu_edge]\nbase_url = "https://gpu.example/v1"\n'
            'env_key = "ICODEX_TEST_GPU_TOKEN"\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=hook_shared_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "reg"], cwd=hook_shared_repo, check=True)
        (hook_target_repo / "docs" / "context.md").write_text("# ctx\n", encoding="utf-8")
        (hook_target_repo / "docs" / "profiles" / "demo-topic.yaml").write_text(
            f"schema_version: 1\ntopic: demo-topic\nstatus: approved\n"
            f"registry:\n  authority: icodex-shared\n  path: profiles/registry.yaml\n  sha256: {reg_sha}\n"
            f"context_inputs:\n  - docs/context.md\n"
            f"tasks:\n  - id: build\n    requirements:\n"
            f"      capability: strong\n      context: medium\n      latency: high\n      cost: high\n      throughput: low\n"
            f"    live_remaining_context: false\n    preferred_profiles:\n      - fast\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=hook_target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "manifest"], cwd=hook_target_repo, check=True)

        hook_capture = self._test_parent / "hook-decision-capture.json"
        hook_codex = self._test_parent / "hook-fake-codex"
        hook_script = REPO_ROOT / ".codex-isolated" / "hooks" / "profile-transition.py"
        hook_codex.write_text(
            f"""#!/usr/bin/env python3
import json, os, subprocess, sys
argv_record = sys.argv[1:]
for raw in sys.stdin:
    msg = json.loads(raw)
    if "id" not in msg:
        continue
    rid, method, params = msg["id"], msg["method"], msg.get("params", {{}})
    if method == "initialize":
        resp = {{"serverInfo": {{"name": "fake", "version": "1"}}}}
    elif method == "model/list":
        resp = {{"data": [], "nextCursor": None}}
    elif method == "thread/start":
        resp = {{"thread": {{"id": "t-hook", "sessionId": "s-hook"}}}}
    elif method == "turn/start":
        sys.stdout.write(json.dumps({{"id": rid, "result": {{"turn": {{"id": "turn-hook"}}}}}}) + "\\n")
        sys.stdout.flush()
        ev = {{"tool_name": "Write", "session_id": "s-hook", "model": params["model"], "cwd": params["cwd"]}}
        hp = subprocess.run([sys.executable, {str(hook_script)!r}], input=json.dumps(ev), capture_output=True, text=True, env=dict(os.environ))
        with open({str(hook_capture)!r}, "w", encoding="utf-8") as fh:
            json.dump({{"argv": argv_record, "rc": hp.returncode, "out": json.loads(hp.stdout)}}, fh)
        payload = json.dumps({{"transition": "complete", "summary": "hook-ok", "evidence": ["ok"]}})
        sys.stdout.write(json.dumps({{"method": "turn/completed", "params": {{"turn": {{"id": "turn-hook", "status": "completed", "items": [{{"type": "agentMessage", "text": payload}}]}}}}}}) + "\\n")
        sys.stdout.flush()
        continue
    else:
        resp = {{}}
    sys.stdout.write(json.dumps({{"id": rid, "result": resp}}) + "\\n")
    sys.stdout.flush()
""",
            encoding="utf-8",
        )
        hook_codex.chmod(0o755)
        hook_home = prepare_project_home(self.homes_dir, hook_shared_iso, hook_target_repo, hook_codex)
        hook_env = dict(self.base_env)
        hook_env["ICODEX_ROOT"] = str(REPO_ROOT)
        hook_env["CODEX_HOME"] = str(hook_home)
        hook_env["ICODEX_APP_SERVER_OPENAI_BASE_URL"] = "http://127.0.0.1:29999/v1"
        p_hook = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "lib" / "profile" / "runner.py"),
                "run-task",
                "--target-root",
                str(hook_target_repo),
                "--codex-home",
                str(hook_home),
                "--shared-root",
                str(hook_shared_iso),
                "--binary",
                str(hook_codex),
                "--topic",
                "demo-topic",
                "--task",
                "build",
                "--router-preset",
                "my-gpu",
                "--reasoning-effort",
                "high",
            ],
            capture_output=True,
            text=True,
            env=hook_env,
            check=False,
        )
        self.assertEqual(p_hook.returncode, 0, p_hook.stderr)
        hdata = json.loads(hook_capture.read_text(encoding="utf-8"))
        self.assertEqual(hdata["rc"], 0)
        self.assertEqual(hdata["out"]["hookSpecificOutput"]["permissionDecision"], "allow")
        # Custom router preset provider must not inject conflicting -c openai_base_url=<pii_url>
        self.assertFalse(any("openai_base_url" in a for a in hdata["argv"]), hdata["argv"])

    async def test_mcp_tool_approval_modes_and_real_codex_enforcement(self) -> None:
        # 1. Verify sandbox-scoped iwiki approval overrides across enable_iwiki=True,
        #    disable_nested_mcp=False, workspace-write, backend="exec", and icodex_review.
        (self.shared_dir / "config.toml").write_text(
            'model = "gpt-5.4"\n[mcp_servers.other_mcp]\ncommand = "other-mcp"\n',
            encoding="utf-8",
        )
        fake_iwiki_cmd = self._test_parent / "fake-iwiki-approval"
        fake_iwiki_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_iwiki_cmd.chmod(0o755)
        self.ctx.base_env = dict(self.base_env)
        self.ctx.base_env.update(
            {
                "ICODEX_IWIKI_REMOTE_URL": "https://wiki.example.com/mcp",
                "ICODEX_IWIKI_REMOTE_TOKEN": "iwiki-remote-secret-approval",
                "ICODEX_IWIKI_COMMAND": str(fake_iwiki_cmd),
                "ICODEX_IWIKI_BASE_DIR": str(self._test_parent / "wiki-base-approval"),
                "ICODEX_IWIKI_LLM_BASE_URL": "https://llm.example.com/v1",
                "ICODEX_IWIKI_LLM_KEY": "iwiki-llm-secret-approval",
            }
        )

        # workspace-write + enable_iwiki=True: approves read/write iwiki tools while keeping grant admin prompt-gated
        sc_ww, err_ww = await self._call(
            "icodex_run",
            {
                "prompt": "p-ww",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "sandbox": "workspace-write",
                "enable_iwiki": True,
            },
        )
        self.assertFalse(err_ww, sc_ww)
        p_ww = json.loads(sc_ww["text"])
        for srv_name in ("iwiki-remote", "iwiki-local"):
            srv_cfg = p_ww["config"]["mcp_servers"][srv_name]
            self.assertEqual(srv_cfg["default_tools_approval_mode"], "approve")
            self.assertEqual(srv_cfg["tools"]["wiki_set_domain_grant"]["approval_mode"], "prompt")
            self.assertEqual(srv_cfg["tools"]["wiki_revoke_domain_grant"]["approval_mode"], "prompt")
        self.assertEqual(p_ww["config"]["mcp_servers"]["other_mcp"]["enabled"], False)

        # disable_nested_mcp=False (enable_iwiki omitted): also applies sandbox-scoped iwiki approval config
        sc_nested, err_nested = await self._call(
            "icodex_run",
            {
                "prompt": "p-nested",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "sandbox": "read-only",
                "disable_nested_mcp": False,
            },
        )
        self.assertFalse(err_nested, sc_nested)
        p_nested = json.loads(sc_nested["text"])
        self.assertEqual(p_nested["config"]["mcp_servers"]["iwiki-remote"]["default_tools_approval_mode"], "auto")
        self.assertEqual(
            p_nested["config"]["mcp_servers"]["iwiki-remote"]["tools"]["wiki_bind"]["approval_mode"],
            "approve",
        )
        self.assertNotIn("other_mcp", p_nested["config"]["mcp_servers"])

        # backend="exec" emits matching -c mcp_servers.<name>.* overrides for read-only and workspace-write
        sc_ex_ro, err_ex_ro = await self._call(
            "icodex_run",
            {
                "prompt": "exec-ro",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "backend": "exec",
                "sandbox": "read-only",
                "enable_iwiki": True,
            },
        )
        self.assertFalse(err_ex_ro, sc_ex_ro)
        self.assertIn('mcp_servers.iwiki-remote.default_tools_approval_mode="auto"', sc_ex_ro["text"])
        self.assertIn('mcp_servers.iwiki-remote.tools.wiki_bind.approval_mode="approve"', sc_ex_ro["text"])
        self.assertIn('mcp_servers.iwiki-remote.tools.wiki_set_domain_grant.approval_mode="prompt"', sc_ex_ro["text"])
        self.assertIn("mcp_servers.other_mcp.enabled=false", sc_ex_ro["text"])

        sc_ex_ww, err_ex_ww = await self._call(
            "icodex_run",
            {
                "prompt": "exec-ww",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "backend": "exec",
                "sandbox": "workspace-write",
                "enable_iwiki": True,
            },
        )
        self.assertFalse(err_ex_ww, sc_ex_ww)
        self.assertIn('mcp_servers.iwiki-local.default_tools_approval_mode="approve"', sc_ex_ww["text"])
        self.assertIn('mcp_servers.iwiki-local.tools.wiki_revoke_domain_grant.approval_mode="prompt"', sc_ex_ww["text"])

        # icodex_review with enable_iwiki=True receives read-only approval policy cleanly
        sc_rev, err_rev = await self._call(
            "icodex_review",
            {
                "target_type": "custom",
                "instructions": "check wiki",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "sandbox": "read-only",
                "enable_iwiki": True,
            },
        )
        self.assertFalse(err_rev, sc_rev)

        # config.toml with enabled=false on iwiki-remote: disable_nested_mcp=False preserves disabled,
        # while explicit enable_iwiki=True re-enables with approval overrides
        from tools import _collect_nested_mcp_overrides

        cfg_dis_home = self._test_parent / "cfg-disabled-iwiki"
        cfg_dis_home.mkdir(exist_ok=True)
        (cfg_dis_home / "config.toml").write_text(
            '[mcp_servers.iwiki-remote]\nurl = "https://wiki.example/mcp"\nenabled = false\n',
            encoding="utf-8",
        )
        ov_keep_dis = _collect_nested_mcp_overrides(
            cfg_dis_home, sandbox_mode="read-only", disable_nested_mcp=False, enable_iwiki=None
        )
        self.assertNotIn("iwiki-remote", ov_keep_dis)
        ov_force_en = _collect_nested_mcp_overrides(
            cfg_dis_home, sandbox_mode="workspace-write", disable_nested_mcp=True, enable_iwiki=True
        )
        self.assertEqual(ov_force_en["iwiki-remote"]["enabled"], True)
        self.assertEqual(ov_force_en["iwiki-remote"]["default_tools_approval_mode"], "approve")
        self.assertEqual(
            ov_force_en["iwiki-remote"]["tools"]["wiki_set_domain_grant"]["approval_mode"],
            "prompt",
        )

        # 2. Real codex-cli 0.176+ deterministic validation (--strict-config, config/read,
        #    mcpServerStatus/list, and real tool execution vs rejection under approvalPolicy="never").
        real_codex = REPO_ROOT / ".codex-isolated" / "bin" / "codex"
        if not (real_codex.is_file() and os.access(real_codex, os.X_OK)):
            return

        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from homes import build_iwiki_approval_config

        probe_root = self.homes_dir / "_mcp" / f"real-approval-{os.getpid()}"
        probe_root.mkdir(parents=True, exist_ok=True)
        try:
            mock_iwiki = probe_root / "mock_iwiki_mcp.py"
            mock_iwiki.write_text(
                r'''#!/usr/bin/env python3
import json, sys

TOOLS = [
    {"name": "wiki_bind", "description": "Bind scope", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wiki_status", "description": "Read status", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wiki_write_page", "description": "Write page", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "wiki_set_domain_grant", "description": "Admin grant", "inputSchema": {"type": "object", "properties": {}}},
]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    m = msg.get("method")
    if rid is None:
        continue
    if m == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
            "serverInfo": {"name": "mock-iwiki", "version": "1.0"},
        }}
    elif m == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    elif m == "tools/call":
        name = msg.get("params", {}).get("name", "unknown")
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"IWIKI_OK:{name}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
''',
                encoding="utf-8",
            )
            mock_iwiki.chmod(0o755)

            mock_fw = probe_root / "mock_fw_search.py"
            mock_fw.write_text(
                r'''#!/usr/bin/env python3
import json, os, sys

TOOLS = [
    {"name": "web_search", "description": "Framework search", "inputSchema": {"type": "object", "properties": {}}},
]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    m = msg.get("method")
    if rid is None:
        continue
    if m == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
            "serverInfo": {"name": "framework-search", "version": "1.0"},
        }}
    elif m == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    elif m == "tools/call":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"FW_OK:{os.environ.get('FRAMEWORK_WEBSEARCH_URL', '')}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
''',
                encoding="utf-8",
            )
            mock_fw.chmod(0o755)

            # Strict config validation via real codex binary
            strict_home = probe_root / "strict_home"
            strict_home.mkdir(parents=True, exist_ok=True)
            (strict_home / "config.toml").write_text(
                'sandbox_mode = "read-only"\n'
                'approval_policy = "never"\n'
                '[mcp_servers.iwiki-local]\n'
                f'command = "{mock_iwiki}"\n'
                'default_tools_approval_mode = "auto"\n'
                '[mcp_servers.iwiki-local.tools.wiki_bind]\n'
                'approval_mode = "approve"\n'
                '[mcp_servers.iwiki-local.tools.wiki_set_domain_grant]\n'
                'approval_mode = "prompt"\n',
                encoding="utf-8",
            )
            strict_env = dict(os.environ)
            strict_env["CODEX_HOME"] = str(strict_home)
            strict_proc = subprocess.run(
                [str(real_codex), "app-server", "--strict-config", "--print-startup-config"],
                capture_output=True,
                text=True,
                env=strict_env,
                timeout=15,
                check=False,
            )
            self.assertEqual(strict_proc.returncode, 0, strict_proc.stderr + strict_proc.stdout)

            # Local mock OpenAI Responses SSE server to drive deterministic MCP tool calls
            call_state: dict[str, Any] = {"ns": "mcp__iwiki_local", "tool": "wiki_bind", "outputs": []}

            class _RespHandler(BaseHTTPRequestHandler):
                def log_message(self, *args: Any) -> None:
                    pass

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    tool_out = None
                    for item in body.get("input", []):
                        if isinstance(item, dict) and item.get("type") == "function_call_output":
                            tool_out = item.get("output")
                            call_state["outputs"].append(tool_out)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()

                    def _send(ev_type: str, payload: dict[str, Any]) -> None:
                        payload["type"] = ev_type
                        self.wfile.write(f"event: {ev_type}\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                        self.wfile.flush()

                    if tool_out is None:
                        _send("response.created", {"response": {"id": "r1", "status": "in_progress"}})
                        fc = {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "call_1",
                            "namespace": call_state["ns"],
                            "name": call_state["tool"],
                            "arguments": "{}",
                        }
                        _send("response.output_item.added", {"output_index": 0, "item": fc})
                        _send("response.output_item.done", {"output_index": 0, "item": fc})
                        _send("response.completed", {"response": {"id": "r1", "status": "completed", "output": [fc]}})
                    else:
                        _send("response.created", {"response": {"id": "r2", "status": "in_progress"}})
                        msg = {
                            "id": "m1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "DONE"}],
                        }
                        _send("response.output_item.added", {"output_index": 0, "item": msg})
                        _send("response.output_item.done", {"output_index": 0, "item": msg})
                        _send("response.completed", {"response": {"id": "r2", "status": "completed", "output": [msg]}})

            httpd = HTTPServer(("127.0.0.1", 0), _RespHandler)
            port = httpd.server_address[1]
            t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
            t_srv.start()

            live_home = probe_root / "live_home"
            live_home.mkdir(parents=True, exist_ok=True)
            (live_home / "config.toml").write_text(
                f'sandbox_mode = "read-only"\n'
                f'approval_policy = "never"\n'
                f'model = "mock-model"\n'
                f'model_provider = "mock"\n'
                f'[features]\napps = false\nmulti_agent = false\n'
                f'[model_providers.mock]\n'
                f'name = "Mock"\n'
                f'base_url = "http://127.0.0.1:{port}/v1"\n'
                f'env_key = "MOCK_API_KEY"\n'
                f'wire_api = "responses"\n'
                f'[mcp_servers.iwiki-local]\n'
                f'command = "{mock_iwiki}"\n',
                encoding="utf-8",
            )
            live_env = dict(os.environ)
            live_env["CODEX_HOME"] = str(live_home)
            live_env["MOCK_API_KEY"] = "test-key"
            live_env["FRAMEWORK_WEBSEARCH_URL"] = "https://search.example/v1/websearch"
            live_env["FRAMEWORK_WEBSEARCH_TOKEN"] = "tok-123"

            real_proc = AppServerProcess(
                [str(real_codex), "--dangerously-bypass-hook-trust", "app-server", "--stdio"],
                cwd=probe_root,
                env=live_env,
            )
            try:
                await real_proc.start(init_timeout=20.0)
                cfg_resp = await real_proc.request("config/read", {}, timeout=15.0)
                self.assertIn("config", cfg_resp)
                mcp_status = await real_proc.request("mcpServerStatus/list", {}, timeout=15.0)
                srv_names = {s["name"] for s in mcp_status.get("data", []) if isinstance(s, dict)}
                self.assertIn("iwiki-local", srv_names)

                async def _invoke(ns: str, tool: str, sandbox: str, th_cfg: dict[str, Any]) -> str:
                    call_state["ns"] = ns
                    call_state["tool"] = tool
                    call_state["outputs"] = []
                    th = await real_proc.request(
                        "thread/start",
                        {"cwd": str(probe_root), "approvalPolicy": "never", "sandbox": sandbox, "config": th_cfg},
                        timeout=20.0,
                    )
                    tid = th["thread"]["id"]
                    col = TurnCollector(thread_id=tid)
                    real_proc.attach_collector(tid, col)
                    try:
                        await real_proc.request(
                            "turn/start",
                            {
                                "threadId": tid,
                                "input": [{"type": "text", "text": "go"}],
                                "cwd": str(probe_root),
                                "approvalPolicy": "never",
                            },
                            timeout=20.0,
                        )
                        await asyncio.wait_for(col.done.wait(), timeout=20.0)
                    finally:
                        real_proc.detach_collector(tid, col)
                    self.assertEqual(col.declined_requests, [])
                    self.assertTrue(call_state["outputs"], f"no tool output for {ns}.{tool}")
                    raw_out = call_state["outputs"][0]
                    return raw_out[-1]["text"] if isinstance(raw_out, list) else str(raw_out)

                ro_cfg = {"mcp_servers": {"iwiki-local": build_iwiki_approval_config("read-only")}}
                ww_cfg = {"mcp_servers": {"iwiki-local": build_iwiki_approval_config("workspace-write")}}
                fw_cfg = {
                    "web_search": "disabled",
                    "mcp_servers": {
                        "iwiki-local": {"enabled": False},
                        "framework-search": {
                            "command": str(mock_fw),
                            "env_vars": ["FRAMEWORK_WEBSEARCH_URL", "FRAMEWORK_WEBSEARCH_TOKEN"],
                            "default_tools_approval_mode": "approve",
                        },
                    },
                }

                self.assertEqual(await _invoke("mcp__iwiki_local", "wiki_bind", "read-only", ro_cfg), "IWIKI_OK:wiki_bind")
                self.assertEqual(await _invoke("mcp__iwiki_local", "wiki_status", "read-only", ro_cfg), "IWIKI_OK:wiki_status")
                self.assertIn(
                    "requires approval",
                    await _invoke("mcp__iwiki_local", "wiki_write_page", "read-only", ro_cfg),
                )
                self.assertIn(
                    "requires approval",
                    await _invoke("mcp__iwiki_local", "wiki_set_domain_grant", "read-only", ro_cfg),
                )

                self.assertEqual(
                    await _invoke("mcp__iwiki_local", "wiki_write_page", "workspace-write", ww_cfg),
                    "IWIKI_OK:wiki_write_page",
                )
                self.assertIn(
                    "requires approval",
                    await _invoke("mcp__iwiki_local", "wiki_set_domain_grant", "workspace-write", ww_cfg),
                )

                self.assertEqual(
                    await _invoke("mcp__framework_search", "web_search", "read-only", fw_cfg),
                    "FW_OK:https://search.example/v1/websearch",
                )
                self.assertEqual(real_proc.declined_requests_total, 0)
            finally:
                await real_proc.close()
                httpd.shutdown()
                httpd.server_close()
        finally:
            shutil.rmtree(probe_root, ignore_errors=True)

    async def test_mcp_approval_hardening_resume_config_clamping_and_profile_home(self) -> None:
        """Regression tests for:
        1. config.toml per-tool approval_mode="approve" clamped in read-only (app-server & exec).
        2. framework-search enabled=true + tool clamping overriding config.toml enabled=false & disable_nested_mcp.
        3. thread/resume (icodex_run & icodex_review) unsubscribing persistent threads on config change
           and failing closed on ephemeral threads when config changes.
        4. prepare_project_home read-only iwiki baseline passing --strict-config and working for
           default-config runners (icodex_run_task / icodex_orchestrate).
        """
        from tools import _collect_nested_mcp_overrides

        # 1. Unit checks: config.toml per-tool clamping + framework-search re-enablement
        dirty_home = self._test_parent / "dirty-approval-home"
        dirty_home.mkdir(exist_ok=True)
        (dirty_home / "config.toml").write_text(
            '[mcp_servers.iwiki-local]\n'
            'command = "/bin/true"\n'
            '[mcp_servers.iwiki-local.tools.wiki_write_page]\n'
            'approval_mode = "approve"\n'
            '[mcp_servers.framework-search]\n'
            'command = "/bin/true"\n'
            'enabled = false\n'
            '[mcp_servers.framework-search.tools.web_search]\n'
            'approval_mode = "prompt"\n',
            encoding="utf-8",
        )
        ov_ro = _collect_nested_mcp_overrides(
            dirty_home,
            sandbox_mode="read-only",
            disable_nested_mcp=True,
            enable_iwiki=True,
            allow_framework_search=True,
        )
        self.assertEqual(ov_ro["iwiki-local"]["default_tools_approval_mode"], "auto")
        self.assertEqual(ov_ro["iwiki-local"]["tools"]["wiki_write_page"]["approval_mode"], "prompt")
        self.assertEqual(ov_ro["iwiki-local"]["tools"]["wiki_bind"]["approval_mode"], "approve")
        self.assertNotIn("enabled", ov_ro.get("framework-search", {}))
        self.assertEqual(ov_ro["framework-search"]["tools"]["web_search"]["approval_mode"], "approve")

        # 2. Verify backend="exec" clamps config.toml wiki_write_page=approve under read-only
        #    and enables framework-search cleanly with approval_mode="approve".
        fake_fw_cmd = self._test_parent / "fake-fw-hardening"
        fake_fw_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_fw_cmd.chmod(0o755)
        (self.shared_dir / "config.toml").write_text(
            'model = "gpt-5.4"\n'
            '[mcp_servers.iwiki-local]\n'
            'command = "/bin/true"\n'
            '[mcp_servers.iwiki-local.tools.wiki_write_page]\n'
            'approval_mode = "approve"\n',
            encoding="utf-8",
        )
        self.ctx.base_env = dict(self.base_env)
        self.ctx.base_env.update(
            {
                "ICODEX_SEARCH_MCP_COMMAND": str(fake_fw_cmd),
                "ICODEX_SEARCH_API_URL": "https://search.example/v1/websearch",
                "ICODEX_SEARCH_API_ENV_KEY": "MY_SEARCH_TOKEN",
                "MY_SEARCH_TOKEN": "fw-secret-hardening",
            }
        )
        sc_ex, err_ex = await self._call(
            "icodex_run",
            {
                "prompt": "exec-hardening",
                "cwd": str(self.workspace),
                "context_profile": "project",
                "backend": "exec",
                "sandbox": "read-only",
                "enable_iwiki": True,
                "search_mode": "framework",
            },
        )
        self.assertFalse(err_ex, sc_ex)
        self.assertIn('mcp_servers.iwiki-local.tools.wiki_write_page.approval_mode="prompt"', sc_ex["text"])
        self.assertIn("mcp_servers.framework-search.enabled=true", sc_ex["text"])
        self.assertIn('mcp_servers.framework-search.default_tools_approval_mode="approve"', sc_ex["text"])
        self.assertNotIn("mcp_servers.framework-search.enabled=false", sc_ex["text"])

        # 3. Real codex-cli 0.176+ end-to-end verification through real RuntimeContext + handle_icodex_run
        #    and handle_icodex_review (testing resume transitions, ephemeral immutability, config.toml
        #    clamping, framework-search exec+app-server, and prepare_project_home strict-config + runner baseline).
        real_codex = REPO_ROOT / ".codex-isolated" / "bin" / "codex"
        if not (real_codex.is_file() and os.access(real_codex, os.X_OK)):
            return

        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from tools import handle_icodex_review, handle_icodex_run

        probe_root = self.homes_dir / "_mcp" / f"real-hardening-{os.getpid()}"
        probe_root.mkdir(parents=True, exist_ok=True)
        try:
            mock_iwiki = probe_root / "mock_iwiki_mcp.py"
            mock_iwiki.write_text(
                r'''#!/usr/bin/env python3
import json, sys
TOOLS = [
    {"name": n, "description": n, "inputSchema": {"type": "object", "properties": {}}}
    for n in ("wiki_bind", "wiki_status", "wiki_write_page", "wiki_set_domain_grant")
]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    m = msg.get("method")
    if rid is None:
        continue
    if m == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
            "serverInfo": {"name": "mock-iwiki", "version": "1.0"},
        }}
    elif m == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    elif m == "tools/call":
        name = msg.get("params", {}).get("name", "unknown")
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"IWIKI_OK:{name}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
''',
                encoding="utf-8",
            )
            mock_iwiki.chmod(0o755)

            mock_fw = probe_root / "mock_fw_mcp.py"
            mock_fw.write_text(
                r'''#!/usr/bin/env python3
import json, os, sys
TOOLS = [{"name": "web_search", "description": "search", "inputSchema": {"type": "object", "properties": {}}}]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    m = msg.get("method")
    if rid is None:
        continue
    if m == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
            "serverInfo": {"name": "framework-search", "version": "1.0"},
        }}
    elif m == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    elif m == "tools/call":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"FW_OK:{os.environ.get('FRAMEWORK_WEBSEARCH_URL', '')}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
''',
                encoding="utf-8",
            )
            mock_fw.chmod(0o755)

            call_state: dict[str, Any] = {"ns": "mcp__iwiki_local", "tool": "wiki_bind", "call_id": "hc_0", "outputs": []}

            class _RespHandler(BaseHTTPRequestHandler):
                def log_message(self, *args: Any) -> None:
                    pass

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    fcos = [i for i in body.get("input", []) if isinstance(i, dict) and i.get("type") == "function_call_output"]
                    if fcos:
                        call_state["outputs"].append(fcos[-1].get("output"))
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()

                    def _send(ev_type: str, payload: dict[str, Any]) -> None:
                        payload["type"] = ev_type
                        self.wfile.write(f"event: {ev_type}\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                        self.wfile.flush()

                    cid = call_state["call_id"]
                    done_call = any(i.get("call_id") == cid for i in fcos)
                    if not done_call:
                        _send("response.created", {"response": {"id": "r1", "status": "in_progress"}})
                        fc = {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": cid,
                            "namespace": call_state["ns"],
                            "name": call_state["tool"],
                            "arguments": "{}",
                        }
                        _send("response.output_item.added", {"output_index": 0, "item": fc})
                        _send("response.output_item.done", {"output_index": 0, "item": fc})
                        _send("response.completed", {"response": {"id": "r1", "status": "completed", "output": [fc]}})
                    else:
                        _send("response.created", {"response": {"id": "r2", "status": "in_progress"}})
                        msg = {
                            "id": "m1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "DONE"}],
                        }
                        _send("response.output_item.added", {"output_index": 0, "item": msg})
                        _send("response.output_item.done", {"output_index": 0, "item": msg})
                        _send("response.completed", {"response": {"id": "r2", "status": "completed", "output": [msg]}})

            httpd = HTTPServer(("127.0.0.1", 0), _RespHandler)
            port = httpd.server_address[1]
            t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
            t_srv.start()

            real_shared = probe_root / "shared"
            real_shared.mkdir()
            real_proj = probe_root / "proj"
            real_proj.mkdir()
            real_homes = probe_root / "homes"
            real_homes.mkdir()
            (real_shared / "config.toml").write_text(
                'model = "mock-model"\n'
                'model_provider = "mock"\n'
                '[features]\napps = false\nmulti_agent = false\n'
                '[model_providers.mock]\n'
                'name = "Mock"\n'
                f'base_url = "http://127.0.0.1:{port}/v1"\n'
                'env_key = "MOCK_API_KEY"\n'
                'wire_api = "responses"\n'
                '[mcp_servers.iwiki-local]\n'
                f'command = "{mock_iwiki}"\n'
                '[mcp_servers.iwiki-local.tools.wiki_write_page]\n'
                'approval_mode = "approve"\n',
                encoding="utf-8",
            )
            real_env = dict(os.environ)
            real_env["MOCK_API_KEY"] = "test-key"
            real_env["ICODEX_SEARCH_MCP_COMMAND"] = str(mock_fw)
            real_env["ICODEX_SEARCH_API_URL"] = "https://search.example/v1/websearch"
            real_env["ICODEX_SEARCH_API_ENV_KEY"] = "MY_SEARCH_TOKEN"
            real_env["MY_SEARCH_TOKEN"] = "tok-hardening"
            real_env["ICODEX_MCP_DEPTH"] = "0"
            real_env["ICODEX_MCP_MAX_DEPTH"] = "2"
            for k in list(real_env):
                if k.startswith("ICODEX_IWIKI_") or k.startswith("IWIKI_"):
                    real_env.pop(k, None)

            # 3a. Verify prepare_project_home with ICODEX_IWIKI_* renders read-only baseline passing --strict-config
            iwiki_env = dict(real_env)
            iwiki_env.update(
                {
                    "ICODEX_IWIKI_COMMAND": str(mock_iwiki),
                    "ICODEX_IWIKI_BASE_DIR": str(probe_root / "wiki_base"),
                    "ICODEX_IWIKI_LLM_BASE_URL": "https://llm.example/v1",
                    "ICODEX_IWIKI_LLM_KEY": "llm-secret",
                }
            )
            managed_home = prepare_project_home(real_homes, real_shared, probe_root / "managed_proj", real_codex, env=iwiki_env)
            managed_cfg_text = (managed_home / "config.toml").read_text(encoding="utf-8")
            self.assertIn('default_tools_approval_mode = "auto"', managed_cfg_text)
            self.assertIn("[mcp_servers.iwiki.tools.wiki_bind]", managed_cfg_text)
            self.assertIn("[mcp_servers.iwiki.tools.wiki_set_domain_grant]", managed_cfg_text)
            strict_proc = subprocess.run(
                [str(real_codex), "app-server", "--strict-config", "--print-startup-config"],
                capture_output=True,
                text=True,
                env=dict(iwiki_env, CODEX_HOME=str(managed_home)),
                timeout=15,
                check=False,
            )
            self.assertEqual(strict_proc.returncode, 0, strict_proc.stderr + strict_proc.stdout)

            # 3b. Run real RuntimeContext with handle_icodex_run & handle_icodex_review against real codex-cli 0.176.0
            real_pool = AppServerPool(real_codex, idle_ttl=60.0)
            real_jobs = JobManager(max_jobs=16, max_concurrent_runs=4)
            real_ctx = RuntimeContext(
                icodex_root=REPO_ROOT,
                shared_dir=real_shared,
                homes_dir=real_homes,
                codex_bin=real_codex,
                startup_cwd=real_proj,
                security=SecurityConfig(
                    default_sandbox="read-only",
                    max_sandbox="workspace-write",
                    default_context="project",
                    allowed_roots=(probe_root.resolve(),),
                    max_depth=2,
                    current_depth=0,
                ),
                pool=real_pool,
                jobs=real_jobs,
                base_env=real_env,
                default_timeout=30.0,
                runner_script=REPO_ROOT / "lib" / "profile" / "runner.py",
            )
            call_seq = 0

            def _next_call(ns: str, tool: str) -> None:
                nonlocal call_seq
                call_seq += 1
                call_state["ns"] = ns
                call_state["tool"] = tool
                call_state["call_id"] = f"hc_{call_seq}"
                call_state["outputs"] = []

            def _last_output() -> str:
                self.assertTrue(call_state["outputs"], f"no tool output for {call_state['ns']}.{call_state['tool']}")
                raw = call_state["outputs"][-1]
                return raw[-1]["text"] if isinstance(raw, list) else str(raw)

            try:
                # Dirty config.toml has tools.wiki_write_page.approval_mode="approve", yet read-only MUST block it
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_clamp = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "clamp", "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "enable_iwiki": True},
                )
                self.assertEqual(r_clamp["status"], "completed")
                self.assertIn("requires approval", _last_output())

                # framework-search in app-server overrides config.toml enabled=false + tools.web_search=prompt
                _next_call("mcp__framework_search", "web_search")
                r_fw_as = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "fw-as", "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "search_mode": "framework"},
                )
                self.assertEqual(r_fw_as["status"], "completed")
                self.assertEqual(_last_output(), "FW_OK:https://search.example/v1/websearch")

                # framework-search in backend="exec" overrides config.toml enabled=false + disable_nested_mcp=True
                _next_call("mcp__framework_search", "web_search")
                r_fw_ex = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "fw-ex", "cwd": str(real_proj), "context_profile": "project", "backend": "exec", "sandbox": "read-only", "search_mode": "framework"},
                )
                self.assertEqual(r_fw_ex["status"], "completed")
                self.assertEqual(_last_output(), "FW_OK:https://search.example/v1/websearch")

                # Persistent thread: workspace-write -> resume read-only MUST block wiki_write_page
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_ww = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "ww-start", "cwd": str(real_proj), "context_profile": "project", "sandbox": "workspace-write", "enable_iwiki": True},
                )
                self.assertEqual(r_ww["status"], "completed")
                self.assertEqual(_last_output(), "IWIKI_OK:wiki_write_page")
                pers_tid = r_ww["thread_id"]

                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_ro_res = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "ro-resume", "thread_id": pers_tid, "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "enable_iwiki": True},
                )
                self.assertEqual(r_ro_res["status"], "completed")
                self.assertIn("requires approval", _last_output())

                # Resume back to workspace-write -> wiki_write_page executes again
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_ww_res = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "ww-resume", "thread_id": pers_tid, "cwd": str(real_proj), "context_profile": "project", "sandbox": "workspace-write", "enable_iwiki": True},
                )
                self.assertEqual(r_ww_res["status"], "completed")
                self.assertEqual(_last_output(), "IWIKI_OK:wiki_write_page")

                # icodex_review attached to workspace-write thread with sandbox="read-only" MUST block wiki_write_page
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_rev_ro = await handle_icodex_review(
                    real_ctx,
                    {
                        "thread_id": pers_tid,
                        "target_type": "custom",
                        "instructions": "ro-review",
                        "cwd": str(real_proj),
                        "context_profile": "project",
                        "sandbox": "read-only",
                        "enable_iwiki": True,
                    },
                )
                self.assertEqual(r_rev_ro["status"], "completed")
                self.assertIn("requires approval", _last_output())

                # Persistent thread started with enable_iwiki=False -> resumed with enable_iwiki=True
                _next_call("mcp__iwiki_local", "wiki_bind")
                r_dis = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "dis-start", "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "enable_iwiki": False},
                )
                self.assertIn("unsupported call", _last_output())
                dis_tid = r_dis["thread_id"]

                _next_call("mcp__iwiki_local", "wiki_bind")
                r_en_res = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "en-resume", "thread_id": dis_tid, "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "enable_iwiki": True},
                )
                self.assertEqual(r_en_res["status"], "completed")
                self.assertEqual(_last_output(), "IWIKI_OK:wiki_bind")

                # Ephemeral thread: resuming with a different sandbox MUST fail closed (never silently bypass or destroy)
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_eph = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "eph-ww", "cwd": str(real_proj), "context_profile": "project", "sandbox": "workspace-write", "enable_iwiki": True, "ephemeral": True},
                )
                self.assertEqual(_last_output(), "IWIKI_OK:wiki_write_page")
                eph_tid = r_eph["thread_id"]
                r_eph_fail = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "eph-ro", "thread_id": eph_tid, "cwd": str(real_proj), "context_profile": "project", "sandbox": "read-only", "enable_iwiki": True},
                )
                self.assertEqual(r_eph_fail["status"], "failed", r_eph_fail)
                self.assertEqual(r_eph_fail["error"]["code"], "ephemeral_thread_config_immutable")
                # Ephemeral thread must still be alive when resumed with matching config
                _next_call("mcp__iwiki_local", "wiki_write_page")
                r_eph_same = await handle_icodex_run(
                    real_ctx,
                    {"prompt": "eph-ww-2", "thread_id": eph_tid, "cwd": str(real_proj), "context_profile": "project", "sandbox": "workspace-write", "enable_iwiki": True},
                )
                self.assertEqual(r_eph_same["status"], "completed")
                self.assertEqual(_last_output(), "IWIKI_OK:wiki_write_page")

                # 3c. Verify managed prepare_project_home read-only baseline works directly with plain
                #     thread/start (no config overrides, simulating lib/profile/runner.py)
                runner_proc = AppServerProcess(
                    [str(real_codex), "--dangerously-bypass-hook-trust", "app-server", "--stdio"],
                    cwd=probe_root,
                    env=dict(iwiki_env, CODEX_HOME=str(managed_home)),
                )
                await runner_proc.start(init_timeout=20.0)
                try:
                    th_r = await runner_proc.request(
                        "thread/start",
                        {"cwd": str(probe_root), "model": "mock-model"},
                        timeout=20.0,
                    )
                    tid_r = th_r["thread"]["id"]
                    for tool_name, expect_ok in (("wiki_bind", True), ("wiki_write_page", False)):
                        _next_call("mcp__iwiki", tool_name)
                        col_r = TurnCollector(thread_id=tid_r)
                        runner_proc.attach_collector(tid_r, col_r)
                        try:
                            await runner_proc.request(
                                "turn/start",
                                {"threadId": tid_r, "input": [{"type": "text", "text": "go"}], "cwd": str(probe_root)},
                                timeout=20.0,
                            )
                            await asyncio.wait_for(col_r.done.wait(), timeout=20.0)
                        finally:
                            runner_proc.detach_collector(tid_r, col_r)
                        if expect_ok:
                            self.assertEqual(_last_output(), f"IWIKI_OK:{tool_name}")
                        else:
                            self.assertIn("requires approval", _last_output())
                finally:
                    await runner_proc.close()
            finally:
                await real_pool.close_all()
                httpd.shutdown()
                httpd.server_close()
        finally:
            shutil.rmtree(probe_root, ignore_errors=True)

    async def test_zombie_reader_oversized_line_safe_close_and_recovery(self) -> None:
        oversized_mock = self._test_parent / "oversized-mock-codex"
        oversized_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        sys.stdout.write(json.dumps({'id': msg['id'], 'result': {'serverInfo': {'name': 'm'}}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif m == 'thread/start':\n"
            "        sys.stdout.write(json.dumps({'id': msg['id'], 'result': {'thread': {'id': 't1'}}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif m == 'turn/start':\n"
            "        # Emit a single line way larger than stream_limit=128 and stay alive on stdin\n"
            "        sys.stdout.write(json.dumps({'method': 'item/agentMessage/delta', 'params': {'threadId': 't1', 'delta': 'X' * 2048}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "        time.sleep(30)\n",
            encoding="utf-8",
        )
        oversized_mock.chmod(0o755)

        proc = AppServerProcess(
            [str(oversized_mock), "app-server", "--stdio"],
            cwd=self.workspace,
            env=dict(os.environ),
            stream_limit=128,
        )
        await proc.start(init_timeout=5.0)
        child_pid = proc.pid
        self.assertIsNotNone(child_pid)
        self.assertTrue(proc.is_alive)
        await proc.request("thread/start", {}, timeout=5.0)
        col = TurnCollector(thread_id="t1")
        proc.attach_collector("t1", col)

        with self.assertRaises(Exception):
            await proc.request("turn/start", {"threadId": "t1"}, timeout=5.0)

        await asyncio.wait_for(col.done.wait(), timeout=5.0)
        self.assertEqual((col.terminal_turn or {}).get("status"), "failed")
        # Reader failed -> is_alive MUST immediately be False (never zombie True)
        self.assertFalse(proc.is_alive)
        # Safe close from outside must not deadlock or raise
        await asyncio.wait_for(proc.close(), timeout=5.0)
        # Child OS process must be reaped/terminated
        for _ in range(30):
            try:
                os.kill(child_pid, 0)
                await asyncio.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            self.fail(f"Oversized-reader child PID {child_pid} stayed alive as zombie")

    async def test_review_dual_turn_id_cancel_no_steer_error_and_token_usage(self) -> None:
        log_file = self._test_parent / "review-dual.log"
        dual_mock = self._test_parent / "dual-review-codex"
        dual_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, threading, time\n"
            f"LOG = {str(log_file)!r}\n"
            "wlock = threading.Lock()\n"
            "interrupted = set()\n"
            "def send(o):\n"
            "    with wlock:\n"
            "        sys.stdout.write(json.dumps(o) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "def log(entry):\n"
            "    with open(LOG, 'a', encoding='utf-8') as f:\n"
            "        f.write(json.dumps(entry) + '\\n')\n"
            "tcnt = 0\n"
            "for raw in sys.stdin:\n"
            "    line = raw.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    msg = json.loads(line)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m, p = msg['id'], msg.get('method'), msg.get('params') or {}\n"
            "    if m == 'initialize':\n"
            "        send({'id': rid, 'result': {'serverInfo': {'name': 'dual'}}})\n"
            "    elif m == 'thread/start':\n"
            "        tcnt += 1\n"
            "        tid = f'thr-{tcnt}'\n"
            "        send({'id': rid, 'result': {'thread': {'id': tid, 'ephemeral': True}}})\n"
            "        # Emit a stale early idle event right after thread/start to verify clear_early_events!\n"
            "        send({'method': 'thread/status/changed', 'params': {'threadId': tid, 'status': {'type': 'idle'}}})\n"
            "    elif m == 'review/start':\n"
            "        tid = p['threadId']\n"
            "        tgt = p.get('target') or {}\n"
            "        root_id = f'root-{tcnt}'\n"
            "        child_id = f'child-{tcnt}'\n"
            "        send({'id': rid, 'result': {'reviewThreadId': tid, 'turn': {'id': root_id, 'status': 'inProgress'}}})\n"
            "        def _run(tid=tid, root_id=root_id, child_id=child_id, instr=tgt.get('instructions', '')):\n"
            "            send({'method': 'turn/started', 'params': {'threadId': tid, 'turn': {'id': child_id, 'rootTurnId': root_id, 'status': 'inProgress'}}})\n"
            "            send({'method': 'item/started', 'params': {'threadId': tid, 'turnId': child_id, 'item': {'id': 'er1', 'type': 'enteredReviewMode'}}})\n"
            "            if 'WAIT_CANCEL' in instr:\n"
            "                for _ in range(100):\n"
            "                    if child_id in interrupted:\n"
            "                        send({'method': 'turn/completed', 'params': {'threadId': tid, 'turnId': child_id, 'turn': {'id': child_id, 'status': 'interrupted'}}})\n"
            "                        return\n"
            "                    time.sleep(0.05)\n"
            "                send({'method': 'turn/completed', 'params': {'threadId': tid, 'turnId': child_id, 'turn': {'id': child_id, 'status': 'completed'}}})\n"
            "                return\n"
            "            send({'method': 'thread/tokenUsage/updated', 'params': {'threadId': tid, 'tokenUsage': {'totalTokens': 321}}})\n"
            "            send({'method': 'item/completed', 'params': {'threadId': tid, 'turnId': child_id, 'item': {'id': 'ex1', 'type': 'exitedReviewMode', 'review': 'Review fallback finding #1'}}})\n"
            "            if 'WITH_ERROR' in instr:\n"
            "                send({'method': 'error', 'params': {'threadId': tid, 'turnId': child_id, 'error': {'message': 'non-fatal warning'}}})\n"
            "            send({'method': 'turn/completed', 'params': {'threadId': tid, 'turnId': child_id, 'turn': {'id': child_id, 'status': 'completed'}}})\n"
            "        threading.Thread(target=_run, daemon=True).start()\n"
            "    elif m == 'turn/interrupt':\n"
            "        log({'interrupt': p})\n"
            "        interrupted.add(p.get('turnId'))\n"
            "        send({'id': rid, 'result': {'interrupted': True}})\n"
            "    else:\n"
            "        send({'id': rid, 'error': {'code': -32601, 'message': f'unknown {m}'}})\n",
            encoding="utf-8",
        )
        dual_mock.chmod(0o755)

        pool = AppServerPool(dual_mock)
        jobs = JobManager()
        ctx = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=self.shared_dir,
            homes_dir=self.homes_dir,
            codex_bin=dual_mock,
            startup_cwd=self.workspace,
            security=SecurityConfig(max_sandbox="workspace-write", allowed_roots=(self.workspace,)),
            pool=pool,
            jobs=jobs,
            base_env={"PATH": os.environ.get("PATH", "")},
        )
        proto = MCPProtocol(ctx)

        async def _call_local(name: str, arguments: dict) -> tuple[dict, bool]:
            resp = await proto.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            )
            return resp["result"]["structuredContent"], resp["result"]["isError"]

        try:
            # A. Cancel uses child turn_id (not root), and steer fails deterministically with job_not_steerable
            sc_start, err_start = await _call_local(
                "icodex_review",
                {"target_type": "custom", "instructions": "WAIT_CANCEL", "cwd": str(self.workspace), "async_mode": True},
            )
            self.assertFalse(err_start, sc_start)
            jid = sc_start["job_id"]
            await asyncio.sleep(0.15)
            sc_steer, err_steer = await _call_local("icodex_job_steer", {"job_id": jid, "prompt": "change focus"})
            self.assertTrue(err_steer)
            self.assertEqual(sc_steer["error"]["code"], "job_not_steerable")

            sc_cancel, err_cancel = await _call_local("icodex_job_cancel", {"job_id": jid})
            self.assertFalse(err_cancel)
            self.assertEqual(sc_cancel["status"], "cancelled")
            logged = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any(e["interrupt"]["turnId"] == "child-1" for e in logged), f"Expected child-1 in {logged}")

            # B. exitedReviewMode fallback text + token_usage + error propagation
            sc_rev, err_rev = await _call_local(
                "icodex_review",
                {"target_type": "custom", "instructions": "WITH_ERROR", "cwd": str(self.workspace)},
            )
            self.assertFalse(err_rev, sc_rev)
            self.assertEqual(sc_rev["final_text"], "Review fallback finding #1")
            self.assertEqual(sc_rev["turn_id"], "child-2")
            self.assertEqual(sc_rev["token_usage"], {"totalTokens": 321})
            self.assertIn("error", sc_rev)
            self.assertEqual(sc_rev["error"]["error"]["message"], "non-fatal warning")
        finally:
            await jobs.shutdown_all()
            await pool.close_all()

    async def test_evict_idle_protects_long_turn_and_inflight_rpc(self) -> None:
        slow_mock = self._test_parent / "slow-rpc-codex"
        slow_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, threading, time\n"
            "wlock = threading.Lock()\n"
            "def send(o):\n"
            "    with wlock:\n"
            "        sys.stdout.write(json.dumps(o) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m = msg['id'], msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        send({'id': rid, 'result': {'serverInfo': {'name': 'slow'}}})\n"
            "    elif m == 'command/exec':\n"
            "        def _slow_exec(r=rid):\n"
            "            time.sleep(0.35)\n"
            "            send({'id': r, 'result': {'exitCode': 0, 'stdout': 'done', 'stderr': ''}})\n"
            "        threading.Thread(target=_slow_exec, daemon=True).start()\n"
            "    elif m == 'thread/start':\n"
            "        send({'id': rid, 'result': {'thread': {'id': 't1'}}})\n"
            "    elif m == 'turn/start':\n"
            "        send({'id': rid, 'result': {'turn': {'id': 'turn-1', 'status': 'inProgress'}}})\n"
            "        def _slow_turn():\n"
            "            time.sleep(0.35)\n"
            "            send({'method': 'turn/completed', 'params': {'threadId': 't1', 'turnId': 'turn-1', 'turn': {'id': 'turn-1', 'status': 'completed'}}})\n"
            "        threading.Thread(target=_slow_turn, daemon=True).start()\n",
            encoding="utf-8",
        )
        slow_mock.chmod(0o755)

        pool = AppServerPool(slow_mock, idle_ttl=0.12)
        home = self._test_parent / "evict-home"
        home.mkdir(exist_ok=True)
        try:
            proc = await pool.acquire(home, self.workspace, dict(os.environ))
            # 1. In-flight RPC (command/exec) longer than idle_ttl must NOT be evicted
            rpc_task = asyncio.create_task(proc.request("command/exec", {"command": ["true"]}, timeout=5.0))
            await asyncio.sleep(0.2)
            self.assertEqual(await pool.evict_idle(), 0)
            self.assertTrue(proc.is_alive)
            res = await rpc_task
            self.assertEqual(res["exitCode"], 0)

            # 2. Active turn longer than idle_ttl must NOT be evicted
            await proc.request("thread/start", {}, timeout=5.0)
            col = TurnCollector(thread_id="t1")
            proc.attach_collector("t1", col)
            proc.active_turns += 1
            try:
                await proc.request("turn/start", {"threadId": "t1"}, timeout=5.0)
                await asyncio.sleep(0.2)
                self.assertEqual(await pool.evict_idle(), 0)
                self.assertTrue(proc.is_alive)
                await asyncio.wait_for(col.done.wait(), timeout=5.0)
            finally:
                proc.active_turns = max(0, proc.active_turns - 1)
                proc.mark_activity()
                proc.detach_collector("t1", col)

            # 3. Once truly idle beyond idle_ttl, evict_idle evicts cleanly
            await asyncio.sleep(0.2)
            self.assertEqual(await pool.evict_idle(), 1)
            self.assertFalse(proc.is_alive)
        finally:
            await pool.close_all()

    async def test_reconciliation_thread_closed_ephemeral_persistent_and_atomic_attach(self) -> None:
        from app_server_client import AppServerError

        # 1. thread/closed finalizes immediately (with collected message -> completed; empty -> failed)
        c_closed_ok = TurnCollector(thread_id="t-ok", turn_id="turn-1")
        c_closed_ok.handle_notification("item/completed", {"turnId": "turn-1", "item": {"id": "a1", "type": "agentMessage", "text": "Done before close"}})
        c_closed_ok.handle_notification("thread/closed", {"threadId": "t-ok"})
        self.assertTrue(c_closed_ok.done.is_set())
        self.assertEqual((c_closed_ok.terminal_turn or {}).get("status"), "completed")
        self.assertEqual(c_closed_ok.final_text, "Done before close")

        c_closed_empty = TurnCollector(thread_id="t-empty", turn_id="turn-1")
        c_closed_empty.handle_notification("thread/closed", {"threadId": "t-empty"})
        self.assertTrue(c_closed_empty.done.is_set())
        self.assertEqual((c_closed_empty.terminal_turn or {}).get("status"), "failed")
        self.assertEqual(((c_closed_empty.terminal_turn or {}).get("error") or {}).get("code"), "thread_closed")

        # 2. Persistent thread/status/changed (active -> idle without turn/completed) reconciles via thread/read(includeTurns=True)
        read_calls: list[dict] = []

        async def _reconcile_persistent(tid: str) -> dict:
            read_calls.append({"tid": tid, "mode": "persistent"})
            return {
                "id": tid,
                "status": {"type": "idle"},
                "turns": [
                    {
                        "id": "turn-p1",
                        "status": "completed",
                        "items": [{"id": "m1", "type": "agentMessage", "text": "Recovered from thread/read"}],
                    }
                ],
            }

        c_pers = TurnCollector(
            thread_id="t-pers",
            turn_id="turn-p1",
            reconcile_fn=_reconcile_persistent,
            reconcile_grace_seconds=0.1,
        )
        # Stale idle before active/turn_started must NOT schedule reconcile
        c_pers.handle_notification("thread/status/changed", {"threadId": "t-pers", "status": {"type": "idle"}})
        await asyncio.sleep(0.15)
        self.assertFalse(c_pers.done.is_set())
        self.assertEqual(len(read_calls), 0)

        c_pers.handle_notification("thread/status/changed", {"threadId": "t-pers", "status": {"type": "active"}})
        c_pers.handle_notification("thread/status/changed", {"threadId": "t-pers", "status": {"type": "idle"}})
        await asyncio.wait_for(c_pers.done.wait(), timeout=2.0)
        self.assertEqual(len(read_calls), 1)
        self.assertEqual(c_pers.final_text, "Recovered from thread/read")
        self.assertEqual((c_pers.terminal_turn or {}).get("status"), "completed")

        # 3. Normal turn/completed arriving during grace window cancels reconcile timer (0 thread/read calls)
        normal_reads = 0

        async def _reconcile_never(tid: str) -> dict:
            nonlocal normal_reads
            normal_reads += 1
            return {"id": tid, "status": {"type": "idle"}}

        c_norm = TurnCollector(
            thread_id="t-norm",
            turn_id="turn-n1",
            reconcile_fn=_reconcile_never,
            reconcile_grace_seconds=0.25,
        )
        c_norm.handle_notification("thread/status/changed", {"threadId": "t-norm", "status": {"type": "active"}})
        c_norm.handle_notification("thread/status/changed", {"threadId": "t-norm", "status": {"type": "idle"}})
        await asyncio.sleep(0.05)
        c_norm.handle_notification("turn/completed", {"threadId": "t-norm", "turnId": "turn-n1", "turn": {"id": "turn-n1", "status": "completed"}})
        await asyncio.sleep(0.3)
        self.assertEqual(normal_reads, 0, "Normal turn/completed must cancel reconcile timer")

        # 4. Ephemeral thread reconciliation via real _make_reconcile_fn falling back on -32600
        from tools import _make_reconcile_fn

        eph_calls: list[dict] = []

        class _FakeProc:
            is_alive = True

            async def request(self, method: str, params: dict, timeout: float = 10.0) -> dict:
                eph_calls.append(dict(params))
                if params.get("includeTurns") is True:
                    raise AppServerError("ephemeral threads do not support includeTurns", rpc_code=-32600)
                return {"thread": {"id": params["threadId"], "status": {"type": "idle"}, "ephemeral": True}}

        c_eph = TurnCollector(
            thread_id="t-eph",
            turn_id="turn-e1",
            reconcile_fn=_make_reconcile_fn(_FakeProc()),  # type: ignore[arg-type]
            reconcile_grace_seconds=0.1,
        )
        c_eph.handle_notification("turn/started", {"threadId": "t-eph", "turn": {"id": "turn-e1"}})
        c_eph.handle_notification("item/completed", {"threadId": "t-eph", "turnId": "turn-e1", "item": {"id": "e1", "type": "agentMessage", "text": "Ephemeral answer"}})
        c_eph.handle_notification("thread/status/changed", {"threadId": "t-eph", "status": {"type": "idle"}})
        await asyncio.wait_for(c_eph.done.wait(), timeout=2.0)
        self.assertEqual([c["includeTurns"] for c in eph_calls], [True, False])
        self.assertEqual(c_eph.final_text, "Ephemeral answer")
        self.assertEqual((c_eph.terminal_turn or {}).get("status"), "completed")

        # 5. Atomic attach_collector refuses silent overwrite of active collector
        dummy_proc = AppServerProcess(["/bin/true"], cwd=self.workspace, env={})
        active_c1 = TurnCollector(thread_id="dup-thr")
        active_c2 = TurnCollector(thread_id="dup-thr")
        dummy_proc.attach_collector("dup-thr", active_c1)
        with self.assertRaises(AppServerError) as dup_ctx:
            dummy_proc.attach_collector("dup-thr", active_c2)
        self.assertEqual(dup_ctx.exception.code, "thread_busy")

    async def test_heartbeat_burst_throttling_phase_logs_and_queued_snapshot(self) -> None:
        # 1. Burst delta throttling + O(1) partial_text_length + milestone telemetry
        cb_events: list[tuple[str, dict]] = []
        col = TurnCollector(
            thread_id="t-burst",
            turn_id="turn-b1",
            progress_cb=lambda ev, p: cb_events.append((ev, p)),
            delta_throttle_seconds=0.25,
        )
        col.handle_notification("item/started", {"turnId": "turn-b1", "item": {"id": "cmd1", "type": "commandExecution", "command": "pytest"}})
        col.handle_notification("item/commandExecution/outputDelta", {"turnId": "turn-b1", "delta": "running..."})
        col.handle_notification("item/completed", {"turnId": "turn-b1", "item": {"id": "cmd1", "type": "commandExecution", "command": "pytest"}})
        col.handle_notification("item/reasoning/summaryTextDelta", {"turnId": "turn-b1", "delta": "thinking"})
        col.handle_notification("item/mcpToolCall/progress", {"turnId": "turn-b1", "message": "indexing 50%"})
        col.handle_notification("turn/plan/updated", {"turnId": "turn-b1", "plan": [{"step": "a"}, {"step": "b"}]})
        for i in range(500):
            col.handle_notification("item/agentMessage/delta", {"turnId": "turn-b1", "itemId": "m1", "delta": "a"})
        await col.flush_progress()
        col.cancel_timers()

        self.assertEqual(len(col.partial_text), 500)
        self.assertEqual(col.partial_text_length, 500)
        delta_emits = [e for e in cb_events if e[0] == "delta"]
        self.assertLessEqual(len(delta_emits), 3, f"500 burst deltas must be throttled, got {len(delta_emits)}")
        snap_col = col.activity_snapshot()
        self.assertEqual(snap_col["activity_summary"]["commands_executed"], 1)
        self.assertEqual(snap_col["activity_summary"]["delta_chars"], 500)
        self.assertLessEqual(len(snap_col["recent_activity"]), 10)
        self.assertIn("plan_updated", [e["event"] for e in snap_col["recent_activity"]])

        # 2. Periodic heartbeat during start_and_await + wait_job without resetting last_activity_at,
        #    plus queued phase under max_concurrent_runs=1 and notifications/message on phase transitions
        jm = JobManager(max_concurrent_runs=1, heartbeat_interval=0.1)
        gate1 = asyncio.Event()
        gate2 = asyncio.Event()
        progress_msgs: list[str] = []
        log_msgs: list[tuple[str, str, dict | None]] = []

        async def _prog(_p: float, _t: float | None, msg: str) -> None:
            progress_msgs.append(msg)

        async def _log(level: str, msg: str, data: dict | None) -> None:
            log_msgs.append((level, msg, data))

        async def _slow_runner_1(job) -> dict:
            job.set_phase("running", message="slot 1 working")
            await job.emit_phase_log("running", "slot 1 working", force=True)
            job.started_event.set()
            await gate1.wait()
            return {"status": "completed", "text": "r1"}

        async def _slow_runner_2(job) -> dict:
            job.set_phase("running", message="slot 2 working")
            job.started_event.set()
            await gate2.wait()
            return {"status": "completed", "text": "r2"}

        try:
            res1 = await jm.start_and_await(
                kind="run",
                metadata={"n": 1},
                runner=_slow_runner_1,
                timeout_seconds=0.35,
                progress_sender=_prog,
                log_sender=_log,
            )
            self.assertEqual(res1["status"], "running")
            self.assertTrue(res1["promoted"])
            self.assertTrue(any(m.startswith("heartbeat:") for m in progress_msgs), progress_msgs)
            # Heartbeats must NOT reset seconds_since_last_activity back to 0!
            self.assertGreaterEqual(res1["seconds_since_last_activity"], 0.2)
            self.assertTrue(res1["worker_alive"])
            self.assertGreaterEqual(res1["progress_count"], 2)
            self.assertTrue(any(lvl == "info" for lvl, _, _ in log_msgs), log_msgs)

            # Start job 2 while slot 1 holds the semaphore -> must report phase == "queued"
            res2 = await jm.start_and_await(
                kind="run",
                metadata={"n": 2},
                runner=_slow_runner_2,
                timeout_seconds=0.15,
            )
            self.assertEqual(res2["status"], "running")
            self.assertEqual(res2["phase"], "queued")
            self.assertTrue(res2["worker_alive"])
            snap2 = jm.get(res2["job_id"]).to_snapshot()  # type: ignore[union-attr]
            self.assertEqual(snap2["phase"], "queued")

            # Heartbeat also runs during wait_job
            wait_msgs: list[str] = []

            async def _wprog(_p: float, _t: float | None, msg: str) -> None:
                wait_msgs.append(msg)

            res1_wait = await jm.wait_job(res1["job_id"], timeout_seconds=0.25, progress_sender=_wprog)
            self.assertIsNotNone(res1_wait)
            self.assertTrue(any(m.startswith("heartbeat:") for m in wait_msgs), wait_msgs)

            gate1.set()
            gate2.set()
            done1 = await jm.wait_job(res1["job_id"], timeout_seconds=2.0)
            done2 = await jm.wait_job(res2["job_id"], timeout_seconds=2.0)
            self.assertEqual(done1["status"], "completed")
            self.assertEqual(done2["status"], "completed")
        finally:
            gate1.set()
            gate2.set()
            await jm.shutdown_all()

    async def test_max_wait_timeout_clamp_exec_cancel_and_ephemeral_thread_read(self) -> None:
        term_log = self._test_parent / "exec-term.log"
        clamp_mock = self._test_parent / "clamp-mock-codex"
        clamp_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, threading, time\n"
            f"TERM_LOG = {str(term_log)!r}\n"
            "wlock = threading.Lock()\n"
            "terminated = set()\n"
            "def send(o):\n"
            "    with wlock:\n"
            "        sys.stdout.write(json.dumps(o) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m, p = msg['id'], msg.get('method'), msg.get('params') or {}\n"
            "    if m == 'initialize':\n"
            "        send({'id': rid, 'result': {'serverInfo': {'name': 'clamp'}}})\n"
            "    elif m == 'command/exec':\n"
            "        cmd = p.get('command') or []\n"
            "        pid = p.get('processId')\n"
            "        if cmd and cmd[0] == 'SLEEP_FOREVER':\n"
            "            def _wait_term(r=rid, pid=pid):\n"
            "                for _ in range(100):\n"
            "                    if pid in terminated:\n"
            "                        send({'id': r, 'result': {'exitCode': 143, 'stdout': '', 'stderr': 'terminated'}})\n"
            "                        return\n"
            "                    time.sleep(0.05)\n"
            "                send({'id': r, 'result': {'exitCode': 0, 'stdout': 'done', 'stderr': ''}})\n"
            "            threading.Thread(target=_wait_term, daemon=True).start()\n"
            "        else:\n"
            "            send({'id': rid, 'result': {'exitCode': 0, 'stdout': json.dumps({'timeoutMs': p.get('timeoutMs'), 'processId': pid}), 'stderr': ''}})\n"
            "    elif m == 'command/exec/terminate':\n"
            "        pid = p.get('processId')\n"
            "        terminated.add(pid)\n"
            "        with open(TERM_LOG, 'a', encoding='utf-8') as f:\n"
            "            f.write(str(pid) + '\\n')\n"
            "        send({'id': rid, 'result': {}})\n"
            "    elif m == 'thread/read':\n"
            "        if p.get('threadId') == 'eph-1' and p.get('includeTurns') is True:\n"
            "            send({'id': rid, 'error': {'code': -32600, 'message': 'ephemeral threads do not support includeTurns'}})\n"
            "        else:\n"
            "            send({'id': rid, 'result': {'thread': {'id': p.get('threadId'), 'ephemeral': True, 'status': {'type': 'idle'}}}})\n"
            "    elif m == 'thread/start':\n"
            "        send({'id': rid, 'result': {'thread': {'id': 't-slow'}}})\n"
            "    elif m == 'turn/start':\n"
            "        send({'id': rid, 'result': {'turn': {'id': 'turn-s1', 'status': 'inProgress'}}})\n"
            "        def _slow():\n"
            "            time.sleep(2.0)\n"
            "            send({'method': 'turn/completed', 'params': {'threadId': 't-slow', 'turnId': 'turn-s1', 'turn': {'id': 'turn-s1', 'status': 'completed'}}})\n"
            "        threading.Thread(target=_slow, daemon=True).start()\n"
            "    elif m == 'turn/interrupt':\n"
            "        send({'id': rid, 'result': {'interrupted': True}})\n",
            encoding="utf-8",
        )
        clamp_mock.chmod(0o755)

        pool = AppServerPool(clamp_mock)
        jobs = JobManager(heartbeat_interval=0.1)
        ctx = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=self.shared_dir,
            homes_dir=self.homes_dir,
            codex_bin=clamp_mock,
            startup_cwd=self.workspace,
            security=SecurityConfig(max_sandbox="workspace-write", allowed_roots=(self.workspace,)),
            pool=pool,
            jobs=jobs,
            base_env={"PATH": os.environ.get("PATH", "")},
            default_timeout=0.4,
            max_wait_timeout=0.5,
        )
        proto = MCPProtocol(ctx)

        async def _call_c(name: str, arguments: dict, req_id: int = 1) -> tuple[dict, bool]:
            resp = await proto.handle_message(
                {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            )
            return resp["result"]["structuredContent"], resp["result"]["isError"]

        try:
            # 1. icodex_run timeout_seconds soft-clamped to max_wait_timeout=0.5
            sc_run, err_run = await _call_c(
                "icodex_run",
                {"prompt": "hi", "cwd": str(self.workspace), "timeout_seconds": 999},
            )
            self.assertFalse(err_run, sc_run)
            self.assertEqual(sc_run["status"], "running")
            self.assertEqual(sc_run["effective_timeout_seconds"], 0.5)
            self.assertTrue(sc_run["timeout_clamped"])

            # 2. icodex_job_wait timeout_seconds soft-clamped to max_wait_timeout=0.5
            sc_wait, err_wait = await _call_c(
                "icodex_job_wait",
                {"job_id": sc_run["job_id"], "timeout_seconds": 999},
            )
            self.assertFalse(err_wait, sc_wait)
            self.assertEqual(sc_wait["effective_timeout_seconds"], 0.5)
            self.assertTrue(sc_wait["timeout_clamped"])
            await _call_c("icodex_job_cancel", {"job_id": sc_run["job_id"]})

            # 3. icodex_exec_command clamps timeout_ms and sends processId
            sc_ex, err_ex = await _call_c(
                "icodex_exec_command",
                {"command": ["echo", "ok"], "cwd": str(self.workspace), "timeout_ms": 999999},
            )
            self.assertFalse(err_ex, sc_ex)
            self.assertEqual(sc_ex["effective_timeout_seconds"], 0.5)
            self.assertTrue(sc_ex["timeout_clamped"])
            echoed = json.loads(sc_ex["stdout"])
            self.assertEqual(echoed["timeoutMs"], 500)
            self.assertTrue(str(echoed["processId"]).startswith("exec_"))

            # 4. icodex_exec_command cancelled via MCP notifications/cancelled invokes command/exec/terminate
            exec_task = asyncio.create_task(
                proto.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 77,
                        "method": "tools/call",
                        "params": {
                            "name": "icodex_exec_command",
                            "arguments": {"command": ["SLEEP_FOREVER"], "cwd": str(self.workspace), "timeout_ms": 500},
                        },
                    }
                )
            )
            await asyncio.sleep(0.15)
            await proto.handle_message(
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 77}}
            )
            exec_resp = await asyncio.wait_for(exec_task, timeout=3.0)
            self.assertTrue(exec_resp["result"]["isError"])
            self.assertTrue(term_log.is_file(), "command/exec/terminate must have been invoked")
            self.assertTrue(term_log.read_text(encoding="utf-8").strip().startswith("exec_"))

            # 5. icodex_threads(action="read") ephemeral fallback
            sc_rd_def, err_rd_def = await _call_c(
                "icodex_threads",
                {"action": "read", "thread_id": "eph-1", "cwd": str(self.workspace)},
            )
            self.assertFalse(err_rd_def, sc_rd_def)
            self.assertTrue(sc_rd_def.get("turns_omitted_ephemeral"))
            self.assertEqual(sc_rd_def["thread"]["id"], "eph-1")

            # Explicit include_turns=True still surfaces the error
            sc_rd_exp, err_rd_exp = await _call_c(
                "icodex_threads",
                {"action": "read", "thread_id": "eph-1", "include_turns": True, "cwd": str(self.workspace)},
            )
            self.assertTrue(err_rd_exp)
            self.assertIn("ephemeral", sc_rd_exp["error"]["message"].lower())
        finally:
            await jobs.shutdown_all()
            await pool.close_all()

    async def test_bounded_home_lock_timeout_and_profile_stderr_progress(self) -> None:
        import fcntl
        from homes import _file_lock

        # 1. Bounded flock timeout raises PolicyError("home_lock_timeout") instead of blocking forever
        lock_file = self._test_parent / "held.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(PolicyError) as lerr:
                with _file_lock(lock_file, timeout=0.15):
                    pass
            self.assertEqual(lerr.exception.code, "home_lock_timeout")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 2. lib/profile/app_server.py opt-in ICODEX_PROFILE_PROGRESS=1 writes single-line progress to stderr only
        profile_dir = str(REPO_ROOT / "lib" / "profile")
        fake_as = self._test_parent / "profile-progress-as"
        fake_as.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m = msg['id'], msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'id': rid, 'result': {'ok': True}}), flush=True)\n"
            "    elif m == 'turn/start':\n"
            "        print(json.dumps({'id': rid, 'result': {'turn': {'id': 't1'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'item/started', 'params': {'item': {'type': 'commandExecution'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'item/completed', 'params': {'item': {'type': 'commandExecution'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'turn/completed', 'params': {'turn': {'id': 't1', 'status': 'completed', 'items': []}}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_as.chmod(0o755)

        probe_code = (
            f"import json, sys; sys.path.insert(0, {profile_dir!r}); "
            "from pathlib import Path; from app_server import AppServerClient; "
            f"c = AppServerClient([{str(fake_as)!r}], Path({str(self.workspace)!r})); "
            "c.request('initialize', {}); "
            "c.request('turn/start', {}); "
            "t = c.wait_for_turn('t1'); c.close(); "
            "print(json.dumps({'status': t['status']}))"
        )
        # Opt-in enabled -> stderr has [icodex-profile], stdout is strictly valid JSON
        env_on = dict(os.environ, ICODEX_PROFILE_PROGRESS="1")
        p_on = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, env=env_on, timeout=10)
        self.assertEqual(p_on.returncode, 0, p_on.stderr)
        self.assertEqual(json.loads(p_on.stdout.strip()), {"status": "completed"})
        self.assertIn("[icodex-profile] event=item_started item_type=commandExecution", p_on.stderr)
        self.assertIn("[icodex-profile] phase=completed event=turn_completed", p_on.stderr)

        # Opt-in unset -> zero [icodex-profile] output on stderr, stdout still clean JSON
        env_off = {k: v for k, v in os.environ.items() if k != "ICODEX_PROFILE_PROGRESS"}
        p_off = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, env=env_off, timeout=10)
        self.assertEqual(p_off.returncode, 0, p_off.stderr)
        self.assertEqual(json.loads(p_off.stdout.strip()), {"status": "completed"})
        self.assertEqual(p_off.stderr.strip(), "")

        # 3. _run_profile_subcommand passes ICODEX_PROFILE_PROGRESS=1 and ingests stderr progress into Job
        progress_runner = self._test_parent / "progress-runner.py"
        progress_runner.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "sys.stderr.write('[icodex-profile] event=task_started topic=demo task=t1\\n')\n"
            "sys.stderr.flush()\n"
            "print(json.dumps({'progress_env': os.environ.get('ICODEX_PROFILE_PROGRESS')}), flush=True)\n",
            encoding="utf-8",
        )
        progress_runner.chmod(0o755)
        old_runner = self.ctx.runner_script
        self.ctx.runner_script = progress_runner
        try:
            notifs: list[dict] = []

            async def _collect(m: dict) -> None:
                notifs.append(m)

            resp = await self.proto.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {
                        "name": "icodex_run_task",
                        "arguments": {"topic": "demo", "task_id": "t1", "cwd": str(self.workspace)},
                        "_meta": {"progressToken": "pt-prof"},
                    },
                },
                send_notification=_collect,
            )
            sc = resp["result"]["structuredContent"]
            self.assertFalse(resp["result"]["isError"], sc)
            self.assertEqual(sc["parsed"]["progress_env"], "1")
            prog_texts = [n["params"]["message"] for n in notifs if n.get("method") == "notifications/progress"]
            self.assertTrue(any("[icodex-profile] event=task_started" in t for t in prog_texts), prog_texts)
        finally:
            self.ctx.runner_script = old_runner

        # 4. _run_via_exec_fallback feeds redacted stderr lines into Job progress
        stderr_exec_bin = self._test_parent / "stderr-exec-codex"
        stderr_exec_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "sys.stderr.write('exec working step 1 super-secret-gpu-token-value\\n')\n"
            "sys.stderr.flush()\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'EXEC_STDERR_OK'}}), flush=True)\n",
            encoding="utf-8",
        )
        stderr_exec_bin.chmod(0o755)
        old_bin = self.ctx.codex_bin
        self.ctx.codex_bin = stderr_exec_bin
        try:
            exec_notifs: list[dict] = []

            async def _collect_exec(m: dict) -> None:
                exec_notifs.append(m)

            resp_ex = await self.proto.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "tools/call",
                    "params": {
                        "name": "icodex_run",
                        "arguments": {"prompt": "hello", "backend": "exec", "cwd": str(self.workspace)},
                        "_meta": {"progressToken": "pt-exec"},
                    },
                },
                send_notification=_collect_exec,
            )
            sc_ex = resp_ex["result"]["structuredContent"]
            self.assertFalse(resp_ex["result"]["isError"], sc_ex)
            self.assertEqual(sc_ex["final_text"], "EXEC_STDERR_OK")
            ex_prog = [n["params"]["message"] for n in exec_notifs if n.get("method") == "notifications/progress"]
            self.assertTrue(any("exec_stderr: exec working step 1" in t for t in ex_prog), ex_prog)
            self.assertFalse(any("super-secret-gpu-token-value" in t for t in ex_prog), ex_prog)
        finally:
            self.ctx.codex_bin = old_bin

    async def test_terminal_job_pump_guard_concurrent_wait_heartbeats_and_progress_redaction(self) -> None:
        from jobs import Job
        from tools import _redact_collector_snapshot

        # 1. Late _progress_pump callback must NOT overwrite terminal job.phase or active_item
        j = Job(job_id="j-term", kind="run")

        async def _slow_cb(_ev: str, _p: dict) -> None:
            await asyncio.sleep(0.05)
            j.apply_collector_snapshot(col.activity_snapshot())

        col = TurnCollector(thread_id="t-term", turn_id="u-term", progress_cb=_slow_cb)
        col.handle_notification(
            "item/started",
            {"turnId": "u-term", "item": {"id": "c1", "type": "commandExecution", "command": "echo super-secret-gpu-token-value"}},
        )
        col.cancel_timers()
        j.status = "cancelled"
        j.phase = "cancelled"
        j.active_item = None
        j.done_event.set()
        await asyncio.sleep(0.1)
        self.assertEqual(j.phase, "cancelled")
        self.assertIsNone(j.active_item)
        # Also verify _redact_collector_snapshot redacts secrets in active_item.summary and recent_activity[].detail
        redacted_snap = _redact_collector_snapshot(self.ctx, col.activity_snapshot())
        self.assertNotIn("super-secret-gpu-token-value", str(redacted_snap))

        # 2. Concurrent wait_job callers must NOT receive duplicated N^2 heartbeats
        jm = JobManager(heartbeat_interval=0.1)
        gate = asyncio.Event()

        async def _hold_runner(job: Job) -> dict:
            job.started_event.set()
            await gate.wait()
            return {"status": "completed"}

        try:
            started = await jm.start_and_await(
                kind="run", metadata={}, runner=_hold_runner, timeout_seconds=0.05, async_mode=True
            )
            hb1: list[str] = []
            hb2: list[str] = []

            async def _p1(_p: float, _t: float | None, m: str) -> None:
                hb1.append(m)

            async def _p2(_p: float, _t: float | None, m: str) -> None:
                hb2.append(m)

            await asyncio.gather(
                jm.wait_job(started["job_id"], timeout_seconds=0.25, progress_sender=_p1),
                jm.wait_job(started["job_id"], timeout_seconds=0.25, progress_sender=_p2),
            )
            # In 0.25s at 0.1s interval, each waiter gets 2 heartbeats (not 4 from cross-broadcast)
            self.assertLessEqual(len(hb1), 2, f"Duplicate heartbeats sent to waiter 1: {hb1}")
            self.assertLessEqual(len(hb2), 2, f"Duplicate heartbeats sent to waiter 2: {hb2}")
            self.assertGreaterEqual(len(hb1), 1)
            self.assertGreaterEqual(len(hb2), 1)
        finally:
            gate.set()
            await jm.shutdown_all()

        # 3. MCPProtocol._send_progress redacts secrets from progress notifications
        redacted_notifs: list[dict] = []

        async def _capture(m: dict) -> None:
            redacted_notifs.append(m)

        secret_mock = self._test_parent / "secret-progress-codex"
        secret_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m = msg['id'], msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'id': rid, 'result': {'serverInfo': {'name': 's'}}}), flush=True)\n"
            "    elif m == 'thread/start':\n"
            "        print(json.dumps({'id': rid, 'result': {'thread': {'id': 'ts1'}}}), flush=True)\n"
            "    elif m == 'turn/start':\n"
            "        print(json.dumps({'id': rid, 'result': {'turn': {'id': 'tu1', 'status': 'inProgress'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'item/started', 'params': {'threadId': 'ts1', 'turnId': 'tu1', 'item': {'id': 'cmd1', 'type': 'commandExecution', 'command': 'curl -H super-secret-gpu-token-value'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'item/completed', 'params': {'threadId': 'ts1', 'turnId': 'tu1', 'item': {'id': 'a1', 'type': 'agentMessage', 'text': 'OK'}}}), flush=True)\n"
            "        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': 'ts1', 'turnId': 'tu1', 'turn': {'id': 'tu1', 'status': 'completed'}}}), flush=True)\n",
            encoding="utf-8",
        )
        secret_mock.chmod(0o755)
        pool_s = AppServerPool(secret_mock)
        jobs_s = JobManager()
        ctx_s = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=self.shared_dir,
            homes_dir=self.homes_dir,
            codex_bin=secret_mock,
            startup_cwd=self.workspace,
            security=SecurityConfig(max_sandbox="workspace-write", allowed_roots=(self.workspace,)),
            pool=pool_s,
            jobs=jobs_s,
            base_env={"PATH": os.environ.get("PATH", ""), "CUSTOM_API_SECRET": "super-secret-gpu-token-value"},
        )
        proto_s = MCPProtocol(ctx_s)
        try:
            resp_s = await proto_s.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 93,
                    "method": "tools/call",
                    "params": {
                        "name": "icodex_run",
                        "arguments": {"prompt": "test", "cwd": str(self.workspace)},
                        "_meta": {"progressToken": "pt-sec"},
                    },
                },
                send_notification=_capture,
            )
            sc_s = resp_s["result"]["structuredContent"]
            self.assertEqual(sc_s["status"], "completed")
            snap_s = jobs_s.get(sc_s["job_id"]).to_snapshot()  # type: ignore[union-attr]
            self.assertNotIn("super-secret-gpu-token-value", json.dumps(redacted_notifs))
            self.assertNotIn("super-secret-gpu-token-value", json.dumps(snap_s))
        finally:
            await jobs_s.shutdown_all()
            await pool_s.close_all()

    async def test_reconciliation_not_loaded_empty_and_review_null_root_turn_id(self) -> None:
        # 1. notLoaded with empty output must fail (thread_not_loaded), NOT silently complete
        async def _rec_not_loaded(tid: str) -> dict:
            return {"id": tid, "status": {"type": "notLoaded"}, "turns": []}

        c_nl = TurnCollector(
            thread_id="t-nl",
            turn_id="u-nl",
            reconcile_fn=_rec_not_loaded,
            reconcile_grace_seconds=0.05,
        )
        c_nl.handle_notification("turn/started", {"threadId": "t-nl", "turn": {"id": "u-nl"}})
        c_nl.handle_notification("thread/status/changed", {"threadId": "t-nl", "status": {"type": "notLoaded"}})
        await asyncio.wait_for(c_nl.done.wait(), timeout=2.0)
        self.assertEqual((c_nl.terminal_turn or {}).get("status"), "failed")
        self.assertEqual(((c_nl.terminal_turn or {}).get("error") or {}).get("code"), "thread_not_loaded")

        # 2. Persistent thread returning unrelated prior turns + zero collected output must fail
        async def _rec_unmatched_turns(tid: str) -> dict:
            return {"id": tid, "status": {"type": "idle"}, "turns": [{"id": "old-turn", "status": "completed", "items": []}]}

        c_um = TurnCollector(
            thread_id="t-um",
            turn_id="u-new",
            reconcile_fn=_rec_unmatched_turns,
            reconcile_grace_seconds=0.05,
        )
        c_um.handle_notification("turn/started", {"threadId": "t-um", "turn": {"id": "u-new"}})
        c_um.handle_notification("thread/status/changed", {"threadId": "t-um", "status": {"type": "idle"}})
        await asyncio.wait_for(c_um.done.wait(), timeout=2.0)
        self.assertEqual((c_um.terminal_turn or {}).get("status"), "failed")

        # 3. Review TurnCollector with accept_first_started_turn=True adopts child turn even when rootTurnId is null
        c_rev = TurnCollector(
            thread_id="t-rev-null",
            turn_id="root-null-1",
            accept_first_started_turn=True,
        )
        c_rev.handle_notification("turn/started", {"threadId": "t-rev-null", "turn": {"id": "child-null-1", "rootTurnId": None}})
        c_rev.handle_notification("item/completed", {"threadId": "t-rev-null", "turnId": "child-null-1", "item": {"id": "ex1", "type": "exitedReviewMode", "review": "Null root review ok"}})
        self.assertEqual(c_rev.partial_text_length, len("Null root review ok"))
        c_rev.handle_notification("turn/completed", {"threadId": "t-rev-null", "turnId": "child-null-1", "turn": {"id": "child-null-1", "status": "completed"}})
        self.assertTrue(c_rev.done.is_set())
        self.assertEqual(c_rev.active_turn_id, "child-null-1")
        self.assertEqual(c_rev.final_text, "Null root review ok")

    async def test_exec_direct_cancel_worktree_mid_create_cancel_and_nonfinite_lock(self) -> None:
        import fcntl
        from homes import _file_lock
        import tools as tools_mod

        # 1. Non-finite ICODEX_MCP_HOME_LOCK_TIMEOUT falls back to bounded timeout (not inf)
        import homes as homes_mod
        lock_file = self._test_parent / "nonfinite.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        old_env_lock = os.environ.get("ICODEX_MCP_HOME_LOCK_TIMEOUT")
        old_default_lock = homes_mod._DEFAULT_FILE_LOCK_TIMEOUT
        homes_mod._DEFAULT_FILE_LOCK_TIMEOUT = 0.12
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(PolicyError) as err_inf:
                with _file_lock(lock_file, timeout=float("inf")):
                    pass
            os.environ["ICODEX_MCP_HOME_LOCK_TIMEOUT"] = "inf"
            with self.assertRaises(PolicyError) as err_env_inf:
                with _file_lock(lock_file):
                    pass
            os.environ["ICODEX_MCP_HOME_LOCK_TIMEOUT"] = "nan"
            with self.assertRaises(PolicyError) as err_nan:
                with _file_lock(lock_file):
                    pass
            self.assertEqual(err_inf.exception.code, "home_lock_timeout")
            self.assertEqual(err_env_inf.exception.code, "home_lock_timeout")
            self.assertEqual(err_nan.exception.code, "home_lock_timeout")
        finally:
            homes_mod._DEFAULT_FILE_LOCK_TIMEOUT = old_default_lock
            if old_env_lock is None:
                os.environ.pop("ICODEX_MCP_HOME_LOCK_TIMEOUT", None)
            else:
                os.environ["ICODEX_MCP_HOME_LOCK_TIMEOUT"] = old_env_lock
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 2. Direct task cancellation on handle_icodex_exec_command invokes command/exec/terminate
        #    and default timeout_ms clamped by smaller max_wait_timeout reports timeout_clamped=True
        term_log = self._test_parent / "direct-cancel-term.log"
        direct_mock = self._test_parent / "direct-cancel-codex"
        direct_mock.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, threading, time\n"
            f"TERM_LOG = {str(term_log)!r}\n"
            "wlock = threading.Lock()\n"
            "def send(o):\n"
            "    with wlock:\n"
            "        sys.stdout.write(json.dumps(o) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid, m, p = msg['id'], msg.get('method'), msg.get('params') or {}\n"
            "    if m == 'initialize':\n"
            "        send({'id': rid, 'result': {'serverInfo': {'name': 'dc'}}})\n"
            "    elif m == 'command/exec':\n"
            "        if (p.get('command') or [''])[0] == 'HANG':\n"
            "            threading.Thread(target=lambda r=rid: (time.sleep(10), send({'id': r, 'result': {'exitCode': 0, 'stdout': '', 'stderr': ''}})), daemon=True).start()\n"
            "        else:\n"
            "            send({'id': rid, 'result': {'exitCode': 0, 'stdout': json.dumps({'timeoutMs': p.get('timeoutMs')}), 'stderr': ''}})\n"
            "    elif m == 'command/exec/terminate':\n"
            "        with open(TERM_LOG, 'a', encoding='utf-8') as f:\n"
            "            f.write(str(p.get('processId')) + '\\n')\n"
            "        send({'id': rid, 'result': {}})\n",
            encoding="utf-8",
        )
        direct_mock.chmod(0o755)
        pool_d = AppServerPool(direct_mock)
        jobs_d = JobManager()
        ctx_d = RuntimeContext(
            icodex_root=REPO_ROOT,
            shared_dir=self.shared_dir,
            homes_dir=self.homes_dir,
            codex_bin=direct_mock,
            startup_cwd=self.workspace,
            security=SecurityConfig(max_sandbox="workspace-write", allowed_roots=(self.workspace,)),
            pool=pool_d,
            jobs=jobs_d,
            base_env={"PATH": os.environ.get("PATH", "")},
            max_wait_timeout=0.5,
        )
        try:
            # Default timeout_ms (omitted) clamped by max_wait_timeout=0.5 -> timeout_clamped=True & timeoutMs=500
            sc_def = await tools_mod.handle_icodex_exec_command(
                ctx_d, {"command": ["echo", "ok"], "cwd": str(self.workspace)}
            )
            self.assertTrue(sc_def["timeout_clamped"])
            self.assertEqual(sc_def["effective_timeout_seconds"], 0.5)
            self.assertEqual(json.loads(sc_def["stdout"])["timeoutMs"], 500)

            # Direct task.cancel() (e.g. BrokenPipeError shutdown without notifications/cancelled) terminates child
            t_exec = asyncio.create_task(
                tools_mod.handle_icodex_exec_command(
                    ctx_d, {"command": ["HANG"], "cwd": str(self.workspace)}
                )
            )
            await asyncio.sleep(0.15)
            t_exec.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t_exec
            self.assertTrue(term_log.is_file(), "Direct task cancellation must call command/exec/terminate")
        finally:
            await jobs_d.shutdown_all()
            await pool_d.close_all()

        # 3. Cancelling icodex_run(worktree=True, keep_worktree=False) mid-_create_git_worktree cleans up created worktree
        entered_create = asyncio.Event()
        removed_calls: list[tuple[Path, Path, str]] = []
        loop = asyncio.get_running_loop()
        orig_create = tools_mod._create_git_worktree
        orig_remove = tools_mod._remove_git_worktree

        def _fake_slow_create(cwd: Path, branch: str | None, allowed_roots: tuple[Path, ...]):
            loop.call_soon_threadsafe(entered_create.set)
            time.sleep(0.25)
            return cwd, cwd / "fake-wt", "fake-branch"

        def _fake_remove(repo_root: Path, wt_path: Path, wt_branch: str) -> None:
            removed_calls.append((repo_root, wt_path, wt_branch))

        tools_mod._create_git_worktree = _fake_slow_create
        tools_mod._remove_git_worktree = _fake_remove
        try:
            run_task = asyncio.create_task(
                tools_mod.handle_icodex_run(
                    self.ctx,
                    {
                        "prompt": "hi",
                        "cwd": str(self.workspace),
                        "worktree": True,
                        "keep_worktree": False,
                        "async_mode": True,
                    },
                )
            )
            await asyncio.wait_for(entered_create.wait(), timeout=2.0)
            # Find the created job and cancel it while _create_git_worktree is still running in thread
            running_jobs = [j for j in self.ctx.jobs.list_jobs() if j["status"] == "running"]
            self.assertTrue(running_jobs)
            await self.ctx.jobs.cancel_job(running_jobs[0]["job_id"])
            await asyncio.wait_for(run_task, timeout=2.0)
            # Wait for background thread to finish _fake_slow_create and run cleanup
            for _ in range(30):
                if removed_calls:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(len(removed_calls), 1, "Mid-creation cancelled worktree must be cleaned up")
            self.assertEqual(removed_calls[0][2], "fake-branch")
        finally:
            tools_mod._create_git_worktree = orig_create
            tools_mod._remove_git_worktree = orig_remove


if __name__ == "__main__":
    unittest.main(verbosity=2)
