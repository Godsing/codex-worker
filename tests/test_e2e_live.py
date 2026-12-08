"""Live end-to-end test through bin/run-server.sh against real `codex app-server`."""

from __future__ import annotations

import json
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
            astra = next((m for m in models["models"] if m["id"] == "gpt-6.2-astra"), None)
            assert astra is not None and astra.get("supports_fast_mode") is True, f"Expected gpt-6.2-astra supports_fast_mode=True, got {astra}"
            print(f"[2] codex_list_models: {models['count']} models in {(time.perf_counter()-t1)*1000:.1f} ms | gpt-6.2-astra supports_fast_mode={astra['supports_fast_mode']}")

            t2 = time.perf_counter()
            projects = client.call_tool("codex_list_projects", {"limit": 20})
            print(f"[3] codex_list_projects: {projects['count']} projects in {(time.perf_counter()-t2)*1000:.1f} ms")

            t3 = time.perf_counter()
            s1 = client.call_tool(
                "codex_start_session",
                {
                    "cwd": TARGET_CWD,
                    "prompt": "Reply with exactly one word: PONG",
                    "model": "gpt-6.2-astra",
                    "effort": "low",
                    "sandbox": "read-only",
                    "network_access": True,
                    "fast_mode": False,
                    "approval_policy": "never",
                    "ephemeral": True,
                    "lightweight_mode": True,
                    "wait_seconds": 60,
                },
            )
            dt3 = (time.perf_counter() - t3) * 1000
            turn1 = s1["turn"]
            assert turn1["status"] == "completed", f"Unexpected status: {turn1}"
            assert "PONG" in turn1["message"], f"Unexpected reply: {turn1['message']!r}"
            tok1 = (turn1.get("token_usage") or {}).get("total", {}).get("inputTokens")
            print(
                f"[4] codex_start_session (fast_mode=False, network_access=True, effort=low): {dt3:.1f} ms | "
                f"thread_id={s1['thread_id']} | service_tier={s1.get('service_tier')} | reply={turn1['message']!r} | inputTokens={tok1}"
            )

            t4 = time.perf_counter()
            turn2 = client.call_tool(
                "codex_send_turn",
                {
                    "thread_id": s1["thread_id"],
                    "prompt": "Reply with exactly one word: PONG2",
                    "effort": "medium",
                    "fast_mode": True,
                    "tier_scope": "turn",
                    "wait_seconds": 60,
                },
            )
            dt4 = (time.perf_counter() - t4) * 1000
            assert turn2["status"] == "completed", f"Unexpected turn2 status: {turn2}"
            assert "PONG2" in turn2["message"], f"Unexpected reply2: {turn2['message']!r}"
            tok2 = (turn2.get("token_usage") or {}).get("last", {}).get("inputTokens")
            print(
                f"[5] codex_send_turn (fast_mode=True, tier_scope=turn, effort=medium): {dt4:.1f} ms | "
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
