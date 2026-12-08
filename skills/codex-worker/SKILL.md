---
name: codex-worker
description: >-
  Orchestrate local OpenAI Codex sessions via codex app-server across the full
  technical task lifecycle — codebase investigation, service/runtime
  diagnostics, implementation, debugging, and code review — under Codex Worker
  Mode (auto-routing), Codex Subagent Mode (supervised subagent cards), or Codex
  Tool Mode (direct MCP calls). Activates both when requested by the user and
  automatically on non-trivial technical tasks via the plugin's complexity
  routing rule. Human-facing prose and writing stay on the main agent.
---

# Codex Worker Orchestration (Mode B: Coordinator Mode)

This skill activates **explicitly** when the user invokes Codex delegation
(e.g., "让 Codex 干活", "使用 Codex Worker 模式", "使用 Codex Subagent 模式",
"使用 Codex Tool 模式", "用 Codex 配合") **and automatically** via the plugin's
`rules/AGENTS.md` complexity routing rule when a task is non-trivial (>= 3
files, cross-module investigation, edit-test-fix loop, parallelizable
sub-tasks, or heavy review/runtime diagnostics).

Simple Q&A, 1–2 file quick edits, human-facing prose, and tasks where the user
opts out of Codex remain directly on Antigravity. Once activated, Antigravity
operates in **Coordinator Mode** for that task chain:

- **Antigravity acts as the coordinator / middle-level lead**: focus exclusively
  on **task decomposition, dispatching, verification, and reporting** — do not
  manually dig through large codebases or do heavy implementation yourself when
  Codex workers can execute it.
- **Full-lifecycle technical delegation**: Delegate **technical phases** to
  Codex workers as appropriate — **codebase investigation, architecture
  discovery, service/runtime status diagnostics, implementation, debugging,
  testing, and code review**.
- **Iterative, top-down, coarse-to-fine loop** (multi-round):
  1. **Coarse discovery round**: Start from the user's goal and dispatch initial
     read-only investigation worker(s) (`network_access: true` when inspecting
     live services, ports, or APIs) to map the codebase or diagnose runtime state.
  2. **Refine & fan out**: Use the returned findings to decompose the problem
     into concrete sub-tasks, then dispatch the next round of deeper
     investigation or implementation workers (with `worktree: true` when >= 2
     write workers edit the same Git repository concurrently).
  3. **Verify & iterate**: Inspect diffs, run or verify checks, or dispatch an
     independent read-only review worker; send follow-up turns
     (`codex_send_turn`) or mid-flight guidance (`codex_steer_turn`) until
     verified across all rounds.

## 1. Execution Modes (Three-Tier Routing)

