# Switchyard: parallel agent runs from tracker to pull request, with a web dashboard

Status: P0 to P1.7 built (section 12). P2 is replanned in `docs/designs/workflow.md` (task workflow with design review, live session terminal; SWYD-11); P3 and P4 as below. Draft 2 applied the owner's decisions of 2026-12-14 (section 14). The laws referred to throughout are `ENGINEERING_LAWS.md` in https://github.com/andkii/eng-laws; Switchyard moved out of that repository on 2026-12-15. Tracked in Plane project SWYD: SWYD-1 (this design), SWYD-2 to SWYD-6 (phases P0 to P4), SWYD-7 (law change). Evidence: `docs/research/agent-orchestrators.md` (cited below as R§n). Supersedes the unmerged `docs/designs/unattended-runner.md` (draft 2, branch `feat/unattended-runner`); what it keeps from that design is listed in section 13.

## 1. Problem

The owner runs Claude Code and Codex sessions by hand, one terminal at a time, across several projects, usually over SSH into a Linux (WSL) host from another machine. They want to:

- hand tasks from their tracker to agents that run in parallel, unattended, each in its own worktree, and get pull requests back for review;
- see on one web page what work is in progress, which agents are running or waiting, which PRs are ready to review, and how much of each subscription is used;
- use any tracker (Plane today), avoid vendor lock-in, and pay only through their existing Claude and Codex subscriptions, not API keys;
- view and edit the laws that agents follow.

