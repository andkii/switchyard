# Switchyard: task workflow, live session terminal and the Ask panel

Status: draft 1, for review. Tracked in Plane SWYD-11. Extends `docs/designs/switchyard.md` (cited as S§n) and replaces its P2 plan (S§12). Items not yet verified are marked [U] and listed in section 9.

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
- **Proposed actions.** From P2c, actions proposed by Ask's action tools (S§9.5) appear in the panel as cards with Confirm and Cancel.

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

Each slice is one PR with its own review. P3 and P4 stay as in S§12.

**P2a, session terminal** (section 4).
- AC1 A unit test performs the WebSocket handshake against the server and checks the `Sec-WebSocket-Accept` value against RFC 6455's example (key `dGhlIHNhbXBsZSBub25jZQ==`, accept `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`).
- AC2 No PTY starts without the token as the first message (close code 4401), with a wrong `Host` or `Origin` (HTTP 403, no upgrade), or for an id that is not a live background session (HTTP 404, no upgrade); unit tests with a fake `claude`.
- AC3 With a fake `claude` that echoes its input, bytes typed into the socket come back. A resize message reaches the PTY (`TIOCGWINSZ` in the fake). Closing the socket ends the fake process.
- AC4 Manual, on the owner's host: Open on a background session shows its screen, and typed text gets an answer. After Detach the session is still listed and running. UNVERIFIABLE in CI.
- AC5 With a recorded session JSONL fixture, `GET /api/sessions/<id>/transcript` returns its messages, and appending a line shows up in the next response (unit test). Manual: an interactive session's Open shows its transcript, updating within 5 seconds of a new message. UNVERIFIABLE in CI.
- AC6 `GET /term/<id>` sends `Content-Security-Policy: default-src 'self'; style-src 'self' 'unsafe-inline'`, and `GET /` still sends `default-src 'self'` (unit test).

**P2b, Ask panel** (section 5).
- AC1 `ask.events` emits `tool` with `input` and `tool_result` with `ok` and `summary` (≤ 200 characters), shown by unit tests on recorded `stream-json` lines.
- AC2 Manual: a question that calls two tools shows two expandable tool lines. Closing and reopening the panel keeps the conversation, and a follow-up uses `--resume`. UNVERIFIABLE in CI.

**P2c, runs** (S§7, S§10): store, author stage in a worktree, cold review stages with rubric scores, Switchyard pushes and opens the PR, selftest, Ask action tools. These are S§12 P2's AC1 to AC5, plus:
- AC6 A review stage without a parseable `## Scores` section fails. The scores of one with the section are in `scores` (tests with the `local` tracker).
- AC7 `init` offers the eng-laws plugin install, and `doctor` fails when `claude plugin list --json` lacks it. Every stage's prompt carries the laws text from the installed plugin [U: install path].

**P2d, design phase and owner review** (sections 6.2 to 6.4 and 6.7, design review view).
- AC1 With the `local` tracker, a fake `gh` and a bare remote: Start on a `design` kind task leads to a pushed design branch, a draft PR (fake `gh` recorded), review comments with scores, and the state `awaiting_owner`.
- AC2 Request changes without a comment is refused. With one, it starts a revision on the same branch whose prompt contains the comment, and `revisions` increments. After `max_revisions` it is refused.
- AC3 Approve records `approved_sha` and a `transitions` row with actor `owner`, and the fake `gh` and the `local` tracker record the approval comment. It refuses a plan block that fails to parse, has a duplicate id or a cycle, or has an entry without criteria.
- AC4 A test asserts that no code path sets `approved` or `revising` with actor `switchyard`, and none sets `stopped` with actor `switchyard` except from a design run that ended `stopped`.
- AC6 Approve with a head SHA other than the PR's current head is refused with 409. A comment beginning `<!-- switchyard -->` does not satisfy Request changes' comment gate. Retry from `failed` starts a design run on the same branch.
- AC5 Manual: a line comment made in the page appears on the GitHub PR at that line. UNVERIFIABLE in CI.

**P2e, children and flow view** (sections 6.5 and 6.7, flow view).
- AC1 Approval creates one child per plan entry through `create_child`, with no `agent-ready` label. A retry after a failure on the second entry creates only the missing ones. A crash after `create_child` but before the store write creates no duplicate. Tests use the `local` tracker.
- AC2 A child is refused, with `dispatch_refused` naming the cause, while the design PR is not merged or while one of its dependencies' PRs is not merged. A dispatched child runs the `implement` pipeline whatever its kind.
- AC3 A child run ending `design_change` moves the workflow to `rework` and posts the text to the ticket and the design PR. Send back starts a revision with that text.
- AC4 The workflow reaches `ready` when every child not dropped has a latest run that is `review_ready`. A re-approval that removes an entry marks its child `dropped_at`; one that changes an entry whose child has a run is refused.
- AC5 Manual: the flow view of a workflow with three children (one dependency) shows every node of section 6.7 with its state, and a node click opens its detail. UNVERIFIABLE in CI.

## 8. Tests

As in S§11: unit tests with the standard library, fake `claude`, `gh` and tracker executables, and the `local` tracker extended with `create_child` and `list_children`. For the WebSocket, a test client written against RFC 6455 in the test file. No new runtime dependency: xterm.js is a static file the browser loads.

## 9. Not verified

- Settled by the 2026-12-15 spike (section 4.3): xterm.js needs inline styles; `'self'` permits same-host `ws://` in Chromium.
- Whether `'self'` permits same-host `ws://` in Firefox and Safari. If not, add `connect-src 'self' ws://127.0.0.1:<port> ws://localhost:<port>`.
- The contents API call for the design source (6.7).
- The session JSONL format and path, `~/.claude/projects/<cwd with / replaced by ->/<sessionId>.jsonl`: observed, not documented. The transcript view belongs in the Claude driver with recorded fixtures (S D7).
- GitHub refusing an author's approval of their own PR (W6): to confirm from GitHub's docs before P2d.
- Whether `claude plugin list --json` reports the plugin's install path, for passing the laws text (P2c AC7).
- Plane `parent` on work item create through the REST API v1 used by the adapter (6.5). The Plane MCP server's `parent` field and the `parent` key in a created item's JSON are evidence, but not of the REST call itself.
