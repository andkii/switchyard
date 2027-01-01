# Switchyard: task workflow and live session terminal

Status: draft 2, for review. Tracked in Plane SWYD-11; draft 2 adds the observability-first order, the activity line and the task view (decisions of `docs/sessions/2026-12-15-observability-first.md`). Extends `docs/designs/switchyard.md` (cited as S§n) and replaces its P2 plan (S§12). Items not yet verified are marked [U] and listed in section 9.

## 1. Problem

Switchyard shows work but cannot follow it. Three gaps:

1. **Sessions.** A session appears as one line with a log tail from `claude logs`. Watching it live or typing into it means leaving the page for a terminal.
2. **Ask.** A small field in the header. Its answer opens in the task drawer and disappears when the drawer closes. Tool calls show only as names. (The Ask box was removed by SWYD-120; the assistants replace it, `assistant.md`.)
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

- **Merging.** Switchyard merges a PR only under the project's setting `auto_merge`, never approves one on GitHub, and sets Done without the owner's click only under the project's setting (S§1, `automation.md`).
- **Editing.** No editor for designs in the page. Changes come from an agent revision or from the owner's own commits.
- **Interactive sessions.** No terminal for sessions started interactively in the owner's own terminal. Claude Code cannot attach to them (section 4.1).

## 3. Decisions

| # | Decision | Why |
|---|---|---|
| W1 | The terminal is `claude attach <id>` run in a PTY that Switchyard owns. It is streamed over a WebSocket and drawn with xterm.js, vendored as one file. | Claude Code's own attach gives the exact screen and input. Spike 2026-12-15 (Claude Code 2.1.347): the PTY carried the screen (3.6 KB on attach), typed text reached the session and got an answer, and the session kept running after detach. Versions and MIT licences of `@xterm/xterm` 6.0.0 and `@xterm/addon-fit` 0.11.0 are from the npm registry's `latest` entries, read 2026-12-15. |
| W2 | Interactive sessions get a read-only live transcript instead, read from `~/.claude/projects/<cwd slug>/<sessionId>.jsonl`. | `claude attach` takes only background sessions ("Open the background session in this terminal", `claude attach --help`). That transcript path exists for this session's own id (observed 2026-12-15). Its format is not a documented interface [U]. |
| W3 | Dropped (SWYD-120, `assistant.md`). Ask becomes a docked panel with a conversation that persists. Its stream reports tool calls with arguments, a short result, and errors. | The answer currently lives in the task drawer and is lost when the drawer closes. |
| W4 | A workflow is data: per task kind, an ordered list of phases (`design`, `implement`), each with its own pipeline (S§6.2 `Pipeline`) and the gate that ends it. | Declarative Before Imperative. A kind without a design phase is S§7's current run. |
| W5 | Every gate is the owner's action on the page or a cold review. No agent output passes a gate. Switchyard computes transitions from stage outcomes and records each with its actor. | Laws: human gates; "Autonomy ends at the PR". |
| W6 | Design approval is recorded as a comment on the design PR and the ticket, plus a store row bound to the PR's head commit. It is not a GitHub approval. | The PR is opened with the owner's `gh` login, and GitHub does not let an author approve their own PR [U]. |
| W7 | Review scores are declared as a rubric in config. Review stages must print one score line per dimension, which Switchyard parses and stores. Scores inform the owner but gate nothing. | The laws require cold reviews but define no scores. The owner asked for over-engineering and quality scores. Making them a gate would need thresholds that no data supports yet. |
| W8 | The implementation plan is not a phase of its own: it is part of the design, a fenced `switchyard-plan` JSON block in the design doc. On approval, Switchyard creates one child work item per entry through the tracker adapter. | The plan is reviewed with the design, in the same file. The children are then visible in the tracker. |
| W9 | Comments and approvals live on GitHub and in the tracker. The store keeps only workflow state, transitions and parsed review scores. | One owner per fact (S D5). |
| W10 | Observability ships before delivery. Order: P2s (activity line), P2t (task view), P2k (tracker states), P2c (runs, with the Running panel), P2d and P2e, and P2b (Ask panel; dropped since, W3) last (section 7). | Everything used to watch and control agents comes before Switchyard delivers any task work (owner decision 2026-12-15). A plain P2c run (task to PR) needs neither the design review nor the flow chart. |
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
| Switchyard stage (`claude -p`, P2) | Read-only live transcript, from the run drawer | the session's JSONL (SWYD-85) |

Transcripts are served by `GET /api/sessions/<session id>/transcript[?since=<byte offset>]`. Interactive sessions have no `id`, so this endpoint takes the `sessionId`, and only one that is in the current list (as for logs, S§9.1) or that is the session of a stage of a stored run (SWYD-85). A stage that is queued or running and has no file yet gets 200 with no messages and `next` 0, so the window goes on asking.
- **The run drawer (SWYD-85).** It names the run's task: the key linked to the tracker, a button to the task view, and the brief and acceptance criteria from the run's snapshot (`task` in `GET /api/runs/<id>`: `url`, `brief`, `criteria`), so what the run was given, not what the tracker says now. Each stage with a `session_id` has a Transcript button. The window is one per session and an `answer:<stage>` row shares its stage's session, so the window's title names every stage it holds. The Task view button on the view already shown only closes the drawer.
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
  - an id that is not a live background session: 404, except an assistant that Switchyard recorded and `claude agents` lists now (`assistant.md` 8.2);
  - `max_open` terminals already open: 429. RFC 6455 section 4.1 requires browser clients to send `Origin` with the upgrade request.
- **PTY.**
  - Started with `pty.fork()` and `TERM=xterm-256color`, the S§7.2 allow-list environment, and `claude attach <id>`.
  - Bytes from the PTY go out as binary messages.
  - From the client, text messages are control messages and binary messages are input bytes. The first text message is the token; after it, the only control message is `{"resize":[cols,rows]}` (each 1 to 999), which becomes `TIOCSWINSZ`. Anything else closes the socket with 1002.
  - A message over 64 KiB closes the socket with 1009.
  - When `claude attach` exits, the socket closes with 1000.
- **Trust terminal** (SWYD-127, `assistant.md` 8.2). The same endpoint with the id of a trust offer runs plain `claude`, with no argument, in the offer's folder instead of `claude attach <id>`. The token, `Host` and `Origin` checks, the limit, the environment allow-list and one viewer per id are as above; a request from `switchyard mcp` gets 403, and a folder that is gone or leads elsewhere 404. The opening is recorded after the token is accepted and before the process starts; if the record cannot be written, no process starts, the socket closes with 1011 and the reason, and a viewer already open stays. The process is the window's own: closing it sends SIGHUP, and SIGKILL after 5 seconds, which ends `claude`, as no background session is behind it.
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
- **Terminal.** The window shows xterm.js 6.0.0 (`@xterm/xterm`, MIT) and its fit addon 0.11.0 (`@xterm/addon-fit`, MIT), both vendored under `switchyard/static/vendor/` with their licence files. It has Stop session, Minimize and Detach. A trust terminal's window (4.2) has Minimize and Close only, and its terminal page tells the dashboard when its socket closes (a `terminal-closed` event on the frame, or `terminal-taken` for 4409).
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

Dropped, never built. The owner replaced the Ask box with the assistants (`assistant.md`, section 6 piece A5; SWYD-120). Actions a model proposes appear at the top of Needs you with Confirm and Cancel (S§9.5).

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

Switchyard sets only two states of its own accord, from P2c: when it starts work, and when a run ends (S§7.4; for a `pr` pipeline that is when its PR is open). A third, `state_done`, it sets after a merge on the owner's Mark done (5D.7), and without a click only under the project's setting `auto_done` (`automation.md` section 5) or, for that project's assistant, `assistant_may` with `done` (`assistant.md` 8.3). Their names are per project, in `switchyard.toml`:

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

**Threat model.** The API token is the owner's: whoever holds it can do what the page does, and a process of the owner's own OS user can read `state_dir` directly anyway. So "page only" below means "no MCP tool and no route a model can reach", and `X-Switchyard-Origin: mcp` (sent by `switchyard mcp`, S§9.5) is a guard against the model path, not against a program that holds the token and leaves the header out. One thing is open to a model over MCP: where a route has a `Proposal` (`assistant.md` 3.5) it may propose the action, which changes nothing until the owner's click on the page performs it. What the store protects: other OS users (0600), the API's answers, logs, the SQLite store, a model over MCP and agent stages. An agent stage runs as the owner's user, so `deny_rules` also denies reading and editing `state_dir` (below).

### 5C.1 Credentials (P2m-1)