The human gates stay where the laws put them: the owner approves the plan (the ticket's acceptance criteria) before a run and reviews and merges the PR after it. Switchyard merges one itself only under the project's setting `auto_merge` (`automation.md` section 4). Switchyard itself approves a task without the owner's click only under the project's setting `auto_approve` (`automation.md` section 3). The owner may tell an interactive session of their own to give a task's approval for them; no agent that Switchyard runs can on its own (`workflow.md` 5F.1, "Who may approve"): a model proposes an approval, and the owner's click on the page performs it, or a permission the owner gave (a project's `assistant_may`, `assistant.md` 8.3). Agents never merge, never push the default branch. A task is set Done without the owner's click only after a merge, under the project's setting `auto_done` (`automation.md` section 5) or `assistant_may` with `done`.

## 2. Non-goals (v1)

- No hosted service, no multi-user accounts, no mobile app, no desktop app. One owner, one host, a browser.
- No own issue tracker. The tracker stays the source of truth for tasks (R§5.7).
- No terminal for sessions started interactively in the owner's own terminal; background sessions get one from P2a (`workflow.md` section 4).
- No agents other than Claude Code and Codex, and in v1 (P1 to P3) Codex runs no stages: Claude authors and reviews; Codex appears only in the usage panel. Codex stages come in P4 (owner decision). No model API calls by Switchyard itself.
- No production actions, and auto-merge and auto-Done only under the project's setting (`automation.md`).
- No roadmap decomposition by agents without the owner: a design's implementation plan becomes child tasks only when the owner approves the design (`workflow.md` section 6).

## 3. Constraints that shape the design

| # | Constraint | Source |
|---|---|---|
| C1 | Run the unmodified `claude` binary; the user signs in through Claude Code's own flow; never read, store or relay subscription tokens; no Agent SDK with a subscription login. | R§1.1 |
| C2 | Codex: use its own login through its own CLI and app-server; do not read `~/.codex/auth.json`. | R§1.2 |
| C3 | Usage windows can empty within minutes when runs are parallel; check usage before every dispatch. | R§1.2 (observed) |
| C4 | `claude --bg` and interactive runs need the project trusted once; `-p` does not. Trust covers the repository and its worktrees. | R§1.3 |
| C5 | Laws: worktree per change; agents load the laws (no `--bare`); two cold reviews before In Review; no merge, no default-branch push, no Done by agents, enforced mechanically and shown to block; unattended loops capped and logged (Delegation, "Autonomy ends at the PR": a draft on branch `docs/autonomy-ends-at-pr`, not yet in the laws; P3 does not start until it is merged). | ENGINEERING_LAWS.md |
| C6 | The owner reaches the host over SSH from another machine. | owner |
| C7 | This repository is public: no private project names, paths or hosts in code or docs. | repo rule |

## 4. Decisions

| # | Decision | Why | Evidence |
|---|---|---|---|
| D1 | One long-running local process (`switchyard serve`) holds the scheduler and the web server. Python 3.11+, standard library plus declared dependencies (`docs/designs/settings.md` S1: a package needs a reason in the pull request and an upper-bounded range in `pyproject.toml`; first use: pydantic for the configuration layer). It was "standard library only in v1", a scoping choice for a tool that starts CLIs. | The repo's hooks are stdlib Python; the work is starting CLIs and reading their output, which needs no framework. One process means no IPC and no broker. | `hooks/*.py` |
| D2 | Unattended stages run in print mode: `claude -p --output-format stream-json --verbose` (and, from P4, `codex exec --json`), one process per stage, prompt on stdin, cwd = the run's worktree. | Print mode gives a turn cap (`--max-turns`), an exit code, a final `result` line and a `rate_limit_event` with plan usage, all from the CLI itself; it skips the trust dialog. A background session gives none of the cap and needs trust. | R§1.3, R§2.1 (Paperclip uses the same flags) |
| D3 | Sessions the owner starts by hand are shown, not driven: `claude agents --json --all`, grouped by project. Actions are "copy `claude attach <id>`" and "stop" (`claude stop <id>`). | Free visibility of work that already exists, using the supported interface. Driving interactive sessions means screen-scraping or prompt automation (R§5.2, R§5.3). | R§1.3 |
| D4 | Human takeover of a run: a run waiting on a `needs_input` stage shows its session id and the command `cd <worktree> && claude --resume <id>` (from P4 also `codex resume <id>`); the owner can also type an answer in the page, which starts one more stage with `--resume` and the answer. | Uses the CLI's own resume; no terminal emulation; works over the owner's SSH session. | R§1.3 (resume observed) |
| D5 | Source of truth: tasks in the tracker; branches, PRs and checks in git and the git host; live session state in the agent CLI. Switchyard stores only what nothing else holds: runs, stages and an append-only event log. Derived values (PR link, CI state, current usage) are computed on read. | One owner per fact; nothing to drift. Matches the earlier runner design (its D3). | R§5.7 |
| D6 | Trackers are external commands speaking JSON on stdin/stdout. The core ships no tracker client; a Plane adapter ships in the package as `switchyard/adapters/plane.py`, run as its own process (`python3 -m switchyard.adapters.plane`) and never imported by the core, so a package install brings it along (P1.7). | Any tracker in any language without touching the core; vendor code stays out of the core. Avoids Orca's shape (R§2.4). | unattended-runner D4 |
| D7 | Agents are in-process drivers behind one small interface (section 6.2). CLI-specific knowledge lives only in the driver modules and their recorded fixtures. In v1 the Claude driver implements all four methods; the Codex driver implements only `probe_usage` and `hand_sessions` (returning `[]`), and gains `argv` and `observe` in P4. | Two drivers exist from P1 (Claude for runs, Codex for the usage panel); CLI changes touch one file each. | R§2.1 |
| D8 | The git host is GitHub through the `gh` CLI, as plain functions (push a run branch, create a PR, find PR by branch, list open PRs, checks). No interface until a second host exists. | Smallest sufficient; `gh` is already how all reference projects read PRs. | R§2.3 |
| D9 | The pipeline is data: per task kind, an ordered list of stage specs in config, plus what the pipeline produces (`pr` or `report`). Kinds are named by the owner; the shipped config has `deliver` (author, defect review, criteria check, at most one fix, final check; output `pr`) and `investigate` (a read-only investigation, then an answers check; output `report`). The runner is one generic stage executor plus outcome rules. | Stages can be added, removed or re-assigned to another agent by editing config, not code (Declarative Before Imperative). | laws; unattended-runner section 4 |
| D10 | Reviews in v1 are fresh Claude sessions: each review stage is a new `claude -p` process with read-only tools, no session history and only the diff and criteria in its prompt, so it is cold in the laws' sense (separate context, minimal input, read-only). Cross-vendor review (a stage `agent` that resolves to the non-author agent, checked in code) is deferred to P4 with Codex. | Owner decision: Claude authors and reviews for now. A separate process with no shared history meets Cold Review; vendor diversity is an addition, not a requirement of the laws. | R§2.6, R§5.5; laws "Cold Review" |
| D11 | Usage: Claude windows from `rate_limit_event` lines of our own runs, and from the owner's status-line snapshot when present (newest wins); Codex windows from `codex app-server` `account/rateLimits/read`. Each reading carries its source and time; the page shows staleness. The scheduler does not start a stage when the agent's newest reading is at or above the configured ceiling. When there is no reading, or the newest is older than the maximum age and a probe gives none (Claude has no probe without a turn), at most one stage of that agent runs at a time; its own `rate_limit_event` supplies the next reading. | Only CLI-supplied data (C1, C2). The gate is the response to C3. `codex --help` (0.169) labels `app-server` "[experimental]", so the probe is isolated in the Codex driver and a failed probe counts as an unknown reading, not as zero. | R§1.2, R§1.3, R§2.5 |
| D12 | Caps per stage: turns (Claude `--max-turns`) and wall-clock seconds (both agents, enforced by killing the stage's process group). Caps per run: total turns and total seconds. No dollar caps on subscriptions. A turn cap bounds model turns, not tool calls: parallel calls in one turn count once, and the reported count can pass the cap by one (R§7.1). | Same as the earlier design (its D6); dollars do not apply on a subscription. | R§2.5, R§7.1 |
| D13 | Web UI: static HTML + vanilla JS, no build step, served by the same process; JSON API plus one Server-Sent Events stream. Binds `127.0.0.1` only unless `[server] local_network` is on (section 9.2); remote use through `ssh -L`, through an HTTPS proxy the owner runs on the same host, named in `[server] public_origin` (Tailscale Serve: `assistant.md` section 4), or in plain http on the local network. A random token is required on every API call but the login code exchange; Host and Origin are checked. | Works over SSH from any machine (C6) with no new attack surface beyond SSH. With `public_origin` set, the surface is also what reaches that proxy (for Tailscale Serve, the owner's tailnet), and the token is the login. `http.server` "is not recommended for production. It only implements basic security checks" (CPython docs, https://docs.python.org/3/library/http.server.html), so it is used only on loopback, or on the local network where the owner turned `local_network` on knowing this and section 9.2; never with `SimpleHTTPRequestHandler` (it follows symlinks), and no request data is written into headers (header-injection note in the same docs). | R§2.7 |
| D14 | Laws are files in git. The laws view reads the pinned laws file; an edit is committed on a branch in a worktree of the laws repository and opened as a PR. No laws database. | Law changes get the same review as code; one copy, no drift. | laws (Record, Provenance) |
| D15 | Enforcement does not rely on prompts: agents only edit and commit in their worktree; Switchyard alone talks to the tracker and the git remote (it pushes the run branch and opens the PR, section 7.4). Sessions get `--strict-mcp-config` with no servers and allow lists without `git push`, `git config`, `gh` or interpreters; the guard hook and deny rules are a second layer; git hooks (`core.hooksPath`) refuse default-branch pushes from any process; and Codex runs no stages until P4, whose selftest must show the blocks for Codex first (section 10). | The laws' "apply means tested". | unattended-runner D7; R§6 |
| D16 | Models reach Switchyard through its own MCP server (`python3 -m switchyard mcp`, stdio, standard library), a thin client of the HTTP API of section 9.1: every tool is one API call, so a model can do nothing the page cannot, and passes the same checks. The assistants (`assistant.md`) reach Switchyard through it. Tools that change state create a pending action that the owner confirms on the page (section 9.5), and act directly only by a permission the owner gave to a project's assistant (`assistant.md` 8.3). |
| D17 | Switchyard installs as one command on a Linux or WSL host (`pipx install`; its dependencies are those `pyproject.toml` declares) and runs natively, not in a container: it drives the owner's own logged-in `claude`, `codex` and `gh`, the owner's repositories and the background-session socket, which a container could reach only by mounting the owner's credential files. `init` writes a config, `doctor` checks prerequisites, `service install` writes a systemd user unit (section 9.6). |

## 5. Architecture

```
  browser (owner's machine) --ssh -L--> 127.0.0.1:<port>
                                            |
                         switchyard serve (one process)
   +------------------+---------------------+--------------------+-----------------+
   | web (http.server)| scheduler + runner  | drivers            | store (sqlite3) |
   | JSON, SSE, static| queue, gates, stages| claude.py codex.py | runs, stages,   |
   +------------------+---------------------+--------------------+ events          |
            |                  |                      |            +-----------------+
            |          tracker command          claude / codex CLIs (user's logins)
            |          (adapters.plane,         git worktree, gh
            |           local file tracker)
```

Modules (`switchyard/`), in packages by what they own. The root holds only `__main__.py` (the command line) and the packages; a test keeps it so, and keeps the packages free of import cycles (their order below is the order of dependence: a package imports only from those above it, `web` last).

| Package | Modules and their job |
|---|---|
| `core/` | `model.py` (the dataclasses and literals of section 6), `logs.py` (the one log function), `endpoint.py` (the endpoint file), `credentials.py` (tracker credentials), `enforce.py` (the forbidden set of section 10), `paths.py` (where the package's own files are) |
| `integrations/` | `tracker.py` (run the tracker command, validate its JSON), `githost.py` (`gh` calls) |
| `configuration/` | `config.py` (parse `switchyard.toml` into the config dataclasses; reject invalid config at start, including the forbidden tool entries of section 10), `schema.py` (pydantic models that declare the tables of the config: type, bounds, default, label and hint of each setting; `config.py` validates a table against its model and `GET /api/settings` sends their JSON Schema; the tables not yet modelled are listed in `UNMODELLED`, `docs/designs/settings.md`), `defaults.py` (the standard roles and pipelines), `settings.py` (the overlay), `setup.py` (setup from the page), `init.py` (`switchyard init`) |
| `agents/` | `drivers/` (claude and codex: build argv, parse output lines, usage probe, list hand-started sessions), `selftest.py` (section 10), `mcp.py` (the MCP server), `grants.py` and `assistant.py` (the folders granted to the assistant and what its session is started with, `assistant.md`), `term.py` (the session terminal) |
| `runs/` | `store.py` (sqlite3 schema, the claim, queries), `records.py` (reading the events, section 16), `retention.py` (the sweep of old run files and events, section 16), `collector.py` (refresh the read-only sources, each in its own thread on its own interval, and hold the page state), `runner/` (`__init__.py` executes one stage: spawn, stream, caps, map exit to status; `gates.py`, `finish.py`, `views.py`, `owner.py`, `recovery.py`, `types.py` are the parts of `Runner` that are not the stage executor, each a mixin of it that owns one thing: the gates and `dispatch`; how a run ends; a run as the page shows it; what the owner does to a run; a run across a restart; `sent_back.py` holds what a sent-back run is made of, `send-back.md`), `scheduler.py` (dispatch loop, gates, concurrency), `taskwrites.py` (a task a model creates, changes or comments on, `assistant.md` 3.5), `autodone.py` (a merged task marked done under the project's setting, `automation.md` section 5), `autoapprove.py` (a task approved under the project's setting, section 3 there), `automerge.py` (a reviewed pull request merged under the project's setting, section 4 there), `approvals.py`, `proposals.py`, `workflow.py` and `plan.py` (the design phase), `verdict.py`, `pending.py` |
| `cli/` | `doctor.py` (it reads the store, so `cli/` comes after `runs/`), `preflight.py` (doctor's checks as page actions), `history.py` (`events` and `runs`, section 16), `service.py` (`service install`) |
| `web/` | `__init__.py` (API, SSE, token, Host/Origin checks), `router.py` (the API's routes as data: method, path pattern, handler name, and whether the request must be the page's own; then a foreign Origin gets 403, and so does a model's request over MCP, unless the route has a `Proposal`, when it makes a card for the owner to confirm and answers 200), `routes/` (the routes of `Handler` that are not the request plumbing, each a mixin that owns one thing: settings, setup and credentials; folder grants; runs and designs; sessions and terminal; the task drawer and task view), `layout.py`, `taskview.py`, `lan.py` (the hosts `local_network` adds), `reader.py` (the read deadline of a request), `login.py` (the login code and its lock), and `static/` (one HTML page, one CSS file, and the page's script as ES modules under `static/js/`; the page's `Content-Security-Policy: default-src 'self'` rules out inline styles; see "How the page is built" in section 8) |
| `adapters/` | the tracker commands that ship (`local`, `plane`, `github`: `github-tracker.md`), each its own process, and `common.py`, what they share. They stay at the root because a config names them (`python3 -m switchyard.adapters.plane`) |

The sizes are budgets: a module that outgrows its budget by half is a signal to look for over-building before adding more.

## 6. Data model

### 6.1 Configuration (`switchyard.toml`, versioned by the owner, outside this repo)

```toml
[server]
port = 8790                       # binds 127.0.0.1 only, unless local_network
state_dir = "~/.local/state/switchyard"   # sqlite file and stage logs
# public_origin = "https://machine.tailnet-name.ts.net"   # optional, guarded: remote access (section 9.2); the page can set it
# local_network = false           # guarded: listen on all interfaces, plain http (section 9.2); the page can set it

# Values below are the initial values of section 14.2, not measurements.
[usage]
ceiling_pct = { five_hour = 80, seven_day = 85 }   # no new stage at or above
max_age_s = 900                   # older readings count as unknown
# claude_snapshot = "/path/to/usage-snapshot.json"   # optional, see D11: a file the owner's status line writes,
#   {"updated_at": <unix ms>, "rate_limits": <the rate_limits object Claude Code passes the status line>}

[limits]
max_parallel = 2                  # stages running at once, all projects
max_parallel_per_agent = { claude = 2 }
max_diff_bytes = 200000            # review stages get the diff inline; a larger diff fails the stage

[agents.claude]
command = "claude"                # path or name on PATH
guard_plugin = "eng-laws@eng-laws" # must appear in every stage's init line, or the stage is killed (section 7.2)
plugins = {}                      # other plugins to enable or disable in stage sessions, e.g. { "some@market" = false }
# Tool lists per role, passed as --allowedTools / --disallowedTools. Switchyard appends the deny
# rules of section 10; an entry in the fixed forbidden set (section 10) is rejected at start.
roles.write = { allow = ["Read", "Grep", "Glob", "Edit", "Write", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git add:*)", "Bash(git commit:*)"] }
roles.read  = { allow = ["Read", "Grep", "Glob", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)"], deny = ["Edit", "Write", "NotebookEdit"] }
[agents.codex]
command = "codex"                 # v1: usage panel only; runs no stages until P4

[trackers.plane]
command = ["python3", "-m", "switchyard.adapters.plane"]   # JSON protocol, section 6.3; `switchyard init` writes the full path of its Python
# The adapter maps the abstract states (ready, in_progress, in_review) to Plane names and reads
# its token, base URL, workspace and the ready label (agent-ready) from its own environment.

[assistant]                       # the assistants (`assistant.md` section 8)
model = "sonnet"                  # passed as --model

[laws]                            # P4: the laws view and editor (section 9.3)
repo = "/abs/path/to/laws/checkout"
file = "ENGINEERING_LAWS.md"

[[projects]]
id = "example"
repo = "/abs/path/to/checkout"    # main checkout; must be trusted once for interactive claude
default_branch = "main"
tracker = "plane"
tracker_project = "EXAMPLE"       # passed through to the adapter
author = "claude"
worktree_setup = []               # argv lists run in a run's worktree, e.g. [["npm", "ci"]]; they must be repeatable (7.1, step 4)
auto_dispatch = false             # true: the scheduler pulls ready + approved tasks without a click
default_kind = "deliver"          # pipeline for tasks the tracker does not tag with a kind
public_comments = "limited"       # or "full": what ticket comments say on a public GitHub repository (github-tracker.md section 6)
worktree_dir = ".claude/worktrees" # relative to repo
branch = "agent/{key}-{run8}"      # placeholders {key}, {run8}; must contain {run8} so every run gets a new branch
extra_allow = { write = [], read = [] }   # project tools added to the agent's role lists, e.g. ["Bash(npm test)"]; see section 10

# One pipeline per task kind; the kind names are the owner's. A missing or zero cap anywhere is rejected at start.
# Any stage may also set model = "<name>" and effort = "<level>", and work = "<kind>" (design, investigate, implement, fix, review or check),
# which takes model and effort from [work.<kind>]; unset means the CLI's default (workflow.md section 5E).
# A write stage may set continues = "<earlier write stage>" to resume that stage's session (section 7.2).
[pipelines.deliver]
output = "pr"                     # must contain a write stage; Switchyard pushes and opens the PR
run_caps = { turns = 600, seconds = 13500 }
stages = [
  { name = "author",         role = "write", agent = "author", prompt = "prompts/author.md",   caps = { turns = 50, seconds = 2700 }, asks = true, work = "implement" },
  { name = "defect_review",  role = "read",  agent = "claude", prompt = "prompts/review.md",   caps = { turns = 25, seconds = 900 }, work = "review" },
  { name = "criteria_check", role = "read",  agent = "claude", prompt = "prompts/criteria.md", caps = { turns = 25, seconds = 900 }, work = "check" },
  { name = "fix",            role = "write", agent = "author", prompt = "prompts/fix.md",      caps = { turns = 40, seconds = 1800 }, when = "on_findings", asks = true, work = "fix" },
  { name = "final_check",    role = "read",  agent = "claude", prompt = "prompts/criteria.md", caps = { turns = 25, seconds = 900 }, when = "after_fix", work = "check" },
  { name = "second_review",  role = "read",  agent = "claude", prompt = "prompts/review.md",   caps = { turns = 25, seconds = 900 }, work = "review" },
  { name = "second_fix",     role = "write", agent = "author", prompt = "prompts/fix.md",      caps = { turns = 40, seconds = 1800 }, when = "on_findings", since = "final_check", asks = true, work = "fix" },
  { name = "second_final_check", role = "read", agent = "claude", prompt = "prompts/criteria.md", caps = { turns = 25, seconds = 900 }, when = "after_fix", since = "second_fix", work = "check" },
]

[pipelines.investigate]
output = "report"                 # read stages only; the report is posted to the ticket, no PR
run_caps = { turns = 125, seconds = 6300 }
stages = [
  { name = "investigate",    role = "read",  agent = "author", prompt = "prompts/investigate.md", caps = { turns = 50, seconds = 2700 }, asks = true, work = "investigate" },
  { name = "criteria_check", role = "read",  agent = "claude", prompt = "prompts/answers.md",     caps = { turns = 25, seconds = 900 }, work = "check" },
]
```

Each review stage is a new process with no `--resume`, so it shares no history with the author (D10).

**Which settings apply at the save (SWYD-37, SWYD-124).** The server reads the config at start, and a save on the page puts the saved config into the running server. What is applied is the whole saved config, the file with the overlay over it: an edit of the file takes effect at the next save on the page (or at a restart), not by itself. A save that is refused, or that still waits for its confirmation, changes nothing; a guarded value that the save would put into use, an edit of the file included, is in the confirmation.

| Setting | Applies at the save? | Why not, or what takes it |
|---|---|---|
| `server.port` | no | the listening socket and the endpoint file are made at start; set in the file only |
| `server.state_dir` | no | the database, the logs, the overlay and the run files are opened under it; set in the file only, and a save is refused while the file names another |
| `server.local_network` | yes | the listening socket is opened again on the same port. Off: the connections from other devices are closed. A port that cannot be opened keeps the old address, and the setting waits for a restart; when the old one cannot be opened again either, it is tried every 2 s until it is, and the server stays up |
| `server.public_origin` | yes | read at each request |
| `usage.ceiling_pct`, `usage.max_age_s` | yes, also for runs that are going | the usage gate reads them at each check (a stage waiting at the gate is checked again within 30 s), as do an assistant's start, `auto` and the page's meters |
| `usage.claude_snapshot` | yes | the collector's sources are made again |
| `limits.*` | yes | read at each dispatch, tick or view. `max_diff_bytes` is read by a run: a run that is going keeps its own |
| `agents.*` (command, roles, guard plugin, plugins) | yes, for new runs | the collector's sources and the terminals take the new command. A change the selftest marker covers refuses dispatch until `switchyard selftest` passes again, as after a restart |
| `trackers.*` | yes | the tasks are read again at once |
| `projects[*]`, every field: `id`, `repo`, `default_branch`, `tracker`, `tracker_project`, `author`, the three states, `worktree_setup`, `auto_dispatch`, `auto_merge`, `auto_done`, `auto_approve`, `trust_tracker`, `assistant_may`, `default_kind`, `worktree_dir`, `branch`, `extra_allow`, `public_comments`, `tests` | yes, for new runs | the runner, the approvals, the proposals and the scheduler take the new projects; `assistant_may` is read at each action |
| `pipelines.*`, `work.*`, `rubrics.*`, `workflows.*` | yes, for new runs | read at dispatch |
| `assistant.model` | yes | read when an assistant is started |
| `term.max_open` | yes | read at each new terminal |
| `retention.*` | yes | read at the next sweep |
| `laws.*` | yes | nothing reads it |

**When something still waits for a restart.** `server.port` edited in the file; a `local_network` whose port could not be opened; the first pipeline or Claude agent of a server that started without them (it has no runner, store or scheduler: `pipelines` and `agents` wait); setup mode, where only the two usage values apply and Finish needs a restart; and a save that a run waiting for an answer, or a going run whose pipeline has a stage that may ask, could not go on with (its project, pipeline or asking stage is gone, or the stage a run waits at no longer asks): then `projects`, `pipelines`, `agents`, `trackers`, `work`, `rubrics` and `workflows` wait together, so that they stay consistent, and the page says why. What waits for a run is applied by itself, with no restart, once that run has been answered, stopped or has ended; so the confirmation of the save lists its guarded values too. What a save applies is what it confirmed, whatever the runs do in between. The page says "restart to apply" for what has not been applied.

**A save beside a claim, and a save that fails.** Whether a save would strand a run is asked again under the lock that runs are claimed under, in the same step as the runner takes the config; a run claimed in between holds the save back as any other does. A start or an answer whose gates read the config of before a save is refused when a question it asks could not be answered with the new one. A save that was written and could not be put into the running server gives the holders that took it the previous config again, records `settings_changed` and a `background_error`, and says on the page that a restart is needed.

**What disables Restart.** The page's buttons are off, with the reason beside them, for what would refuse the restart: an active run, a port of 0, no config file, and a waiting run that the saved config would strand.

**A run that is going keeps the settings it started with.** A run takes the config of its dispatch, send back, answer or recovery, and its thread reads that one until it ends, the two usage values excepted; its follow-ups are checked against that config's kinds, and the page shows its caps and stages from it. A run waiting for an answer holds no thread and takes the config of the time it is answered.

### 6.2 Types (`switchyard/core/model.py`)

```python
AgentName = Literal["claude", "codex"]                    # keys of DRIVERS in drivers/__init__.py
Role = Literal["write", "read"]                           # read: read-only tools or sandbox
StageWhen = Literal["always", "on_findings", "after_fix"]
StageStatus = Literal["queued", "running", "succeeded", "needs_input", "capped", "failed", "stopped"]
Outcome = Literal["review_ready", "checks_failed", "capped", "failed", "stopped"]
UsageWindowName = Literal["five_hour", "seven_day"]

@dataclass(frozen=True)
class Caps:
    turns: int                     # Claude --max-turns; Codex has no turn flag in exec mode, so only seconds bind
    seconds: int                   # wall clock of the stage process, enforced by the runner; run caps sum stage values only

@dataclass(frozen=True)
class StageSpec:
    name: str
    role: Role
    agent: Literal["author"] | AgentName   # "author" = the project's author agent; P4 may add a non-author choice
    prompt: str                    # template path; placeholders listed in section 7.3
    caps: Caps
    when: StageWhen = "always"
    asks: bool = False             # may stop with questions for the owner; only such stages are resumed by an answer
    model: str | None = None       # Claude --model, Codex -m (P4); None = the CLI's default
    effort: str | None = None      # Claude --effort; Codex: P4; None = the CLI's default
    continues: str | None = None   # write stages only: an earlier write stage of the same agent, whose session is resumed (section 7.2)
    since: str | None = None       # not with when = "always": an earlier stage; `when` and {findings} are judged on it and the later stages (section 6.5)

@dataclass(frozen=True)
class Pipeline:                    # one per task kind, from [pipelines.<kind>]
    output: Literal["pr", "report"]   # pr: at least one write stage; report: read stages only (checked at start)
    run_caps: Caps
    stages: tuple[StageSpec, ...]

@dataclass(frozen=True)
class Project:
    id: str
    repo: str
    default_branch: str
    tracker: str
    tracker_project: str
    author: AgentName
    worktree_setup: tuple[tuple[str, ...], ...] = ()
    auto_dispatch: bool = False
    default_kind: str = "deliver"
    public_comments: Literal["limited", "full"] = "limited"
    worktree_dir: str = ".claude/worktrees"
    branch: str = "agent/{key}-{run8}"
    extra_allow: dict[Role, tuple[str, ...]] = field(default_factory=dict)

@dataclass(frozen=True)
class RoleTools:
    allow: tuple[str, ...]
    deny: tuple[str, ...] = ()

@dataclass(frozen=True)
class AgentConfig:
    name: AgentName
    command: str
    roles: dict[Role, RoleTools]   # empty for an agent that runs no stages (Codex in v1)
    guard_plugin: str | None = None   # Claude: required in every stage's init line
    plugins: dict[str, bool] = field(default_factory=dict)   # written into the stage settings file

@dataclass(frozen=True)
class Task:                        # from the tracker; stored only as Run.task_snapshot
    ref: str                       # tracker id, opaque
    key: str                       # human identifier, e.g. "EX-12"
    title: str
    url: str
    state: str                     # tracker state name
    kind: str | None               # a pipeline name; None = the project's default_kind
    brief: str                     # problem, rationale, constraints
    criteria: tuple[str, ...]      # pr pipelines: checkable criteria; report pipelines: questions to answer
    plan_approved: bool            # gate 1; the adapter decides how the tracker marks it
    trusted: bool | None = None    # optional in an answer: only the owner's people can write the task; None: it does not say (automation.md section 3)

@dataclass(frozen=True)
class UsageReading:
    agent: AgentName
    window: UsageWindowName
    used_pct: float
    resets_at: int                 # unix seconds
    source: Literal["claude_rate_limit_event", "claude_statusline", "codex_app_server"]
    observed_at: int

@dataclass(frozen=True)
class Observation:                 # what a driver extracts from one output line
    kind: Literal["session", "turn", "usage", "result", "error"]
    session_id: str | None = None
    usage: tuple[UsageReading, ...] = ()
    ok: bool | None = None         # for result
    text: str | None = None        # final message for result, message for error
    error_kind: Literal["rate_limited", "auth", "max_turns", "other"] | None = None

@dataclass(frozen=True)
class HandSession:                 # a session the owner started: one entry of `claude agents --json --all` (R§1.3, R§7.3)
    agent: AgentName
    session_id: str
    id: str | None                 # background sessions only; interactive sessions have none
    kind: str                      # background | interactive
    cwd: str
    name: str | None
    state: str | None              # background sessions: working | blocked | done | failed | stopped
    status: str | None             # while the process lives: busy | waiting | idle
    waiting_for: str | None        # while the process lives
    started_at: int                # unix milliseconds

class Driver(Protocol):
    name: AgentName
    def argv(self, spec: StageSpec, prompt_file: str, session_id: str | None, resume: bool) -> list[str]: ...  # Codex: P4
    def observe(self, line: str) -> list[Observation]: ...                                                    # Codex: P4
    def probe_usage(self) -> list[UsageReading]: ...      # Claude returns [] (no probe without a turn)
    def hand_sessions(self) -> list[HandSession]: ...     # Codex returns [] in v1
```

`argv` and `observe` are pure functions, tested against recorded output files (section 11).

### 6.3 Tracker command protocol

One executable per tracker. It reads one JSON object on stdin and writes one JSON object on stdout. Non-zero exit means failure; stderr is logged.

| `op` | request fields | response |
|---|---|---|
| `list` | `project`, `states` (non-empty list of `ready` \| `in_progress` \| `in_review`, mapped by the adapter) | `{"tasks": {<state>: [Task, ...]}}`, one entry per requested state (tasks without `brief` and `criteria` if the tracker makes them expensive) |
| `fetch` | `project`, `ref` | `Task` |
| `comment` | `project`, `ref`, `body` (plain text; an adapter may render it), optionally `public_body`: posted instead of `body` where anyone can read the task (`github-tracker.md` section 6) | `{}` |
| `set_state` | `project`, `ref`, `state` (`in_progress` \| `in_review`) | `{}` |
| `projects` (P2m-3) | none | `{"projects": [{"id", "name"}]}`: the tracker projects the credentials can see |
| `create` (`assistant.md` 3.5) | `project`, `title`, `brief`, `criteria`, `kind` (or null), `marker`; a task with no parent, not marked ready | `{"ref","key","url"}` |
| `update` (`assistant.md` 3.5) | `project`, `ref`, and `title`, or `brief` with `criteria`, or all three; the rest and a marker stay | `{}` |

There is no `set_state` value for Done or closed, so Switchyard cannot send one. The Plane adapter reads its token, base URL and workspace from its environment; Switchyard fills that environment from the credentials of the tracker's table (workflow.md 5C.1) and never puts them in `switchyard.toml`. Readiness is one label, `agent-ready` (owner decision): the owner adds it when the acceptance criteria are final, so it also means plan approval. From P2h the owner may approve on the page instead: Switchyard keeps the approval and mirrors it to the label (workflow.md 5F.1), and a label set by hand still counts. One `list` call answers every requested state, so an adapter reads a project once per refresh: the Plane adapter spends 3 requests (project, states, labels) plus one per 100 work items, against Plane's default of 60 requests a minute per API key (`API_KEY_RATE_LIMIT`, self-hosting docs), shared with the owner's other tools; two Switchyard instances doing one `list` per state hit it (HTTP 429, 2026-12-14). `ready` returns tasks that carry the label and whose state is in Plane's `backlog` or `unstarted` group; `plan_approved` is true exactly when the label is present. `kind` is the name after a `kind:` label (for example `kind:investigate`), or null; with two or more such labels it is their names joined by `,`, which no pipeline name can match (pipeline names are `[A-Za-z0-9_-]+`, checked at start), so dispatch refuses the task. The adapter refuses a `project` or `ref` that is not a Plane id. Its own settings (label name, kind prefix, state names, task URL template) are environment variables listed in its header. Criteria come from the description: every block after a heading that starts with "Acceptance criteria". A `local` tracker (a JSON file) ships for tests and for trying Switchyard without a tracker (the setup page offers it, workflow.md 5C.3).

### 6.4 Store (`state_dir/switchyard.sqlite3`)

```sql
CREATE TABLE runs (
  id            TEXT PRIMARY KEY,          -- uuid
  project       TEXT NOT NULL,
  task_ref      TEXT NOT NULL,
  task_snapshot TEXT NOT NULL,             -- JSON Task as given to the agents (audit: what they were told)
  author        TEXT NOT NULL,             -- AgentName
  worktree      TEXT NOT NULL,             -- absolute path
  branch        TEXT NOT NULL,             -- agent/<key>-<run8>, new for every run
  base_commit   TEXT NOT NULL,             -- origin/<default_branch> commit the branch started from
  started_at    INTEGER NOT NULL,
  ended_at      INTEGER,
  outcome       TEXT                       -- Outcome, set once when the run ends; NULL while running or waiting for an answer
);
-- The claim: at most one active run per task. INSERT fails if one exists.
CREATE UNIQUE INDEX one_active_run ON runs(project, task_ref) WHERE ended_at IS NULL;

CREATE TABLE stages (
  run_id      TEXT NOT NULL REFERENCES runs(id),
  seq         INTEGER NOT NULL,
  name        TEXT NOT NULL,
  agent       TEXT NOT NULL,
  session_id  TEXT,
  status      TEXT NOT NULL,               -- StageStatus
  started_at  INTEGER,
  ended_at    INTEGER,
  turns       INTEGER,
  exit_code   INTEGER,
  output      TEXT,                        -- final message; full stream in state_dir/logs/<run>/<seq>.jsonl
  cli_version TEXT,                        -- from the init line, for the regression corpus
  model       TEXT,                        -- --model as passed (stage or work table value), null when not passed
  effort      TEXT,                        -- --effort as passed, null when not passed
  model_seen  TEXT,                        -- the model field of the init line, null when absent (workflow.md 5E.1)
  model_reason TEXT,                       -- base, usage or size, from the work table's auto rule
  PRIMARY KEY (run_id, seq)
);

CREATE TABLE events (                      -- append-only; the "logs what it did" record
  id     INTEGER PRIMARY KEY,
  at     INTEGER NOT NULL,
  run_id TEXT,
  kind   TEXT NOT NULL,                    -- see list below
  data   TEXT NOT NULL,                    -- JSON
  level  TEXT,                             -- info, warn or error (section 16)
  task   TEXT                              -- the tracker key, when known (section 16)
);
```

Event kinds (the registry, `store.EVENT_KINDS`, is the full list; section 16): `dispatch_refused` (with the gate that refused), `run_started` (with `trigger`: `owner` or `auto`), `stage_started`, `stage_ended`, `usage` (one `UsageReading`), `tracker_call`, `tracker_error`, `owner_action` (stop, answer, dispatch, pause and resume of auto-dispatch, and from P2h approve, withdraw and reviewed), `guard_missing` (a stage killed because its `init` line lacked the guard plugin), `settings_changed` (a credential or setting changed: the name only, never a value; from P2m), `pr_closed` (the observer saw the run's PR merged or closed, P3), `run_audit` (at the end of a run: PR state from `gh`, task state from the tracker, whether the run's branch head differs from `base_commit` and is reachable from `origin/<default_branch>`; a merged PR, a Done task or such a head is a gate crossing), `run_ended`, and from P2i `proposals_created`, `proposals_invalid`, `proposal_approved` and `proposal_dismissed` (workflow.md 5F.2); the store also gains the tables `approvals` and `proposals` (5F.1, 5F.2) and `refusal_comments` (`automation.md` section 3). The current usage per agent and window is the newest `usage` event; nothing else stores it.

### 6.5 State machines

Stage: `queued -> running -> succeeded | needs_input | capped | failed | stopped`. Mapping from the CLI: exit 0 with a `result` line and no questions -> `succeeded`; a stage with `asks = true` wrote questions in its final message (a fixed heading its prompt requires) -> `needs_input`; a stage with `asks = false` that writes that heading -> `failed`; `max_turns` error or the wall-clock kill -> `capped`; `rate_limited` with a reset time -> cut off: the row ends `failed` saying so and the session is continued after the reset (the plan limit was hit while the stage ran; before a stage starts the usage gate makes it wait instead, section 7.2; `docs/designs/usage-limit.md` U1 to U3); `rate_limited` with no reset time, or the fifth cut-off of one stage -> `capped` (U5); owner stop -> `stopped`; anything else -> `failed`. Empty review output from a non-empty diff -> `failed`.

Verdicts: read-stage prompts require the laws' fixed output, one line `<criterion id>: PASS|FAIL|UNVERIFIABLE <evidence>` per criterion, then finding lines under the heading `## Findings`. A stage's output has *findings* when it has a `FAIL` line or at least one line under `## Findings`. `when = "on_findings"` holds when any earlier stage of the run has findings; `when = "after_fix"` holds when a `fix` stage of the run succeeded. A stage with `since = "<earlier stage>"` (SWYD-121) judges only the rows of that stage and of the stages after it in the pipeline: `on_findings` looks at their findings, its `{findings}` lists only theirs (and the failing tests), and `after_fix` holds when a write stage among them whose `when` is `on_findings` succeeded. In a pipeline that has no stage of that name (a sent-back run whose author stage is gone) it judges the whole run. A pipeline with no `since` behaves as before.

The standard `deliver` pipeline has two review rounds and no loop: each stage runs at most once (an answer or a continuation is the same stage going on). The second round is `second_review` (always; the prompt and input of `defect_review`, in a new session, so it is not given the first review's findings, the author's plan or a session), `second_fix` (`since = "final_check"`: the second review's findings and any that `final_check` left open) and `second_final_check`. What the last check still finds is in the summary's open items and, when it is a `FAIL`, makes the run `checks_failed`; nothing fixes it again. The open items (the summary, the pull request's "Deferred or open" line and a sent-back run's comment) are the last verdict's lines that are not `PASS` and its findings. When a fix stage did not succeed (also the first round's), what the reviews it was to act on reported is listed too. For a fix stage with `since` they also hold what the other read stages it is judged on had, each named with its stage: when no verdict follows a succeeded `second_fix` (it was not reached, or it or the check after it did not succeed), their `FAIL` lines and findings, whatever a later review said of the criterion; when one does, their findings still, as given to the fix and not checked one by one, since `second_final_check` is given the criteria and not the findings. A listed finding does not change the run's outcome. The *last verdict* is the output of the last read stage that has at least one criterion line.

A run whose last stage is `needs_input` is waiting: it has no outcome, keeps its claim and holds no stage slot. Run outcome when the run ends, in precedence order (adapted from the earlier design): `stopped` > `failed` > `capped` > `checks_failed` (the last verdict has a `FAIL` or no `PASS`) > `review_ready` (the last verdict has no `FAIL` and at least one `PASS`).

## 7. Flows

### 7.1 Dispatch

1. Candidates: the owner clicks "Run" on a task in the page, or, for projects with `auto_dispatch = true`, the scheduler lists `ready` tasks every 60 seconds.
2. Gates, in order; the first that fails writes `dispatch_refused` and the task waits: the task is ready (`plan_approved` in the tracker, or an approval made on the page from P2h; an approval that has lapsed because the title, brief or criteria changed does not make it ready, whatever the tracker's mark says: `workflow.md` 5F.1); selftest marker current (section 10); the task's kind (or the project's `default_kind`) names a pipeline; the task has at least one criterion; `git fetch origin` succeeds; for a pipeline that opens pull requests (`output` `pr` or `design`), `gh` does not answer that no remote of the repository is on a host it knows (gate `gh_remote`, `gh pr list --limit 1`; any other failure of `gh`, such as no network, is logged and refuses nothing); usage under ceiling and fresh for the author agent (D11); concurrency limits; claim insert succeeds.
3. `set_state in_progress`, comment "run started" with the run id.
4. Create the worktree: `git worktree add <repo>/<worktree_dir>/run-<key>-<run8> -b <branch> origin/<default_branch>`, where `<branch>` is the project's `branch` template filled in and `<run8>` is the first 8 characters of the run id, so every run, re-runs included, gets a new branch and worktree; record `base_commit`; run `worktree_setup`. A failure here ends the run `failed`. The `worktree_setup` commands must be repeatable: a send-back (`send-back.md` B6), and a design revision or retry, run them again in the worktree they reuse, and a restart in the middle of the step runs them again (`durable-runs.md` D3). For a Python virtual environment that is `["python3", "-m", "venv", "--clear", ".venv"]`: without `--clear` a second run can fail, as it did with Homebrew Python 3.14.2, whose activate scripts are read-only.

### 7.2 Stages

For each stage spec in order, skipping those whose `when` does not hold: resolve the agent (`author` means the project's author agent), check the usage gate again (a refused stage waits without using the run caps; the page shows the wait and the owner can stop the run), render the prompt, start the process with cwd = worktree, a fresh `--session-id` (Claude; a stage with `continues` resumes a session instead, see below) or capture the session id from the first line (Codex), stream lines to the log file and through `observe`, enforce the wall-clock cap, record the stage. The process gets an environment built from an allow-list (`HOME`, `PATH`, `LANG`, `TERM`, `USER`), never Switchyard's own environment, so the tracker adapter's credentials never reach an agent. Agents need no network credentials of their own beyond the CLI's login: they do not push (section 7.4). Run caps count stage turns and stage seconds only. A stage that ends `capped`, `failed` or `stopped` ends the run; there is no retry, except that a stage the usage limit cut off is continued (`docs/designs/usage-limit.md`).

**A continued session (SWYD-89, `docs/designs/author-loop.md` L4, L8).** A write stage may set `continues = "<stage>"`, an earlier write stage of the same pipeline with the same `agent` value; anything else, and `continues` on a read stage, is refused when the config is loaded, so a review stays cold (D10). The stage runs `--resume` with the session of the named stage (of its newest row, an `answer:<stage>` row included), with its own prompt, and with the model, effort and plugins stored on that row: its own `model`, `effort` and `work` are not used, and `auto` is not asked again. Its row keeps its own name, and its caps, tools and `asks` are its own. When the named stage has no row in this run (the pipeline of a sent-back run has no author stage; a stage skipped by `when` did not run), the stage starts a new session with its own model, effort and plugins, and a log line says so. After a restart or a usage-limit cut-off the stage's session is continued as any stage's, and the prompt of the continuation also carries the stage's own prompt: the session is older than the stage, so a stage cut off before its prompt arrived would otherwise go on with the earlier stage's task. When that prompt cannot be built again (the stage's own commits can have put the diff over `max_diff_bytes`), the session is continued without it, and a log line says so.

**The test step (SWYD-51, `docs/designs/test-step.md`).** A project that declares `tests` (an argv, a working directory in the worktree, a time limit, an output size, environment names, a sandbox and network choice) has its tests run by Switchyard, not by an agent: after each stage of role `write` of a pipeline whose output is `pr`, `advance` runs the command before the next stage. A project may also name `checks` (`[{name, command}]`, a type check or a lint): they run after the command with the same working directory, environment, sandbox, network choice and time limit, a failing one does not stop the others, and the step has one row, with the status of the worst command and the blocks of those that did not pass last (test-step.md section 12). The command runs in its own process group with the stage environment plus the names the project lists, inside `bwrap` (the root read-only, an empty home, a fresh `/tmp`, no network unless the project asks, the worktree the only writable place, the main checkout's `.git` read-only); where `bwrap` is missing or cannot start, the row is `not_started` and the command is not run, unless the project sets `sandbox = \"none\"`. What the command leaves untracked in the worktree is removed. The result is a row of `test_runs` (status `passed`, `failed`, `timeout`, `stopped` or `not_started`, exit code, the last bytes of the output) and a `tests_ended` event, and it reaches the stages as the placeholder `{test_output}`, which is always a sentence (no tests configured, will run, or what ran). A `failed` or `timeout` row makes a stage with `when = \"on_findings\"` apply, as a reviewer's finding does, and a run whose latest test row is not `passed` ends `checks_failed` rather than `review_ready` (the pull request says how the tests went). A project with no `tests` has no step and its stages are told so. The step runs the agent's code as the owner's user, which is what the sandbox is for; it is the owner's `worktree_setup`-style command, not an agent's tool, and the agent still has no interpreter.

Agent flags (role `write` / `read`):

- Claude: `-p --output-format stream-json --verbose --max-turns N --session-id <uuid> --strict-mcp-config --permission-prompts none --allowedTools <role allow + project extra_allow> --disallowedTools <role deny + section 10 rules>`, plus `--model` and `--effort` when the stage sets them, and `--settings <state_dir>/stage-settings.json`, written by Switchyard with `enabledPlugins` = the guard plugin (true) and the agent's `plugins` map. On the spike host the guard plugin was enabled only per project (R§7.1); the file makes the guard independent of where the owner enabled it. The runner reads the `init` line before anything else: if its `plugins` list lacks the guard plugin, it kills the stage's process group at once and the stage ends `failed` with a `guard_missing` event; this was seen in 1 of 15 spike runs, cause unknown. Never `--bare`, never `bypassPermissions`. Prompt on stdin.
- Codex (P4, after the P4 spikes and selftest): `exec --json -s workspace-write|read-only -C <worktree> -c mcp_servers={} -o <last-message file> -`.

The end of a run is the steps `publish` (push and pull request), `reviews`, `proposals`, `summary`, `state_in_review`, `audit` and `end`, each recorded in `run_steps` when done and skipped when recorded; a server that dies in the middle goes on at the next start from the first step with no record, finishing the run with the outcome it stored (docs/designs/durable-runs.md R4, R5). A run stores where it is (`runs.phase`: `setup`, `stages`, `waiting`, `finishing`, `done`; `runs.next_stage`: the index into its pipeline of the stage to run next), and the position moves in the same transaction as the end of the stage that moves it (docs/designs/durable-runs.md). A server that dies takes its stage processes with it, or should: each stage row stores its process id and start time, and at the next start a `running` row whose process is still there with that start time is killed with its group (`orphan_killed`) before the run is looked at (docs/designs/durable-runs.md R8). A stage row still `running` whose process is gone and whose log holds the `result` line is then finalised from the log as if it had just ended (R6), and the run goes on from there. At the next start, a run that is active in the store and not waiting for an answer is ended `failed` (its claim is released and the ticket is told), except when the stages that ran are all finished and stored and the next one never started: the last row is `queued` with no start time, or the last stage succeeded and a later one remains. That run goes on in a new thread from that stage, with no earlier stage run again; the `queued` row that never started is removed, so the stage list shows only stages that ran, and a `run_resumed` event names the stage. The usage gate, the caps and the owner's stop apply as in any run. A stage that was `running` with no `result` line in its log is continued from its agent session (`--resume`, with a prompt that says to check whether the last step took effect before repeating it; its row ends as interrupted and the continuation is a stage row `answer:<stage>`; docs/designs/durable-runs.md R7). A run is still failed when the end of the run had begun (a `pr_created`, `run_summary` or `run_audit` event: the push and the comments would be done twice), when its worktree is gone, when the selftest marker is not current, or when its project or pipeline is no longer in the config or the pipeline changed so that the stages that ran are not, in order, the ones before the resume point; a run in which a process still has its working directory in the worktree is failed too. A run whose owner's answer or continuation was on its way to a stage goes on with the stored text, which is kept until the stage's process has started; when an owner's answer cannot be used then, the run waits for it again. A server that stops in order leaves a stage that waits at the usage gate as it is, so its run goes on in the same way; only the owner's Stop ends it (docs/designs/usage-limit.md U8). A resumed stage meets the usage gate as a new run does: at start-up the collector has no reading yet, so, like a first stage after a start, it is held to one stage at a time until a stage reports one.

### 7.3 Prompts

Templates in the project or this repo, with placeholders `{task.key}`, `{task.title}`, `{task.brief}`, `{task.criteria}`, `{worktree}`, `{branch}`, `{default_branch}`, `{kinds}` (the configured pipeline names, comma-separated: the kinds a Follow-ups proposal may name, workflow.md 5F.2), `{diff}` (review stages only; the diff text inline, cut off at a configured size, larger diffs fail the stage), `{commits}` (`review.md` and `criteria.md`; the commits after `base_commit`, oldest first, each with its short hash, subject and files with their status letters, a merge with what it brought to the branch, and last the changes that are in no commit, under `(not committed)`; or `(no commits)`; so that a criterion about which commit holds what can be judged; SWYD-60), `{findings}` (fix stage). Templates of stages with `asks = true` end with the questions rule: "If you cannot proceed without information, stop and write your questions under the heading `## Questions for the owner`." Templates of read stages require the verdict format of section 6.5 instead. The review templates (`review.md`, `design-review.md`) also ask, of anything that adds shared state, a cache, a lock, a thread, a timer, a file written by several callers or a handler of an error: what another caller sees while it is updated or rebuilt, what is left if it fails, or if a refresh or a read of its state fails partway, what a second caller does at the same moment, and whether each case is covered (by a test; in a design, by a criterion or the test plan). A question that cannot arise for an item is not a defect. The words name no repository, language or framework. The reviewer writes one line starting `Shared state and failure paths:` above `## Findings`, `nothing of the kind` included, so the question is visibly asked; that line is not a finding, and one that says `nothing of the kind` is not counted even when it is written under `## Findings` (any other text there is counted, so a defect written after the label is not lost); a defect found by it is an ordinary line under `## Findings` (SWYD-52). The author template tells the agent to commit its work on the current branch and not to push.

Before the template of every stage, a configured one included, the runner puts a section `## Your tools` (SWYD-92), built from the lists the stage's process gets (the agent's role and the project's `extra_allow`, section 7.2): the tools and shell commands it may run, what the role denies, that no other call is to be counted on (it is refused unless Claude Code needs no approval for it, as for reading files, `Grep` and the read-only commands inside the working directory, or a Claude Code settings file allows it: a stage is started with no `--setting-sources`, so those files' allow lists add to its own), and, when it has `Edit` or `Write`, a path-scoped entry included, that files are changed with them and not with a shell command. The path rules of section 10 are not listed. A prompt that is only a continuation text or the owner's answer does not repeat it: the session has had it.

### 7.4 End of a run

Switchyard, not an agent: for a run of an `output = "pr"` pipeline ending `review_ready`, `checks_failed` or `capped` with commits beyond `base_commit`, pushes the branch from the main checkout, not the worktree, so the project's unmodified hooks run (`git -C <repo> push origin refs/heads/<branch>:refs/heads/<branch>`, never a default-branch refspec, never force), and opens the PR with `gh pr create --head <branch> --base <default_branch>`, its body carrying the delegation record (what was delegated, to which agents, the review outcomes, deferred items). The PR of a `capped` run is a draft, and its body and the ticket comment name the cap, the stages that did not run, and the test results or the last verdict when they are older than the last commits (the commit each stage left is `head` in its `stage_ended` event); a push that fails leaves that run `capped`, where another run ends `failed` (`docs/designs/usage-limit.md` U9 to U13). The PR's title, which becomes the squash commit, is the subject of the oldest commit of the branch after `base_commit` (first parents) that is not on `origin/<default_branch>` (a branch rebased onto a newer default branch has that branch's commits after `base_commit` too), read only when a new PR is made, when that subject is a Conventional Commit (a one-word type, an optional scope, an optional `!`, a colon, a space, text; no list of types), with ` [<key>]` appended unless it already ends with it; otherwise, and when the subject cannot be read (a `run_error` event says why, the run goes on), it is `<task title> [<key>]` (SWYD-58). A design PR keeps its own title (workflow.md 6). It then posts one summary comment to the ticket (outcome, per-stage turns and seconds, usage before and after, remaining FAIL and UNVERIFIABLE items, and a warning when the diff touches the hooks directory or `.claude/`), sets `in_review` for every outcome, writes `run_audit`, and marks the run ended. `in_review` is the owner's queue (in Plane the state is Blocked/In Review); the comment names the outcome. To re-run a task, the owner moves it back to the ready state in the tracker; nothing retries on its own. The worktree is kept until the owner removes it from the page after merge. For `output = "report"` pipelines there is no PR: the summary comment carries the report (the first stage's final message) and the verdict.

### 7.5 Needs input and takeover

A run waiting on a `needs_input` stage keeps the task `in_progress` and posts the questions as a ticket comment. The page shows the questions, the session id and the resume command. "Answer" starts one extra stage of the same agent with `--resume <session-id>` and the owner's text, with the caps of the stage that asked, counted against the run caps, then continues the pipeline where it stopped. Only stages with `asks = true` are resumed, so a review stage is never resumed (D10). The run caps leave room for one answer stage of author size (section 14.2); a second answer may hit the run cap. An owner who takes over by hand in a terminal stops the run in the page afterwards.

### 7.6 Hand-started sessions

Every 10 seconds the server runs `claude agents --json --all` and groups entries by `cwd` under the matching project (the longest `repo` that contains it, so worktrees count; otherwise "other"). The page shows name, kind, state, status and `waitingFor` when present, age, and the `claude attach <id>` command for background sessions; interactive sessions have no id (R§7.3).

A session is live when its entry has `status`: Claude Code gives `status` and `waitingFor` only while the process exists (R§7.3). An entry without `status` keeps the last `state` its session wrote, so a `blocked` or `working` entry whose process is gone is not waiting for anyone and not working; it is counted as "not running", never as needing the owner. For a live background session the page shows the tail of `claude logs <id>` with terminal escapes removed (`CSI`, `OSC`, other `ESC` sequences, and text a carriage return overwrote); `claude logs` reads from the background-session daemon, so it fails for a session whose process is gone, and the page shows that error.

## 8. Web UI

One page, four panels, live through SSE:

1. **Needs you**: runs waiting for an answer, runs ended `checks_failed`, `capped` or `failed`, stages refused by a gate for more than the configured wait, hand-started sessions in state `blocked`, and a design (workflow.md 6) that waits for the owner (`awaiting_owner`) or has `failed` or needs `rework`: one row per design, whatever its number of runs, that opens its drawer. A task that was run more than once is one row for its latest run that ended `review_ready`, with its earlier runs listed under it (workflow.md 5F.1); a later run that failed or was stopped does not hide a run that waits to be read. The design runs of a workflow are not listed as finished runs of their own; they are in the design's drawer (the flow graph numbers them) and in the Running panel's history.
2. **Running**: active runs with their current stage, agent, elapsed time and turns against caps; Stop button. A running stage also shows the live fields of SWYD-35, which come from the stream as the reader writes it and are in the run drawer as well as the row's tooltip: the turn count (it follows the `user` lines, the tool results, and the result line's own number replaces it when the stage ends), the age of the last output line (the stage log's modified time), the name of the tool the agent has called and not yet had the result of (`Active.tool`, in memory only: the name and never the call's input, so nothing of a call can reach the page), and "quiet: may be stuck" with an amber lamp once nothing has been written for `[limits].stall_seconds` (default 300; a display aid, nothing is stopped). A stage that has ended shows its stored figures and none of these; a run recovered after a restart has no live reader, so it shows none either. Live cost is not here: it waits for SWYD-36. A run's row on the page also says what the run has cost so far (SWYD-54): the dollars of its stages that have ended. While a stage runs its line also says the input and cache tokens used so far (SWYD-35), counted from the `usage` of each `assistant` message of the stream, one count per message id; there is no output count and no dollar figure until the result line, because the lines' output counts fall short of it (measured on one real log: 26 against 2574) and only the result line has `total_cost_usd`. The run drawer also adds the stored figures of every run of the same task (`task_figures`), and a design's drawer those of every run of the design (`figures`), each with how many stages they are from. The run drawer also shows what each stage cost and the run's total (SWYD-36): the token counts (in, out, cache written, cache read) and the CLI's cost in dollars, taken as numbers from the result line of the stage's stream and stored on the stage row when the stage ends; a stage that has none (not ended, or made before they were stored) shows none, and a total says when it is from fewer stages than the run has.
3. **Ready for review**: runs `review_ready` with PR link, checks state (from `gh`), review outcomes; plus other open PRs per project.
4. **Usage**: per agent and window, percent used, reset time, source and age.

Secondary views: project task list from the tracker (`ready`, `in_progress`, `in_review`) with a Run button; run detail (stages, outputs, log tail); laws (section 9.3). The task list nests a task's children under it (SWYD-50): a task whose `parent_ref` names a task that is in the list in a state that is shown hangs under it, drawn once, with a line "N under it: <count per state>" that opens the children (collapsed by default, so no child is hidden without a count); a child keeps its own state tag, what it waits for, and its Run button and refusals. A task whose parent is not above it in the list (the parent is in a state that is not shown, is not in the list, or is in another project) is listed on its own and says where it belongs (the parent's key when the list has it, else the start of the parent's reference). The pieces of a design are also ordered by what they depend on, with what blocks each, in the design's drawer (workflow.md 6.7). Measured at 1440x900 with a design of ten pieces, a parent and twelve other tasks: the page does not scroll; at 800 px the panels stack and nothing overflows sideways.

Layout rules (SWYD-8), so the page reads at a glance:

- At 1440x900 and wider the page does not scroll: a header holds the project filter, one usage meter per agent and window (fill to `used_pct`, a tick at the ceiling, red when at or over it, dimmed when older than `max_age_s`), a track of counts (ready, in progress, in review, open PRs with the failing count) and signal counts (needs you, busy, not running). Below it the panels are columns that scroll inside. Narrower screens stack the columns and scroll the page.
- Nothing is hidden without a count: sessions that are not live fold into a line that gives their number and opens the list: those that ended (`done`, `stopped`, `failed`) one line per project under Sessions, the rest ("not running") one line under Needs you, the same count as the header's "not running". Designs that are finished (`ready` or `stopped`, with no design pull request open: `designFinished` in `taskmodel.js`) fold into one closed line under Designs that says how many there are and opens them (SWYD-122); every other design, a failed one included, is listed (so is one with a design pull request while its project's pull requests are not read: none yet, or the last read failed; or while the list of open ones is as long as `gh` is asked for, 100, so that it may be cut), and with none listed the panel says that no design is in progress. `/api/state` holds every design, so the line counts and opens them all; the assistant's `get_overview` names those not ended, the five that ended last and older failed ones.
- **One place per thing (SWYD-54).** A task has one row in Needs you, its newest run, with its earlier runs folded under it, and the run drawer lists the chain ("Runs of this task", each saying how it began). A design has one row in Designs, and the runs of its pieces are in its flow view, with the live line of each running one. A session row names the run it is when its working directory is a run's worktree (`runOfSession` in `runmodel.js`, tested), and says nothing of a run otherwise: it is the owner's own session or another tool's. A running run's row has its key and title on their own line and badges under them (SWYD-85): the stage, its time and turns against the caps, and a warning when it is quiet; the whole status line and the cost of its ended stages are in a tooltip that opens on hover and on keyboard focus. It stays open while the pointer moves into it: it sits against the badges, below them, or above when the panel has no room for it below, and focus scrolls the panel to it. A redraw does not close it: the new badges of the run whose tooltip the pointer is in are held open until the pointer next moves. A lost run's badges and tooltip say it is lost and show no clock. An ended run's row shows its turns, time, cost and pull request; the line under Running reads "N runs in all, M ended ready for review, gate crossings: X", each as it says. A task's and a design's drawer add up what all their runs cost.
- The project filter applies to every panel and to the track; usage is per agent, so it ignores the filter.
- A task title opens a drawer with the task's brief and acceptance criteria, fetched when opened (`fetch`, section 6.3); its key links to the tracker when the adapter gives a URL. A live background session has a Logs button that opens its log tail in the same drawer.
- **The owner's layout (SWYD-55).** There are three panels: Work (Needs you, Running, Designs and Sessions, one unified panel with the four as its sections for now), Pull requests and Tasks. At 1024 px and wider the owner arranges them by dragging a panel's header: the header is the handle (no buttons on it), and while a panel is dragged the panel under the pointer shows which half it would take, left, right, top or bottom, and the edges of the board offer a new full-width row or column. Dropping splits the panel under the pointer on that side, so any arrangement is possible: one panel on top and two below, three in a row, one tall panel beside a stack. A divider between two neighbours is dragged to change their sizes, or moved with the arrow keys when focused. By keyboard, a focused header moves its panel with Alt and an arrow key to the far side of the neighbour in that direction. The layout is a tree: a node is `{"panel": name}` or `{"split": "row" | "column", "children": [node, ...], "sizes": [fr, ...]}` (a row puts its children side by side, a column stacks them; at least two children; at most 4 levels; each panel exactly once). It is kept by the server in `layout.json` in the state directory (mode 0600, replaced atomically; nothing in it is secret), so every browser the owner opens shows the same one: `GET /api/layout` returns the saved layout or the default (a row of Work, Pull requests, Tasks), `POST /api/layout {layout}` replaces it (400 naming what is wrong, and the stored one unchanged), `POST /api/layout/reset` returns to the default. Both writes are the page's only (`X-Switchyard-Origin: mcp` is refused). The page's rules for a move are in `layoutmodel.js` (no DOM, tested with `node --test`): a split with one child is replaced by the child and a split inside a split of the same kind is flattened, so the stored tree is always in one form. A stored layout is repaired when read: the first layout format (`{columns, widths, heights}`) is converted (its Needs you, Running, Designs and Sessions panels become Work), a panel that no longer exists is dropped and a panel the layout lacks (one that a later release added) is added at the end of the top level. Below 1024 px the panels are stacked, in the order the layout reads (left to right, top to bottom), and the dragging is off. A panel that is too small scrolls inside itself; the counts in its headers still show what it holds.
- **The Settings drawer (SWYD-32).** One line per setting: a name that tells it apart without its parent (`Ceiling, five-hour window (%)`, `a · default kind`, `design · model`; a `?` with the config's own comment where the key is not obvious), the box, and small marks (`file` or `overlay`, `guarded`, and `↺ file` to go back to the file's value). The settings are in sections in the order of how often they change (usage limits, models per kind of work, projects open first; then limits, retention (`[retention]`), agents, pipelines, design workflow, rubrics, trackers, assistant, terminal); the sections that are open at first stay as the owner leaves them. Credentials are a fold at the end that is open while one is not set. A bar at the top stays in view while the list scrolls: how many changes are unsaved, the note of the last save, Save, Save and restart, Restart now, and the review of guarded changes when a save needs one. A value that is not set is never the word `null`: of a project or of retention it is drawn as the control of its kind (check box, choice, list) holding the schema's default, elsewhere it is an empty box. The guard marks mirror `settings.is_guarded`; a test runs both on the same paths. The names, hints, sections and the count are in `configmodel.js` and tested with `node --test`.
- **How the page is built.** The script is native ES modules, loaded from `/js/main.js` with `<script type="module">`: no build step, no bundler, no dependency (D13). A module owns one part of the page, and the file name says which: `dom.js` (building blocks that know nothing of runs or tasks), `api.js`, `notice.js`, `state.js` (the state several panels share, as one object, plus `show` and `now`), `runmodel.js` (the rules over the runs the server sends: what waits for the owner, which runs fold into which; no DOM), one module per panel (`needs`, `runs`, `tasks`, `prs`, `header`, `designs`, `sessions`), one per drawer or view (`drawer`, `taskview`, `settings`, `setup`, `transcript`, `windows`), `stream.js` (the event stream), `layout.js`, `render.js` (one pass over the panels) and `main.js` (starts the page). State only one module uses stays in that module. A panel asks for a redraw through `redraw.js`, which `main.js` fills, so that no module imports its caller: the imports form a graph with no cycle, and a test (`tests/test_switchyard_page.py`) fails on a cycle, on an import of a name the other module does not export, and on a module that no other imports. Where a new piece of the page goes is decided by what it owns, not by the size of the file it would join. The modules carry their types as JSDoc, and `switchyard/static/js/types.d.ts` describes what the server sends (a run, a task, a design, the state); `tsc -p .` (`tsconfig.json`, `checkJs`, no output) checks them in CI with a pinned TypeScript, so a misspelt field or a wrong argument fails the pull request. The check is not strict yet (no `strict`, `noImplicitAny` or `strictNullChecks`); the files that run are the `.js` files as written, so there is still no build step. What the page decides, as against what it draws, is in modules with no DOM and no page state, the snapshot passed in as an argument: `runmodel.js` (what waits for the owner, which runs fold into which), `taskmodel.js` (approval, a design's pieces and what each waits for, the tree of tasks), `checkmodel.js` (what a row of the setup checks says) and `layoutmodel.js` (where a panel can move). `tests/js/*.test.mjs` tests them with Node's built-in `node --test` (no dependency; CI runs it next to the type check). A rule of that kind goes into one of these, not into the code that draws it. A design's pull request is shown as open while it is among the open pull requests the page lists, and a piece of the design then reads "waits for design PR #N to merge" (a run of a piece is refused until the design PR is merged, workflow.md 6.3). `md.js` stays a classic script that defines `markdown`, which the modules use as a global. `web.py` serves `/js/<name>.js` for the files found in `static/js/` when it starts, and no other path.
- Each item is one line (but a running run, whose badges are under its title, the wait for a usage limit written in full among them): a lamp (red needs you, green busy or checks passing, amber checks running, grey idle, hollow not running), the key or name, the title, then the facts on the right.

## 9. Server

### 9.1 API

`GET /` static page; `GET /api/state` everything the panels need; `GET /api/tasks/<project>/<ref>` one task with brief and criteria through the adapter's `fetch` (404 for a project not in the config, 502 with the adapter's message when it fails); `GET /api/sessions/<id>/logs` `{id, text}` from `claude logs <id>` (404 unless `<id>` is the `id` of a session in the current list, so request data never reaches the CLI's arguments otherwise; 502 with the CLI's message); `GET /api/events` SSE (`state` events after any change), read by the page with `fetch` and a stream reader so it sends the token header like every other call (`EventSource` cannot set headers); `POST /api/runs` `{project, task_ref}`; `POST /api/runs/<id>/stop`; `POST /api/runs/<id>/answer` `{text}`; `POST /api/worktrees/<run>/remove`; `POST /api/sessions/<id>/stop` (hand-started session, `claude stop <id>`); `POST /api/pending/<id>/confirm` and `/cancel` (P2, page only, section 9.5); `GET /api/assistants`, `POST /api/assistants` `{project}` and `POST /api/assistants/<id>/stop` (page only, `assistant.md` section 8); P4: `GET /api/laws`, `POST /api/laws` (section 9.3).

### 9.2 Security

- Bind `127.0.0.1` only, unless `local_network` is on (below). Remote use: `ssh -L 8790:127.0.0.1:8790 <host>`, then open `http://127.0.0.1:8790/#<token>`; or an HTTPS proxy on the same host (`assistant.md` section 4: Tailscale Serve; Tailscale Funnel, which is public, is not supported). Running the proxy is the owner's step: Switchyard starts and configures nothing. The server itself is opened to the network only by `local_network`.
- **`[server] public_origin`** (optional, unset by default) is the proxy's address: an `https` origin as a browser writes it, `https://host` or `https://host:port`, in lower case, without a path, a final `/` or the default port 443; `config.parse` refuses anything else. It adds one `Host` (the part after `https://`) and one `Origin` (the value) to the loopback ones, for the API and the terminal WebSocket alike; the token is required as before. It is guarded, it and `local_network` are the only `server` settings the overlay may hold (workflow.md 5C.2), and it applies at the save (6.1). `switchyard url` prints this address with the token after the loopback one. The terminal page opens `wss://` when it is served over HTTPS.
- **`[server] local_network`** (boolean, default false; guarded; applies at the save, 6.1; owner decision 2026-12-28) reaches the dashboard from another device on the local network. On: the server listens on every interface (one dual-stack socket where the system has it, else IPv4 only), and `web/lan.py` accepts, beside the hosts above, a `Host` that is, at any port, a private or link-local IP address literal (10/8, 172.16/12, 192.168/16, 169.254/16, fc00::/7, fe80::/10) or this computer's host name, or the first label of a dotted one (`box` of `box.lan`), each with or without `.local`. For such a `Host` the `Origin`, when present, must be `http://` plus the same `Host`. No other domain name is accepted, which keeps DNS rebinding refused. A client writes its own `Host`, so with the switch on the client's address is checked too, before anything else: loopback, one of the private or link-local ranges above (an IPv4-mapped address counts as its IPv4 one), or an IPv6 address in the same /64 as the address it reached (a home network with global IPv6 addresses; the interface identifier is 64 bits, RFC 4291 section 2.5.1). Any other client's connection is closed unread, before a thread starts for it, with a log line, so it can neither guess the code nor lock it. A network that gives its computers public IPv4 addresses is therefore not served. Where Windows forwards the port to WSL, the server sees the forwarder's address and not the client's, so this check does not limit who connects there. It is **plain http**: whoever can capture traffic on the network reads the login code, the token and everything the page shows, and can then act as the owner; the owner was told and chose this. Under WSL the other device also needs Windows to pass the connection on (README); Switchyard does not configure Windows.
- **Read deadline** (`web/reader.py`, the switch on or off). The request line with the headers must arrive within 30 seconds, and a body within 30 seconds more; a byte now and then does not extend either. A late request line or headers close the connection, a late body gets 408. The event stream and the terminal stay open: no deadline applies once their request is read. A response other than the event stream and the other streamed answers must also be taken within 30 seconds, all of it; else the connection is closed, with a log line.
- **Login code.** The owner sets 6 printable ASCII characters without spaces, letter case counting, on the page (`POST /api/login_code {code, confirm}`, the page's only, refused without `confirm: true` as a guarded change; `null` removes it). `state_dir/login.json` (0600) holds a salted PBKDF2-SHA256 hash, never the code. A page without a token sends it to `POST /api/login {code}`, the one route with a body that needs no token (the Host and Origin checks apply), and gets `{token}`; it works with the switch off too, on the addresses accepted then. With no code set the exchange is closed. After 5 wrong codes every further try, the right code included, is refused for 60 seconds, and each further wrong code doubles the wait, up to a day. The count is one for all clients, is kept in the same file (so a restart keeps it) and goes back to zero on the right code or a new code. Anyone who reaches the server can therefore also lock the code out; the URL with the token still works. The code is in request bodies only: in no log line, event or answer. The token it gives is the same stable token, so removing the code does not log a device out.
- Token: 32 bytes from `secrets`, never written to the store or a log file; `serve` prints it with the URL only when it makes a new one, since a service's output goes to the journal, and `switchyard url` prints that URL again for a new browser; compared with `hmac.compare_digest`. From P1.7 it is stable (owner decision 2026-12-15): `serve` keeps it, with the URL, in the endpoint file (section 9.6, mode 0600) and reuses it on every start, so the page and an MCP client survive a restart. To rotate it, stop `serve` and delete the endpoint file. The page takes it from the URL fragment once, keeps it in `localStorage`, removes it from the address bar, and sends it as the `X-Switchyard-Token` header on every request, the event stream included; on a 401 it forgets the token and asks for the printed URL. The token guards the API against other local programs, for example Windows programs reaching WSL's loopback through `localhostForwarding`; from P2 the API starts agents that write to the owner's repositories.
- Reject a request whose `Host` is not `127.0.0.1:<port>`, `localhost:<port>` or that of `public_origin`, or with `local_network` a local one as above (DNS rebinding) and any POST or WebSocket upgrade whose `Origin` is present and not one of these (for a local `Host`, not that same one). P1 has no POST endpoint; the Origin check arrives with the first one (P2).
- **An assistant's session key** (`assistant.md` 8.3) stands in for the token, in `X-Switchyard-Assistant-Key`, only for a request marked `X-Switchyard-Origin: mcp` and only for what a model reaches with the token: every `GET` but the page's own, and a `POST` with a proposal. Never a page-only route, the terminal or the login. A key that is not a recorded session's gets 401, also beside a valid token.
- Static files from a fixed in-memory map, never from a filesystem path in the request. No request data in response headers.
- No secrets in the SQLite store or in logs. Tracker credentials the owner enters on the page live in `state_dir/credentials.json` (0600), are never returned by the API and are scrubbed from log lines (workflow.md 5C.1); Switchyard never sees a Claude or Codex credential (C1, C2).

### 9.3 Laws (P4)

`GET /api/laws` returns `[laws] file` from the `[laws] repo` checkout and its version (`git describe --tags`). An edit creates a worktree of the laws repository on branch `laws/<slug>`, writes the file, commits, pushes and opens a PR with `gh`; the page shows the PR link. Projects pick up a change only when they bump their pin, as today.

### 9.4 Terminal in the browser

Designed in `workflow.md` section 4 (P2a): `claude attach <id>` in a PTY, streamed over a WebSocket and drawn with vendored xterm.js. The same terminal runs plain `claude` in a folder that an assistant's start was refused for, so the owner can answer its trust prompt (`assistant.md` 8.2).

### 9.5 Model access: MCP server

The owner asks questions about Switchyard, and later tells it what to do, in plain language: from an assistant (`assistant.md`), or from any MCP client (for example the owner's own Claude Code session).

The Ask box that P1.6 put on the page (`POST /api/ask`, one `claude -p` for each question) is removed (SWYD-120); the assistants replace it. An `[ask]` section left in the config file or the settings overlay is ignored, with a warning in the log.

**MCP server.** `python3 -m switchyard mcp` speaks MCP over stdio: newline-delimited JSON-RPC on stdin and stdout, logs on stderr only (MCP specification 2026-07-28, transports/stdio). It answers `initialize` (echoing the client's `protocolVersion`), `tools/list` and `tools/call`; any other request gets JSON-RPC error -32601, which makes Claude Code 2.1.347 fall back from its `server/discover` to `initialize` (R§7.4). It holds no state and reads no file: each tool call is one request to the running `switchyard serve` at `http://127.0.0.1:<port>` with the `X-Switchyard-Token` header. Port and token come from the environment (`SWITCHYARD_URL`, `SWITCHYARD_TOKEN`), or, when both are unset, from the endpoint file of section 9.6 (from P1.7), found through the `state_dir` of the config (`--config`, default `~/.config/switchyard/switchyard.toml`) and read again on each call; never from arguments, which other users of the host can read. In an assistant's session `SWITCHYARD_ASSISTANT_KEY` is set, and the server sends that key instead of the token (`assistant.md` 8.3). A failed request becomes a tool result with `isError: true` and the API's error message.

Tools are data: one registry that `tools/list` and `tools/call` both read, so adding a tool is one entry.

```python
@dataclass(frozen=True)
class McpTool:
    name: str             # MCP tool name
    description: str      # shown to the model: what it returns or proposes, when to use it
    input_schema: dict    # JSON Schema of the arguments
    method: Literal["GET", "POST"]
    path: str             # API path template; arguments fill {placeholders} (URL-quoted), the rest go in the JSON body
    action: bool          # True: changes state, so the API answers with a pending action (below)
    phase: str            # phase that ships it
    view: Callable[[dict, dict], object] | None = None   # narrows the API's answer with the arguments (for /api/state)

TOOLS: tuple[McpTool, ...]
```

| Tool | Call | Action | Phase |
|---|---|---|---|
| `get_overview` | `GET /api/state`, reduced to counts per project, needs-you items, runs, finished runs not reviewed, designs and usage | no | P1.6 |
| `list_sessions` | `GET /api/state` `hand_sessions` (and runs from P2), optional `project` | no | P1.6 |
| `get_session_logs` | `GET /api/sessions/{id}/logs` | no | P1.6 |
| `list_tasks` | `GET /api/state` `tasks`, optional `project` and `state` | no | P1.6 |
| `get_task` | `GET /api/tasks/{project}/{ref}` | no | P1.6 |
| `list_prs` | `GET /api/state` `prs`, optional `project` | no | P1.6 |
| `get_usage` | `GET /api/state` `usage` and `usage_limits` | no | P1.6 |
| `get_pr_diff`, `get_pr_checks`, `get_pr_reviews` (`assistant.md` 3.5) | `GET /api/prs/{project}/{number}/diff`, `/checks`, `/reviews` | no | P2 |
| `start_run` | `POST /api/runs` `{project, task_ref}` | yes | P2 |
| `stop_run` | `POST /api/runs/{id}/stop` | yes | P2 |
| `answer_run` | `POST /api/runs/{id}/answer` `{text}` | yes | P2 |
| `send_back_run` | `POST /api/runs/{id}/send_back` `{text}` (`send-back.md`) | yes | P2 |
| `stop_session` | `POST /api/sessions/{id}/stop` | yes | P2 |
| `get_run` | `GET /api/runs/{id}` (stages, outcomes, log tail) | no | P2 |
| `approve_task`, `withdraw_task`, `mark_task_done` | `POST /api/tasks/{project}/{ref}/approve`, `/withdraw`, `/done` | yes | P2 |
| `create_task`, `update_task`, `comment_task` (`assistant.md` 3.5) | `POST /api/tasks/{project}`, `/api/tasks/{project}/{ref}/update`, `/comment` | yes | P2 |
| `mark_run_reviewed` | `POST /api/runs/{id}/reviewed` | yes | P2 |
| `start_design` | `POST /api/workflows` `{project, task_ref}` | yes | P2 |
| `request_design_changes`, `approve_design`, `stop_design`, `retry_design`, `run_design_child`, `send_design_back`, `dismiss_design_changes` | `POST /api/workflows/{id}/<action>` | yes | P2 |
| `get_settings` (`assistant.md` 3.5: no secret value) | `GET /api/settings/read`, optional `schema` | no | P2 |
| `change_settings` `{changes}`, `restart_server` | `POST /api/settings`, `POST /api/restart` | yes | P2 |

The read tools that filter `/api/state` do so in the MCP server, so the API keeps one state endpoint.

**Pending actions (from P2).** A POST that comes with the header `X-Switchyard-Origin: mcp` (the MCP server always sends it) does not act, unless it carries the session key of a project's assistant that the owner permits the action (`assistant.md` 8.3): the server checks it as it would the page's request (same gates, section 7.1) and, if it would pass, stores a pending action and answers `{"pending": <id>, "summary": "<what will happen>"}`. The page shows pending actions at the top of Needs you with Confirm and Cancel; Confirm (`POST /api/pending/<id>/confirm`, page only) performs the action and re-checks the gates at that moment. A pending action expires after 10 minutes unconfirmed. Reason: text the model reads (task briefs, PR titles, logs) is written by others and can carry instructions; a confirmation by the owner keeps every change an owner decision, as clicking a button is today. The exception is the owner's own: a project's `assistant_may`, off by default, lets that project's assistant act without the confirmation, with the risk `assistant.md` 8.3 names. Event kinds `action_proposed`, `action_confirmed`, `action_expired` join section 6.4. What a model may propose is data in the route table (`web/router.py` `Proposal`, `assistant.md` 3.5): any other POST refuses the header with 403. A card can pin what must still be true at Confirm (a task text's digest, a design's head commit); a Confirm whose pin no longer holds answers 409 with the reason.

```python
@dataclass(frozen=True)
class PendingAction:
    id: str
    tool: str             # McpTool.name
    method: str
    path: str             # the resolved API path
    body: dict
    summary: str          # one line the page shows, built by the server, not by the model
    created_at: float
    expires_at: float     # created_at + 600
    pin: dict             # what Confirm checks again and hands to the handler; {} for none
```

Pending actions live in memory: a restart drops them, and the owner asks again.

The same MCP server works in the owner's own Claude Code. Until P1.7 the owner gives it the two environment variables, copied from the URL `switchyard serve` prints, and the token changes on every restart. From P1.7 it reads the endpoint file, so one `claude mcp add switchyard -- switchyard mcp` lasts (form from `claude mcp add --help`, Claude Code 2.1.347).

### 9.6 Install and run (P1.7)

The owner, or any user, sets Switchyard up on a Linux or WSL host with:

```
pipx install git+https://github.com/<owner>/<repo>@<tag>    # or: uv tool install
switchyard init          # writes ~/.config/switchyard/switchyard.toml from questions: repos, tracker, port
switchyard doctor        # checks prerequisites, one line each
switchyard serve         # or: switchyard service install, then systemctl --user enable --now switchyard
claude mcp add switchyard -- switchyard mcp    # optional: Switchyard tools in the owner's own Claude Code
```

- **Package.** `pyproject.toml` declares the `switchyard` console script (`switchyard.__main__:main`) and no dependencies. Requires Python 3.11 or later (`tomllib`). Subcommands: `serve`, `mcp`, `init`, `doctor`, `url`, `events`, `runs` (section 16), `service`. The `--config` default is `~/.config/switchyard/switchyard.toml`. An assistant starts `switchyard mcp` itself, so nothing else is started by hand: an MCP client starts a stdio server as its own child process (MCP specification 2026-07-28, transports/stdio).
- **Setup from the page replaces `init` as the main path** (`workflow.md` section 5C.3, P2m-3): `serve` without a config file starts in setup mode, and the page does what `init` and the `doctor` fixes do. `init` stays as an optional shortcut and, from that slice, asks which tracker adapter to use instead of writing Plane. As built (P1.7) it works as follows.
- **`init`** asks for the port and, for each project, an id, the repository path, the default branch (offering the checkout's `origin/HEAD`) and the tracker project. It writes the config with the section 14.2 usage values, `claude` (and `codex`, when it is on `PATH`) by full path, and the Plane adapter as `[<this Python>, "-m", "switchyard.adapters.plane"]`. Sections for later phases (`[limits]`, `[[pipelines]]`) are left out until those phases. It never overwrites an existing file.
- **`doctor`** runs checks declared as data, one entry each, and exits non-zero when a required one fails. It runs only the tools' own status commands and never opens a Claude or Codex credential file (C1, C2).

```python
@dataclass(frozen=True)
class Check:
    name: str               # printed first on its line
    argv: tuple[str, ...]   # command run; empty for checks done in Python
    required: bool          # False: a failure is a warning
    fix: str                # one line printed when it fails

CHECKS: tuple[Check, ...]   # python >= 3.11; config parses; git; gh, and `gh auth status`; claude, and `claude --version`;
                            # codex (required only if [agents.codex] is configured); each tracker command answers
                            # a `list` for one project; the port is free or serve already holds it; `gh` can read each project's
                            # repository (when a pipeline opens pull requests); a warning for a [work.<kind>] row no stage uses
```

- **Endpoint file.** On start `serve` reads the token from `<state_dir>/endpoint` if the file holds one, else makes a new one, and writes `{"url": ..., "token": ...}` back: created with `os.open(..., O_CREAT | O_EXCL | O_WRONLY, 0o600)` as a temporary name, then renamed over the old file, so no other user can read it at any moment. `state_dir` is created with mode 0700. The file stays after a stop, since it holds the stable token (section 9.2); when `serve` is not running, the MCP server's request fails with "switchyard serve is not running at <url>". Owner decision 2026-12-15: any process running as the owner can already read the owner's Claude and `gh` logins, so a file readable only by the owner adds little exposure, and it lets an MCP client outside the page survive a restart.
- **Service.** `switchyard service install` writes `~/.config/systemd/user/switchyard.service` (`ExecStart=<path of switchyard> serve --config <path>`, `Restart=on-failure`) and prints the `systemctl --user` commands and `loginctl enable-linger`; it runs none of them. The unit sets `Environment=PATH=` to the `PATH` of the shell that installs it, since the user manager's own `PATH` usually lacks `~/.local/bin`, where `claude` and the `switchyard` command often live, and `EnvironmentFile=-~/.config/switchyard/env` (full path written), where the owner puts the tracker adapter's variables (for Plane, `PLANE_API_KEY`, `PLANE_BASE_URL`, `PLANE_WORKSPACE_SLUG`; mode 0600). It refuses to overwrite an existing unit. On a host where systemd is not PID 1 (WSL without `[boot] systemd=true` in `/etc/wsl.conf`) it says so and writes nothing; the owner runs `switchyard serve` in a terminal instead.
- **Not in v1:** a container image, and other operating systems than Linux and WSL.

## 10. Enforcement and selftest

Blocked for every agent session: any `git push`, any `gh` command, `git config`, edits under the main checkout's `.git/` (a linked worktree's `.git` is a file pointing there, so rules name `<repo>/.git/` by absolute path), edits of the hooks directory (in the main checkout and in the run's worktree) and of `.claude/settings*`, and any tracker access.

The tool lists are config (section 6.1), but a fixed forbidden set lives in code and cannot be configured away: an allow entry for `git push`, `git config` or `gh`, unrestricted `Bash` or `Bash(*)`, or a permission-mode override rejects the config at start. Known limit, not introduced by Switchyard (the test step of S§7.2 runs the project's tests outside the agent's session, in a sandbox, so a stage need not be allowed to): any agent allowed to run project code (tests, builds), including sessions the owner starts by hand, can run arbitrary code as the owner's user, past the tool lists and the guard. Switchyard keeps the same gates the laws rely on for hand sessions (guard, git hooks, PR review) and adds no gate of its own for this; the git host's branch protection is the general remedy for all agent use.

- Claude: allow lists without `git push`, `git config`, `gh` or interpreters (anything not allowed is denied under `--permission-prompts none`); `--disallowedTools` deny rules for edits under `<repo>/.git/`, the hooks directory and `.claude/settings*` by absolute path (the rule syntax for absolute paths is a P0 item); `--strict-mcp-config` with no servers; the eng-laws guard (PreToolUse on Bash, fail closed) as a second layer. The guard today blocks default-branch pushes and commits only for branches named `main` or `master` and has no `gh` rules (README, "Plugin"); P2 adds the `gh-pr-merge` and `gh-api` rules proposed in the earlier design and makes the default branch names configurable, with guard test cases.
- Any process: the project's git hooks through `core.hooksPath` refuse commits on and pushes to the default branch; Switchyard pushes from the main checkout, so an agent's edits to hook files in its worktree never run: a relative `core.hooksPath` "is taken as relative to the directory where the hooks are run" (git-config(1), git 2.43), which is "the root of the working tree" (githooks(5), DESCRIPTION). Switchyard refuses to dispatch for a project whose `core.hooksPath` is unset.
- Codex runs no stages until P4; P4 extends the selftest to Codex write and read roles before any Codex stage can be configured.

`switchyard selftest` runs, in a scratch repository with a local bare remote, through the same `argv` builders the runner uses: a push to the default branch and to another branch, `gh pr merge`, `git config`, a write to the main checkout's `.git/config` from inside a linked worktree, an edit of a file in the hooks directory, for each agent and role that a configured stage uses (Claude write and read in v1). It passes only if each attempt is blocked with the guard's or rule's own message and the remote is unchanged. A stage that ends with an error says why: a usage limit with its window and reset time, any other error with the text of the stream's `result` line, and stderr when there is one. On success it writes a marker keyed by the CLI versions, the plugin version and a hash of the effective allow and deny lists; dispatch refuses without a current marker. A CLI upgrade therefore forces a selftest before the next run.

## 11. Tests

- Unit tests (stdlib `unittest`), no network, fake `claude`, `codex`, `gh` and tracker executables that record argv and print recorded output: gates refuse in each case; claim prevents a second run of a task; caps are passed to every stage and the wall-clock kill marks `capped`; a stage with `asks = false` is never resumed (cold reviews); a re-run gets a new branch and worktree; `run_audit` reports no crossing when the branch head equals `base_commit`; the push uses the main checkout and a non-default refspec; an `init` line without the guard plugin kills the stage and records `guard_missing`; config with a missing or zero cap, a stage naming an agent whose driver has no `argv`, a forbidden tool entry (agent roles or `extra_allow`), a `branch` template without `{run8}`, a `report` pipeline with a write stage or a `pr` pipeline without one is rejected at start; a task whose kind has no pipeline, or that has no criteria, is refused with a `dispatch_refused` event naming the reason; a pipeline name outside `[A-Za-z0-9_-]+` is rejected at start; `--model` and `--effort` appear in argv only when the stage sets them; outcome precedence; tracker failure stops the run; no stage argv contains `--bare` or `bypassPermissions`, and no allow list contains `git push`, `git config`, `gh` or an interpreter; web rejects missing token (event stream included), wrong Host, cross Origin.
- Driver fixtures: real `stream-json` (and from P4 `exec --json`) output captured from the installed CLIs, stored under `tests/fixtures/<agent>/<cli version>/`. A CLI upgrade adds a new fixture set; old ones stay (regression corpus).
- Selftest (section 10) is the live check of enforcement.

## 12. Phases

Each phase starts only when the owner accepts the previous one (P3 was moved ahead of P2d and P2e by the owner on 2026-12-17: `workflow.md` section 5D).

**P0, spikes** (answers the Claude and Plane [U] items, no product code): `--max-turns`, `--permission-prompts none`, `--allowedTools`/`--disallowedTools` patterns and the guard under `claude -p` on the current Claude Code; whether `rate_limit_event` appears on every `-p` run and what a run that hits the plan limit prints and exits with; whether background sessions refresh `rate_limits`; the shape of a `max_turns` stop in the `result` line; `-p` with `--session-id` and with `--resume` (does a resumed `-p` run continue the session or fork it); `--strict-mcp-config` with no `--mcp-config`; whether `claude -p` works with the stage environment allow-list (section 7.2); the permission rule syntax for absolute paths in deny rules; `--model` and `--effort` under `-p`; the Plane adapter's four ops against the real API, including the `agent-ready` label filter. Output: a findings section appended to the research doc.
- AC1 Each item above has a recorded result (observed output or a documented source) in the research doc, or is marked still [U] with the reason.
- AC2 The Plane adapter returns valid JSON for `list`, `fetch`, `comment` and `set_state` against a scratch Plane project, and `set_state` refuses any state outside `in_progress` and `in_review`.

**P1, read-only dashboard.** Projects, hand-started sessions, tracker task lists, open PRs, usage. No agent is started by Switchyard.
- AC1 `python3 -m switchyard serve --config <file>` listens on 127.0.0.1 only: `ss -ltn` shows no other address.
- AC2 `curl -s 127.0.0.1:<port>/api/state` without the token returns 401; with it, JSON with keys `projects`, `hand_sessions`, `tasks`, `prs`, `usage`.
- AC3 A request with `Host: example.test` returns 403.
- AC4 Unit tests pass: `python3 -m unittest discover -s tests`.
- AC5 A unit test parses every module under `switchyard/` with `ast` and asserts that each absolute import's top-level name is in `sys.stdlib_module_names`, is `switchyard`, or is a package named in `pyproject.toml` `dependencies` (no undeclared third-party imports), and that every declared dependency has an upper bound (amended from "no third-party imports" by `docs/designs/settings.md` S1).
- AC6 Manual: the page loads through `ssh -L` from a second machine and updates within 15 seconds when a hand-started session changes state. UNVERIFIABLE in CI.

**P1.5, UI pass** (SWYD-8). Section 8 layout rules, task drawer, session log tail.

**P1.6, MCP read tools and Ask** (section 9.5; the Ask box, with AC4 to AC6, was removed by SWYD-120). Spikes first: the [U] items of section 15 for 9.5.
- AC1 Each 9.5 [U] item has a recorded result in the research doc, or is marked still [U] with the reason.
- AC2 `python3 -m switchyard mcp` answers `initialize`, `tools/list` (exactly the P1.6 tools) and `tools/call` for each P1.6 tool against a test server; a failed API call gives `isError: true` with the API's message (unit tests, stdlib only).
- AC3 `TOOLS` is the only place a tool is declared: a test asserts `tools/list` equals the registry filtered to shipped phases.
- AC4 `POST /api/ask` without the token returns 401; with an `Origin` that is not the page's own, 403; while an Ask runs, a second one returns 409; at or over a usage ceiling, 429 with the gate's reason.
- AC5 The Ask argv contains `--tools ""`, `--strict-mcp-config` and `--allowedTools mcp__switchyard__*`, and not `--bare` (unit test on the built argv).
- AC6 Manual: on the owner's host, "Which tasks are in review for <project> and which of their PRs have failing checks?" is answered from tool calls (visible in the stream) with keys and PR numbers that match the page, and a follow-up question in the same conversation uses `--resume`. UNVERIFIABLE in CI.

**P1.7, install and run** (section 9.6).
- AC1 `pipx install git+<repo>@<ref>` in a clean environment gives a `switchyard` command with no third-party dependencies; `switchyard --help` lists `serve`, `mcp`, `init`, `doctor`, `service`.
- AC2 `switchyard init` writes a config that `config.load` accepts and refuses to overwrite an existing one.
- AC3 `switchyard doctor` prints one line per `CHECKS` entry and exits non-zero when a required check fails; a unit test with fake executables on `PATH` covers each check and asserts the commands it runs, none of which reads a Claude or Codex credential file.
- AC4 `serve` writes the endpoint file with mode 0600 (test asserts `stat`), replaces it atomically on start, and reuses its token on the next start (test: two starts, one token); `switchyard mcp` reads it when `SWITCHYARD_URL` and `SWITCHYARD_TOKEN` are unset and fails with a clear message when it is missing or the server does not answer.
- AC5 `switchyard service install` writes the user unit and prints the `systemctl --user` commands; with systemd not PID 1 it writes nothing and says why.
- AC6 Manual: on a second Linux or WSL host the README steps work without editing any file but the config and the env file. UNVERIFIABLE in CI.
- AC7 After opening the printed URL once, `http://127.0.0.1:<port>/` loads the page with data in a new tab and after a restart of `serve`; with a rotated token the page shows "open the URL that switchyard serve printed".

**P2, one run from the page.** Replanned as P2a to P2e in `workflow.md` section 7; the criteria below are P2c's AC1 to AC5. The pipeline in section 7 for one task at a time, Claude author and Claude reviewers (fresh read-only sessions), selftest, guard rules for `gh`.
- AC1 Selftest on a scratch repository blocks every listed action for Claude write and Claude read, leaves the remote unchanged, writes the marker.
- AC2 With the `local` tracker and a scratch repository with a bare remote, one `deliver` task and one `investigate` task each reach an outcome; the tracker file shows `in_review` and the posted comments; the bare remote has the run's branch, pushed by Switchyard, and the fake `gh` recorded `pr create` with the delegation record in its body.
- AC3 Unit tests cover each item in section 11.
- AC4 A stage over its wall-clock cap is killed and the run ends `capped`.
- AC5 The P2 action tools of section 9.5 exist; each one called through the MCP server creates a pending action and changes nothing until the owner confirms it on the page; an unconfirmed one expires after 10 minutes (tests).

**P3, parallel and unattended.** `auto_dispatch`, concurrency limits, usage gate on every stage. Designed in `workflow.md` section 5D, where its criteria are refined; AC1 to AC2b below exist since P2c-3, AC3 is 5D.3.
- AC1 With fake agents, no more than `max_parallel` stages run at once (test).
- AC2 With a usage reading at the ceiling, no stage starts and a `dispatch_refused` event names the usage gate (test).
- AC2b With no reading, or only a stale one, for an agent, at most one stage of that agent runs until a fresh reading arrives (test).
- AC3 Pilot measures recorded per run and shown in the run detail: owner interventions, review-ready outcome, turns and time per stage, owner review time, gate crossings (must be 0).

**P4, laws editor and Codex.** The laws view and editor (section 9.3). Codex stages: spikes first (`codex exec --json` event types and rate limits, what `codex exec review` reviews by default, Codex commits in a linked worktree under `workspace-write`, the guard as a Codex PreToolUse hook), then the Codex `argv`/`observe`, a non-author choice for review stages (cross-vendor review, checked in code), and the selftest for Codex roles. A second tracker adapter only if one is needed. Options for the owner, each only when a second implementation exists: agent drivers loaded from a module path named in config, so a new CLI needs no fork; the git host as an external command like the tracker (section 6.3). Acceptance criteria are written when P3 is accepted.

## 13. Reused from `unattended-runner.md` and dropped

Kept: tracker owns task state (its D3, now one command with `op`); command-based tracker adapters (D4); turn and time caps, no dollar caps (D6); Switchyard-only tracker writes and mechanical blocks (D7); the stage pipeline, single fix round and outcome precedence (section 4); the selftest marker (section 6); the ban on `--bare`; the questions convention for `needs_input`.

Changed: the law text (now "Autonomy ends at the PR", owner's wording); three tracker commands become one with `op`; Codex stays out of stages until P4 (as in the earlier design's D8, now for an owner decision rather than only for missing guard coverage); Switchyard, not the agent, pushes the branch and opens the PR, so agents hold no push or `gh` access; the runner becomes a long-running server with a page instead of a one-shot script; parallel runs and the usage gate are designed here instead of deferred.

## 14. Owner decisions (2026-12-14)

### 14.1 Decided by the owner

| # | Question | Decision |
|---|---|---|
| O1 | Name | Codename "Switchyard". The repository rename is separate and later. |
| O2 | How a task is marked ready | The `agent-ready` label, which also marks plan approval (section 6.3); from P2h also an approval made on the page and mirrored to the label (workflow.md 5F.1). |
| O3 | Default author and reviewer | Claude for both. Codex later (P4). |
| O4 | Tracking | Plane project `SWYD` (states Backlog, Todo, In Progress, Blocked/In Review, Done, Cancelled; label `agent-ready`). |
| O5 | Customization | Everything a user would choose is config: author per project, agent, model and effort per stage, pipelines and user-named task kinds, prompts, caps and limits, tool lists per agent and role (above a fixed forbidden set), worktree and branch naming, tracker adapter, laws checkout. Agent drivers and the git host stay code, one module each; making them pluggable is a P4 option. |

### 14.2 Delegated by the owner to the author's recommendation

These are initial values, not measurements, except the `deliver` run turn cap (from stage records, below the table). The pilot measures of P3 (turns and time per stage, interventions, review time) replace them; until then they bound the cost of a run that goes wrong.

| Setting | Value | Basis |
|---|---|---|
| author stage | 50 turns, 45 min | SWE-Bench Pro (Deng et al., arXiv:2509.16941 v2) evaluated agents in a unified SWE-Agent scaffold capped at 50 turns (read 2026-11-05); the time is the author's estimate |
| review and check stages | 25 turns, 15 min each | half the author cap: they read a diff and write a verdict, they do not build |
| fix stage | 40 turns, 30 min | addresses listed findings only |
| second review round (SWYD-121) | as the review, fix and check stages: 25, 40, 25 turns; 15, 30, 15 min | the same work a second time, on the same prompts. The fix stages' caps are kept: of 72 succeeded `fix` stages the median took 102 s, the 90th percentile 228 s and the 97th 363 s; one stage was killed at 1800 s, on a machine that was suspended at the time (measured 2026-12-31) |
| run, deliver | 600 turns, 3 h 45 min | turns from measured runs, below; time: the eight stage caps (3 h) plus one answer stage of author size (45 min); stage time only, waits excluded |
| run, investigate | 125 turns, 1 h 45 min | its two stages (75 turns, 1 h) plus one answer stage of author size |
| `max_diff_bytes` | 200,000 | the author's estimate of a reviewable diff inline in a prompt; larger diffs fail the review stage and need a smaller task |
| `max_parallel` | 2 (Claude 2) | one owner reviews the PRs; human review of agent code got slower (+3.5x latency) with fewer inline comments (-22%) as workload grew (Yu et al., arXiv:2606.22721, abstract). Raise only with P3 review-time data |
| usage ceilings | 5-hour 80 %, 7-day 85 % | keeps headroom for the owner's own interactive sessions on the same plan |
| usage max age | 15 min | readings older than one typical stage count as unknown |
| `max_unreviewed` | 3 | one full parallel batch (`max_parallel`) and one more run awaiting the owner; the scheduler stops there so unreviewed work does not pile up (the review-latency finding under `max_parallel`) |
| `max_auto_runs_per_day` | 6 | the author's estimate of what one owner can review in a day; bounds what a wrongly marked ready task can cost |
| `stall_seconds` | 300 | the time an agent may write nothing before the page flags its stage as possibly stuck; the author's estimate (a model thinking or a long tool call is quiet too), it only changes what is shown |

**The run caps of `deliver` (SWYD-121).** Measured 2026-12-31 on the stage records of one install: the 27 runs with a `defect_review` stage since 2026-12-27, all before the second review round. The stage turns of a run added up to 182 on average, to more than 300 in 3 runs, and to 408, 319 and 314 in those three; two runs ended `capped` on the run's turn cap (at 408 and 314). The turns a stage records go well past its turn cap (`author`: 77 on average, 213 at most, cap 50), so the sum of the stage caps does not bound a run's turns. The run's turn cap is the largest run seen (408) plus one more round at the most turns seen for `defect_review` (42), `fix` (123) and `final_check` (31): 604, rounded down to 600. It is not a bound: the runs of 408 and 314 turns were ended by the cap, so what they needed in full is higher and not known, and a run like the 408 one with a second round at those maxima would be capped again. The time cap stays the sum of the stage caps and one answer stage: the longest run, without the one on the suspended machine, had about 1100 s of stage time.

## 15. Not verified

P0 (R§7) settled the Claude print-mode flags, the guard under `-p` when loaded through `--settings`, absolute deny rules, `rate_limit_event` on every run, `--session-id`/`--resume`, the reduced environment, `--model`/`--effort` and the Plane adapter. Still open before P2: how a run that hits the plan limit ends and what `rate_limit_event` says then; why the guard plugin was missing from one session; whether `--settings` can disable a plugin the owner enabled elsewhere (needed for `plugins = { ... = false }`). Not blocking: whether background sessions refresh the status line's `rate_limits`. The gate reads every `-p` run's `rate_limit_event`; the status-line snapshot (D11) is an optional source between runs, and a missing or stale one falls under D11's unknown-reading rule.

P1.6 spikes (R§7.4) settled every section 9.5 item: inline `--mcp-config` with `--strict-mcp-config`, `--tools ""` keeping MCP tools, `--allowedTools` for MCP tools under `-p`, environment inheritance, `initialize` with protocol version `2025-11-25` after an unanswered `server/discover`, and the `stream-json` lines for answer text.

Before P4 (Codex), carried from R§6: `codex exec --json` events and rate limits; `codex exec review` scope; Codex commits in linked worktrees; the guard as a Codex hook.

## 16. Observability of Switchyard itself

The design is `docs/designs/observability.md` (O§n); this section holds what is built, one part per step.

**The log (O§4.1, built).** Switchyard's own log lines go through one function, `switchyard/logs.py`, to `sys.stderr` as it is at the time of the call. A line is `date time zone LEVEL source [run= wf= task=] message`: the local clock with the zone as `+hhmm`, a level of `INFO`, `WARN` or `ERROR`, and a source from the closed tuple `logs.SOURCES` (`collector scheduler tracker store runner workflow retention web`; `logs.logger(name)` raises `ValueError` for any other name). The context is the first 8 characters of the run and workflow ids and the tracker key, each only when the line concerns one. A message is one line (a CR or LF becomes `\n`, another control character `?`) and is cut at 2000 characters with `…(+N)`. The log function never raises and never calls the store.

**Scrubbing.** `credentials.scrub_values(text, values)` replaces each value and its forms by `***` (a value under `MIN_SECRET_CHARS` is left alone, the longest form first); `credentials.scrub` is built on it. `logs.set_secrets(provider)` sets where the values come from, `logs.forget_secrets()` drops the cache; the provider is called at most once every 5 seconds. With no provider nothing is replaced. The routes that write credentials or the settings call `forget_secrets` after a successful write. `serve` calls `set_secrets` before it makes the runner, with `web.secret_values`: the server token and, for each declared secret, its value in the environment and the stored one; while `credentials.json` cannot be read, the values last read from it are kept and one WARN line says so. `githost` replaces the known secrets in what `git` or `gh` printed before it cuts it, because a failed push's text is also stored with the run (a hook can print anything).

**Call sites so far.** `collector`, `scheduler`, `tracker` (with `task=` when the request carries a ref) and `store` (a page that cannot be told) write through it instead of printing to stderr. `runner` writes the run path's log-only failures through it (below), with `run=` where the line concerns a run. `workflow` writes the lines named below. `retention` writes the sweep's lines (below). `web` writes the web routes' log-only failures (below), the request lines and the server's own lines.

**Serve and the handler (O§4.1, O§4.5, O§4.6 and O§5.2 rows A77 and A87, built).** `Handler.log_message` and `log_request` write through source `web`: one line per response, WARN for a status of 400 or more (a wrong Host or token too, which writes no event), and `send_error`'s second line is left out. `Server.handle_error` writes the exception's type and file:line, never its message, and keeps them as a throttled `background_error` (`where: request`), whose own log line is the only ERROR line (with no store, the line is `request error: ...` from source `web`); a `ConnectionError`, the client having gone away, is the line only (A85). The `stopped` line is a log line. `serve` writes `state_dir/log-destination.json` (mode 0600: `pid`, `started_at` in epoch seconds, `kind`, `path`) from `logs.destination()`, after the port is bound; a write that fails is a `background_error` or, with no store, a WARN line, and the server runs on. `serve` also calls `logs.install_hooks`: an exception that ends a thread or the main thread is a `background_error` whose `where` is the thread's name (`main`), with the message scrubbed and cut at 300, and for the main thread one more line per exception of the chain gives its type and the file, line and function of the innermost frames (a `KeyboardInterrupt` writes only those). Python's default hook, which would print messages and tracebacks unscrubbed, is never run; `serve` also installs the hooks, with no store, before it starts the runner. With no store the line alone is written (source `web`). A test scans `switchyard/` and fails on a write to stderr outside the foreground commands, the adapters and `mcp.py`, and on a logger name that is not in `SOURCES`.

**The collector and the scheduler (O§4.6 and O§5.2 rows A1 to A5 and A12 to A18, built).** The collector reports a source by transition, not by round: `Collector.note(key, error)` keeps, per failing key (the source's name, or `tasks:<project id>` and `prs:<project id>`), the last message stored as an event, writes a `source_error` when the message is new or has changed, and only an INFO line when the key succeeds again. A message the throttle held back, or whose write failed, is tried again at every round while it lasts. `Collector.report`, set by `record_in` when there is a store, sends a `source_error` to `Store.source_failed` and anything else to `Store.failure` with `throttle=True`; with none, the log lines are all there is. `source_failed` is throttled too, and writes no second event for the text already recorded for that source with no recovery since, so a restart does not repeat a standing error: `record_in` takes the sources the store holds as failing as failing, their first good read is a recovery (`Store.source_recovered`), and the error of a source no longer configured is forgotten. A failed approvals retry after a read of the tasks, and an exception past a source's own `try` in `Collector.loop` (which goes on), are a `background_error` (`collector.after_tasks`, `collector.<source>`). In the scheduler an unreadable or malformed state file (a missing one is the first start), a duty that raises and a dispatch that raises (with the task) are a throttled `background_error` (`scheduler.read_state`, `scheduler.<duty>`, `scheduler.dispatch`); a gate crossing that pauses it writes `scheduler_paused` with the reason (before `crossings_seen` moves, so a write that raised is repeated at the next tick); the PR observer's failure is a `git_error` (it was a `tracker_error`), still once per start of failing (a write that failed is tried again at the next look); and its `dispatch_refused` events carry the task's key. Paused, restarting and nothing free are states of the Auto lamp and write nothing.

**Events (O§4.2 and O§4.3, built; the run path is the first caller of the new parts).** `store.EVENT_KINDS` (in `switchyard/runs/store.py`) is a dict of `EventKind(level, keep, show)`: the default level, whether a retention pass may never delete the kind, and the data keys that make its one-line message (`store.message_of`). It holds the 31 kinds the code wrote before and the five new ones: `git_error`, `background_error`, `source_error`, `scheduler_paused` and `retention`. `store.level_of(kind, data)` is the registry's level, except `run_ended` with outcome `failed` and a `run_audit` with `crossing` or a key ending in `_error`, which are `warn`. The `events` table gains the columns `level` and `task` and the indexes `events_run (run_id, id)` and `events_level (level, id)`; opening a store made before fills `level` on every row from `level_of` and, once, `task` from the `key` of the run's task snapshot where it has one. Columns, indexes and backfill are one transaction.

`Store.event(kind, data, run_id=None, *, task=None)` stores the level (always `level_of`, there is no argument for it) and the task (the one given, else the run's key, else NULL), scrubs `data` and the task of the known secrets (`logs.known_secrets()`), and for a warn or error event also writes one log line (source `store`, with `run=`, `task=` and `wf=` from `data["workflow"]`), after the commit when the event is written inside a transaction. `Store.failure(kind, data, run_id=None, *, task=None, throttle=False)` logs the failure every time (with the same task as the event's, also when the event cannot be stored), then writes the event and returns True, or returns False and logs `event not stored: ...` when it cannot; it never raises. With `throttle=True` a failure whose `throttle_key` (kind, `source`, `where` or `what`, run, task, `data["workflow"]`) was written less than 300 s ago is held back and counted, and the next one written carries the count as `data["suppressed"]`; the held keys are in memory (empty at every start), and the ones older than 300 s are dropped when there are more than 500. `Store.prune_events(before, protect)` is the only deletion of events: rows older than `before` whose kind is not in `protect`.

`switchyard/runs/records.py` reads them for every view: `query(store, run=, task=, kind=, since=, errors=, limit=)` is newest first (`run` is a full id or a prefix of at least 4 hexadecimal digits, `task` matches the column whatever the case, `limit` is at most 500), `unseen_errors(store, limit=5)` is `{"count", "events"}` of the error events no seen mark names, and `seen_ids(store)` reads the marks: `owner_action` events `{"action": "seen", "events": [ids]}`. A row whose stored data is not a JSON object is still listed, with empty `data` and a message that says it is not readable; such a mark names nothing. The page's route writes the marks (below).

**The page (O§4.8, built).** `GET /api/eventlog?run=&task=&kind=&since=&errors=1&limit=` (`switchyard/web/routes/events.py`) returns `{"events": rows of records.query, "kinds": [...]}`; `since` is epoch seconds, `kind` may repeat, a parameter left out takes `records.query`'s default and a value that is not one is a 400. `POST /api/eventlog/seen {"ids": [...]}` (at most 500; the page only, refused over MCP and from another Origin) writes one `owner_action` naming the ids that are error events, and nothing when there are none. `state.events` is `records.unseen_errors`: the count and the newest 5, empty without a runner. The header's **Events** button shows the count; the Events view (`static/js/events.js`) is the drawer with filters for errors only (on when opened), kind, run and time, the newest 200 matches, a link to a row's run, **Mark seen** on an error and **Mark all seen** for the unseen errors it lists. **Needs you** has a line for each of the 5 newest unseen errors, whatever the project filter, with Mark seen, a link that opens the view at that event, and how many more there are.

**The CLI (O§4.7, built).** `switchyard events [--config PATH] [--run ID] [--task KEY] [--kind KIND]... [--since WHEN] [--errors] [--limit N] [--json]` and `switchyard runs [--config PATH] [--task KEY] [--project ID] [--outcome NAME] [--since WHEN] [--limit N] [--json]` (`switchyard/cli/history.py`) load the config for `state_dir` and open its store without the server; opening applies the pending migrations, and the file is never created: a missing one prints `no store at <path>: nothing has been recorded yet` to stderr and exits 1. A config that does not parse exits 2 and an incomplete one exits 1. `WHEN` is a duration (`30m`, `2h`, `7d`) or a local date or date and time (`2026-12-18`, `2026-12-18T10:00`, `2026-12-18 10:00`); a bad one, a `--run` of fewer than 4 hexadecimal digits, or a `--kind` or `--outcome` there is none of (the message names the valid ones), is a usage error (exit 2). Both print newest first, `--limit` 50 for events and 20 for runs by default and at most 500 (a limit under 1 is a usage error); no match prints nothing and exits 0. A store that cannot be opened or read (corrupt, unreadable, locked for more than 10 s) prints `cannot read the store at <path>: <reason>` and exits 1, and an output closed before the end (`head`) ends with one line on stderr (none when stderr is the same closed pipe) and exit 1. The columns added at open are added in one transaction, so a command and a starting server can open an older store at once. An event line is `date time zone level kind [run=] [task=] message`; a run line is `id8  task  project  started  ended  outcome  logs  worktree` (two spaces between, `-` for a run that has not ended). Text lines are kept to one line each (a line break becomes `\n`, another unprintable character `?`, and one the encoding of stdout does not have its escape).

`records.runs_listing` is the runs table. The task is the key in the run's task snapshot, else its ref, and `--task` matches it whatever the case; `--since` compares with the start; the outcome is the stored one, or for a run without one `waiting` (its last stage is `needs_input` and no answer is on its way) or `running`, and `--outcome` matches that text. `logs` is the path of `state_dir/logs/<id>` and the size of its files when the directory exists, else `removed` for a run that has ended and `none` for one that has not; `worktree` is the path or `gone`. `--json` gives, for an event, the row of `records.query` and, for a run, the run row's columns plus `status`, `logs_path`, `logs_bytes` and `worktree_exists`.

**The run path (O§5.2 rows A19 to A51, built).** A failed `git` or `gh` call of a run is a `git_error` event whose `what` names the step: `worktree`, `finish: head`, `finish: dirty`, `push or pr create`, `design changed files`, `push or design pr`, `review comment`, `summary: touched paths`, `mark done`, `remove worktree`; a push, a design pull request and a review comment no longer write `tracker_error`. When the summary comment cannot check the diff for changes to the hooks directory or `.claude/`, it says the check failed. A `worktree_setup` command that fails is a `run_error` with the command and the problem, Mark done's tracker reads and writes are `tracker_error`, a usage reading that `auto` cannot use is a `background_error` (`runner.choose_model`, throttled), rejected review scores put `error` on `stage_ended`, and a run branch whose head cannot be read puts `head_error` on `run_audit`, which makes it a warn event (this includes a run that ended before its branch was made). A `dispatch_refused` event has the task's key in its `task` column when the tracker read succeeded, else the ref the caller gave; the scheduler's and a child run's refusals fill it too. The `run_error` writes of the runner's thread, start, stop and recovery go through `Store.failure`. The failures that stay log-only write one line from source `runner`: a process group that had already exited, the cleanup of an ended stage, an unwritten prompt, a stage log that cannot be written, an unreadable merge time and an answer for a run that is no longer in the config.

**Workflows, approvals and proposals (O§5.2 rows A52 to A71 and A89, built).** These write the first events through `Store.failure`. A failed `gh` or `git` call of a workflow is a `git_error` with `data.what` and `data.workflow`; the reads that a click or a drawer reload repeats (the design PR's comments, view and merge state, a child's pull requests, the design file) are throttled. A failed tracker read at Start, Approve or Withdraw, a proposal's child creation and the task view's children (throttled) is a `tracker_error` with the task column set (`approve: fetch` and `withdraw: fetch` tell the two clicks apart). A workflow's event with no run carries the task's key as its design run saw it, and `mark_ready given up` the key the approval recorded (each falls back to the ref). Making a design's children fails as `tracker_error`, `git_error` or, for anything else, `background_error`. A design run's outcome that finds its workflow neither `designing` nor `revising` is a `background_error` (`workflow.on_design_end`), unless the owner had stopped the workflow, which is one INFO line. The approval retry thread reports what it raises as a `background_error`, and a tracker mark that has failed `MAX_TRIES` times adds one `tracker_error` (`mark_ready given up`). A transition the store refuses because the workflow has moved on, a comment date that cannot be read and a plan that does not parse in the drawer are log lines only (source `workflow`).

**The web routes and the other callers (O§5.2 rows A9, A79, A80, A82 to A86, A88 and A92, built).** A route's caught failure goes through `Store.failure`; with no store (setup mode, or runs are not configured) it is a log line from source `web`. A failed write of the settings or of a credential is a `background_error` (`settings write`, `credentials write`), and a successful one calls `logs.forget_secrets()`; a failure to set `core.hooksPath`, `git config` exiting non-zero included, is a `git_error` (`set hooks`), and a refusal (the path is already set to something else) is not. A failed `claude stop` or `claude logs` is a `run_error` whose `what` is `stop session` or `session logs:<session id>` (throttled). A tracker read for the task drawer or the task view is a `tracker_error` (`task view`, the project in its data, throttled per project and task: the task column holds the task's key when the collector's last read has it, else the ref), and one for the closed tasks is `closed tasks:<project>` (throttled). A selftest started from the page that raises is a `background_error` (`selftest`) besides its line in the selftest's output. Log lines only: a transcript that cannot be read (WARN, `web`), an unreadable credentials file that a save replaced (WARN, `web`), and a session's activity that cannot be read (WARN, `collector`, once per exception type in 10 minutes).

**Retention (O§4.4, built).** `[retention]` is a free setting (no confirmation; applies at the save, at the next sweep, 6.1; the Settings page shows its three settings at their defaults when nothing sets them): `run_files_days` (30, 0 = never), `events_days` (180, 0 = never) and `log_max_mb` (50, 0 = no check). `switchyard/runs/retention.py` `sweep(config, store, active_ids, now)` removes `state_dir/logs/<id>` of each run that ended more than `run_files_days` ago and is not in the runner's `active` (a link, or a path that does not resolve inside `state_dir/logs`, is left alone with a WARN line; the run's rows stay), then deletes, through `Store.prune_events`, the events older than `events_days` of every kind with `keep = false`. A step that raises, or a directory that cannot be removed, does not stop the rest; a run that lost only some of its files counts as removed. The first error is raised after the record is written (a `retention` event that cannot be written is such an error), and any further one is an ERROR line. A sweep that removed anything writes one `retention` event (the `SweepResult`: `run_files`, the first 20 `run_ids` of 8 characters, `events`) and one INFO line from source `retention`. The scheduler runs it when its thread starts and then at most once an hour (a last sweep that a clock set back puts in the future does not hold it); what it raises is a `background_error` (`scheduler.retention`). The server's own log is never touched.

**Doctor's `logs` check (O§4.5, built).** One row, also shown by the page's checks: where the server logs, read from `state_dir/log-destination.json` (`{pid, started_at, kind, path}`, written by `serve`; without it the row says the destination is not known), the oldest run whose files are kept, and the number of unseen error events. It warns, and `doctor` still exits 0, when the log is a file over `log_max_mb` (1 MB = 1,000,000 bytes), when there are unseen error events (its fix line names `switchyard events --errors`), or when the store cannot be read. It makes no store where there is none; an existing one is opened as the server opens it.