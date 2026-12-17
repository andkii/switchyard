# Switchyard: task workflow, live session terminal and the Ask panel

Status: draft 2, for review. Tracked in Plane SWYD-11; draft 2 adds the observability-first order, the activity line and the task view (decisions of `docs/sessions/2026-12-15-observability-first.md`). Extends `docs/designs/switchyard.md` (cited as S§n) and replaces its P2 plan (S§12). Items not yet verified are marked [U] and listed in section 9.

## 1. Problem

Switchyard shows work but cannot follow it. Three gaps:

1. **Sessions.** A session appears as one line with a log tail from `claude logs`. Watching it live or typing into it means leaving the page for a terminal.
2. **Ask.** A small field in the header. Its answer opens in the task drawer and disappears when the drawer closes. Tool calls show only as names.
3. **Workflow.** The S§7 design starts runs that go from a task to a PR. Real work has gates before that:
   1. A task first produces a design.
   2. The design gets cold reviews and scores.
   3. The owner reads it, comments, asks for changes or approves it.
   4. The approved design's implementation plan splits the work into subtasks.
   5. Each subtask runs to a reviewed PR. A subtask can also send the work back for rework or a design change.

   None of this can be seen or steered from the page.

Decided 2026-12-15:
- A design is markdown in a PR (`docs/designs/<slug>.md`). Comments from the page become GitHub review comments on that PR.
- The session view is a full interactive terminal.
- Subtasks are child work items in the tracker.

## 2. Non-goals

- **Merging.** Switchyard never merges a PR, never approves one on GitHub, and never sets Done (S§1).
- **Editing.** No editor for designs in the page. Changes come from an agent revision or from the owner's own commits.
- **Interactive sessions.** No terminal for sessions started interactively in the owner's own terminal. Claude Code cannot attach to them (section 4.1).

## 3. Decisions

| # | Decision | Why |
|---|---|---|
| W1 | The terminal is `claude attach <id>` run in a PTY that Switchyard owns. It is streamed over a WebSocket and drawn with xterm.js, vendored as one file. | Claude Code's own attach gives the exact screen and input. Spike 2026-12-15 (Claude Code 2.1.347): the PTY carried the screen (3.6 KB on attach), typed text reached the session and got an answer, and the session kept running after detach. Versions and MIT licences of `@xterm/xterm` 6.0.0 and `@xterm/addon-fit` 0.11.0 are from the npm registry's `latest` entries, read 2026-12-15. |
| W2 | Interactive sessions get a read-only live transcript instead, read from `~/.claude/projects/<cwd slug>/<sessionId>.jsonl`. | `claude attach` takes only background sessions ("Open the background session in this terminal", `claude attach --help`). That transcript path exists for this session's own id (observed 2026-12-15). Its format is not a documented interface [U]. |
| W3 | Ask becomes a docked panel with a conversation that persists. Its stream reports tool calls with arguments, a short result, and errors. | The answer currently lives in the task drawer and is lost when the drawer closes. |
| W4 | A workflow is data: per task kind, an ordered list of phases (`design`, `implement`), each with its own pipeline (S§6.2 `Pipeline`) and the gate that ends it. | Declarative Before Imperative. A kind without a design phase is S§7's current run. |
| W5 | Every gate is the owner's action on the page or a cold review. No agent output passes a gate. Switchyard computes transitions from stage outcomes and records each with its actor. | Laws: human gates; "Autonomy ends at the PR". |
| W6 | Design approval is recorded as a comment on the design PR and the ticket, plus a store row bound to the PR's head commit. It is not a GitHub approval. | The PR is opened with the owner's `gh` login, and GitHub does not let an author approve their own PR [U]. |
| W7 | Review scores are declared as a rubric in config. Review stages must print one score line per dimension, which Switchyard parses and stores. Scores inform the owner but gate nothing. | The laws require cold reviews but define no scores. The owner asked for over-engineering and quality scores. Making them a gate would need thresholds that no data supports yet. |
| W8 | The implementation plan is not a phase of its own: it is part of the design, a fenced `switchyard-plan` JSON block in the design doc. On approval, Switchyard creates one child work item per entry through the tracker adapter. | The plan is reviewed with the design, in the same file. The children are then visible in the tracker. |
| W9 | Comments and approvals live on GitHub and in the tracker. The store keeps only workflow state, transitions and parsed review scores. | One owner per fact (S D5). |
| W10 | Observability ships before delivery. Order: P2s (activity line), P2t (task view), P2k (tracker states), P2c (runs, with the Running panel), P2d and P2e, and P2b (Ask panel) last (section 7). | Everything used to watch and control agents comes before Switchyard delivers any task work (owner decision 2026-12-15). A plain P2c run (task to PR) needs neither the design review nor the flow chart. |
| W11 | A session row shows what the session is doing, taken from the last entry of its transcript by a fixed table, with no model call (section 4.5). Sessions the owner starts show no phase label (investigating, designing, ...). | `claude agents` gives only `status` (busy, waiting, idle) and `state` (working, blocked, done, failed, stopped), checked 2026-12-15. No source gives a phase exactly; a cheap model would cost tokens and can be wrong. Owner decision 2026-12-15: no label. |
| W12 | The task view is read-only and joins what is already known about one task: its children in the tracker, its open PRs and its sessions, matched by the task key (section 5A). | The owner follows one task across the tracker, GitHub and sessions without three tabs. It leaves room for P2c's runs, P2d's design review and P2e's flow view. |
| W13 | Switchyard knows a tracker's workflow states by name and by category, per project. The tracker command reports them (`states`), and the Tasks panel shows one group per state, in the tracker's order. Categories are five: `backlog`, `unstarted`, `started`, `completed`, `cancelled`. No code outside an adapter names a state of a particular tracker. | Plane projects define their own states (owner, 2026-12-15: they differ per project), and other trackers (GitHub Issues, ...) must plug in the same way. The three abstract states of S§6.3 (ready, in_progress, in_review) hid every other state. |

## 4. Live session terminal

### 4.1 Which sessions