- **Declared in config.** A tracker table gains `env` (names of non-secret variables) and `secrets` (names of secret ones): `[trackers.plane] command = [...]`, `env = ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"]`, `secrets = ["PLANE_API_KEY"]`. Parse refuses: a name that does not match `[A-Z][A-Z0-9_]*` and begin with the table's id in capitals and `_` (`plane` allows only `PLANE_*`); a name in both lists; a name already declared by another table; and, whatever the prefix, `LD_*`, `DYLD_*`, `PYTHON*`, `SWITCHYARD_*`, `GIT_*`, `NODE_*`, `PERL*`, `RUBY*`, `JAVA_*`, `BASH_*`, `SSL_*`, `LC_*` and anything ending `_PROXY`, `_CA_BUNDLE` or `_CERT_FILE`. The prefix rule alone keeps `PATH`, `HOME`, `USER` and the like out (none starts with a table id and an underscore); the deny list closes the case of a table named like an interpreter. The Plane adapter is unchanged: it still reads `PLANE_*` from its environment. The declared names are guarded (5C.2).
- **How the config carries them.** `Config.trackers[id]` stays a tuple of strings for every caller and every merged test; it becomes a `Command(tuple)` subclass with `.env`, `.secrets` and `.state_dir` attributes, and equality with a plain tuple is unchanged. `tracker.run` reads them with `getattr`, so a bare tuple (a test's fake adapter) still works.
- **Stored in `state_dir/credentials.json`**, a JSON object name to string. `state_dir` is created 0700 and, when it exists with another mode and is owned by the user, set to 0700; otherwise, or when it is a symbolic link, the server refuses to store. `config.parse` resolves `state_dir` with `realpath` (so the agents' deny rule names the real path) and refuses a comma in it. Writes hold a thread lock and an `flock` on `credentials.json.lock` (a second `serve` is a second process) around read-modify-write, remove any stale `*.tmp` left by a crash, and go through a random-named temporary file (`O_EXCL`, mode 0600), `fsync` of the file and of the directory, and `rename`. The file is read again on each tracker call, so a change needs no restart; a read rejects the file as a whole (and the call fails with a clear message) if it is not an object of strings the environment can carry; a Save or Clear replaces such a file, which is how the page repairs it. A value is accepted only if it is a non-empty string without NUL or lone surrogates, at most 4096 bytes, and a secret of at least 8 characters; a non-secret value that carries a login in a URL (`user:token@host`) is refused, because non-secret values are shown on the page and not scrubbed. A write also drops names the config no longer declares. Only names declared in the config are accepted.
- **How an adapter gets them.** `tracker.run` starts the command with the server's environment plus the stored values of that tracker's own declared names only (never another tracker's); a stored value wins over an environment variable of the same name, because it is the owner's latest explicit action. The page shows each name's source (`stored`, `environment` or `unset`) and, for a name two projects share, one row. Agents never get these: a stage's environment stays the fixed allow-list of S§10, and `deny_rules` gains read and edit denials for `<state_dir>/**` (`endpoint`, `credentials.json`, `settings.json` and the store live there), with selftest attempts for a read and a write; the marker key already hashes `deny_rules`, so it goes stale until `selftest` runs. These are rules for Claude's file tools: a role's Bash allow list (`git diff --no-index` can read any path) is the S§10 known limit of an agent that runs as the owner's user, and the selftest does not try it.
- **Scrubbing.** `tracker.run` scrubs before it builds any `TrackerError` or writes any log line: the whole stderr and stdout text first, then truncation. It replaces every declared secret's value, as the adapter was given it in that very call (so a change made meanwhile cannot hide the old value), from any source (stored or environment), in its raw, URL-quoted (`%20` and `+` styles, either case of the hex) and JSON-escaped forms, with `***`; a value shorter than 8 characters (possible only from the environment) is left alone, since replacing it would destroy every message; other encodings (base64, a reversed string) are not covered and the design does not claim them. Because the message is built there, the scrubbed text is what reaches the `tracker_error` event, `/api/state` errors, the SSE stream, a 502 body and what a model reads over MCP.
- **API** (every route, GET included, refuses a cross Origin and a request with `X-Switchyard-Origin: mcp` with 403 before the pending-action rule of S§9.5 can apply; `switchyard mcp` sends that header on every request; no MCP tool reaches credentials. Settings have `get_settings` and `change_settings`, `assistant.md` 3.5). `GET /api/credentials` lists each declared name with `secret`, `trackers`, `source` and, for a non-secret stored value only, `value`; a secret's value is never returned. `POST /api/credentials` `{name, value}` sets one; `POST /api/credentials/<name>/clear` removes it. `POST /api/credentials/check` `{tracker, project?}` runs the adapter's `states` for `project`, or for the first project that uses `tracker`; with none it answers 400 "no project uses this tracker: add one to the config". It returns `ok` or the scrubbed adapter error. A change logs the name only, and writes the event `settings_changed` (a kind added to S§6.4) when a store exists; the store exists only when pipelines are configured, so without one the log line is the record. No request body is logged on any path (the access log, a malformed-JSON 400). `handle_error` writes the exception's type and the file and line it was raised at, never its message or the source text.
- **Page.** A Settings view (the header's gear) with a Credentials section: one row per name, its source, a password-type field, Clear, and Check connection. The field is emptied after sending and nothing is kept in `localStorage`.
- **`doctor`** reads the names and their source in-process and prints no value; its test for "no credential file is read" narrows to Claude and Codex credential files (P1.7 AC3).

### 5C.2 Settings (P2m-2)

- **An overlay, not a rewrite.** The owner's `switchyard.toml` is never written (the standard library reads TOML but cannot write it, and a rewrite would drop the owner's comments). The page writes `state_dir/settings.json`, a JSON document in the shape of the config, which `config.load` merges over the file before `config.parse`. Rules: tables merge key by key; `projects` merges by `id` and `pipelines.<kind>.stages` by `name`; every other value, lists included (`command`, `worktree_setup`, role lists), replaces. An element with a new key is appended after the file's elements; `{"id": "x", "_remove": true}` (or `name`) removes one; an element without its key, or two with the same key, is a `ConfigError`. `null` removes a key; for a key that has a default the default applies again, and for a required key `parse` fails and the save is refused. `server` is file-only: it holds `state_dir`, where the overlay is found. The exceptions are `server.public_origin` and `server.local_network` (S§9.2), which the page sets and which are guarded. The page shows per value whether it comes from the file or the overlay, and "back to the file's value" (a guarded change when the value is guarded).
- **Validation.** The merged result goes through `config.parse`; a `ConfigError` is shown as written and nothing is saved. The write is atomic and mode 0600, as in 5C.1.
- **A save from old values.** `GET /api/settings` answers `base`, a digest of the file and the overlay, and the page sends it with the save. When either has changed since (another tab, a confirmed card), the save is refused with 409 and writes nothing: the page sends the whole overlay, so it would undo the other change.
- **Guarded fields.** Free is an explicit list: `usage`, `limits`, `term`, `retention` (`[retention]`, observability.md 4.4), a project's `tracker_project` (guarded while the project's `trust_tracker` is on: `automation.md` section 3), `state_in_progress`, `state_in_review` and `default_kind`. Everything else is guarded, including: every `command`; `roles`, `extra_allow`, `guard_plugin`, `plugins`; `worktree_setup`, `worktree_dir`, `branch`; a project's `repo`, `default_branch`, `tracker`, `author` and `auto_dispatch`; `laws`; the declared credential names; all of `pipelines`; and any removal of a table, project or stage.
- **Confirmation.** A save that changes a guarded field first answers 409 with the guarded paths, their old and new values and a `digest` (SHA-256 of that canonical list); the page shows them and sends the save again with `confirm: <digest>`. A static `true` would be no confirmation. Under the threat model above this makes the page show the change before it is made; it is not a defence against a program that holds the token.
- **What the marker covers.** The selftest marker hashes the role allow and deny lists, per-project `extra_allow`, the guard plugin, `plugins`, the caps and the roles pipelines use (S§10). A guarded change to one of those makes dispatch refuse until `switchyard selftest` passes again, and the page says so. A guarded change outside that set (a `command`, `worktree_setup`, `repo`, `auto_dispatch`, a stage's prompt) leaves the marker current: only the confirmation guards it. `selftest` itself checks the fixed forbidden set (S§10), not every loosening: an allow list gaining `Bash(rm:*)` passes it. The page states both limits.
- **Applying.** A saved overlay applies at the save (S§6.1 lists each setting, and the few that wait for a restart). **A restart that cannot happen yet** (SWYD-124): the page shows why beside its buttons, and, when the reason is an active run, offers `POST /api/restart {"when": "idle"}`: the server restarts by itself once no run is active, and until then the scheduler and the assistants start nothing without a click (the owner's clicks still work, and put the restart off). An assistant's answer waits for the owner's click meanwhile too, since it starts an agent. An open Settings panel reads the restart state again every 5 seconds and redraws only that part, so unsaved edits stay. `{"when": "cancel"}` drops it. A check that refuses the restart at that moment (a waiting run it would strand) drops it too, and the page says why. `POST /api/restart` (the page's; a model's `restart_server` only proposes it, `assistant.md` 3.5) is refused with port 0 (the new process would get another port) and while any run is active or setting up (`worktree_setup` runs inside an active run), except runs whose stage waits at the usage gate: they have no process and the new server goes on with them (docs/designs/usage-limit.md U8), so the restart is refused only when the saved config lacks their project or pipeline, changed its stages, or needs a new selftest. It sets a `restarting` flag that makes `dispatch`, `answer`, assistant starts and terminal opens refuse, re-checks for active runs under the runner's start lock, finishes the HTTP response, calls `Runner.shutdown()` and closes terminals, flushes stdout and stderr, then the main thread runs `os.execv(sys.executable, sys.orig_argv)`: the same interpreter, flags and arguments, the same pid and environment. Python's descriptors are non-inheritable (PEP 446), so the listening socket, event streams and SQLite handle close; stage process groups are not in play because none is active. A run waiting for an answer holds no process and is left alone by `Runner.recover()` in the new process. The page's event stream retries and finds the server. The endpoint file's temporary names are random (5C.1), so a stale one cannot stop the start.
- **Page.** A Settings section per config table, a field per value with its type and source, Save, and Save and restart.

### 5C.3 Setup from the page (P2m-3)

Owner request 2026-12-17: users should not have to fiddle with files or a terminal wizard; everything is set from the page, and nothing in setup should assume Plane. 5C.1 and 5C.2 already make credentials and the config's values editable on the page; what is missing is getting from nothing to a first run, and adding what the page can only edit today (a tracker, a project, an agent). `switchyard init` (S§9.6) stays as an optional shortcut and is changed in the same slice so that it no longer writes Plane unless asked.

- **No file is not an error.** `config.load_layers` treats a missing file at `--config` as an empty base for every command (today it raises, so every command, `url` included, exits 2). An existing file that does not parse is still an error: setup must not hide a broken config. `port` and `state_dir` take their defaults (8790 and `~/.local/state/switchyard`) when there is no file, and stay file-only, since the overlay lives in `state_dir`; so without a file they are not editable from the page, and an owner who needs another port writes a one-line file. With the empty base, `serve` starts when the merged config parses and otherwise starts in **setup mode**; `doctor`, `selftest` and `mcp` report "not set up yet: open the page" and exit 1 (`doctor` also runs the checks of what is set), `url` works, `service install` writes its unit.
- **Setup mode and the draft.** Setup mode starts no runner (nothing can dispatch) and answers only the setup routes, Settings and credentials. 5C.2's save validates the whole merged config, and `parse` needs an agent, a project and pipelines, so a first step such as "add the tracker" could not be saved alone. Setup therefore keeps its steps in a **draft**, `state_dir/setup.json` (same shape as the overlay, 0600, written as 5C.1 writes), checked piece by piece: a tracker table, a project and an agent are each parsed with their own checks (the functions `parse` calls), without the whole. In setup mode the running config is the empty base merged with the draft, so the credential routes of 5C.1 (which read the running config's declared names) and Check connection work the moment a tracker is in the draft, with no restart. **Finish** runs the 5C.2 save on the draft: the merged result goes through `config.parse`, the guarded confirmation lists every guarded value (commands, repositories, the standard pipelines, grouped), the overlay is written atomically, the draft is deleted, and the page offers Restart now. While the merged config does not parse for a missing part, the server stays in setup mode and the page lists what is missing; it never exits for that.
- **Trackers by kind, no Plane in the core.** An adapter describes itself as data and answers one new op (S§6.3). `DESCRIPTION` is a literal in the adapter's module, `{name, env, secrets, arguments}`: the names a `[trackers.<id>]` table declares (5C.1 rules apply, so the id is the adapter's `name`, which is also the prefix the names must carry; a second tracker of the same adapter is added in the file) and the arguments its command takes (`local` takes the path of its JSON file). It is data and not an op because a command may need its arguments before it can run, and the core reads it from the source without importing the module (S§D6: the core never imports an adapter). The op `projects` answers `[{id, name}]`, the projects the credentials can see. The page lists the adapters in `switchyard.adapters` that have a `DESCRIPTION` (today `plane` and `local`; `local` is a JSON file, useful for trying Switchyard without a tracker), the owner picks one and gives its arguments, and the page writes `trackers.<id>` (`command = [<this Python>, "-m", "switchyard.adapters.<name>"]` plus the declared names) to the draft. The credentials form of 5C.1 then appears for those names, Check connection runs `projects`, the owner picks a project from the answer (no id to copy), and the page runs `states` (5B.2: the project's own state names with their categories) and asks which state means work started and which means in review (the question `init` asks). An adapter that is not shipped (a command of the owner's) is added with a guarded `command` in the settings editor, as today; the wizard does not offer to run an arbitrary command.
- **Agents.** Claude and Codex are looked for on `PATH` (the checks of `doctor`, below) and shown found with their version, or missing with the install link. The chosen command goes to the draft's `agents.<name>.command` (guarded at Finish).
- **Projects.** The owner gives a repository path; the server checks it is a git repository, reads `origin/HEAD` for the default branch (as `init` does) and writes the project (`repo`, `default_branch`, `tracker`, `tracker_project`, the two states) to the draft. More projects are added the same way, and removed with the existing guarded removal.
- **Standard pipelines.** The package ships the standard `[pipelines.*]`, the role tool lists and the guard plugin id as data (`switchyard/defaults.py`: the table the design shows in S§6.1), and one button adds them to the draft. They are guarded values, so Finish's confirmation lists them as one grouped item.
- **Ready to run: the checks of `doctor`, as buttons.** `doctor`'s checks become one function returning structured results (name, status, the fix as data), and both `doctor` and the page print from it, so they cannot disagree; the page applies `doctor`'s `needs_config` and `applies` rules, and shows the checks that need a complete config (the selftest, which needs roles and caps from the pipelines) as waiting until Finish and the restart. The guard plugin and the hooks need only a project and so can be done earlier. Each failing item has its action, always the owner's click, never automatic, and each shows the exact command first:
  - *Guard plugin.* The page shows `claude plugin install <id>` with a Copy button and re-checks on demand. It does not run it (the command installs code from a marketplace); owner decision 2026-12-17: Switchyard installs no plugin for now. The same rule holds wherever the page offers a plugin (the per-agent and per-kind maps of 5F.3): the choices are the plugins `claude plugin list --json` reports installed, and an id that is not installed is not offered, and an id installed in several places is offered once; a plugin named in the file or the overlay that is not installed is shown as missing, with the install command to copy, and not installed by Switchyard.
  - *Hooks.* The repository's `.githooks` hard-code `main`, so the package ships the two hooks (a commit on, and a push to, the default branch) as templates with the branch as a placeholder, as package data (`pyproject.toml`'s package-data gains them; a copy sets mode 0755). The action writes `<state_dir>/hooks/<project id>/pre-commit` and `pre-push` with that project's `default_branch` filled in and runs `git -C <repo> config core.hooksPath <state_dir>/hooks/<project id>`, after a confirmation that names the repository and the path. It refuses when `core.hooksPath` is already set to something else (it shows the value; the owner decides) and never edits a repository's own hook files. `state_dir` is denied to agent stages (5C.1) and `enforce.deny_rules` already handles an absolute `core.hooksPath`, so an agent can edit neither the copies nor the setting (`git config` is blocked for every agent session). Because `doctor` only tests that the setting is set, the check gains a second part: it runs the project's hooks in a temporary repository (a commit on, and a push to, a branch named as the project's default) and reports whether they refuse; the page shows that result, so a project whose hooks do not protect its default branch is not reported ok.
  - *Repository on the git host.* When a pipeline opens pull requests (`output` `pr` or `design`), the check `gh repository` runs `gh pr list --limit 1` in each project's repository and reports a failure with `gh`'s own words and what to do (S§7.1 says when a dispatch is refused for it).
  - *Selftest.* A button runs `selftest.run` on a background thread and streams its lines to the page. The confirmation says it starts real agent sessions and uses a few turns of the plan. It refuses while a run is active or another selftest runs, and writes the marker as the command does. The selftest builds its own scratch repository and hooks (S§10); it never reads the project's `core.hooksPath`, which is why the hooks check above is separate.
