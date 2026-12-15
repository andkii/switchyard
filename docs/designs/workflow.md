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
| W1 | The terminal is `claude attach <id>` run in a PTY that Switchyard owns. It is streamed over a WebSocket and drawn with xterm.js, vendored as one file. | Claude Code's own attach gives the exact screen and input. Spike 2026-12-15 (Claude Code 2.1.347): the PTY carried the screen (3.6 KB on attach), typed text reached the session and got an answer, and the session kept running after detach. |
| W2 | Interactive sessions get a read-only live transcript instead, read from `~/.claude/projects/<cwd slug>/<sessionId>.jsonl`. | `claude attach` takes only background sessions ("Open the background session in this terminal", `claude attach --help`). That transcript path exists for this session's own id (observed 2026-12-15). Its format is not a documented interface [U]. |
| W3 | Ask becomes a docked panel with a conversation that persists. Its stream reports tool calls with arguments, a short result, and errors. | The answer currently lives in the task drawer and is lost when the drawer closes. |
| W4 | A workflow is data: per task kind, an ordered list of phases (`design`, `plan`, `implement`), each with its own pipeline (S§6.2 `Pipeline`) and the gate that ends it. | Declarative Before Imperative. A kind without a design phase is S§7's current run. |
| W5 | Every gate is the owner's action on the page or a cold review. No agent output passes a gate. Switchyard computes transitions from stage outcomes and records each with its actor. | Laws: human gates; "Autonomy ends at the PR". |
| W6 | Design approval is recorded as a comment on the design PR and the ticket, plus a store row bound to the PR's head commit. It is not a GitHub approval. | The PR is opened with the owner's `gh` login, and GitHub does not let an author approve their own PR [U]. |
| W7 | Review scores are declared as a rubric in config. Review stages must print one score line per dimension, which Switchyard parses and stores. Scores inform the owner but gate nothing. | The laws require cold reviews but define no scores. The owner asked for over-engineering and quality scores. Making them a gate would need thresholds that no data supports yet. |
| W8 | The implementation plan is a fenced `switchyard-plan` JSON block in the design doc. On approval, Switchyard creates one child work item per entry through the tracker adapter. | The plan is reviewed with the design, in the same file. The children are then visible in the tracker. |
| W9 | Comments and approvals live on GitHub and in the tracker. The store keeps only workflow state, transitions and parsed review scores. | One owner per fact (S D5). |

## 4. Live session terminal

### 4.1 Which sessions