Honor the user's explicit mode name whenever given; otherwise use `Codex Worker
Mode` auto-routing:

| User Directive / Mode | Dispatch Behavior | Best For |
| :--- | :--- | :--- |
| **`Codex Worker Mode`** *(default entry: "使用 Codex Worker 模式" / "让 Codex 干活")* | **Auto-route**: use **Codex Tool Mode** for quick single read-only investigations, status checks, or short turns; use **Codex Subagent Mode** for parallel workers, multi-step builds, or long/iterative tasks. | Everyday delegation without micromanaging execution mechanics |
| **`Codex Subagent Mode`** *("使用 Codex Subagent 模式")* | **Always** dispatch via `invoke_subagent(TypeName="codex-worker")`, even for a single task, so every worker runs as an isolated native Antigravity subagent card with async wakeup and clean main context. | Parallel tasks, long builds, or keeping the main chat responsive & uncluttered |
| **`Codex Tool Mode`** *("使用 Codex Tool 模式")* | **Always** invoke `codex_*` MCP tools directly from the main agent without spawning a wrapper subagent. | Lowest latency, zero wrapper LLM overhead, or direct fine-grained steering |

## 2. Scope Boundary: Keep Human-Facing Writing & Diagramming on the Main Agent

Even when `Codex Worker Mode` (or `Codex Subagent Mode` / `Codex Tool Mode`) is
active, **never delegate human-facing writing, prose authoring, or diagramming /
whiteboard drawing to Codex** — Antigravity must author and draw them directly:

- **Online / collaborative documents**: Feishu/Lark Docs, Google Docs, Notion,
  wikis, etc.
- **Standalone local Markdown documents meant for human reading**: reports,
  design docs, proposals, guides, notes, summaries, changelogs/release notes for
  people.
- **Human-readable text entered into web pages, software UIs, or forms**:
  tickets, form fields, emails, chat messages, PR/issue descriptions, review
  comments, announcements.
- **Whiteboards, diagrams, and SVGs**: Feishu/Lark boards, Excalidraw/whiteboards,
  SVGs, Mermaid/architecture diagrams, and charts.

**Clean handoff pattern**: When such documents, diagrams, or UI fields require
technical facts from a repository or live service, delegate only the **technical
investigation / fact-gathering** to Codex (asking for structured technical
findings), and let **Antigravity synthesize, author, and draw/fill the final
human-facing text and diagrams**. (Concise inline code comments or docstrings
inside code changes written by Codex remain fine.)

**Delegatable image-generation exception**: **Image generation** (calling
image-generation tools or scripts to produce raster/illustrative images for a
document) **can** still be delegated to Codex:
- **Parallelize multi-image generation**: When a document requires multiple
  generated images, fan out multiple Codex workers **in parallel** (one per
  image or cleanly grouped, via `Codex Subagent Mode` or `async_mode: true` +
  `codex_wait_any`) while Antigravity drafts the prose and draws any
  boards/SVGs, then Antigravity verifies the generated images (composition,
  pixel dimensions) before embedding them.
- **Worker parameters for image generation**: Use `sandbox: "workspace-write"`
  when saving image files locally, set `network_access: true` when calling
  image-generation APIs/tools, and keep `lightweight_mode: true` unless Codex's
  bundled desktop plugins are specifically needed.

## 3. Automatic Parameter Selection Rules

Always choose parameters automatically rather than asking the user trivial
questions:

1. **Project & Working Directory (`cwd`, `project_id`)**:
   - Always pass an absolute `cwd` pointing to the target repository/project.
   - For persisted sessions (`ephemeral: false`), let `codex_start_session`
     auto-match `cwd` against Codex Desktop projects (or call
     `codex_list_projects` and pass `project_id`).
2. **Worktree Isolation (`worktree`)**:
   - Set `worktree: true` **only** when **2 or more concurrent write workers**
     target the same Git repository, or when you are editing the same repository
     concurrently alongside the worker.
   - Use `worktree: false` for read-only tasks or a single sequential write
     worker.
   - Clean up after merging or discarding via `codex_cleanup_worktree`.
3. **Permissions, Sandbox & Network (`sandbox`, `network_access`, `approval_policy`)**:
   - Local codebase read-only investigation / code review ->
     `sandbox: "read-only"`, `network_access: false`, `approval_policy: "never"`.
   - Live service/runtime diagnostics, health checks, or remote/API inspection ->
     `sandbox: "read-only"`, `network_access: true`, `approval_policy: "never"`.
   - Standard implementation, bug fixing, test runs ->
     `sandbox: "workspace-write"`, `approval_policy: "never"` (set
     `network_access: true` only when tests/deps need network, and add
     `extra_writable_roots` only when extra paths are required).
   - High-risk/system-level operations -> `approval_policy: "on-request"` so
     approvals pause and route back via `pending_approvals` /
     `codex_respond_approval`.
4. **Session Persistence (`ephemeral`, `title`)**:
   - **Persist (`ephemeral: false`) + set a clear `title`**: standalone,
     coherent tasks that a human would want to read, review, or resume later in
     Codex Desktop (feature implementation, deep investigation, formal review).
   - **Ephemeral (`ephemeral: true`)**: noisy test workers, small one-off checks,
     or high-fan-out micro-tasks with no standalone reading value.
5. **Model, Reasoning Effort & Fast Mode (`model`, `effort`, `fast_mode`, `service_tier`, `tier_scope`)**:
   - Honor any model, reasoning effort, or Fast mode preference the user
     explicitly states.
   - Query `codex_list_models` when unsure: use `low` or `medium` effort for
     simple/mechanical work; `high`, `xhigh`, or `max` for complex architecture
     or hard debugging.
   - For speed vs. usage: check `supports_fast_mode` in `codex_list_models`; set
     `fast_mode: true` (`"priority"`) for urgent interactive turns when
     supported, `fast_mode: false` (`"default"`) for non-urgent background
     batches to conserve usage, or omit to inherit the user's Codex config.
     Use `codex_send_turn` (`tier_scope: "turn"` or `"thread"`) to switch
     model, effort, or Fast mode mid-session.
6. **Lightweight Plugin Filtering (`lightweight_mode`)**:
   - Keep `lightweight_mode: true` (default) for code, shell, and investigation
     work to avoid heavy desktop/browser/PDF plugin startup latency and extra
     prompt tokens.
   - Set `lightweight_mode: false` only when the Codex worker explicitly needs
     browser, computer-use, PDF, or `visualize` / desktop plugins.

## 4. Execution, Mid-Flight Steering & Verification Loop

- If `codex_start_session` or `codex_send_turn` returns `status: "running"` (or
  when fanning out with `async_mode: true` in Codex Tool Mode), collect results
  with `codex_wait_turn` (or `codex_wait_any` across multiple concurrent
  `thread_ids` so whichever finishes first returns immediately without waiting
  on the slowest worker), redirect mid-flight with `codex_steer_turn`, or stop
  a runaway turn with `codex_interrupt_turn`.
- If `status == "waiting_approval"`, inspect `pending_approvals` and reply with
  `codex_respond_approval` (or escalate risky actions to the user).
- **Never trust worker claims blindly**: verify modified files (`git diff`),
  confirm runtime/test outputs, send targeted follow-up turns if gaps remain,
  and report concise progress or verified conclusions to the user.