- **API and trust.** `GET /api/setup` (the list above with each item's status and what is missing), `POST /api/setup/tracker`, `POST /api/setup/projects` (the tracker's projects), `POST /api/setup/states` (a project's states), `POST /api/setup/project`, `POST /api/setup/defaults`, `POST /api/setup/finish`, `POST /api/setup/hooks`, `POST /api/setup/selftest`. All are the page's only (403 for the MCP header or a cross Origin, no MCP tool, no pending-action form), like 5C.1 (a model may propose a 5C.2 save or restart, but no setup step: `assistant.md` 3.5); the draft is never merged outside setup mode; and Finish goes through the 5C.2 save with its validation, guarded confirmation and atomic 0600 write. The threat model of 5C is unchanged.
- **`init`** asks which adapter (the same list), reads `DESCRIPTION` for the declared names and `projects` for the project, and writes the same keys the page writes (to a file, as today); its Plane-specific code goes.
- **Not in this slice.** Editing or adding stages and prompts, installing a plugin, other operating systems, a tracker other than the shipped adapters in the wizard, `port` and `state_dir` from the page, and a first-run flow for a remote host (the page is reached over the same SSH tunnel as today).

## 5D. Unattended dispatch (P3)

Owner decision 2026-12-17: P3 is built before P2d and P2e (after P2g to P2j and P2m-3, 5C.3), once the first real run (P2c-4 AC5) has been done by hand (this is an exception to "each phase starts when the owner accepts the previous one", S§12). What P3 adds is a scheduler and the pilot measures. Most of what S§12 lists for P3 exists since P2c-3: `limits.max_parallel` and `max_parallel_per_agent`, the usage gate before every stage with its unknown-reading rule (D11), and `dispatch_refused` events naming the gate. The scheduler is a caller that is not the owner's click, so every gate that holds for an owner-started run must hold for a run nobody is watching.

### 5D.1 Changes to existing code

- `Runner.dispatch(project_id, task_ref, wait=False, trigger="owner", quiet=False)`. `trigger` (`"owner"`, `"auto"`, or `"assistant"` for a start or send back that a project's assistant made without a card, `assistant.md` 8.3) is written into the `run_started` event and shown in the run detail; the delegation record in the PR body says "started by the scheduler" when it is `auto` and "started by the assistant" when it is `assistant`. Both count against `max_auto_runs_per_day`, and `max_unreviewed` and the pause hold both. A pending action's Confirm and the page's Run button are `owner`. With `quiet=True` a refusal is returned and no `dispatch_refused` event is written (the scheduler decides, 5D.2); the owner's click is never quiet.
- The runner exposes `slots_used()`: the runs in `Runner.active`, the set `gate_start` counts (a run waiting for an answer holds none).
- Config: `[limits]` gains `max_unreviewed` and `max_auto_runs_per_day` (5D.5). A project with `auto_dispatch = true` must name `state_in_progress` and `state_in_review`: without them an unattended run is invisible in the tracker, and the config is refused at start.
- `githost.prs_of_branch` asks for `number,state,mergedAt,closedAt` (`gh pr list --json closedAt` exists). Fake `gh` in the tests returns them. `--head` matches a branch's name only, so a cross-repository pull request (`isCrossRepository`) is dropped unless its `author` is the account `gh` is signed in as (kept for an `origin` that is a fork). It asks for up to 1000; a full list is a git error, since the run's own may be cut off.
- New event kind `pr_closed {state, at, base}` (`base`: the branch it was merged into, or null); `owner_action` also records `pause auto-dispatch`, `resume auto-dispatch` (no `run_id`); `run_started` carries `trigger`. S§6.4's list and `store.EVENT_KINDS` are updated with the code.

### 5D.2 The scheduler

One `Scheduler` in `switchyard/scheduler.py` with a thread that calls `tick(now)` every 60 seconds (S§7.1 step 1; the clock is a parameter, as in `Pending`). It starts in `serve()` whenever runs are configured. A tick has two duties:

1. **Observe** (always, not paused): the PR observer of 5D.4.
2. **Dispatch** (only for projects with `auto_dispatch = true`, and only while not paused): the rest of this section. A project's `auto_dispatch` and the removal of a project apply at the save (S§6.1): once it is answered the scheduler starts, approves, merges and marks nothing under the old setting.

**Candidates.** The tasks of the collector's last read whose `ready` flag is set (`is_ready`, 5B.2); the scheduler's read passes no `limit`, so none is cut off. The list may be 60 seconds old, so `dispatch` fetches the task again and checks every gate itself. A candidate must also pass the scheduler's own filters, which are only these: the **loop guard**, the **backlog gate**, the **daily cap** and the **pause**.

**Loop guard (once per entry into the ready state).** The scheduler uses no tracker timestamp. A task that has a run is not a candidate until the scheduler has seen it not ready after that run's end: when a tick finds a task with an ended run not ready (it is in review, done or such), it writes `task_rearmed {run}` once for that run; the task is a candidate again only if its latest run has a `task_rearmed` event or it has no run. After a run Switchyard sets `in_review` before it ends the run, so the normal cycle is: run, in review, tick sees it not ready (rearmed), owner moves it back to ready, a later tick starts it. If the state write failed or `state_in_review` is not set, the task stays ready, is never seen not ready, and is never started again by the scheduler: a stall, not a loop, and the page says "ran at <time>; the scheduler waits until the task has left the ready state and come back". If the owner moves a task out and back within one collector read (about a minute), the scheduler misses it; the same message shows and the owner's Run click starts it. Both failures are in the safe direction, and neither depends on `updated_at`, which `Task` does not carry and the `local` adapter never moves.

**Per tick.** (a) Stop at once when the pause flag is set, `Server.restarting` or `Runner.restarting` is set, or `Scheduler.stop()` was called. (b) Free slots = `max_parallel` minus `slots_used()`; none, nothing is attempted. (c) Candidates are ordered least recently attempted first (a task never attempted first), then in the order of the collector's list, and at most 5 are attempted per tick, so a few stuck tasks cannot starve the others and a tracker outage costs at most 5 reads a minute. (d) For each attempt, under `Scheduler.lock`, the pause flag is read again and `dispatch(..., trigger="auto", quiet=True)` is called; the Pause handler takes the same lock, so once the Pause request has answered no further run is started. (e) A tick ends when the slots are used up.

**What a refusal does**, by the scope of its gate (the gate names are those of `Runner.dispatch`):

| Gate | Scope | The tick |
|---|---|---|
| `is_ready` (including a tracker read failure), `pipeline`, `criteria`, `claim` | the task | skips the task |
| `project`, `selftest`, `hooks_path`, `fetch` | the project | skips the project for this tick |
| `gh_remote` | the project's tasks whose pipeline opens a pull request (by the listed kind, or `default_kind`) | skips those for this tick; its report tasks are attempted |
| `usage`, `concurrency` | the author agent | skips every project of that author for this tick |
| `restarting`, `start`, a gate not in this table | the server | ends the tick, records nothing |

The scheduler's own filters (loop guard, backlog, daily cap) skip the task or the project the same way. Refusals are recorded as `dispatch_refused` events **when the gate of a task changes**, not when the message does (a usage message carries percentages that change every minute): the scheduler remembers the last gate per task in memory and writes an event for a task when it is first refused or the gate differs, with the current message. A project-level refusal (`backlog`, `daily`) has `task_ref: null`. The memory is lost at restart (one more event). The messages, current each tick, go to `/api/state` (5D.3), not to the store.

**Failure handling.** A tick catches an exception per candidate and per duty, logs it, keeps it as `last_error` in the state, and the thread goes on; the next tick runs. `Scheduler.stop()` sets a flag and joins the thread with a 5-second bound; `serve()` calls it before `Runner.shutdown()`, including on the path of `exec_self`. A tick in flight at that moment starts nothing more (it checks the flag under `Scheduler.lock` before each dispatch, and `gate_start` refuses under the runner's lock when `Runner.restarting` is set).

**Gates it leaves to `dispatch`.** Whatever P2d and P2e add (a design PR merged, a dependency's PR merged) is a gate in `dispatch`, never in the scheduler; a kind without a pipeline is already refused by `pipeline`.

### 5D.3 Pause, state and the page

- `state_dir/scheduler.json` holds `{"paused": bool, "reason": str, "crossings_seen": int}`, written with the atomic 0600 writer of the settings. A missing, unreadable or malformed file, or a non-boolean `paused`, means paused. The initial state is paused, so switching `auto_dispatch` on (a guarded change) starts nothing until the owner presses Resume. The state persists across restarts, including after a crash or reboot: an unpaused scheduler resumes unattended starts without anyone present. That is what unattended means; an owner who does not want it leaves it paused or switches `auto_dispatch` off.
- **A gate crossing pauses it.** Each tick, before dispatching, the observer step looks at `run_audit` events beyond `crossings_seen`; if one has `crossing: true` the scheduler writes `paused: true` with the reason ("run <id> crossed a gate: …") and advances `crossings_seen`. Resume does not rewrite `crossings_seen`, so the same crossing does not pause it again.
- `POST /api/scheduler {paused}` is the page's only (403 for the MCP header or a cross Origin, 401 and 403 as every POST, 409 while `Server.restarting`); no MCP tool maps to it and it has no pending-action form, so a model cannot start unattended work. It writes the file and an `owner_action`.
- `/api/state` carries `scheduler`: `{enabled: [project ids], paused, reason, last_tick, last_error, observer_error, waiting: {"<project>/<ref>": {gate, message}}, merge: {"<run or workflow id>": why}}`. `enabled` names the projects with `auto_dispatch`, `auto_done`, `auto_approve` or `auto_merge`; the pause holds all four. `merge` holds why `auto_merge` does not merge a pull request (`automation.md` section 4); it is empty while paused. `waiting` holds why a ready task is not started and why `auto_approve` does not approve an unstarted one (`automation.md` section 3). The page shows an Auto lamp in the header (off, paused, running) with Pause or Resume, and on such a task the reason.
- A restart (5C.2) is refused while a run is active (one that waits at the usage gate does not count: docs/designs/usage-limit.md U8), and an unattended scheduler keeps runs active; the refusal text then says "pause auto-dispatch first", and Pause plus waiting for the runs in flight is the way to restart.

### 5D.4 Reviews awaiting the owner and the PR observer

- **Awaiting the owner** counts: runs waiting for an answer, and runs that ended `review_ready`, `checks_failed` or `capped` with a `pr_created` event, no `pr_closed` event, and an end less than 30 days ago. A run with no PR (a `report` pipeline, or no commits) is never counted: nothing of it waits for a merge. A branch counts once, for its newest run with a PR; a sent-back run counts whatever its outcome, and the run it was sent back from stops counting when it starts (`docs/designs/send-back.md` B8).
- **Backlog gate.** The scheduler starts nothing while the count is at least `limits.max_unreviewed`; one project-level `dispatch_refused` names `backlog`. The owner's click is not held by it. Review capacity, not CPU, is the bottleneck (S§14.2, `max_parallel`).
- **Daily cap.** The scheduler starts nothing while `limits.max_auto_runs_per_day` runs with `trigger: "auto"` started in the last 24 hours (gate `daily`). The tasks the scheduler picks are chosen by whoever can mark a task ready; the cap bounds what an unwanted mark can cost.
- **Observer.** For each run counted above, in order of least recently observed and at most 10 per tick and once in 5 minutes per run: `gh pr list --head <branch> --state all --json number,state,mergedAt,closedAt`. `--head` matches the branch's name only, so every read of a branch's pull requests also asks for `isCrossRepository` and leaves out a fork's (SWYD-87: on a public repository anyone can open one under the same name). When PRs exist and none is `OPEN`, the observer writes `pr_closed {state: MERGED or CLOSED, at}` once on every ended run of the branch (`docs/designs/send-back.md` B9; a PR reopened later is not followed). A `GitHostError` leaves the run counted (the gate fails closed, since an unreadable PR may still wait), is shown as `observer_error` and written once as a `git_error` event until it clears.
- **Observer, a design's pieces (SWYD-79).** The observer also looks at the branches of the children of an `implementing` workflow: of each child that is not dropped, the branch of each of its ended runs that has no run seen merged into the default branch (SWYD-87: a merge of one branch of a piece does not stop the look at its others), whatever the outcome and whether or not there is a `pr_created` event, with the same pace and per-tick limit. The owner can open the pull request of a run that pushed nothing. For such a branch only a merge into the default branch is written (`pr_closed` with `state: MERGED` on every ended run of the branch, also one that already has a `pr_closed` for an earlier, closed pull request); no pull request, a closed one or a merge elsewhere writes nothing and is looked at again, and while any pull request of the branch is open nothing is written, also beside a merged one (SWYD-87: the open one may hold commits the merge does not). Running a piece and the pieces after it, and Mark done (5D.7), read such a branch the same way while its merge is not recorded; a recorded merge stands for running them, and Mark done alone asks again. Two limits: these branches are looked at only while the workflow is `implementing`, so once it is `ready` a later merge on another branch of a piece is recorded only if that branch has a pull request that waits for the owner (Switchyard's, with no `pr_closed`, of a run ended less than 30 days ago), and not, for example, one the owner opened; and a branch with a recorded merge is not looked at again for a later pull request that Switchyard did not open. The first limit also holds for a merge held back by an open pull request: when the workflow becomes `ready` before that one closes (the piece's newest run ended `review_ready`, or a run on another branch was seen merged), the held merge is recorded only if the branch has such a waiting pull request; otherwise it is not recorded. These runs do not count as awaiting the owner. They have no age limit, so a tick looks at the pull requests that wait for the owner first and at these with what is left of the limit.
- **Observer, what a merge holds (SWYD-79).** A `pr_closed` says that the run's pull request is closed; its `state` says whether the run's commits were merged. A `pr_closed` `MERGED` is written only on the runs whose commits are in a merged pull request of the branch (also an exception to "every ended run" above). A run that Switchyard pushed (its `publish` step has a `pr_url`) is in it, unless that step could not read the commit the run ended at (`publish.head` is null: a send back then has the `pr_url` of its pull request although nothing of it may have been pushed); so is a run with no known commit. For any other run, the commit it ended at (`publish.head`, or the `head` of its last `stage_ended`) must be the pull request's head (`gh pr view --json headRefOid`) or an ancestor of it; a head that is not in the repository is fetched from `refs/pull/<number>/head`, since the branch may be deleted; a fetch that fails is a `GitHostError` (nothing is written, and it is tried again), and a head that is still not there holds nothing. A run left out gets `pr_closed {state: CLOSED, at, base: null, left_out: true}`: it is not counted as awaiting the owner, is not looked at again for that and has no Send back, it is not covered (5F.1) and stays in Needs you, and no owner review time is counted on it. When the merge holds the commits of no run of the branch (the owner rebased or amended them), nothing tells which are missing, and every run is told.

### 5D.5 The pilot measures

S§12 P3 AC3. The run detail gains a Pilot block and the Running panel a total line:

| Measure | Source |
|---|---|
| outcome | the run row |
| turns and seconds per stage against the caps | the stage rows (shown since P2c-4) |
| trigger | `run_started` |
| owner interventions | the run's `owner_action` events (answer, stop, remove worktree) |
| owner review time | `pr_closed.at` minus the run's `ended_at`, observed (as coarse as the observer); counted on one run of a branch, of those with a `pr_closed`, without the runs left out of a merge (also one told of an earlier, closed pull request): the newest with a `pr_created`, or when none has one the newest |
| gate crossings | the run's `run_audit`, summed over all runs |

The total line reads "N runs, M review_ready, crossings: K", K in the failure colour when not 0.

### 5D.6 Configuration and trust

`[limits] max_unreviewed` (integer, default 3) and `max_auto_runs_per_day` (integer, default 6); both are the author's estimates, next to `max_parallel` in S§14.2, replaced by pilot data. 3 awaiting runs is one full parallel batch (2) and one more, so the gate binds when the owner is not keeping up, not when the runs merely overlap. `auto_dispatch` stays a per-project bool, default false, guarded.

The one human decision before an unattended run is the mark that makes a task `ready` (`plan_approved`, the Plane label `agent-ready`). Anyone or anything that can set it (Plane write access, a model with a Plane tool) starts an agent run within a minute while the scheduler is running. What stands between that and harm: `auto_dispatch` is off by default and guarded, the scheduler starts paused, the selftest marker and the guard apply to every run, usage ceilings, `max_parallel`, the backlog gate and the daily cap bound the volume, and a gate crossing pauses it.

### 5D.7 Mark done (the owner's click)

Agents and Switchyard's runs never set a closed state (the law "no Done by agents", 5B.3); Switchyard sets one without a click only under the project's setting `auto_done`, which makes the same checks (`automation.md` section 5). Without it, after a merge the owner moves the ticket by hand. P3 gives the page a button for it, so that the click is the owner's and nothing else is needed:

- A task shows **Mark done** when the observer has written `pr_closed` with `state: MERGED` for its latest run (Switchyard's pull request, or for a design's piece one the owner opened: 5D.4), or, for a design's piece whose latest run has ended (in both, the latest run that was not left out of a merge: 5D.4), for any run of the piece with a merge into the default branch (the branch Mark done then checks again; for a design's piece only a merge into the default branch counts, here and where the page says the piece is merged; a merge of the latest run that was recorded without `base`, from before it was stored, still counts, and Mark done reads the base again), and the task is not already in a `completed` or `cancelled` category.
- `POST /api/tasks/<project>/<ref>/done` is the page's (401 and 403 as every POST, 409 while restarting); a model proposes it (`mark_task_done`, `assistant.md` 3.5), and the owner's click performs it, or a permission the owner gave: the project's `assistant_may` with `done`, for that project's assistant (8.3), with the same checks. The ticket comment then says the assistant marked it. It checks the merge again with `gh pr list --head <branch> --state all` at click time (the stored event can be old) and answers 409 when no PR of the branch is merged, or, for a design's piece, while one of them is open (5D.4).
- The project names the state in `state_done` (a guarded setting, like `state_in_review`); without it the button is absent. `tracker.set_state` and the adapters keep refusing closed states, except for a request that carries `allow_closed: true`, which only this route sends, and `auto_done` only under the project's setting; an adapter refuses a closed name without it as before.
- The route comments on the ticket ("Marked done by the owner: PR #n merged"), writes `owner_action {action: "mark done", ref, prs}` and leaves the run as it was. It is not a gate crossing: the audit looks at runs, and the owner made the move.

### 5D.8 Not in P3

Quiet hours; priorities (the tracker's order is not read); an automatic retry of a run that failed (S§7.4: the owner moves the task back); raising `max_parallel` (needs the pilot data); following a reopened PR.

## 5E. Model and effort per kind of work

Owner request 2026-12-16: models and effort should be set per kind of work (design, investigation, implementation, review and so on) from the settings, and Switchyard should be able to pick them itself. Today a stage may carry `model` and `effort` (S§6.1), passed as `--model` and `--effort` (S§7.2); a pipeline is already per task kind, but the values are set stage by stage in the file and nothing records which model a stage actually ran on.

### 5E.1 Kinds of work and the table

- A stage gains an optional key `work`, one of a fixed list: `design`, `investigate`, `implement`, `fix`, `review`, `check`. `work` is added to `STAGE_KEYS` and `parse_stage` rejects any other value. A stage without `work` takes nothing from the table. The shipped sample sets: stage `author` to `implement`, stage `fix` to `fix`, stage `investigate` to `investigate`, stage `defect_review` to `review`, stages `criteria_check` and `final_check` to `check`; P2d's design stages will use `design`. The standard pipelines of setup and the built-in design pipeline carry these keys (SWYD-75); every stage of the design pipeline, its reviews too, is `design`, so their models follow `[work.design]`, not `[work.review]` or `[work.check]`. A config that holds its own copy of the pipelines is left as it is. A row with a value that no stage of any pipeline uses is a warning of `doctor` and the setup page (check `work rows`), by name.
- A new top-level table `[work.<name>]` for those names holds `model`, `effort` and optionally `auto` (5E.2). `work` is added to `config.SECTIONS`, and `check_keys` runs on each row and on the tables inside `auto`; an unknown name or key, at any depth, is a `ConfigError`.
- **Values reach argv, so they are checked** (stage values too, which the same builder takes): `model` must match `[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]*` (`@` and `/` so that a Vertex id or a Bedrock profile name is not refused) (no leading `-`, no whitespace, so a value can never be read as another option), and `effort` must be one of `low`, `medium`, `high`, `xhigh`, `max` (the list `claude --help` documents; Codex stages are P4). I did not verify how the CLI parses an option-like value after `--model`; the check makes that moot. A typo that passes the check, such as an unknown alias, still fails inside the CLI and the stage reports it.
- **Precedence**, per value: the stage's own `model` or `effort`; else the table row of the stage's `work`; else nothing, so the CLI's own default applies (the owner's `~/.claude/settings.json`). `model` and `effort` resolve independently. This is a change to the Claude stage argv builder's input only: `--model` and `--effort` still appear only when a value resolves.
- **Model names are the CLI's.** Switchyard keeps no list of them: `claude --help` documents `--model` as an alias (`sonnet`, `opus`, ...) or a full name.
- **What ran is recorded.** The stage row gains `model` and `effort` (what was passed, null when not), `model_seen` (the `model` field of the `init` line; the research doc says the line carries it, and the init parser, which reads only `session_id`, `claude_code_version` and `plugins` today, gains it, null when absent) and `model_reason` (`base`, `usage` or `size`, with the reading or the count that decided, null with no `auto`). S§5's stages table lists the four columns. `Store.add_stage` takes `model`, `effort` and `model_reason`, and `update_stage` accepts `model_seen`. An existing store gains the columns at open: `PRAGMA table_info(stages)`, then `ALTER TABLE stages ADD COLUMN` for each one missing (the schema script only creates missing tables today, so this is new). The run detail shows them, so an owner who set nothing sees which model the CLI chose. There is no new event kind: the stage row holds what a `stage_model` event would.

### 5E.2 Automatic choice

`[work.<name>] auto = { low = {model, effort}, high = {model, effort}, low_at_pct = 60, high_at_criteria = 8 }`, every key optional (an empty `auto = {}` means "never change the base"). `low` and `high` hold the same checked `model` and `effort`; `low_at_pct` is a number from 1 to 100 and `high_at_criteria` an integer of 1 or more (booleans and strings are errors). A pure function of three inputs, with no model call:

1. The usage of the stage's agent: for each window with a fresh reading (the runner's `usage_readings` and the freshness test of `usage_gate`, S§12 D11, moved into one helper `fresh_readings(agent)` so the gate and `auto` cannot differ), compare that window's `used_pct` with `low_at_pct`; if any fresh window is at or over it, the stage takes `low`. A stale or missing window counts for nothing.
2. Otherwise, if the task has at least `high_at_criteria` acceptance criteria (`task.criteria`, which every run has, since dispatch refuses a task without), the stage takes `high`.
3. Otherwise the base (stage, then row), and `model_reason` is `base`.

Usage wins over size, because the usage gate is the thing that keeps the plan from running out. `low` or `high` replaces only the values that came from the row: a stage's own `model` or `effort` is never changed, and when `auto` changes nothing for that reason `model_reason` is `base`. A value `low` or `high` does not name keeps the base. It is evaluated once per stage, when the argv is built, and not again after a wait at the usage gate (S§7.2's refused stage waits without using the caps). An `answer:` stage, which resumes the same session, reuses the model and effort of the stage it resumes and does not evaluate `auto`: a model change in the middle of a session is not wanted. `auto` is not a gate: it never refuses or delays a stage; the usage gate (S§7.1) does that.

Why rules and not a model that chooses: a model call per stage spends the plan it is meant to save, gives a different answer on the same input, and cannot be tested. The rules are free, fixed and covered by unit tests. A future signal (diff size after `author`, the findings count before `fix`) is a new key, added with its own test.

### 5E.3 Settings and the page

- `work` is a config table; the overlay (5C.2) merges it key by key at every depth, so the page, which sends a whole copy, can change `low.model` and keep the file's `low.effort`, and `null` removes a key. It is **free**, except the rows `review` and `check`, which are guarded: a row only picks a model for a stage that already runs inside the guard (roles, tool lists and caps are unchanged, and the selftest marker, which hashes those, does not cover it), but a cheaper model on the cold reviews and the criteria check weakens the quality gates the laws require, and that should take a confirmation. The code change: `work` joins `settings.FREE_TOP`, and `is_guarded` returns true for a path under `work.review` or `work.check` (today every top key outside `FREE_TOP` is guarded, so without the change `work` would be guarded entirely). A stage's own `work`, `model` and `effort` stay guarded as part of `pipelines`.
- The Configuration part of the Settings drawer shows a "Work" section, one row per kind with model, effort and the `auto` keys, with the source of each value.
- The run detail shows, per stage, the model and effort passed, `model_seen` and `model_reason`.

### 5E.4 Not in this slice

Per-project tables, per-task overrides, a token or cost estimate, and any signal that needs a model call.

## 5F. The lifecycle from the page

Owner requests 2026-12-17, after the first real run (an `investigate` run on SWYD-27): everything is doable from the Switchyard page, with user input only to add missing context, answer questions and approve; approval is Switchyard's own and is mirrored to the tracker; an investigation is not a plain report but may propose follow-up work; plugins are configurable; and a whole chain may later run without intermediate approvals (planned here, built later). What the first run showed: a finished run sat in a collapsed fold, its recommended fix went nowhere, and `agent-ready` had to be added in the tracker.

### 5F.1 Approval (P2h)

- **Approval is Switchyard's record.** A new table `approvals`, primary key `(project, task_ref)`, one row per task: `state` (`approved` or `withdrawn`), `by` (`owner`, `policy`, or `assistant`: a project's assistant under `assistant_may`, `assistant.md` 8.3, with `run_id` and `rule` null; its history is the `policy_action` events), `at`, `run_id` and `rule` (both null for the owner; for `policy`, `rule` names the policy, and `run_id` is the originating run of a chain's approval, 5F.4, and null under `auto_approve`), and `mirror` (`ok` or `pending`: whether the tracker's ready mark matches `state`). A row is changed, not stacked; the history is the `owner_action` events. A task approved by hand in the tracker has no row (the label is its own source). `is_ready` becomes a pure function `is_ready(task, approval)`, `approval` being the task's row or none: the task is in a backlog or unstarted state, and its row says `approved`, or it has no row and the tracker reports `plan_approved`. A `withdrawn` row withdraws whatever the tracker's mark says (the mark may be a copy not yet removed, or a read some seconds old), and stays so until the owner approves again; a mark set by hand after a withdrawal does not undo it. The tracker's mark counts only for a task Switchyard has no record of. The store reaches it through `Collector` (which passes the set of approved refs of the project) and `Runner.dispatch`; three places that read `task.plan_approved` today change: the runner's refusal text (`runner.py`, which says "is not marked plan_approved"), the task drawer's lamp (`app.js`, which shows `plan_approved`) and `/api/state`'s `ready`; the page shows whether approval came from the page, the policy or the tracker. S§6.3, S§7.1 and O2, which say the label is the approval, are edited with this slice.
- **An approval lapses when the task's text changes (owner decision 2026-12-28, SWYD-98).** An approval Switchyard records stores `digest` (a column of `approvals`, null for a withdrawal): the SHA-256 of the title, brief and criteria as the tracker's `fetch` gave them at the click, not as the page last showed them. Approvals of one task read and record one at a time, so one that read the text before an edit is not recorded over a later one. Readiness compares it with the task as it is now. When they differ the task is not ready whatever the tracker's mark says (the mark is this approval's own copy), a run is refused at `is_ready` saying the text changed, and the page says so on the task and offers **Approve** again, which records a new digest. The row is not rewritten by a lapse, so a text put back to what was approved is approved again. An approval recorded before digests were stored has none and stays valid. A task made ready only by a label set by hand in the tracker has no record and does not lapse; on a public GitHub repository the label alone does not approve (`docs/designs/github-tracker.md` G5). What does not ask for approval (a design's revision or retry, a design's piece, Send back) does not ask about a lapse either. The page's board judges the text of the last `list` (an approval's own `fetch` updates the listed task and the drawer's cached one, and a read that was in flight does not put the older text back); a `list` answer that leaves out the brief or criteria (S§6.3 allows it) cannot be compared, so the approval stands on the board and the run's gate, which reads with `fetch`, decides. An edit a model makes (`assistant.md` 8.3, Its own tasks) is the exception to two of these: the lapse is written into the row, so a text put back is not approved again, and a task approved only by the tracker's mark lapses too.
- **Who may approve (owner decision, SWYD-60).** The owner, and an interactive session the owner started themselves and has told to approve, which does it through the page's API as the owner. No agent that Switchyard runs may on its own: not a stage, not an assistant, and nothing over MCP but what follows. A model may propose an approval or a withdrawal over MCP (`assistant.md` 3.5): the card shows the task's text and pins its digest, and the owner's click on the page approves, recorded as `by = "owner"`; a text that changed since the card is refused. The one other way is a permission the owner gave: a project's assistant whose `assistant_may` has `approve` approves and withdraws that project's own tasks without a card, an approval only of a trusted task with acceptance criteria, recorded as `by = "assistant"` (`assistant.md` 8.3). It lapses like the owner's and no setting records it again. Switchyard itself records an approval without a click only under the project's setting `auto_approve`, with `by = "policy"` (`automation.md` section 3); that is history in `policy_action` events, not `owner_action`. Otherwise the decision stays the owner's, given to that session in words; Switchyard cannot tell the session from the page, so its approval is recorded with `by = "owner"` like a click.
- **Mirror.** A new tracker op `mark_ready` (`project`, `ref`, `ready`: true or false) sets or removes the tracker's ready mark, with a wrapper in `tracker.py`, and in both adapters' op lists (the `local` adapter sets `plan_approved`; the Plane adapter adds or removes the label named by the environment variable `SWYD_PLANE_READY_LABEL`, default `agent-ready`). The Plane adapter has no write to labels today: it reads label names to ids and writes only comments and states. `mark_ready` reads the work item and sends its whole `labels` list back with the one id added or removed, so an edit the owner made in between is lost if it falls in that window (read right before the write; last write wins); that Plane's REST API accepts `labels` in an update is [U], as is `parent` (6.5), and the adapter test is against a new recorded response. Approving or withdrawing writes the store row with `mirror = pending`, calls the op, and sets `mirror = ok` on success. A failure leaves `pending`, is shown on the task ("approved here, not yet marked in the tracker"), and is retried by the collector's refresh loop after its read (not inside `read_tasks`): at most 3 rows per refresh, a row at most once a minute, doubling to 10 minutes after a failure, on its own thread so a slow tracker never holds up the refresh, and given up on after 8 failures (the page says so; the owner's next Approve or Withdraw on the task tries again at once), so Plane's 60 requests a minute (S§6.3) are not spent on retries. A change and its tracker copy, and a retry, run one at a time under one lock, and a copy reads the row as it is when it runs, so copies cannot land out of order. A second click on the state a task is already in changes nothing. The store is the source of truth; the tracker is a copy. An approval stays until it is withdrawn or the task's text changes (below): a task that returns to a backlog or unstarted state after a failed or stopped run is ready again; P3's loop guard (5D) is what keeps the scheduler from running it again unasked.
- **The page.** A task that is not ready shows **Approve** and **Approve and run** (the second approves, then dispatches as a Run click would, with every gate checked); a ready task, and one whose approval lapsed, shows **Withdraw** (a lapsed approval left on record would approve the task again when its text is put back). The routes `POST /api/tasks/<project>/<ref>/approve {run?: bool}`, `/withdraw` and `POST /api/runs/<id>/reviewed` are the page's: 403 for a cross Origin, and over MCP each makes only a card (`approve_task`, `withdraw_task`, `mark_run_reviewed`; `assistant.md` 3.5) that the owner's click performs. "No agent that Switchyard runs can approve" rests on two things, the header check and the fact that a stage cannot read the token (`state_dir` is denied to stages, 5C.1); the header alone would not stop a process that holds the token, as 5C's threat model says (the law holds: an agent never marks work ready on its own decision). Both write `owner_action {action: "approve" | "withdraw", ...}`; an approval is refused for a task that is not open.
- **Finished runs are seen.** A run that ended `review_ready` shows in Needs you as a card "SWYD-27 finished: ready for your review" with the PR link when there is one, **Open** (the run detail, which renders the report as Markdown) and **Reviewed**, which writes `owner_action {action: "reviewed", run_id}` and removes the card. At most the 10 newest unreviewed runs show; older ones stay in the recent-runs fold. The card is a new piece of the page (Needs you is built from sessions and runs that need an answer today). When P3's observer (5D.4) exists it will also remove the card of a PR run whose PR closed; until then a card goes only on **Reviewed**. A run that ended badly (`checks_failed`, `capped`, `failed`, `design_change`) has the same **Reviewed** button in Needs you, and also leaves it when a seen merge covers it. A merge covers the newest run of the task with a `pr_closed` `MERGED` (into whatever branch, but for a design's piece only into the default branch, or one recorded without `base`; also of a pull request you opened: 5D.4) and the task's runs made before it; a run made after it is not in what was merged and stays, as does an earlier one that was left out of a merge (5D.4). "Made" is the order the rows were written, not the start time, since a clock can be set back. This does not depend on Mark done (5D.7): a newer run hides that button and leaves the older, merged ones covered. Reviewed does not change what the scheduler counts as awaiting review (5D). A branch shows once: a run that was sent back is not listed, and the newest run of the branch is, also when it was stopped (`docs/designs/send-back.md` B8).
  **One row per task (SWYD-39; the author's recommendations, for the owner to accept or change).** A run is *superseded* when a later run of the same task (of the same piece, for a design's piece) ended `review_ready`: that is the run to read now. Its row says "N earlier runs of it" and opens them as a list, newest first, each with its outcome, when it started and ended, its pull request and a link to its report, so nothing is hidden without being listed. A later run that failed, was stopped, hit a cap or is still going does **not** supersede an earlier run that waits to be read: both show, because the later one has nothing to read in place of it. Reviewed on the latest ready run removes its row and the rows of the runs it superseded (whether the latest was read does not matter to what it supersedes); it records one `owner_action` for that run only, as before. The earlier runs are not recorded as superseded: the rule is computed from the runs, so no event is needed and nothing is lost if it changes. The run drawer lists the runs of its task, oldest first, each with how it began: who started it (`run_started.trigger`: you, the scheduler or the assistant) and the outcome of the run before it; the store records no other reason, so a rework or a restart is not named as such.

