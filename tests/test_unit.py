"""Offline unit tests for codex-worker plugin modules."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.app_server_client import AppServerClient, DEFAULT_HEAVY_PLUGINS
from server.codex_discovery import find_codex_binary
from server.codex_mcp_server import CodexMcpRouter
from server.worktree_manager import cleanup_worktree, create_worktree, get_worktree_summary


MOCK_APP_SERVER_CODE = r'''
import json, sys, time

state_file = sys.argv[1]
log = []

def record(msg):
    log.append(msg)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(log, f)

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

active_turn = None
turn_seq = 0
thread_seq = 0

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    record({"in": msg})
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        emit({"id": req_id, "result": {"userAgent": "mock/0.172.0"}})
    elif method == "initialized":
        continue
    elif method == "model/list":
        emit({"id": req_id, "result": {"data": [{"id": "mock-codex-model", "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}], "serviceTiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}]}]}})
    elif method == "project/list":
        emit({"id": req_id, "result": {"data": [{"id": "proj_demo", "name": "Demo", "roots": [params.get("root_hint") or "/tmp/demo_repo"]}]}})
    elif method == "thread/start":
        thread_seq += 1
        new_tid = "th_123" if thread_seq == 1 else f"th_{122 + thread_seq}"
        emit({"id": req_id, "result": {"thread": {"id": new_tid}, "model": params.get("model") or "mock-codex-model", "reasoningEffort": (params.get("config") or {}).get("model_reasoning_effort") or "low", "serviceTier": params.get("serviceTier"), "cwd": params.get("cwd")}})
    elif method == "thread/settings/update":
        emit({"id": req_id, "result": {}})
    elif method == "thread/name/set":
        emit({"id": req_id, "result": {}})
    elif method == "thread/fork":
        emit({"id": req_id, "result": {"thread": {"id": "th_fork_456"}, "model": params.get("model") or "mock-codex-model", "reasoningEffort": (params.get("config") or {}).get("model_reasoning_effort") or "medium", "cwd": params.get("cwd") or "/tmp"}})
    elif method == "thread/read":
        emit({"id": req_id, "result": {"thread": {"id": params.get("threadId"), "turns": []}}})
    elif method == "thread/list":
        emit({"id": req_id, "result": {"data": [{"id": "th_123"}]}})
    elif method == "turn/start":
        tid = params.get("threadId")
        text = (params.get("input") or [{}])[0].get("text", "")
        turn_seq += 1
        turn_id = "turn_approval" if "NEEDS_APPROVAL" in text else ("turn_slow" if "SLOW" in text else f"turn_{turn_seq}")
        active_turn = (tid, turn_id)
        emit({"id": req_id, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        emit({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": turn_id}}})
        if turn_id == "turn_approval":
            emit({"id": 9001, "method": "item/commandExecution/requestApproval", "params": {"threadId": tid, "turnId": turn_id, "command": "pytest"}})
        elif turn_id == "turn_slow":
            emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "working..."}})
        else:
            emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "OK:" + text}})
            emit({"method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"last": {"inputTokens": 42}}}})
            emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
    elif method == "turn/steer":
        emit({"id": req_id, "result": {"turnId": params.get("expectedTurnId")}})
    elif method == "turn/interrupt":
        tid = params.get("threadId")
        turn_id = params.get("turnId")
        emit({"id": req_id, "result": {}})
        emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}}})
    elif req_id == 9001 and "result" in msg:
        tid, turn_id = active_turn
        emit({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "delta": "APPROVED:" + msg["result"]["decision"]}})
        emit({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
'''


class TestCodexDiscovery(unittest.TestCase):
    def test_env_override_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "codex"
            fake.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            fake.chmod(0o755)
            old = os.environ.get("CODEX_BIN")
            os.environ["CODEX_BIN"] = str(fake)
            try:
                self.assertEqual(find_codex_binary(), str(fake))
            finally:
                if old is None:
                    os.environ.pop("CODEX_BIN", None)
                else:
                    os.environ["CODEX_BIN"] = old

    def test_env_override_missing_raises(self) -> None:
        old = os.environ.get("CODEX_BIN")
        os.environ["CODEX_BIN"] = "/nonexistent/path/to/codex-missing"
        try:
            with self.assertRaises(FileNotFoundError):
                find_codex_binary()
        finally:
            if old is None:
                os.environ.pop("CODEX_BIN", None)
            else:
                os.environ["CODEX_BIN"] = old


class TestWorktreeManager(unittest.TestCase):
    def test_create_summary_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            data_dir = Path(tmp) / "data"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "hello.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "hello.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            wt = create_worktree(str(repo), str(data_dir), label="feat-x")
            wt_path = Path(wt["worktree_path"])
            self.assertTrue(wt_path.exists())
            self.assertTrue(wt["branch"].startswith("codex-worker/"))

            (wt_path / "hello.txt").write_text("v2\n", encoding="utf-8")
            summary = get_worktree_summary(str(wt_path))
            self.assertTrue(summary["exists"])
            self.assertIn("hello.txt", summary["status_short"])
            self.assertIn("hello.txt", summary["diff_stat"])

            cleaned = cleanup_worktree(str(wt_path), str(data_dir), delete_branch=True, force=True)
            self.assertTrue(cleaned["removed"])
            self.assertTrue(cleaned["branch_deleted"])
            self.assertFalse(wt_path.exists())


class TestMcpRouterAndClient(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.mock_script = self.tmp_path / "mock_app_server.py"
        self.mock_script.write_text(MOCK_APP_SERVER_CODE, encoding="utf-8")
        self.state_file = self.tmp_path / "calls.json"
        self.data_dir = self.tmp_path / "data"
        self.client_created = False

        def make_client() -> AppServerClient:
            self.client_created = True
            return AppServerClient(
                command_factory=lambda: [
                    sys.executable,
                    "-u",
                    str(self.mock_script),
                    str(self.state_file),
                ]
            )

        self.router = CodexMcpRouter(data_dir=str(self.data_dir), client_factory=make_client)

    def tearDown(self) -> None:
        self.router.close()
        self.tmp.cleanup()

    def _call_tool(self, name: str, arguments: dict) -> tuple:
        resp = self.router.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert resp is not None
        res = resp["result"]
        payload = json.loads(res["content"][0]["text"])
        return payload, res["isError"]

    def test_lazy_start_on_initialize_and_tools_list(self) -> None:
        init_resp = self.router.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        )
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "codex-worker")
        list_resp = self.router.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = list_resp["result"]["tools"]
        self.assertEqual(len(tools), 13)
        self.assertIn("codex_wait_any", [t["name"] for t in tools])
        self.assertFalse(self.client_created)
        self.assertFalse(self.state_file.exists())

    def test_start_session_lightweight_title_and_send_turn(self) -> None:
        payload, is_err = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "Implement feature A",
                "model": "mock-codex-model",
                "effort": "high",
                "sandbox": "workspace-write",
                "approval_policy": "never",
                "ephemeral": False,
                "title": "Feature A Session",
                "lightweight_mode": True,
            },
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["thread_id"], "th_123")
        self.assertEqual(payload["turn"]["status"], "completed")
        self.assertEqual(payload["turn"]["message"], "OK:Implement feature A")

        # Verify protocol payload shapes
        logged = json.loads(self.state_file.read_text(encoding="utf-8"))
        methods = {entry["in"]["method"]: entry["in"].get("params") for entry in logged if "method" in entry["in"]}
        self.assertNotIn("disabledPluginIds", methods["thread/start"])
        self.assertEqual(methods["thread/start"]["config"]["model_reasoning_effort"], "high")
        self.assertEqual(methods["thread/name/set"], {"threadId": "th_123", "name": "Feature A Session"})
        self.assertEqual(methods["turn/start"]["disabledPluginIds"], DEFAULT_HEAVY_PLUGINS)

        # Follow-up turn disabling lightweight mode
        turn2, is_err2 = self._call_tool(
            "codex_send_turn",
            {
                "thread_id": "th_123",
                "prompt": "Check UI",
                "effort": "low",
                "lightweight_mode": False,
            },
        )
        self.assertFalse(is_err2)
        self.assertEqual(turn2["message"], "OK:Check UI")
        logged2 = json.loads(self.state_file.read_text(encoding="utf-8"))
        last_turn_start = [e["in"]["params"] for e in logged2 if e["in"].get("method") == "turn/start"][-1]
        self.assertEqual(last_turn_start["disabledPluginIds"], [])
        self.assertEqual(last_turn_start["effort"], "low")

    def test_fast_mode_and_network_access(self) -> None:
        models_res, is_err_m = self._call_tool("codex_list_models", {"limit": 10})
        self.assertFalse(is_err_m)
        self.assertTrue(models_res["models"][0]["supports_fast_mode"])
        self.assertEqual(models_res["models"][0]["service_tiers"][0]["id"], "priority")

        # Start with fast_mode=False and network_access=True in read-only sandbox
        s1, is_err_s = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "Check service health",
                "sandbox": "read-only",
                "network_access": True,
                "fast_mode": False,
                "ephemeral": True,
            },
        )
        self.assertFalse(is_err_s)
        self.assertEqual(s1["service_tier"], "default")
        self.assertTrue(s1["network_access"])

        logged = json.loads(self.state_file.read_text(encoding="utf-8"))
        settings_updates = [e["in"]["params"] for e in logged if e["in"].get("method") == "thread/settings/update"]
        self.assertEqual(len(settings_updates), 1)
        self.assertIsNone(settings_updates[0]["serviceTier"])
        self.assertEqual(settings_updates[0]["sandboxPolicy"], {"type": "readOnly", "networkAccess": True})

        first_turn = [e["in"]["params"] for e in logged if e["in"].get("method") == "turn/start"][-1]
        self.assertEqual(first_turn["serviceTierForTurn"], "default")
        self.assertEqual(first_turn["sandboxPolicy"], {"type": "readOnly", "networkAccess": True})

        # Override Fast mode only for a single turn
        t2, is_err_t2 = self._call_tool(
            "codex_send_turn",
            {
                "thread_id": "th_123",
                "prompt": "Urgent turn",
                "fast_mode": True,
                "tier_scope": "turn",
            },
        )
        self.assertFalse(is_err_t2)
        self.assertEqual(t2["status"], "completed")
        logged2 = json.loads(self.state_file.read_text(encoding="utf-8"))
        t2_params = [e["in"]["params"] for e in logged2 if e["in"].get("method") == "turn/start"][-1]
        self.assertEqual(t2_params["serviceTierForTurn"], "priority")
        self.assertNotIn("serviceTier", t2_params)

        # Follow-up turn without overrides stays at standard speed ("default") and keeps network_access=True
        t3, is_err_t3 = self._call_tool(
            "codex_send_turn",
            {
                "thread_id": "th_123",
                "prompt": "Normal turn",
            },
        )
        self.assertFalse(is_err_t3)
        self.assertEqual(t3["status"], "completed")
        logged3 = json.loads(self.state_file.read_text(encoding="utf-8"))
        t3_params = [e["in"]["params"] for e in logged3 if e["in"].get("method") == "turn/start"][-1]
        self.assertEqual(t3_params["serviceTierForTurn"], "default")
        self.assertEqual(t3_params["sandboxPolicy"], {"type": "readOnly", "networkAccess": True})

    def test_approval_roundtrip(self) -> None:
        payload, is_err = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "NEEDS_APPROVAL",
                "approval_policy": "on-request",
                "ephemeral": True,
            },
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["turn"]["status"], "waiting_approval")
        approvals = payload["turn"]["pending_approvals"]
        self.assertEqual(len(approvals), 1)
        apr_id = approvals[0]["approval_id"]

        res_apr, is_err_apr = self._call_tool(
            "codex_respond_approval",
            {"approval_id": apr_id, "decision": "accept"},
        )
        self.assertFalse(is_err_apr)
        self.assertTrue(res_apr["resolved"])

        waited, is_err_w = self._call_tool(
            "codex_wait_turn", {"thread_id": "th_123", "wait_seconds": 5.0}
        )
        self.assertFalse(is_err_w)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["message"], "APPROVED:accept")

    def test_steer_interrupt_and_fork(self) -> None:
        started, _ = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "SLOW",
                "async_mode": True,
                "ephemeral": True,
            },
        )
        self.assertEqual(started["turn"]["status"], "running")

        steered, err_s = self._call_tool(
            "codex_steer_turn", {"thread_id": "th_123", "prompt": "Focus on tests"}
        )
        self.assertFalse(err_s)
        self.assertTrue(steered["steered"])

        interrupted, err_i = self._call_tool(
            "codex_interrupt_turn", {"thread_id": "th_123"}
        )
        self.assertFalse(err_i)
        self.assertTrue(interrupted["interrupted"])

        waited, _ = self._call_tool(
            "codex_wait_turn", {"thread_id": "th_123", "wait_seconds": 5.0}
        )
        self.assertEqual(waited["status"], "interrupted")

        forked, err_f = self._call_tool(
            "codex_fork_session",
            {"thread_id": "th_123", "effort": "medium", "ephemeral": True},
        )
        self.assertFalse(err_f)
        self.assertEqual(forked["thread_id"], "th_fork_456")

    def test_wait_any_returns_fastest_first(self) -> None:
        slow, err1 = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "SLOW",
                "async_mode": True,
                "ephemeral": True,
            },
        )
        self.assertFalse(err1)
        slow_id = slow["thread_id"]

        fast, err2 = self._call_tool(
            "codex_start_session",
            {
                "cwd": str(self.tmp_path),
                "prompt": "FAST",
                "async_mode": True,
                "ephemeral": True,
            },
        )
        self.assertFalse(err2)
        fast_id = fast["thread_id"]
        self.assertNotEqual(slow_id, fast_id)

        raced, err_r = self._call_tool(
            "codex_wait_any",
            {"thread_ids": [slow_id, fast_id], "wait_seconds": 5.0},
        )
        self.assertFalse(err_r)
        self.assertFalse(raced["timed_out"])
        self.assertEqual([item["thread_id"] for item in raced["ready"]], [fast_id])
        self.assertEqual(raced["ready"][0]["status"], "completed")
        self.assertEqual(raced["ready"][0]["message"], "OK:FAST")
        self.assertEqual([item["thread_id"] for item in raced["still_running"]], [slow_id])

        # Interrupt slow_id and verify wait_any returns interrupted
        self._call_tool("codex_interrupt_turn", {"thread_id": slow_id})
        raced2, err_r2 = self._call_tool(
            "codex_wait_any",
            {"thread_ids": [slow_id], "wait_seconds": 5.0},
        )
        self.assertFalse(err_r2)
        self.assertFalse(raced2["timed_out"])
        self.assertEqual(raced2["ready"][0]["status"], "interrupted")
        self.assertEqual(raced2["still_running"], [])

    def test_stdio_server_both_framings(self) -> None:
        # Spawn real codex_mcp_server.py process and test JSONL framing
        proc = subprocess.Popen(
            [sys.executable, "-u", str(PLUGIN_ROOT / "server" / "codex_mcp_server.py"), "--data-dir", str(self.data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(PLUGIN_ROOT)},
        )
        try:
            assert proc.stdin and proc.stdout
            req1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            proc.stdin.write(req1.encode("utf-8"))
            proc.stdin.flush()
            resp1 = json.loads(proc.stdout.readline().decode("utf-8"))
            self.assertEqual(resp1["id"], 1)

            body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
            frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            proc.stdin.write(frame)
            proc.stdin.flush()
            hdr = proc.stdout.readline().decode("ascii")
            self.assertTrue(hdr.lower().startswith("content-length:"))
            length = int(hdr.split(":", 1)[1].strip())
            _blank = proc.stdout.readline()
            resp2 = json.loads(proc.stdout.read(length).decode("utf-8"))
            self.assertEqual(resp2["id"], 2)
            self.assertEqual(resp2["result"], {})
        finally:
            proc.terminate()
            proc.wait(timeout=3)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


if __name__ == "__main__":
    unittest.main()
