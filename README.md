# Codex Worker (`codex-worker`)

An Antigravity plugin that bridges Antigravity to OpenAI's local `codex app-server --stdio` via a zero-dependency Python Stdio MCP Server, bundled with a Mode B coordinator orchestration skill and supervisor subagent.

Once Codex Worker Mode is invoked, Antigravity acts as the **coordinator, task decomposer, verifier, and reporter** across multi-round coarse-to-fine investigation, service diagnostics, implementation, and review — while local Codex sessions act as **workers** with full control over project binding, model, reasoning effort, Fast mode (`serviceTier`), sandbox network access, isolated Git worktrees, and session persistence.

## Architecture

```text
Antigravity (Coordinator / Decomposer / Verifier)
   ├── Direct MCP calls (quick investigations / reviews / short turns)
   └── Supervisor Subagent `codex-worker` (parallel / multi-round builds)
          │
          ▼  MCP (stdio)
   bin/run-server.sh -> server/codex_mcp_server.py
          │
          ├── Worktree Manager (git worktree add/status/cleanup)
          └── Lazy AppServerClient (JSON-RPC 2.0)
                 │
                 ▼  stdio (lazy-started on first tool call)
          codex app-server --stdio
```

## Features

- **Zero-dependency Python 3.9+ stdlib** implementation (no external `pip install` needed).
- **Automatic complexity routing + Mode B orchestration**: Bundled `rules/AGENTS.md` automatically activates `Codex Worker Mode` on non-trivial technical tasks (multi-file edits, cross-module investigation, test-fix loops, parallelizable work, or heavy diagnostics) while keeping simple edits, pure Q&A, and human-facing writing on Antigravity; disabling the plugin turns off automatic routing immediately.
- **Lazy process lifecycle**: `codex app-server` is never spawned until the first Codex tool call, avoiding idle memory/startup cost when the plugin is enabled.
- **Full session & turn control**: `codex_start_session`, `codex_send_turn`, `codex_wait_turn`, `codex_wait_any` (race multiple concurrent threads), `codex_steer_turn` (mid-flight guidance), `codex_interrupt_turn`, `codex_fork_session`, `codex_read_session`, `codex_list_sessions`.
- **Dynamic model, reasoning effort & Fast mode**: Select `model`, `effort` (`low`/`medium`/`high`/`xhigh`/`max`/`ultra`), and `fast_mode` (`"priority"`) / `service_tier` at session start or override per turn (`tier_scope: "thread" | "turn"`). Query `codex_list_models` to inspect `supports_fast_mode` and `service_tiers`.
- **Sandbox network control**: Toggle `network_access` per session or turn so `read-only` or `workspace-write` workers can inspect live services and health endpoints without relaxing filesystem sandboxing.
- **Project & Desktop integration**: Auto-match `cwd` against Codex Desktop projects (`codex_list_projects`) and set readable titles on persisted sessions (`ephemeral: false`), or keep throwaway runs invisible (`ephemeral: true`).
- **Managed Git worktrees**: Automatic isolated branches/worktrees (`worktree: true`) for concurrent multi-worker edits plus `codex_cleanup_worktree`.
- **Lightweight mode**: Disables heavy desktop/browser/PDF Codex plugins by default (`lightweight_mode: true`) to reduce cold-start latency and prompt token overhead, while allowing opt-in (`lightweight_mode: false`) when needed.

## Execution Modes

| Mode | Trigger | Behavior |
| :--- | :--- | :--- |
| **`Codex Worker Mode`** | Auto-triggered on non-trivial tasks via `rules/AGENTS.md` (when plugin is enabled), or explicit ("使用 Codex Worker 模式" / "让 Codex 干活") | Auto-routes: uses **Codex Tool Mode** for quick single read-only lookups or short turns, and **Codex Subagent Mode** for parallel or multi-step builds. |
| **`Codex Subagent Mode`** | "使用 Codex Subagent 模式" | Always launches `codex-worker` supervisor subagent card(s) with async wakeup and isolated context. |
| **`Codex Tool Mode`** | "使用 Codex Tool 模式" | Always calls `codex_*` MCP tools directly from the main agent with zero wrapper overhead. |

> **Scope boundary**: Technical investigation, diagnostics, implementation, and code review — as well as image generation for documents (fanned out in parallel across multiple workers when generating multiple images) — can be delegated to Codex; all human-facing prose (Feishu/Lark/Google Docs body text, standalone human-readable Markdown documents, web/app text fields) and diagramming/whiteboards/SVGs (Feishu/Lark boards, SVGs, architecture diagrams) are authored directly by Antigravity.

## Prerequisites

- Python 3.9+
- `@openai/codex` CLI installed and authenticated (`codex login status`), supporting `codex app-server --stdio`.
- `git` (only required when using `worktree: true`).

## Installation (Antigravity)

Symlink or copy this directory into your Antigravity plugins folder:

```bash
ln -s /path/to/codex-worker ~/.gemini/config/plugins/codex-worker
```

Or register its parent directory in `~/.gemini/config/plugins.json`:

```json
{
  "entries": [
    {
      "path": "/path/to/parent-dir",
      "include_only": ["codex-worker"]
    }
  ]
}
```

## MCP Tools

| Tool | Purpose |
| :--- | :--- |
| `codex_list_models` | List available Codex models, reasoning effort levels, and Fast mode / service tier support |
| `codex_list_projects` | List Codex Desktop projects and root paths |
| `codex_start_session` | Start a new Codex session (cwd, model, effort, fast_mode/service_tier, network_access, optional worktree + initial turn) |
| `codex_send_turn` | Send a follow-up turn (supports overriding model, effort, fast_mode/service_tier with `tier_scope`, sandbox, and `network_access`) |
| `codex_wait_turn` | Wait for a running turn to complete or raise an approval request |
| `codex_wait_any` | Race multiple running sessions and return immediately when any session finishes, fails, or pauses for approval |
| `codex_steer_turn` | Steer an active running turn mid-flight |
| `codex_interrupt_turn` | Interrupt an active turn cleanly |
| `codex_respond_approval` | Respond to pending approval or `requestUserInput` prompts |
| `codex_fork_session` | Fork an existing session (optionally before a specific turn, with model/effort/tier/network overrides) |
| `codex_read_session` | Read session metadata and turn history |
| `codex_list_sessions` | List persisted sessions filtered by `cwd`, `project_id`, or search |
| `codex_cleanup_worktree` | Remove a managed Git worktree after review/merge |

## Testing

```bash
# Offline unit tests
python3 -m unittest discover -s tests -p 'test_unit.py' -v

# Live end-to-end test against local `codex app-server`
python3 tests/test_e2e_live.py
```

## License

MIT