### 5F.2 Outcomes and proposals (P2i)

- **A pipeline ends with a report and, optionally, proposals.** The run's output is as today (`pr` or `report`); in addition, a stage that is asked to may end with the heading `## Follow-ups` and one fenced `json` block holding a list of objects `{"title", "kind", "brief", "criteria": [...]}`. `kind` must name a configured pipeline. The `investigate`, `design` and `deliver` prompts say when to propose: only when the finding names concrete work.
- **Parsing is strict and never fatal.** `verdict.py` gains `parse_followups(text)`. It scans the text itself and does not use `verdict.section`, which ignores code fences: a `## Follow-ups` heading inside a fenced block (an agent quoting a file it read) never counts. It takes the last heading outside fences and the first fenced `json` block under it. The text parsed is the output of the pipeline's stage named by the new pipeline key `proposals_from` (default: the first stage, which for `deliver` is `author`, for `investigate` the `investigate` stage; the reviewers' output is never parsed). A block that is not a list, an entry missing a key or of the wrong type, an unknown `kind`, a title over 200 characters or with a line break (a break becomes a space), a brief over 8000, a criterion over 500 characters, or more than 10 criteria is dropped with the reason in a `proposals_invalid` event, and the report is kept whole. At most 10 proposals per run.
- **Store.** A table `proposals` (`id`, `run_id` referencing `runs`, `seq`, unique on `(run_id, seq)`, `title`, `kind`, `brief`, `criteria` as JSON, `status`: `proposed`, `approved`, `dismissed`, `task_ref` null until created, `created_at`). The tables are new, so `CREATE TABLE IF NOT EXISTS` makes them and no migration is needed (as 5E's columns do need one). The rows are written in `Runner.finish`, in their own transaction with their event, written just before the `run_summary` event and before `run_ended` (a crash in between leaves the report without its proposals: the run is `failed` at the next start, as for any crash), so a failure cannot leave a run ended with its proposals lost and no event. The new event kinds (`proposals_created`, `proposals_invalid`, `proposal_approved`, `proposal_dismissed`) are added to `store.EVENT_KINDS`, which refuses an unknown kind; `owner_action` gains the actions `approve`, `withdraw` and `reviewed`.
- **The page.** The finished-run card (5F.1) and the run detail list the proposals, each editable (title, kind, brief, criteria) and with **Approve**, **Approve and run** and **Dismiss**. All model text is shown as Markdown through the existing renderer (DOM nodes only). Approving a proposal creates the child task in the tracker with `create_child` (below) as a child of the run's task, then approves it as in 5F.1 in one step, the click being the plan approval. A proposal's child is labelled ready only by that approval: this differs from the plan children of 6.3 and 6.5, which get no ready label so that `auto_dispatch` never picks them up; a failure after the task exists leaves it created and not approved, and a retry finds it by its marker. The routes are `POST /api/proposals/<id>/approve {run?, edits?}` and `/dismiss`, page-only as above.
- **`create_child` is built here.** Section 6.5 schedules it with P2e; it moves to this slice for the `local` and the Plane tracker, with the same request. Its idempotence marker for a proposal is `switchyard-proposal <run id>/<proposal id>`, a second marker kind beside 6.5's `switchyard-child`; `list_children` returns the marker of each entry and Switchyard compares the final line only. Because the brief is model text, the adapter removes from it any line shaped like a marker before it appends its own as the last line, so a brief cannot imitate one. The Plane parent field is still [U]; the adapter test is against a recorded response, and the first real use is manual. P2e keeps `update_child`, plan entries and the flow view.
- **Kinds.** An audit or a research spike is an `investigate` task whose brief and questions say so: the pipeline is the same read-only one, so they are not new kinds. A kind is added only when its pipeline differs (stages, role, output). A spike that needs web access is a question about what the `read` role allows, not a kind: [U] what the role lists permit today; settle it before a spike is relied on. An epic is a `design` task whose approval creates children (6.1); no new task type.

### 5F.3 Plugins per kind of work (P2j, after P2g)

- Today an agent has one `plugins` map (`{ "id" = true|false }`) written into every stage's settings file, and the first real run loaded sixteen of the owner's plugins (the init line lists them) although `plugins = {}`: the map only adds. The guard plugin is always on and cannot be switched off.
- `[agents.<name>] plugins` stays the default for all stages. A `[work.<name>]` row (5E) gains `plugins` with the same shape, merged over the agent's map, so a kind can add a plugin it needs. A stage's resolved map is: the agent's map, then the row's, then the guard plugin set true. Values are checked as today (ids to booleans); the page shows the resolved map per stage.
- **Disabling works** (spike, 2026-12-17, Claude Code 2.1.349, a real session with two user-scope plugins the owner had enabled in their own settings): with `--settings` holding `{"enabledPlugins": {"<id>": false}}` for those two, the `plugins` list of the init line no longer held them, and with `{}` it did. So `false` in the settings file switches off a plugin enabled elsewhere, and the page can offer both on and off. The same init line carries a `model` field (`claude-sonnet-5-5` in both runs), which 5E's `model_seen` reads. The selftest marker already hashes the agent's `plugins`.
- A change to a plugin map is guarded (it changes what runs in a session) and makes the marker stale, as in 5C.2. Today the marker hashes only the agent's `plugins` (`marker_key`) and the selftest builds its stage settings from the agent's map alone, so a kind's map would be neither hashed nor tested: the marker key includes every resolved map of a kind a pipeline uses, and the selftest runs its attempts under each distinct resolved map (usually one). The guard plugin is already forced on by `stage_settings`.

### 5F.4 Chains without intermediate approvals (planned, not built)

A chain is a task, the work it proposed, the work those proposed, and so on. Owner decision: a chain may later run end to end without the owner's approval at each link, which is a different setting of the same gate, not a different mechanism:

- A project, and optionally a kind, may set `approval = "auto"` (default `"owner"`). Under it Switchyard records the approval itself: an `approvals` row with `by = "policy"` and the rule that applied, a `proposal_approved` event naming the policy, and the tracker mirror, exactly as a click would.
- `auto` never approves a task whose pipeline output is `pr` (one that writes code) until P3 decides otherwise: a proposal's text comes from a run that read repository content, so an auto-approved chain could otherwise turn text an attacker planted in a file into a code-writing run with no one reading it. It may approve report pipelines (`investigate`, `design`). This is a deliberate narrowing of "an agent never marks work ready": the approval is the owner's standing policy, set in a guarded setting, and each auto-approved child records and shows its originating run and rule.
- Limits that must exist before `auto` can be switched on, all checked at each approval: `max_chain_depth` (generations from the root task), `max_chain_runs` (runs for the chain) and a daily usage ceiling that is P3's (5D); a chain that reaches one stops and the next proposal waits for the owner. A chain is identified by its root task: children carry it through `parent_ref`.
- Built apart from this: the project's setting `auto_approve` (`automation.md` section 3). Switchyard approves without a click only under the project's setting, and that one never approves a task created from a proposal or a design, so no link of a chain.
- The pause switch of P3 stops auto approval too. Switchyard merges only under the project's setting `auto_merge`, and marks a task done or closes a tracker item without the owner's click only under the project's setting `auto_done` or `assistant_may` with `done`, in a chain or outside one: without those settings the autonomy law ends at the PR, so a chain ends with PRs and reports for the owner. P3's loop guard and backlog gate apply to every link.
- Not built or specified further here: the limits' defaults and the page's chain view. They are decided with P3, which supplies the scheduler this needs.

### 5F.5 Not in this section

A chain view, per-task approval policy, approving by MCP without the owner's click or a permission the owner gave (5F.1: a project's `assistant_may` with `approve`), and any change to the `agent-ready` label's meaning in the tracker.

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

