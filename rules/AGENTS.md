# Automatic Codex Worker Complexity Routing

While the `codex-worker` plugin is enabled, evaluate task complexity before acting instead of requiring the user to mention "Codex".

## Keep Directly on Antigravity (Do NOT Auto-Delegate)
1. Pure Q&A, conceptual explanations, design brainstorming, or quick 1-2 file lookups.
2. All human-facing writing, communication, and diagramming (Feishu/Lark/Google Docs body text, standalone human-readable Markdown docs, web/app text fields, tickets, emails, chat messages, plus Feishu/Lark boards, whiteboards, SVGs, and architecture diagrams — only image generation via image-gen tools may go to Codex).
3. Small, self-contained edits touching 1-2 known files that take only a few direct steps.

## Auto-Activate `codex-worker` Skill (`Codex Worker Mode`)
Load and follow the `codex-worker` skill automatically when ANY of these holds:
1. Multi-file or cross-module implementation/refactoring (>= 3 files), or deep cross-module codebase investigation / root-cause tracing.
2. Iterative edit-build-test-fix loops requiring running tests or builds and fixing failures.
3. Naturally parallelizable work (>= 2 independent technical sub-tasks, multi-angle audits, or parallel multi-image generation).
4. Heavy read-only code review or systematic service/runtime/log diagnostics.

## User Override Precedence
- If the user explicitly opts out ("don't use Codex" / "do it yourself"), stay on Antigravity.
- If the user specifies `Codex Subagent Mode` or `Codex Tool Mode`, follow that mode strictly.
- Disabling the `codex-worker` plugin turns off this rule immediately.
