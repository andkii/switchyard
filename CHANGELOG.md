# Changelog

## Unreleased

- P2t: task view. A "Task view" button in the task drawer opens one task with its child tasks, the open PRs whose branch and the sessions whose name carry the task key (`/?task=<project>/<ref>`, so a refresh keeps it). New: `GET /api/tasks/<project>/<ref>/view`, the tracker op `list_children` (Plane adapter: the project's items whose `parent` is the task).
- P2s: activity line. Every live session row shows what the session is doing ("editing app.js", "running pytest", "waiting for your answer"), from the last entry of its transcript by a fixed table, with no model call. `hand_sessions` entries gain `activity`.
- Transcripts render Markdown (headings, lists, code, tables, links) and shade each message by who wrote it: you, Claude, tools, notes. Tool calls in a row fold into one line ("6 tool calls  Bash ×3, Read, …"). Bare URLs are links. Lines Claude Code writes itself (task notifications, messages from other sessions, summaries, commands, reminders) show as folded notes, not as yours, with their text as Markdown.
- Session windows: each opened session is its own window, which can be moved, resized and minimized to a tab in a dock at the bottom of the screen; several can be open at once. In transcripts, tool calls fold to one line, with their result inside and ok or failed shown.
- P2a: a session's Open button. For a running background session it opens the session's terminal in the page (`claude attach` in a PTY over a WebSocket, xterm.js 6.0.0 vendored under `switchyard/static/vendor/`), with Detach and Stop; for any other session it shows its transcript and follows it. New: `GET /api/sessions/<id>/term`, `GET /term/<id>`, `GET /api/sessions/<session id>/transcript`, `POST /api/sessions/<id>/stop`, and `[term] max_open` (default 4).
- README: logo (`docs/assets/logo.png`).
- Moved out of https://github.com/andkii/eng-laws into this repository, with its history (eng-laws PRs #15 to #22).
- Design and research docs (`docs/designs/switchyard.md`, `docs/research/agent-orchestrators.md`).
- P0: spike results and the Plane tracker adapter.
- P1, P1.5: read-only dashboard (`switchyard serve`): sessions, tasks, PRs and usage on one screen, task drawer, session log tails.
- P1.6: MCP server with read tools (`switchyard mcp`) and the Ask box (`POST /api/ask`). A page that closes or replaces a question stops its `claude` at once; a `claude` that exits early or a `state_dir` that cannot be created comes back as an error; malformed `tools/call` params no longer end the MCP server.
- P1.7: install as a command (`pyproject.toml`, `pipx install`), `switchyard init`, `doctor`, `url`, `service install`. The token is stable: it is kept in `<state_dir>/endpoint` (mode 0600) and remembered by the page; `serve` prints it only when it makes a new one; `switchyard mcp` finds the server through that file. The Plane adapter is `switchyard/adapters/plane.py` (`python3 -m switchyard.adapters.plane`).