`Pipeline.output` (S§6.2) gains `"design"`. A design pipeline's author stage writes exactly one file under `design_dir`, whose name is valid text with no control character or line break (it is stored, and copied into the pull request and the children's briefs), and its review stages are read-only. Its run pushes the branch and opens a draft PR titled `design: <task title> [<key>]`. It ends at `awaiting_owner` instead of `in_review`.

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
| `implementing` | `ready` | switchyard | every child not dropped has a latest run that ended `review_ready`, or has no active run and a pull request of its runs, opened by Switchyard or by the owner, that the observer saw merged into the default branch (`pr_closed.base`; 5D.4); looked at when a child run ends and at every scheduler tick |
| `designing`, `awaiting_owner`, `revising`, `approved`, `implementing`, `rework` | `stopped` | owner | Stop; a design run in progress is stopped first, and children already created stay in the tracker |

Notes:
- **Gates.** Every transition into `revising` and `approved`, out of `failed`, out of `rework` other than to itself, and into `stopped` other than from a stopped design run, is the owner's. Switchyard's transitions only follow recorded run outcomes.
- **Children are the workflow's, not plain tasks.**
  - They do not get the `agent-ready` label, so S§7.1 never dispatches them on its own. The owner's Approve is their plan approval.
  - The workflow dispatches each child with its `implement` phase's pipeline. The task's kind and the project's `default_kind` are not read. The run carries `workflow_id` and `plan_id`.
  - The other S§7.1 gates still apply (usage, concurrency, `git fetch`, claim), plus two more:
    - the design PR is merged (`gh`), so the child's worktree, branched from `origin/<default_branch>`, has the design doc;
    - every `depends_on` child's PR is merged. A child run that ends `failed`, `capped` or `checks_failed` leaves the workflow in `implementing` and puts the child in Needs you; the owner re-runs the child (a new run) or stops the workflow. A `checks_failed` or `capped` run with commits has a pull request (a draft for `capped`), and its merge counts for the children that depend on it. So does the merge of a pull request the owner opened from the branch of any run of the child, one that ended `failed` or `stopped` included (SWYD-79, 5D.4).
