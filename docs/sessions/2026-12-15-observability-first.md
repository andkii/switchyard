# 2026-12-15: observability before delivery

Decisions from the session that built P2a follow-ups (SWYD-13 session windows, SWYD-14 transcript rendering). The design (`docs/designs/workflow.md`) does not record them yet; the next design PR adds them.

## Decisions

1. **Order.** Everything used to watch and control agents ships before Switchyard delivers any task work. The order becomes:
   - P2b, the Ask panel;
   - a new task view slice;
   - P2c, Switchyard runs agents, with its Running panel (live stages, turns and time against limits, Stop), tested against a fake `claude` before any real dispatch;
   - P2d and P2e, the design review and the flow chart. These come before the design-first workflow runs; plain P2c runs (task to PR) don't need them.
2. **Task view (new slice, not designed yet).** A read-only page for one task: the task, its child tasks in the tracker and their states, and its PRs and sessions. Your own PRs and sessions match by the task key in the branch or session name; Switchyard's runs match by their run record. It leaves room for the P2d design review and the P2e flow chart.
3. **Activity line.** Every session row shows what the session is doing, from its last transcript entry, with no model call: "editing app.js", "running pytest", "waiting for your answer". `claude agents` gives only `status` (busy, idle) and `state` (blocked, done, stopped), checked 2026-12-15. Runs Switchyard starts also show their pipeline phase, from the pipeline itself.

## Open question

For sessions the person starts themselves, the phase (investigating, designing, implementing, reviewing) has no exact source. The choices are to show none, or to label it with a cheap model, which costs tokens and can be wrong. Asked 2026-12-15 and not yet answered. Until answered, the design shows no phase for them.

## Also from this session

- Running the dashboard from a PR's worktree before merging: the local launcher takes an optional checkout path (`serve.py <worktree>`). It's local setup, not part of the repo.
- Transcript Markdown is rendered by `static/md.js`, written for Switchyard rather than vendored. A vendored renderer outputs HTML and would need a sanitizer too. Its patterns are bounded so rendering stays linear (`tests/test_switchyard_md.py`, `test_linear`).