| Session | View | Source |
|---|---|---|
| Background, process alive | Interactive terminal | `claude attach <id>` in a PTY |
| Background, process gone | Read-only transcript | the session's JSONL |
| Interactive (owner's own terminal) | Read-only live transcript | the session's JSONL |
| Switchyard stage (`claude -p`, P2) | Read-only live stream | the stage log `state_dir/logs/<run>/<seq>.jsonl` (S§6.4) |

The page suggests starting hand sessions with `claude --bg` when the owner wants to drive them from the page.

### 4.2 Server

- **Endpoint.** `GET /api/sessions/<id>/term` upgrades to a WebSocket (RFC 6455). The handshake is done in the standard library: SHA-1 and base64 of the key with the RFC's GUID; text and binary frames; ping and close.
  - `<id>` must be the `id` of a live background session in the current list, as for logs (S§9.1).
  - The `Host` and `Origin` checks of S§9.2 apply to the upgrade request. Browsers send `Origin` on WebSocket upgrades.
- **Token.** The browser WebSocket API cannot set headers. The first client message must be the token, within 5 seconds. Otherwise the server closes with code 4401 and starts no PTY.
- **PTY.**
  - Started with `pty.fork()` and `TERM=xterm-256color`, the S§7.2 allow-list environment, and `claude attach <id>`.
  - Bytes from the PTY go out as binary frames. Client frames are input bytes, except the JSON control message `{"resize":[cols,rows]}`, which becomes `TIOCSWINSZ`.
- **One viewer per session.** A second connection takes over, and the first gets close code 4409.
- **Detach.**
  - Closing the page, or the Detach button, sends SIGHUP to the PTY's process group. The session keeps running, as in the spike.
  - A Stop button calls the existing `POST /api/sessions/<id>/stop`.
- **Limit.** At most 4 open terminals, configured as `[term] max_open`.

### 4.3 Page

- **Terminal.** A session line has Open. It opens a large overlay with xterm.js 6.0.0 (`@xterm/xterm`, MIT) and its fit addon 0.11.0 (`@xterm/addon-fit`, MIT), both vendored under `switchyard/static/vendor/` with their licence files. The overlay has Detach and Stop.
- **Transcripts.** These render as text, newest last, and follow the file.
- **CSP.** The page's CSP (`default-src 'self'`) stays. Two items are [U]: whether xterm.js runs without inline `<style>` elements, and whether `'self'` covers `ws://` to the same host.

### 4.4 Data

No store tables. Open terminals are in memory, as `{session_id: (pty_pid, fd, socket)}`.

## 5. Ask panel

- **Place.** A panel docked on the right, full height, toggled from the header and kept open across refreshes. It is a 360 px column at 1440 px wide or more, and an overlay below that.
- **Conversation.**
  - The conversation id and messages are kept in `localStorage`. New starts a new conversation.
  - Closing the panel does not stop a running answer. Stop does.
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
| `awaiting_owner` | `revising` | owner | Request changes, with at least one comment; revisions < `max_revisions` |
| `awaiting_owner` | `approved` | owner | Approve; records the PR head SHA; the plan block parses, ids are unique, no cycles, every entry has criteria |
| `approved` | `implementing` | switchyard | every plan entry has a child in the tracker (`create_child`), recorded in `children` |
| `implementing` | `rework` | switchyard | a child run ended `design_change` |
| `rework` | `revising` | owner | Send back to design, with the child's text as the first comment |
| `rework` | `implementing` | owner | Dismiss, with a reason |
| `implementing` | `ready` | switchyard | every child's latest run ended `review_ready` |
| any but `ready` | `stopped` | owner | Stop |

Notes:
- **Gates.** Every transition into `revising`, `approved`, `stopped`, and the two out of `rework`, is the owner's. Switchyard's transitions only follow recorded run outcomes.
- **Children.** Dispatching a child follows S§7.1, plus one gate: every `depends_on` child's PR is merged (`gh`).
- **New outcome.** S§6.5 gains the outcome `design_change`, with precedence after `failed`. An implement-stage prompt may end with the heading `## Design change needed`. Its text is posted to the ticket and the design PR.
- **Revision runs.** These reuse the design branch and worktree, unlike S§7.1's new branch per run, so the PR keeps one history. The author prompt gets `{owner_comments}`: the PR's review comments and issue comments since the last revision, fetched with `gh api`.

### 6.4 Rubrics (config)

```toml
[rubrics.design]
dimensions = [
  { id = "fit",        question = "Does it solve the task's problem and only that?",                 high_means = "every part maps to the brief" },
  { id = "data_model", question = "Is the data model concrete (types, schema, states)?",              high_means = "an implementer needs no guesses" },
  { id = "reuse",      question = "Does it reuse existing code and patterns before adding new ones?", high_means = "nothing duplicated" },
  { id = "scope",      question = "Is it over-engineered?",                                           high_means = "smallest sufficient; nothing speculative" },
  { id = "checkable",  question = "Is every acceptance criterion checkable by a command or observation?", high_means = "all of them" },
]

[rubrics.code]
dimensions = [
  { id = "plan",    question = "Does the diff do what the criteria ask, no more, no less?", high_means = "exact match" },
  { id = "repo",    question = "Does it follow the repository's patterns?",                 high_means = "indistinguishable from the codebase" },
  { id = "quality", question = "Is it correct, readable and tested?",                       high_means = "no defects found" },
  { id = "scope",   question = "Is it over-engineered?",                                    high_means = "smallest sufficient; nothing speculative" },
]
```

- **Prompts.** A review stage whose phase has a rubric gets `{rubric}` in its prompt. After its verdict lines (S§6.5) it must print a `## Scores` section with one line per dimension, `<id>: <1-10> <reason>`.
- **Parsing.** A missing or unparseable line fails the stage.
- **Publishing.** Switchyard posts the verdict, findings and scores as one PR comment.

### 6.5 Tracker protocol additions (S§6.3)

| `op` | request | response |
|---|---|---|
| `create_child` | `project`, `parent_ref`, `title`, `brief`, `criteria` | `{"ref","key","url"}` |
| `list_children` | `project`, `ref` | `{"tasks":[Task, ...]}` |

- **Plane.** The work item's `parent` field sets the parent. Created items get the `agent-ready` label, because the owner approved their criteria with the design.
- **Idempotence.** `create_child` is keyed by `(workflow, plan id)` in the store. A retry after a partial failure creates only the missing children.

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
  task_ref    TEXT NOT NULL,
  task_key    TEXT NOT NULL,
  depends_on  TEXT NOT NULL,               -- JSON list of plan ids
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
  - *Rendered*: GitHub's `POST /markdown` (mode `gfm`, context the repository), fetched through `gh api`;
  - *Source*: numbered lines, read from the PR head with `gh api repos/{o}/{r}/contents/{path}?ref={sha}`.
- **Comments.**
  - Clicking a source line adds a line comment: `POST /repos/{o}/{r}/pulls/{n}/comments` with `body`, `commit_id` (the head SHA), `path`, `line` and `side=RIGHT`. A design doc is a new file in its PR, so every line is in the diff and can take a comment.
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
| Design, one per revision | to its reviews | running, done | `runs` and `stages` of design runs |
| Review | to the owner gate | PASS/FAIL count, scores | `stages` output, `scores` |
| Owner gate | to revision or approval | waiting, changes requested, approved | `transitions` |
| Child, one per plan entry | from Approved; `depends_on` edges between children | queued, blocked by dependency, running stage, review_ready, design_change, merged | `children`, latest run per child, `gh` PR state |
| PR, one per child | from the child | open, checks, merged | `gh` |

Clicking a node opens its detail: a stage log, the review card, the child's task, or the PR.

**Panels.** Needs you gains workflows in `awaiting_owner` and `rework`. Tasks gain a lamp for workflow state.

## 7. Phases (replace S§12 P2)

Each slice is one PR with its own review. P3 and P4 stay as in S§12.

**P2a, session terminal** (section 4).
- AC1 A unit test performs the WebSocket handshake against the server and checks the `Sec-WebSocket-Accept` value against RFC 6455's example (key `dGhlIHNhbXBsZSBub25jZQ==`, accept `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`).
- AC2 No PTY starts without the token as the first message, with the wrong `Origin`, or for an id that is not a live background session. The server closes with codes 4401 and 403 (unit tests with a fake `claude`).
- AC3 With a fake `claude` that echoes its input, bytes typed into the socket come back. A resize message reaches the PTY (`TIOCGWINSZ` in the fake). Closing the socket ends the fake process.
- AC4 Manual, on the owner's host: Open on a background session shows its screen, and typed text gets an answer. After Detach the session is still listed and running. UNVERIFIABLE in CI.
- AC5 An interactive session's Open shows its transcript, updating within 5 seconds of a new message.

**P2b, Ask panel** (section 5).
- AC1 `ask.events` emits `tool` with `input` and `tool_result` with `ok` and `summary` (≤ 200 characters), shown by unit tests on recorded `stream-json` lines.
- AC2 Manual: a question that calls two tools shows two expandable tool lines. Closing and reopening the panel keeps the conversation, and a follow-up uses `--resume`.

**P2c, runs** (S§7, S§10): store, author stage in a worktree, cold review stages with rubric scores, Switchyard pushes and opens the PR, selftest, Ask action tools. These are S§12 P2's AC1 to AC5, plus:
- AC6 A review stage without a parseable `## Scores` section fails. The scores of one with the section are in `scores` (tests with the `local` tracker).
- AC7 `init` offers the eng-laws plugin install, and `doctor` fails when `claude plugin list --json` lacks it. Every stage's prompt carries the laws text from the installed plugin [U: install path].

**P2d, design phase and owner review** (sections 6.2 to 6.4 and 6.7, design review view).
- AC1 With the `local` tracker, a fake `gh` and a bare remote: Start on a `design` kind task leads to a pushed design branch, a draft PR (fake `gh` recorded), review comments with scores, and the state `awaiting_owner`.
- AC2 Request changes without a comment is refused. With one, it starts a revision on the same branch whose prompt contains the comment, and `revisions` increments. After `max_revisions` it is refused.
- AC3 Approve records `approved_sha` and a `transitions` row with actor `owner`. It refuses a plan block that fails to parse, has a duplicate id or a cycle, or has an entry without criteria.
- AC4 A test asserts that no code path sets `approved`, `revising` or `stopped` with actor `switchyard`.
- AC5 Manual: a line comment made in the page appears on the GitHub PR at that line. UNVERIFIABLE in CI.

**P2e, children and flow view** (sections 6.5 and 6.7, flow view).
- AC1 Approval creates one child per plan entry through `create_child`. A retry after a failure on the second entry creates only the missing ones (test with the `local` tracker).
- AC2 A child whose dependency's PR is not merged is refused, with `dispatch_refused` naming the dependency.
- AC3 A child run ending `design_change` moves the workflow to `rework` and posts the text to the ticket and the design PR. Send back starts a revision with that text.
- AC4 The workflow reaches `ready` when every child's latest run is `review_ready`.
- AC5 Manual: the flow view of a workflow with three children (one dependency) shows every node of section 6.7 with its state, and a node click opens its detail. UNVERIFIABLE in CI.

## 8. Tests

As in S§11: unit tests with the standard library, fake `claude`, `gh` and tracker executables, and the `local` tracker extended with `create_child` and `list_children`. For the WebSocket, a test client written against RFC 6455 in the test file. No new runtime dependency: xterm.js is a static file the browser loads.

## 9. Not verified

- xterm.js 6.0.0 under `default-src 'self'`: whether it needs inline styles. If it does, the CSP gains `style-src 'self' 'nonce-…'` for the terminal page, or the DOM renderer is configured without them. Spike first in P2a.
- Whether CSP `'self'` permits `ws://127.0.0.1:<port>` in Chromium and Firefox. If not, add `connect-src 'self' ws://127.0.0.1:<port> ws://localhost:<port>`.
- The session JSONL format and path, `~/.claude/projects/<cwd with / replaced by ->/<sessionId>.jsonl`: observed, not documented. The transcript view belongs in the Claude driver with recorded fixtures (S D7).
- GitHub refusing an author's approval of their own PR (W6): to confirm from GitHub's docs before P2d.
- Whether `claude plugin list --json` reports the plugin's install path, for passing the laws text (P2c AC7).
- Plane `parent` on work item create through the REST API v1 used by the adapter. The Plane MCP server's `parent` field and the `parent` key in a created item's JSON are evidence, but not of the REST call itself.
