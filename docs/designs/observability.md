# Observability of Switchyard itself: structured log, events view, no lost errors, retention

Status: design for SWYD-33 (fourth draft, after the cold review of the third: sources cut to the ones with a caller, the audit test dropped, the plan re-split). Part of the system design `docs/designs/switchyard.md` (cited as S§n; section 16 there summarises this document once it is built) and of the task lifecycle in `docs/designs/workflow.md` (cited as W§n). Not built.

Module paths below are the ones of the time of writing. Since then the loose modules of `switchyard/` moved into packages (`core/`, `integrations/`, `configuration/`, `agents/`, `cli/`, `runs/`, `web/`); `docs/designs/switchyard.md` section 5 says where each is.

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
| O1 | One log function (`switchyard/logs.py`) is the only way the server writes a line to stderr. A line is `<date> <time><zone> <LEVEL> <source> [<context>] <message>` (section 4.1). Sources are a closed list of the eight modules that have a caller in this plan (section 4.1); a logger is made once per module with `logs.logger("<source>")`. The log function never raises and never calls the store. | AC1. A closed list and one writer make the format checkable by one test and by a source scan; a source with no call site would be a name nothing uses and nothing tests. |
| O2 | The log stays on stderr. Switchyard never edits, trims or rotates a file it did not create. Under the systemd user service journald keeps and limits the log. When stderr is a regular file (a hand-started server with `>>`) the retention rule is a limit the owner sets, `[retention] log_max_mb` (default 50, 0 = no check), and the rule is **a check, not an enforcement**: `doctor` and the page's checks warn when the file is over the limit and say how to rotate it (section 4.5). | AC6 asks for a rule with a limit the owner can set for the log "when it is a file". Trimming a file another process holds open is Linux-only, unverified and can lose lines (the owner's review, point 3); rotating by rename breaks the shell's descriptor. A limit that only warns is the safe reading, and section 7 says it is not enforcement. The enforcing alternative, a file Switchyard opens and rotates itself, is owner question Q3. |
| O3 | Every failure is a log line **and**, unless section 5 documents why not, an event. The event is the summary the page and the CLI read; the log has every occurrence. One call writes both: `Store.failure(kind, data, ...)`, which never raises. | AC2, AC3. "No lost errors": the store can be down, so the log is the fallback; the page cannot read the log, so the event is the primary. |
| O4 | Events get a `level` (`info`, `warn`, `error`) and a `task` column and two indexes. Level and retention class come from one registry (`EVENT_KINDS` becomes a dict of `EventKind`). New kinds are added only where none fits (section 4.2). The workflow id is not a column: it is `data["workflow"]` where an event concerns a workflow (as `workflow.py` already writes it), and the log mirror reads it from there. | AC2, AC4, AC5, AC6. The registry is the declarative shape the laws ask for before a third instance of "which kinds are errors" is written as an `if`. |
| O5 | "Unseen" is an `owner_action` event `{"action": "seen", "events": [ids]}`, the same way `reviewed` is kept (`Store.reviewed_runs`, `store.py:521`). Events stay append-only except for the retention pass. | AC5, AC7. No new table; the audit of the owner's click is the mark itself. |
| O6 | One read function, `records.query`, serves the CLI, the page's API and the page's Needs-you list. Each prints the same one-line message from the same per-kind field list. | AC9: three views can only agree if they are one query. |
| O7 | Retention is the `[retention]` table, a free setting (no confirmation), with defaults 30 days of run files, 180 days of events and a 50 MB limit for a log that is a file (section 4.4). A sweep removes files and events by one rule each, writes one `retention` event, and never touches an active run or a kept event kind. | AC6. Which events may go is the registry's `keep` flag, because the scheduler and the pilot totals read some kinds back. |
| O8 | A thread that ends on an exception is reported by `threading.excepthook` and `sys.excepthook` (a `background_error` event and an ERROR line), and every long-lived loop catches per round and carries on. | AC3. A hook is the one place that catches what no site thought of. |
| O9 | A secret is kept out by scrubbing, not by hoping: `logs` and `Store.event` replace the values of every declared tracker secret and the server token with `***` before writing, through a new `credentials.scrub_values` (section 4.1). Agents never receive those values (S§7.2 allow-list), so run files cannot hold them. | AC8. Scrubbing recognises only what Switchyard was told is secret (section 8). |

### 2.1 Each addition and the criterion that asks for it

Each part that is not a bare reading of an AC, with the AC it serves.

