"""Stateful JSON-RPC 2.0 client for `codex app-server --stdio`."""

from __future__ import annotations

import atexit
import json
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from server.codex_discovery import find_codex_binary


DEFAULT_HEAVY_PLUGINS: List[str] = [
    "computer-use@openai-bundled",
    "unified-computer-use@openai-bundled",
    "browser@openai-bundled",
    "browser-use@openai-bundled",
    "chrome@openai-bundled",
    "visualize@openai-bundled",
    "pdf@openai-primary-runtime",
    "template-creator@openai-primary-runtime",
    "codex-app-tools@openai-bundled",
]


def _sandbox_mode_to_policy(
    sandbox: Optional[str],
    writable_roots: Optional[List[str]] = None,
    network_access: bool = False,
) -> Optional[Dict[str, Any]]:
    if not sandbox and not writable_roots and not network_access:
        return None
    mode = sandbox or "workspace-write"
    if mode == "read-only":
        return {"type": "readOnly", "networkAccess": bool(network_access)}
    if mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    policy: Dict[str, Any] = {
        "type": "workspaceWrite",
        "networkAccess": bool(network_access),
    }
    if writable_roots:
        policy["writableRoots"] = writable_roots
    return policy


def _resolve_service_tier(
    fast_mode: Optional[bool], service_tier: Optional[str]
) -> Optional[str]:
    if service_tier is not None and str(service_tier).strip():
        return str(service_tier).strip()
    if fast_mode is True:
        return "priority"
    if fast_mode is False:
        return "default"
    return None


@dataclass
class PendingApproval:
    approval_id: str
    rpc_id: Any
    method: str
    params: Dict[str, Any]
    thread_id: Optional[str]
    turn_id: Optional[str]
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "method": self.method,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "params": self.params,
        }


@dataclass
class TurnState:
    thread_id: str
    turn_id: str
    status: str = "running"
    started_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    delta_chunks: List[str] = field(default_factory=list)
    final_items_text: List[str] = field(default_factory=list)
    reasoning_summary_chunks: List[str] = field(default_factory=list)
    commands_run: List[Dict[str, Any]] = field(default_factory=list)
    files_changed: List[Dict[str, Any]] = field(default_factory=list)
    latest_diff: Optional[str] = None
    token_usage: Optional[Dict[str, Any]] = None
    warnings: List[str] = field(default_factory=list)
    error: Optional[Any] = None
    pending_approvals: Dict[str, PendingApproval] = field(default_factory=dict)

    def message_text(self) -> str:
        joined = "".join(self.delta_chunks)
        if joined:
            return joined
        return "\n".join(t for t in self.final_items_text if t)

    def to_summary(self, include_diff: bool = False) -> Dict[str, Any]:
        elapsed_ms = round(
            ((self.completed_at or time.time()) - self.started_at) * 1000.0, 1
        )
        out: Dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "status": (
                "waiting_approval"
                if self.status == "running" and self.pending_approvals
                else self.status
            ),
            "elapsed_ms": elapsed_ms,
            "message": self.message_text(),
            "commands_run": self.commands_run,
            "files_changed": self.files_changed,
            "token_usage": self.token_usage,
            "warnings": self.warnings,
            "error": self.error,
            "pending_approvals": [
                p.to_dict() for p in self.pending_approvals.values()
            ],
        }
        if self.reasoning_summary_chunks:
            out["reasoning_summary"] = "".join(self.reasoning_summary_chunks)
        if include_diff and self.latest_diff is not None:
            out["diff"] = self.latest_diff
        return out


@dataclass
class ThreadState:
    thread_id: str
    cwd: str
    model: Optional[str] = None
    effort: Optional[str] = None
    sandbox: Optional[str] = None
    approval_policy: Optional[str] = None
    ephemeral: bool = False
    project_id: Optional[str] = None
    title: Optional[str] = None
    lightweight_mode: bool = True
    network_access: bool = False
    service_tier: Optional[str] = None
    writable_roots: List[str] = field(default_factory=list)
    worktree_info: Optional[Dict[str, Any]] = None
    active_turn_id: Optional[str] = None
    turn_order: List[str] = field(default_factory=list)


class AppServerError(RuntimeError):
    """Error returned by codex app-server."""


