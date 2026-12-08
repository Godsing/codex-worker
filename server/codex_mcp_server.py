"""Stdio MCP Server exposing local `codex app-server` sessions as tools."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from server.app_server_client import AppServerClient, AppServerError
from server.worktree_manager import (
    cleanup_worktree,
    create_worktree,
    get_worktree_summary,
)


SERVER_NAME = "codex-worker"
SERVER_VERSION = "0.1.0"
DEFAULT_MCP_PROTOCOL_VERSION = "2024-11-05"


def _tool_definitions() -> List[Dict[str, Any]]:
    """Build MCP tool definitions with parameter docs/defaults strictly in inputSchema."""
    return [
        {
            "name": "codex_list_models",
            "description": "List available Codex models, supported reasoning effort levels, and service tiers (including Fast mode availability) before starting or updating a session.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of models to return.",
                        "default": 100,
                        "minimum": 1,
                    }
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_list_projects",
            "description": "List Codex Desktop projects and their root directories so persistent sessions can be attached to the matching project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of projects to return.",
                        "default": 50,
                        "minimum": 1,
                    }
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_start_session",
            "description": "Create a new Codex worker session, optionally provisioning an isolated Git worktree and running the initial prompt turn. Returns session metadata and, when a prompt is supplied, either the completed turn summary or a running/waiting_approval handle.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": {
                        "type": "string",
                        "description": "Absolute working directory for the Codex worker.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Optional initial task prompt to execute immediately after creating the session.",
                    },
                    "model": {
                        "type": "string",
                        "description": "Model slug to use (for example from codex_list_models). Omit to use Codex default.",
                    },
                    "effort": {
                        "type": "string",
                        "description": "Reasoning effort level (such as low, medium, high, xhigh, max, ultra).",
                    },
                    "sandbox": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write", "danger-full-access"],
                        "description": "Filesystem and execution sandbox policy.",
                        "default": "workspace-write",
                    },
                    "approval_policy": {
                        "type": "string",
                        "enum": ["never", "on-request", "untrusted"],
                        "description": "When Codex pauses to request approval.",
                        "default": "never",
                    },
                    "ephemeral": {
                        "type": "boolean",
                        "description": "True to avoid persisting the session in Codex history/Desktop; false to save it.",
                        "default": False,
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional Codex Desktop project id; when omitted on non-ephemeral sessions, matched automatically by cwd.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Human-readable session title for persisted sessions and worktree labels.",
                    },
                    "worktree": {
                        "type": "boolean",
                        "description": "True to create an isolated Git worktree and run the worker inside it.",
                        "default": False,
                    },
                    "base_ref": {
                        "type": "string",
                        "description": "Git ref to branch from when worktree is true.",
                    },
                    "extra_writable_roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Additional absolute directories writable alongside cwd.",
                    },
                    "lightweight_mode": {
                        "type": "boolean",
                        "description": "True to disable heavy desktop/browser/PDF Codex plugins on turns for faster startup and lower token overhead.",
                        "default": True,
                    },
                    "network_access": {
                        "type": "boolean",
                        "description": "True to allow network access inside read-only or workspace-write sandboxes for live service or API diagnostics.",
                        "default": False,
                    },
                    "fast_mode": {
                        "type": "boolean",
                        "description": "True to select Fast mode ('priority' service tier), false for standard speed, or omit to inherit Codex config.",
                    },
                    "service_tier": {
                        "type": "string",
                        "description": "Explicit Codex service tier id override (takes precedence over fast_mode when provided).",
                    },
                    "output_schema": {
                        "type": "object",
                        "description": "Optional JSON Schema constraining the final assistant message when prompt is provided.",
                    },
                    "async_mode": {
                        "type": "boolean",
                        "description": "True to return immediately after starting the initial turn without waiting for completion.",
                        "default": False,
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Seconds to wait for the initial turn before returning a running status.",
                        "default": 240.0,
                        "minimum": 0,
                    },
                },
                "required": ["cwd"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_send_turn",
            "description": "Send a follow-up prompt to an existing Codex session, optionally overriding model, reasoning effort, or sandbox policy for this turn and subsequent turns. Returns turn output or a running/waiting_approval handle.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Target Codex session/thread id.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Follow-up instruction for the worker.",
                    },
                    "model": {
                        "type": "string",
                        "description": "Optional model override for this turn and subsequent turns.",
                    },
                    "effort": {
                        "type": "string",
                        "description": "Optional reasoning effort override for this turn and subsequent turns.",
                    },
                    "sandbox": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write", "danger-full-access"],
                        "description": "Optional sandbox mode override.",
                    },
                    "approval_policy": {
                        "type": "string",
                        "enum": ["never", "on-request", "untrusted"],
                        "description": "Optional approval policy override.",
                    },
                    "extra_writable_roots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional updated writable workspace roots.",
                    },
                    "lightweight_mode": {
                        "type": "boolean",
                        "description": "Optional override to enable or disable lightweight plugin filtering for this turn.",
                    },
                    "network_access": {
                        "type": "boolean",
                        "description": "Optional override to enable or disable sandbox network access for this turn and subsequent turns.",
                    },
                    "fast_mode": {
                        "type": "boolean",
                        "description": "True to select Fast mode ('priority'), false for standard speed, or omit to keep current tier.",
                    },
                    "service_tier": {
                        "type": "string",
                        "description": "Explicit Codex service tier id override (takes precedence over fast_mode).",
                    },
                    "tier_scope": {
                        "type": "string",
                        "enum": ["thread", "turn"],
                        "description": "Whether service tier override applies to this turn and future turns ('thread') or only this turn ('turn').",
                        "default": "thread",
                    },
                    "output_schema": {
                        "type": "object",
                        "description": "Optional JSON Schema constraining the final assistant message.",
                    },
                    "async_mode": {
                        "type": "boolean",
                        "description": "True to return immediately after starting the turn.",
                        "default": False,
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Seconds to wait for completion before returning a running status.",
                        "default": 240.0,
                        "minimum": 0,
                    },
                },
                "required": ["thread_id", "prompt"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_wait_turn",
            "description": "Wait for a running Codex turn to complete, fail, or pause for approval, returning accumulated output, commands, files changed, and token usage.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Codex session/thread id.",
                    },
                    "turn_id": {
                        "type": "string",
                        "description": "Optional turn id; defaults to the active or latest tracked turn on the thread.",
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Maximum seconds to block waiting for completion.",
                        "default": 240.0,
                        "minimum": 0,
                    },
                    "include_diff": {
                        "type": "boolean",
                        "description": "True to include the latest captured unified diff in the response.",
                        "default": False,
                    },
                },
                "required": ["thread_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_wait_any",
            "description": "Wait across multiple running Codex sessions and return immediately as soon as any session finishes, fails, or pauses for approval, along with the list of sessions still running.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "List of Codex session/thread ids to race.",
                    },
                    "wait_seconds": {
                        "type": "number",
                        "description": "Maximum seconds to block waiting for any session to become ready.",
                        "default": 240.0,
                        "minimum": 0,
                    },
                    "include_diff": {
                        "type": "boolean",
                        "description": "True to include the latest captured unified diff for ready sessions.",
                        "default": False,
                    },
                },
                "required": ["thread_ids"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_steer_turn",
            "description": "Inject mid-flight guidance into an already running Codex turn without interrupting it.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Codex session/thread id.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Steering instruction to append to the active turn.",
                    },
                    "expected_turn_id": {
                        "type": "string",
                        "description": "Optional active turn id precondition; defaults to the currently tracked active turn.",
                    },
                },
                "required": ["thread_id", "prompt"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_interrupt_turn",
            "description": "Interrupt an active Codex turn cleanly so you can redirect, fork, or discard it.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Codex session/thread id.",
                    },
                    "turn_id": {
                        "type": "string",
                        "description": "Optional active turn id; defaults to the currently tracked active turn.",
                    },
                },
                "required": ["thread_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_respond_approval",
            "description": "Resolve a pending command execution, file change, or user-input request raised by a Codex worker turn, then optionally wait for the turn to finish.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "approval_id": {
                        "type": "string",
                        "description": "Pending approval identifier returned in pending_approvals.",
                    },
                    "decision": {
                        "type": "string",
                        "enum": ["accept", "acceptForSession", "decline", "cancel"],
                        "description": "Approval decision for command execution or file change requests.",
                        "default": "accept",
                    },
                    "answers": {
                        "type": "object",
                        "description": "Answer map keyed by question id when resolving a requestUserInput prompt (values are arrays of strings).",
                    },
                },
                "required": ["approval_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_fork_session",
            "description": "Fork an existing Codex session (optionally before a specific turn) into a new independent session with optional model, effort, or directory overrides.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Source Codex session/thread id to fork from.",
                    },
                    "before_turn_id": {
                        "type": "string",
                        "description": "Optional turn id to fork before, excluding that turn and later turns.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Optional working directory override for the forked session.",
                    },
                    "model": {
                        "type": "string",
                        "description": "Optional model override for the forked session.",
                    },
                    "effort": {
                        "type": "string",
                        "description": "Optional reasoning effort override for the forked session.",
                    },
                    "sandbox": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write", "danger-full-access"],
                        "description": "Optional sandbox mode for the forked session.",
                    },
                    "approval_policy": {
                        "type": "string",
                        "enum": ["never", "on-request", "untrusted"],
                        "description": "Optional approval policy for the forked session.",
                    },
                    "ephemeral": {
                        "type": "boolean",
                        "description": "True to keep the forked session ephemeral.",
                        "default": False,
                    },
                    "network_access": {
                        "type": "boolean",
                        "description": "Optional network access setting for the forked session.",
                    },
                    "fast_mode": {
                        "type": "boolean",
                        "description": "True to select Fast mode ('priority'), false for standard speed, or omit to inherit Codex config.",
                    },
                    "service_tier": {
                        "type": "string",
                        "description": "Explicit Codex service tier id override for the forked session.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Optional title for the forked session when persisted.",
                    },
                },
                "required": ["thread_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_read_session",
            "description": "Read persisted metadata and optional turn history for any Codex session by id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Codex session/thread id.",
                    },
                    "include_turns": {
                        "type": "boolean",
                        "description": "True to include stored turn history.",
                        "default": True,
                    },
                },
                "required": ["thread_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_list_sessions",
            "description": "List recent persisted Codex sessions filtered by working directory, project, or search text.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": {
                        "type": "string",
                        "description": "Optional working directory filter.",
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional Codex Desktop project id filter.",
                    },
                    "search_term": {
                        "type": "string",
                        "description": "Optional search string.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of sessions to return.",
                        "default": 20,
                        "minimum": 1,
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "codex_cleanup_worktree",
            "description": "Remove an isolated Git worktree created for a Codex worker after its changes have been reviewed, merged, or discarded.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "worktree_path": {
                        "type": "string",
                        "description": "Absolute path to the worktree directory returned by codex_start_session.",
                    },
                    "delete_branch": {
                        "type": "boolean",
                        "description": "True to also delete the associated codex-worker branch.",
                        "default": False,
                    },
                    "force": {
                        "type": "boolean",
                        "description": "True to force removal even if the worktree has uncommitted changes.",
                        "default": False,
                    },
                },
                "required": ["worktree_path"],
                "additionalProperties": False,
            },
        },
    ]


class CodexMcpRouter:
    """Routes MCP JSON-RPC requests to AppServerClient and WorktreeManager."""

    def __init__(
        self,
        data_dir: str,
        client_factory: Optional[Callable[[], AppServerClient]] = None,
    ) -> None:
        self._data_dir = str(Path(data_dir).expanduser().resolve())
        self._client_factory = client_factory or AppServerClient
        self._client: Optional[AppServerClient] = None

    def _get_client(self) -> AppServerClient:
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def handle_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id and expect no response.
        if req_id is None:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or DEFAULT_MCP_PROTOCOL_VERSION
                result = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
                return {"jsonrpc": "2.0", "id": req_id, "result": result}

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": _tool_definitions()},
                }

            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

            if method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments") or {}
                payload, is_error = self._call_tool(tool_name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(payload, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": is_error,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:  # pragma: no cover - defensive boundary
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def _call_tool(
        self, name: Optional[str], args: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        try:
            if name == "codex_list_models":
                res = self._get_client().list_models(limit=int(args.get("limit", 100)))
                return res, False

            if name == "codex_list_projects":
                res = self._get_client().list_projects(limit=int(args.get("limit", 50)))
                return res, False

            if name == "codex_start_session":
                return self._tool_start_session(args), False

            if name == "codex_send_turn":
                return self._tool_send_turn(args), False

            if name == "codex_wait_turn":
                res = self._get_client().wait_turn(
                    thread_id=args["thread_id"],
                    turn_id=args.get("turn_id"),
                    wait_seconds=float(args.get("wait_seconds", 240.0)),
                    include_diff=bool(args.get("include_diff", False)),
                )
                return self._attach_worktree_summary(args["thread_id"], res), False

            if name == "codex_wait_any":
                res = self._get_client().wait_any(
                    thread_ids=list(args["thread_ids"]),
                    wait_seconds=float(args.get("wait_seconds", 240.0)),
                    include_diff=bool(args.get("include_diff", False)),
                )
                for item in res.get("ready", []):
                    self._attach_worktree_summary(item["thread_id"], item)
                return res, False

            if name == "codex_steer_turn":
                res = self._get_client().steer_turn(
                    thread_id=args["thread_id"],
                    prompt=args["prompt"],
                    expected_turn_id=args.get("expected_turn_id"),
                )
                return res, False

            if name == "codex_interrupt_turn":
                res = self._get_client().interrupt_turn(
                    thread_id=args["thread_id"],
                    turn_id=args.get("turn_id"),
                )
                return res, False

            if name == "codex_respond_approval":
                res = self._get_client().respond_approval(
                    approval_id=args["approval_id"],
                    decision=args.get("decision", "accept"),
                    answers=args.get("answers"),
                )
                return res, False

            if name == "codex_fork_session":
                th = self._get_client().fork_session(
                    thread_id=args["thread_id"],
                    before_turn_id=args.get("before_turn_id"),
                    cwd=args.get("cwd"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                    sandbox=args.get("sandbox"),
                    approval_policy=args.get("approval_policy"),
                    ephemeral=bool(args.get("ephemeral", False)),
                    title=args.get("title"),
                    network_access=args.get("network_access"),
                    fast_mode=args.get("fast_mode"),
                    service_tier=args.get("service_tier"),
                )
                return {
                    "thread_id": th.thread_id,
                    "cwd": th.cwd,
                    "model": th.model,
                    "effort": th.effort,
                    "ephemeral": th.ephemeral,
                    "network_access": th.network_access,
                    "service_tier": th.service_tier,
                    "title": th.title,
                }, False

            if name == "codex_read_session":
                res = self._get_client().read_session(
                    thread_id=args["thread_id"],
                    include_turns=bool(args.get("include_turns", True)),
                )
                return res, False

            if name == "codex_list_sessions":
                res = self._get_client().list_sessions(
                    cwd=args.get("cwd"),
                    project_id=args.get("project_id"),
                    search_term=args.get("search_term"),
                    limit=int(args.get("limit", 20)),
                )
                return res, False

            if name == "codex_cleanup_worktree":
                res = cleanup_worktree(
                    worktree_path=args["worktree_path"],
                    data_dir=self._data_dir,
                    delete_branch=bool(args.get("delete_branch", False)),
                    force=bool(args.get("force", False)),
                )
                return res, False

            return {"error": f"Unknown tool: {name}"}, True
        except (AppServerError, FileNotFoundError, KeyError, OSError, RuntimeError, ValueError) as exc:
            return {"error": str(exc)}, True

    def _attach_worktree_summary(
        self, thread_id: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        if self._client is None:
            return payload
        th = self._client.get_thread_state(thread_id)
        if th and th.worktree_info:
            payload["worktree"] = get_worktree_summary(th.worktree_info["worktree_path"])
        return payload

    def _tool_start_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client()
        requested_cwd = args["cwd"]
        use_worktree = bool(args.get("worktree", False))
        wt_info: Optional[Dict[str, Any]] = None
        effective_cwd = requested_cwd

        if use_worktree:
            wt_info = create_worktree(
                repo_dir=requested_cwd,
                data_dir=self._data_dir,
                label=args.get("title"),
                base_ref=args.get("base_ref"),
            )
            effective_cwd = wt_info["worktree_path"]

        th = client.start_session(
            cwd=effective_cwd,
            model=args.get("model"),
            effort=args.get("effort"),
            sandbox=args.get("sandbox", "workspace-write"),
            approval_policy=args.get("approval_policy", "never"),
            ephemeral=bool(args.get("ephemeral", False)),
            project_id=args.get("project_id"),
            title=args.get("title"),
            extra_writable_roots=args.get("extra_writable_roots"),
            lightweight_mode=bool(args.get("lightweight_mode", True)),
            network_access=bool(args.get("network_access", False)),
            fast_mode=args.get("fast_mode"),
            service_tier=args.get("service_tier"),
            worktree_info=wt_info,
        )

        out: Dict[str, Any] = {
            "thread_id": th.thread_id,
            "cwd": th.cwd,
            "model": th.model,
            "effort": th.effort,
            "sandbox": th.sandbox,
            "approval_policy": th.approval_policy,
            "ephemeral": th.ephemeral,
            "project_id": th.project_id,
            "title": th.title,
            "lightweight_mode": th.lightweight_mode,
            "network_access": th.network_access,
            "service_tier": th.service_tier,
        }
        if wt_info is not None:
            out["worktree"] = wt_info

        prompt = args.get("prompt")
        if prompt:
            turn = client.start_turn(
                thread_id=th.thread_id,
                prompt=prompt,
                model=args.get("model"),
                effort=args.get("effort"),
                lightweight_mode=bool(args.get("lightweight_mode", True)),
                network_access=bool(args.get("network_access", False)),
                fast_mode=args.get("fast_mode"),
                service_tier=args.get("service_tier"),
                output_schema=args.get("output_schema"),
            )
            if args.get("async_mode"):
                out["turn"] = {
                    "thread_id": th.thread_id,
                    "turn_id": turn.turn_id,
                    "status": turn.status,
                }
            else:
                turn_summary = client.wait_turn(
                    thread_id=th.thread_id,
                    turn_id=turn.turn_id,
                    wait_seconds=float(args.get("wait_seconds", 240.0)),
                )
                out["turn"] = turn_summary
                if wt_info is not None:
                    out["worktree"] = get_worktree_summary(wt_info["worktree_path"])
        return out

    def _tool_send_turn(self, args: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client()
        turn = client.start_turn(
            thread_id=args["thread_id"],
            prompt=args["prompt"],
            model=args.get("model"),
            effort=args.get("effort"),
            sandbox=args.get("sandbox"),
            approval_policy=args.get("approval_policy"),
            extra_writable_roots=args.get("extra_writable_roots"),
            lightweight_mode=args.get("lightweight_mode"),
            network_access=args.get("network_access"),
            fast_mode=args.get("fast_mode"),
            service_tier=args.get("service_tier"),
            tier_scope=args.get("tier_scope", "thread"),
            output_schema=args.get("output_schema"),
        )
        if args.get("async_mode"):
            return {
                "thread_id": args["thread_id"],
                "turn_id": turn.turn_id,
                "status": turn.status,
            }
        summary = client.wait_turn(
            thread_id=args["thread_id"],
            turn_id=turn.turn_id,
            wait_seconds=float(args.get("wait_seconds", 240.0)),
        )
        return self._attach_worktree_summary(args["thread_id"], summary)


def _read_message(stream: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read either a Content-Length framed or newline-delimited JSON-RPC message."""
    while True:
        line_bytes = stream.readline()
        if not line_bytes:
            return None, "jsonl"
        stripped = line_bytes.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            content_length: Optional[int] = None
            header_line = stripped
            while header_line:
                if header_line.lower().startswith(b"content-length:"):
                    content_length = int(header_line.split(b":", 1)[1].strip())
                next_line = stream.readline()
                if not next_line:
                    return None, "lsp"
                header_line = next_line.strip()
            if content_length is None:
                continue
            body = stream.read(content_length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message(stream: Any, payload: Dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def run_stdio_server(data_dir: str) -> int:
    router = CodexMcpRouter(data_dir=data_dir)
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    try:
        while True:
            try:
                msg, framing = _read_message(in_stream)
            except (json.JSONDecodeError, ValueError) as exc:
                sys.stderr.write(f"codex-worker: malformed JSON-RPC input: {exc}\n")
                sys.stderr.flush()
                continue
            if msg is None:
                break
            resp = router.handle_request(msg)
            if resp is not None:
                _write_message(out_stream, resp, framing)
    finally:
        router.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Codex Worker MCP Stdio Server")
    parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".codex-worker-data"),
        help="Persistent data directory for managed worktree metadata.",
    )
    ns = parser.parse_args(argv)
    return run_stdio_server(ns.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