| Session | View | Source |
|---|---|---|
| Background, process alive | Interactive terminal | `claude attach <id>` in a PTY |
| Background, process gone | Read-only transcript | the session's JSONL |
| Interactive (owner's own terminal) | Read-only live transcript | the session's JSONL |
| Switchyard stage (`claude -p`, P2) | Read-only live stream | the stage log `state_dir/logs/<run>/<seq>.jsonl` (S§6.4) |

Transcripts are served by `GET /api/sessions/<session id>/transcript[?since=<byte offset>]`. Interactive sessions have no `id`, so this endpoint takes the `sessionId`, and only one that is in the current list (as for logs, S§9.1).
- **File.** Found as `~/.claude/projects/*/<sessionId>.jsonl`, by the session id from `claude agents`, so the directory name is not rebuilt from the cwd. A listed session with no file gets 404: seen 2026-12-15 for an old interactive session that `claude agents` still lists.
- **Response.** `{id, messages, next, truncated}`. `messages` come from the complete lines after the offset. A line still being written waits for the next request, and `next` is the offset to ask for then.
- **First read.** Without `since`, only the last 2 MB are read (`truncated` is then true), because transcripts reach 60 MB (observed 2026-12-15).
- **Messages.** `user` and `assistant` text, notes, tool calls (name, `id` and input, cut to 300 characters) and tool results (`tool_use_id`, the error flag, and the result cut to 300 characters). Thinking blocks, subagent lines (`isSidechain`) and bookkeeping lines are not shown.
- **Notes.** A `user` line is not always the person's. Claude Code also writes task notifications, messages from other sessions, summaries after compaction, slash commands and reminders as `user` lines. The driver marks these as notes with a label, from a table (`NOTE_KINDS` in `drivers/claude.py`) checked in order:

  | Test on the record | Label |
  |---|---|
  | `isCompactSummary` | summary |
  | `origin.kind` is `task-notification` | task |
  | `origin.kind` is `peer` | agent |
  | text starts with `<command-name>` or `<local-command-` | command |
  | text starts with `[Request interrupted` | interrupt |
  | any other `origin.kind` than `human`, or `isMeta` | system |

  A line none of them match is the person's. Older versions and `claude -p` prompts write no `origin`, so the person is the default (survey of local transcripts, Claude Code 2.1.307 to 2.1.347; fixture `tests/fixtures/claude-notes.jsonl`).

The page suggests starting hand sessions with `claude --bg` when the owner wants to drive them from the page.

### 4.2 Server

- **Endpoint.** `GET /api/sessions/<id>/term` upgrades to a WebSocket (RFC 6455). The handshake is done in the standard library: SHA-1 and base64 of the key with the RFC's GUID; text and binary frames; ping and close.
  - `<id>` must be the `id` of a live background session in the current list, as for logs (S§9.1).
  - The `Host` and `Origin` checks of S§9.2 apply to the upgrade request. Browsers send `Origin` on WebSocket upgrades. As for POSTs, a request with no `Origin` passes this check; it still needs the token.
- **Token.** The same token as every other API call (the `X-Switchyard-Token` value of S§9.2). The browser WebSocket API cannot set headers, so the first client message must be the token, within 5 seconds. Otherwise the server closes the socket with close code 4401 and starts no PTY.
- **Rejected upgrades.** These are answered with an HTTP status and no upgrade:
  - a wrong `Host` or `Origin`: 403;
  - a request that is not a version 13 upgrade: 400;
  - an id that is not a live background session: 404;
  - `max_open` terminals already open: 429. RFC 6455 section 4.1 requires browser clients to send `Origin` with the upgrade request.
- **PTY.**
  - Started with `pty.fork()` and `TERM=xterm-256color`, the S§7.2 allow-list environment, and `claude attach <id>`.
  - Bytes from the PTY go out as binary messages.
  - From the client, text messages are control messages and binary messages are input bytes. The first text message is the token; after it, the only control message is `{"resize":[cols,rows]}` (each 1 to 999), which becomes `TIOCSWINSZ`. Anything else closes the socket with 1002.
  - A message over 64 KiB closes the socket with 1009.
  - When `claude attach` exits, the socket closes with 1000.
- **One viewer per session.** A second connection takes over, and the first gets close code 4409.
- **Detach.**
  - Closing the page, or the Detach button, sends SIGHUP to the PTY's process group. The session keeps running, as in the spike. A `claude attach` still running 5 seconds later gets SIGKILL, and the log says so.
  - A Stop button calls `POST /api/sessions/<id>/stop` (`claude stop <id>`). S§9.1 lists this endpoint, but it was not built before P2a, so P2a builds it. It is page only: the MCP tool `stop_session` stays with the other action tools (S§9.5).
- **Limit.** At most 4 open terminals, configured as `[term] max_open`.

### 4.3 Page

- **Windows.** A session line has Open, which opens a window for that session. Several can be open at once, one per session (keyed by `sessionId`, so a session that starts or stops running keeps its one window); opening a session again brings its window back.
  - A window moves by its title bar and resizes by its bottom-right corner, down to 360 × 200 px. While a window moves or resizes, the frames on the page ignore the pointer, so a drag over a terminal is not lost to it.
  - Minimize hides the window and puts a tab for it in a dock along the bottom of the screen; the tab restores it. A minimized window keeps its size and stays loaded (`visibility: hidden`), so a terminal keeps its connection and its PTY size.
  - The window in front is the one last clicked, a terminal included (the page listens for clicks in the terminal's same-origin frame). The drawer opens in front of every window; the dock is always on top.
  - A window keeps at least 80 px of its title bar on screen, when dragged and when the browser window shrinks.
  - Boxes are set from script (CSSOM), which `default-src 'self'` allows; the page has no inline styles.
- **Terminal.** The window shows xterm.js 6.0.0 (`@xterm/xterm`, MIT) and its fit addon 0.11.0 (`@xterm/addon-fit`, MIT), both vendored under `switchyard/static/vendor/` with their licence files. It has Stop session, Minimize and Detach.
- **Transcripts.** Newest last, following the file. Each message is a band shaded by who wrote it: yours tinted with the rail colour, Claude's on the panel with a green rule, tool calls on a band of their own, notes dashed and folded to their label and title (a task notification's summary, a command's name, the first line of another session's report, else the first line). Opened, a note shows its text as Markdown, without lines that hold only a wrapping tag (`<agent-message …>`).
  - Your messages and Claude's render as Markdown by `static/md.js`. It builds DOM nodes with `createElement` and text nodes, never HTML strings, so text quoted from a web page or file cannot add markup; links open only for `http(s)`. It covers headings, paragraphs, nested lists, fenced code, block quotes, tables and rules, and in a line code spans, bold, italic, strikethrough, links and bare `http(s)` URLs (sentence punctuation after a URL is not part of it). Anything else stays text. Written for Switchyard rather than vendored: a vendored renderer returns HTML and would need a sanitizer as well.
  - Each tool call is folded to one line (tool name and arguments, cut to the line). Its result is added inside the fold when it arrives, matched by `tool_use_id`, and marks the line ok or failed. A result whose call came before the first line read (a transcript's first read starts 2 MB from the end) gets a fold of its own named "result". Opening the fold shows the whole input and the result.
  - Two or more tool calls in a row fold into one line: how many, which tools (with counts), and ok, or how many failed once every result is in. Opened, it lists the calls, each still folded. A call that arrives while the window is open joins the group before it.
- **Separate terminal page.** The terminal is its own page, `GET /term/<id>`, shown in an `<iframe>` inside the overlay. Spike 2026-12-15 (Chromium, xterm.js 6.0.0): under `default-src 'self'`, xterm.js's 8 injected `<style>` elements were blocked (`style-src-elem`), so text rendered without colours or theme; xterm.js has no nonce option. With `style-src 'self' 'unsafe-inline'` there were no violations and colours rendered.
  - The terminal page's CSP is `default-src 'self'; style-src 'self' 'unsafe-inline'`. Scripts stay `'self'` only.
  - The dashboard page keeps `default-src 'self'` unchanged.
- **WebSocket under `'self'`.** In the same spike, `ws://127.0.0.1:<port>/…` connected and echoed under `default-src 'self'` in Chromium. Other browsers are [U].

### 4.4 Data

No store tables. Open terminals are in memory, as `{id: Viewer}`, where a `Viewer` holds the socket, the PTY's pid and file descriptor, and a lock for writes to the socket (`switchyard/term.py`).

### 4.5 Activity line

Every live session row (S§7.6: `status` present) shows one line of what the session is doing. Sessions that are not live show none, since they do nothing.

- **Source.** The driver's `activity(session, tail)` (`drivers/claude.py`) reads the last 64 KiB of the session's transcript (found as in 4.1) from byte offset `max(0, size − 64 KiB)`, drops everything up to the first newline unless the offset is 0, and takes the last message of the complete lines (an incomplete trailing line is skipped, as in `read_transcript`). The tool name and input are read from the raw `tool_use` block, not from the transcript message, whose `text` is the input as JSON cut to 300 characters. A single line can be larger than the window (a big tool result): when the window holds no complete line, it doubles, up to 4 MiB, and if still none the entry is null. Subagent lines are already excluded. The collector adds the result as `activity` (a string or null) to each live entry of `hand_sessions`, on its existing 10-second refresh. When a message holds several tool calls, the last decides. Cost: one file read of at most 4 MiB (64 KiB in the usual case) per live session per refresh, and no model call.
- **Table.** The first row that matches gives the text. Text is cut to 80 characters. The 64 KiB, 4 MiB, 80 and 40 character limits are chosen, not measured. `activity` is a key of the collector's dict for each session, not a field of `HandSession`.

  | Test | Activity |
  |---|---|
  | the session's `waiting_for` is set | `waiting for you: <waiting_for>` |
  | `status` is `waiting` | `waiting for you` |
  | last message is a tool call `Edit` or `Write` with a non-empty `input.file_path` | `editing <base name of input.file_path>` (a path with no base name, such as `/`, counts as missing) |
  | last message is a tool call `Read` with a non-empty `input.file_path` | `reading <base name of input.file_path>` |
  | last message is a tool call `Bash` with a non-empty `input.command` | `running <first non-blank line of input.command, trimmed, cut to 40 characters including the ellipsis>` |
  | last message is a tool call `Agent` | `waiting for a subagent` |
  | last message is any other tool call, or one of the above whose key is missing or empty | `using <tool name>` |
  | last message is a tool result, or a message of the person's or a note | `thinking` |
  | last message is Claude's text, `status` `idle` | `waiting for your answer` |
  | last message is Claude's text, otherwise | `writing` |
  | no transcript, or no message in the tail | no line |

  Tool names and input keys are those seen in local transcripts on 2026-12-15 (`Bash` with `command`, `Read`, `Write` and `Edit` with `file_path`, `Agent`); the format is not a documented interface [U], so the table lives in the driver and is tested against recorded lines.
- **Page.** The text shows under the session's name in its row, as text content, never markup.
- **Runs.** A run Switchyard starts (P2c-3) shows its pipeline phase and stage from the run record, as its Running panel line, not from this table.
- **No phase label.** For a session the owner starts, the row shows no phase. Decided 2026-12-15 (W11).

## 5. Ask panel

- **Place.** A panel docked on the right, full height, toggled from the header and kept open across refreshes. It is a 360 px column at 1440 px wide or more, and an overlay below that.
- **Conversation.**
  - The conversation id and messages are kept in `localStorage`. New starts a new conversation.
  - Closing the panel only hides it, and the answer keeps arriving. Stop stops it.
  - A refresh or a closed tab ends the request, and the server then stops `claude` (S§9.5). Text received so far is in `localStorage`, so the page shows it marked as interrupted. The conversation id is kept, so a follow-up continues the session.
- **Stream.** `ask.events` (S§9.5) adds one event per tool result: `{"type":"tool_result","name","ok","summary"}`, where `summary` is at most 200 characters.
  - The `tool` event gains `input`, the tool's arguments.
  - The page shows each tool call as one line (name, arguments, ok or error) that expands to the summary.
  - Errors, including the usage gate's 429 and 409 for a running Ask, show inline with their message.
- **Proposed actions.** Until this panel exists (P2b), actions proposed by Ask's action tools appear at the top of Needs you (S§9.5). The panel adds cards with Confirm and Cancel, the same pending actions.

## 5A. Task view

A read-only page for one task. It shows the task, its child tasks in the tracker, and the open PRs and live or ended sessions that belong to it. It changes nothing: no button on it starts, stops or sets anything that the rest of the page does not already do.

### 5A.1 Matching

A PR or session belongs to a task when the task's key (`Task.key`, for example `SWYD-13`) appears in the PR's branch (`PullRequest.branch`) or title (`PullRequest.title`, where the repository's convention puts the key, as in `[SWYD-16]`), or in the session's `name`, compared case-insensitively, with no letter, digit or `_` immediately before or after it (so `SWYD-1` matches `agent/SWYD-1-ab12cd34` and `SWYD-1 fix the list`, not `SWYD-13`, `XSWYD-1` or `SWYD-1_2`). Only the task's own project is searched: PRs of that project's repository, and sessions grouped under that project (S§7.6). A PR or session that carries no key is not matched; the page does not guess.

Runs Switchyard starts (P2c-3) match by their run record (`runs.task_ref`, S§6.4), not by name, and are added to the response then. Until P2c the response has no `runs`.

### 5A.2 Endpoint

`GET /api/tasks/<project>/<ref>/view` answers:

```json
{
  "task":     {"ref": "...", "key": "SWYD-13", "title": "...", "url": "...", "state": "...", "kind": null,
               "brief": "...", "criteria": ["..."], "plan_approved": false, "category": "unstarted"},
  "children": [{"ref": "...", "key": "SWYD-15", "title": "...", "url": "...", "state": "...", "kind": null,
                "brief": "", "criteria": [], "plan_approved": false, "category": "started"}],
  "children_error": null,
  "prs_error": null,
  "prs":      [{"number": 9, "title": "...", "url": "...", "branch": "agent/SWYD-13-ab12cd34", "draft": false,
                "review": "", "checks": "...", "updated_at": "..."}],
  "sessions": [{"agent": "claude", "project": "...", "cwd": "...", "session_id": "...", "id": "...", "kind": "background", "name": "SWYD-13 ...", "state": "working",
                "status": "busy", "waiting_for": null, "started_at": 0, "activity": "editing app.js"}]
}
```

- `task` and `children` come from the tracker (`fetch`, and `list_children` of 5A.3). `prs` and `sessions` come from the collector's last read (the `prs` source, 60 s, and the `hand_sessions` source, 10 s), filtered by 5A.1. The endpoint starts no `gh` or `claude` process.
- **Errors.** An unknown `<project>`: 404. A failing `fetch`: 502 with the adapter's message (as `GET /api/tasks/<project>/<ref>`). A failing `list_children`, including an adapter that does not know the op: 200 with `children` null and `children_error` set to the message, so the rest still shows.
- **Cache.** (30 seconds: chosen, not measured.) The tracker part (`task`, `children`, `children_error`) is cached in memory for 30 seconds per `(project, ref)`. The page asks again on every `state` event, so an open view makes at most one `fetch` and one `list_children` per 30 seconds. For Plane each op first reads the project context (3 requests, S§6.3) and then the item or list, so about 8 requests per 30 seconds, inside the 60 a minute shared with the owner's other tools. Counted from the adapter, not measured.
- **PR source error.** When the `prs` source failed for the project, `prs` is empty and `prs_error` holds the message, which the page shows in place of the list.
- **One read at a time.** Requests for the same `(project, ref)` wait for one tracker read, then use its cache entry.
- **Cache details.** A failed `fetch` or `list_children` is not cached; when only `list_children` fails, the `fetch` result stays cached for its 30 seconds, so the failing call alone is asked again. Any Switchyard action that changes the task (from P2c: `set_state`, comment) drops its `(project, ref)` entry.
- **Links.** The page links a `url` of `task`, `children` or `prs` only when it starts with `http://` or `https://`; otherwise it shows the text unlinked.
- **Limits.** `prs` holds open PRs only, at most 100 per repository (`githost.open_prs`: `--state open --limit 100`), so a merged PR drops out of the view and a PR beyond the 100th is missed. Child states are the tracker's own state names.

### 5A.3 Tracker protocol (S§6.3, addition)

| `op` | request | response |
|---|---|---|
| `list_children` | `project`, `ref` | `{"tasks": [Task, ...]}` |

This is the same op as in 6.5; the task view slice adds it first, and P2e adds `marker` to each entry. The Plane adapter implements it; so do the fake tracker commands of the tests (section 8). The `local` tracker of S§6.3 does not exist yet, and this slice does not build it. The Plane adapter refuses a `project` or `ref` that is not a Plane id, like its other ops. It lists the project's work items whose `parent` is the task [U: how the REST API v1 filters by parent].

### 5A.4 Page

- **Open.** A "Task view" button in the task drawer (S§8). The view takes the place of the panels under the header, with a Back button. Its address is `/?task=<project>/<ref>` (each part percent-encoded), so a refresh returns to it. It is a query, not a fragment: `start()` and the `hashchange` handler in `static/app.js` take any non-empty fragment for the token (S§9.2). Both keep `location.search` when they clear the token from the address bar. The server serves `/` for any query (static routes match the path only).
- **Layout.** Task title, key (linked when the adapter gives a URL) and state; its brief and criteria; then three lists: Children (key, title, state; each key opens that task's own view), PRs (number, title, draft or open, checks, review decision; linked), Sessions (the session row of the Sessions panel, with its activity line and Open).
- **Empty lists** say so ("No child tasks.", "No open PRs.", "No sessions."). `children_error` shows in place of the Children list.
- **Later slices.** P2c-4 adds Runs; P2d adds the design and its review link; P2e adds the flow chart (6.7). Each is a section of this page.

## 5B. Tracker states

Replaces the abstract task states of S§6.3 (`ready`, `in_progress`, `in_review`) everywhere. Dispatch finds ready tasks with `list` (`categories` `backlog` and `unstarted`) and `is_ready` (5B.2); `set_state` takes the project's configured state names (5B.3). This section supersedes S§6.3's `list` and `set_state`, S§7.1 step 3, S§8's task list and S§12 P1 AC2 ("refuses any state outside in_progress and in_review"); S is not edited.

### 5B.1 Model

```python
StateCategory = Literal["backlog", "unstarted", "started", "completed", "cancelled"]

@dataclass(frozen=True)
class TrackerState:        # one workflow state of one tracker project
    name: str              # the tracker's own name, e.g. "Blocked/In Review"
    category: StateCategory
```

`Task` gains `category: StateCategory` and `parent_ref: str | None` (the ref of the task's parent; the Plane adapter reads the work item's `parent` [U: v1 items carry it, section 9]); `Task.state` stays the tracker's state name. Every op that returns a Task (`fetch`, `list`, `list_children`) returns `category`, and the Task objects of 5A.2 carry it. A tracker state whose category is not one of the five (Plane's triage state, if a listing ever returns it [U]) makes the adapter fail with a message naming it, not guess. The categories are Plane's five state groups (Plane's adapter already reads each state's `group`; that these are all five Plane has is [U]). An adapter for a tracker with fewer states maps into them: a tracker with only open and closed maps open to `unstarted`, closed to `completed`, and `cancelled` when it can tell [U: GitHub Issues' open and closed states and its close reasons, from GitHub's docs, before that adapter].

### 5B.2 Tracker protocol (S§6.3, changes)

| `op` | request | response |
|---|---|---|
| `states` (new) | `project` | `{"states": [TrackerState, ...]}` in the tracker's own order for that project |
| `list` (changed) | `project`, `categories` (non-empty list of `StateCategory`), optional `limit` (a positive integer: only the newest `limit` tasks by update time [U: `updated_at` on Plane work items, not read by the adapter yet]) | `{"tasks": [Task, ...], "states": [TrackerState, ...]}`, flat, each task with `state` and `category`; `states` as the `states` op returns them, so one read of the project serves both (S§6.3's 60 requests a minute); tasks without `brief` and `criteria` if the tracker makes them expensive |

- The old `list` request (`states`: ready, in_progress, in_review) is removed. Readiness is no longer an adapter state: a task is ready when `plan_approved` is true and its `category` is `backlog` or `unstarted` (`is_ready(task)`, `switchyard/tracker.py`). `plan_approved` is still the tracker's own mark (Plane: the `agent-ready` label).
- The Plane adapter reads the project's states (`/states/`: name, group and sequence [U: `sequence` in the REST response, see section 9]) and returns them in sequence order. It pages the project's items once per `list`, as now.

### 5B.3 What Switchyard sets

Switchyard sets only two states, from P2c: when it starts work, and when a run ends (S§7.4; for a `pr` pipeline that is when its PR is open). Their names are per project, in `switchyard.toml`:

```toml
[[projects]]
# ...
state_in_progress = "In Progress"        # the tracker's name for work started
state_in_review   = "Blocked/In Review"  # the tracker's name for a PR open
```

- Both default to unset. A P2c run whose project has the name unset skips that tracker update and logs it; it does not refuse to dispatch. `init` offers the project's `started`-category states to choose from when the tracker answers. The Plane adapter exits with an error naming the replacement key when `SWYD_PLANE_STATE_IN_PROGRESS` or `SWYD_PLANE_STATE_IN_REVIEW` is still set, so an old setup is never ignored silently. `doctor` fails for a project whose names are set and not among the tracker's `states`, or whose category is `completed` or `cancelled`. Those two environment variables of the Plane adapter are dropped.
- `set_state` (S§6.3) takes a `state` that is a tracker state name. The adapter refuses a name that is not among the project's states and any name whose category is `completed` or `cancelled`, so Switchyard still cannot send Done or closed (S§1). `tracker.set_state` checks the name against the project's `states` before it calls the adapter, so the guarantee does not rest on the adapter alone; S§6.4's `run_audit` treats a task in a `completed` category as the gate crossing S§6.4 names ("a Done task").

### 5B.4 Page and API

- **Size.** The `tasks` source already pages the whole project every 60 seconds (S§6.3), so the open tasks add no tracker request; they add payload, in proportion to the open tasks (not measured). The Closed fold's `limit` bounds closed ones only.
- `GET /api/state` carries, per project, `task_states` (the `states` result) next to `tasks`: a flat list of tasks, as `list` returns it for the open categories `backlog`, `unstarted` and `started`.
- The Tasks panel shows, per project, one group per state in `task_states` order, with its count, for the open categories. A project's states may differ from another's, so the groups are per project. A state with no tasks shows `None.`. The `agent-ready` mark stays a lamp on a task, not a group.
- The header's track keeps three stations: ready (`is_ready`); in progress (the tasks in the project's `state_in_progress`, or when it is unset, the tasks of category `started` that are not in `state_in_review`); in review (the tasks in `state_in_review`; with no name set, the station shows no count and says "not set").
- **Closed tasks** (`completed`, `cancelled`) are history, not work in flight. The panel shows a "Closed" fold per project that loads, when opened, the newest 50 (`list` with `limit`). Its count shows only once loaded. This is the one exception to the rule that nothing is hidden without a count (S§8).
- MCP `list_tasks` (S§9.5): its `state` argument takes a state name of the project, and a separate boolean `ready` selects `is_ready` tasks (a state may itself be named "Ready"). Its result is grouped by state name.

## 5C. Settings and secrets

Owner decision 2026-12-16: everything is configurable from the page, secrets included, and the design adapts to that. It replaces "the Plane adapter reads its token ... from the environment, never from Switchyard's config" (S§6.3) and "no secrets in the store or logs" (S§9.2), as set out below. Two parts, two slices: credentials first (P2m-1), because without them `switchyard serve` needs the right environment at launch, and the rest of the config after the Running panel (P2m-2).

**Threat model.** The API token is the owner's: whoever holds it can do what the page does, and a process of the owner's own OS user can read `state_dir` directly anyway. So "page only" below means "no MCP tool and no route the Ask model can reach", and `X-Switchyard-Origin: mcp` (sent by `switchyard mcp`, S§9.5) is a guard against the model path, not against a program that holds the token and leaves the header out. What the store protects: other OS users (0600), the API's answers, logs, the SQLite store, the Ask model and agent stages. An agent stage runs as the owner's user, so `deny_rules` also denies reading and editing `state_dir` (below).

### 5C.1 Credentials (P2m-1)

- **Declared in config.** A tracker table gains `env` (names of non-secret variables) and `secrets` (names of secret ones): `[trackers.plane] command = [...]`, `env = ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"]`, `secrets = ["PLANE_API_KEY"]`. Parse refuses: a name that does not match `[A-Z][A-Z0-9_]*` and begin with the table's id in capitals and `_` (`plane` allows only `PLANE_*`); a name in both lists; a name already declared by another table; and, whatever the prefix, `LD_*`, `DYLD_*`, `PYTHON*`, `SWITCHYARD_*`, `GIT_*`, `NODE_*`, `PERL*`, `RUBY*`, `JAVA_*`, `BASH_*`, `SSL_*`, `LC_*` and anything ending `_PROXY`, `_CA_BUNDLE` or `_CERT_FILE`. The prefix rule alone keeps `PATH`, `HOME`, `USER` and the like out (none starts with a table id and an underscore); the deny list closes the case of a table named like an interpreter. The Plane adapter is unchanged: it still reads `PLANE_*` from its environment. The declared names are guarded (5C.2).
- **How the config carries them.** `Config.trackers[id]` stays a tuple of strings for every caller and every merged test; it becomes a `Command(tuple)` subclass with `.env`, `.secrets` and `.state_dir` attributes, and equality with a plain tuple is unchanged. `tracker.run` reads them with `getattr`, so a bare tuple (a test's fake adapter) still works.
- **Stored in `state_dir/credentials.json`**, a JSON object name to string. `state_dir` is created 0700 and, when it exists with another mode and is owned by the user, set to 0700; otherwise, or when it is a symbolic link, the server refuses to store. `config.parse` resolves `state_dir` with `realpath` (so the agents' deny rule names the real path) and refuses a comma in it. Writes hold a thread lock and an `flock` on `credentials.json.lock` (a second `serve` is a second process) around read-modify-write, remove any stale `*.tmp` left by a crash, and go through a random-named temporary file (`O_EXCL`, mode 0600), `fsync` of the file and of the directory, and `rename`. The file is read again on each tracker call, so a change needs no restart; a read rejects the file as a whole (and the call fails with a clear message) if it is not an object of strings the environment can carry; a Save or Clear replaces such a file, which is how the page repairs it. A value is accepted only if it is a non-empty string without NUL or lone surrogates, at most 4096 bytes, and a secret of at least 8 characters; a non-secret value that carries a login in a URL (`user:token@host`) is refused, because non-secret values are shown on the page and not scrubbed. A write also drops names the config no longer declares. Only names declared in the config are accepted.
- **How an adapter gets them.** `tracker.run` starts the command with the server's environment plus the stored values of that tracker's own declared names only (never another tracker's); a stored value wins over an environment variable of the same name, because it is the owner's latest explicit action. The page shows each name's source (`stored`, `environment` or `unset`) and, for a name two projects share, one row. Agents never get these: a stage's environment stays the fixed allow-list of S§10, and `deny_rules` gains read and edit denials for `<state_dir>/**` (`endpoint`, `credentials.json`, `settings.json` and the store live there), with selftest attempts for a read and a write; the marker key already hashes `deny_rules`, so it goes stale until `selftest` runs. These are rules for Claude's file tools: a role's Bash allow list (`git diff --no-index` can read any path) is the S§10 known limit of an agent that runs as the owner's user, and the selftest does not try it.
- **Scrubbing.** `tracker.run` scrubs before it builds any `TrackerError` or writes any log line: the whole stderr and stdout text first, then truncation. It replaces every declared secret's value, as the adapter was given it in that very call (so a change made meanwhile cannot hide the old value), from any source (stored or environment), in its raw, URL-quoted (`%20` and `+` styles, either case of the hex) and JSON-escaped forms, with `***`; a value shorter than 8 characters (possible only from the environment) is left alone, since replacing it would destroy every message; other encodings (base64, a reversed string) are not covered and the design does not claim them. Because the message is built there, the scrubbed text is what reaches the `tracker_error` event, `/api/state` errors, the SSE stream, a 502 body and the Ask model.
- **API** (every route, GET included, refuses a cross Origin and a request with `X-Switchyard-Origin: mcp` with 403 before the pending-action rule of S§9.5 can apply; `switchyard mcp` sends that header on every request; there is no MCP tool for settings). `GET /api/credentials` lists each declared name with `secret`, `trackers`, `source` and, for a non-secret stored value only, `value`; a secret's value is never returned. `POST /api/credentials` `{name, value}` sets one; `POST /api/credentials/<name>/clear` removes it. `POST /api/credentials/check` `{tracker, project?}` runs the adapter's `states` for `project`, or for the first project that uses `tracker`; with none it answers 400 "no project uses this tracker: add one to the config". It returns `ok` or the scrubbed adapter error. A change logs the name only, and writes the event `settings_changed` (a kind added to S§6.4) when a store exists; the store exists only when pipelines are configured, so without one the log line is the record. No request body is logged on any path (the access log, a malformed-JSON 400). `handle_error` writes the exception's type and the file and line it was raised at, never its message or the source text.
- **Page.** A Settings view (the header's gear) with a Credentials section: one row per name, its source, a password-type field, Clear, and Check connection. The field is emptied after sending and nothing is kept in `localStorage`.
- **`doctor`** reads the names and their source in-process and prints no value; its test for "no credential file is read" narrows to Claude and Codex credential files (P1.7 AC3).

### 5C.2 Settings (P2m-2)

- **An overlay, not a rewrite.** The owner's `switchyard.toml` is never written (the standard library reads TOML but cannot write it, and a rewrite would drop the owner's comments). The page writes `state_dir/settings.json`, a JSON document in the shape of the config, which `config.load` merges over the file before `config.parse`. Rules: tables merge key by key; `projects` merges by `id` and `pipelines.<kind>.stages` by `name`; every other value, lists included (`command`, `worktree_setup`, role lists), replaces. An element with a new key is appended after the file's elements; `{"id": "x", "_remove": true}` (or `name`) removes one; an element without its key, or two with the same key, is a `ConfigError`. `null` removes a key; for a key that has a default the default applies again, and for a required key `parse` fails and the save is refused. `server` is file-only: it holds `state_dir`, where the overlay is found. The page shows per value whether it comes from the file or the overlay, and "back to the file's value" (a guarded change when the value is guarded).
- **Validation.** The merged result goes through `config.parse`; a `ConfigError` is shown as written and nothing is saved. The write is atomic and mode 0600, as in 5C.1.
- **Guarded fields.** Free is an explicit list: `usage`, `limits`, `ask`, `term`, a project's `tracker_project`, `state_in_progress`, `state_in_review` and `default_kind`. Everything else is guarded, including: every `command`; `roles`, `extra_allow`, `guard_plugin`, `plugins`; `worktree_setup`, `worktree_dir`, `branch`; a project's `repo`, `default_branch`, `tracker`, `author` and `auto_dispatch`; `laws`; the declared credential names; all of `pipelines`; and any removal of a table, project or stage.
- **Confirmation.** A save that changes a guarded field first answers 409 with the guarded paths, their old and new values and a `digest` (SHA-256 of that canonical list); the page shows them and sends the save again with `confirm: <digest>`. A static `true` would be no confirmation. Under the threat model above this makes the page show the change before it is made; it is not a defence against a program that holds the token.
- **What the marker covers.** The selftest marker hashes the role allow and deny lists, per-project `extra_allow`, the guard plugin, `plugins`, the caps and the roles pipelines use (S§10). A guarded change to one of those makes dispatch refuse until `switchyard selftest` passes again, and the page says so. A guarded change outside that set (a `command`, `worktree_setup`, `repo`, `auto_dispatch`, a stage's prompt) leaves the marker current: only the confirmation guards it. `selftest` itself checks the fixed forbidden set (S§10), not every loosening: an allow list gaining `Bash(rm:*)` passes it. The page states both limits.
- **Applying.** A saved overlay applies on restart; between save and restart the server runs the old config, and its marker stays current for it. `POST /api/restart` (page only) is refused with port 0 (the new process would get another port) and while any run is active or setting up (`worktree_setup` runs inside an active run). It sets a `restarting` flag that makes `dispatch`, `answer`, Ask and terminal opens refuse, re-checks for active runs under the runner's start lock, finishes the HTTP response, calls `Runner.shutdown()` and closes terminals, flushes stdout and stderr, then the main thread runs `os.execv(sys.executable, sys.orig_argv)`: the same interpreter, flags and arguments, the same pid and environment. Python's descriptors are non-inheritable (PEP 446), so the listening socket, event streams and SQLite handle close; stage process groups are not in play because none is active. A run waiting for an answer holds no process and is left alone by `Runner.recover()` in the new process. The page's event stream retries and finds the server. The endpoint file's temporary names are random (5C.1), so a stale one cannot stop the start.
- **Page.** A Settings section per config table, a field per value with its type and source, Save, and Save and restart.

## 5D. Unattended dispatch (P3)

Owner decision 2026-12-17: P3 is built next, before P2d and P2e, once the first real run (P2c-4 AC5) has been done by hand (this is an exception to "each phase starts when the owner accepts the previous one", S§12). What P3 adds is a scheduler and the pilot measures. Most of what S§12 lists for P3 exists since P2c-3: `limits.max_parallel` and `max_parallel_per_agent`, the usage gate before every stage with its unknown-reading rule (D11), and `dispatch_refused` events naming the gate. The scheduler is a caller that is not the owner's click, so every gate that holds for an owner-started run must hold for a run nobody is watching.

### 5D.1 Changes to existing code

- `Runner.dispatch(project_id, task_ref, wait=False, trigger="owner", quiet=False)`. `trigger` (`"owner"` or `"auto"`) is written into the `run_started` event and shown in the run detail; the delegation record in the PR body says "started by the scheduler" when it is `auto`. A pending action's Confirm and the page's Run button are `owner`. With `quiet=True` a refusal is returned and no `dispatch_refused` event is written (the scheduler decides, 5D.2); the owner's click is never quiet.
- The runner exposes `slots_used()`: the runs in `Runner.active`, the set `gate_start` counts (a run waiting for an answer holds none).
- Config: `[limits]` gains `max_unreviewed` and `max_auto_runs_per_day` (5D.5). A project with `auto_dispatch = true` must name `state_in_progress` and `state_in_review`: without them an unattended run is invisible in the tracker, and the config is refused at start.
- `githost.prs_of_branch` asks for `number,state,mergedAt,closedAt` (`gh pr list --json closedAt` exists). Fake `gh` in the tests returns them.
- New event kind `pr_closed {state, at}`; `owner_action` also records `pause auto-dispatch`, `resume auto-dispatch` (no `run_id`); `run_started` carries `trigger`. S§6.4's list and `store.EVENT_KINDS` are updated with the code.

### 5D.2 The scheduler

One `Scheduler` in `switchyard/scheduler.py` with a thread that calls `tick(now)` every 60 seconds (S§7.1 step 1; the clock is a parameter, as in `Pending`). It starts in `serve()` whenever runs are configured. A tick has two duties:

1. **Observe** (always, not paused): the PR observer of 5D.4.
2. **Dispatch** (only for projects with `auto_dispatch = true`, and only while not paused): the rest of this section. A project's `auto_dispatch` and the removal of a project are read from the config the server started with; a settings change applies at restart (5C.2), and until then the owner uses Pause.

**Candidates.** The tasks of the collector's last read whose `ready` flag is set (`is_ready`, 5B.2); the scheduler's read passes no `limit`, so none is cut off. The list may be 60 seconds old, so `dispatch` fetches the task again and checks every gate itself. A candidate must also pass the scheduler's own filters, which are only these: the **loop guard**, the **backlog gate**, the **daily cap** and the **pause**.

**Loop guard (once per entry into the ready state).** The scheduler uses no tracker timestamp. A task that has a run is not a candidate until the scheduler has seen it not ready after that run's end: when a tick finds a task with an ended run not ready (it is in review, done or such), it writes `task_rearmed {run}` once for that run; the task is a candidate again only if its latest run has a `task_rearmed` event or it has no run. After a run Switchyard sets `in_review` before it ends the run, so the normal cycle is: run, in review, tick sees it not ready (rearmed), owner moves it back to ready, a later tick starts it. If the state write failed or `state_in_review` is not set, the task stays ready, is never seen not ready, and is never started again by the scheduler: a stall, not a loop, and the page says "ran at <time>; the scheduler waits until the task has left the ready state and come back". If the owner moves a task out and back within one collector read (about a minute), the scheduler misses it; the same message shows and the owner's Run click starts it. Both failures are in the safe direction, and neither depends on `updated_at`, which `Task` does not carry and the `local` adapter never moves.

**Per tick.** (a) Stop at once when the pause flag is set, `Server.restarting` or `Runner.restarting` is set, or `Scheduler.stop()` was called. (b) Free slots = `max_parallel` minus `slots_used()`; none, nothing is attempted. (c) Candidates are ordered least recently attempted first (a task never attempted first), then in the order of the collector's list, and at most 5 are attempted per tick, so a few stuck tasks cannot starve the others and a tracker outage costs at most 5 reads a minute. (d) For each attempt, under `Scheduler.lock`, the pause flag is read again and `dispatch(..., trigger="auto", quiet=True)` is called; the Pause handler takes the same lock, so once the Pause request has answered no further run is started. (e) A tick ends when the slots are used up.

**What a refusal does**, by the scope of its gate (the gate names are those of `Runner.dispatch`):

| Gate | Scope | The tick |
|---|---|---|
| `is_ready` (including a tracker read failure), `pipeline`, `criteria`, `claim` | the task | skips the task |
| `project`, `selftest`, `hooks_path`, `fetch` | the project | skips the project for this tick |
| `usage`, `concurrency` | the author agent | skips every project of that author for this tick |
| `restarting`, `start`, a gate not in this table | the server | ends the tick, records nothing |

The scheduler's own filters (loop guard, backlog, daily cap) skip the task or the project the same way. Refusals are recorded as `dispatch_refused` events **when the gate of a task changes**, not when the message does (a usage message carries percentages that change every minute): the scheduler remembers the last gate per task in memory and writes an event for a task when it is first refused or the gate differs, with the current message. A project-level refusal (`backlog`, `daily`) has `task_ref: null`. The memory is lost at restart (one more event). The messages, current each tick, go to `/api/state` (5D.3), not to the store.

**Failure handling.** A tick catches an exception per candidate and per duty, logs it, keeps it as `last_error` in the state, and the thread goes on; the next tick runs. `Scheduler.stop()` sets a flag and joins the thread with a 5-second bound; `serve()` calls it before `Runner.shutdown()`, including on the path of `exec_self`. A tick in flight at that moment starts nothing more (it checks the flag under `Scheduler.lock` before each dispatch, and `gate_start` refuses under the runner's lock when `Runner.restarting` is set).

**Gates it leaves to `dispatch`.** Whatever P2d and P2e add (a design PR merged, a dependency's PR merged) is a gate in `dispatch`, never in the scheduler; a kind without a pipeline is already refused by `pipeline`.

### 5D.3 Pause, state and the page

- `state_dir/scheduler.json` holds `{"paused": bool, "reason": str, "crossings_seen": int}`, written with the atomic 0600 writer of the settings. A missing, unreadable or malformed file, or a non-boolean `paused`, means paused. The initial state is paused, so switching `auto_dispatch` on (a guarded change) starts nothing until the owner presses Resume. The state persists across restarts, including after a crash or reboot: an unpaused scheduler resumes unattended starts without anyone present. That is what unattended means; an owner who does not want it leaves it paused or switches `auto_dispatch` off.
- **A gate crossing pauses it.** Each tick, before dispatching, the observer step looks at `run_audit` events beyond `crossings_seen`; if one has `crossing: true` the scheduler writes `paused: true` with the reason ("run <id> crossed a gate: …") and advances `crossings_seen`. Resume does not rewrite `crossings_seen`, so the same crossing does not pause it again.
- `POST /api/scheduler {paused}` is the page's only (403 for the MCP header or a cross Origin, 401 and 403 as every POST, 409 while `Server.restarting`); no MCP tool maps to it and it has no pending-action form, so a model cannot start unattended work. It writes the file and an `owner_action`.
- `/api/state` carries `scheduler`: `{enabled: [project ids], paused, reason, last_tick, last_error, observer_error, waiting: {"<project>/<ref>": {gate, message}}}`. The page shows an Auto lamp in the header (off, paused, running) with Pause or Resume, and on a ready task the reason the scheduler is not starting it.
- A restart (5C.2) is refused while a run is active, and an unattended scheduler keeps runs active; the refusal text then says "pause auto-dispatch first", and Pause plus waiting for the runs in flight is the way to restart.

### 5D.4 Reviews awaiting the owner and the PR observer

- **Awaiting the owner** counts: runs waiting for an answer, and runs that ended `review_ready` or `checks_failed` with a `pr_created` event, no `pr_closed` event, and an end less than 30 days ago. A run with no PR (a `report` pipeline, or no commits) is never counted: nothing of it waits for a merge.
- **Backlog gate.** The scheduler starts nothing while the count is at least `limits.max_unreviewed`; one project-level `dispatch_refused` names `backlog`. The owner's click is not held by it. Review capacity, not CPU, is the bottleneck (S§14.2, `max_parallel`).
- **Daily cap.** The scheduler starts nothing while `limits.max_auto_runs_per_day` runs with `trigger: "auto"` started in the last 24 hours (gate `daily`). The tasks the scheduler picks are chosen by whoever can mark a task ready; the cap bounds what an unwanted mark can cost.
- **Observer.** For each run counted above, in order of least recently observed and at most 10 per tick and once in 5 minutes per run: `gh pr list --head <branch> --state all --json number,state,mergedAt,closedAt`. When PRs exist and none is `OPEN`, the observer writes `pr_closed {state: MERGED or CLOSED, at}` once (a PR reopened later is not followed). A `GitHostError` leaves the run counted (the gate fails closed, since an unreadable PR may still wait), is shown as `observer_error` and written once as a `tracker_error` event until it clears.

### 5D.5 The pilot measures

S§12 P3 AC3. The run detail gains a Pilot block and the Running panel a total line:

| Measure | Source |
|---|---|
| outcome | the run row |
| turns and seconds per stage against the caps | the stage rows (shown since P2c-4) |
| trigger | `run_started` |
| owner interventions | the run's `owner_action` events (answer, stop, remove worktree) |
| owner review time | `pr_closed.at` minus the run's `ended_at`, observed (as coarse as the observer) |
| gate crossings | the run's `run_audit`, summed over all runs |

The total line reads "N runs, M review_ready, crossings: K", K in the failure colour when not 0.

### 5D.6 Configuration and trust

`[limits] max_unreviewed` (integer, default 3) and `max_auto_runs_per_day` (integer, default 6); both are the author's estimates, next to `max_parallel` in S§14.2, replaced by pilot data. 3 awaiting runs is one full parallel batch (2) and one more, so the gate binds when the owner is not keeping up, not when the runs merely overlap. `auto_dispatch` stays a per-project bool, default false, guarded.

The one human decision before an unattended run is the mark that makes a task `ready` (`plan_approved`, the Plane label `agent-ready`). Anyone or anything that can set it (Plane write access, a model with a Plane tool) starts an agent run within a minute while the scheduler is running. What stands between that and harm: `auto_dispatch` is off by default and guarded, the scheduler starts paused, the selftest marker and the guard apply to every run, usage ceilings, `max_parallel`, the backlog gate and the daily cap bound the volume, and a gate crossing pauses it.

### 5D.7 Mark done (the owner's click)

Agents and Switchyard's runs never set a closed state (the law "no Done by agents", 5B.3); after a merge the owner moves the ticket by hand. P3 gives the page a button for it, so that the click is the owner's and nothing else is needed:

- A task whose latest run has a `pr_created` event shows **Mark done** when the observer has written `pr_closed` with `state: MERGED` for that run and the task is not already in a `completed` or `cancelled` category.
- `POST /api/tasks/<project>/<ref>/done` is the page's only (403 for the MCP header or a cross Origin, 401 and 403 as every POST, 409 while restarting); no MCP tool maps to it and it has no pending-action form, so a model cannot reach it. It checks the merge again with `gh pr list --head <branch> --state all` at click time (the stored event can be old) and answers 409 when no PR of the branch is merged.
- The project names the state in `state_done` (a guarded setting, like `state_in_review`); without it the button is absent. `tracker.set_state` and the adapters keep refusing closed states, except for a request that carries `allow_closed: true`, which only this route sends; an adapter refuses a closed name without it as before.
- The route comments on the ticket ("Marked done by the owner: PR #n merged"), writes `owner_action {action: "mark done"}` and leaves the run as it was. It is not a gate crossing: the audit looks at runs, and the owner made the move.

### 5D.8 Not in P3

Quiet hours; priorities (the tracker's order is not read); an automatic retry of a run that failed (S§7.4: the owner moves the task back); raising `max_parallel` (needs the pilot data); following a reopened PR.

## 6. Task workflow

### 6.1 Shape

```
task ─► design ─► cold reviews ─► owner ─┬─ request changes ─► design (revision) ─► …
                    (scores)             └─ approve ─► children created ─► each child: run ─► PR
                                                                    child says "design change" ─► owner ─► design revision
```

### 6.2 Types (`switchyard/model.py`, additions)

```python
WorkflowState = Literal[
    "designing",        # design pipeline running (author, then cold reviews)
    "awaiting_owner",   # design PR open with reviews; owner gate
    "revising",         # owner requested changes; design pipeline running again on the same branch
    "approved",         # owner approved; creating children
    "implementing",     # children exist; at least one not review_ready
    "rework",           # a child run ended design_change; owner gate
    "ready",            # every child's run ended review_ready (all PRs await the owner)
    "stopped", "failed",
]
Actor = Literal["owner", "switchyard"]

@dataclass(frozen=True)
class Dimension:
    id: str                  # e.g. "scope"
    question: str            # shown to the reviewer and the owner
    high_means: str          # what 10 means, e.g. "smallest sufficient; nothing speculative"

@dataclass(frozen=True)
class Rubric:                # from [rubrics.<name>]
    name: str
    dimensions: tuple[Dimension, ...]   # scale is always 1..10

@dataclass(frozen=True)
class Phase:
    name: Literal["design", "implement"]
    pipeline: str            # a [pipelines.<name>] entry
    rubric: str | None       # rubric its review stages score against

@dataclass(frozen=True)
class Workflow:              # from [workflows.<kind>]; a kind with no workflow runs one pipeline (S§7)
    kind: str
    phases: tuple[Phase, ...]     # "design" first if present; "implement" runs once per child
    design_dir: str = "docs/designs"
    max_revisions: int = 3        # owner requests beyond this are refused with a message

@dataclass(frozen=True)
class PlanEntry:             # one item of the switchyard-plan block
    id: str                  # "S1", unique within the plan
    title: str
    brief: str
    criteria: tuple[str, ...]     # checkable, at least one
    depends_on: tuple[str, ...] = ()   # ids in the same plan; no cycles (checked at approval)
    # Ids are stable across revisions: a revision may add or drop entries, and may change an entry whose child has
    # no run yet. Changing an entry whose child has a run is refused at Approve; the revision adds a new id instead.

@dataclass(frozen=True)
class Score:
    dimension: str
    value: int               # 1..10
    reason: str
```

`Pipeline.output` (S§6.2) gains `"design"`. A design pipeline's author stage writes exactly one file under `design_dir`, and its review stages are read-only. Its run pushes the branch and opens a draft PR titled `design: <task title> [<key>]`. It ends at `awaiting_owner` instead of `in_review`.

### 6.3 Transitions

| From | To | Actor | Trigger |
|---|---|---|---|
| (none) | `designing` | owner | Start on a task whose kind has a design phase (dispatch gates of S§7.1) |
| `designing`, `revising` | `awaiting_owner` | switchyard | design run ended `review_ready` or `checks_failed`; PR open |
| `designing`, `revising` | `failed` | switchyard | design run ended `failed` or `capped` |
| `designing`, `revising` | `stopped` | switchyard | design run ended `stopped` by anything other than the workflow's Stop, for example `POST /api/runs/<id>/stop` |
| `failed` | `designing` | owner | Retry: the design pipeline runs again on the same branch and PR; `revisions` is unchanged |
| `awaiting_owner` | `revising` | owner | Request changes, with at least one comment; `revisions` < `max_revisions` |
| `awaiting_owner` | `approved` | owner | Approve, with the PR head SHA the page showed. Refused with 409 if the PR head has moved since. The plan is parsed from the design file at that SHA and recorded as `approved_sha`. It must parse, with unique ids, no cycles, criteria on every entry, and no change to an entry whose child has a run |
| `approved` | `implementing` | switchyard | every plan entry has a child in the tracker (`create_child`, or `update_child` for a changed entry with no run), recorded in `children`; children of dropped entries are marked `dropped_at` |
| `approved` | `approved` | owner | Retry, after a `create_child` failure; creates only the missing children (6.5) |
| `implementing` | `rework` | switchyard | a child run ended `design_change` |
| `rework` | `rework` | switchyard | another child run ended `design_change`; its text is added |
| `rework` | `revising` | owner | Send back to design, with the text of every `design_change` since entering `rework` as the first comments; `revisions` < `max_revisions` |
| `rework` | `implementing` | owner | Dismiss, with a reason |
| `implementing` | `ready` | switchyard | every child not dropped has a latest run that ended `review_ready` |
| `designing`, `awaiting_owner`, `revising`, `approved`, `implementing`, `rework` | `stopped` | owner | Stop; a design run in progress is stopped first, and children already created stay in the tracker |

Notes:
- **Gates.** Every transition into `revising` and `approved`, out of `failed`, out of `rework` other than to itself, and into `stopped` other than from a stopped design run, is the owner's. Switchyard's transitions only follow recorded run outcomes.
- **Children are the workflow's, not plain tasks.**
  - They do not get the `agent-ready` label, so S§7.1 never dispatches them on its own. The owner's Approve is their plan approval.
  - The workflow dispatches each child with its `implement` phase's pipeline. The task's kind and the project's `default_kind` are not read. The run carries `workflow_id` and `plan_id`.
  - The other S§7.1 gates still apply (usage, concurrency, `git fetch`, claim), plus two more:
    - the design PR is merged (`gh`), so the child's worktree, branched from `origin/<default_branch>`, has the design doc;
    - every `depends_on` child's PR is merged. A child run that ends `failed`, `capped` or `checks_failed` leaves the workflow in `implementing` and puts the child in Needs you; the owner re-runs the child (a new run) or stops the workflow.
- **End.** `ended_at` is set on entering `ready`, `stopped` or `failed`, which frees the `one_active_workflow` claim. Retry from `failed` clears it again; it is refused with 409 if another workflow for the task is active. `ready` and `stopped` have no outgoing transitions; a new workflow can start for the same task.
- **Records.** Every owner transition posts a comment to the design PR and to the ticket, naming the action and the owner's text, as well as writing its `transitions` row.
- **Switchyard's own comments.** Switchyard posts with the owner's `gh` login, so each of its comments (reviews, scores, transition records) begins with the line `<!-- switchyard -->` and the visible prefix `Switchyard:`. Comments with that first line never count toward Request changes' one-comment gate, and never go into `{owner_comments}`.
- **New outcome.** S§6.5 gains the outcome `design_change`, with precedence after `failed`. An implement-stage prompt may end with the heading `## Design change needed`. Its text is posted to the ticket and the design PR.
- **Revision runs.**
  - While the design PR is open, a revision reuses its branch and worktree, unlike S§7.1's new branch per run, so the PR keeps one history.
  - Once the PR is merged (a send-back from `rework`), the revision runs on a new branch from `origin/<default_branch>` and opens a new draft PR. `design_branch` and `design_pr` then name the new ones, and the `transitions` row names the old PR.
  - The author prompt gets `{owner_comments}`: the PR's review and issue comments since the last revision, without Switchyard's own, fetched with `gh api`.

### 6.4 Rubrics (config)

```toml
[rubrics.design]
dimensions = [
  { id = "fit",        question = "Does it solve the task's problem and only that?",                 high_means = "every part maps to the brief" },
  { id = "data_model", question = "Is the data model concrete (types, schema, states)?",              high_means = "an implementer needs no guesses" },
  { id = "reuse",      question = "Does it reuse existing code and patterns before adding new ones?", high_means = "nothing duplicated" },
  { id = "scope",      question = "Is it free of over-engineering?",                                  high_means = "smallest sufficient; nothing speculative" },
  { id = "checkable",  question = "Is every acceptance criterion checkable by a command or observation?", high_means = "all of them" },
]

[rubrics.code]
dimensions = [
  { id = "plan",    question = "Does the diff do what the criteria ask, no more, no less?", high_means = "exact match" },
  { id = "repo",    question = "Does it follow the repository's patterns?",                 high_means = "indistinguishable from the codebase" },
  { id = "quality", question = "Is it correct, readable and tested?",                       high_means = "no defects found" },
  { id = "scope",   question = "Is it free of over-engineering?",                           high_means = "smallest sufficient; nothing speculative" },
]
```

- **Prompts.** A review stage whose phase has a rubric gets `{rubric}` in its prompt. After its verdict lines (S§6.5) it must print a `## Scores` section with one line per dimension, `<id>: <1-10> <reason>`.
- **Parsing.** A missing or unparseable line fails the stage, and with it the run. A design run that fails leaves the workflow in `failed`, which the owner can Retry (6.3).
- **Publishing.** Switchyard posts the verdict, findings and scores as one PR comment.

### 6.5 Tracker protocol additions (S§6.3)

| `op` | request | response |
|---|---|---|
| `create_child` | `project`, `parent_ref`, `title`, `brief`, `criteria`, `marker` | `{"ref","key","url"}` |
| `update_child` | `project`, `ref`, `title`, `brief`, `criteria` | `{}` |
| `list_children` | `project`, `ref` | `{"tasks":[Task, ...]}` |

`list_children` is added earlier, by the task view slice (5A.3); P2e adds the `marker` below to its entries.

- **Plane.** The work item's `parent` field sets the parent [U: through the REST API the adapter uses]. Created items get no `agent-ready` label (6.3, Children).
- **Idempotence.**
  - `marker` is `switchyard-child <workflow id>/<plan id>`. The adapter writes it as the last line of the description, and `list_children` returns it with each task.
  - Switchyard writes the `children` row (with `task_ref` null) before calling `create_child`, and fills it in after. A retry for a row with no `task_ref` first looks for the marker in `list_children`, so a crash between the tracker call and the store write creates no duplicate.
- **Dropped entries.** A child whose entry a revision removed gets `dropped_at` and a ticket comment saying so. Switchyard cannot close tracker items (S§6.3), so the owner closes it.

### 6.6 Store (S§6.4, additions)

```sql
CREATE TABLE workflows (
  id           TEXT PRIMARY KEY,
  project      TEXT NOT NULL,
  task_ref     TEXT NOT NULL,
  kind         TEXT NOT NULL,
  state        TEXT NOT NULL,              -- WorkflowState
  design_path  TEXT,                       -- docs/designs/<slug>.md
  design_branch TEXT,
  design_pr    INTEGER,
  approved_sha TEXT,                       -- PR head commit the owner approved
  revisions    INTEGER NOT NULL DEFAULT 0,
  created_at   INTEGER NOT NULL,
  ended_at     INTEGER
);
CREATE UNIQUE INDEX one_active_workflow ON workflows(project, task_ref) WHERE ended_at IS NULL;

CREATE TABLE transitions (                 -- append-only
  id          INTEGER PRIMARY KEY,
  workflow_id TEXT NOT NULL REFERENCES workflows(id),
  at          INTEGER NOT NULL,
  from_state  TEXT,
  to_state    TEXT NOT NULL,
  actor       TEXT NOT NULL,               -- Actor
  reason      TEXT NOT NULL,               -- owner's text, or the run outcome
  run_id      TEXT                         -- the run whose outcome caused it
);

CREATE TABLE children (
  workflow_id TEXT NOT NULL REFERENCES workflows(id),
  plan_id     TEXT NOT NULL,
  task_ref    TEXT,                        -- null until create_child returns (6.5)
  task_key    TEXT,
  depends_on  TEXT NOT NULL,               -- JSON list of plan ids
  entry_hash  TEXT NOT NULL,               -- sha256 of the entry's title, brief and criteria at the last approval
  dropped_at  INTEGER,                     -- a revision removed the entry
  PRIMARY KEY (workflow_id, plan_id)
);

CREATE TABLE scores (
  run_id    TEXT NOT NULL,
  seq       INTEGER NOT NULL,              -- the review stage
  rubric    TEXT NOT NULL,
  dimension TEXT NOT NULL,
  value     INTEGER NOT NULL CHECK (value BETWEEN 1 AND 10),
  reason    TEXT NOT NULL,
  PRIMARY KEY (run_id, seq, dimension),
  FOREIGN KEY (run_id, seq) REFERENCES stages(run_id, seq)
);
```

`runs` gains `workflow_id` and `plan_id` (both nullable).

### 6.7 Page

**Design review view.** Opened from a workflow in `awaiting_owner`.

- **Document.** Two tabs:
  - *Rendered*: GitHub's `POST /markdown` (mode `gfm`, context the repository; GitHub REST docs, "Render a Markdown document", read 2026-12-15), fetched through `gh api`;
  - *Source*: numbered lines, read from the PR head with `gh api repos/{o}/{r}/contents/{path}?ref={sha}` [U].
- **Comments.**
  - Clicking a source line adds a line comment: `POST /repos/{o}/{r}/pulls/{n}/comments` with `body`, `commit_id` (the head SHA), `path`, `line` and `side=RIGHT` (GitHub REST docs, "Create a review comment for a pull request", read 2026-12-15). A design doc is a new file in its PR, so every line is in the diff and can take a comment.
  - A general comment uses `gh pr comment`.
  - Existing comments show beside their lines.
- **Reviews.** One card per cold review: the reviewer stage, verdict lines, findings, and a bar per score with its reason. Scores from earlier revisions show as small marks, so the trend is visible.
- **Actions.**
  - *Request changes*: needs at least one comment since the last revision.
  - *Approve*: shows the parsed plan first, as a list of children with their criteria and dependencies, and confirms.
  - *Stop*.

**Flow view.** One per workflow, opened from the task or the workflow line. It is a left-to-right graph drawn in SVG by the page's own JS, with no library.

| Node | Edges | States shown | Source |
|---|---|---|---|
| Design, one per revision | to its reviews | running, done, failed, capped, stopped | `runs` and `stages` of design runs |
| Review | to the owner gate | PASS/FAIL count, scores | `stages` output, `scores` |
| Owner gate | to revision or approval | waiting, changes requested, approved | `transitions` |
| Child, one per plan entry | from Approved; `depends_on` edges between children | queued, blocked by dependency, running stage, review_ready, design_change, merged | `children`, latest run per child, `gh` PR state |
| PR, one per child | from the child | draft, open, checks, merged, closed | `gh` |

A workflow in `stopped` or `failed` shows that state on its first node, with the reason from `transitions`.

Clicking a node opens its detail: a stage log, the review card, the child's task, or the PR.

**Panels.** Needs you gains workflows in `awaiting_owner` and `rework`. Tasks gain a lamp for workflow state.

## 7. Phases (replace S§12 P2)

Each slice is one PR with its own review. P3 is section 5D (its criteria are below); P4 stays as in S§12.

**P2a, session terminal** (section 4).
- AC1 A unit test performs the WebSocket handshake against the server and checks the `Sec-WebSocket-Accept` value against RFC 6455's example (key `dGhlIHNhbXBsZSBub25jZQ==`, accept `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`).
- AC2 No PTY starts without the token as the first message (close code 4401), with a wrong `Host` or `Origin` (HTTP 403, no upgrade), or for an id that is not a live background session (HTTP 404, no upgrade); unit tests with a fake `claude`.
- AC3 With a fake `claude` that echoes its input, bytes typed into the socket come back. A resize message reaches the PTY (`TIOCGWINSZ` in the fake). Closing the socket ends the fake process.
- AC4 Manual, on the owner's host: Open on a background session shows its screen, and typed text gets an answer. After Detach the session is still listed and running. UNVERIFIABLE in CI.
- AC5 With a recorded session JSONL fixture, `GET /api/sessions/<id>/transcript` returns its messages, and appending a line shows up in the next response (unit test). Manual: an interactive session's Open shows its transcript, updating within 5 seconds of a new message. UNVERIFIABLE in CI.
- AC6 `GET /term/<id>` sends `Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline'`, and `GET /` still sends `default-src 'self'` (unit test).

**Order (W10).** S§9.5 and S§12's P2 are not edited: this section governs the order. P2a, P2s, P2t, P2k, P2c (as P2c-1 to P2c-4), P2d, P2e, P2b. Everything used to watch and control agents (activity line, task view, Running panel with Stop) ships before Switchyard delivers any task work. The Ask panel does not make or break observability (owner decision 2026-12-15), so it comes last; until then Ask keeps its header field, and pending actions show at the top of Needs you (S§9.5). P2d and P2e come before the design-first workflow runs, not before plain P2c runs (task to PR).

**P2s, activity line** (section 4.5).
- AC1 For each row of the 4.5 table, including a tool call with a missing `file_path` and a `Bash` call whose command is over 300 characters, a recorded transcript tail (fixture lines, one per row) and a session's `status` and `waiting_for` give exactly the table's text (unit tests on `activity`). A tail with a partial first line and no complete message gives null. A transcript whose last line is a 200 KB tool result gives `thinking` (the window doubled), and one whose last line is over 4 MiB gives null.
- AC2 For a 5 MB fixture transcript with short lines, `activity` reads at most 64 KiB (the reader is a parameter; the test counts the bytes it is asked for).
- AC3 The collector's `hand_sessions` entries carry `activity` for a live session and null for one without `status` (fake `claude agents` and a temporary projects directory). It runs no model: no process other than `claude agents` is started (test with a fake command that records its calls).
- AC4 Manual: a session editing a file shows `editing <file>` in its row within 15 seconds, and `waiting for your answer` once it stops. UNVERIFIABLE in CI.

**P2t, task view** (section 5A).
- AC1 The matcher of 5A.1: key `SWYD-1` matches `agent/SWYD-1-ab12cd34`, `swyd-1 fix list` and `SWYD-1`; it does not match `SWYD-13`, `XSWYD-1`, `SWYD-1x`, `_SWYD-1` or `SWYD-1_2` (unit test).
- AC2 With a fake tracker command (one task, two children) and fixture PRs and sessions of two projects, `GET /api/tasks/<project>/<ref>/view` returns the task, both children, only the matching PRs and sessions of that project, and none of the other project's.
- AC3 An unknown project gives 404, a failing `fetch` gives 502, and a failing `list_children` gives 200 with `children` null and `children_error` set (fake tracker commands).
- AC4 The cache takes a clock as a parameter, and tests inject one. Two requests within 30 seconds call the tracker once; a request after 30 seconds (injected clock) calls it again. A failing tracker call is retried by the next request, not served from the cache.
- AC4b Every `url` the page shows goes through its one `link()` helper, which links only `http://` and `https://` and shows other values as text. Checked by reading; the page has no JS test harness, so this is UNVERIFIED by test.
- AC5 The Plane adapter refuses a `ref` that is not a Plane id and, against a recorded response, returns the items whose `parent` is the task. UNVERIFIED until the Plane filter is confirmed (section 9).
- AC6 `GET /?task=a/b` serves the page with the same headers as `GET /` (unit test); the token handling of `app.js` keeps `?task=` when it removes the fragment.
- AC7 Manual: the drawer's "Task view" opens the view, a refresh returns to it, and a key in Children opens that child's view. UNVERIFIABLE in CI.

**P2k, tracker states** (section 5B).
- AC1 `states` for the Plane adapter, against a recorded `/states/` response, returns each state's name and category in sequence order. A fake tracker command with a different set of states (for example `Triage` and `QA` in `started`) is shown unchanged.
- AC2 `list` returns only tasks whose category is in `categories`, each with `state` and `category`; with `limit`, only that many, newest first (adapter tests, recorded responses).
- AC3 The collector's state carries `task_states` and the flat open tasks per project, with a per-project `{"error": ...}` when the tracker fails (fake tracker with two projects of different states; a test on `GET /api/state`). The collector reads states and tasks with one `list` call per project per refresh (a test counts calls).
- AC3b Manual: the Tasks panel renders one group per state in order, with counts; the Closed fold loads the newest 50 on opening and shows its count then; the header's in-progress station counts `started`-category tasks when no name is set, and the in-review station says "not set". UNVERIFIABLE in CI (the page has no browser test harness).
- AC4 `set_state` refuses a name not among the project's states and a name of category `completed` or `cancelled`, both in `tracker.set_state` (fake tracker command that would accept anything) and in the Plane adapter (adapter tests). `doctor` fails for a configured `state_in_progress` or `state_in_review` that is missing or closed.
- AC4b The Plane adapter exits non-zero with a message naming `state_in_progress` when `SWYD_PLANE_STATE_IN_PROGRESS` is set.
- AC4c MCP `list_tasks` with `state` set to a state name returns that state's tasks; with `ready` true, the `is_ready` tasks; a project config with `state_in_progress` and `state_in_review` parses, and one with an unknown key still fails (tests).
- AC4d `parent_ref` is returned by `list`, `fetch` and `list_children` (Plane adapter, recorded response) and read by `tracker.to_task`, which refuses one that is not a string or null (tests). Nothing yet uses it: building the task view from the collector's tasks is not part of P2k, because the collector holds open tasks only and a view lists a task's done children too.
- AC5 `is_ready` is true exactly for a task with `plan_approved` and category `backlog` or `unstarted` (unit test over all five categories).
- AC6 No file under `switchyard/` outside `switchyard/adapters/` contains `"In Progress"` or `"Blocked/In Review"` (a test greps those files; tests, fixtures and docs are exempt).
- AC7 Manual (also AC3b): the Tasks panel of a Plane project shows the same states, in the same order, as its board. UNVERIFIABLE in CI.

**P2c, runs, with the Running panel** (S§7, S§10, S§8 panel 2). Four slices, each one PR with its own reviews. Nothing starts a real agent before P2c-4's first run, which is the owner's explicit action (S§7.1). These are S§12 P2's AC1 to AC5 spread over the slices, plus the ACs below.

*Adjustments to S§7 and S§10 (S is not edited).* P2k's tracker states apply to every P2c step:
- Candidates (S§7.1 step 1 and 2): `list` with `categories` `backlog` and `unstarted`, then `is_ready` (5B.2), not a `ready` state. `is_ready` replaces step 2's `plan_approved` gate: a Run click on a task that is not `is_ready` is refused with `dispatch_refused` naming `plan_approved` or the task's category. S§10's refusal for a project whose `core.hooksPath` is unset is a gate too, after the selftest marker. The gates, in order: `is_ready`; selftest marker current; `core.hooksPath` set; the task's kind (or `default_kind`) names a pipeline; at least one criterion; `git fetch origin`; usage; concurrency limits; claim.
- To re-run (S§7.4): the owner moves the task back to a state of category `backlog` or `unstarted` in the tracker, with the `agent-ready` mark still set; there is no `ready` state.
- Start and end (S§7.1 step 3, S§7.4): the project's `state_in_progress` and `state_in_review` (5B.3), through `tracker.set_state`. A project that has not set a name skips that update and logs it; it does not refuse to dispatch. Switchyard still sets `in_review` for every outcome, failed and capped included, as S§7.4 says: it is the owner's queue, and the ticket comment names the outcome.
- `run_audit` (S§6.4): a task whose state has category `completed` is the gate crossing S§6.4 names as a Done task.
- Review stages print the verdict lines of S§6.5 (`<criterion id>: PASS|FAIL|UNVERIFIABLE`). Scores (W7, 6.4) are P2d's: a P2c review stage needs no `## Scores` section, and a missing one is not an error.
- The `local` tracker (a JSON file implementing every op, including `states`, `list` with `categories`, `fetch`, `list_children`, `comment` and `set_state`) is built in P2c-1, because the ACs of P2c and P2d use it.

**P2c-1, foundation** (no agent runs).
- AC1 The `local` tracker answers each op of S§6.3 and 5B.2 and 5A.3 over a file in a temporary directory, with states in an order the test chooses; `set_state` through it refuses a closed state like the Plane adapter does (tests).
- AC2 The store creates `runs` and `stages` and `events` (S§6.4); a second active run for the same task fails to insert (the claim); `outcome` is set once (tests).
- AC3 `config.parse` accepts `[limits]`, `[agents.claude].roles`, `guard_plugin`, `plugins`, `[pipelines.*]` and the project keys of S§6.1, rejects, one test each: a missing or zero cap; a `branch` without `{run8}`; a stage naming an agent whose driver has no `argv`; an allow entry of the fixed forbidden set of S§10, in agent roles and in `extra_allow`; a `report` pipeline with a write stage; a `pr` pipeline without one; a pipeline name outside `[A-Za-z0-9_-]+`.
- AC4 The Claude stage `argv` builder gives the flags of S§7.2 for a write and a read role, with the deny rules of S§10 filled in with absolute paths, never `--bare` and never `bypassPermissions`, and `--model` and `--effort` only when the stage sets them (unit tests on the built argv); no allow list contains `git push`, `git config`, `gh` or an interpreter.
- AC5 The stage environment is the allow-list of S§7.2: a test sets a tracker credential in Switchyard's environment and asserts it is absent from the stage's.

**P2c-2, guard and selftest** (a scratch repository only; S§12 P2 AC1).
- AC1 The eng-laws guard blocks `gh pr merge` and `gh api` and takes the default branch names from config. The guard lives in the eng-laws repository, so its test cases are that repository's: the PR links its merged PR and says so. UNVERIFIABLE in this repository's CI. This repository's own check of the guard is AC2, which runs the installed guard plugin when it is present and is skipped with a stated reason when it is not.
- AC2 `switchyard selftest` on a scratch repository with a bare remote blocks every action S§10 lists for Claude write and read, leaves the remote unchanged and writes the marker; a changed CLI version, plugin version or allow list makes the marker not current (tests with a fake `claude` that attempts each action).
- AC3 `doctor` fails when `core.hooksPath` is unset in a project, and when `claude plugin list --json` lacks the guard plugin; `init` offers the plugin install.

**P2c-3, runner** (fake `claude` and fake `gh` only; S§12 P2 AC2 to AC4).
- AC1 Each gate of the adjustments above refuses with a `dispatch_refused` event naming the gate, in that order (one test per gate, including a task with no criteria, a kind with no pipeline and an unset `core.hooksPath`). `POST /api/runs` `{project, task_ref}` starts a run or answers with the refusal; the claim prevents a second run of a task; a re-run gets a new branch and worktree.
- AC2 With the `local` tracker, a scratch repository and a bare remote, one `deliver` and one `investigate` task each reach an outcome; the tracker file shows the project's `state_in_progress` then `state_in_review` and the posted comments; the bare remote has the run's branch, pushed by Switchyard from the main checkout, and the fake `gh` recorded `pr create` with the delegation record in its body.
- AC3 A stage over its wall-clock cap is killed and the run ends `capped`; a stage over its turn cap ends `capped`; a stage whose `init` line lacks the guard plugin is killed with a `guard_missing` event.
- AC4 The outcomes of S§6.5 follow from fake stage outputs, in precedence order (one test per outcome); a tracker failure stops the run.
- AC4b Every outcome, `failed`, `capped` and `stopped` included, leaves the task in the project's `state_in_review` and posts one summary comment with the outcome, per-stage turns and seconds, usage before and after, remaining FAIL and UNVERIFIABLE items, and a warning when the diff touches the hooks directory or `.claude/` (fake tracker records). A project with `state_in_progress` or `state_in_review` unset still dispatches: the update is skipped and logged (test).
- AC4c An `output = "report"` pipeline opens no PR and the summary comment carries the first stage's final message and the verdict. The push uses the main checkout and a non-default refspec; `run_audit` reports no crossing when the branch head equals `base_commit`, and a crossing for a merged PR, a task in a `completed` category, or a head reachable from the default branch (tests).
- AC5 A stage with `asks = true` that writes the questions heading ends `needs_input`, keeps the task in its started state, and `POST /api/runs/<id>/answer` `{text}` runs one stage with `--resume` and the owner's text; a stage with `asks = false` is never resumed. `POST /api/worktrees/<run>/remove` removes a finished run's worktree and refuses an active one.
- AC6 The S§11 items are covered by the slice that builds them: config rejections and argv checks by P2c-1, the selftest by P2c-2, gates, claim, caps, `guard_missing`, outcomes, push and `run_audit` by this slice, and web rejections of a missing token (event stream included), a wrong Host and a cross Origin by P2c-4 AC4.
- AC7 Every stage's prompt carries the laws text from the installed plugin [U: install path]. This slice starts with the spike of section 9; if `claude plugin list --json` reports no install path, the PR says so and AC7 waits for the owner's decision on where the laws text comes from.

*P2c-3 decisions made while building it (the design above left them open).* Stage prompts are files under `switchyard/prompts/` (the `prompt = "prompts/author.md"` of the config), each prefixed with the laws text of the guard plugin's `installPath` (AC7: `claude plugin list --json` does report `installPath` on Claude Code 2.1.349 and the file `ENGINEERING_LAWS.md` is there). `{diff}` in a `report` pipeline's check stage is the previous stage's final message, since there is no diff. An answer stage is stored as a stage named `answer:<stage>` with the next `seq`; stages are matched to specs by name, not by `seq`, because skipped stages and answers make them differ. A run that waits is a store row with no outcome whose last stage is `needs_input`; it holds no slot in `max_parallel`, and `Runner.recover()` at server start ends any other active run `failed` (its process died with the server) and leaves waiting ones. A failed push or `gh pr create` ends the run `failed`, with the error in the summary comment. The event kind `run_error` (a runner bug or a restart) is added to S§6.4's list. `rate_limited` (S§6.5) is taken as a `rate_limit_event` whose status is neither `allowed` nor `allowed_warning`, together with an error result; Claude Code 2.1.349 prints `allowed_warning` above a threshold, and what a refused call prints was not induced ([U], S§15). A stage killed for a missing guard plugin ends `failed`. After every stage the stage's whole process group is killed, so nothing the agent left running outlives it; at server stop `Runner.shutdown()` does the same for every active stage. A worktree with uncommitted changes (new files included, which the review diff shows through `git add -N`) cannot be `review_ready`: the outcome becomes `checks_failed` and the summary says the PR lacks them. A line under `## Findings` that only says `none` is not a finding. The usage gate reads the newest `usage` event per window (the runner's own `rate_limit_event`s) and the collector's snapshot; a reading older than `max_age_s` counts as unknown and then at most one stage of the agent runs at a time.

**P2m-1, credentials** (section 5C.1). Built before P2c-4, because the first real run needs a server that can reach the tracker.
- AC1 A tracker table with `env` and `secrets` parses and `Config.trackers[id]` still equals the plain tuple. Each of these is a `ConfigError`: `PLANE_x` in `secrets` of table `jira`; the same name in both lists; one name in two tables; `plane` declaring `PATH` or `OTHER_KEY`, a table `node` declaring `NODE_OPTIONS`, and `HTTPS_PROXY`, `BASH_ENV`, `GIT_SSH_COMMAND`, `LD_PRELOAD`, `PYTHONPATH`, `SWITCHYARD_X`, `lc_all`.
- AC2 `credentials.json` is written 0600 through a random temporary file and a rename, in a `state_dir` that is 0700 (and one created 0755 is set to 0700); a name not declared is refused; an empty, NUL-bearing, over-long or (secret) under-8-character value is refused; concurrent writes from two threads lose neither; a malformed file makes `tracker.run` fail with a clear message instead of raising `ValueError`; a later write drops names no longer declared.
- AC3 `tracker.run` starts a fake adapter with the stored values of its own table's names in its environment, and none of another table's; a stored value wins over an environment variable of the same name; with no stored value the environment's is used; the file is read on every call.
- AC4 `GET /api/credentials` never contains a secret's value, set or not, from either source (the test sets one and searches the whole body); a non-secret stored value is returned; `source` is `stored`, `environment` or `unset`.
- AC5 Every credential route, GET included, answers 401 without the token, 403 for a wrong Host, a cross Origin or `X-Switchyard-Origin: mcp`; the MCP registry has no tool for them (test over `TOOLS`).
- AC6 A fake adapter that prints the secret on stderr and fails: the secret is `***` in the `tracker_error` event, in `/api/state` `error`, in a 502 body, in the log and in `check`'s answer, for a stored value, an environment value and a value that straddles the 300-character cut, and in its URL-quoted form; the SQLite file, searched as bytes after the run, does not contain the value.
- AC7 `check` answers `ok` for a working fake adapter; with `project` it uses that project, without it the first one using the tracker, and with none 400.
- AC8 A stored value reaches the collector's next refresh with no restart: a fake adapter that fails without the variable gives tasks after the value is stored (collector test).
- AC9 No request body is logged: a test posts a secret through a valid request, a malformed JSON body and a request that makes the handler raise, and searches the captured log output.
- AC10 `deny_rules` denies read and edit of `<state_dir>/**`, the selftest attempts it and `marker_key` changes (tests); `doctor` prints each declared name with its source and never a value, and still reads no Claude or Codex credential file.
- AC11 Manual: a server started with no `PLANE_*` variables shows the Tasks panel after the three values are entered on the Settings page. UNVERIFIABLE in CI.

**P2c-4 decisions made while building it.** `/api/state` gains `runs` (every active run and the 10 newest ended, each with its stage now, turns and seconds against the caps, status `running`, `waiting`, `ended` or `lost`, the PR url and, for a waiting run, the agent's questions), `pending` (id, tool, summary, expiry; never the body) and `runner` (whether runs are configured, so the page offers Run buttons only then). A write to the store (an event, a stage) wakes the event stream through `Store.on_change`. The page puts waiting runs (with an answer form), runs that ended `checks_failed`, `capped` or `failed`, and the pending cards in Needs you; running runs and the recent ones in Running; a Run button on a ready task asks for confirmation (it uses plan usage) and then posts to `/api/runs`. Pending actions: a POST with `X-Switchyard-Origin: mcp` to `/api/runs`, `/api/runs/<id>/stop`, `/answer` or `/api/sessions/<id>/stop` is checked for shape and existence (and, for a start, for an active run) and then stored; `/api/worktrees/<run>/remove` and `/api/ask` are not proposable; confirm performs the action as the page's own request would, with every gate checked then. `get_overview` also lists the runs not ended and the number of pending actions; `list_sessions` stays the hand-started sessions. A proposal must name an open task of the collector's last read and its card shows that task's key and title (never the raw ref); an answer is shown in full, with control characters replaced, and is refused above 4000 characters; at most 20 actions wait at once (429 beyond). `action_confirmed` records the status the performed action answered with, since a gate may refuse at Confirm and the action is spent either way. The header `X-Switchyard-Origin: mcp` is set by the client, so the gate holds against the MCP tool path, not against a process that holds the token and omits it (the same limit as the settings routes, S§9.2). `/api/state` reads the runs through a cache valid until the store next changes; usage readings do not count as a change. New event kinds: `pr_created`, `run_summary`, `action_proposed`, `action_confirmed`, `action_cancelled`, `action_expired`. The task view lists the task's runs.

**P2c-4, Running panel, pending actions, first run** (S§12 P2 AC5).
- AC1 The Running panel lists an active run with its stage name, elapsed time and turns and seconds against caps, from the run record (state payload test); Stop calls `POST /api/runs/<id>/stop` (S§9.1) and the run ends `stopped`. The task view gains Runs (5A.1).
- AC2 A pending action created through the MCP server changes nothing until Confirm, and expires after 10 minutes (injected clock; cards at the top of Needs you, `POST /api/pending/<id>/confirm` and `/cancel`). Each action tool of S§9.5 (`start_run`, `stop_run`, `answer_run`, `stop_session`, and `get_run` as a read tool) is in `TOOLS` and, called through the MCP server, creates or reads what its row says (the registry test of S§12 P1.6 AC3 still passes). The page has a run detail view with the stages, their output and the summary.
- AC3 The whole pipeline (author, review, push, PR, Running panel states, Stop, `needs_input` and answer) runs through the page against a fake `claude` and a fake `gh`.
- AC4 The new `/api/runs`, `/api/worktrees` and `/api/pending` endpoints answer 401 without the token (event stream included), 403 for a wrong Host or a cross Origin, and 409 for a task with an active run (tests).
- AC5 Manual: the owner's first real run, started by their click on one task of the owner's choice. UNVERIFIABLE in CI.

**P2m-2 decisions made while building it.** `config.load_layers(path)` returns the file's raw config, the overlay and the merge; `config.load` parses the merge, so `serve`, `selftest`, `url`, `doctor` and `mcp` all read the same config (the overlay is found in the `state_dir` the file names). The API is `GET /api/settings` (file, overlay, merge, the paths the overlay sets, whether the saved merge differs from what runs, whether a restart is possible and why not), `POST /api/settings {overlay, confirm?}` (the whole new overlay: the page edits a copy and sends it) and `POST /api/restart`; all three are the page's only (403 for the MCP header or a cross Origin) and no MCP tool maps to them. A change is a path (keyed lists go down by their key) whose old and new values differ; guarded or free is decided per path, so a save mixing both asks only about the guarded ones. The digest is the SHA-256 of the canonical list of guarded `[path, old, new]`, so a confirmation belongs to the change it was shown for. The response says `selftest_needed` when the selftest marker is not current for the merged config (it may also be stale for other reasons). The audit event `settings_changed` carries the changed paths, never values. The page edits existing values (a field per leaf, lists as JSON) and shows each value's source; adding or removing projects, stages or agents is done in the file (the overlay format allows it, the page does not offer it). Restart: `Runner.begin_restart()` refuses while any run is in `Runner.active` (a claim and its setup count; a waiting run does not) and sets `Runner.restarting` under the runner's lock, where `dispatch` and `answer` check it; `Server.restarting` makes Ask and terminals refuse; the handler answers, then `Server.shutdown()` runs on its own thread; `serve()` then runs `Server.exec_self()`: `Runner.shutdown()`, close terminals (code 1001), close the socket, flush, `execv(sys.executable, sys.orig_argv)`. The exec is a constructor parameter. Review fixes: `usage.claude_snapshot` is guarded (a file the server reads) though the rest of `usage` is free; a save is one step under a lock, refused while restarting, and refused when the file's `state_dir` differs from the running one; a restart is refused when a waiting run's project or pipeline is not in the saved config; the stop signals are reset to their defaults before the exec; `/api/state` carries a start id and the page reloads when it changes; a pending confirmation, an Ask in progress and an open terminal are dropped by a restart (the page's dialog says so); when the overlay is what stops the config parsing, the error names the overlay file and says whether the file alone is valid.

**P2m-2, settings** (section 5C.2), after P2c-4.
- AC1 The overlay merge (unit): tables key by key, `projects` by `id`, stages by `name`, other values (lists too) replaced, new elements appended, `_remove` removes, a missing or duplicate key is a `ConfigError`, `null` restores a default and fails a required key; the owner's file is byte-identical after a save.
- AC2 A save that fails `config.parse` writes nothing and returns the parser's message; `server` keys in the overlay are refused.
- AC3 A save that changes a guarded field answers 409 with the paths, the values and a digest; with a wrong or missing `confirm` it writes nothing; with the right one the overlay is written. For a role-list change, `selftest.marker_current(config.load(...))` (the merged config, not the running one) is false and dispatch is refused at the `selftest` gate; for a `worktree_setup` change the save needs the digest and the marker stays current; a usage ceiling needs neither.
- AC4 `POST /api/restart` answers 409 while a run is active or in `worktree_setup`, and with port 0; with none, it sets `restarting` (dispatch refused meanwhile), calls `Runner.shutdown()` and runs `os.execv(sys.executable, sys.orig_argv)`; the exec is a parameter and the test asserts the argv it receives and that a dispatch racing the check is refused.
- AC5 Settings and restart routes answer 401 without the token, 403 for a wrong Host, a cross Origin or `X-Switchyard-Origin: mcp`; no MCP tool exists for them (tests).
- AC6 `doctor`, `selftest` and `mcp --config` read the same merged config as `serve` (tests).
- AC7 Manual: edit a usage ceiling on the page, Save and restart, and the header shows the new ceiling. UNVERIFIABLE in CI.

**P3, scheduler and pilot measures** (section 5D), built before P2d. The limits and the usage gate of S§12 P3 AC1 to AC2b exist since P2c-3.
- AC1 With the `local` tracker, a fake `claude` and `gh`, a project with `auto_dispatch = true`, an unpaused scheduler and three ready tasks: `tick` starts runs up to `max_parallel` and no more; `run_started` carries `trigger: "auto"`, the run detail and the PR body (fake `gh` record) say so; the next tick with the slots full starts none and writes no event; a run waiting for an answer holds no slot.
- AC2 A usage reading at the ceiling: `tick` starts nothing and writes one `dispatch_refused` naming `usage`; later ticks with a changing percentage write none; when the reading drops the next tick starts the run. With no reading, or a stale one, and two ready tasks and `max_parallel = 2`, at most one stage of that agent runs (S§12 P3 AC2b, through the scheduler).
- AC3 The paused scheduler starts nothing; a missing, malformed or wrong-typed `scheduler.json` is paused; the state survives a new `Scheduler` over the same `state_dir`. `POST /api/scheduler` writes the file and an `owner_action`, answers 401 without the token, 403 for a wrong Host, a cross Origin or the MCP header, 409 while restarting; no MCP tool maps to it. A Pause that arrives while a tick is between candidates (a fake `dispatch` that blocks) stops the remaining starts.
- AC4 Loop guard: a task whose run ended and that stays ready is not started in ten ticks (the tracker write failed, and with `state_in_review` unset in a `Runner` test); when a tick sees it not ready (`task_rearmed` written once) and it is ready again, the next tick starts it; a task with no run is a candidate; the page state names why a task is waiting.
- AC5 Backlog: `max_unreviewed` runs awaiting the owner (a waiting run, and `review_ready` runs with a `pr_created` and no `pr_closed`) hold the scheduler with one `backlog` event with `task_ref: null`; a run with no PR does not count; a merged or closed PR (observed) frees a slot; the owner's click is not held; a run older than 30 days does not count.
- AC6 Daily cap: `max_auto_runs_per_day` auto runs in 24 hours (injected clock) stop the scheduler with a `daily` event; owner-started runs do not count.
- AC7 Refusals by scope, one test per row of the table of 5D.2: a task-level refusal skips the task and starts the next; a project-level one skips the project; `usage` skips the projects of that author and not another's; `restarting` and an unknown gate end the tick and write nothing. At most 5 candidates are attempted per tick, least recently attempted first.
- AC8 PR observer: runs observed least recently first, 10 per tick, once in 5 minutes; a merged or closed PR writes `pr_closed` once; a `gh` failure leaves the run counted, shows `observer_error` and writes one `tracker_error`; it works with no `auto_dispatch` project and with the scheduler paused.
- AC9 A gate crossing (a `run_audit` with `crossing: true`) pauses the scheduler with a reason, once; Resume starts it again and the same crossing does not pause it again.
- AC10 The Pilot block of the run detail shows outcome, trigger, per-stage turns and seconds, interventions and the owner review time; the total line counts crossings (a test makes one and sees K = 1).
- AC11 A tick that raises (a `dispatch` that raises, a tracker that fails) is logged, shown as `last_error` and the next tick runs. The thread starts with `serve()` and is stopped before `Runner.shutdown()` on a normal stop and on the restart path (injected `execv`); a tick in flight at `begin_restart` starts no run. A tick racing an owner's click on the same task starts one run (the claim). A project with `auto_dispatch = true` and no `state_in_progress` or `state_in_review` is a config error.
- AC13 Mark done: the button appears only for a task with a merged PR observed (`pr_closed MERGED`) and a configured `state_done`; the route sets the state with `allow_closed`, comments, writes the `owner_action`, answers 409 when the PR is not merged at click time, when the state is already closed or `state_done` is unset; 401 without the token, 403 for a wrong Host, a cross Origin or the MCP header; no MCP tool maps to it; the adapters refuse a closed state without `allow_closed` (tests with the `local` tracker and a fake `gh`).
- AC12 Manual, UNVERIFIABLE in CI: with `auto_dispatch` on and the scheduler resumed, a ready task in the real tracker is picked within a minute, its run ends in a PR, and the task is not picked again while it stays in review.

**P2d, design phase and owner review** (sections 6.2 to 6.4 and 6.7, design review view).
- AC1 With the `local` tracker, a fake `gh` and a bare remote: Start on a `design` kind task leads to a pushed design branch, a draft PR (fake `gh` recorded), review comments with scores, and the state `awaiting_owner`.
- AC2 Request changes without a comment is refused. With one, it starts a revision on the same branch whose prompt contains the comment, and `revisions` increments. After `max_revisions` it is refused.
- AC3 Approve records `approved_sha` and a `transitions` row with actor `owner`, and the fake `gh` and the `local` tracker record the approval comment. It refuses a plan block that fails to parse, has a duplicate id or a cycle, or has an entry without criteria.
- AC4 A test asserts that no code path sets `approved` or `revising` with actor `switchyard`, and none sets `stopped` with actor `switchyard` except from a design run that ended `stopped`.
- AC6 Approve with a head SHA other than the PR's current head is refused with 409. A comment beginning `<!-- switchyard -->` does not satisfy Request changes' comment gate. Retry from `failed` starts a design run on the same branch.
- AC5 Manual: a line comment made in the page appears on the GitHub PR at that line. UNVERIFIABLE in CI.
- AC7 A review stage without a parseable `## Scores` section fails. The scores of one with the section are in `scores` (tests with the `local` tracker). Moved here from P2c, with the rubrics it needs (6.4).

**P2e, children and flow view** (sections 6.5 and 6.7, flow view).
- AC1 Approval creates one child per plan entry through `create_child`, with no `agent-ready` label. A retry after a failure on the second entry creates only the missing ones. A crash after `create_child` but before the store write creates no duplicate. Tests use the `local` tracker.
- AC2 A child is refused, with `dispatch_refused` naming the cause, while the design PR is not merged or while one of its dependencies' PRs is not merged. A dispatched child runs the `implement` pipeline whatever its kind.
- AC3 A child run ending `design_change` moves the workflow to `rework` and posts the text to the ticket and the design PR. Send back starts a revision with that text.
- AC4 The workflow reaches `ready` when every child not dropped has a latest run that is `review_ready`. A re-approval that removes an entry marks its child `dropped_at`; one that changes an entry whose child has a run is refused.
- AC5 Manual: the flow view of a workflow with three children (one dependency) shows every node of section 6.7 with its state, and a node click opens its detail. UNVERIFIABLE in CI.

**P2b, Ask panel** (section 5).
- AC1 `ask.events` emits `tool` with `input` and `tool_result` with `ok` and `summary` (≤ 200 characters), shown by unit tests on recorded `stream-json` lines.
- AC2 Manual: a question that calls two tools shows two expandable tool lines. Closing and reopening the panel keeps the conversation, and a follow-up uses `--resume`. UNVERIFIABLE in CI.

## 8. Tests

As in S§11: unit tests with the standard library, fake `claude`, `gh` and tracker executables, and the `local` tracker (built in P2c-1 with every op but `create_child`, which P2e adds). For the WebSocket, a test client written against RFC 6455 in the test file. No new runtime dependency: xterm.js is a static file the browser loads.

## 9. Not verified

- Settled by the 2026-12-15 spike (section 4.3): xterm.js needs inline styles; `'self'` permits same-host `ws://` in Chromium.
- Whether `'self'` permits same-host `ws://` in Firefox and Safari. If not, add `connect-src 'self' ws://127.0.0.1:<port> ws://localhost:<port>`.
- The contents API call for the design source (6.7).
- The session JSONL format and path, `~/.claude/projects/<cwd with / replaced by ->/<sessionId>.jsonl`: observed, not documented. The transcript view belongs in the Claude driver with recorded fixtures (S D7).
- GitHub refusing an author's approval of their own PR (W6): to confirm from GitHub's docs before P2d.
- Whether `claude plugin list --json` reports the plugin's install path, for passing the laws text (P2c-3 AC7).
- How the Plane REST API v1 filters work items by `parent` for `list_children` (5A.3): to read from Plane's API docs before P2t.
- Whether Claude Code keeps the transcript tool names and input keys of 4.5 across versions; the table is tested against recorded lines only.
- Plane's `/states/` response carrying `group` and `sequence` for every state: `group` is read by the current adapter; `sequence` is in the Plane MCP's state listing (seen 2026-12-15), not yet read from the REST API the adapter uses.
- Plane's work items carrying `updated_at`, and a states listing never returning a state group outside the five (5B.1, 5B.2).
- Plane `parent` on work item create through the REST API v1 used by the adapter (6.5). The Plane MCP server's `parent` field and the `parent` key in a created item's JSON are evidence, but not of the REST call itself.