class AppServerClient:
    """Thread-safe lazy client managing one persistent `codex app-server --stdio` process."""

    def __init__(
        self,
        command_factory: Optional[Callable[[], List[str]]] = None,
        client_name: str = "agy-codex-worker",
        client_version: str = "0.1.0",
    ) -> None:
        self._command_factory = command_factory or (
            lambda: [find_codex_binary(), "app-server", "--stdio"]
        )
        self._client_name = client_name
        self._client_version = client_version

        self._lifecycle_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_cond = threading.Condition()

        self._proc: Optional[subprocess.Popen] = None
        self._next_id = 1
        self._pending_rpc: Dict[int, "queue.Queue[Dict[str, Any]]"] = {}
        self._threads: Dict[str, ThreadState] = {}
        self._turns: Dict[str, TurnState] = {}
        self._pending_approvals: Dict[str, PendingApproval] = {}
        self._stderr_tail: List[str] = []
        self._closed = False

        atexit.register(self.close)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure_started(self, timeout: float = 15.0) -> None:
        """Lazily spawn and initialize `codex app-server --stdio` on first need."""
        with self._lifecycle_lock:
            if self._closed:
                raise AppServerError("AppServerClient has been closed.")
            if self.is_running():
                return

            cmd = self._command_factory()
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._stderr_tail = []

            threading.Thread(
                target=self._stdout_reader, args=(self._proc,), daemon=True
            ).start()
            threading.Thread(
                target=self._stderr_reader, args=(self._proc,), daemon=True
            ).start()

            self._rpc_call_unlocked(
                "initialize",
                {
                    "clientInfo": {
                        "name": self._client_name,
                        "version": self._client_version,
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=timeout,
            )
            self._send_raw({"jsonrpc": "2.0", "method": "initialized"})

    def close(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            proc = self._proc
            self._proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except OSError:
                    pass
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        with self._state_cond:
            self._state_cond.notify_all()

    def _send_raw(self, payload: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise AppServerError("codex app-server process is not running.")
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def _rpc_call_unlocked(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0
    ) -> Dict[str, Any]:
        with self._state_cond:
            req_id = self._next_id
            self._next_id += 1
            resp_q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=1)
            self._pending_rpc[req_id] = resp_q

        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params

        try:
            self._send_raw(msg)
            resp = resp_q.get(timeout=timeout)
        except queue.Empty as exc:
            with self._state_cond:
                self._pending_rpc.pop(req_id, None)
            tail = " | ".join(self._stderr_tail[-5:])
            raise AppServerError(
                f"RPC '{method}' timed out after {timeout}s. stderr={tail}"
            ) from exc

        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            raise AppServerError(
                f"RPC '{method}' failed: {err.get('message', err)}"
            )
        return resp.get("result") or {}

    def rpc_call(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0
    ) -> Dict[str, Any]:
        self.ensure_started()
        return self._rpc_call_unlocked(method, params, timeout=timeout)

    def _stdout_reader(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._dispatch_incoming(msg)
        finally:
            # Fail any waiting RPC calls and wake turn waiters if process died.
            with self._state_cond:
                for req_id, resp_q in list(self._pending_rpc.items()):
                    try:
                        resp_q.put_nowait(
                            {
                                "id": req_id,
                                "error": {
                                    "code": -32000,
                                    "message": "codex app-server stream closed",
                                },
                            }
                        )
                    except queue.Full:
                        pass
                self._pending_rpc.clear()
                for turn in self._turns.values():
                    if turn.status == "running":
                        turn.status = "failed"
                        turn.error = "codex app-server exited unexpectedly"
                        turn.completed_at = time.time()
                self._state_cond.notify_all()

    def _stderr_reader(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            line = raw_line.rstrip()
            if line:
                self._stderr_tail.append(line)
                if len(self._stderr_tail) > 40:
                    self._stderr_tail = self._stderr_tail[-40:]

    def _dispatch_incoming(self, msg: Dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        method = msg.get("method")

        if has_id and not method:
            req_id = msg["id"]
            with self._state_cond:
                resp_q = self._pending_rpc.pop(req_id, None)
            if resp_q is not None:
                resp_q.put(msg)
            return

        if has_id and method:
            self._handle_server_request(msg["id"], method, msg.get("params") or {})
            return

        if method:
            self._handle_notification(method, msg.get("params") or {})

    def _handle_server_request(
        self, rpc_id: Any, method: str, params: Dict[str, Any]
    ) -> None:
        thread_id = params.get("threadId") or params.get("conversationId")
        turn_id = params.get("turnId")
        approval_id = f"apr_{uuid.uuid4().hex[:10]}"
        pending = PendingApproval(
            approval_id=approval_id,
            rpc_id=rpc_id,
            method=method,
            params=params,
            thread_id=thread_id,
            turn_id=turn_id,
        )
        with self._state_cond:
            self._pending_approvals[approval_id] = pending
            if turn_id and turn_id in self._turns:
                self._turns[turn_id].pending_approvals[approval_id] = pending
            elif thread_id and thread_id in self._threads:
                active = self._threads[thread_id].active_turn_id
                if active and active in self._turns:
                    self._turns[active].pending_approvals[approval_id] = pending
            self._state_cond.notify_all()

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        with self._state_cond:
            thread_id = params.get("threadId")
            turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
            if not turn_id and thread_id and thread_id in self._threads:
                turn_id = self._threads[thread_id].active_turn_id

            turn: Optional[TurnState] = self._turns.get(turn_id) if turn_id else None
            if method == "turn/started" and thread_id and turn_id:
                if turn is None:
                    turn = TurnState(thread_id=thread_id, turn_id=turn_id)
                    self._turns[turn_id] = turn
                th = self._threads.get(thread_id)
                if th is not None:
                    th.active_turn_id = turn_id
                    if turn_id not in th.turn_order:
                        th.turn_order.append(turn_id)

            if turn is None:
                self._state_cond.notify_all()
                return

            if method == "item/agentMessage/delta":
                delta = params.get("delta")
                if isinstance(delta, str):
                    turn.delta_chunks.append(delta)
            elif method == "item/reasoning/summaryTextDelta":
                delta = params.get("delta")
                if isinstance(delta, str):
                    turn.reasoning_summary_chunks.append(delta)
            elif method == "turn/diff/updated":
                diff = params.get("diff")
                if isinstance(diff, str):
                    turn.latest_diff = diff
            elif method == "thread/tokenUsage/updated":
                turn.token_usage = params.get("tokenUsage") or params
            elif method == "warning":
                wmsg = params.get("message")
                if wmsg:
                    turn.warnings.append(str(wmsg))
            elif method == "error":
                turn.error = params.get("error") or params.get("message") or params
            elif method == "item/completed":
                item = params.get("item") or {}
                itype = item.get("type")
                if itype == "agentMessage":
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        turn.final_items_text.append(text)
                elif itype == "commandExecution":
                    turn.commands_run.append(
                        {
                            "command": item.get("command"),
                            "exit_code": item.get("exitCode"),
                            "status": item.get("status"),
                        }
                    )
                elif itype == "fileChange":
                    changes = item.get("changes") or []
                    for ch in changes:
                        if isinstance(ch, dict):
                            turn.files_changed.append(
                                {
                                    "path": ch.get("path"),
                                    "kind": ch.get("kind"),
                                }
                            )
            elif method == "turn/completed":
                t_obj = params.get("turn") or {}
                turn.status = t_obj.get("status") or "completed"
                if t_obj.get("error") is not None:
                    turn.error = t_obj.get("error")
                turn.completed_at = time.time()
                th = self._threads.get(turn.thread_id)
                if th is not None and th.active_turn_id == turn.turn_id:
                    th.active_turn_id = None

            self._state_cond.notify_all()

    # ------------------------------------------------------------------
    # High-level API exposed to MCP Server
    # ------------------------------------------------------------------

    def list_models(self, limit: int = 100) -> Dict[str, Any]:
        res = self.rpc_call("model/list", {"limit": limit})
        models = res.get("data") or res.get("models") or []
        simplified = []
        for m in models:
            if not isinstance(m, dict):
                continue
            efforts = m.get("supportedReasoningEfforts") or m.get("supported_reasoning_levels") or []
            effort_names = [
                e.get("reasoningEffort") or e.get("effort")
                for e in efforts
                if isinstance(e, dict)
            ]
            raw_tiers = m.get("serviceTiers") or m.get("service_tiers") or []
            service_tiers = [
                {
                    "id": t.get("id"),
                    "name": t.get("name"),
                    "description": t.get("description"),
                }
                for t in raw_tiers
                if isinstance(t, dict) and t.get("id")
            ]
            simplified.append(
                {
                    "id": m.get("id") or m.get("model") or m.get("slug"),
                    "display_name": m.get("displayName") or m.get("display_name"),
                    "default_effort": m.get("defaultReasoningEffort") or m.get("default_reasoning_level"),
                    "supported_efforts": [e for e in effort_names if e],
                    "service_tiers": service_tiers,
                    "default_service_tier": m.get("defaultServiceTier"),
                    "supports_fast_mode": any(
                        t.get("id") == "priority" for t in service_tiers
                    ),
                    "hidden": m.get("hidden", False),
                }
            )
        return {"models": simplified, "count": len(simplified)}

    def list_projects(self, limit: int = 50) -> Dict[str, Any]:
        res = self.rpc_call("project/list", {"limit": limit})
        projects = res.get("data") or res.get("projects") or []
        simplified = []
        for p in projects:
            if not isinstance(p, dict):
                continue
            simplified.append(
                {
                    "id": p.get("id"),
                    "name": p.get("name"),
                    "roots": p.get("roots") or [],
                }
            )
        return {"projects": simplified, "count": len(simplified)}

    def _match_project_id(self, cwd: str) -> Optional[str]:
        try:
            projects = self.list_projects(limit=100).get("projects", [])
        except Exception:
            return None
        cwd_path = Path(cwd).expanduser().resolve()
        best_id: Optional[str] = None
        best_len = -1
        for proj in projects:
            for root in proj.get("roots") or []:
                try:
                    root_path = Path(root).expanduser().resolve()
                except OSError:
                    continue
                if cwd_path == root_path or root_path in cwd_path.parents:
                    plen = len(str(root_path))
                    if plen > best_len:
                        best_len = plen
                        best_id = proj.get("id")
        return best_id

    def start_session(
        self,
        cwd: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: str = "workspace-write",
        approval_policy: str = "never",
        ephemeral: bool = False,
        project_id: Optional[str] = None,
        title: Optional[str] = None,
        extra_writable_roots: Optional[List[str]] = None,
        lightweight_mode: bool = True,
        network_access: bool = False,
        fast_mode: Optional[bool] = None,
        service_tier: Optional[str] = None,
        worktree_info: Optional[Dict[str, Any]] = None,
    ) -> ThreadState:
        resolved_cwd = str(Path(cwd).expanduser().resolve())
        resolved_project_id = project_id
        if not ephemeral and not resolved_project_id:
            match_target = (
                worktree_info["repo_root"]
                if worktree_info and worktree_info.get("repo_root")
                else resolved_cwd
            )
            resolved_project_id = self._match_project_id(match_target)

        resolved_tier = _resolve_service_tier(fast_mode, service_tier)

        params: Dict[str, Any] = {
            "cwd": resolved_cwd,
            "sandbox": sandbox,
            "approvalPolicy": approval_policy,
            "ephemeral": ephemeral,
        }
        if model:
            params["model"] = model
        if resolved_project_id:
            params["projectId"] = resolved_project_id
        if extra_writable_roots:
            roots = [str(Path(r).expanduser().resolve()) for r in extra_writable_roots]
            if resolved_cwd not in roots:
                roots.insert(0, resolved_cwd)
            params["runtimeWorkspaceRoots"] = roots
        if effort:
            params["config"] = {"model_reasoning_effort": effort}
        if resolved_tier and resolved_tier != "default":
            params["serviceTier"] = resolved_tier

        res = self.rpc_call("thread/start", params)
        thread_obj = res.get("thread") or {}
        thread_id = thread_obj.get("id") or res.get("threadId")
        if not thread_id:
            raise AppServerError("thread/start response missing thread id.")

        settings_patch: Dict[str, Any] = {"threadId": thread_id}
        needs_settings_patch = False
        if resolved_tier == "default":
            settings_patch["serviceTier"] = None
            needs_settings_patch = True
        if network_access and sandbox != "danger-full-access":
            policy = _sandbox_mode_to_policy(
                sandbox, extra_writable_roots, network_access=True
            )
            if policy:
                settings_patch["sandboxPolicy"] = policy
                needs_settings_patch = True
        if needs_settings_patch:
            self.rpc_call("thread/settings/update", settings_patch)

        effective_tier = (
            "default"
            if resolved_tier == "default"
            else (resolved_tier or res.get("serviceTier"))
        )
        state = ThreadState(
            thread_id=thread_id,
            cwd=resolved_cwd,
            model=res.get("model") or model,
            effort=res.get("reasoningEffort") or effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
            ephemeral=ephemeral,
            project_id=resolved_project_id,
            title=title,
            lightweight_mode=lightweight_mode,
            network_access=bool(network_access),
            service_tier=effective_tier,
            writable_roots=extra_writable_roots or [],
            worktree_info=worktree_info,
        )
        with self._state_cond:
            self._threads[thread_id] = state

        if title and not ephemeral:
            try:
                self.rpc_call("thread/name/set", {"threadId": thread_id, "name": title})
            except AppServerError:
                pass

        return state

    def _ensure_thread_loaded(self, thread_id: str) -> ThreadState:
        with self._state_cond:
            existing = self._threads.get(thread_id)
        if existing is not None:
            return existing

        res = self.rpc_call("thread/resume", {"threadId": thread_id, "excludeTurns": True})
        thread_obj = res.get("thread") or {}
        cwd = res.get("cwd") or thread_obj.get("cwd") or "."
        state = ThreadState(
            thread_id=thread_id,
            cwd=cwd,
            model=res.get("model"),
            effort=res.get("reasoningEffort"),
            approval_policy=res.get("approvalPolicy"),
            service_tier=res.get("serviceTier"),
            ephemeral=False,
        )
        with self._state_cond:
            self._threads[thread_id] = state
        return state

    def start_turn(
        self,
        thread_id: str,
        prompt: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: Optional[str] = None,
        extra_writable_roots: Optional[List[str]] = None,
        lightweight_mode: Optional[bool] = None,
        network_access: Optional[bool] = None,
        fast_mode: Optional[bool] = None,
        service_tier: Optional[str] = None,
        tier_scope: str = "thread",
        output_schema: Optional[Dict[str, Any]] = None,
    ) -> TurnState:
        th = self._ensure_thread_loaded(thread_id)
        use_lightweight = th.lightweight_mode if lightweight_mode is None else lightweight_mode
        effective_network = (
            th.network_access if network_access is None else bool(network_access)
        )

        params: Dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if model:
            params["model"] = model
            th.model = model
        if effort:
            params["effort"] = effort
            th.effort = effort
        if approval_policy:
            params["approvalPolicy"] = approval_policy
            th.approval_policy = approval_policy

        effective_roots = (
            extra_writable_roots if extra_writable_roots is not None else th.writable_roots
        )
        if (
            sandbox is not None
            or extra_writable_roots is not None
            or network_access is not None
            or th.network_access
        ):
            policy = _sandbox_mode_to_policy(
                sandbox or th.sandbox,
                effective_roots,
                network_access=effective_network,
            )
            if policy:
                params["sandboxPolicy"] = policy
            if sandbox is not None:
                th.sandbox = sandbox
            if extra_writable_roots is not None:
                th.writable_roots = extra_writable_roots
            if network_access is not None:
                th.network_access = bool(network_access)

        resolved_tier = _resolve_service_tier(fast_mode, service_tier)
        if resolved_tier is not None:
            if tier_scope == "turn":
                params["serviceTierForTurn"] = resolved_tier
            else:
                if resolved_tier == "default":
                    params["serviceTier"] = None
                    params["serviceTierForTurn"] = "default"
                    th.service_tier = "default"
                else:
                    params["serviceTier"] = resolved_tier
                    th.service_tier = resolved_tier
        elif th.service_tier == "default":
            params["serviceTierForTurn"] = "default"

        if output_schema is not None:
            params["outputSchema"] = output_schema

        if use_lightweight:
            params["disabledPluginIds"] = list(DEFAULT_HEAVY_PLUGINS)
        elif lightweight_mode is False:
            params["disabledPluginIds"] = []

        res = self.rpc_call("turn/start", params)
        turn_obj = res.get("turn") or {}
        turn_id = turn_obj.get("id")
        if not turn_id:
            raise AppServerError("turn/start response missing turn id.")

        with self._state_cond:
            turn = self._turns.get(turn_id)
            if turn is None:
                turn = TurnState(thread_id=thread_id, turn_id=turn_id)
                self._turns[turn_id] = turn
            th.active_turn_id = turn_id
            if turn_id not in th.turn_order:
                th.turn_order.append(turn_id)
        return turn

    def wait_turn(
        self,
        thread_id: str,
        turn_id: Optional[str] = None,
        wait_seconds: float = 240.0,
        include_diff: bool = False,
    ) -> Dict[str, Any]:
        with self._state_cond:
            target_turn_id = turn_id
            if not target_turn_id and thread_id in self._threads:
                th = self._threads[thread_id]
                target_turn_id = th.active_turn_id or (
                    th.turn_order[-1] if th.turn_order else None
                )
            if not target_turn_id or target_turn_id not in self._turns:
                raise AppServerError(
                    f"No tracked turn found for thread '{thread_id}' (turn_id={turn_id})."
                )
            turn = self._turns[target_turn_id]

            deadline = time.time() + max(0.0, wait_seconds)
            while (
                turn.status == "running"
                and not turn.pending_approvals
                and time.time() < deadline
            ):
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._state_cond.wait(timeout=min(remaining, 0.5))

            return turn.to_summary(include_diff=include_diff)

    def wait_any(
        self,
        thread_ids: List[str],
        wait_seconds: float = 240.0,
        include_diff: bool = False,
    ) -> Dict[str, Any]:
        if not thread_ids:
            raise ValueError("thread_ids must contain at least one thread id.")
        unique_ids = list(dict.fromkeys(thread_ids))

        def _is_ready(turn: TurnState) -> bool:
            return turn.status != "running" or bool(turn.pending_approvals)

        with self._state_cond:
            tracked: List[TurnState] = []
            missing: List[str] = []
            for tid in unique_ids:
                th = self._threads.get(tid)
                target_turn_id = None
                if th is not None:
                    target_turn_id = th.active_turn_id or (
                        th.turn_order[-1] if th.turn_order else None
                    )
                if not target_turn_id or target_turn_id not in self._turns:
                    missing.append(tid)
                else:
                    tracked.append(self._turns[target_turn_id])
            if missing:
                raise AppServerError(
                    f"No tracked turn found for thread_id(s): {', '.join(missing)}"
                )

            deadline = time.time() + max(0.0, wait_seconds)
            while not any(_is_ready(t) for t in tracked) and time.time() < deadline:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._state_cond.wait(timeout=min(remaining, 0.5))

            now = time.time()
            ready = [
                t.to_summary(include_diff=include_diff)
                for t in tracked
                if _is_ready(t)
            ]
            still_running = [
                {
                    "thread_id": t.thread_id,
                    "turn_id": t.turn_id,
                    "elapsed_ms": round((now - t.started_at) * 1000.0, 1),
                }
                for t in tracked
                if not _is_ready(t)
            ]
            return {
                "ready": ready,
                "still_running": still_running,
                "timed_out": len(ready) == 0,
            }

    def steer_turn(
        self, thread_id: str, prompt: str, expected_turn_id: Optional[str] = None
    ) -> Dict[str, Any]:
        with self._state_cond:
            th = self._threads.get(thread_id)
            turn_id = expected_turn_id or (th.active_turn_id if th else None)
        if not turn_id:
            raise AppServerError(f"No active turn found on thread '{thread_id}' to steer.")
        res = self.rpc_call(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": prompt}],
            },
        )
        return {"thread_id": thread_id, "turn_id": res.get("turnId") or turn_id, "steered": True}

    def interrupt_turn(
        self, thread_id: str, turn_id: Optional[str] = None
    ) -> Dict[str, Any]:
        with self._state_cond:
            th = self._threads.get(thread_id)
            target_turn_id = turn_id or (th.active_turn_id if th else None)
        if not target_turn_id:
            raise AppServerError(
                f"No active turn found on thread '{thread_id}' to interrupt."
            )
        self.rpc_call(
            "turn/interrupt", {"threadId": thread_id, "turnId": target_turn_id}
        )
        return {"thread_id": thread_id, "turn_id": target_turn_id, "interrupted": True}

    def respond_approval(
        self,
        approval_id: str,
        decision: str,
        answers: Optional[Dict[str, List[str]]] = None,
    ) -> Dict[str, Any]:
        with self._state_cond:
            pending = self._pending_approvals.pop(approval_id, None)
            if pending and pending.turn_id and pending.turn_id in self._turns:
                self._turns[pending.turn_id].pending_approvals.pop(approval_id, None)
        if pending is None:
            raise AppServerError(f"Unknown or already resolved approval_id '{approval_id}'.")

        method = pending.method
        if method == "item/tool/requestUserInput":
            formatted = {
                qid: {"answers": vals} for qid, vals in (answers or {}).items()
            }
            result: Dict[str, Any] = {"answers": formatted}
        elif method in ("execCommandApproval", "applyPatchApproval"):
            legacy_map = {
                "accept": "approved",
                "acceptForSession": "approved_for_session",
                "decline": "denied",
                "cancel": "abort",
            }
            result = {"decision": legacy_map.get(decision, decision)}
        else:
            result = {"decision": decision}

        self._send_raw({"jsonrpc": "2.0", "id": pending.rpc_id, "result": result})
        with self._state_cond:
            self._state_cond.notify_all()
        return {
            "approval_id": approval_id,
            "method": method,
            "resolved": True,
            "result": result,
        }

    def fork_session(
        self,
        thread_id: str,
        before_turn_id: Optional[str] = None,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        sandbox: Optional[str] = None,
        approval_policy: Optional[str] = None,
        ephemeral: bool = False,
        title: Optional[str] = None,
        network_access: Optional[bool] = None,
        fast_mode: Optional[bool] = None,
        service_tier: Optional[str] = None,
    ) -> ThreadState:
        resolved_tier = _resolve_service_tier(fast_mode, service_tier)
        params: Dict[str, Any] = {"threadId": thread_id, "ephemeral": ephemeral}
        if before_turn_id:
            params["beforeTurnId"] = before_turn_id
        if cwd:
            params["cwd"] = str(Path(cwd).expanduser().resolve())
        if model:
            params["model"] = model
        if sandbox:
            params["sandbox"] = sandbox
        if approval_policy:
            params["approvalPolicy"] = approval_policy
        if effort:
            params["config"] = {"model_reasoning_effort": effort}
        if resolved_tier and resolved_tier != "default":
            params["serviceTier"] = resolved_tier

        res = self.rpc_call("thread/fork", params)
        thread_obj = res.get("thread") or {}
        new_id = thread_obj.get("id") or res.get("threadId")
        if not new_id:
            raise AppServerError("thread/fork response missing new thread id.")

        settings_patch: Dict[str, Any] = {"threadId": new_id}
        needs_settings_patch = False
        if resolved_tier == "default":
            settings_patch["serviceTier"] = None
            needs_settings_patch = True
        if network_access is not None and (sandbox or "workspace-write") != "danger-full-access":
            policy = _sandbox_mode_to_policy(
                sandbox or "workspace-write", network_access=bool(network_access)
            )
            if policy:
                settings_patch["sandboxPolicy"] = policy
                needs_settings_patch = True
        if needs_settings_patch:
            self.rpc_call("thread/settings/update", settings_patch)

        effective_tier = (
            "default"
            if resolved_tier == "default"
            else (resolved_tier or res.get("serviceTier"))
        )
        state = ThreadState(
            thread_id=new_id,
            cwd=res.get("cwd") or cwd or ".",
            model=res.get("model") or model,
            effort=res.get("reasoningEffort") or effort,
            sandbox=sandbox,
            approval_policy=approval_policy,
            ephemeral=ephemeral,
            title=title,
            network_access=bool(network_access) if network_access is not None else False,
            service_tier=effective_tier,
        )
        with self._state_cond:
            self._threads[new_id] = state
        if title and not ephemeral:
            try:
                self.rpc_call("thread/name/set", {"threadId": new_id, "name": title})
            except AppServerError:
                pass
        return state

    def read_session(self, thread_id: str, include_turns: bool = True) -> Dict[str, Any]:
        return self.rpc_call(
            "thread/read", {"threadId": thread_id, "includeTurns": include_turns}
        )

    def list_sessions(
        self,
        cwd: Optional[str] = None,
        project_id: Optional[str] = None,
        search_term: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": limit}
        if cwd:
            params["cwd"] = str(Path(cwd).expanduser().resolve())
        if project_id:
            params["projectId"] = project_id
        if search_term:
            params["searchTerm"] = search_term
        return self.rpc_call("thread/list", params)

    def get_thread_state(self, thread_id: str) -> Optional[ThreadState]:
        with self._state_cond:
            return self._threads.get(thread_id)