- **End.** `ended_at` is set on entering `ready`, `stopped` or `failed`, which frees the `one_active_workflow` claim. Retry from `failed` clears it again; it is refused with 409 if another workflow for the task is active. `ready` and `stopped` have no outgoing transitions; a new workflow can start for the same task.
- **Records.** Every owner transition posts a comment to the design PR and to the ticket, naming the action and the owner's text, as well as writing its `transitions` row.
- **Switchyard's own comments.** Switchyard posts with the owner's `gh` login, so each of its comments (reviews, scores, transition records) begins with the line `<!-- switchyard -->` and the visible prefix `Switchyard:`. Comments with that first line never count toward Request changes' one-comment gate, and never go into `{owner_comments}`.
- **New outcome.** S§6.5 gains the outcome `design_change`, with precedence after `failed`. An implement-stage prompt may end with the heading `## Design change needed`. Its text is posted to the ticket and the design PR.
- **Revision runs.**
  - While the design PR is open, a revision reuses its branch and worktree, unlike S§7.1's new branch per run, so the PR keeps one history. The worktree it reuses is one of a design run that is on that branch, never one of a branch a send-back replaced; when there is none, one is made on the branch.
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

`list_children` is added earlier, by the task view slice (5A.3); `create_child` is built earlier too, by P2i (5F.2), with the marker below; P2e adds the marker to plan entries.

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
- **Live pieces (SWYD-35).** Under the flow graph the drawer lists each piece whose run is working now, with the run's status line (`capsText`, the one in the tooltip of its row: stage, time and turns against the caps, tool in use, time of the last output), updated once a second from the state the page already has; a node of the graph itself keeps its stored state.
- **Children, by what they depend on (SWYD-50).** The design's drawer lists its pieces ordered by `depends_on` (pieces with nothing to wait for first, then each level after the pieces it comes after; a dropped piece last), each with what blocks it in words, from `taskmodel.pieceStatus`, the one function the Tasks list also uses for the same piece: "merged"; "waits for design PR #n to merge" while that pull request is open; "waits for <pieces>" until the pull request of each is merged; "its task is <state>: no run can start it" when the task is already started or finished; otherwise "ready" (in green). The merge state comes from the page's state (`merged`, `prs`), not from a second computation.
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

**Order (W10).** S§9.5 and S§12's P2 are not edited: this section governs the order. P2a, P2s, P2t, P2k, P2c (as P2c-1 to P2c-4), P2d, P2e, P2b. Everything used to watch and control agents (activity line, task view, Running panel with Stop) ships before Switchyard delivers any task work. The Ask panel does not make or break observability (owner decision 2026-12-15), so it came last and was then dropped with the Ask box (W3); pending actions show at the top of Needs you (S§9.5). P2d and P2e come before the design-first workflow runs, not before plain P2c runs (task to PR).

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

*P2c-3 decisions made while building it (the design above left them open).* Stage prompts are files under `switchyard/prompts/` (the `prompt = "prompts/author.md"` of the config), each prefixed with the laws text of the guard plugin's `installPath` (AC7: `claude plugin list --json` does report `installPath` on Claude Code 2.1.349 and the file `ENGINEERING_LAWS.md` is there). `{diff}` in a `report` pipeline's check stage is the previous stage's final message, since there is no diff. An answer stage is stored as a stage named `answer:<stage>` with the next `seq`; stages are matched to specs by name, not by `seq`, because skipped stages and answers make them differ. A run that waits is a store row with no outcome whose last stage is `needs_input`; it holds no slot in `max_parallel`, and `Runner.recover()` at server start ends any other active run `failed` (its process died with the server) and leaves waiting ones. A failed push or `gh pr create` ends the run `failed` (a `capped` run stays `capped`), with the error in the summary comment. The event kind `run_error` (a runner bug or a restart) is added to S§6.4's list. `rate_limited` (S§6.5) is taken as a `rate_limit_event` whose status is neither `allowed` nor `allowed_warning`, together with an error result; Claude Code 2.1.349 prints `allowed_warning` above a threshold, and what a refused call prints was not induced ([U], S§15). A stage killed for a missing guard plugin ends `failed`. After every stage the stage's whole process group is killed, so nothing the agent left running outlives it; at server stop `Runner.shutdown()` does the same for every active stage. A worktree with uncommitted changes (new files included, which the review diff shows through `git add -N`) cannot be `review_ready`: the outcome becomes `checks_failed` and the summary says the PR lacks them. A line under `## Findings` that only says `none` is not a finding. The usage gate reads the newest `usage` event per window (the runner's own `rate_limit_event`s) and the collector's snapshot; a reading older than `max_age_s` counts as unknown and then at most one stage of the agent runs at a time.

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

**P2c-4 decisions made while building it.** `/api/state` gains `runs` (every active run and the 10 newest ended, each with its stage now, turns and seconds against the caps, status `running`, `waiting`, `ended` or `lost`, the PR url and, for a waiting run, the agent's questions), `pending` (id, tool, summary, expiry; never the body) and `runner` (whether runs are configured, so the page offers Run buttons only then). A write to the store (an event, a stage) wakes the event stream through `Store.on_change`. The page puts waiting runs (with an answer form), runs that ended `checks_failed`, `capped` or `failed`, and the pending cards in Needs you; running runs and the recent ones in Running; a Run button on a ready task asks for confirmation (it uses plan usage) and then posts to `/api/runs`. Pending actions: a POST with `X-Switchyard-Origin: mcp` to `/api/runs`, `/api/runs/<id>/stop`, `/answer` or `/api/sessions/<id>/stop` is checked for shape and existence (and, for a start, for an active run) and then stored; `/api/worktrees/<run>/remove` is not proposable; confirm performs the action as the page's own request would, with every gate checked then. `get_overview` also lists the runs not ended and the number of pending actions; `list_sessions` stays the hand-started sessions. A proposal must name an open task of the collector's last read and its card shows that task's key and title (never the raw ref); an answer is shown in full, with control characters replaced, and is refused above 4000 characters; at most 20 actions wait at once (429 beyond). `action_confirmed` records the status the performed action answered with, since a gate may refuse at Confirm and the action is spent either way. The header `X-Switchyard-Origin: mcp` is set by the client, so the gate holds against the MCP tool path, not against a process that holds the token and omits it (the same limit as the settings routes, S§9.2). `/api/state` reads the runs through a cache valid until the store next changes; usage readings do not count as a change. New event kinds: `pr_created`, `run_summary`, `action_proposed`, `action_confirmed`, `action_cancelled`, `action_expired`. The task view lists the task's runs.

**P2c-4, Running panel, pending actions, first run** (S§12 P2 AC5).
- AC1 The Running panel lists an active run with its stage name, elapsed time and turns and seconds against caps, from the run record (state payload test); Stop calls `POST /api/runs/<id>/stop` (S§9.1) and the run ends `stopped`. The task view gains Runs (5A.1).
- AC2 A pending action created through the MCP server changes nothing until Confirm, and expires after 10 minutes (injected clock; cards at the top of Needs you, `POST /api/pending/<id>/confirm` and `/cancel`). Each action tool of S§9.5 (`start_run`, `stop_run`, `answer_run`, `stop_session`, and `get_run` as a read tool) is in `TOOLS` and, called through the MCP server, creates or reads what its row says (the registry test of S§12 P1.6 AC3 still passes). The page has a run detail view with the stages, their output and the summary.
- AC3 The whole pipeline (author, review, push, PR, Running panel states, Stop, `needs_input` and answer) runs through the page against a fake `claude` and a fake `gh`.
- AC4 The new `/api/runs`, `/api/worktrees` and `/api/pending` endpoints answer 401 without the token (event stream included), 403 for a wrong Host or a cross Origin, and 409 for a task with an active run (tests).
- AC5 Manual: the owner's first real run, started by their click on one task of the owner's choice. UNVERIFIABLE in CI.

**P2m-2 decisions made while building it.** `config.load_layers(path)` returns the file's raw config, the overlay and the merge; `config.load` parses the merge, so `serve`, `selftest`, `url`, `doctor` and `mcp` all read the same config (the overlay is found in the `state_dir` the file names). The API is `GET /api/settings` (file, overlay, merge, the paths the overlay sets, whether the saved merge differs from what runs, whether a restart is possible and why not), `POST /api/settings {overlay, confirm?}` (the whole new overlay: the page edits a copy and sends it) and `POST /api/restart`; all three are the page's only (403 for the MCP header or a cross Origin), but for a model's proposal of a change or a restart, which makes a card (`assistant.md` 3.5). A change is a path (keyed lists go down by their key) whose old and new values differ; guarded or free is decided per path, so a save mixing both asks only about the guarded ones. The digest is the SHA-256 of the canonical list of guarded `[path, old, new]`, so a confirmation belongs to the change it was shown for. The response says `selftest_needed` when the selftest marker is not current for the merged config (it may also be stale for other reasons). The audit event `settings_changed` carries the changed paths, never values. The page edits existing values (a field per leaf, lists as JSON) and shows each value's source; adding or removing projects, stages or agents is done in the file (the overlay format allows it, the page does not offer it). Restart: `Runner.begin_restart()` refuses while any run is in `Runner.active` (a claim and its setup count; a waiting run does not, nor since SWYD-67 one whose stage waits at the usage gate) and sets `Runner.restarting` under the runner's lock, where `dispatch` and `answer` check it; `Server.restarting` makes assistant starts and terminals refuse; the handler answers, then `Server.shutdown()` runs on its own thread; `serve()` then runs `Server.exec_self()`: `Runner.shutdown()`, close terminals (code 1001), close the socket, flush, `execv(sys.executable, sys.orig_argv)`. The exec is a constructor parameter. Review fixes: `usage.claude_snapshot` is guarded (a file the server reads) though the rest of `usage` is free; a save is one step under a lock, refused while restarting, and refused when the file's `state_dir` differs from the running one; a restart is refused when a waiting run's project or pipeline is not in the saved config; the stop signals are reset to their defaults before the exec; `/api/state` carries a start id and the page reloads when it changes; a pending confirmation and an open terminal are dropped by a restart (the page's dialog says so); when the overlay is what stops the config parsing, the error names the overlay file and says whether the file alone is valid.

