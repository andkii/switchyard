# Observability of Switchyard itself: structured log, events view, no lost errors, retention

Status: design for SWYD-33 (second draft, after the owner's review of the first). Part of the system design `docs/designs/switchyard.md` (cited as S§n; section 16 there summarises this document once it is built) and of the task lifecycle in `docs/designs/workflow.md` (cited as W§n). Not built.

## 1. Problem

The owner must be able to tell that Switchyard is working as expected, find out why when it is not, and be sure that no error or event is lost on the way, with no Docker or other wrapper. Updating or restarting the program is a separate task and not part of this one.

What exists now, read in the code of this branch (not assumed):

- **The log is plain lines.** `collector.log` (`switchyard/collector.py:26`) prints `HH:MM:SS message` to stderr; `scheduler.log` (`scheduler.py:28`), `tracker.call` (`tracker.py:20`, `:44`), `Store.changed` (`store.py:227`) and `Server.handle_error` (`web.py:993`) print their own copies of that shape; the HTTP handler's `log_message` is the standard library's (`web.py` calls it on 28 lines), whose format has a date but no zone, level, or source. No line carries a run id, workflow id or task key unless the author put one in the text. Under the systemd user service the output goes to journald; a server started by hand with `>> file` has no rotation and nothing reads its size. A search of `switchyard/` for `sys.stderr` finds, besides foreground commands (`__main__`, `init`, `service`), the adapters (`adapters/plane.py:48`, `adapters/local.py`; their stderr is read by `tracker.run`) and `mcp.py` (its own process), exactly these server-side writers: `collector.py:27`, `scheduler.py:29`, `store.py:227`, `tracker.py:21` and `:44`, `web.py:994` and `:1019`.
- **The store has the events** (`store.EVENT_KINDS`, `store.py:133`, a tuple of 25 kinds) in a table `events(id, at, run_id, kind, data)` with no index (`store.py:49`); `at` is an integer of epoch seconds (`Store.now`, `store.py:216`). The only reads are `Store.events(run_id, kind, limit)` and the callers' Python filters. The only ways to read events and runs without the page are `sqlite3` and `journalctl`.
- **Run files** `logs/<run id>/<seq>.jsonl` and `.stderr` under `state_dir` (mode 0700, `runner.py:591` to `:597`) are never pruned. Events are never pruned.
- **The page** shows per-source errors in its header (`state.errors`, drawn at `static/app.js:778`, held in `Collector.errors`) and a run's stages and events in the run drawer. Nothing shows a history of failures.
- **Failures are lost in four ways** (section 5 lists each site): printed and nothing else (collector, scheduler, store, web handlers); returned to the requester in one response and nothing else (the workflow, approval, proposal and web routes, including the failed git call that reads a design document); dropped without a trace (`except ...: pass` and `except ...: x = default`, some of which hide a safety signal, for example `runner.py:897`); and sent to a logger that is not connected (`Approvals.log` defaults to a no-op and `runner.py:102` never passes one, so the retry thread's failure at `approvals.py:117` goes nowhere).

Out of scope, as the task says: updating or restarting the program, shipping logs to an outside service, metrics or alerting, deployment and production monitoring, and any new network call.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| O1 | One log function (`switchyard/logs.py`) is the only way the server writes a line to stderr. A line is `<date> <time><zone> <LEVEL> <source> [<context>] <message>` (section 4.1). Sources are a closed list; a logger is made once per module with `logs.logger("<source>")`. | AC1. A closed list and one writer make the format checkable by one test and by a source scan. |
| O2 | The log stays on stderr. Switchyard does not open or rotate a log file of its own. When stderr is a regular file opened for append (a hand-started server with `>>`) on Linux, the retention pass trims that file in place; when it is the journal, journald keeps it; anywhere else nothing is trimmed and `doctor` says so (section 4.5). | AC6 asks for the server's own log file "when it is a file". A wrapper-free design that works under systemd and by hand. Rotating by rename would break the shell's open descriptor; an own file adds a setting nobody asked for. Owner question Q3. |
| O3 | Every failure is a log line **and**, unless section 5 documents why not, an event. The event is the summary the page and the CLI read; the log has every occurrence. One call writes both: `Store.failure(kind, data, ...)`, which never raises. | AC2, AC3. "No lost errors": the store can be down, so the log is the fallback; the page cannot read the log, so the event is the primary. |
| O4 | Events get a `level` (`info`, `warn`, `error`) and a `task` column and two indexes. Level and retention class come from one registry (`EVENT_KINDS` becomes a dict of `EventKind`). New kinds are added only where none fits (section 4.2). The workflow id is not a column: it is `data["workflow"]` where an event concerns a workflow (as `workflow.py` already writes it), and the log mirror reads it from there. | AC2, AC4, AC5, AC6. The registry is the declarative shape the laws ask for before a third instance of "which kinds are errors" is written as an `if`. |
| O5 | "Unseen" is an `owner_action` event `{"action": "seen", "events": [ids]}`, the same way `reviewed` is kept (`Store.reviewed_runs`, `store.py:521`). Events stay append-only except for the retention pass. | AC5, AC7. No new table; the audit of the owner's click is the mark itself. |
| O6 | One read function, `records.query`, serves the CLI, the page's API and the page's Needs-you list. Each prints the same one-line message from the same per-kind field list. | AC9: three views can only agree if they are one query. |
| O7 | Retention is the `[retention]` table, a free setting (no confirmation), with defaults 30 days of run files, 180 days of diagnostic events and 20 MB of a log file (section 4.4). A sweep removes files and diagnostic events by rule, writes one `retention` event, and never touches an active run or a kept event kind; unseen errors are kept past the age limit up to a fixed cap, and an error deleted by the cap is counted and made visible (`unseen_dropped`, an error-level `retention` event). | AC6. Which events may go is the registry's `keep` flag, because the scheduler and the pilot totals read some kinds back (section 4.4). |
| O8 | A thread that ends on an exception is reported by `threading.excepthook` and `sys.excepthook` (a `background_error` event and an ERROR line), and every long-lived loop catches per round and carries on. | AC3. A hook is the one place that catches what no site thought of. |
| O9 | A secret is kept out by scrubbing, not by hoping: `logs` and `Store.event` replace the values of every declared tracker secret and the server token with `***` before writing, through a new `credentials.scrub_values` (section 4.1). Agents never receive those values (S§7.2 allow-list), so run files cannot hold them. | AC8. Scrubbing recognises only what Switchyard was told is secret (section 8). |

### 2.1 Each addition and the criterion that asks for it

The first draft held parts the owner could not tie to a criterion. Each part that is not a bare reading of an AC is listed here with the AC it serves, or is cut.

| Part | Serves | Why it stays |
|---|---|---|
| Throttle (`Store.failure(key=..., every=...)`, a count of held-back events in `data["suppressed"]`) | AC3 | A loop that fails every 10 s would otherwise write 8,640 events a day and push every other event out of the 50 the views show. The log line is still written each time. |
| `agent_error` kind | AC2 | A failed `claude` call outside a run (stop, logs, Ask) fits neither `tracker_error` nor `git_error`. |
| `scheduler_paused` kind | AC2 | The scheduler pausing itself after a gate crossing (`scheduler.py:172`) is an action it takes and refuses to undo; it has no event today. |
| `level` argument of `Store.event` and `Store.failure` | cut | No row of section 5 needs a level other than the registry's (`level_of`); an argument with no caller is speculation. `task` stays on both: the callers A17, A21, A55, A66, A70, A89 and the refusals A16, A22, A62 have a task and no run. |
| `source_recovered` kind | cut | A recovery is an INFO line; the header shows the live state and the owner marks the error seen. |
| `workflow_id` column, two of four indexes | cut | The task asks for filters on run, task, kind, since and errors; the filters need `events_run` and `events_level`; `kind` and `at` filters scan a table the retention pass keeps small. |
| "Load more" button | cut | The drawer shows the newest 200; older ones are `switchyard events --limit`. |
| `log-destination.json` | AC7 | `doctor` is a second process and cannot read the server's descriptor 2; the file is how it learns where the server logs. |
| Needs-you cap of 5 (Q5), CLI default sizes (Q7) | AC5, AC4 | A view with no bound is not checkable; the number is the owner's choice and is asked. |
| Unseen-error cap (section 4.4) | AC6 | Without it, an owner who never marks anything seen has an events table that grows for ever. |

## 3. What this reuses

- `Store.event`, `Store.events`, `Store.transaction`, `Store.reviewed_runs` as the model for the seen marks, and the `ALTER TABLE ADD COLUMN` migration loops (`store.py:195` to `:202`).
- `credentials.write_private` (scheduler state file, `scheduler.py:70`) for the one new state file; `credentials.forms` and `credentials.MIN_SECRET_CHARS` (`credentials.py:198`, `:213`) for scrubbing. `credentials.scrub(text, command, env)` (`credentials.py:205`) takes a tracker command and the environment it was given, which a log line does not have; its second half becomes `scrub_values` (section 4.1) and `scrub` calls it, so there is one replacement routine.
- The scheduler's tick and its per-duty `except` (`scheduler.py:104` to `:124`) as the host of the retention sweep; its transition-based error events (`observer_failing`, `scheduler.py:208`) as the model for the collector's.
- `Collector.errors`, `Collector.extras` and `Store.on_change` (the page's state and its push), and the page's drawer (`openDrawer`, `static/app.js:808`) and `#errors` header.
- `doctor.results` rows (`doctor.py:175`), which the page's checks also show, so the new doctor lines appear in both.
- `settings.FREE_TOP` (`settings.py:16`) and `config.SECTIONS` (`config.py:16`) for the free setting; `model.Limits` as the shape of the dataclass.
- `Runner.tracker_step` (`runner.py:114`), the one place that already turns a tracker failure into an event, as the model for the other callers.

## 4. Data

### 4.1 The log line

```
2026-12-18 10:15:03+0100 ERROR scheduler [run=ab12cd34 task=SWYD-33] dispatch failed: RuntimeError: ...
```

Grammar (the test's regular expression is this):

```
^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} (INFO|WARN|ERROR) [a-z][a-z0-9_]{0,11} (\[(run|wf|task)=\S+( (run|wf|task)=\S+)*\] )?\S.*$
```

- Date, time and zone come from the local clock (`datetime.now().astimezone()`), zone as `+hhmm`.
- `LEVEL`: `INFO`, `WARN`, `ERROR`. There is no debug level.
- `source`: one of `server collector scheduler runner workflow tracker githost store web term approvals retention records` (a tuple in `logs.py`); `logs.logger(name)` raises `ValueError` for another name at import, so a wrong name fails at start and in every test.
- Context: `run=` the first 8 characters of the run id, `wf=` the first 8 of the workflow id, `task=` the tracker key (for example `SWYD-33`), each only when the line concerns one.
- One record is one line: a CR or LF in the message becomes the two characters `\n`, other control characters become `?`, and the message is cut at 2000 characters with `…(+N)` appended.
- The line is built, scrubbed (O9) and written with one `write` and `flush` under a lock, to `sys.stderr` as it is at the time of the call.
- The three startup lines `serve` prints to stdout (the port, the page URL with its token, the ssh hint; `web.py:1097` to `:1104`) are instructions to the owner, not log lines; they stay as they are. The `stopped` line (`web.py:1115`) becomes a log line.

```python
# switchyard/logs.py
SOURCES = ("server", "collector", "scheduler", "runner", "workflow", "tracker", "githost",
           "store", "web", "term", "approvals", "retention", "records")

class Logger:                      # logs.logger("collector")
    source: str
    def info(self, message, *, run=None, wf=None, task=None): ...
    def warn(self, message, *, run=None, wf=None, task=None): ...
    def error(self, message, *, run=None, wf=None, task=None): ...

def set_secrets(provider): ...     # provider() -> iterable of str; stored in the module
def forget_secrets(): ...          # drops the cached values: the next line calls the provider again
def destination(): ...             # section 4.5
def install_hooks(store): ...      # section 4.6
```

**Scrubbing mechanism.** `credentials.py` gains one function and `scrub` is rewritten on top of it, with unchanged behaviour (`tests/test_switchyard_credentials.py` pins that):

```python
def scrub_values(text, values):
    """`text` with each of `values` (and its forms, `forms`) replaced by `***`; a value shorter than MIN_SECRET_CHARS is left alone;
    the longest form first. `scrub` builds `values` from the command's declared secrets and the env it was given, then calls this."""
```

`logs.set_secrets(provider)` is called once by `serve`. The provider returns the server token and, for each declared name with `secret` true in `credentials.declared(config)`, both `os.environ.get(name)` and the stored value from `credentials.read(state_dir)` (the stored value overrides the environment when an adapter runs, `credentials.py:194`, so either may be in use). The logger calls the provider at most once every 5 seconds (a monotonic timestamp in the module) and uses the cached values between; every route that writes credentials or the overlay (`web.py` rows A79) calls `logs.forget_secrets()` after the write, so a value saved on the page is scrubbed from the next line on. `Store.event` scrubs `data` with the same cached values. With no provider set (a test, the CLI commands) nothing is replaced: the test of section 6 proves the provider is what does the work.

`web.Handler.log_message` is overridden to call `logs.logger("web").info(...)`, with the level WARN for a response status of 400 or more (its `log_request` receives the status code), so the standard library's format no longer appears.

### 4.2 Events: registry, columns, queries

```python
# switchyard/store.py
@dataclass(frozen=True)
class EventKind:
    level: str          # default level: info, warn or error
    keep: bool          # True: no retention pass deletes it (something reads it back, or it audits an owner decision)
    show: tuple = ()    # data keys joined into the one-line message, in order

EVENT_KINDS: dict[str, EventKind] = {...}      # the table below
```

`kind in EVENT_KINDS` and the error text that lists the kinds keep working, since a dict iterates its keys. No test iterates `EVENT_KINDS` today (a search of the repository finds it only in `store.py:133`, `:430`, `:431`).

`level_of(kind, data)` is the registry level, except three rules: `retention` is `error` when `data["unseen_dropped"]` is above 0 (the sweep deleted error events the owner had not seen, so that fact is itself an unseen error, shown in Needs you and kept by the sweep until marked seen), otherwise `info`; and `run_ended` with `outcome == "failed"` is `warn`; `run_audit` is `warn` when `crossing` is true or any key of `data` ends in `_error` (the audit then judged on incomplete information, `runner.py:921` to `:949`). `errors only` everywhere means level `error`.

| Kind | Level | Keep | Shown in the message | Notes |
|---|---|---|---|---|
| `dispatch_refused` | warn | no | gate, message | |
| `run_started` | info | yes | project, task_ref, trigger | the scheduler's 24 h cap counts it (`scheduler.py:243`) |
| `stage_started` | info | no | name, agent | |
| `stage_ended` | info | no | name, status, error | gains `error` for a status other than `succeeded` (A29 to A32) |
| `usage` | info | no | agent, window, used_pct | the largest class; only the newest 200 are read (`runner.py:136`) |
| `tracker_call` | info | no | what | |
| `tracker_error` | error | no | what, error | |
| `owner_action` | info | yes | action | the seen marks and `reviewed_runs` read it |
| `settings_changed` | info | yes | what, name, paths | |
| `pr_created` | info | yes | url | the backlog gate reads it (`scheduler.py:181`) |
| `run_summary` | info | yes | | the run drawer reads it |
| `action_proposed`, `action_confirmed`, `action_cancelled`, `action_expired` | info | yes | | pending actions audit |
| `guard_missing` | error | yes | guard_plugin | a safety signal |
| `run_audit` | info (rule above) | yes | reasons | the pilot totals read it |
| `run_ended` | info (rule above) | yes | outcome | |
| `run_error` | error | no | error | |
| `proposals_created` | info | no | | |
| `proposals_invalid` | warn | no | | |
| `proposal_approved`, `proposal_dismissed` | info | yes | | audit of an owner decision |
| `task_rearmed` | info | yes | run | the loop guard reads it for as long as the run row exists (`scheduler.py:153`) |
| `pr_closed` | info | yes | state | the observer and Mark done read it |
| **new** `git_error` | error | no | what, error | a failed `git` or `gh` call (`GitHostError`) |
| **new** `agent_error` | error | no | what, error | a failed `claude` or `codex` call outside a run |
| **new** `background_error` | error | no | where, error_type, error | an exception caught at a thread or duty boundary, or by an excepthook |
| **new** `source_error` | error | no | source, error | a collector source (or one project of a source) started failing, or its message changed |
| **new** `scheduler_paused` | warn | yes | reason | the scheduler paused itself after a gate crossing (A14) |
| **new** `retention` | info (rule above) | no | run_files, events, unseen_dropped, log_trimmed | one per sweep that removed anything; its data is the `SweepResult` of 4.4 field for field |

That is 25 existing kinds and 6 new ones. `tracker_error` and `git_error` replace the misuse of `tracker_error` for failed pushes and pull-request calls (`runner.py:763`, `:832`, `:844`; `workflow.py:116`; `scheduler.py:209`). Rows already stored keep their kind.

Schema changes, applied by the same open-time loop as `STAGE_COLUMNS_ADDED`:

```sql
ALTER TABLE events ADD COLUMN level TEXT;         -- backfilled once, in Python, from level_of(kind, data) for rows where it is NULL
ALTER TABLE events ADD COLUMN task TEXT;          -- the tracker key, when known
CREATE INDEX IF NOT EXISTS events_run   ON events(run_id, id);
CREATE INDEX IF NOT EXISTS events_level ON events(level, id);
```

The `task` backfill for old rows with a `run_id` reads the `key` member of `runs.task_snapshot` (`json.dumps` of the task, `store.py:239`; `Task.key` is `model.py:113`). That the snapshot carries a `key` member is not verified in this session (section 9); where it does not, `task` stays NULL and nothing else changes. Rows without a run id keep NULL.

Writers:

```python
Store.event(kind, data, run_id=None, *, task=None)
    # level is always level_of(kind, data): no row of section 5 needs another, so there is no level argument.
    # task: the value given, else the run's key (one lookup by primary key, from the run's snapshot), else NULL. An event with no run
    # (dispatch_refused, a workflow's or the scheduler's) therefore passes task= itself; the refusal sites pass the task_ref they were
    # given (A22, A16, A62), the only identifier they have when the tracker read is what was refused. Where a tracker's ref is not its
    # key, `--task` finds such a refusal by the ref (section 9). data is
    # scrubbed (O9); for level warn or error it also writes the mirrored log line (source "store", context run, task, and wf from
    # data["workflow"]), so a writer needs one call, not two

Store.failure(kind, data, run_id=None, *, key=None, every=300, task=None) -> bool
    # never raises. `task` is passed to Store.event for a failure with a task but no run (A17, A21, A55, A66, A70, A89); there is no
    # level argument and no free-form context.
    # 1. logs the failure at ERROR (WARN when level_of is warn) first;
    # 2. with `key`, holds the event back when one with the same key was written less than `every` seconds ago, and counts it;
    # 3. otherwise tries Store.event (with data["suppressed"] = the count held back since the last write, when it is above 0) and,
    #    when the store cannot take it, logs "event not stored: <type>: <message>".
    # Returns True when an event was written. The log line of step 1 is written every time, throttled or not.
Store.prune_events(before, protect) -> int   # the only deletion (section 4.4); returns the number of rows deleted
```

**Where the throttle lives.** In memory on the `Store` object: `self._held = {}` mapping `key -> [last_written_at, suppressed_count]`, guarded by a `threading.Lock` of its own (not the database lock, so a held-back event never waits for the database), time from `Store.clock`. It is lost on a restart, so the first failure after a start is always written. Keys are short strings built by the caller (for example `"scheduler.dispatch"`, `"tasks:switchyard"`, `"workflow:<id>:design file read"`); the dict is bounded by dropping entries older than `every` when it passes 500 keys.

The docstring of `Store.event` ("nothing updates or deletes a row") becomes "only `prune_events` deletes".

Reading, shared by all three views (`switchyard/records.py`):

```python
query(store, *, run=None, task=None, kind=(), since=None, errors=False, limit=50) -> list[dict]   # newest first, by id
# each row: {id, at (epoch seconds, int), time (ISO 8601 with zone, local), level, kind, run_id, task, message, data, seen}
unseen_errors(store, limit=5) -> {"count": int, "events": [row, ...]}                              # newest first
seen_ids(store) -> set[int]
runs_listing(store, state_dir, *, task=None, project=None, outcome=None, since=None, limit=20) -> list[dict]   # section 4.7
```

`run` matches a full run id or a prefix of at least 4 hexadecimal digits (the `LIKE` pattern is built from the escaped prefix). `task` matches the `task` column exactly, case-insensitively. `since` is epoch seconds and is compared with `events.at`, which is epoch seconds (`store.py:216`). `message` is `" ".join(f"{k}={data[k]}" ...)` over `EventKind.show` for keys present, cut at 300 characters; kinds with an empty `show` give the kind name. `limit` is at most 500.

### 4.3 Seen marks

`POST /api/eventlog/seen {"ids": [int, ...]}` (the page only, like `reviewed`: refused for an MCP-origin request) writes one `owner_action` with `{"action": "seen", "events": [ids]}` (at most 500 ids; ids that are not error events are ignored and not recorded). `seen_ids` reads the `owner_action` rows with that action. `unseen_errors` is "error events whose id is in no mark". The mark outlives the events it names, since it is newer (the sweep keeps `owner_action`).

### 4.4 Retention

```toml
[retention]               # free setting: changing it asks for no confirmation; takes effect when the server restarts
run_files_days = 30       # logs/<run id>/ of a run that ended longer ago than this is removed; 0 = never
events_days    = 180      # events of a kind with keep = false, older than this, are deleted; 0 = never
log_max_mb     = 20       # a log that is a regular file is trimmed to its newest half when it passes this; 0 = never
```

```python
@dataclass(frozen=True)
class Retention:                      # model.py, next to Limits; Config.retention = Retention()
    run_files_days: int = 30
    events_days: int = 180
    log_max_mb: int = 20

# switchyard/retention.py
UNSEEN_KEEP = 1000                    # a constant, not a setting

@dataclass(frozen=True)
class SweepResult:
    run_files: int                    # run directories removed (a count)
    bytes: int                        # their total size
    run_ids: tuple                    # the first 20 of them, 8 characters each
    events: int                       # event rows deleted, all kinds
    events_by_kind: dict              # kind -> rows deleted (only kinds with at least 1), so no loss hides inside the total
    unseen_dropped: int               # error events deleted that no seen mark names (step 2, the cap); a part of `events`
    log_trimmed: bool
    errors: tuple                     # one short text per step that raised; the step is also a background_error

def sweep(config, store, active_ids, now, *, log=None) -> SweepResult      # `log` is logs.destination() (injected for tests)
```

Parsing (`config.parse_retention`): a table with only these keys, each an integer (not a bool) from 0 to 3650 (`log_max_mb` from 0 to 10240); otherwise `ConfigError` naming the key. `"retention"` joins `config.SECTIONS` and `settings.FREE_TOP`.

**The sweep** runs from a scheduler duty at start and then at most once an hour. In this order:

1. *Run files.* For each run with `ended_at` set and `ended_at < now - run_files_days * 86400` whose id is not in `active_ids` (the runner's `active`): the directory `state_dir/logs/<id>` is removed with `shutil.rmtree` if it exists, is not a symlink and its real path is inside `state_dir/logs`; the run is re-read from the store immediately before the removal and skipped if it is no longer ended. A run waiting for an answer has no `ended_at` and is never touched. The run, stage, score and event rows stay; only the files go.
2. *Events.* Delete rows with `at < now - events_days * 86400` and `kind` in the registry with `keep = false`, except error events that are not seen (a failure the owner never looked at is not removed by age). To bound the table when nothing is ever marked seen, unseen error events beyond the newest `UNSEEN_KEEP` (1000) are deleted whatever their age. That is the one place an error can go without the owner's mark, so it is never silent: the count is `unseen_dropped`, the kinds are in `events_by_kind`, the `retention` event is then at level `error` (4.2) and appears in Needs you until marked seen, and the sweep logs a WARN line with the same numbers. `keep = true` kinds are never deleted; they grow with the number of runs and decisions, not with time, and are small (the reasons are in the table's notes). `events_days = 0` turns off the age rule but not the cap.
3. *The log file* (section 4.5): if the destination is a regular file opened in append mode, its path is known, and its size is above `log_max_mb`, keep its newest half cut at a line start.
4. One `retention` event whose data is the `SweepResult` as a dict (`run_files` a count, `run_ids` the list of up to 20, `events_by_kind` a mapping, `errors` present only when not empty) is written when anything was removed, also when a step failed half way (the failure is a `background_error`, and the event states what was done). A sweep that removed nothing writes no event and logs nothing above INFO.

The database file does not shrink after a delete (SQLite reuses the freed pages); the sweep does not run `VACUUM`, which locks the store.

### 4.5 The log destination

At start `serve` writes `state_dir/log-destination.json` (mode 0600, `credentials.write_private`): `{"pid", "started_at", "kind", "path", "append"}` from `logs.destination()`, which returns `{"kind": "file"|"journal"|"terminal"|"pipe"|"null", "path": str|None, "append": bool|None}`:

- `file`: `os.fstat(2)` says a regular file. On Linux `path` is `os.readlink("/proc/self/fd/2")` and `append` is `fcntl.fcntl(2, F_GETFL) & O_APPEND` (`fcntl` is POSIX). **Where `/proc/self/fd/2` does not exist** (macOS, BSD) `path` is `None` and `append` is read from `fcntl` when possible: with no path the sweep cannot trim the file, `doctor` prints "log is a file whose path this system does not tell: not trimmed", and nothing else changes. Windows has no `fcntl`; Switchyard's service and ssh hint assume a POSIX system (S§9), so it is not designed for.
- `journal`: `fstat(2)` says a socket and the environment variable `JOURNAL_STREAM` equals `st_dev:st_ino` of descriptor 2 (systemd.exec(5); not yet read in this session, see section 9).
- `terminal` (a tty), `pipe` (a FIFO), `null` (`/dev/null`).

Trimming a file the shell opened without append would leave a sparse hole at the process's old offset, so a file without `O_APPEND` is never trimmed, and `doctor` says to start the server with `>>`. Trimming holds the log lock, so Switchyard's own lines wait; another process writing to the same file at that moment can lose a line. That is the cost of not owning the file (O2). The trim is Linux-only in practice and is listed in section 9 as unverified.

### 4.6 Hooks and the background rule

`logs.install_hooks(store)` is called by `serve` once the runner exists:

- `threading.excepthook(args)`: ERROR line and `store.failure("background_error", {"where": thread name, "error_type": ..., "error": scrubbed message cut at 300}, key=thread name + type)`.
- `sys.excepthook`: the same for the main thread, then the default hook.
- Inside `Server.handle_error` (`web.py:989`), which already writes only the exception type and file:line because a traceback can carry request text and a settings request carries a secret (S§9.2), the line and the event carry the type and the location only: `background_error` with `where: "request"`.

Every loop that is meant to run for ever catches `Exception` per round, reports it with `failure(...)` and goes on: `Collector.loop` (A5), `Scheduler.loop` (already per duty, A13), `Approvals.retry_async` (A68).

The collector reports a source by transition, not by round (it refreshes every 10 s):

```python
Collector.failing = {}         # key -> the last error message reported for it; key is a source name, or "<source>:<project id>" for tasks and prs
Collector.report = None        # set by serve to lambda kind, data: store.failure(kind, data, key=data["source"]); None when there is no store
Collector.note(key, error)     # error: str | None
# error is a message that differs from failing.get(key): failing[key] = error and report("source_error", {"source": key, "error": error})
#   (the failure() throttle then allows at most one per 300 s per key);
# error is None and key in failing: del failing[key] and an INFO line "source recovered"; no event.
```

### 4.7 The CLI

```
switchyard events [--config PATH] [--run ID] [--task KEY] [--kind KIND]... [--since WHEN] [--errors] [--limit N] [--json]
switchyard runs   [--config PATH] [--task KEY] [--project ID] [--outcome NAME] [--since WHEN] [--limit N] [--json]
```

Both load the config for `state_dir`, open `state_dir/switchyard.sqlite3` with `Store` (the open applies the pending migrations, as the server's does; the file is never created: a missing file prints `no store at <path>: nothing has been recorded yet` to stderr and exits 1) and do not contact the server. A config that does not parse exits 2 and one that is incomplete exits 1, as `doctor` does (`__main__.py:51` to `:58`).

- `WHEN` is a duration (`30m`, `2h`, `7d`) or a local date or date and time (`2026-12-18`, `2026-12-18T10:00`, `2026-12-18 10:00`); anything else is an argparse error (exit 2). It is converted to epoch seconds for `records.query(since=...)`.
- `events` prints newest first, default `--limit 50`, one line each:
  `2026-12-18 10:15:03+0100 error tracker_error run=ab12cd34 task=SWYD-33 what=comment summary error=...` (`level` lower case; `run=` and `task=` only when set; the message is `records.query`'s). `--json` prints one JSON object per line with the row of section 4.2, `data` included. `--kind` may repeat. No match prints nothing and exits 0.
- `runs` (`records.runs_listing`) prints newest first, default `--limit 20`: `id8  task  project  started  ended  outcome  logs  worktree`, where `logs` depends only on whether the directory `state_dir/logs/<id>` exists and whether the run has ended: the path and its size when the directory exists (a running or waiting run that is writing its directory shows it too); `removed` when the run has ended and the directory does not exist (the retention pass took it, or the run never wrote one: the store does not record which, and the `retention` event names the first 20 run ids of a sweep); `none` when the run has not ended and has no directory yet. `worktree` is the path or `gone`. `outcome` is the stored one, or `running` / `waiting` (a stage in `needs_input`) for a run without one; `--outcome` matches that text. `--json` gives the run row's columns plus `status`, `logs_path`, `logs_bytes`, `worktree_exists`.

### 4.8 The page

- **Header**: an **Events** button next to Settings, with the number of unseen error events in the failure colour when above 0. `#errors` (the live per-source errors) stays.
- **Events view**: a drawer opened by the button (the owner's choice between drawer and panel is Q4; the plan builds the drawer, which reuses `openDrawer` and takes no column from the no-scroll layout of S§8). Contents: filter row (errors only, on by default; kind; run; since: 1 h, 24 h, 7 d, all), then the newest 200 matching events with time, a lamp by level, kind, the message, and for an event with a run a link that opens that run's drawer. Each error row has **Mark seen**, and the head has **Mark all seen**. Older events are read with `switchyard events`.
- **Needs you** (S§8, panel 1): one line per unseen error event, at most 5 newest, each with **Mark seen** and a link that opens the Events view at that event; "N more" opens the view with errors only. It leaves when marked seen.
- **API** (token, Host and Origin checks as every route): `GET /api/eventlog?run=&task=&kind=&since=&errors=1&limit=` returns `{"events": [row, ...]}`; `POST /api/eventlog/seen` as in 4.3; `state.events = {"count": n, "events": [<= 5 rows]}` in `GET /api/state` and the event stream (a `Collector.extras` entry). `/api/events` is the existing SSE stream, hence the different path.

## 5. The audit

Every place under `switchyard/` that catches an exception or refuses an action, as read in this session. Columns: **Now**: what happens today. **After**: what the plan makes it do. Codes for *Now*: `E` writes an event, `L` prints or logs only, `D` drops the error, `V` shown to the requester or on the page only (an HTTP error body, a page value), `X` the callee raises and the caller's row decides. "Log-only" in *After* is a documented decision with its reason, and a test pins it (section 6). A failure that is **caught** and involves an external call (tracker, `git`, `gh`, `claude`, `codex`) always becomes an event, wherever it is caught and even when the caller also answers the requester; a request that fails validation of what the owner sent is not an event (it is the answer to the click).

### 5.1 Completeness: every file, with its handler count

The claim "every handler is accounted for" is made checkable by this table. *Handlers* is the number of lines that start with `except` (after indentation) in the file on this branch, counted with `Grep` of `^\s*except\b`; 31 files, 257 handlers. These counts are of the tree **before** this change (the row numbers of 5.2 are lines of that tree as well). *Accounted by* names the rows, or the class below. A test (section 6, `HandlerCountTest`) counts the same lines in every `switchyard/**/*.py` file and fails when a file's count differs from this table or a file is missing from it, so a new handler cannot be added without someone returning to this section.

The test is added by S10, the last piece, and S10 first **recounts** this table on the merged tree: pieces S1 to S9 add handlers (the `except` of `Store.failure`, of the hooks, of the sweep and of the new loops) and add the modules `logs.py`, `records.py` and `retention.py`, which are not in the table. S10 rewrites each *Handlers* number to the count of the merged tree, adds a row for each of those three modules (and for any other new file under `switchyard/`), and for each handler a piece added writes in *Accounted by* the row it belongs to or `new: <what it reports>`. Row ids A1 to A97 do not move: the cross-check of 5.2 uses ids, not line numbers. The test is never added with the old counts.

Classes: **F** a foreground command: its own printed report and exit code are the record, there is no server or store involved. **P** a parser or validator that raises to its caller with a message (`ConfigError`, `PlanError`, `ScoreError`, `GitHostError`, `CredentialsError`): the callers' rows decide. **O** out of process: not the server.

| File | Handlers | Accounted by |
|---|---|---|
| `__main__.py` | 4 | F (A96) |
| `adapters/local.py`, `adapters/plane.py` | 3, 5 | O: stderr is read by `tracker.run` (A72, A73) |
| `approvals.py` | 3 | A67 to A69 |
| `ask.py` | 5 | A85, A86 |
| `collector.py` | 4 | A1 to A5 |
| `config.py` | 6 | P (A95) |
| `credentials.py` | 8 | A92 |
| `doctor.py` | 9 | F, and the page's checks show the same text (A96) |
| `drivers/claude.py`, `drivers/codex.py` | 15, 5 | A6 to A11 |
| `endpoint.py` | 3 | A90 |
| `githost.py` | 8 | A93 (all eight raise `GitHostError`; none swallows) |
| `init.py` | 5 | F (A96) |
| `mcp.py` | 8 | O: its own process on stdio; it calls the HTTP API, whose refusals are A77 to A87 |
| `plan.py`, `verdict.py` | 1, 1 | P (A94) |
| `preflight.py` | 3 | A88 (`:171`), A97 (`:118`, `:133`) |
| `proposals.py` | 2 | A70, A71 |
| `runner.py` | 46 | A19 to A51 |
| `scheduler.py` | 4 | A12 to A18 |
| `selftest.py` | 12 | F (A96); the thread that runs it is A88 |
| `service.py` | 2 | F (A96) |
| `settings.py` | 2 | P (A95) |
| `setup.py` | 6 | A91 |
| `store.py` | 6 | A75, A76 |
| `taskview.py` | 1 | A89 |
| `term.py` | 12 | A85 |
| `tracker.py` | 4 | A72, A73 |
| `web.py` | 38 | A77 to A87 |
| `workflow.py` | 26 | A52 to A65 |

Refusals (`Refused` in `runner.py`, `ActiveRun` and `StoreError` in `store.py`, `WorkflowError`, `ApprovalError`, `ProposalError`, the web's 4xx answers) are rows A22, A56, A66, A70, A76 to A78; every `Refused` reaches the one handler of A22.

### 5.2 The table

| ID | Site | Now | After |
|---|---|---|---|
| **Collector** | | | |
| A1 | `collector.py:81` `read_tasks`, per project | L, V (the project's panel value `{"error"}`) | `source_error` (`tasks:<project>`) on change of message (`Collector.note`, 4.6) |
| A2 | `collector.py:87` `after_tasks` (approvals retry start) | L | `background_error` (`collector.after_tasks`), throttled |
| A3 | `collector.py:96` `read_prs`, per project | L, V | `source_error` (`prs:<project>`) |
| A4 | `collector.py:104` `run_source`, every other source | L, V (header `state.errors`) | `source_error` (`<source>`); the header and the event say the same text |
| A5 | `collector.py:108` to `:125`: the work after the `try` in `run_source`, and `loop` (no catch; a `json.dumps` of a value that is not serialisable ends the thread and freezes the panel) | D | `loop` catches per round: `background_error` (`collector.<source>`), thread goes on; the hook of O8 covers the rest |
| **Drivers** | | | |
| A6 | `drivers/claude.py:40`, `:49`, `:55`, `:77`, `:91`, `:107`, `:117`, `:454`; `drivers/codex.py:46`, `:55`, `:77`, `:79`, `:89` raise `ClaudeError` / `CodexError` | X (collector A4; web A82, A84; runner A30 through `stage_prompt`) | unchanged: the callers' rows |
| A7 | `claude.py:104` snapshot file missing returns `[]` | D | log-only: a status-line snapshot is optional (S§6.1), a missing file is the normal case |
| A8 | `claude.py:214`, `:252`, `:415`; `codex.py:73` a line that is not JSON is skipped | D | log-only (none written): the whole stream is in the run's `.jsonl`; a stage that produced no `result` line fails by its own rule (`runner.py:694`) |
| A9 | `claude.py:315` `session_activity` returns `None` on any exception | D | WARN line, throttled (once per exception type per 10 minutes); no event, because it runs per session every 10 s and the panel already shows no activity |
| A10 | `claude.py:395` a malformed rate-limit window is skipped | D | log-only: it becomes an unknown reading, which the usage gate handles by D11 |
| A11 | `codex.py:91` `contextlib.suppress(ProcessLookupError)` killing the probe | D | log-only: the process had already exited |
| **Scheduler** | | | |
| A12 | `scheduler.py:64` `read_state`: a missing, unreadable or malformed state file returns paused | V (the Auto lamp's title shows the reason) | missing file: unchanged (the first start). Unreadable or malformed: `background_error` (`scheduler.read_state`), throttled |
| A13 | `scheduler.py:117` a duty raises | L, V (`last_error`, a tooltip that exists only when a project has `auto_dispatch`) | `background_error` (`scheduler.<duty>`), throttled; `last_error` stays |
| A14 | `scheduler.py:172` a gate crossing pauses the scheduler | L, V (the pause reason) | `scheduler_paused` event with the reason (an action Switchyard takes by itself) |
| A15 | `scheduler.py:198` observer: `GitHostError` | E (`tracker_error`, on transition, `:209`), V | `git_error` (`what: "pr observer"`), same transition rule |
| A16 | `scheduler.py:214` `refused` | E (`dispatch_refused`, when the gate changes) | unchanged |
| A17 | `scheduler.py:268` a dispatch raises | L, V (`last_error`) | `background_error` (`scheduler.dispatch`) with the task key; throttled |
| A18 | `scheduler.py:234`, `:250` early returns: paused, restarting, nothing free | V (`view()`) | log-only: these are states the Auto lamp shows, not failures |
| **Runner** | | | |
| A19 | `runner.py:83` `kill_group` `OSError` | D | log-only: the process had already exited |
| A20 | `runner.py:114` `tracker_step` | E (`tracker_error`) | unchanged (the model for the rest) |
| A21 | `runner.py:166` `choose_model`: `except Exception: over = []` loses the usage rule | D | `background_error` (`runner.choose_model`) with the run's task, throttled |
| A22 | `runner.py:198` to `:219` the gates (tracker read `:238`, hooks path `:252`, fetch `:280`, revision `:308` and `:315`, usage, concurrency, claim) raise `Refused` | E (`dispatch_refused` with gate and message; `quiet` leaves it to A16) | unchanged, except that `Runner.refuse` (`:198`) passes `task=task_ref` to the event (`Runner.event`, `:108`, gains the same keyword and hands it on; there is no run, so the column would otherwise be NULL; A16 and A62 do the same). The refusal text of a failed call keeps the tool's own message |
| A23 | `runner.py:225` run thread did not start | E (`run_error`) | unchanged, through `failure` so a store error cannot hide it |
| A24 | `runner.py:337` `execute`: a bug ends the pipeline | E (`run_error`) | unchanged, through `failure` |
| A25 | `runner.py:343` `finish` raised | E (`run_error`) | unchanged, through `failure` (the write is inside an `except` and may itself raise today) |
| A26 | `runner.py:357` to `:361` the tracker refused the start comment or the in-progress state: the run ends `failed` | E (`tracker_error` from A20), run_ended | unchanged |
| A27 | `runner.py:370` `GitHostError` adding the worktree or resetting it | V (run summary and ticket comment only) | `git_error` (`worktree`) |
| A28 | `runner.py:386`, `:407` a `worktree_setup` command fails to start, times out or exits non-zero | V (run summary) | `run_error` with the command and the problem |
| A29 | `runner.py:552` review scores not accepted: the stage fails | V (the stage's output) | `stage_ended` carries `error` (first 300 characters) |
| A30 | `runner.py:589` stage not started (prompt, tools, settings file) | E (`stage_ended`, with `error`) | unchanged |
| A31 | `runner.py:600` cannot start the agent process | E (`stage_ended`, with `error`) | unchanged |
| A32 | `runner.py:634` any exception while a stage runs | E (`stage_ended`, with `error`) | unchanged |
| A33 | `runner.py:646`, `:650` closing handles, deleting the settings file | D | log-only: cleanup of a stage that has ended; the stage row and the run are already recorded |
| A34 | `runner.py:658` `write_prompt` `OSError` | D | log-only: the process died before reading its prompt; the stage ends by its exit status (A32 path) |
| A35 | `runner.py:669` the run's log file closed under the reader | D | log-only: only after the stage ended; the lines stay in memory for the stage result |
| A36 | `runner.py:678` guard plugin missing | E (`guard_missing`) | unchanged |
| A37 | `runner.py:734`, `:738` `GitHostError` reading the head or the dirty state: treated as "no commits" and "clean" | D (the run then reports "made no commits") | `git_error` (`finish: head` / `finish: dirty`) |
| A38 | `runner.py:760` push or pull request failed | E, under the wrong kind (`tracker_error`) | `git_error` (`push or pr create`) |
| A39 | `runner.py:769` proposals record failed | E (`run_error`) | unchanged |
| A40 | `runner.py:781`, `:786` workflow end hooks failed | E (`run_error`) | unchanged |
| A41 | `runner.py:801` `changed_status` failed | V (run note) | `git_error` (`design changed files`) |
| A42 | `runner.py:831` design push or draft pull request failed | E, under the wrong kind | `git_error` (`push or design pr`) |
| A43 | `runner.py:843` a review comment could not be posted | E, under the wrong kind | `git_error` (`review comment`) |
| A44 | `runner.py:897` the diff could not be checked for changes to `.claude/` or the hooks directory, so the ticket comment omits its warning | D | `git_error` (`summary: touched paths`) and the comment says the check failed |
| A45 | `runner.py:919` to `:949` `audit`: each failed read is a key of the `run_audit` event (`fetch_error`, `head_error`, `pr_error`, `task_error`); `:925` a failed `rev` leaves no key | E (in `data`) | `head_error` added at `:925`; the event's level is `warn` when any `*_error` is present (4.2) |
| A46 | `runner.py:1058` an unparsable merge time in `pilot` falls back to the observed time | D | log-only: a documented fallback (W§5D.5) |
| A47 | `runner.py:1119`, `:1125`, `:1132` `mark_done`: tracker read, PR read, set state | V (HTTP 502) | `tracker_error` / `git_error` (`mark done`) as well |
| A48 | `runner.py:1167` stopping a waiting run raised | E (`run_error`) | unchanged, through `failure` |
| A49 | `runner.py:1186` `answer`: the run's project or pipeline is no longer in the config | V | log-only: validation of the request against the config |
| A50 | `runner.py:1212` `remove_worktree` | V | `git_error` (`remove worktree`) |
| A51 | `runner.py:1229` `recover` | E (`run_error`) | unchanged, through `failure` |
| **Workflow** | | | |
| A52 | `workflow.py:115` posting a workflow record to the design PR | E, under the wrong kind | `git_error` (`workflow record on the pr`); the ticket half is A20 |
| A53 | `workflow.py:141` `after`: an unparsable date counts as after | D | log-only: fails towards showing the comment |
| A54 | `workflow.py:158` `owner_comment_text`: `GitHostError` yields no comments, so a revision prompt lacks the owner's comments | D | `git_error` (`owner comments`), `data["workflow"]` set |
| A55 | `workflow.py:172` Start: the tracker read failed | V (`WorkflowError` 502) | `tracker_error` (`start: fetch`) |
| A56 | `workflow.py:183`, `:245`, `:273`, `:364`, `:488` to `:539` the store refused a transition or the claim (`StoreError`, `ActiveRun`): the workflow is in another state | V (`WorkflowError`) | log-only, INFO: the owner's click met a state that had moved on, which is the owner's own action and is answered in the response; the transition rows are the record |
| A57 | `workflow.py:201` `launch`: the store refused the transition after a refused dispatch | D | log-only, INFO: the workflow changed state during the refused launch; the refusal itself is an event (A22) and is raised to the caller on the next line, so nothing is lost and nothing is wrong |
| A58 | `workflow.py:223` `on_design_end`: the owner stopped the workflow first | D | log-only, WARN (with run id, workflow id and outcome): the recorded outcome of a design run could not be applied; the code cannot tell the owner's stop (expected) from another outcome having landed (not expected), so the level that can be filtered for is used; the run's own `run_ended` event holds the outcome |
| A59 | `workflow.py:238`, `:261`, `:376`, `:388`, `:569` `gh` reads of the design PR's comments, view, merge state and a child's PRs | V (`WorkflowError` 502, or `problems` in the drawer at `:569`) | `git_error` (`request changes: comments`, `approve: pr view`, `design merged`, `child merged`, `document: pr view`), throttled per workflow and `what`, `data["workflow"]` set |
| A60 | `workflow.py:290` (`plan_at`), `:584` (`document`): the design file could not be read (fetch, `git show`) | V | `git_error` (`design file read`), throttled per workflow, `data["workflow"]` set |
| A61 | `workflow.py:358` `create_children`: anything raised while making the children | E (`tracker_error`) | `tracker_error` for a `TrackerError`, `git_error` for a `GitHostError`, `background_error` otherwise; `data["workflow"]` and the message kept |
| A62 | `workflow.py:416` `run_child` refused: design or dependency not merged | E (`dispatch_refused`, gate `workflow`) | unchanged |
| A63 | `workflow.py:441` `on_child_end`: transition refused, the change is still recorded | E (through `record`, A52 and A20) | unchanged |
| A64 | `workflow.py:462` `check_ready` transition refused | D | log-only, INFO: the workflow had moved on before "ready" and the later state stands; nothing was lost |
| A65 | `workflow.py:594` the plan does not parse (`PlanError`, `plan.py`) | V (`plan_error` in the drawer) | log-only: the owner is editing a document; the error is the content, shown beside it |
| **Approvals and proposals** | | | |
| A66 | `approvals.py:52` `open_task`: the tracker read failed | V (`ApprovalError` 502) | `tracker_error` (`approve: fetch`) |
| A67 | `approvals.py:90` `copy`: the tracker's mark could not be set | E (`tracker_error`) | unchanged |
| A68 | `approvals.py:116` the retry thread raised: `self.log` is the default no-op (`runner.py:102` passes none) | D | the thread reports through `failure("background_error", ...)`; the dead `log` parameter is removed |
| A69 | `approvals.py:98`, `pending_mirrors` after `MAX_TRIES`: a row whose copy keeps failing is never tried again and nothing says so | D | one `tracker_error` (`mark_ready given up`) when the row reaches `MAX_TRIES` |
| A70 | `proposals.py:96` creating the child task failed | V (`ProposalError` 502) | `tracker_error` (`proposal: create child`) |
| A71 | `proposals.py:101` the approval of the created task failed | V | none new: A66 and A67 already wrote it |
| **Tracker, git host, store** | | | |
| A72 | `tracker.py:20`, `:44` a timing line per call and the last 5 stderr lines of a successful adapter | L | `logs` INFO line with `task=` when the request carries a ref, source `tracker` |
| A73 | `tracker.py:31` to `:50`, `:78` credentials, spawn, exit, JSON and task shape errors raise `TrackerError` | X (every caller in this table) | unchanged; the message is scrubbed there already (`tracker.py:34`) |
| A74 | `githost.py` as a whole | X | see A93 |
| A75 | `store.py:224` `changed`: telling the page failed, printed once | L | one ERROR line (a store event here would call `changed` again); the collector's thread then reports on its next round if the page's state cannot be built |
| A76 | `store.py:244`, `:316`, `:372`, `:389` an `IntegrityError` becomes `ActiveRun` or `StoreError` | X | unchanged: A22 and A56 |
| **Web** | | | |
| A77 | `web.py` `do_GET` / `do_POST`: wrong Host or Origin (403), missing or wrong token (401), unknown route (404) | L (standard `log_request`) | WARN line for 401 and 403, log-only: a probe from another local program must not be able to fill the store |
| A78 | `web.py:458`, `:479`, `:520`, `:538`, `:572`, `:590`, `:661`, `:682` `ConfigError`: what the owner typed does not parse | V (400/409/500 with the parser's message) | log-only: validation, the message is the answer |
| A79 | `web.py:488`, `:663`, `:691`, `:708`, `:718` `CredentialsError` / `OSError` writing the overlay or credentials | V (500) | `background_error` (`settings write` / `credentials write`); a successful credentials or overlay write calls `logs.forget_secrets()` (4.1) |
| A80 | `web.py:592` `OSError` / `SubprocessError` setting `core.hooksPath` | V (500) | `git_error` (`set hooks`) |
| A81 | `web.py:641`, `:740` the tracker did not answer a Check or the project listing in Setup | V (`ok: false`) | log-only: the answer to the owner's test click is the error |
| A82 | `web.py:881` `claude stop` failed | V (502), L | `agent_error` (`stop session`) |
| A83 | `web.py:914`, `:933`, `:944` tracker reads for the task drawer, the closed fold and the task view | V (502), L | `tracker_error` (`task view`, `closed tasks`), throttled per task or project |
| A84 | `web.py:955` `claude logs` failed | V (502), L | `agent_error` (`session logs`), throttled per session |
| A85 | `web.py:317`, `:334`, `:977`; `ask.py:88` to `:139`; `term.py:134` to `:240` the client went away, a child had already exited, a PTY ended: `BrokenPipe`, `ConnectionReset`, `ProcessLookupError`, `OSError` on closing | L or D | log-only: the other end left or the process was already gone; the terminal's own protocol failures (`term.py:301` to `:307`) are already one line each and keep it |
| A86 | `ask.py:88` the Ask could not start `claude`; `web.py:315` the stream's `done` with an error; `web.py:414` a transcript read failed | V (streamed error, 502), L | `agent_error` for the first two (`ask`); `web.py:414` is a local file read: log-only WARN |
| A87 | `web.py:989` `Server.handle_error`: an uncaught exception in a request thread; the client sees a dropped connection | L (type and place) | `background_error` (`request`), type and place only (O8), throttled by place |
| A88 | `preflight.py:171` the selftest thread raised | V (a line in the selftest stream) | `background_error` (`selftest`) as well |
| **Modules the first draft left out** | | | |
| A89 | `taskview.py:76` `list_children` raised `TrackerError`: the drawer gets `children_error` and the answer is not cached | V | `tracker_error` (`task view: children`), throttled per task |
| A90 | `endpoint.py:21` `read` returns `None` for an unreadable file; `:38` and `:41` clean the temporary file of `write` and re-raise or ignore a missing one | D; X | log-only: `None` means "no server file", and every caller (`url`, `mcp`) prints its own message; the cleanup is not a failure |
| A91 | `setup.py:36` no draft file (normal); `:38` unreadable draft raises `ConfigError`; `:61` an adapter's `DESCRIPTION` cannot be read, so it shows none; `:144` `tool_version` returns `None` when a tool is not found; `:245` and `:254` the draft file cannot be deleted | V; X (A78); D; D; D | log-only: the page shows the missing description or version, and a draft that cannot be deleted is deleted by the next Finish |
| A92 | `credentials.py:48` an unencodable value is refused; `:58` no file (normal); `:60` and `:64` an unreadable file raises `CredentialsError`; `:86` and `:99` removing a stale or failed temporary file; `:143` `modify` replaces an unreadable file with the new value; `:173` `listing` shows the error | V; X (A79); D; D; V | log-only, with one change at `:143`: a WARN line `credentials file unreadable, replaced` (source `web`), because the owner's other stored values are lost there and the page showed the error only before the save; no event, because the credentials file's contents and the owner's click are not for the event log |
| A93 | `githost.py:46`, `:52`, `:63`, `:153`, `:169`, `:190`, `:201`, `:222` convert `OSError`, timeouts and bad output to `GitHostError`; `:49`, `:66`, `:135`, `:143`, `:156`, `:167`, `:172`, `:185`, `:204`, `:226` raise it for a non-zero exit or a refused branch | X | unchanged: none swallows; each caller's row is the place the failure becomes an event (A15, A27, A37, A38, A41 to A44, A47, A50, A52, A54, A59, A60, A80) |
| A94 | `plan.py:30` and `verdict.py:139` a block that is not JSON; the raises of `PlanError` and `ScoreError` | X | unchanged: A65 and A29 |
| A95 | `config.py:407`, `:636`, `:638`, `:648` to `:656` and `settings.py:30`, `:32` unparsable template, TOML or overlay raise `ConfigError` | X | unchanged: A78 shows the message to the owner; at start `__main__.py:56` prints it and exits 2 |
| A96 | Foreground commands: `__main__.py:42`, `:47`, `:56`, `:71`; `init.py:26`, `:92`, `:101`, `:147`, `:154`; `service.py:14`, `:66`; `doctor.py:51`, `:75`, `:97`, `:120`, `:130`, `:168`, `:208`, `:214`; `selftest.py` (12 handlers, `:146` to `:421`) | each prints its own report and an exit code | log-only (not logged at all): the command's output is the record and no store is open; `doctor` and `selftest` turn each failure into a named check row or a `FAIL` line, which the page shows too |
| A97 | `preflight.py:118` (git could not run) and `:133` (plugin list unreadable) return a message or `[]` to the selftest and Setup answers | V, D | log-only for `:133` (the plugin list is advisory and the answer shows an empty list); `:118` is shown as the selftest's own line |

Rows that stay log-only: A7, A8, A9, A10, A11, A18, A19, A33 to A35, A46, A49, A53, A56 to A58, A64, A65, A71, A75, A77, A78, A81, A85, A90 to A92 (A92 with its one WARN line), A94 to A97. Each has its reason in the table and a test that fails if an event starts being written there by accident or the line stops being written where one is promised (section 6). A96 and A97 are foreground code that writes no line, so their test is only that no event is written.

## 6. Tests

Tests live next to the module's tests, named `tests/test_switchyard_<module>.py`; new files are `test_switchyard_logs.py`, `test_switchyard_events.py`, `test_switchyard_records.py` (the CLI), `test_switchyard_retention.py` and four failure files, `test_switchyard_failures_runner.py`, `test_switchyard_failures_workflow.py`, `test_switchyard_failures_threads.py` and `test_switchyard_failures_web.py`, one per area so that pieces of the plan built in parallel do not edit the same file; `test_switchyard_failures.py` imports their `AUDIT_CASES` and holds the cross-checks. All use a real SQLite file in a temporary directory (no database mock), fake `claude`, `gh` and tracker executables like the existing tests, and the fixtures dir for recorded inputs.

- **Log format (AC1).** `test_switchyard_logs.py`: the regular expression of 4.1 matches every line captured from (a) `logs.logger(s).info/warn/error` for each source, with and without context, with a message that has newlines, control characters and 5000 characters; (b) one real call site per module that logs: `Collector.run_source` with a failing source, `Scheduler.tick` with a failing duty, `tracker.call` against a fake adapter, `Store.changed` with a failing `on_change`, `Handler.log_message` and `Server.handle_error` through a test server, `Runner.dispatch` refused (the mirrored WARN line carries `task=`), `Approvals` retry failure, `retention.sweep`, and `records` on an unreadable store. A scan test parses every module under `switchyard/` with `ast` and fails on a `print(..., file=sys.stderr)` or `sys.stderr.write` outside an allow-list of the foreground commands and adapters, and on `logs.logger("<name>")` with a name not in `SOURCES`.
- **Failures (AC2, AC3).** Each failure file holds `AUDIT_CASES = {"A1": case, ...}`: a case provokes the site and asserts the event (kind, `level == "error"`, task or run id where it applies) or, for a log-only row, asserts the log line (and that no event of an error kind was written). The cases named by the task: a failing tracker call (A20 with a tracker command that exits 1), a failing git call in a design document read (A60, with `git show` of a missing path), a failing push (A38, with a `pre-push` hook that exits 1 in a scratch remote), a failing child creation (A61, with an adapter whose `create_child` fails) and a refused dispatch (A22, with an unapproved task). The background rows (A2 to A5, A13, A17, A68, A87, A88) provoke the thread or duty and wait on the event with a bounded timeout, then assert `Collector.state()["events"]["count"]` counts it (shown on the page). `test_switchyard_failures.py` reads this file's section 5.2, takes the ids in its first column and asserts they equal the union of the keys of the four `AUDIT_CASES`, so the table and the tests cannot drift apart; and `HandlerCountTest` of 5.1 counts the lines matching `^\s*except\b` in each file and compares with the table.
- **Registry and store (AC2, AC4, AC5).** `test_switchyard_events.py`: every kind has a level, a `keep` flag and a `show` tuple; `level_of` for the two rules; the migration of a store made before this change (a fixture database with events lacking the columns) gains them and the two indexes, backfills `level` and `task`, and keeps the rows; `failure` never raises when the store is closed and writes the fallback line; the throttle writes one event per key per window with `suppressed`, keeps its dict bounded, and starts empty after a new `Store`; `seen` marks and `unseen_errors`; `Store.event` of an unknown kind still raises `StoreError`; `Store.event` of a warn or error event writes the mirrored log line with `run=`, `task=` and `wf=` from `data["workflow"]`.
- **CLI (AC4).** `test_switchyard_records.py`: `main(["events", ...])` against a store with a known mix of events: each filter alone and together (`--run` full and prefix, `--task`, `--kind` repeated, `--since` in each form and a bad one exiting 2, `--errors`, `--limit`), the exact text of a line, `--json` parsed back to the same ids and messages as the text mode, a missing store exiting 1 without creating the file, the server not running (no listener on the port). `main(["runs", ...])` with five runs: an ended one with its directory, an ended one without, a waiting one with its directory, a running one with its directory and a running one that has none yet: the `logs` column (path and size, `removed`, path and size, path and size, `none`), the `worktree` column, `--outcome`, and the JSON keys.
- **Page and API (AC5).** `test_switchyard_web.py` extended: `GET /api/eventlog` with each filter returns the rows `records.query` returns; `POST /api/eventlog/seen` is refused from the MCP origin, writes the owner action, and the count in `state.events` drops; an error event appears in `state.events` and is gone after the mark; the served `index.html` and `app.js` contain the Events button, the drawer and the route string (a presence check, like `test_static_from_fixed_map`, `test_switchyard_web.py:74`). What the page looks like is checked by the owner (section 7).
- **Retention (AC6).** `test_switchyard_retention.py` with a fake clock: a run ended 31 days ago with files loses its directory and keeps its run, stage, score and event rows; a run ended 29 days ago keeps its files; a run with no `ended_at` and a run in `Runner.active` never lose theirs even when started 100 days ago; a symlink named like a run directory is not followed; `run_files_days = 0` removes nothing; diagnostic events older than the limit go, `keep` kinds and unseen errors stay, a seen error goes; with 1,005 old unseen errors the newest 1,000 stay; the `retention` event is written with the counts, `events_by_kind` and run ids, and with 1,005 old unseen errors its `unseen_dropped` is 5 and its level is `error` (and it is listed by `unseen_errors`); a regular file opened in append mode over `log_max_mb` is trimmed to a line start and a file opened without append, a destination with no path, and a journal are left alone; `[retention]` parsing (bounds, a bool, an unknown key), and its presence in the Settings overlay as a free (unguarded) setting.
- **Secrets (AC8).** In `test_switchyard_logs.py`: a fake tracker declares `secrets = ["FAKE_TRACKER_TOKEN"]`; the test sets `FAKE_TRACKER_TOKEN` in the environment to a random 24-character value, and also stores a second fake one through `credentials.write`; it runs a failing tracker call, a refused dispatch, a failing push, a stage with a fake `claude` that prints its whole environment, a settings save and a retention sweep; then reads every line captured from stderr, every event row (all columns), every file under `state_dir` except `credentials.json` and the SQLite file's bytes, and asserts neither value appears. A second assertion proves the scrubber is what stops it: the same test with `set_secrets` unset fails on the tracker error line, so the test cannot pass vacuously. A third: a value stored through the credentials route is scrubbed in the very next line (`forget_secrets`). `tests/test_switchyard_credentials.py` keeps passing with `scrub` rewritten on `scrub_values`.
- **Doctor (AC7).** `test_switchyard_install.py` extended: the lines for the log destination (each `kind`, with a real regular file, a FIFO and a tty stand-in; a file with no known path), the oldest kept run, the unseen error count, and the warnings.

Test runs during development are the named files only, not the whole suite; CI runs `python3 -m unittest discover -s tests` on the pull request.

## 7. Acceptance criteria and how each is checked

Task criteria AC1 to AC10, each with the command or observation that decides it. `python3 -m unittest <module>` runs one file. A run that builds a piece cannot start an interpreter (CLAUDE.md), so it cannot run these commands: the criteria in the plan are the ones its pull request's CI decides, and what needs a browser is the owner's (below).

| AC | Check |
|---|---|
| AC1 | `python3 -m unittest tests.test_switchyard_logs` passes; `grep -rn "file=sys.stderr" switchyard/` lists only the foreground commands and adapters of the allow-list. |
| AC2 | Section 5 has a row for every site above and 5.1 (recounted by S10 on the merged tree) accounts for every handler; `python3 -m unittest tests.test_switchyard_failures tests.test_switchyard_failures_runner tests.test_switchyard_failures_workflow tests.test_switchyard_failures_threads tests.test_switchyard_failures_web` passes, including the cross-checks and the five named cases. |
| AC3 | The background cases of `test_switchyard_failures_threads` pass; owner check 2 below shows a scratch collector with a failing tracker in the header and in Needs you. |
| AC4 | `python3 -m unittest tests.test_switchyard_records` passes; by hand, with the server stopped, `python3 -m switchyard events --errors --since 7d` and `python3 -m switchyard runs --json` print and exit 0. |
| AC5 | `python3 -m unittest tests.test_switchyard_web` passes (the API, the mark, the count); owner checks 1 to 4 show the Events button, a row's run link and the error in Needs you until Mark seen. |
| AC6 | `python3 -m unittest tests.test_switchyard_retention` passes; Settings shows `retention` with no confirmation on save. Defaults: 30 days, 180 days, 20 MB (Q1 to Q3 are the owner's to change). |
| AC7 | `python3 -m switchyard doctor` prints the log destination and size, the oldest run whose files are kept, and the unseen error count (a scratch state with 2 unseen errors prints `2`); `tests.test_switchyard_install` passes. |
| AC8 | The secrets test of section 6 passes. |
| AC9 | Automated half: `python3 -m unittest tests.test_switchyard_events.AgreementTest`, which builds the mix below on a `Collector` and a `Store` and asserts that the `state.errors` sources, `records.query` rows, `GET /api/eventlog?errors=1` and the CLI's `--json` hold the same ids and messages. Browser half: owner checks below. |
| AC10 | `grep -n "^## 16" docs/designs/switchyard.md` finds the section on logging, events, the views and retention; `grep -n -i "observab" README.md` finds the lifecycle mention; `grep -n "SWYD-33" CHANGELOG.md` finds an entry under "Unreleased". |

**Owner checks (a run cannot do them: it has no interpreter, no browser).** The pull request of S7 and of S10 lists these steps under "Owner checks" and says they are not done. The owner starts a scratch server (a scratch config and state directory, a tracker command that exits 1, a `gh` that exits 1, one refused dispatch, one failed run) and, with the cached Chromium and `playwright-core` as in the owner's browser-verification note:

1. The header lists the failing sources and the Events button shows the unseen count.
2. The Needs-you panel shows one line per unseen `source_error`, and Mark seen removes it.
3. The Events drawer with errors only lists a `source_error` per failing source with the same text as the header, and a row with a run opens that run's drawer.
4. `python3 -m switchyard events --errors --json` lists the same ids as the drawer.
5. The drawer at 1440x900, 800 and 500 px with 50 and with 500 rows, and no page scroll with the drawer closed. The screenshot of the page with the Events view open goes in the pull request.

## 8. What this does not do

- It does not update or restart the program, and `[retention]` takes effect at the next restart like every setting.
- It does not ship logs anywhere, add metrics or alerts, or make any network call.
- It does not open or rotate a log file of its own, and it does not trim a journal (journald's own limits apply), a file opened without append, or a log file on a system where the path of descriptor 2 cannot be read (anything without `/proc/self/fd`).
- It does not recognise a secret it was not told about: scrubbing covers the declared tracker secrets and the server token. A value in an agent's output that is a secret of the owner's (not declared) is not detected; agents are not given the declared ones (S§7.2). The unredacted review text posted on a pull request (`docs/unverified.md`, "Known gaps") is unchanged.
- It does not remove worktrees, orphan `logs/<id>` directories whose run row is gone, the SQLite file's free pages, or any row but diagnostic events and unseen errors beyond the cap (the one deletion of an unseen error: counted and reported as an error event, 4.4).
- It does not add an MCP tool for events or a search over run output.
- It does not change what a stage or a review decides; the outcomes of runs stay as they are. The only behaviour changes outside observability are the corrected event kind for git failures (A38, A42, A43, A52, A15), the `error` key in `stage_ended`, and the log format.
- `term.py`'s PTY and socket handling keeps its own lines (A85); it is not restructured.

## 9. Not verified yet

Added to `docs/unverified.md` by the plan's last piece, each with what settles it.

| Not checked | What settles it |
|---|---|
| `JOURNAL_STREAM` equals `st_dev:st_ino` of descriptor 2 under the user service (systemd.exec(5); not read in this session) | Read the manual page on the host, then `systemctl --user` start the service and run `doctor` |
| `os.readlink("/proc/self/fd/2")` gives the redirected file's path on WSL | A hand-started server with `>> file`; `doctor` prints that path |
| Truncating an append-mode file in place under a live writer loses no line of ours | The retention test with a writer thread; then a long soak on the real file |
| `runs.task_snapshot` holds a `key` member for every stored run (the `task` backfill) | Open a copy of the real store and count rows where `json_extract(task_snapshot, '$.key')` is null |
| Whether a tracker's `Task.ref` ever differs from its `Task.key` (`model.py:113`): a `dispatch_refused` event's `task` column holds the ref, so `--task <key>` would miss it where they differ | Run `switchyard events --kind dispatch_refused` against a real store with the Plane adapter and compare `task` with the key |
| Size of a run's `logs/<id>` directory and of the events table over a month | `switchyard runs --json` and the sizes after a week of real runs; then the defaults of Q1 to Q3 |
| The Events view at 1440x900, 800 and 500 px, with 50 and with 500 rows | Playwright screenshots, as the page's other views are checked (owner check 5) |

## 10. Questions for the owner

Each has the author's recommendation, which the plan uses until the owner says otherwise.

1. **How long to keep run files (`run_files_days`).** The scheduler already stops counting a run as awaiting review after 30 days (`scheduler.py:21`). *Recommendation: 30.* Shorter (14) saves disk and loses the agent stream of a run you review late; longer (90) keeps more than any view shows. The size of the files is not measured yet (section 9).
2. **How long to keep diagnostic events (`events_days`).** Kept for ever whatever it says: run, audit, owner and workflow events, and the newest 1,000 unseen errors. *Recommendation: 180.* The rows are small; the number is mostly the horizon for "when did this start failing".
3. **Size of a log file (`log_max_mb`).** Only a hand-started server with output redirected to a file on Linux has this; under systemd journald decides. *Recommendation: 20 MB, trimmed to the newest half.* The alternative is a `[logging] file` setting that Switchyard rotates itself (`server.log`, `server.log.1`); it is more code and a new setting, and not needed if the service is the usual way to run it.
4. **Events view as a drawer or a panel.** *Recommendation: a drawer.* The page does not scroll at 1440x900 (S§8) and the three columns are full; Settings, Set up and designs are already drawers. A panel would be always visible and shorten another column.
5. **How many error events Needs you shows.** *Recommendation: 5, newest first, with "N more" opening the Events view.* A burst of failures should not push a waiting run off the screen.
6. **Whether a failed run is an "error" for the errors-only filter.** A failed run already has its card in Needs you; its cause usually has its own error event. *Recommendation: no*: `run_ended` with `failed` is a warning, visible without the filter.
7. **Order and size of the CLI.** *Recommendation: newest first, 50 events and 20 runs by default,* so the CLI agrees with the page.

## 11. Implementation plan

Thirteen pieces (S1 to S13, in the block below), each one run and one pull request. Each of the four area failure files (section 6) belongs to one piece, except `tests/test_switchyard_failures_runner.py`, which S3 creates and S13 extends: they are chained (S13 depends on S3), so they never edit it at the same time, and the run path was split in two for the size of the work (about 25 rows in S3), not by area. S1 to S9 add `except` lines of their own; none of them edits section 5.1, S10 recounts it (S10's brief). Every piece adds its CHANGELOG line under "Unreleased" and keeps `docs/designs/switchyard.md` section 16 true for what it builds (S1 creates the section; S10 completes it). The test of each piece fails without its change. Criteria name the test files of the piece and of the modules it edits, not the whole suite: CI runs that. The browser checks and the screenshot are the owner's (section 7), and each piece that has them puts them in its pull request description under "Owner checks".

```switchyard-plan
[
 {"id": "S1", "title": "One log function: format, sources, scrubbing, and the collector, scheduler, tracker and store lines", "brief": "Add switchyard/logs.py (sections 4.1 of docs/designs/observability.md): the closed SOURCES tuple, logs.logger(name), the line format with date, time, zone, level, source and the run, wf and task context, one-line messages, set_secrets and forget_secrets with the 5 second cache. In credentials.py add scrub_values(text, values) and rewrite scrub on top of it with unchanged behaviour. Replace the direct stderr writes of collector.py:27, scheduler.py:29, tracker.py:21 and :44, and store.py:227 by loggers (source collector, scheduler, tracker, store; task= where the tracker request carries a ref). Web and serve are S11. Create section 16 of docs/designs/switchyard.md with the logging part and add the CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_logs passes: every captured line matches the regular expression of section 4.1 for each of the 13 sources, with and without context, and for a message with newlines, control characters and 5000 characters", "the same test file captures one line from a real call site in each of collector, scheduler, tracker and store and matches the regular expression", "the same test file: with set_secrets given a provider returning a 24 character value, a logged message holding the value shows *** and not the value, and the same call without set_secrets leaves it (so the test is not vacuous); after forget_secrets a new provider value is used on the next line", "python3 -m unittest tests.test_switchyard_credentials passes with scrub rewritten on scrub_values, and a new case checks scrub_values directly (short values left alone, the longest form first)", "python3 -m unittest tests.test_switchyard_collector tests.test_switchyard_scheduler tests.test_switchyard_stdlib passes", "grep -n '^## 16' docs/designs/switchyard.md finds the new section and grep -n 'SWYD-33' CHANGELOG.md finds an Unreleased line for the log format"], "depends_on": []},
 {"id": "S11", "title": "Web and serve: the handler's lines, the destination file, the stderr scan", "brief": "Sections 4.1 and 4.5. Override Handler.log_message to call logs.logger('web') with WARN for a status of 400 or more, turn Server.handle_error (type and file:line only, as today) and the stopped line into logger calls, add logs.destination() and have serve write state_dir/log-destination.json with credentials.write_private, call logs.set_secrets in serve with the provider of section 4.1, and call logs.forget_secrets after a successful credentials or overlay write in web.py. Add the ast scan test that fails on print(..., file=sys.stderr) or sys.stderr.write outside the allow-list (the foreground commands, the adapters and mcp.py) and on a logger name not in SOURCES. Extend section 16.", "criteria": ["python3 -m unittest tests.test_switchyard_logs passes with new cases: Handler.log_message and Server.handle_error through a test server produce lines matching the section 4.1 expression, a 401 response is a WARN line, and handle_error's line holds the exception type and file:line and not its message", "the scan test in tests/test_switchyard_logs.py passes and fails when a print(..., file=sys.stderr) is added to switchyard/store.py", "a test starts serve in-process with descriptor 2 redirected to a regular file opened for append and reads state_dir/log-destination.json: kind file, the path, append true, the pid; with a pipe it says kind pipe", "a test saves a credential through the web route and the value is scrubbed from the next line", "python3 -m unittest tests.test_switchyard_web tests.test_switchyard_main passes"], "depends_on": ["S1"]},
 {"id": "S2", "title": "Events: registry, level, task, indexes, failure(), seen marks, query", "brief": "Sections 4.2 and 4.3. Turn EVENT_KINDS into a dict of EventKind(level, keep, show) with the 25 existing kinds and the six new ones (git_error, agent_error, background_error, source_error, scheduler_paused, retention); add level_of and its two rules; add the level and task columns and the events_run and events_level indexes with a one-time backfill in the open-time migration; Store.event gains task (no level argument: the level is level_of), scrubs data and mirrors warn and error to the log (wf from data['workflow']); add Store.failure with the in-memory throttle of section 4.2 and the never-raises rule, and Store.prune_events as the only deletion; add switchyard/records.py with query, unseen_errors and seen_ids. No call site changes yet.", "criteria": ["python3 -m unittest tests.test_switchyard_events passes: every kind has level, keep and show; level_of returns warn for run_ended failed and for a run_audit with a crossing or an *_error key", "a fixture store made before the change opens, gains the columns and the two indexes, keeps every row and has level backfilled and task backfilled where the snapshot has a key (the test asserts the counts)", "Store.failure on a closed store returns False and writes an ERROR line instead of raising; two calls with the same key inside 300 s write one event and the next written one has data.suppressed == 1; a new Store starts with no held keys", "records.query returns newest first and each filter (run full and prefix, task, kind, since, errors) alone and combined returns the expected ids", "an owner_action with action seen removes the named error events from unseen_errors and leaves the others", "python3 -m unittest tests.test_switchyard_runs tests.test_switchyard_runner tests.test_switchyard_workflow passes (the modules that write events through Store.event)"], "depends_on": ["S1"]},
 {"id": "S3", "title": "Close the gaps of the run path, first half (rows A19 to A38)", "brief": "Section 5.2 rows A19 to A38 of docs/designs/observability.md: use Store.failure at the sites that write run_error today (A23, A24, A25); git_error at A27, A37 and A38 (changing the misused tracker_error kind); run_error at A28; the error key in stage_ended (A29); background_error at A21; a logger line for the log-only rows A19 and A33 to A35. Create tests/test_switchyard_failures_runner.py with AUDIT_CASES for these rows, including the failing tracker call (A20), the failing push (A38) and the refused dispatch (A22).", "criteria": ["python3 -m unittest tests.test_switchyard_failures_runner passes for every row A19 to A38 in AUDIT_CASES, each asserting the event kind and level or the log line of a log-only row", "a run whose push fails (a pre-push hook that exits 1) has a git_error event with what 'push or pr create' and the run id, and no tracker_error event for it", "a refused dispatch (an unapproved task) has a dispatch_refused event with the gate and, in its task column (its run id is None), the task_ref the test passed to Runner.dispatch; records.query(task=<that ref>) returns it", "python3 -m unittest tests.test_switchyard_runner tests.test_switchyard_runs passes"], "depends_on": ["S2"]},
 {"id": "S13", "title": "Close the gaps of the run path, second half (rows A39 to A51)", "brief": "Section 5.2 rows A39 to A51: git_error at A41, A42, A43, A44, A47 and A50 (changing the misused kinds at A42 and A43), the comment of A44 says the check failed, head_error at A45, failure() at A48 and A51, and a logger line for the log-only rows A46 and A49. Add the cases to tests/test_switchyard_failures_runner.py.", "criteria": ["python3 -m unittest tests.test_switchyard_failures_runner passes for every row A39 to A51 in AUDIT_CASES", "a ticket comment for a run whose changed-paths check fails says the check failed, and a git_error event with what 'summary: touched paths' exists (A44)", "a run whose design push fails has a git_error event with what 'push or design pr' and no tracker_error event for it (A42)", "python3 -m unittest tests.test_switchyard_runner tests.test_switchyard_runs tests.test_switchyard_design passes"], "depends_on": ["S3"]},
 {"id": "S4", "title": "Close the gaps of workflows, approvals and proposals (rows A52 to A71, A89)", "brief": "Section 5.2 rows A52 to A71 and A89: git_error at the workflow's gh and git reads (A52, A54, A59, A60) with data['workflow'] and the per-workflow throttle key; tracker_error at A55, A66, A70 and A89; the three-way failure kind at create_children (A61); the retry thread reports through Store.failure and the dead Approvals.log parameter is removed (A68); one tracker_error when a mirror reaches MAX_TRIES (A69); log lines for the log-only rows A53, A56 to A58, A64, A65, A71. Create tests/test_switchyard_failures_workflow.py with AUDIT_CASES for these rows, including the failing git call in a design document read (A60) and the failing child creation (A61).", "criteria": ["python3 -m unittest tests.test_switchyard_failures_workflow passes for every row A52 to A71 and A89", "with git show failing for the design file, Workflows.plan_at and Workflows.document each leave a git_error event with what 'design file read' and data.workflow set; a second failure inside 300 s adds no second event", "an adapter whose create_child exits 1 leaves a tracker_error event whose data has the workflow id, and the workflow stays approved", "the approvals retry thread raising RuntimeError leaves a background_error event and an ERROR line", "python3 -m unittest tests.test_switchyard_workflow tests.test_switchyard_approvals tests.test_switchyard_proposals tests.test_switchyard_design tests.test_switchyard_taskview passes"], "depends_on": ["S2"]},
 {"id": "S5", "title": "Close the gaps of the collector and the scheduler (rows A1 to A5, A12 to A18)", "brief": "Section 4.6 and rows A1 to A5 and A12 to A18: Collector.failing, Collector.report and Collector.note with the transition rule, run_source and read_tasks and read_prs reporting through note, Collector.loop catching per round, and the scheduler's unreadable state file, duty errors, dispatch errors and the pause as events (A12 to A17). serve sets Collector.report. Create tests/test_switchyard_failures_threads.py with AUDIT_CASES for these rows, the background ones waiting on the event with a bounded timeout.", "criteria": ["python3 -m unittest tests.test_switchyard_failures_threads passes for every row of this piece", "a collector source that raises every round writes one source_error, an INFO line when it succeeds again and no event for the recovery, and Collector.state()['errors'] and the event carry the same text", "after a duty raises in Scheduler.tick the scheduler's next tick still runs and a background_error event with where 'scheduler.<duty>' exists", "a gate crossing leaves a scheduler_paused event with the reason", "python3 -m unittest tests.test_switchyard_collector tests.test_switchyard_scheduler tests.test_switchyard_sources passes"], "depends_on": ["S2"]},
 {"id": "S12", "title": "Close the gaps of the hooks, the drivers and the web routes (rows A9, A79 to A88, A91 to A92, A97)", "brief": "Section 4.6 and rows A9, A79 to A88, A91, A92 and A97: logs.install_hooks for threading.excepthook and sys.excepthook called by serve, handle_error's background_error (type and place only), the web routes' events (A79, A80, A82 to A84, A86), the 401 and 403 WARN lines kept as log-only (A77), the selftest thread (A88), the WARN line at credentials.py:143 (A92), the throttled WARN of session_activity (A9) and the log-only lines of A91 and A97. Create tests/test_switchyard_failures_web.py with AUDIT_CASES for these rows.", "criteria": ["python3 -m unittest tests.test_switchyard_failures_web passes for every row of this piece", "a thread started with an exception nobody catches leaves a background_error event and an ERROR line", "a request that raises inside a route leaves a background_error event with where 'request' whose data holds the exception type and file:line and not its message", "a failing claude stop leaves an agent_error event and the 502 answer is unchanged", "python3 -m unittest tests.test_switchyard_web tests.test_switchyard_ask_mcp tests.test_switchyard_activity tests.test_switchyard_credentials tests.test_switchyard_preflight passes"], "depends_on": ["S2", "S11"]},
 {"id": "S6", "title": "switchyard events and switchyard runs", "brief": "Section 4.7: add the two commands to __main__ with the filters, the WHEN parser, the text and JSON output, the exit codes, and records.runs_listing for the runs table. They open the store without the server and never create it.", "criteria": ["python3 -m unittest tests.test_switchyard_records passes: each filter alone and together, the exact text line, --json equal to the text mode in ids and messages, a bad --since exiting 2, a missing store exiting 1 without creating the file", "a test runs main(['events', '--errors', '--json', '--config', <scratch config>]) with no server listening and parses one JSON object per line", "a test of main(['runs']) with five runs (ended with its directory, ended without, waiting with its directory, running with its directory, running with none yet) checks the logs column as a path with a size, removed, a path with a size, a path with a size, and none, in that order, and the worktree column as the path or gone", "python3 -m unittest tests.test_switchyard_main passes and python3 -m switchyard --help output (read by a test) lists events and runs"], "depends_on": ["S2"]},
 {"id": "S7", "title": "The Events view, the header button and error events in Needs you", "brief": "Section 4.8: GET /api/eventlog, POST /api/eventlog/seen (page only), state.events through Collector.extras, the Events button with the unseen count, the Events drawer with filters, Mark seen, Mark all seen and the run link (newest 200, no Load more), and the Needs-you lines for the 5 newest unseen errors. Static page and web.py changes with tests. List the owner checks of section 7 in the pull request description as not done.", "criteria": ["python3 -m unittest tests.test_switchyard_web passes with the new route tests: each filter equals records.query for the same arguments, the MCP-origin refusal of the seen mark, the count in state.events dropping after a mark, an error event present in state.events until marked", "a web test fetches / and /app.js and finds the Events button id, the drawer function and the /api/eventlog route string", "the pull request description has an 'Owner checks' list with the five steps of section 7 of docs/designs/observability.md, each marked not done"], "depends_on": ["S2", "S5", "S12"]},
 {"id": "S8", "title": "Retention: the setting and the sweep", "brief": "Section 4.4: model.Retention, config.parse_retention, SECTIONS and FREE_TOP entries, switchyard/retention.py with SweepResult, UNSEEN_KEEP and sweep (run files, diagnostic events, the unseen cap, the log file trim), the scheduler duty that runs it at start and hourly and reports a raised step as a background_error, the retention event, and Store.prune_events use. The log file trim is skipped when logs.destination() has no path or no append; logs.destination() is built by S11, which this piece depends on.", "criteria": ["python3 -m unittest tests.test_switchyard_retention passes: a run ended 31 days ago loses logs/<id> and keeps its run, stage, score and event rows; a run ended 29 days ago, an unended run and a run in Runner.active keep their files", "a keep=true event kind and an unseen error older than events_days survive the sweep, and a seen error and a diagnostic event older than it are deleted; with 1005 unseen errors the oldest 5 go", "a sweep that removed anything writes exactly one retention event whose data has run_files (a count), bytes, run_ids, events, events_by_kind, unseen_dropped and log_trimmed, and one that removed nothing writes none; with 1005 unseen errors that event has unseen_dropped 5, level error, and appears in records.unseen_errors", "a log file opened with append and over log_max_mb is trimmed to its newest half at a line start, and the same file opened without append, or a destination with no path, is left alone", "a Settings save that changes retention.run_files_days needs no confirmation (the test calls settings.plan and finds guarded empty)", "python3 -m unittest tests.test_switchyard_config tests.test_switchyard_settings tests.test_switchyard_scheduler passes"], "depends_on": ["S1", "S2", "S11"]},
 {"id": "S9", "title": "doctor reports the log, the oldest kept run and the unseen errors", "brief": "Add a logs check to doctor.results that prints the log destination and size from state_dir/log-destination.json, which S11 writes (this piece depends on S11 and reads the file; tests write it by hand) (kind, path, size, whether the server is running, a warning for a file without append, a file with no known path, or a file over its limit), the oldest run whose files are kept, and the number of unseen error events, with a warn status when that number is above 0. The setup page shows the same rows.", "criteria": ["python3 -m unittest tests.test_switchyard_install passes with the new cases: a file destination prints its path and size, a journal destination says journald keeps it, a tty and a FIFO are named, a file with no known path says it is not trimmed", "a scratch state with 2 unseen error events and 1 seen prints '2' as the unseen count and the check is warn; with none it is ok", "a scratch state with runs whose files were removed prints the oldest run whose directory still exists", "a test of the doctor entry point on a scratch state that has only warnings returns exit code 0"], "depends_on": ["S1", "S2", "S11"]},
 {"id": "S10", "title": "Documentation, the cross-checks and the unverified list", "brief": "Complete section 16 of docs/designs/switchyard.md (logging, events, the views, retention, with a pointer to this document), mention observability of Switchyard itself in the README lifecycle, add docs/unverified.md rows from section 9, first recount section 5.1 on the merged tree as that section says (every Handlers number, a row each for logs.py, records.py, retention.py and any other new file under switchyard/, and the Accounted by of each handler the pieces S1 to S9 added), then add tests/test_switchyard_failures.py with the test that equates the ids of section 5.2 with the union of the four AUDIT_CASES and with HandlerCountTest (section 5.1, its numbers the recounted ones), and add test_switchyard_events.AgreementTest. The pull request description lists the owner checks of section 7 as not done.", "criteria": ["grep -n '^## 16' docs/designs/switchyard.md finds the section and it names the log format, the event registry, the Events view, the CLI commands and [retention]", "grep -n -i 'observab' README.md finds a mention in the lifecycle table or text", "python3 -m unittest tests.test_switchyard_failures passes: the ids of section 5.2 of docs/designs/observability.md equal the union of the four AUDIT_CASES, and HandlerCountTest finds the per-file counts of section 5.1 as recounted in this piece (it has rows for logs.py, records.py and retention.py, and it is green on the first run)", "python3 -m unittest tests.test_switchyard_events.AgreementTest passes: state.errors sources, records.query rows, GET /api/eventlog and the CLI's --json hold the same ids and messages for a mix of a failing tracker, a failing gh, a refused dispatch and a failed run", "docs/unverified.md has a row for each of the seven rows of section 9 of docs/designs/observability.md, each naming that file (grep -c 'designs/observability.md' docs/unverified.md prints at least 7)"], "depends_on": ["S3", "S13", "S4", "S5", "S12", "S6", "S7", "S8", "S9"]}
]
```
