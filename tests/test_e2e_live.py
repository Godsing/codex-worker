"""Live end-to-end test through bin/run-server.sh against real `codex app-server`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = PLUGIN_ROOT / "bin" / "run-server.sh"
TARGET_CWD = str(PLUGIN_ROOT.parent)


class McpStdioHarness:
    def __init__(self, data_dir: str) -> None:
        self.proc = subprocess.Popen(
            ["bash", str(LAUNCHER), "--data-dir", data_dir],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._id = 0

    def call(self, method: str, params: dict) -> dict:
        self._id += 1
        req_id = self._id
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        )
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={err}")
        resp = json.loads(line)
        if "error" in resp and resp["error"] is not None:
            raise RuntimeError(f"MCP error on {method}: {resp['error']}")
        return resp["result"]

    def call_tool(self, name: str, arguments: dict) -> dict:
        res = self.call("tools/call", {"name": name, "arguments": arguments})
        payload = json.loads(res["content"][0]["text"])
        if res.get("isError"):
            raise RuntimeError(f"Tool '{name}' returned error: {payload}")
        return payload

    def close(self) -> str:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        self.proc.terminate()
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        return self.proc.stderr.read() if self.proc.stderr else ""


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="codex_worker_e2e_") as tmp_dir:
        client = McpStdioHarness(tmp_dir)
        try:
            t0 = time.perf_counter()
            init = client.call("initialize", {"protocolVersion": "2024-11-05"})
            assert init["serverInfo"]["name"] == "codex-worker"
            tools = client.call("tools/list", {})["tools"]
            assert len(tools) == 13, f"Expected 13 tools, got {len(tools)}"
            assert any(t["name"] == "codex_wait_any" for t in tools), "Missing codex_wait_any"
            print(f"[1] initialize + tools/list ({len(tools)} tools): {(time.perf_counter()-t0)*1000:.1f} ms")

            t1 = time.perf_counter()
            models = client.call_tool("codex_list_models", {"limit": 50})
            assert models["count"] > 0, "Expected at least 1 model"
            env_model = os.environ.get("CODEX_E2E_MODEL", "").strip()
            visible_models = [m for m in models["models"] if not m.get("hidden")] or models["models"]
            if env_model:
                chosen = next((m for m in models["models"] if m["id"] == env_model), {"id": env_model, "supports_fast_mode": False})
            else:
                chosen = next((m for m in visible_models if m.get("supports_fast_mode")), visible_models[0])
            model_id = chosen["id"]
            supports_fast = bool(chosen.get("supports_fast_mode"))
            print(f"[2] codex_list_models: {models['count']} models in {(time.perf_counter()-t1)*1000:.1f} ms | selected={model_id} supports_fast_mode={supports_fast}")

            t2 = time.perf_counter()
            projects = client.call_tool("codex_list_projects", {"limit": 20})
            print(f"[3] codex_list_projects: {projects['count']} projects in {(time.perf_counter()-t2)*1000:.1f} ms")

            t3 = time.perf_counter()
            start_args = {
                "cwd": TARGET_CWD,
                "prompt": "Reply with exactly one word: PONG",
                "model": model_id,
                "effort": "low",
                "sandbox": "read-only",
                "network_access": True,
                "approval_policy": "never",
                "ephemeral": True,
                "lightweight_mode": True,
                "wait_seconds": 60,
            }
            if supports_fast:
                start_args["fast_mode"] = False
            s1 = client.call_tool("codex_start_session", start_args)
            dt3 = (time.perf_counter() - t3) * 1000
            turn1 = s1["turn"]
            assert turn1["status"] == "completed", f"Unexpected status: {turn1}"
            assert "PONG" in turn1["message"], f"Unexpected reply: {turn1['message']!r}"
            tok1 = (turn1.get("token_usage") or {}).get("total", {}).get("inputTokens")
            print(
                f"[4] codex_start_session (model={model_id}, fast_mode={start_args.get('fast_mode')}, network_access=True, effort=low): {dt3:.1f} ms | "
                f"thread_id={s1['thread_id']} | service_tier={s1.get('service_tier')} | reply={turn1['message']!r} | inputTokens={tok1}"
            )

            t4 = time.perf_counter()
            turn2_args = {
                "thread_id": s1["thread_id"],
                "prompt": "Reply with exactly one word: PONG2",
                "effort": "medium",
                "wait_seconds": 60,
            }
            if supports_fast:
                turn2_args["fast_mode"] = True
                turn2_args["tier_scope"] = "turn"
            turn2 = client.call_tool("codex_send_turn", turn2_args)
            dt4 = (time.perf_counter() - t4) * 1000
            assert turn2["status"] == "completed", f"Unexpected turn2 status: {turn2}"
            assert "PONG2" in turn2["message"], f"Unexpected reply2: {turn2['message']!r}"
            tok2 = (turn2.get("token_usage") or {}).get("last", {}).get("inputTokens")
            print(
                f"[5] codex_send_turn (fast_mode={turn2_args.get('fast_mode')}, tier_scope={turn2_args.get('tier_scope')}, effort=medium): {dt4:.1f} ms | "
                f"reply={turn2['message']!r} | lastInputTokens={tok2}"
            )
            print("ALL LIVE E2E CHECKS PASSED.")
            return 0
        finally:
            stderr_out = client.close()
            if stderr_out.strip():
                print("[stderr]", stderr_out.strip()[:800])


if __name__ == "__main__":
    raise SystemExit(main())