**P2m-2, settings** (section 5C.2), after P2c-4.
- AC1 The overlay merge (unit): tables key by key, `projects` by `id`, stages by `name`, other values (lists too) replaced, new elements appended, `_remove` removes, a missing or duplicate key is a `ConfigError`, `null` restores a default and fails a required key; the owner's file is byte-identical after a save.
- AC2 A save that fails `config.parse` writes nothing and returns the parser's message; `server` keys in the overlay are refused (except `public_origin` and `local_network`, S§9.2).
- AC3 A save that changes a guarded field answers 409 with the paths, the values and a digest; with a wrong or missing `confirm` it writes nothing; with the right one the overlay is written. For a role-list change, `selftest.marker_current(config.load(...))` (the merged config, not the running one) is false and dispatch is refused at the `selftest` gate; for a `worktree_setup` change the save needs the digest and the marker stays current; a usage ceiling needs neither.
- AC4 `POST /api/restart` answers 409 while a run is active (other than waiting at the usage gate) or in `worktree_setup`, and with port 0; with none, it sets `restarting` (dispatch refused meanwhile), calls `Runner.shutdown()` and runs `os.execv(sys.executable, sys.orig_argv)`; the exec is a parameter and the test asserts the argv it receives and that a dispatch racing the check is refused.
- AC5 Settings and restart routes answer 401 without the token, 403 for a wrong Host or a cross Origin; `GET /api/settings` also for `X-Switchyard-Origin: mcp`. A model's `POST` of settings or restart only makes a card, and it reads the settings without secret values at `GET /api/settings/read` (`assistant.md` 3.5) (tests).
- AC6 `doctor`, `selftest` and `mcp --config` read the same merged config as `serve` (tests).
- AC7 Manual: edit a usage ceiling on the page, Save and restart, and the header shows the new ceiling. UNVERIFIABLE in CI.