| Part | Serves | Why it stays |
|---|---|---|
| Throttle (`Store.failure(..., throttle=True)`, a count of held-back events in `data["suppressed"]`; the key is derived in one place, section 4.2) | AC3 | A loop that fails every 10 s would otherwise write 8,640 events a day and push every other event out of the 50 the views show. The log line is still written each time. |
| `scheduler_paused` kind | AC2 | The scheduler pausing itself after a gate crossing (`scheduler.py:172`) is an action it takes and refuses to undo; it has no event today. |
| `task` on `Store.event` and `Store.failure` | AC4 | The callers A17, A21, A55, A66, A70, A89, the workflow and approval rows of 4.2 with no run, and the refusals A16, A22, A62 have a task and no run. |
| `log-destination.json` | AC7 | `doctor` is a second process and cannot read the server's descriptor 2; the file is how it learns where the server logs. |
| Needs-you cap of 5 (Q5), CLI default sizes (Q7) | AC5, AC4 | A view with no bound is not checkable; the number is the owner's choice and is asked. |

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
- `source`: one of `collector scheduler tracker store runner workflow retention web` (a tuple in `logs.py`); `logs.logger(name)` raises `ValueError` for another name at import, so a wrong name fails at start and in every test. Each has a caller in this plan and a test on a real call site (section 6): `collector`, `scheduler`, `tracker`, `store` (S1), `runner` (S3, A19), `workflow` (S4, A58), `retention` (S8, the sweep's line), `web` (S10). Modules that log nothing of their own have no source: `githost.py` swallows nothing (A93), `term.py` keeps its own lines (A85), `approvals.py` reports through `Store.failure` (A68, source `store`), and the server's start and stop lines are `web`. A failure line written by `Store.failure` and the mirror of `Store.event` use source `store` and name the kind in the message.
- Context: `run=` the first 8 characters of the run id, `wf=` the first 8 of the workflow id, `task=` the tracker key (for example `SWYD-33`), each only when the line concerns one.
- One record is one line: a CR or LF in the message becomes the two characters `\n`, other control characters become `?`, and the message is cut at 2000 characters with `…(+N)` appended.
- The line is built and scrubbed (O9) by the caller and written by one writer thread, in the order of the calls, to `sys.stderr` as it is at the time of the call. A stream with a descriptor is written through `os.write`, so a blocked write holds no lock of the stream.
- **A stderr that takes nothing holds up no other thread** (a terminal that stopped reading, a full pipe). A call waits up to 0.5 s for its line to be written; after one such wait in vain no call waits until the queue has run empty. At most 1000 lines wait behind the one being written; a line logged beyond that, one logged when there is no writer thread and none can be started, or one whose write fails, is dropped, and a later line (`WARN web N log line(s) could not be written and were dropped`) says how many. A line that a failed write cut off is ended with a newline before anything else is written there. At the end of the process (`atexit`, so also after the lines of a crash) and before a restart replaces it (`Server.exec_self`), `logs.drain` waits for the lines still to be written, stderr's and stdout's, at most 2 s in all. What is not written by then is lost, as is everything still waiting when a signal ends the process without an exit (SIGKILL).
- **The log function never raises and never calls the store.** The whole of `Logger.info/warn/error` is inside `try ... except Exception: pass` (a closed stderr leaves nothing to report to; a secrets provider that raises falls back to the cached values). `Store.event` mirrors a warn or error row after its commit, outside the database lock, so a failing log write cannot re-enter `Store.event`, and `Store.changed` (A75) keeps logging only for the same reason.
- The three startup lines `serve` prints to stdout (the port, the page URL with its token, the ssh hint; `web.py:1097` to `:1104`) are instructions to the owner, not log lines; their text stays as it is. They are written by `logs.tell_owner`, so a stdout that takes nothing (a terminal that stopped reading, a full pipe) holds up the start no longer than a log call: it has a writer of its own, apart from stderr's, so that one stalled stream does not hold up the other (where both are the same stalled terminal or pipe, the order between a line of one and a line of the other is not kept). An instruction line that is dropped (its write fails, there is no writer thread, or too many wait) is told of at once by a WARN line of the log, on stderr, which names the reason and `switchyard url` and never the line; stdout gets no log line. A `serve` that fails with `OSError` (a busy port) says so through the log too, so a full stderr that nobody reads does not keep the process from exiting. The `stopped` line (`web.py:1115`) becomes a log line.

```python
# switchyard/logs.py
SOURCES = ("collector", "scheduler", "tracker", "store", "runner", "workflow", "retention", "web")

class Logger:                      # logs.logger("collector")
    source: str
    def info(self, message, *, run=None, wf=None, task=None): ...
    def warn(self, message, *, run=None, wf=None, task=None): ...
    def error(self, message, *, run=None, wf=None, task=None): ...

def set_secrets(provider): ...     # provider() -> iterable of str; stored in the module
def forget_secrets(): ...          # marks the cached values stale, keeps them in use: the next line calls the provider again
def destination(): ...             # section 4.5
def install_hooks(store): ...      # section 4.6
```

**Scrubbing mechanism.** `credentials.py` gains one function and `scrub` is rewritten on top of it, with unchanged behaviour (`tests/test_switchyard_credentials.py` pins that):

```python
def scrub_values(text, values):
    """`text` with each of `values` (and its forms, `forms`) replaced by `***`; a value shorter than MIN_SECRET_CHARS is left alone;
    the longest form first. `scrub` builds `values` from the command's declared secrets and the env it was given, then calls this."""
```

`logs.set_secrets(provider)` is called once by `serve`. The provider returns the server token and, for each declared name with `secret` true in `credentials.declared(config)`, both `os.environ.get(name)` and the stored value from `credentials.read(state_dir)` (the stored value overrides the environment when an adapter runs, `credentials.py:194`, so either may be in use). The logger calls the provider at most once every 5 seconds (a monotonic timestamp in the module) and uses the cached values between; every route that writes credentials or the overlay (`web.py` rows A79) calls `logs.forget_secrets()` after the write, so a value saved on the page is scrubbed from the next line on. `Store.event` scrubs `data` with the same cached values. With no provider set (a test, the CLI commands) nothing is replaced: the test of section 6 proves the provider is what does the work. `githost` also scrubs what `git` and `gh` printed, before it cuts it: the text of a failed push is stored with the run's end steps, not only as an event, and a hook can print anything.

`web.Handler.log_message` is overridden to call `logs.logger("web").info(...)`, with the level WARN for a response status of 400 or more (its `log_request` receives the status code), so the standard library's format no longer appears. A reply sent by `send_error` is that one line: its `log_error` line is left out.

### 4.2 Events: registry, columns, queries

```python
# switchyard/runs/store.py
@dataclass(frozen=True)
class EventKind:
    level: str          # default level: info, warn or error
    keep: bool          # True: no retention pass deletes it (something reads it back, or it audits an owner decision)
    show: tuple = ()    # data keys joined into the one-line message, in order

EVENT_KINDS: dict[str, EventKind] = {...}      # the table below
```

`kind in EVENT_KINDS` and the error text that lists the kinds keep working, since a dict iterates its keys. No test iterates `EVENT_KINDS` today (a search of the repository finds it only in `store.py:133`, `:430`, `:431`).

`level_of(kind, data)` is the registry level, except two rules: `run_ended` with `outcome == "failed"` is `warn`; `run_audit` is `warn` when `crossing` is true or any key of `data` ends in `_error` (the audit then judged on incomplete information, `runner.py:921` to `:949`). `errors only` everywhere means level `error`.

| Kind | Level | Keep | Shown in the message | Notes |
|---|---|---|---|---|
| `dispatch_refused` | warn | no | gate, message | |
| `run_started` | info | yes | project, task_ref, trigger | the scheduler's 24 h cap counts it (`scheduler.py:243`) |
| `stage_started` | info | no | name, agent | |
| `stage_ended` | info | no | name, status, error | gains `error` for a status other than `succeeded` (A29 to A32); `head`, the commit the stage left, and for a `capped` stage `cap`, the cap in words, are read at the end of the run (usage-limit.md U10) |
| `usage` | info | no | agent, window, used_pct | the largest class; only the newest 200 are read (`runner.py:136`) |
| `tracker_call` | info | no | what | |
| `tracker_error` | error | no | what, project, error | `project` where the data has one |
| `owner_action` | info | yes | action | the seen marks and `reviewed_runs` read it |
| `settings_changed` | info | yes | what, name, paths | |
| `pr_created` | info | yes | url | the backlog gate reads it (`scheduler.py:181`) |
| `run_summary` | info | yes | | the run drawer reads it |
| `action_proposed`, `action_confirmed`, `action_cancelled`, `action_expired` | info | yes | | pending actions audit |
| `guard_missing` | error | yes | guard_plugin | a safety signal |
| `run_audit` | info (rule above) | yes | reasons | the pilot totals read it |
| `run_ended` | info (rule above) | yes | outcome | |
| `run_error` | error | no | what, error | `what` where the data has one (the calls outside a run) |
| `proposals_created` | info | no | | |
| `proposals_invalid` | warn | no | | |
| `proposal_approved`, `proposal_dismissed` | info | yes | | audit of an owner decision |
| `task_rearmed` | info | yes | run | the loop guard reads it for as long as the run row exists (`scheduler.py:153`) |
| `pr_closed` | info | yes | state | the observer and Mark done read it |
| `policy_action` | info | yes | action, ref, reason | added by SWYD-109: what a project's setting did without a click, or refused to do (`docs/designs/automation.md`) |
| `run_resumed` | info | yes | stage | added by SWYD-37; the run drawer counts them |
| `orphan_killed` | warn | no | seq, pid, gone | added by SWYD-38: Switchyard killed a process by itself |
| `stage_finalised_from_log` | info | no | name, status | added by SWYD-38 |
| `stage_interrupted` | warn | no | name | added by SWYD-38: the stage's process died with the server |
| `stage_limited` | warn | yes | name, agent, window, until | added by SWYD-69: the usage limit cut a stage off; the usage gate reads it (usage-limit.md U2, U3) |
| `limit_wait` | info | yes | agent, window, until | added by SWYD-70: the ticket was told what a run waits for; once per wait (usage-limit.md U7) |
| `tests_ended` | info | no | status, exit_code | added by SWYD-51 |
| `tests_skipped` | info | no | reason | added by SWYD-51 |
| **new** `git_error` | error | no | what, error | a failed `git` or `gh` call (`GitHostError`) |
| **new** `background_error` | error | no | where, error_type, error | an exception caught at a thread or duty boundary, or by an excepthook |
| **new** `source_error` | error | no | source, error | a collector source (or one project of a source) started failing, or its message changed |
| **new** `scheduler_paused` | warn | yes | reason | the scheduler paused itself after a gate crossing (A14) |
| **new** `retention` | info | no | run_files, events | one per sweep that removed anything; its data is the `SweepResult` of 4.4 field for field |

That is 31 existing kinds (25 when this was written, 6 added since) and 5 new ones. A failed `claude` or `codex` call outside a run (stop, logs, and Ask until SWYD-120 removed it: A82, A84, A86) uses the existing `run_error`, with `data.what` naming the call; no kind is added for it. `tracker_error` and `git_error` replace the misuse of `tracker_error` for failed pushes and pull-request calls (`runner.py:763`, `:832`, `:844`; `workflow.py:116`; `scheduler.py:209`). Rows already stored keep their kind.

Schema changes, applied when the store is opened, like `STAGE_COLUMNS_ADDED`, and in one transaction with the backfill:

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
    # (dispatch_refused, a workflow's or the scheduler's) therefore passes task= itself. For a refusal the value is the task's KEY
    # when the tracker read succeeded before the gate refused (`Refused` gains an optional `key`, which `gate_task` sets from the
    # task it has read; the later gates have `task.key` in `dispatch`), and the ref the caller gave only when the refusal came
    # before or from the read itself (unknown project, tracker read failed): the ref is then the one identifier there is, and it is
    # what the owner typed or clicked, so `--task <ref>` finds it. `data["task_ref"]` stays as today. data is
    # scrubbed (O9); for level warn or error it also writes the mirrored log line (source "store", context run, task, and wf from
    # data["workflow"]), so a writer needs one call, not two

Store.failure(kind, data, run_id=None, *, task=None, throttle=False) -> bool
    # never raises. `task` is passed to Store.event for a failure with a task but no run (A17, A21, A55, A66, A70, A89, and A52, A54, A59 to
    # A61 and A69 where there is none: the workflow's key as its design run saw it, the key the approval recorded); there is no
    # level argument, no free-form context and no key argument: callers do not build keys.
    # 1. scrubs `data` of the known secrets, then logs the failure at ERROR (WARN when level_of is warn);
    # 2. with throttle=True, holds the event back when one with the same derived key was written less than THROTTLE_S (300) seconds
    #    ago, and counts it;
    # 3. otherwise tries Store.event (with data["suppressed"] = the count held back since the last write, when it is above 0) and,
    #    when the store cannot take it, logs "event not stored: <type>: <message>".
    # Returns True when an event was written. The log line of step 1 is written every time, throttled or not.
Store.prune_events(before, protect) -> int   # the only deletion (section 4.4); returns the number of rows deleted
```

**Where the throttle lives, and its key.** In memory on the `Store` object: `self._held = {}` mapping `key -> [last_written_at, suppressed_count]`, guarded by a `threading.Lock` of its own (not the database lock, so a held-back event never waits for the database), time from `Store.clock`. It is lost on a restart, so the first failure after a start is always written. The key is built in one function, `throttle_key(kind, data, run_id, task)` in `store.py`: the tuple `(kind, data.get("source") or data.get("where") or data.get("what"), run_id, task, data.get("workflow"), data.get("project"))`. The three data keys that give the place are the ones the registry's `show` already names for the kinds that throttle (`source_error`: `source`; `background_error`: `where`; `git_error` and `tracker_error`: `what`), so a caller sets none of it and two sites cannot collide unless their kind, place, run, task, workflow and project are all equal, which is one failure. `project` is set where the task may be a bare ref, which two projects can share (row A83). The dict drops the entries older than `THROTTLE_S` when it passes 500 keys; it is not otherwise capped, since more than 500 live keys would need 500 distinct failing places, tasks or workflows within five minutes. The log line of an event written inside a transaction is held until the commit. A `failure` inside a transaction that does not commit leaves no event, so its key is given back with the count it had, as after a failed write.

The docstring of `Store.event` ("nothing updates or deletes a row") becomes "only `prune_events` deletes".

Reading, shared by all three views (`switchyard/runs/records.py`):

```python
query(store, *, run=None, task=None, kind=(), since=None, errors=False, limit=50) -> list[dict]   # newest first, by id
# each row: {id, at (epoch seconds, int), time (ISO 8601 with zone, local), level, kind, run_id, task, message, data, seen}
unseen_errors(store, limit=5) -> {"count": int, "events": [row, ...]}                              # newest first
seen_ids(store) -> set[int]
runs_listing(store, state_dir, *, task=None, project=None, outcome=None, since=None, limit=20) -> list[dict]   # section 4.7
```

`run` matches a full run id or a prefix of at least 4 hexadecimal digits (hyphens do not count; the `LIKE` pattern is built from the escaped prefix). `task` matches the `task` column exactly, case-insensitively; it holds the key (4.2, `Store.event`), or for a refusal that came before the read the ref the caller gave. `since` is epoch seconds and is compared with `events.at`, which is epoch seconds (`store.py:216`). `message` is `" ".join(f"{k}={data[k]}" ...)` over `EventKind.show` for keys present, cut at 300 characters; kinds with an empty `show` give the kind name. A row whose stored data is not a JSON object has `data` `{}` and the message `the stored data is not readable`. `limit` is at most 500.

### 4.3 Seen marks

`POST /api/eventlog/seen {"ids": [int, ...]}` (the page only: refused for an MCP-origin request) writes one `owner_action` with `{"action": "seen", "events": [ids]}` (at most 500 ids; ids that are not error events are ignored and not recorded). `seen_ids` reads the `owner_action` rows with that action. `unseen_errors` is "error events whose id is in no mark". The mark outlives the events it names, since it is newer (the sweep keeps `owner_action`).

### 4.4 Retention (two rules that remove, one that warns)

```toml
[retention]               # free setting: changing it asks for no confirmation; takes effect when the server restarts
run_files_days = 30       # logs/<run id>/ of a run that ended longer ago than this is removed; 0 = never
events_days    = 180      # events of a kind with keep = false, older than this, are deleted, errors included; 0 = never
log_max_mb     = 50       # a server log that is a regular file over this size makes doctor warn; Switchyard never touches the file; 0 = no check
```

**The defaults are decided here**, with their reasons; the size measurement of section 9 can later argue for other numbers, and the settings exist for that, but it does not make these provisional.

- `run_files_days = 30`: the same horizon after which the scheduler stops counting a run as awaiting the owner (`AWAIT_DAYS = 30`, `scheduler.py:21`), so no run the system still treats as waiting for review loses its agent stream.
- `events_days = 180`: nothing in the code reads a diagnostic event older than 24 hours (the scheduler's cap) or beyond the newest 200 `usage` rows (`runner.py:136`); the number is only the horizon for the owner asking "when did this start failing". Rows are a few fields of JSON each, and the kinds that grow with every run (`keep = true`) are not deleted by it.
- `log_max_mb = 50`: a line is at most 2,000 characters (4.1), so 50 MB holds at least 25,000 lines; the number only decides when the owner is told, not what is deleted, so a wrong value costs a warning too early or late.

```python
@dataclass(frozen=True)
class Retention:                      # model.py, next to Limits; Config.retention = Retention()
    run_files_days: int = 30
    events_days: int = 180
    log_max_mb: int = 50

# switchyard/retention.py
@dataclass(frozen=True)
class SweepResult:
    run_files: int                    # run directories removed (a count)
    run_ids: tuple                    # the first 20 of them, 8 characters each
    events: int                       # event rows deleted

def sweep(config, store, active_ids, now) -> SweepResult
```

Parsing (`config.parse_retention`): a table with only these keys, each an integer (not a bool) from 0 to 3650 (`log_max_mb`: 0 to 100000); otherwise `ConfigError` naming the key. `"retention"` joins `config.SECTIONS` and `settings.FREE_TOP`.

**The sweep** runs from a scheduler duty at start and then at most once an hour (and at the next tick when the system clock was set back past the last sweep). In this order:

1. *Run files.* For each run with `ended_at` set and `ended_at < now - run_files_days * 86400` whose id is not in `active_ids` (the runner's `active`): the directory `state_dir/logs/<id>` is removed with `shutil.rmtree` if it exists, is not a symlink and its real path is inside `state_dir/logs`; the run is re-read from the store immediately before the removal and skipped if it is no longer ended. A run waiting for an answer has no `ended_at` and is never touched. The run, stage, score and event rows stay; only the files go.
2. *Events.* The one rule: delete every row with `at < now - events_days * 86400` whose kind has `keep = false`, whatever its level and whether or not the owner marked it seen. An error the owner did not look at in 180 days is not news, and one age rule is the whole behaviour: no cap, no exception. `keep = true` kinds are never deleted; they grow with the number of runs and decisions, not with time, and are small.
3. One `retention` event (level info) whose data is the `SweepResult` as a dict, and one INFO line from source `retention` with the same counts, are written when anything was removed, also when a step failed half way (the failure is a `background_error`). A sweep that removed nothing writes neither.

The server's own log is not swept: Switchyard does not touch a file it did not create (O2, section 4.5); its rule is the `log_max_mb` check below.

The database file does not shrink after a delete (SQLite reuses the freed pages); the sweep does not run `VACUUM`, which locks the store.

### 4.5 The log destination

At start `serve` writes `state_dir/log-destination.json` (mode 0600, `credentials.write_private`): `{"pid", "started_at", "kind", "path"}` from `logs.destination()`, which returns `{"kind": "file"|"journal"|"terminal"|"pipe"|"null", "path": str|None}`:

- `file`: `os.fstat(2)` says a regular file. `path` is `os.readlink("/proc/self/fd/2")` on Linux and `None` where that does not exist (macOS, BSD); `doctor` then says the path is not known.
- `journal`: `fstat(2)` says a socket and the environment variable `JOURNAL_STREAM` equals `st_dev:st_ino` of descriptor 2 (systemd.exec(5); not yet read in this session, see section 9).
- `terminal` (a tty), `pipe` (a FIFO), `null` (`/dev/null`).

`doctor` (and the page's checks, which show its rows) compares the size of a `file` log with `retention.log_max_mb` (read from the same config; the destination file is only for where the log is): over the limit, a warning "the log is N MB, over the limit of L MB (log_max_mb); Switchyard does not rotate or trim a file it did not create: run the service so journald keeps it, or rotate the file yourself"; under it, ok, with the size and the note "not rotated by Switchyard"; with `log_max_mb = 0`, ok with the size only. It is ok for `journal`, `terminal` and `pipe`, and says for `null` that nothing is kept. A file whose size is not readable (the path is gone, or no path is known) prints the kind only.

### 4.6 Hooks and the background rule

`logs.install_hooks(store)` is called by `serve` twice: with no store as soon as the secrets are set, and again once the runner exists:

- `threading.excepthook(args)`: ERROR line and `store.failure("background_error", {"where": thread name, "error_type": ..., "error": scrubbed message cut at 300}, throttle=True)` (the derived key holds the thread name in `where`).
- `sys.excepthook`: the same for the main thread, then one ERROR line per exception of the chain with its type and the file, line and function of the innermost frames. The default hook is never run: it prints messages and tracebacks unscrubbed. A `KeyboardInterrupt` writes only the chain lines.
- Inside `Server.handle_error` (`web.py:989`), which already writes only the exception type and file:line because a traceback can carry request text and a settings request carries a secret (S§9.2), the line and the event carry the type and the location only: `background_error` with `where: "request"`. There is one ERROR line: the one `Store.failure` writes, or with no store the server's own. A `ConnectionError` there is the client having gone away (A85): the line, no event.

Every loop that is meant to run for ever catches `Exception` per round, reports it with `failure(...)` and goes on: `Collector.loop` (A5), `Scheduler.loop` (already per duty, A13), `Approvals.retry_async` (A68).

The collector reports a source by transition, not by round (it refreshes every 10 s):

```python
Collector.failing = {}         # key -> the last error message stored as an event, None until one is; a key is in it while it fails.
                               # key is a source name, or "<source>:<project id>" for tasks and prs
Collector.report = None        # set by `record_in` (below): `store.source_failed` for a source_error, else store.failure(kind, data, throttle=True); None when there is no store
Collector.recovered = None     # set by `record_in` to store.source_recovered
Collector.assumed = set()      # keys in `failing` only because the store could not say which failed; a key leaves it with an error
                               # of its own or with its recorded recovery
Collector.record_in(store)     # called by serve before the sources start; the sources the store has as failing are put in `failing` (value None).
                               # When the store cannot say, every configured source is put in `failing` (value None) and in `assumed`
Collector.note(key, error)     # error: str | None
# error is a message that differs from failing.get(key): report("source_error", {"source": key, "error": error}), and failing[key] = error
#   only when report returns True (the event was written). The failure() throttle, keyed by the `source` in the data, allows at most one
#   per 300 s per key. A message it held back, or whose write failed, is reported again at every round until it is written, so the latest
#   event catches up with what the page's header shows; `suppressed` counts those rounds too, and each writes a log line.
# error is not None: key leaves `assumed` (it has failed now, so its recovery is one).
# error is None and key in failing: del failing[key] and, unless key is in `assumed`, an INFO line "source recovered"; key leaves
#   `assumed`; no event. When the store cannot record the recovery, the key stays (in `assumed` too, if it was) and the next good round
#   tries again; an error that comes first has the recovery written before it is reported, and is not reported until it is.
# A message that stops before it is written (another message or a recovery takes its place within the 300 s) has only its log lines.
```

A standing error is one event, not one per start. The store keeps the last recorded error of each failing source (table `source_errors`: `source` primary key, `error` scrubbed as the event's is). `store.source_failed(source, error)` writes no event when the text is the one kept (an INFO line says so) and else writes the throttled `source_error` and the row in one transaction. `store.source_recovered(source)` deletes the row, so the same error coming back, before or after a restart, is a new event. Retention does not touch the table: an error that stands longer than `events_days` loses its event and writes no new one until it changes or recovers. `record_in` deletes the rows of sources that are no longer configured (an INFO line each), so a project or agent added again is news. When the table cannot be read at start (an ERROR line), every configured source is taken as failing: its first good read deletes its row, and the same error met first is still not a new event. That first good read logs no "source recovered" line, because the source is not known to have failed (one that did fail before such a start logs none either). A source error the throttle holds back is counted and logged without waiting for the database; one the database refuses keeps its log line and is tried again at the next round.

### 4.7 The CLI

```
switchyard events [--config PATH] [--run ID] [--task KEY] [--kind KIND]... [--since WHEN] [--errors] [--limit N] [--json]
switchyard runs   [--config PATH] [--task KEY] [--project ID] [--outcome NAME] [--since WHEN] [--limit N] [--json]
```

Both load the config for `state_dir`, open `state_dir/switchyard.sqlite3` with `Store` (the open applies the pending migrations, as the server's does; the file is never created: a missing file prints `no store at <path>: nothing has been recorded yet` to stderr and exits 1; a store that cannot be opened or read prints `cannot read the store at <path>: <reason>` and exits 1, and an output closed before the end exits 1 with one line, or with none when stderr is the same closed pipe) and do not contact the server. `--limit` is 1 or more (else exit 2), and an unknown `--kind` or `--outcome` is a usage error that names the valid ones (exit 2). A character the encoding of stdout does not have is printed as its escape (`\u65e5`). A config that does not parse exits 2 and one that is incomplete exits 1, as `doctor` does (`__main__.py:51` to `:58`).

- `WHEN` is a duration (`30m`, `2h`, `7d`) or a local date or date and time (`2026-12-18`, `2026-12-18T10:00`, `2026-12-18 10:00`); anything else is an argparse error (exit 2). It is converted to epoch seconds for `records.query(since=...)`.
- `events` prints newest first, default `--limit 50`, one line each:
  `2026-12-18 10:15:03+0100 error tracker_error run=ab12cd34 task=SWYD-33 what=comment summary error=...` (`level` lower case; `run=` and `task=` only when set; the message is `records.query`'s). `--json` prints one JSON object per line with the row of section 4.2, `data` included. `--kind` may repeat. No match prints nothing and exits 0.
- `runs` (`records.runs_listing`) prints newest first, default `--limit 20`: `id8  task  project  started  ended  outcome  logs  worktree`, where `logs` depends only on whether the directory `state_dir/logs/<id>` exists and whether the run has ended: the path and its size when the directory exists (a running or waiting run that is writing its directory shows it too); `removed` when the run has ended and the directory does not exist (the retention pass took it, or the run never wrote one: the store does not record which, and the `retention` event names the first 20 run ids of a sweep); `none` when the run has not ended and has no directory yet. `worktree` is the path or `gone`. `outcome` is the stored one, or `running` / `waiting` (its last stage is `needs_input` and no answer is on its way) for a run without one; `--outcome` matches that text. `--json` gives the run row's columns plus `status`, `logs_path`, `logs_bytes`, `worktree_exists`.

### 4.8 The page

- **Header**: an **Events** button next to Settings, with the number of unseen error events in the failure colour when above 0. `#errors` (the live per-source errors) stays.
- **Events view**: a drawer opened by the button (the owner's choice between drawer and panel is Q4; the plan builds the drawer, which reuses `openDrawer` and takes no column from the no-scroll layout of S§8). Contents: filter row (errors only, on by default; kind; run; since: 1 h, 24 h, 7 d, all), then the newest 200 matching events with time, a lamp by level, kind, the message, and for an event with a run a link that opens that run's drawer. Each error row has **Mark seen**, and the head has **Mark all seen**. Older events are read with `switchyard events`.
- **Needs you** (S§8, panel 1): one line per unseen error event, at most 5 newest, each with **Mark seen** and a link that opens the Events view at that event; "N more" opens the view with errors only. It leaves when marked seen.
- **API** (token, Host and Origin checks as every route): `GET /api/eventlog?run=&task=&kind=&since=&errors=1&limit=` returns `{"events": [row, ...]}`; `POST /api/eventlog/seen` as in 4.3; `state.events = {"count": n, "events": [<= 5 rows]}` in `GET /api/state` and the event stream (a `Collector.extras` entry). `/api/events` is the existing SSE stream, hence the different path. As built: `since` is epoch seconds and `kind` may repeat, a parameter that is not given takes `records.query`'s default (`limit` 50; the view asks for 200), a value that is not one is a 400, and the answer also carries `kinds`, the registry's names, for the view's kind filter. Without a runner `state.events` is empty and `/api/eventlog` is a 404 like the other run routes. **Mark all seen** marks the unseen errors the view lists; older unseen ones come into Needs you, five at a time.

## 5. The audit

Every place under `switchyard/` that catches an exception or refuses an action, as read in this session. Columns: **Now**: what happens today. **After**: what the plan makes it do. Codes for *Now*: `E` writes an event, `L` prints or logs only, `D` drops the error, `V` shown to the requester or on the page only (an HTTP error body, a page value), `X` the callee raises and the caller's row decides. "Log-only" in *After* is a documented decision with its reason; no per-row test pins it (section 6). A failure that is **caught** and involves an external call (tracker, `git`, `gh`, `claude`, `codex`) always becomes an event, wherever it is caught and even when the caller also answers the requester; a request that fails validation of what the owner sent is not an event (it is the answer to the click).

### 5.1 Completeness: every file

Every file of this branch that has an `except` (a search of `switchyard/` for `^\s*except\b`, 31 files) is accounted for here. The row numbers of 5.2 are lines of the tree before this change. *Accounted by* names the rows, or the class: **F** a foreground command (its printed report and exit code are the record, no server or store); **P** a parser or validator that raises to its caller (`ConfigError`, `PlanError`, `ScoreError`, `GitHostError`, `CredentialsError`), so the callers' rows decide; **O** out of process, not the server. No test counts handlers (a count fails on any unrelated `except` and would block future work) and no test reads this table: it is the record of the decisions, reviewed as a document, and the behaviour tests of section 6 are the five failures AC2 names. A later edit of this file cannot fail CI.

| File | Accounted by |
|---|---|
| `__main__.py`, `init.py`, `service.py`, `doctor.py` | F (A96); the page's checks show doctor's text |
| `adapters/local.py`, `adapters/plane.py`, `adapters/github.py` | O: stderr is read by `tracker.run` (A72, A73) |
| `approvals.py` | A67 to A69 |
| `ask.py`, `term.py` | A85, A86 (`ask.py` went with the Ask box, SWYD-120) |
| `collector.py` | A1 to A5 |
| `config.py`, `settings.py`, `plan.py`, `verdict.py` | P (A94, A95) |
| `credentials.py` | A92 |
| `drivers/claude.py`, `drivers/codex.py` | A6 to A11 |
| `endpoint.py` | A90 |
| `githost.py` | A93 (all raise `GitHostError`; none swallows) |
| `mcp.py` | O: its own process on stdio; it calls the HTTP API, whose refusals are A77 to A87 |
| `preflight.py` | A88 (`:171`), A97 (`:118`, `:133`) |
| `proposals.py` | A70, A71 |
| `runner.py` | A19 to A51 |
| `scheduler.py` | A12 to A18 |
| `selftest.py` | F (A96); the thread that runs it is A88 |
| `setup.py` | A91 |
| `store.py` | A75, A76 |
| `taskview.py` | A89 |
| `tracker.py` | A72, A73 |
| `web.py` | A77 to A87 |
| `workflow.py` | A52 to A65 |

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
| A19 | `runner.py:83` `kill_group` `OSError` | D | log-only: the process had already exited; one INFO line from source `runner` (the runner's call site for the format test) |
| A20 | `runner.py:114` `tracker_step` | E (`tracker_error`) | unchanged (the model for the rest) |
| A21 | `runner.py:166` `choose_model`: `except Exception: over = []` loses the usage rule | D | `background_error` (`runner.choose_model`) with the run's task, throttled |
| A22 | `runner.py:198` to `:219` the gates (tracker read `:238`, hooks path `:252`, fetch `:280`, revision `:308` and `:315`, usage, concurrency, claim) raise `Refused` | E (`dispatch_refused` with gate and message; `quiet` leaves it to A16) | unchanged, except that `Runner.refuse` (`:198`) passes `task=` to the event (`Runner.event`, `:108`, gains the same keyword and hands it on; there is no run, so the column would otherwise be NULL; A16 and A62 do the same). The value is the task's key when the tracker read succeeded (`Refused` gains an optional `key`, set by the raises of `gate_task` after the read, `:238` on; `dispatch` reads `task.key` for the later gates) and the caller's ref when the refusal is the unknown project or the failed read itself (4.2). The refusal text of a failed call keeps the tool's own message |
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
| A58 | `workflow.py:223` `on_design_end`: the store refused the transition because the workflow is no longer in `designing` or `revising` | D | the handler re-reads the workflow row (`self.store.workflow`, as it does at its top) and tells the two cases apart by its state. `stopped`: the owner stopped it first, which is the owner's own action, recorded in the workflow's transitions (the same record as A56): INFO line from source `workflow`, no new event. Any other state (another outcome landed, so this run's outcome was lost): `background_error` (`workflow.on_design_end`, with the run id, `data["workflow"]`, the outcome and the state found), throttled. A lost outcome is thereby an event, not only a line |
| A59 | `workflow.py:238`, `:261`, `:376`, `:388`, `:569` `gh` reads of the design PR's comments, view, merge state and a child's PRs | V (`WorkflowError` 502, or `problems` in the drawer at `:569`) | `git_error` (`request changes: comments`, `approve: pr view`, `design merged`, `child merged`, `document: pr view`), throttled per workflow and `what`, `data["workflow"]` set |
| A60 | `workflow.py:290` (`plan_at`), `:584` (`document`): the design file could not be read (fetch, `git show`) | V | `git_error` (`design file read`), throttled per workflow, `data["workflow"]` set |
| A61 | `workflow.py:358` `create_children`: anything raised while making the children | E (`tracker_error`) | `tracker_error` for a `TrackerError`, `git_error` for a `GitHostError`, `background_error` otherwise; `data["workflow"]` and the message kept |
| A62 | `workflow.py:416` `run_child` refused: design or dependency not merged | E (`dispatch_refused`, gate `workflow`) | unchanged |
| A63 | `workflow.py:441` `on_child_end`: transition refused, the change is still recorded | E (through `record`, A52 and A20) | unchanged |
| A64 | `workflow.py:462` `check_ready` transition refused | D | log-only, INFO: the workflow had moved on before "ready" and the later state stands; nothing was lost |
| A65 | `workflow.py:594` the plan does not parse (`PlanError`, `plan.py`) | V (`plan_error` in the drawer) | log-only: the owner is editing a document; the error is the content, shown beside it |
| **Approvals and proposals** | | | |
| A66 | `approvals.py:52` `open_task`: the tracker read failed | V (`ApprovalError` 502) | `tracker_error` (`approve: fetch`, or `withdraw: fetch` for a Withdraw) |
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
| A80 | `web.py:592` `OSError` / `SubprocessError` setting `core.hooksPath`, or `git config` exiting non-zero | V (500; 400 for the exit) | `git_error` (`set hooks`) |
| A81 | `web.py:641`, `:740` the tracker did not answer a Check or the project listing in Setup | V (`ok: false`) | log-only: the answer to the owner's test click is the error |
| A82 | `web.py:881` `claude stop` failed | V (502), L | `run_error` (`stop session`) |
| A83 | `web.py:914`, `:933`, `:944` tracker reads for the task drawer, the closed fold and the task view | V (502), L | `tracker_error` (`task view`, with the project in `data["project"]`; `closed tasks:<project>`), throttled per project and task, or per project |
| A84 | `web.py:955` `claude logs` failed | V (502), L | `run_error` (`session logs:<session id>`), throttled per session |
| A85 | `web.py:317`, `:334`, `:977`; `ask.py:88` to `:139`; `term.py:134` to `:240` the client went away, a child had already exited, a PTY ended: `BrokenPipe`, `ConnectionReset`, `ProcessLookupError`, `OSError` on closing | L or D | log-only: the other end left or the process was already gone; the terminal's own protocol failures (`term.py:301` to `:307`) are already one line each and keep it. The `ask.py` paths went with the Ask box (SWYD-120) |
| A86 | `ask.py:88` the Ask could not start `claude`; `web.py:315` the stream's `done` with an error; `web.py:414` a transcript read failed | V (streamed error, 502), L | `run_error` for the first two (`ask`); `web.py:414` is a local file read: log-only WARN. The first two went with the Ask box (SWYD-120) |
| A87 | `web.py:989` `Server.handle_error`: an uncaught exception in a request thread; the client sees a dropped connection | L (type and place) | `background_error` (`request`), type and place only (O8), throttled by place |
| A88 | `preflight.py:171` the selftest thread raised | V (a line in the selftest stream) | `background_error` (`selftest`) as well |
| **Other modules** | | | |
| A89 | `taskview.py:76` `list_children` raised `TrackerError`: the drawer gets `children_error` and the answer is not cached | V | `tracker_error` (`task view: children`), throttled per task |
| A90 | `endpoint.py:21` `read` returns `None` for an unreadable file; `:38` and `:41` clean the temporary file of `write` and re-raise or ignore a missing one | D; X | log-only: `None` means "no server file", and every caller (`url`, `mcp`) prints its own message; the cleanup is not a failure |
| A91 | `setup.py:36` no draft file (normal); `:38` unreadable draft raises `ConfigError`; `:61` an adapter's `DESCRIPTION` cannot be read, so it shows none; `:144` `tool_version` returns `None` when a tool is not found; `:245` and `:254` the draft file cannot be deleted | V; X (A78); D; D; D | log-only: the page shows the missing description or version, and a draft that cannot be deleted is deleted by the next Finish |
| A92 | `credentials.py:48` an unencodable value is refused; `:58` no file (normal); `:60` and `:64` an unreadable file raises `CredentialsError`; `:86` and `:99` removing a stale or failed temporary file; `:143` `modify` replaces an unreadable file with the new value; `:173` `listing` shows the error | V; X (A79); D; D; V | log-only, with one change at `:143`: a WARN line `credentials file unreadable, replaced` (source `web`), because the owner's other stored values are lost there and the page showed the error only before the save; no event, because the credentials file's contents and the owner's click are not for the event log |
| A93 | `githost.py:46`, `:52`, `:63`, `:153`, `:169`, `:190`, `:201`, `:222` convert `OSError`, timeouts and bad output to `GitHostError`; `:49`, `:66`, `:135`, `:143`, `:156`, `:167`, `:172`, `:185`, `:204`, `:226` raise it for a non-zero exit or a refused branch | X | unchanged: none swallows; each caller's row is the place the failure becomes an event (A15, A27, A37, A38, A41 to A44, A47, A50, A52, A54, A59, A60, A80) |
| A94 | `plan.py:30` and `verdict.py:139` a block that is not JSON; the raises of `PlanError` and `ScoreError` | X | unchanged: A65 and A29 |
| A95 | `config.py:407`, `:636`, `:638`, `:648` to `:656` and `settings.py:30`, `:32` unparsable template, TOML or overlay raise `ConfigError` | X | unchanged: A78 shows the message to the owner; at start `__main__.py:56` prints it and exits 2 |
| A96 | Foreground commands: `__main__.py:42`, `:47`, `:56`, `:71`; `init.py:26`, `:92`, `:101`, `:147`, `:154`; `service.py:14`, `:66`; `doctor.py:51`, `:75`, `:97`, `:120`, `:130`, `:168`, `:208`, `:214`; `selftest.py` (12 handlers, `:146` to `:421`) | each prints its own report and an exit code | log-only (not logged at all): the command's output is the record and no store is open; `doctor` and `selftest` turn each failure into a named check row or a `FAIL` line, which the page shows too |
| A97 | `preflight.py:118` (git could not run) and `:133` (plugin list unreadable) return a message or `[]` to the selftest and Setup answers | V, D | log-only for `:133` (the plugin list is advisory and the answer shows an empty list); `:118` is shown as the selftest's own line |

Rows that stay log-only: A7, A8, A9, A10, A11, A18, A19, A33 to A35, A46, A49, A53, A56, A57, A58 (its INFO case only; the other case is an event), A64, A65, A71, A75, A77, A78, A81, A85, A90 to A92 (A92 with its one WARN line), A94 to A97. Each has its reason in the table; none has a test of its own (section 6).

## 6. Tests

Tests live next to the module's tests, named `tests/test_switchyard_<module>.py`; the only new files are `test_switchyard_logs.py`, `test_switchyard_events.py`, `test_switchyard_records.py` (the CLI) and `test_switchyard_retention.py`. The five failure tests of AC2 and the two AC3 tests go into the test file of the module they exercise, so no test reads this document. All use a real SQLite file in a temporary directory (no database mock), fake `claude`, `gh` and tracker executables like the existing tests, and the fixtures dir for recorded inputs.

- **Log format (AC1).** `test_switchyard_logs.py`: the regular expression of 4.1 matches every line captured from (a) `logs.logger(s).info/warn/error` for each source, with and without context, with a message that has newlines, control characters and 5000 characters; (b) one real call site for each of the eight sources, and each is a criterion of the piece that adds the call (section 11): `collector`: `Collector.run_source` with a failing source; `scheduler`: `Scheduler.tick` with a failing duty; `tracker`: `tracker.call` against a fake adapter; `store`: `Store.changed` with a failing `on_change` (all four S1); `runner`: `Active.kill_group` on an exited process (A19, S3); `workflow`: `on_design_end` after the owner's stop (A58's INFO case, S4); `retention`: `retention.sweep` that removes a run directory (S8); `web`: `Handler.log_message` and `Server.handle_error` through a test server (S10). The mirrored WARN line of a refused dispatch is checked for `task=` in S3. A scan test (S10) parses every module under `switchyard/` with `ast` and fails on a `print(..., file=sys.stderr)` or `sys.stderr.write` outside an allow-list of the foreground commands and adapters, and on `logs.logger("<name>")` with a name not in `SOURCES`.
- **Failures (AC2, AC3).** Behaviour tests exist for the five failures AC2 names, and for no other row: a failing tracker call (A20, a tracker command that exits 1), a failing git call in a design document read (A60, `git show` of a missing path), a failing push (A38, a `pre-push` hook that exits 1 in a scratch remote), a failing child creation (A61, an adapter whose `create_child` fails) and a refused dispatch (A22, an unapproved task). Each asserts the event (kind, `level == "error"` or `warn` for the refusal, task or run id) and, for A22, that `records.query(task=<key>)` finds a refusal that came after the tracker read and `records.query(task=<ref>)` finds one whose read failed. The run path (S3) also has behaviour tests for its other rows, because the repository's `CLAUDE.md` asks for a test of each change in behaviour. They live in `test_switchyard_runner.py` (A20, A22, A38) and `test_switchyard_workflow.py` (A60, A61). AC3 is shown by two more tests, one background thread (a collector source that raises: A4, in `test_switchyard_collector.py`) and one duty (a scheduler duty that raises: A13, in `test_switchyard_scheduler.py`): each waits on the event with a bounded timeout and asserts `Collector.state()["events"]["count"]` counts it, so it is on the page. One more behaviour test stands for the class of web routes that call a tool (S9): the task drawer route with a failing tracker (A83) leaves a `tracker_error`; no other web row has one.
- **No audit test (AC2).** AC2's "every path writes an event or is documented as only logged" is decided by the table of 5.2 and its reviewer, not by a test. A test that reads the first column of a prose table couples CI to every later tidy of this file, and a map of ids to free-text strings that nothing compares verifies nothing; both were dropped. What a test can decide is the five failures above, and the format of every line (AC1).
- **Registry and store (AC2, AC4, AC5).** `test_switchyard_events.py`: every kind has a level, a `keep` flag and a `show` tuple; `level_of` for the two rules; the migration of a store made before this change (a fixture database with events lacking the columns) gains them and the two indexes, backfills `level` and `task`, and keeps the rows; `failure` never raises when the store is closed and writes the fallback line; the throttle writes one event per `throttle_key` per window with `suppressed`, writes both of two failures that differ only in `what` or in `workflow`, keeps its dict bounded, and starts empty after a new `Store`; a log write that raises (a closed stderr) does not raise out of `Store.event` or `Store.failure`; `seen` marks and `unseen_errors`; `Store.event` of an unknown kind still raises `StoreError`; `Store.event` of a warn or error event writes the mirrored log line with `run=`, `task=` and `wf=` from `data["workflow"]`.
- **CLI (AC4).** `test_switchyard_records.py`: `main(["events", ...])` against a store with a known mix of events: each filter alone and together (`--run` full and prefix, `--task`, `--kind` repeated, `--since` in each form and a bad one exiting 2, `--errors`, `--limit`), the exact text of a line, `--json` parsed back to the same ids and messages as the text mode, a missing store exiting 1 without creating the file, the server not running (no listener on the port). `main(["runs", ...])` with five runs: an ended one with its directory, an ended one without, a waiting one with its directory, a running one with its directory and a running one that has none yet: the `logs` column (path and size, `removed`, path and size, path and size, `none`), the `worktree` column, `--outcome`, and the JSON keys.
- **Page and API (AC5).** `test_switchyard_web.py` extended: `GET /api/eventlog` with each filter returns the rows `records.query` returns; `POST /api/eventlog/seen` is refused from the MCP origin, writes the owner action, and the count in `state.events` drops; an error event appears in `state.events` and is gone after the mark; the served `index.html` and `js/events.js` (the page's script is one module for each part) contain the Events button, the drawer and the route string (a presence check, like `test_static_from_fixed_map`, `test_switchyard_web.py:74`). What the page looks like is checked by the owner (section 7).
- **Retention (AC6).** `test_switchyard_retention.py` with a fake clock: a run ended 31 days ago with files loses its directory and keeps its run, stage, score and event rows; a run ended 29 days ago keeps its files; a run with no `ended_at` and a run in `Runner.active` never lose theirs even when started 100 days ago; a symlink named like a run directory is not followed; `run_files_days = 0` removes nothing; events of a `keep = false` kind older than the limit go (error or not, seen or not) and `keep` kinds stay; the `retention` event and its INFO line are written with the counts and run ids, and neither when nothing went; `[retention]` parsing (bounds, a bool, an unknown key), and its presence in the Settings overlay as a free (unguarded) setting.
- **Secrets (AC8).** In `test_switchyard_logs.py`: a fake tracker declares `secrets = ["FAKE_TRACKER_TOKEN"]`; the test sets `FAKE_TRACKER_TOKEN` in the environment to a random 24-character value, and also stores a second fake one through `credentials.write`; it runs a failing tracker call, a refused dispatch, a failing push, a stage with a fake `claude` that prints its whole environment, and a settings save; then reads every line captured from stderr, every event row (all columns), every file under `state_dir` except `credentials.json` and the SQLite file's bytes, and asserts neither value appears. A second assertion proves the scrubber is what stops it: the same test with `set_secrets` unset fails on the tracker error line, so the test cannot pass vacuously. A third: a value stored through the credentials route is scrubbed in the very next line (`forget_secrets`). `tests/test_switchyard_credentials.py` keeps passing with `scrub` rewritten on `scrub_values`.
- **Doctor (AC7).** `test_switchyard_install.py` extended: the lines for the log destination (each `kind`, with a real regular file, a FIFO and a tty stand-in; a file with no known path), the warning for a file over `log_max_mb`, ok under it and with 0, the oldest kept run and the unseen error count.

Test runs during development are the named files only, not the whole suite; CI runs `python3 -m unittest discover -s tests` on the pull request.

## 7. Acceptance criteria and how each is checked

Task criteria AC1 to AC10, each with the command or observation that decides it. `python3 -m unittest <module>` runs one file. A run that builds a piece cannot start an interpreter (CLAUDE.md), so it cannot run these commands: the criteria in the plan are the ones its pull request's CI decides, and what needs a browser is the owner's (below).

| AC | Check |
|---|---|
| AC1 | `python3 -m unittest tests.test_switchyard_logs` passes; `grep -rn "file=sys.stderr" switchyard/` lists only the foreground commands and adapters of the allow-list. |
| AC2 | Section 5.2 has a row for every site and 5.1 accounts for every file (read by the reviewer; no test reads the table, section 6); `python3 -m unittest tests.test_switchyard_runner tests.test_switchyard_workflow` passes with the five named failures (A20, A22, A38, A60, A61) leaving their event. |
| AC3 | The two background tests, in `tests.test_switchyard_collector` and `tests.test_switchyard_scheduler`, pass; owner check 2 below shows a scratch collector with a failing tracker in the header and in Needs you. |
| AC4 | `python3 -m unittest tests.test_switchyard_records` passes; by hand, with the server stopped, `python3 -m switchyard events --errors --since 7d` and `python3 -m switchyard runs --json` print and exit 0. |
| AC5 | `python3 -m unittest tests.test_switchyard_web` passes (the API, the mark, the count); owner checks 1 to 4 show the Events button, a row's run link and the error in Needs you until Mark seen. |
| AC6 | `python3 -m unittest tests.test_switchyard_retention tests.test_switchyard_install` passes; Settings shows `retention` with no confirmation on save. Run files and events: a limit the owner sets, a sweep that removes, and the removal is an event. Defaults 30 days, 180 days, 50 MB are decided in 4.4 with their reasons (Q1, Q2 are the owner's to change). **The server's log, when it is a file: the limit `log_max_mb` is the owner's and is checked (`doctor` warns over it, tested), but it is not enforced: Switchyard does not remove or trim a file it did not create (owner's review, point 3; trimming a live file is unverified and can lose lines).** Under the service journald keeps and limits the log. This is the one place AC6 is met as "a limit the owner can set, with a defined warning", not "a removal"; the enforcing alternative is Q3. |
| AC7 | `python3 -m switchyard doctor` prints the log destination and size, the oldest run whose files are kept, and the unseen error count (a scratch state with 2 unseen errors prints `2`) and warns for a log file over `log_max_mb`; `tests.test_switchyard_install` passes. |
| AC8 | The secrets test of section 6 passes. |
| AC9 | Automated half: `python3 -m unittest tests.test_switchyard_events.AgreementTest`, which builds a mix of failures on a `Collector` and a `Store` and asserts that the `state.errors` sources, `records.query` rows, `GET /api/eventlog?errors=1` and the CLI's `--json` hold the same ids and messages. The browser half and the screenshot are manual steps for the owner (below); AC9 as a whole is not a criterion a run can meet, and no piece's criteria claim it. |
| AC10 | `grep -n "^## 16" docs/designs/switchyard.md` finds the section on logging, events, the views and retention; `grep -n -i "observab" README.md` finds the lifecycle mention; `grep -n "SWYD-33" CHANGELOG.md` finds an entry under "Unreleased". Each piece adds its own part (section 11). |

**Owner checks: manual steps for the owner, not a criterion a run can meet (a run has no interpreter and no browser).** The pull request of S7 lists these steps under "Owner checks" as not done; the owner does them and puts the screenshot in the pull request. The owner starts a scratch server (a scratch config and state directory, a tracker command that exits 1, a `gh` that exits 1, one refused dispatch, one failed run) and, with the cached Chromium and `playwright-core` as in the owner's browser-verification note:

1. The header lists the failing sources and the Events button shows the unseen count.
2. The Needs-you panel shows one line per unseen `source_error`, and Mark seen removes it.
3. The Events drawer with errors only lists a `source_error` per failing source with the same text as the header, and a row with a run opens that run's drawer.
4. `python3 -m switchyard events --errors --json` lists the same ids as the drawer.
5. The drawer at 1440x900, 800 and 500 px with 50 and with 500 rows, and no page scroll with the drawer closed. The screenshot of the page with the Events view open goes in the pull request.

## 8. What this does not do

- It does not update or restart the program, and `[retention]` takes effect at the next restart like every setting except `usage.ceiling_pct` and `usage.max_age_s` (S§6.1).
- It does not ship logs anywhere, add metrics or alerts, or make any network call.
- It does not open, rotate or trim a log file, and it does not trim a journal (journald's own limits apply); for a log that is a file it only warns when the file passes `log_max_mb` (O2). It does not give the other writers of stderr a source: `githost.py`, `term.py` and `approvals.py` have no log line of their own (4.1).
- It does not recognise a secret it was not told about: scrubbing covers the declared tracker secrets and the server token. A value in an agent's output that is a secret of the owner's (not declared) is not detected; agents are not given the declared ones (S§7.2). The unredacted review text posted on a pull request (`docs/unverified.md`, "Known gaps") is unchanged.
- It does not remove worktrees, orphan `logs/<id>` directories whose run row is gone, the SQLite file's free pages, or any row but `keep = false` events older than `events_days` (4.4).
- A refusal that comes before the tracker read (unknown project, failed read) has only the ref the caller gave in its `task` column, so `--task <key>` misses it and `--task <ref>` finds it (4.2).
- It does not add an MCP tool for events or a search over run output.
- It does not change what a stage or a review decides; the outcomes of runs stay as they are. The only behaviour changes outside observability are the corrected event kind for git failures (A38, A42, A43, A52, A15), the `error` key in `stage_ended`, and the log format.
- `term.py`'s PTY and socket handling keeps its own lines (A85); it is not restructured.

## 9. Not verified yet

Each piece adds the rows of its own to `docs/unverified.md` (the piece is in the first column), each with what settles it.

| Piece | Not checked | What settles it |
|---|---|---|
| S10 | `JOURNAL_STREAM` equals `st_dev:st_ino` of descriptor 2 under the user service (systemd.exec(5); not read in this session) | Read the manual page on the host, then `systemctl --user` start the service and run `doctor` |
| S10 | `os.readlink("/proc/self/fd/2")` gives the redirected file's path on WSL | A hand-started server with `>> file`; `doctor` prints that path |
| S2 | `runs.task_snapshot` holds a `key` member for every stored run (the `task` backfill) | Open a copy of the real store and count rows where `json_extract(task_snapshot, '$.key')` is null |
| S8 | Size of a run's `logs/<id>` directory and of the events table over a month (the defaults are decided in 4.4 without it; this only says whether to change them) | `switchyard runs --json` and the sizes after a week of real runs; then Q1, Q2 |
| S7 | The Events view at 1440x900, 800 and 500 px, with 50 and with 500 rows | Playwright screenshots, as the page's other views are checked (owner check 5) |

## 10. Questions for the owner

Each has the author's recommendation, which the plan uses until the owner says otherwise.

1. **How long to keep run files (`run_files_days`).** The scheduler already stops counting a run as awaiting review after 30 days (`scheduler.py:21`). *Recommendation: 30.* Shorter (14) saves disk and loses the agent stream of a run you review late; longer (90) keeps more than any view shows. The default is decided in 4.4; the size of the files is not measured yet (section 9) and only says whether to move it.
2. **How long to keep diagnostic events (`events_days`).** Kept for ever whatever it says: the `keep` kinds (run, audit, owner and workflow events). An error older than this is deleted, seen or not. *Recommendation: 180.* The rows are small; the number is mostly the horizon for "when did this start failing".
3. **A server log that is a file.** Only a hand-started server with output redirected to a file has this; under systemd journald decides. *Recommendation: the limit `log_max_mb` (default 50) with a `doctor` warning over it, and Switchyard never touches the file.* It is a limit the owner sets, but it does not enforce. The alternative that enforces is a `[logging] file` setting that Switchyard opens and rotates itself (`server.log`, `server.log.1`) at `log_max_mb`; it is more code and a new setting, and not needed if the service is the usual way to run it. Say if AC6 must be an enforcement for the file.
4. **Events view as a drawer or a panel.** *Recommendation: a drawer.* The page does not scroll at 1440x900 (S§8) and the three columns are full; Settings, Set up and designs are already drawers. A panel would be always visible and shorten another column.
5. **How many error events Needs you shows.** *Recommendation: 5, newest first, with "N more" opening the Events view.* A burst of failures should not push a waiting run off the screen.
6. **Whether a failed run is an "error" for the errors-only filter.** A failed run already has its card in Needs you; its cause usually has its own error event. *Recommendation: no*: `run_ended` with `failed` is a warning, visible without the filter.
7. **Order and size of the CLI.** *Recommendation: newest first, 50 events and 20 runs by default,* so the CLI agrees with the page.

## 11. Implementation plan

Ten pieces (S1 to S10, in the block below), each one run and one pull request; no piece has more than three dependencies and the longest chain is S1, S2, S5, S10. There is no last piece for documentation: every piece writes its own part of section 16 of `docs/designs/switchyard.md` (S1 creates the section), its own CHANGELOG line under "Unreleased" and its own rows of `docs/unverified.md` (section 9 names which piece owns which row); S1 adds the README lifecycle mention. The old doctor piece (S9) is now part of S8, which owns the retention limits doctor reports on, and S9 is the web-routes piece cut out of the old S10 so that S10 holds only `serve` and the handler. Rows of 5.2 by piece: A1 to A5 and A12 to A18 S5; A19 to A51 S3; A52 to A71 and A89 S4; A6 to A11 (A9 only), A79, A80, A82 to A86, A88 and A92 S9; A72 and A75 S1; A77 and A87 S10; every other row is unchanged or log-only as the table says and has no piece. The sources of 4.1 and their call-site tests: S1 four, S3 one, S4 one, S8 one, S10 one. S5 and S10 both edit `serve`, so S10 depends on S5; S9 and S10 both edit `web.py`, so S10 depends on S9. The test of each piece fails without its change. Criteria name the test files of the piece and of the modules it edits, not the whole suite: CI runs that. The browser checks and the screenshot of AC9 are the owner's (section 7), not a criterion of any piece; S7 lists them in its pull request description.

```switchyard-plan
[
 {"id": "S1", "title": "One log function: format, sources, scrubbing, and the collector, scheduler, tracker and store lines", "brief": "Add switchyard/logs.py (sections 4.1 of docs/designs/observability.md): the closed SOURCES tuple, logs.logger(name), the line format with date, time, zone, level, source and the run, wf and task context, one-line messages, set_secrets and forget_secrets with the 5 second cache. In credentials.py add scrub_values(text, values) and rewrite scrub on top of it with unchanged behaviour. Replace the direct stderr writes of collector.py:27, scheduler.py:29, tracker.py:21 and :44, and store.py:227 by loggers (source collector, scheduler, tracker, store; task= where the tracker request carries a ref). Rows A72 and A75 of section 5.2. The log function never raises and never calls the store (section 4.1). Web and serve are S10. Create section 16 of docs/designs/switchyard.md with the logging part, add the README lifecycle mention of observability of Switchyard itself and the CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_logs passes: every captured line matches the regular expression of section 4.1 for each of the 8 sources of SOURCES, with and without context, and for a message with newlines, control characters and 5000 characters", "the same test file captures one line from a real call site in each of collector, scheduler, tracker and store and matches the regular expression", "the same test file: with set_secrets given a provider returning a 24 character value, a logged message holding the value shows *** and not the value, and the same call without set_secrets leaves it (so the test is not vacuous); after forget_secrets a new provider value is used on the next line", "python3 -m unittest tests.test_switchyard_credentials passes with scrub rewritten on scrub_values, and a new case checks scrub_values directly (short values left alone, the longest form first)", "python3 -m unittest tests.test_switchyard_collector tests.test_switchyard_scheduler tests.test_switchyard_stdlib passes", "the same test file: a logger call with sys.stderr closed, and one whose secrets provider raises, return without raising; logs.logger('githost') raises ValueError", "grep -n '^## 16' docs/designs/switchyard.md finds the new section, grep -n -i 'observab' README.md finds the lifecycle mention, and grep -n 'SWYD-33' CHANGELOG.md finds an Unreleased line for the log format"], "depends_on": []},
 {"id": "S2", "title": "Events: registry, level, task, indexes, failure(), seen marks, query", "brief": "Sections 4.2 and 4.3. Turn EVENT_KINDS into a dict of EventKind(level, keep, show) with the 25 existing kinds and the five new ones (git_error, background_error, source_error, scheduler_paused, retention); add level_of and its two rules; add the level and task columns and the events_run and events_level indexes with a one-time backfill in the open-time migration; Store.event gains task (no level argument: the level is level_of), scrubs data and mirrors warn and error to the log (wf from data['workflow']); add Store.failure(kind, data, run_id, task=, throttle=) with throttle_key and the in-memory throttle of section 4.2 (no key argument) and the never-raises rule, and Store.prune_events as the only deletion; add switchyard/records.py with query, unseen_errors and seen_ids. No call site changes yet. Add the events part of section 16 of docs/designs/switchyard.md, a CHANGELOG line and the task_snapshot row of docs/unverified.md (section 9).", "criteria": ["python3 -m unittest tests.test_switchyard_events passes: every kind has level, keep and show; level_of returns warn for run_ended failed and for a run_audit with a crossing or an *_error key", "a fixture store made before the change opens, gains the columns and the two indexes, keeps every row and has level backfilled and task backfilled where the snapshot has a key (the test asserts the counts)", "Store.failure on a closed store returns False and writes an ERROR line instead of raising; two throttled calls with the same kind, what, run, task and workflow inside 300 s write one event and the next written one has data.suppressed == 1, while two that differ only in what write two; a new Store starts with no held keys; a log write that raises does not make Store.event or Store.failure raise", "records.query returns newest first and each filter (run full and prefix, task, kind, since, errors) alone and combined returns the expected ids", "an owner_action with action seen removes the named error events from unseen_errors and leaves the others", "python3 -m unittest tests.test_switchyard_runs tests.test_switchyard_runner tests.test_switchyard_workflow passes (the modules that write events through Store.event)", "grep -n 'task_snapshot' docs/unverified.md finds the row, and grep -n 'SWYD-33' CHANGELOG.md finds the Unreleased line for the events"], "depends_on": ["S1"]},
 {"id": "S3", "title": "Close the gaps of the run path (rows A19 to A51)", "brief": "Section 5.2 rows A19 to A51 of docs/designs/observability.md: use Store.failure at the sites that write run_error today (A23, A24, A25, A48, A51); git_error at A27, A37, A38, A41, A42, A43, A44, A47 and A50 (changing the misused tracker_error kind at A38, A42, A43), the ticket comment of A44 says the check failed; run_error at A28; the error key in stage_ended (A29); background_error at A21; head_error at A45; a logger line (source runner) for the log-only rows A19, A33 to A35, A46 and A49; Runner.event gains task=, Refused gains an optional key set by the raises of gate_task after the tracker read, and Runner.refuse passes the key, or the ref when there was no read (A22, section 4.2). Behaviour tests only for A20, A22 and A38, added to tests/test_switchyard_runner.py; every other row is the decision of the table and has no test. Add the run-path part of section 16 and a CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_runner passes with a new test: a failing tracker call (a tracker command that exits 1) leaves a tracker_error event (A20)", "the same file: Active.kill_group on a process that has already exited and been reaped logs one INFO line from source runner that matches the regular expression of section 4.1 and raises nothing (the runner's call site for AC1)", "a run whose push fails (a pre-push hook that exits 1) has a git_error event with what 'push or pr create' and the run id, and no tracker_error event for it", "a refused dispatch of an unapproved task (the refusal comes after the tracker read) has a dispatch_refused event with the gate, a run id of None and the task's key in its task column, records.query(task=<key>) returns it, and the mirrored WARN line has task=<key>; a dispatch whose tracker read fails has the ref the test passed in its task column and records.query(task=<ref>) returns it", "a ticket comment for a run whose changed-paths check fails says the check failed, and a git_error event with what 'summary: touched paths' exists (A44)", "python3 -m unittest tests.test_switchyard_runner tests.test_switchyard_runs tests.test_switchyard_design passes"], "depends_on": ["S2"]},
 {"id": "S4", "title": "Close the gaps of workflows, approvals and proposals (rows A52 to A71, A89)", "brief": "Section 5.2 rows A52 to A71 and A89: git_error at the workflow's gh and git reads (A52, A54, A59, A60) with data['workflow'] set (the throttle key is derived by Store.failure(throttle=True), no caller builds one); tracker_error at A55, A66, A70 and A89; the three-way failure kind at create_children (A61); the retry thread reports through Store.failure and the dead Approvals.log parameter is removed (A68); one tracker_error when a mirror reaches MAX_TRIES (A69); on_design_end re-reads the workflow and writes a background_error when the state is not stopped, an INFO line (source workflow) when it is (A58); log lines for the log-only rows A53, A56, A57, A64, A65. Behaviour tests only for A60 and A61, added to tests/test_switchyard_workflow.py, plus the A58 pair below; every other row is the decision of the table and has no test. Add the workflow part of section 16 and a CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_workflow passes with the new tests below", "with git show failing for the design file, Workflows.plan_at and Workflows.document each leave a git_error event with what 'design file read' and data.workflow set; a second failure inside 300 s adds no second event", "an adapter whose create_child exits 1 leaves a tracker_error event whose data has the workflow id, and the workflow stays approved", "on_design_end for a workflow the owner has stopped writes one INFO line from source workflow matching the regular expression of section 4.1 (the workflow's call site for AC1) and no event; for a workflow that is already failed it writes a background_error event with where 'workflow.on_design_end' and the outcome in its data", "python3 -m unittest tests.test_switchyard_approvals tests.test_switchyard_proposals tests.test_switchyard_design tests.test_switchyard_taskview passes"], "depends_on": ["S2"]},
 {"id": "S5", "title": "Close the gaps of the collector and the scheduler (rows A1 to A5, A12 to A18)", "brief": "Section 4.6 and rows A1 to A5 and A12 to A18: Collector.failing, Collector.report and Collector.note with the transition rule, run_source and read_tasks and read_prs reporting through note, Collector.loop catching per round, and the scheduler's unreadable state file, duty errors, dispatch errors and the pause as events (A12 to A17). serve sets Collector.report to lambda kind, data: store.failure(kind, data, throttle=True) (this is the only edit of serve by this piece, and S10, which also edits serve, depends on it). Behaviour tests only for A4 and A13, the two AC3 cases, added to tests/test_switchyard_collector.py and tests/test_switchyard_scheduler.py and waiting on the event with a bounded timeout; every other row is the decision of the table and has no test. Add the collector and scheduler part of section 16 and a CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_collector passes with a new test: a source that raises leaves a source_error event within a bounded timeout and Collector.state()['events']['count'] counts it (AC3, A4)", "a collector source that raises every round writes one source_error, an INFO line when it succeeds again and no event for the recovery, and Collector.state()['errors'] and the event carry the same text", "python3 -m unittest tests.test_switchyard_scheduler passes with a new test: after a duty raises in Scheduler.tick the scheduler's next tick still runs, a background_error event with where 'scheduler.<duty>' exists and Collector.state()['events']['count'] counts it (AC3, A13)", "python3 -m unittest tests.test_switchyard_collector tests.test_switchyard_scheduler tests.test_switchyard_sources passes"], "depends_on": ["S1", "S2"]},
 {"id": "S6", "title": "switchyard events and switchyard runs", "brief": "Section 4.7: add the two commands to __main__ with the filters, the WHEN parser, the text and JSON output, the exit codes, and records.runs_listing for the runs table. They open the store without the server and never create it. Add the CLI part of section 16 and a CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_records passes: each filter alone and together, the exact text line, --json equal to the text mode in ids and messages, a bad --since exiting 2, a missing store exiting 1 without creating the file", "a test runs main(['events', '--errors', '--json', '--config', <scratch config>]) with no server listening and parses one JSON object per line", "a test of main(['runs']) with five runs (ended with its directory, ended without, waiting with its directory, running with its directory, running with none yet) checks the logs column as a path with a size, removed, a path with a size, a path with a size, and none, in that order, and the worktree column as the path or gone", "python3 -m unittest tests.test_switchyard_main passes and python3 -m switchyard --help output (read by a test) lists events and runs"], "depends_on": ["S2"]},
 {"id": "S7", "title": "The Events view, the header button and error events in Needs you", "brief": "Section 4.8: GET /api/eventlog, POST /api/eventlog/seen (page only), state.events through Collector.extras, the Events button with the unseen count, the Events drawer with filters, Mark seen, Mark all seen and the run link (newest 200, no Load more), and the Needs-you lines for the 5 newest unseen errors. Static page and web.py changes with tests. Add test_switchyard_events.AgreementTest (a mix of a failing tracker, a failing gh, a refused dispatch and a failed run). Add the page part of section 16, a CHANGELOG line and the Events-view row of docs/unverified.md. List the owner checks of section 7 in the pull request description as manual steps for the owner, not done.", "criteria": ["python3 -m unittest tests.test_switchyard_web passes with the new route tests: each filter equals records.query for the same arguments, the MCP-origin refusal of the seen mark, the count in state.events dropping after a mark, an error event present in state.events until marked", "a web test fetches / and /app.js and finds the Events button id, the drawer function and the /api/eventlog route string", "python3 -m unittest tests.test_switchyard_events.AgreementTest passes: state.errors sources, records.query rows, GET /api/eventlog and the CLI's --json hold the same ids and messages for that mix", "the pull request description has an 'Owner checks' list with the five steps of section 7 of docs/designs/observability.md, each marked not done (UNVERIFIABLE by a run: the owner's browser check and screenshot)"], "depends_on": ["S2", "S5", "S6"]},
 {"id": "S8", "title": "Retention (the setting, the sweep) and doctor's report on the log, the oldest kept run and the unseen errors", "brief": "Sections 4.4 and 4.5. model.Retention (run_files_days, events_days, log_max_mb), config.parse_retention, SECTIONS and FREE_TOP entries, switchyard/retention.py with SweepResult and sweep (run files, then events by the one rule), the scheduler duty that runs it at start and hourly and reports a raised step as a background_error, the retention event and its INFO line (source retention), and Store.prune_events use. The log file is not swept. Add a logs check to doctor.results (the page's checks show it): the destination kind, path and size read from state_dir/log-destination.json (which S10 writes; tests write it by hand), a warning when the log is a file over retention.log_max_mb (ok under it or with 0), the oldest run whose files are kept, and the number of unseen error events (warn above 0). Add the retention and doctor part of section 16, a CHANGELOG line and the log-size row of docs/unverified.md.", "criteria": ["python3 -m unittest tests.test_switchyard_retention passes: a run ended 31 days ago loses logs/<id> and keeps its run, stage, score and event rows; a run ended 29 days ago, an unended run and a run in Runner.active keep their files", "a keep=true event kind older than events_days survives the sweep, and a keep=false event older than it is deleted whether it is an error, seen or not", "a sweep that removed anything writes exactly one retention event (level info) whose data has run_files (a count), run_ids and events, and one INFO line from source retention matching the regular expression of section 4.1 (the retention call site for AC1); one that removed nothing writes neither", "a Settings save that changes retention.run_files_days or retention.log_max_mb needs no confirmation (the test calls settings.plan and finds guarded empty), and a bool or a negative value is a ConfigError naming the key", "python3 -m unittest tests.test_switchyard_install passes with new doctor cases: a file destination over log_max_mb is a warning that names the size and the limit, the same file under it or with log_max_mb = 0 is ok, a journal destination says journald keeps it, a tty and a FIFO are named, a file with no known path prints the kind and says the path is not known", "a scratch state with 2 unseen error events and 1 seen prints '2' as the unseen count and the check is warn, with none it is ok; a scratch state whose oldest runs lost their files prints the oldest run whose directory still exists; the doctor entry point on a state with only warnings returns exit code 0", "python3 -m unittest tests.test_switchyard_config tests.test_switchyard_settings tests.test_switchyard_scheduler passes", "grep -n 'logs/<id>' docs/unverified.md finds the size row"], "depends_on": ["S2", "S5"]},
 {"id": "S9", "title": "Close the gaps of the web routes and the other callers (rows A6 to A11, A79, A80, A82 to A86, A88, A92)", "brief": "Section 5.2, only the rows that change code; the others of A6 to A11 and A77 to A97 stay as the table says and need no edit. Web routes (routes only; the handler and serve are S10): background_error at the settings and credentials writes (A79), git_error at set hooks (A80), run_error at claude stop, Ask and claude logs (A82, A84, A86), tracker_error at the task drawer, closed-tasks and task-view reads (A83) with Store.failure(throttle=True) so no caller builds a key. The selftest thread's failure as a background_error (A88, preflight.py:171). The WARN line at credentials.py:143 (A92). The throttled WARN of session_activity (A9, claude.py:315). A successful credentials or overlay write calls logs.forget_secrets() (S1 defines it; it is a no-op until S10's serve calls set_secrets). One behaviour test only, for the class: the task drawer route with a failing tracker command (A83) leaves a tracker_error event; no other row of this piece has a test. Add the web-routes part of section 16 and a CHANGELOG line.", "criteria": ["python3 -m unittest tests.test_switchyard_web passes with a new test: GET of the task drawer route with a tracker command that exits 1 answers 502 and leaves a tracker_error event with what 'task view' and the task in its task column, and a second identical request inside 300 s leaves no second event", "python3 -m unittest tests.test_switchyard_activity tests.test_switchyard_credentials tests.test_switchyard_preflight tests.test_switchyard_ask_mcp passes", "grep -n 'failure(' switchyard/web.py lists a call at each of the routes of A79, A80, A82, A83, A84 and A86, and grep -n 'failure(' switchyard/preflight.py lists the selftest thread's (A88)"], "depends_on": ["S2"]},
 {"id": "S10", "title": "Serve and the handler: the web lines, the destination file, the hooks, the scan and the secrets test (rows A77 and A87)", "brief": "Sections 4.1, 4.5 and 4.6. Every edit of serve that S5 and S9 do not make is here, which is why this piece depends on both. Override Handler.log_message to call logs.logger('web') with WARN for a status of 400 or more; turn Server.handle_error (type and file:line only, as today) and the stopped line into logger calls and report it as background_error where 'request'; add logs.destination() and have serve write state_dir/log-destination.json with credentials.write_private; call logs.set_secrets in serve (S9 already calls logs.forget_secrets after a successful credentials or overlay write); logs.install_hooks for threading.excepthook and sys.excepthook, called by serve. Rows A77 (a WARN line for 401 and 403, nothing else) and A87 of section 5.2; the other web rows are S9 or stay as the table says. Add the ast scan test that fails on print(..., file=sys.stderr) or sys.stderr.write outside the allow-list (the foreground commands, the adapters and mcp.py) and on a logger name not in SOURCES. Add the secrets test of section 6 (AC8). Add the web and destination part of section 16, a CHANGELOG line and the two JOURNAL_STREAM and /proc rows of docs/unverified.md.", "criteria": ["python3 -m unittest tests.test_switchyard_logs passes with new cases: Handler.log_message and Server.handle_error through a test server produce lines matching the section 4.1 expression, a 401 response is a WARN line, and handle_error's line holds the exception type and file:line and not its message", "the scan test in tests/test_switchyard_logs.py passes and fails when a print(..., file=sys.stderr) is added to switchyard/store.py", "a test starts serve in-process with descriptor 2 redirected to a regular file opened for append and reads state_dir/log-destination.json: kind file, the path, the pid; with a pipe it says kind pipe", "the secrets test (AC8) passes: with a fake tracker secret set in the environment and a second stored through credentials.write, a failing tracker call, a refused dispatch, a failing push, and a settings save leave neither value in any captured log line, any event row or any file under state_dir except credentials.json; the same test with set_secrets unset fails on the tracker error line; a value saved through the credentials route is scrubbed from the next line", "a thread started with an exception nobody catches leaves a background_error event and an ERROR line", "python3 -m unittest tests.test_switchyard_web tests.test_switchyard_main passes", "grep -n 'JOURNAL_STREAM' docs/unverified.md finds the row"], "depends_on": ["S1", "S5", "S9"]}
]
```