**P2m-3, setup from the page** (section 5C.3), after P2j and before the P3 build. Three PRs: setup mode, the draft and the trackers (AC1, AC2, AC3 up to the credentials, AC8); then the project, the agent, the standard pipelines and Finish (AC3, AC4); then the preflight buttons (AC5 to AC7). `[usage]` has no default in `parse`, so setup mode runs with the S§14.2 values and Finish writes them (`config.USAGE_DEFAULTS`).
- AC1 A missing `--config` file is an empty base for every command: `serve` starts in setup mode (no runner, the setup routes answer, `/api/state` says so), `url` works, and `doctor` (which still runs the checks of what is set), `selftest` and `mcp` say "not set up yet" and exit 1 (`service install` writes its unit, which needs no config); a file that exists and does not parse still exits 2 with the error; a draft that is partial (a tracker, no project) stays in setup mode and the page lists what is missing; a complete overlay and Restart now give a normal start (tests with a temporary `--config` path and state directory).
- AC2 `projects` is answered by the `local` adapter and, against a synthetic list page, by the Plane adapter [U: that Plane's v1 project list answers `results` like its other lists]; `GET /api/setup` lists exactly the shipped adapters that have a `DESCRIPTION`, read without importing them; the declared names pass the 5C.1 name rules (a name that does not is refused) and carry the adapter name as prefix.
- AC3 In setup mode, a tracker added to the draft makes its credential names declared at once (set, clear and Check connection work with no restart); choosing a tracker, entering credentials, picking a project and states and a repository through the setup routes, then Finish, writes an overlay whose merged config parses and, normalised for the `command` path, equals the config `init` writes for the same answers (one test with both).
- AC4 The standard-pipelines button adds the pipelines, roles and guard plugin from `defaults.py` to the draft; Finish answers 409 with the guarded values, which the page shows grouped by table (`pipelines.deliver`, `agents.claude`, ...), and saves only after the confirmation, and refuses with the list of what is missing (the pipelines included) when the config would parse but could not run; the result parses and a run can be dispatched against the `local` tracker and a fake `claude` (the existing run tests, started from this config).
- AC5 The hooks action writes per-project hooks with that project's default branch filled in (a project on `master` gets hooks that refuse `master`, not `main`), mode 0755, under `<state_dir>/hooks/<project id>`, runs exactly `git -C <repo> config core.hooksPath <that dir>` once after a confirmation, refuses when the value is already set to something else, and writes nothing inside the repository (tests with temporary repositories). The doctor hooks check runs the hooks in a temporary repository and reports a hooks directory that does not refuse as failed, and reports the written ones as ok.
- AC5b The page's plugin choices are exactly the installed plugins (fake `claude plugin list --json`); a configured plugin that is not installed is shown as missing with the install command, and no route runs `claude plugin install`.
- AC6 The selftest action refuses while a run is active or another selftest runs, streams the command's lines and writes the marker (fake `claude`, as `test_switchyard_selftest`); the page shows it as waiting while the config is incomplete.
- AC7 `doctor` and `GET /api/setup` report the same status for every check on the same config (one test over a configuration with each check passing and failing in turn); the page applies `needs_config` and `applies` as `doctor` does.
- AC8 Every setup route refuses the MCP header and a cross Origin with 403, and none is an MCP tool (the tool list test); the draft is read only in setup mode.
- AC9 Manual, UNVERIFIABLE in CI: from an empty state directory, set up Plane (or a second adapter) through the page alone and start a first run.

**P2g, model and effort per kind of work** (section 5E), after P2m-2 and before the P3 build. One PR.
- AC1 `config.parse` accepts `[work.<name>]` for the six names with `model`, `effort` and `auto`, and rejects (one test each): another name, an unknown key in a row, in `auto`, in `auto.low` or in `auto.high`, an empty value, a `model` (in a row or on a stage) starting with `-` or holding a space, an `effort` outside the five, a stage `work` outside the list, `low_at_pct` outside 1 to 100 or not a number (a bool, a string), `high_at_criteria` below 1 or not an integer.
- AC2 Precedence, per value, in the argv a fake `claude` records: a stage's own `model` beats the row; the row beats nothing; no value anywhere gives no `--model` and no `--effort`; `model` from the stage and `effort` from the row combine.
- AC3 `auto`: any fresh window at or over `low_at_pct` gives `low` (another window stale, or missing, does not matter); below it, with at least `high_at_criteria` criteria, gives `high`; usage wins when both hold; a stale or missing reading alone does not trigger `low`; a stage's own `model` or `effort` is never changed and gives `model_reason` `base` when that was all `auto` would have changed; an `answer:` stage reuses the resumed stage's values; each case stores `model_reason`.
- AC4 The stage row stores `model`, `effort`, `model_seen` (from a fake `init` line carrying `model`) and `model_reason`; an `init` line without `model` stores null. A store created before this slice gains the columns at open without losing rows (test: create the old schema with a row, open it).
- AC5 The overlay sets a `work` value of another kind without a confirmation (free), a `work.review` or `work.check` value and a stage's `work` need one (guarded), and none changes selftest currency (tests on `settings.is_guarded` and the marker).
- AC6 Manual, UNVERIFIABLE in CI: edit a row on the page, restart, and a run's detail shows the model that ran.

*P2g decisions made while building it.* `[work.<kind>]` rows are parsed into `config.work` (`WorkRow`, `AutoRule`), a stage's `work` into `StageSpec.work`. An `auto` part applies only when both its threshold and its values are present (`low` needs `low_at_pct`, `high` needs `high_at_criteria`). `model_reason` reads `base`, `usage: five_hour 50% is at or over 50%` or `size: 2 criteria, at least 2`; it is null for a stage whose row has no `auto` or that has no `work`. An `answer:` stage copies `model`, `effort` and `model_reason` from the latest stage of the name it resumes. A failure while choosing (an unreadable usage reading) leaves the stage's own values and never stops it. The Settings drawer lists `model` and `effort` of all six kinds even when the file sets none, so a kind can be given a value from the page; the `auto` keys appear once set. The run detail shows, per stage, `passed`, `ran on` and `choice`.
**P2h, approval and finished runs from the page** (section 5F.1), after P2g and before the P3 build. One PR.
- AC1 `tracker.is_ready` is true for a backlog or unstarted task with an `approvals` row or `plan_approved`, false with neither, and false in a started or closed state; the runner's gate and `/api/state`'s `ready` use it (tests with the `local` tracker).
- AC2 `POST /api/tasks/<project>/<ref>/approve` writes the row and calls `mark_ready` true; `withdraw` removes the row and calls it false; a `mark_ready` failure leaves the row with `mirror = pending`, shows the task as not mirrored and is retried by the collector with the backoff of 5F.1; a failed withdraw leaves the task not ready although the tracker still carries the label, until the retry succeeds; both routes answer 401 without the token and 403 for a wrong Host or a cross Origin, over MCP make only a card (`assistant.md` 3.5), and refuse a task that is not open (409). `approve` with `run` dispatches with every gate checked.
- AC3 The Plane adapter's `mark_ready` adds and removes the ready label, against a recorded response (an existing label is kept once; a missing label name is an error naming it); the `local` tracker sets `plan_approved`.
- AC4 A run that ended `review_ready` is in `/api/state`'s needs-you data until `POST /api/runs/<id>/reviewed` is posted for it (the page's like the other routes; a model may only propose it); at most 10; `reviewed` writes `owner_action`; the run detail and the card render the report as Markdown (the page's own check: `node --check`).
- AC5 Manual, UNVERIFIABLE in CI: a task approved on the page shows the `agent-ready` label in the tracker, and Approve and run starts a run.

**P2i, proposals** (section 5F.2), after P2h. One PR.
- AC1 `parse_followups` returns the entries of the json block under the last `## Follow-ups` heading outside code fences (a heading inside a fence is ignored), taken from the `proposals_from` stage's output only, and drops with a `proposals_invalid` reason: a non-list, a missing or mistyped key, an unknown kind, an over-long title, brief or criterion, a title's line break (turned into a space), more than 10 criteria; a report without the heading gives none; the report text is never changed.
- AC2 A run that ends with valid proposals writes `proposals` rows and `proposals_created`; a run whose block is invalid writes the event and no rows; a cap of 10 holds.
- AC3 Approving a proposal creates one child through `create_child` with the proposal's (edited) fields and the marker, sets it approved and writes `proposal_approved`; a failure after the child exists, then a retry, creates no second child (marker found by `list_children`); dismiss writes the event and creates nothing; both routes are page-only as in P2h.
- AC4 `create_child` works against the `local` tracker and, against a new recorded response, the Plane adapter (the parent set; no ready label); a brief containing a marker-shaped line does not change the marker the adapter writes; the Plane parent field is still [U] and the first real use is manual.
- AC5 The `investigate` prompt asks for `## Follow-ups` only for concrete work; the prompt tests check the heading and the json shape are described.
- AC6 Manual, UNVERIFIABLE in CI: an investigation that names a fix shows it as a proposal; Approve and run creates the child in the tracker and starts its run.

*P2i decisions made while building it.* Only the `investigate` prompt asks for Follow-ups for now (the `design` prompt arrives with P2d, and `deliver` proposals are for the owner to ask for later); the proposal forms sit in Needs you, as editable fields (not Markdown, they are edited), and the run detail's data carries the proposals without a list of its own yet. A proposal whose task exists cannot be dismissed (409; approve it again, or remove the task in the tracker). Plane may rewrite a description: the marker is found as the last non-empty paragraph, with attributes allowed on it, and whether Plane keeps it at all is [U]. A task found by its marker keeps the fields it has in the tracker. The marker lookup lists the parent's children on every first approval. Proposals are read only when the run ended `review_ready`. A fence is closed only by a line of the same character at least as long as the one that opened it, so a longer fence can quote a Follow-ups section. The page's approve sends the (possibly edited) fields once; once the task exists the fields are fixed (409 on an edit; change them in the tracker) and approving again only finishes approving it. A proposal whose kind is the project's default kind is created without a kind, any other kind is created with it (Plane: the kind's label, `SWYD_PLANE_KIND_PREFIX` plus the kind, `kind:` by default; the create is refused, and nothing created, when the project has no such label). The task's marker is written as the description's last paragraph in Plane and in a `marker` field in the `local` file, and read back as `Task.marker`. `Approve and run` runs every gate as a Run click does; a refused run leaves the task created and approved. The prompt placeholder `{kinds}` lists the pipeline names.
**P2j, plugins per kind of work** (section 5F.3), after P2g and P2i.
- AC1 A spike states whether `enabledPlugins` false switches off a plugin the owner enabled; the design is updated to what was found (done: it does; see 5F.3).
- AC2 `[work.<name>] plugins` is parsed with the checks of an agent's map; a stage's resolved map is agent, then row, then the guard plugin true; the guard plugin cannot be set false in either; the stage settings file holds the resolved map (tests on the builder).
- AC3 A plugin-map change is guarded and makes the selftest marker stale, and the marker key includes a kind's resolved map (tests on `settings.is_guarded` and the marker).

*P2j decisions made while building it.* The guard plugin cannot be switched off by an agent's map or a kind's: `config.parse` refuses it (an agent map that disabled it was ignored before, and is now an error). The stage row gains a column `plugins` (the resolved map as JSON, before the guard is forced on) and the run detail shows what was set. The marker key keeps `plugins` as before and adds `kind_plugins`, the distinct resolved maps other than the agent's own (empty unless a kind adds plugins, so existing markers stay current); the selftest runs every role in use under every distinct map (roles times maps live sessions, not only the pairs a stage uses) and labels its lines with the map when there is more than one. A resumed stage keeps the plugin map its first part ran with. A change under `work.<kind>.plugins` is guarded in the page and in `settings.is_guarded`. The page edits an existing `plugins` entry; a new one is added in the file.
**P3, scheduler and pilot measures** (section 5D), built after P2m-3 (which follows P2j) and before P2d. The limits and the usage gate of S§12 P3 AC1 to AC2b exist since P2c-3.
- AC1 With the `local` tracker, a fake `claude` and `gh`, a project with `auto_dispatch = true`, an unpaused scheduler and three ready tasks: `tick` starts runs up to `max_parallel` and no more; `run_started` carries `trigger: "auto"`, the run detail and the PR body (fake `gh` record) say so; the next tick with the slots full starts none and writes no event; a run waiting for an answer holds no slot.
- AC2 A usage reading at the ceiling: `tick` starts nothing and writes one `dispatch_refused` naming `usage`; later ticks with a changing percentage write none; when the reading drops the next tick starts the run. With no reading, or a stale one, and two ready tasks and `max_parallel = 2`, at most one stage of that agent runs (S§12 P3 AC2b, through the scheduler).
- AC3 The paused scheduler starts nothing; a missing, malformed or wrong-typed `scheduler.json` is paused; the state survives a new `Scheduler` over the same `state_dir`. `POST /api/scheduler` writes the file and an `owner_action`, answers 401 without the token, 403 for a wrong Host, a cross Origin or the MCP header, 409 while restarting; no MCP tool maps to it. A Pause that arrives while a tick is between candidates (a fake `dispatch` that blocks) stops the remaining starts.
- AC4 Loop guard: a task whose run ended and that stays ready is not started in ten ticks (the tracker write failed, and with `state_in_review` unset in a `Runner` test); when a tick sees it not ready (`task_rearmed` written once) and it is ready again, the next tick starts it; a task with no run is a candidate; the page state names why a task is waiting.
- AC5 Backlog: `max_unreviewed` runs awaiting the owner (a waiting run, and `review_ready` runs with a `pr_created` and no `pr_closed`) hold the scheduler with one `backlog` event with `task_ref: null`; a run with no PR does not count; a merged or closed PR (observed) frees a slot; the owner's click is not held; a run older than 30 days does not count.
- AC6 Daily cap: `max_auto_runs_per_day` auto runs in 24 hours (injected clock) stop the scheduler with a `daily` event; owner-started runs do not count.
- AC7 Refusals by scope, one test per row of the table of 5D.2: a task-level refusal skips the task and starts the next; a project-level one skips the project; `usage` skips the projects of that author and not another's; `restarting` and an unknown gate end the tick and write nothing. At most 5 candidates are attempted per tick, least recently attempted first.
- AC8 PR observer: runs observed least recently first, 10 per tick, once in 5 minutes; a merged or closed PR writes `pr_closed` once; a `gh` failure leaves the run counted, shows `observer_error` and writes one `git_error`; it works with no `auto_dispatch` project and with the scheduler paused.
- AC9 A gate crossing (a `run_audit` with `crossing: true`) pauses the scheduler with a reason, once; Resume starts it again and the same crossing does not pause it again.
- AC10 The Pilot block of the run detail shows outcome, trigger, per-stage turns and seconds, interventions and the owner review time; the total line counts crossings (a test makes one and sees K = 1).
- AC11 A tick that raises (a `dispatch` that raises, a tracker that fails) is logged, shown as `last_error` and the next tick runs. The thread starts with `serve()` and is stopped before `Runner.shutdown()` on a normal stop and on the restart path (injected `execv`); a tick in flight at `begin_restart` starts no run. A tick racing an owner's click on the same task starts one run (the claim). A project with `auto_dispatch = true` and no `state_in_progress` or `state_in_review` is a config error.
- AC13 Mark done: the button appears only for a task with a merged PR observed (`pr_closed MERGED`) and a configured `state_done`; the route sets the state with `allow_closed`, comments, writes the `owner_action`, answers 409 when the PR is not merged at click time, when the state is already closed or `state_done` is unset; 401 without the token, 403 for a wrong Host or a cross Origin; over MCP it makes only a card (`assistant.md` 3.5); the adapters refuse a closed state without `allow_closed` (tests with the `local` tracker and a fake `gh`).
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
- AC2b A child run is a `deliver` run of the same project, so it gets the project's test step and the stages read its result like any run's (SWYD-51, `docs/designs/test-step.md` T6).
- AC3 A child run ending `design_change` moves the workflow to `rework` and posts the text to the ticket and the design PR. Send back starts a revision with that text.
- AC4 The workflow reaches `ready` when every child not dropped has a latest run that is `review_ready`, or a pull request seen merged into the default branch. A re-approval that removes an entry marks its child `dropped_at`; one that changes an entry whose child has a run is refused.
*P2e-1 decisions made while building it (children, AC1 and AC2).* Approve makes the children in the same call, under the workflow lock: the `children` row first, then the tracker's item (found by its marker `switchyard-child <workflow id>/<plan id>` before one is made), then `task_ref`. The brief of a child is the entry's brief plus a line naming the design file and PR and the entries it depends on; it has the entry's criteria, the project's default kind (the kind is not read when it runs) and no ready label. A failure leaves the workflow `approved` and Approve's answer carries `children_error`; Retry from `approved` makes only the missing ones. Children are run by the owner's click (`POST /api/workflows/<id>/run_child {plan_id}`, the page's; a model may only propose it, `run_design_child`, `assistant.md` 3.5), not by the scheduler, and only while the workflow is `implementing`; a refusal for the design PR or a dependency is recorded as `dispatch_refused` with gate `workflow`. A dependency counts as merged when the newest run of its child that ended `review_ready` has a merged PR into the default branch (`gh pr list --head`). The dependency rule above was widened in review: a `review_ready`, `checks_failed` or (SWYD-68) `capped` run of the child with a PR merged into the default branch counts, and a child must be in a backlog or unstarted state to run. `design_change`, `rework`, `ready` and the changes on re-approval are P2e-2; the flow view is P2e-3.

*Flow view (P2e-3).* `workflow.graph()` turns the runs, scored reviews and children into nodes (`id`, `label`, `state`, `col`, `row`, `run_id`) and edges; `detail` returns it as `graph`, and the page draws it in SVG. It shows design runs with their reviews, one gate node, and the children by depth in `depends_on`. The PR nodes of 6.7 are not drawn: the child's run drawer has its pull request, and the detail carries no PR state. Manual AC5 of 6.7 is checked in a browser only against a scratch workflow (docs/unverified.md).

*Design fix round.* The built-in design pipeline is `design` (author), `design_review` (cold, scored), `fix` (author, `when = on_findings`, prompt `prompts/design-fix.md`, which carries the review's findings and says to change only the design file and to answer each finding as addressed or not addressed with a reason), and `final_check` (cold, scored, `when = after_fix`), with run caps of 280 turns and 10800 s so the whole round fits with an answered question in each asking stage. Known gap: a `fix` or `final_check` that fails, is capped or leaves the worktree dirty fails the run and so the workflow, and the design is not pushed; Retry reruns the whole pipeline. It reuses the `when` rules of the implement pipeline (S§6.5): the fix runs when a read stage has a FAIL line or a line under `## Findings`. Both reviews are scored and posted on the design pull request, and the drawer shows both. The author's reply to the findings is posted on the pull request with the reviews. If the final check's scores cannot be parsed the run fails like any scored review (the branch and pull request are kept and Retry runs again). The owner decides after the final check: a finding the author did not address stays visible in the review and in the author's reply. One round only: a second round is the owner's Request changes.

*Built in (after P2e-2).* The design pipeline (a write stage with `prompts/design.md`, a read stage with `prompts/design-review.md`), `[rubrics.design]` with the five dimensions of 6.4 and `[workflows.feature]` (design phase with that rubric, implement phase `deliver`, `design_dir` `docs/designs`, `max_revisions` 3) are in `defaults.py` and apply through `defaults.built_in(file_raw, merged)` in `settings.effective`, which `config.load_layers` and `settings.plan` use. They are the lowest layer (built in, then the file, then the overlay), so every part can be changed in the file or the overlay, an entry can be replaced whole, and an overlay value of null switches one off. They apply only when the install has the Claude `write` and `read` roles, a `deliver` pipeline and no pipeline named `feature`, and never replace an entry of the owner's file. `defaults.standard()` (what setup writes) no longer carries them. The `code` rubric of 6.4 is not built in: no phase reads it yet. Being built in, they are not shown as a guarded change when they first apply: the owner decided that the design workflow needs no setting, and Start design says what the design agent may do before it runs. Changing them is guarded as before. The first-launch setup that walks the owner through what each stage may do by default is not built.

A later write stage settles the note by not repeating it, except that a fix stage with `since` cannot settle a note made before that stage (it was not given it).

*P2e-2 decisions made while building it (AC3 and AC4).* A child run whose author wrote `## Design change needed` ends `design_change` unless it already ended `failed` or `capped` (a `capped` one is not pushed either, and its text goes to the ticket comment only: `docs/designs/usage-limit.md` U12); the text goes to the workflow's `transitions` row, the design PR and the ticket, and nothing is pushed. `implementing` to `rework` and `rework` to `rework` follow it. Every child run's prompt offers the heading (`{design_change_note}`). Send back is the owner's click: it needs `revisions < max_revisions`, runs the design pipeline on a new branch from the default branch (the design PR is merged by then), opens a new draft PR, and the texts of every `design_change` since entering `rework` are its first comments (they are the `transitions` reason); `design_branch` and `design_pr` name the new ones and the old PR is in the reason. Dismiss needs a reason and returns to `implementing`. `ready` follows a `review_ready` run when every child that is not dropped has a newest run that ended `review_ready`; it ends the workflow. A re-approval makes the children match the plan: an entry with no child gets one, a changed entry whose child has no run updates its item (`update_child`, the marker kept), a removed entry's child gets `dropped_at` and a ticket comment, a returned entry is no longer dropped, and a changed entry whose child has a run refuses the Approve, naming it.
- AC5 Manual: the flow view of a workflow with three children (one dependency) shows every node of section 6.7 with its state, and a node click opens its detail. UNVERIFIABLE in CI.

**P2b, Ask panel** (section 5): dropped.

## 8. Tests

As in S§11: unit tests with the standard library, fake `claude`, `gh` and tracker executables, and the `local` tracker (built in P2c-1 with every op but `create_child`, which P2i adds). For the WebSocket, a test client written against RFC 6455 in the test file. No new runtime dependency: xterm.js is a static file the browser loads.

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
