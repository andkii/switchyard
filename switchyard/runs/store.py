"""The store (design switchyard.md section 6.4): runs, stages and events in one sqlite file under state_dir.

Nothing here copies what a source of truth owns (D5): the tracker owns the task, the git host the PR. A run keeps
only what it needs to be audited: the task as the agents were told it, the branch, and what each stage did.
"""
import json
import contextlib
import sqlite3
import threading
import time
import uuid
from typing import Any
from dataclasses import dataclass

from ..core import credentials, logs

LOG = logs.logger("store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id            TEXT PRIMARY KEY,
  project       TEXT NOT NULL,
  task_ref      TEXT NOT NULL,
  task_snapshot TEXT NOT NULL,
  author        TEXT NOT NULL,
  worktree      TEXT NOT NULL,
  branch        TEXT NOT NULL,
  base_commit   TEXT NOT NULL,
  started_at    INTEGER NOT NULL,
  ended_at      INTEGER,
  outcome       TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs(project, task_ref) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS run_steps (
  run_id   TEXT NOT NULL REFERENCES runs(id),
  step     TEXT NOT NULL,
  begun_at INTEGER NOT NULL,
  done_at  INTEGER,
  data     TEXT,
  PRIMARY KEY (run_id, step)
);
CREATE TABLE IF NOT EXISTS test_runs (
  run_id       TEXT NOT NULL REFERENCES runs(id),
  after_seq    INTEGER NOT NULL,
  command      TEXT NOT NULL,
  status       TEXT NOT NULL,
  started_at   INTEGER,
  ended_at     INTEGER,
  exit_code    INTEGER,
  sandbox      TEXT NOT NULL,
  output       TEXT,
  output_bytes INTEGER,
  detail       TEXT,
  PRIMARY KEY (run_id, after_seq)
);
CREATE TABLE IF NOT EXISTS stages (
  run_id      TEXT NOT NULL REFERENCES runs(id),
  seq         INTEGER NOT NULL,
  name        TEXT NOT NULL,
  agent       TEXT NOT NULL,
  session_id  TEXT,
  status      TEXT NOT NULL,
  started_at  INTEGER,
  ended_at    INTEGER,
  turns       INTEGER,
  exit_code   INTEGER,
  output      TEXT,
  cli_version TEXT,
  model        TEXT,
  effort       TEXT,
  model_seen   TEXT,
  model_reason TEXT,
  plugins      TEXT,
  PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS events (
  id     INTEGER PRIMARY KEY,
  at     INTEGER NOT NULL,
  run_id TEXT,
  kind   TEXT NOT NULL,
  data   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_errors (
  source TEXT PRIMARY KEY,
  error  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
  project  TEXT NOT NULL,
  task_ref TEXT NOT NULL,
  state    TEXT NOT NULL,
  by       TEXT NOT NULL,
  at       INTEGER NOT NULL,
  run_id   TEXT,
  rule     TEXT,
  mirror   TEXT NOT NULL,
  version  INTEGER NOT NULL,
  tries    INTEGER NOT NULL DEFAULT 0,
  next_try INTEGER NOT NULL DEFAULT 0,
  digest   TEXT,
  PRIMARY KEY (project, task_ref)
);
CREATE TABLE IF NOT EXISTS refusal_comments (
  project  TEXT NOT NULL,
  task_ref TEXT NOT NULL,
  reason   TEXT NOT NULL,
  PRIMARY KEY (project, task_ref, reason)
);
CREATE TABLE IF NOT EXISTS assistant_tasks (
  project  TEXT NOT NULL,
  task_ref TEXT NOT NULL,
  at       INTEGER NOT NULL,
  PRIMARY KEY (project, task_ref)
);
CREATE TABLE IF NOT EXISTS proposals (
  id         TEXT PRIMARY KEY,
  run_id     TEXT NOT NULL REFERENCES runs(id),
  seq        INTEGER NOT NULL,
  title      TEXT NOT NULL,
  kind       TEXT NOT NULL,
  brief      TEXT NOT NULL,
  criteria   TEXT NOT NULL,
  status     TEXT NOT NULL,
  task_ref   TEXT,
  created_at INTEGER NOT NULL,
  UNIQUE (run_id, seq)
);
CREATE TABLE IF NOT EXISTS workflows (
  id            TEXT PRIMARY KEY,
  project       TEXT NOT NULL,
  task_ref      TEXT NOT NULL,
  kind          TEXT NOT NULL,
  state         TEXT NOT NULL,
  design_path   TEXT,
  design_branch TEXT,
  design_pr     INTEGER,
  approved_sha  TEXT,
  revisions     INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  ended_at      INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_workflow ON workflows(project, task_ref) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS transitions (
  id          INTEGER PRIMARY KEY,
  workflow_id TEXT NOT NULL REFERENCES workflows(id),
  at          INTEGER NOT NULL,
  from_state  TEXT,
  to_state    TEXT NOT NULL,
  actor       TEXT NOT NULL,
  reason      TEXT NOT NULL,
  run_id      TEXT
);
CREATE TABLE IF NOT EXISTS children (
  workflow_id TEXT NOT NULL REFERENCES workflows(id),
  plan_id     TEXT NOT NULL,
  task_ref    TEXT,
  task_key    TEXT,
  depends_on  TEXT NOT NULL,
  entry_hash  TEXT NOT NULL,
  dropped_at  INTEGER,
  PRIMARY KEY (workflow_id, plan_id)
);
CREATE TABLE IF NOT EXISTS scores (
  run_id    TEXT NOT NULL,
  seq       INTEGER NOT NULL,
  rubric    TEXT NOT NULL,
  dimension TEXT NOT NULL,
  value     INTEGER NOT NULL CHECK (value BETWEEN 1 AND 10),
  reason    TEXT NOT NULL,
  PRIMARY KEY (run_id, seq, dimension),
  FOREIGN KEY (run_id, seq) REFERENCES stages(run_id, seq)
);
"""
OUTCOMES = ("review_ready", "checks_failed", "capped", "failed", "stopped", "design_change")
PR_OUTCOMES = ("review_ready", "checks_failed", "capped")        # a run with commits that ends so is pushed and gets a pull request (docs/designs/usage-limit.md U9, U11)
APPROVAL_STATES = ("approved", "withdrawn")
APPROVAL_BY = ("owner", "policy", "assistant")
LAPSED_DIGEST = "lapsed"      # the digest of an approval a model's edit lapsed: no text has it (a digest is 64 hex characters)
STATUSES = ("queued", "running", "succeeded", "needs_input", "capped", "failed", "stopped")


@dataclass(frozen=True)
class EventKind:
    level: str          # default level: info, warn or error
    keep: bool          # True: no retention pass deletes it (something reads it back, or it audits an owner decision)
    show: tuple = ()    # data keys joined into the one-line message, in order


EVENT_KINDS: dict[str, EventKind] = {          # observability.md 4.2
    "dispatch_refused": EventKind("warn", False, ("gate", "message")),
    "run_started": EventKind("info", True, ("project", "task_ref", "trigger")),     # the scheduler's 24 h cap counts it
    "stage_started": EventKind("info", False, ("name", "agent")),
    "stage_ended": EventKind("info", False, ("name", "status", "error")),
    "usage": EventKind("info", False, ("agent", "window", "used_pct")),
    "tracker_call": EventKind("info", False, ("what",)),
    "tracker_error": EventKind("error", False, ("what", "project", "error")),
    "owner_action": EventKind("info", True, ("action",)),            # the seen marks and `reviewed_runs` read it
    "settings_changed": EventKind("info", True, ("what", "name", "paths")),
    "pr_created": EventKind("info", True, ("url",)),                 # the backlog gate reads it
    "run_summary": EventKind("info", True),                          # the run drawer reads it
    "action_proposed": EventKind("info", True),
    "action_confirmed": EventKind("info", True),
    "action_cancelled": EventKind("info", True),
    "action_expired": EventKind("info", True),
    "guard_missing": EventKind("error", True, ("guard_plugin",)),    # a safety signal
    "run_audit": EventKind("info", True, ("reasons",)),              # warn by a rule of level_of; the pilot totals read it
    "run_ended": EventKind("info", True, ("outcome",)),              # warn by a rule of level_of
    "run_error": EventKind("error", False, ("what", "error")),
    "proposals_created": EventKind("info", False),
    "proposals_invalid": EventKind("warn", False),
    "proposal_approved": EventKind("info", True),
    "proposal_dismissed": EventKind("info", True),
    "task_rearmed": EventKind("info", True, ("run",)),               # the loop guard reads it
    "pr_closed": EventKind("info", True, ("state",)),                # the observer and Mark done read it
    "run_resumed": EventKind("info", True, ("stage",)),              # the run drawer counts them
    "orphan_killed": EventKind("warn", False, ("seq", "pid", "gone")),       # Switchyard killed a process by itself
    "stage_finalised_from_log": EventKind("info", False, ("name", "status")),
    "stage_interrupted": EventKind("warn", False, ("name",)),        # its process died with the server
    "stage_limited": EventKind("warn", True, ("name", "agent", "window", "until")),      # the usage gate reads it (usage-limit.md U2, U3)
    "limit_wait": EventKind("info", True, ("agent", "window", "until")),     # the ticket was told of a wait: once per wait, also after a restart (usage-limit.md U7)
    "tests_ended": EventKind("info", False, ("status", "exit_code")),
    "tests_skipped": EventKind("info", False, ("reason",)),
    "git_error": EventKind("error", False, ("what", "error")),       # a failed `git` or `gh` call
    "background_error": EventKind("error", False, ("where", "error_type", "error")),
    "source_error": EventKind("error", False, ("source", "error")),
    "scheduler_paused": EventKind("warn", True, ("reason",)),
    "retention": EventKind("info", False, ("run_files", "events")),
    "policy_action": EventKind("info", True, ("action", "ref", "reason", "by")),   # done without a click: a project's setting (automation.md), or by="assistant"
}
THROTTLE_S = 300            # Store.failure(throttle=True): one event per key in this many seconds
THROTTLE_KEYS_MAX = 500     # the throttle's dict drops the entries older than THROTTLE_S when it passes this (entries all inside the window stay)
MESSAGE_MAX = 300
EVENT_COLUMNS_ADDED = ("level", "task")
TEST_STATUSES = ("passed", "failed", "timeout", "stopped", "not_started")      # docs/designs/test-step.md section 3.2
STAGE_COLUMNS_ADDED = ("model", "effort", "model_seen", "model_reason", "plugins")      # P2g: not in the first schema
PROPOSAL_STATUSES = ("proposed", "approved", "dismissed")
from ..core.model import WORKFLOW_STATES  # noqa: E402
WORKFLOW_ENDED = ("ready", "stopped", "failed")        # a workflow in one of these has ended (workflow.md 6.3, End)
RUN_PHASES = ("setup", "stages", "waiting", "finishing", "done")         # where a run is (docs/designs/durable-runs.md R1)
RUN_POSITION_COLUMNS = {"phase": "TEXT", "next_stage": "INTEGER", "pending_outcome": "TEXT", "pending_answer": "TEXT"}       # the stored position; a run made before them has neither (null)
STAGE_FIGURE_COLUMNS = {"input_tokens": "INTEGER", "output_tokens": "INTEGER", "cache_write_tokens": "INTEGER", "cache_read_tokens": "INTEGER", "cost_usd": "REAL"}     # the counts and cost of the stage's result line (SWYD-36); old rows have none
STAGE_PROCESS_COLUMNS = ("pid", "pid_started")        # the stage's process and its start time (docs/designs/durable-runs.md R8)
RUN_COLUMNS_ADDED = ("workflow_id", "plan_id",          # P2d: a run made for a workflow, and the plan entry of a child
                     "sent_back_from", "start_commit")  # docs/designs/send-back.md section 3: the run this one goes on from, and the branch's tip at its start


class StoreError(RuntimeError):
    pass


class ActiveRun(StoreError):
    """The claim: the task already has a run that has not ended."""


class Result:
    def __init__(self, rows, rowcount):
        self.rows, self.rowcount = rows, rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class Locked:
    """The one connection behind a lock: every statement, from any thread, runs and is fetched whole under it, so a
    reader never lands inside another thread's transaction half way."""

    def __init__(self, raw, lock):
        self.raw, self.lock = raw, lock

    def execute(self, sql, args=()):
        with self.lock:
            cur = self.raw.execute(sql, args)
            return Result(cur.fetchall() if cur.description else [], cur.rowcount)

    def executescript(self, sql):
        with self.lock:
            self.raw.executescript(sql)

    def close(self):
        with self.lock:             # closing under a running statement crashes the interpreter
            self.raw.close()


def level_of(kind, data):
    """The level of an event: the registry's, except `run_ended` that failed and a `run_audit` that crossed a gate or
    judged on incomplete information (a key ending in `_error`) are `warn` (observability.md 4.2)."""
    entry = EVENT_KINDS.get(kind)
    level = entry.level if entry else "info"
    if kind == "run_ended" and data.get("outcome") == "failed":
        return "warn"
    if kind == "run_audit" and (data.get("crossing") or any(str(key).endswith("_error") for key in data)):
        return "warn"
    return level


def message_of(kind, data):
    """The one-line message of an event: `key=value` over the registry's `show` keys that are present, the kind name when
    there are none, cut at MESSAGE_MAX characters."""
    entry = EVENT_KINDS.get(kind)
    parts = [f"{key}={data[key]}" for key in (entry.show if entry else ()) if key in data]
    text = " ".join(parts) or kind
    return text if len(text) <= MESSAGE_MAX else text[:MESSAGE_MAX]


def scrubbed_message(kind, data):
    """`message_of` for a line no store writes: the data is cleaned of the known secrets before the cut, as `Store.failure` does."""
    return message_of(kind, _scrubbed(data, logs.known_secrets()))


def throttle_key(kind, data, run_id, task):
    """What makes two failures one: the kind, the place (`source`, `where` or `what`), the run, the task, the workflow and the project."""
    return (kind, data.get("source") or data.get("where") or data.get("what"), run_id, task, data.get("workflow"), data.get("project"))


def _scrubbed(value, secrets) -> Any:
    """`value` with every string in it (also inside lists and dicts) cleaned of the known secrets."""
    if isinstance(value, str):
        return credentials.scrub_values(value, secrets)
    if isinstance(value, dict):
        return {key: _scrubbed(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrubbed(item, secrets) for item in value]
    return value


class Store:
    def __init__(self, path, clock=time.time):
        self.clock = clock
        self.on_change = None               # called after any write that changes what the page shows (the collector's `poke`)
        self.changes = 0                    # counts those writes, so a cached view knows it is stale
        self.warned = False
        self.lock = threading.RLock()       # one connection shared by the runner and the web server threads
        self.db = Locked(sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10), self.lock)
        self.db.raw.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA busy_timeout = 10000")
        self.db.executescript(SCHEMA)
        self._held = {}                     # Store.failure's throttle: key -> [last written at, count held back]; empty at every start
        self._held_lock = threading.Lock()  # not the database lock: a held-back event never waits for the database
        self._unlogged = threading.local()  # .lines: the log lines an open transaction of this thread holds back until its commit;
        self._migrate_columns()             # .releases: what gives back the throttle keys its failures took, if it does not commit
        self._migrate_events()

    def _migrate_columns(self):
        """The columns the stages and runs tables have gained, in one transaction: the server and a CLI command may open an older
        store at once, and the second must wait and then read the columns the first one added."""
        with self.transaction():
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(approvals)")}
            if "digest" not in have:            # a row written before it stays null: it does not lapse (workflow.md 5F.1)
                self.db.execute("ALTER TABLE approvals ADD COLUMN digest TEXT")
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(stages)")}
            for column in STAGE_COLUMNS_ADDED:               # a store made before these columns existed gains them (workflow.md 5E.1)
                if column not in have:
                    self.db.execute(f"ALTER TABLE stages ADD COLUMN {column} TEXT")
            for column in STAGE_PROCESS_COLUMNS:
                if column not in have:
                    self.db.execute(f"ALTER TABLE stages ADD COLUMN {column} INTEGER")
            for column, kind in STAGE_FIGURE_COLUMNS.items():
                if column not in have:
                    self.db.execute(f"ALTER TABLE stages ADD COLUMN {column} {kind}")
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(runs)")}
            for column in RUN_COLUMNS_ADDED:
                if column not in have:
                    self.db.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
            for column, kind in RUN_POSITION_COLUMNS.items():
                if column not in have:
                    self.db.execute(f"ALTER TABLE runs ADD COLUMN {column} {kind}")
            # the page's state reads each design's runs, ended designs included
            self.db.execute("CREATE INDEX IF NOT EXISTS runs_workflow ON runs(workflow_id, started_at, id)")

    def _migrate_events(self):
        """The level and task columns, their indexes and the backfill of the rows written before them, in one transaction: a
        start that dies half way leaves the store as it was, and a second process opening it waits. `level` is filled from
        level_of on every row where it is NULL; `task`, only when its column has just been added, from the `key` of the run's
        snapshot where it has one (else it stays NULL)."""
        with self.transaction():
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(events)")}
            added = [column for column in EVENT_COLUMNS_ADDED if column not in have]
            for column in added:
                self.db.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
            self.db.execute("CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS events_level ON events(level, id)")
            for row in self.db.execute("SELECT id, kind, data FROM events WHERE level IS NULL").rows:
                try:
                    data = json.loads(row["data"])
                except ValueError:
                    data = {}
                self.db.execute("UPDATE events SET level = ? WHERE id = ?", (level_of(row["kind"], data if isinstance(data, dict) else {}), row["id"]))
            if "task" in added:
                for run in self.db.execute("SELECT id, task_snapshot FROM runs").rows:
                    key = self._snapshot_key(run["task_snapshot"])
                    if key:
                        self.db.execute("UPDATE events SET task = ? WHERE run_id = ? AND task IS NULL", (key, run["id"]))

    @staticmethod
    def _snapshot_key(snapshot):
        try:
            key = json.loads(snapshot).get("key")
        except (ValueError, TypeError, AttributeError):
            return None
        return key if isinstance(key, str) and key else None

    @contextlib.contextmanager
    def transaction(self):
        """A row and its audit event together or not at all, one writer at a time (other processes wait)."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            self._unlogged.lines = []       # log lines of the events written inside, written after the commit
            self._unlogged.releases = releases = []
            try:
                yield
            except BaseException:
                self._unlogged.lines = None
                self.db.execute("ROLLBACK")
                for release in releases:    # the events are gone, so their keys must not hold the next ones back
                    release()
                raise
            lines, self._unlogged.lines = self._unlogged.lines, None
            try:
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.raw.in_transaction:      # a refused COMMIT leaves it open: no later BEGIN would work, no later write be kept
                    self.db.raw.rollback()
                for release in releases:
                    release()
                raise
        for line in lines:                  # outside the database lock, after the commit
            self._log_event(*line)

    def now(self):
        return int(self.clock())

    def changed(self):
        self.changes += 1
        if self.on_change:
            try:
                self.on_change()
            except Exception as err:        # a page that cannot be told must not fail a write
                if not self.warned:
                    self.warned = True
                    LOG.error(f"telling the page failed: {type(err).__name__}: {err}")

    def close(self):
        self.db.close()

    def start_run(self, run_id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, trigger="owner",
                  workflow_id=None, plan_id=None, start_commit=None, sent_back_from=None, events=(), reused_worktree=False):
        """Insert the run, which is the claim on the task; ActiveRun when the task already has an active one. `start_commit` is the branch's tip
        (`base_commit` when not given). `events` are (kind, data, run id) written in the same transaction as the row, and so is the marker
        `worktree_reused` when the run's worktree is already there (docs/designs/durable-runs.md R4)."""
        try:
            with self.transaction():
                self.db.execute("INSERT INTO runs (id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, started_at, phase)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'setup')",
                                (run_id, project, task_ref, json.dumps(task_snapshot, sort_keys=True), author, worktree, branch,
                                 base_commit, self.now()))
                if workflow_id:
                    self.db.execute("UPDATE runs SET workflow_id = ?, plan_id = ? WHERE id = ?", (workflow_id, plan_id, run_id))
                self.db.execute("UPDATE runs SET start_commit = ?, sent_back_from = ? WHERE id = ?", (start_commit or base_commit, sent_back_from, run_id))
                if reused_worktree:
                    self.db.execute("INSERT INTO run_steps (run_id, step, begun_at) VALUES (?, 'worktree_reused', ?)", (run_id, self.now()))
                self.event("run_started", {"project": project, "task_ref": task_ref, "branch": branch, "trigger": trigger}, run_id)
                for kind, data, of_run in events:
                    self.event(kind, data, of_run)
        except sqlite3.IntegrityError:
            # the claim, not a reused run id or a missing column: the open run of this task is there to be seen
            if self.active_run(project, task_ref):
                raise ActiveRun(f"{project}/{task_ref} already has an active run") from None
            raise

    def set_position(self, run_id, phase, next_stage=None, pending=None, answer=None):
        """Where the run is now: its phase and, in `stages`, the index into its pipeline of the stage to run next (`finishing` keeps the
        index it had). `pending` is (outcome, summary), stored when the run starts to end, so that a restart finishes it as it was going to end.
        `answer` is the prompt the stage at `next_stage` continues its session with (`pending_answer`).
        Called inside the transaction of the fact that moves it, so a restart finds both or neither."""
        if phase not in RUN_PHASES:
            raise StoreError(f"phase must be one of {RUN_PHASES}, not {phase!r}")
        sets, values = ["phase = ?"], [phase]
        if next_stage is not None:
            sets.append("next_stage = ?")
            values.append(next_stage)
        if pending is not None:
            sets.append("pending_outcome = ?")
            values.append(json.dumps({"outcome": pending[0], "summary": pending[1]}, sort_keys=True, default=str))
        if answer is not None:
            sets.append("pending_answer = ?")
            values.append(answer)
        cur = self.db.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ? AND ended_at IS NULL", (*values, run_id))
        if cur.rowcount != 1:
            raise StoreError(f"run {run_id!r} does not exist or has ended")
        self.changed()

    def begin_answer(self, run_id, next_stage, text, events=()):
        """`events`: (kind, data, run id), written in the same transaction when the answer is taken.
        The owner's answer, stored with the run's move from `waiting` back to `stages` (the asking stage's turn again), so that a restart before
        the answer's process has started still has the text. False when the run is not waiting (a run that began waiting before positions were stored has none and counts as waiting: its rows say so)."""
        with self.transaction():
            cur = self.db.execute("UPDATE runs SET phase = 'stages', next_stage = ?, pending_answer = ? WHERE id = ? AND ended_at IS NULL AND (phase = 'waiting' OR phase IS NULL)",
                                  (next_stage, text, run_id))
            if cur.rowcount == 1:
                for kind, data, of_run in events:
                    self.event(kind, data, of_run)
        self.changed()
        return cur.rowcount == 1

    def interrupt_stage(self, run_id, seq, next_stage, output, text):
        """A stage whose process died with the server, to be continued from its session (docs/designs/durable-runs.md R7): its row ends `failed` with `output`
        saying why, and the run goes back to `stages` at that stage with `text` as the prompt of the continuation, as an owner's answer would, in one transaction."""
        with self.transaction():
            self.db.execute("UPDATE stages SET status = 'failed', ended_at = ?, output = ? WHERE run_id = ? AND seq = ? AND status = 'running'", (self.now(), output, run_id, seq))
            cur = self.db.execute("UPDATE runs SET phase = 'stages', next_stage = ?, pending_answer = ? WHERE id = ? AND ended_at IS NULL", (next_stage, text, run_id))
        self.changed()
        return cur.rowcount == 1

    def clear_answer(self, run_id):
        """The process of the answer's stage has started, or the stage or the run ended without one: the text is not needed any more."""
        self.db.execute("UPDATE runs SET pending_answer = NULL WHERE id = ?", (run_id,))
        self.changed()

    def cancel_answer(self, run_id):
        """An answer that cannot be used (the run cannot be resumed): the run waits again, and the owner can answer again."""
        with self.transaction():
            self.db.execute("UPDATE runs SET phase = 'waiting', pending_answer = NULL WHERE id = ? AND ended_at IS NULL", (run_id,))
        self.changed()

    def begin_step(self, run_id, step):
        """Record that a step of the run's end has started; True when it had started before (a repeat after a restart), so a step that talks to
        the tracker can say so."""
        with self.transaction():
            cur = self.db.execute("INSERT OR IGNORE INTO run_steps (run_id, step, begun_at) VALUES (?, ?, ?)", (run_id, step, self.now()))
        return cur.rowcount == 0

    def step_begun(self, run_id, step):
        return self.db.execute("SELECT 1 FROM run_steps WHERE run_id = ? AND step = ?", (run_id, step)).fetchone() is not None

    def done_step(self, run_id, step, data=None):
        """Record that a step is done, with what a later step needs of it (JSON)."""
        with self.transaction():
            self.db.execute("INSERT INTO run_steps (run_id, step, begun_at, done_at, data) VALUES (?, ?, ?, ?, ?)"
                            " ON CONFLICT (run_id, step) DO UPDATE SET done_at = excluded.done_at, data = excluded.data",
                            (run_id, step, self.now(), self.now(), json.dumps(data, sort_keys=True, default=str)))
        self.changed()

    def step_data(self, run_id, step):
        """The data of a done step, or None when it is not done."""
        row = self.db.execute("SELECT done_at, data FROM run_steps WHERE run_id = ? AND step = ?", (run_id, step)).fetchone()
        return json.loads(row["data"]) if row and row["done_at"] is not None and row["data"] is not None else None

    def step_done(self, run_id, step):
        row = self.db.execute("SELECT done_at FROM run_steps WHERE run_id = ? AND step = ?", (run_id, step)).fetchone()
        return bool(row and row["done_at"] is not None)

    def end_run(self, run_id, outcome):
        """Set the outcome once. A run that has ended keeps its first outcome: a second call raises."""
        if outcome not in OUTCOMES:
            raise StoreError(f"outcome must be one of {OUTCOMES}, not {outcome!r}")
        with self.transaction():
            cur = self.db.execute("UPDATE runs SET outcome = ?, ended_at = ?, phase = 'done' WHERE id = ? AND ended_at IS NULL",
                                  (outcome, self.now(), run_id))
            if cur.rowcount != 1:
                raise StoreError(f"run {run_id!r} does not exist or has already ended")
            self.event("run_ended", {"outcome": outcome}, run_id)

    def run(self, run_id):
        row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def require_run(self, run_id):
        """The run row, for a caller that has just made or read it: LookupError when it is not there."""
        row = self.run(run_id)
        if row is None:
            raise LookupError(f"no run {run_id}")
        return row

    def active_run(self, project, task_ref):
        row = self.db.execute("SELECT * FROM runs WHERE project = ? AND task_ref = ? AND ended_at IS NULL",
                              (project, task_ref)).fetchone()
        return dict(row) if row else None

    def runs(self, active_only=False, as_made=False):
        """Oldest first by start time; `as_made`: by the order the rows were written, as in `newest_run`."""
        where = " WHERE ended_at IS NULL" if active_only else ""
        return [dict(r) for r in self.db.execute(f"SELECT * FROM runs{where} ORDER BY {'rowid' if as_made else 'started_at, id'}")]

    def runs_of_branch(self, project, branch):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE project = ? AND branch = ? ORDER BY rowid", (project, branch))]

    def superseded_runs(self):
        """The ids of the runs whose branch has a newer run with a pull request: they wait for the owner no more (docs/designs/send-back.md B8).
        Newer by the order the rows were written, as in `newest_run`."""
        newest, superseded = {}, set()
        for row in self.db.execute("SELECT id, project, branch FROM runs WHERE id IN (SELECT run_id FROM events WHERE kind = 'pr_created') ORDER BY rowid"):
            key = (row["project"], row["branch"])
            if key in newest:
                superseded.add(newest[key])
            newest[key] = row["id"]
        return superseded

    def runs_of_workflow(self, workflow_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE workflow_id = ? ORDER BY started_at, id", (workflow_id,))]

    def runs_of(self, project, task_ref):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE project = ? AND task_ref = ? ORDER BY started_at DESC, id DESC", (project, task_ref))]

    def newest_run(self, project, task_ref):
        """The run of the task that was made last, or None: by the order the rows were written, since two can start in one second and a clock can be set back."""
        row = self.db.execute("SELECT * FROM runs WHERE project = ? AND task_ref = ? ORDER BY rowid DESC LIMIT 1", (project, task_ref)).fetchone()
        return dict(row) if row else None

    def recent_ended(self, limit):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE ended_at IS NOT NULL ORDER BY ended_at DESC, id LIMIT ?", (int(limit),))]

    def add_stage(self, run_id, seq, name, agent, status="queued", session_id=None, model=None, effort=None, model_reason=None,
                  plugins=None):
        if status not in STATUSES:
            raise StoreError(f"status must be one of {STATUSES}, not {status!r}")
        self.db.execute("INSERT INTO stages (run_id, seq, name, agent, session_id, status, model, effort, model_reason, plugins) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, seq, name, agent, session_id, status, model, effort, model_reason, None if plugins is None else json.dumps(plugins, sort_keys=True)))
        self.changed()

    def drop_unstarted_stage(self, run_id, seq):
        """Remove a stage row that never started (`queued`, no start time): the run's stage list then shows only stages that ran.
        True when a row was removed."""
        cur = self.db.execute("DELETE FROM stages WHERE run_id = ? AND seq = ? AND status = 'queued' AND started_at IS NULL", (run_id, seq))
        self.changed()
        return cur.rowcount == 1

    def update_stage(self, run_id, seq, **fields):
        allowed = {"status", "session_id", "started_at", "ended_at", "turns", "exit_code", "output", "cli_version", "model_seen", "pid", "pid_started", *STAGE_FIGURE_COLUMNS}
        if not fields or set(fields) - allowed:
            raise StoreError(f"a stage update sets some of {sorted(allowed)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise StoreError(f"status must be one of {STATUSES}, not {fields['status']!r}")
        cur = self.db.execute(f"UPDATE stages SET {', '.join(k + ' = ?' for k in fields)} WHERE run_id = ? AND seq = ?",
                              (*fields.values(), run_id, seq))
        if cur.rowcount != 1:
            raise StoreError(f"run {run_id!r} has no stage {seq}")
        self.changed()

    def end_test(self, run_id, after_seq, command, status, sandbox, started_at=None, ended_at=None, exit_code=None, output=None, output_bytes=None, detail=None):
        """The record of one test step, written when it has ended and never while it runs, so a server that dies in the middle leaves none and the
        step is run again (docs/designs/test-step.md section 5). A repeat replaces what an earlier start wrote."""
        if status not in TEST_STATUSES:
            raise StoreError(f"a test run's status must be one of {TEST_STATUSES}, not {status!r}")
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO test_runs (run_id, after_seq, command, status, started_at, ended_at, exit_code, sandbox, output, output_bytes, detail)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (run_id, after_seq, json.dumps(list(command)), status, started_at, ended_at, exit_code, sandbox, output, output_bytes, detail))
        self.changed()

    def tests(self, run_id):
        """The test runs of a run, in the order of the stages they followed; `command` is a list again."""
        out = []
        for r in self.db.execute("SELECT * FROM test_runs WHERE run_id = ? ORDER BY after_seq", (run_id,)):
            row = dict(r)
            row["command"] = json.loads(row["command"])
            out.append(row)
        return out

    def stages(self, run_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM stages WHERE run_id = ? ORDER BY seq", (run_id,))]

    def stages_of_session(self, session_id):
        """The stage rows of one agent session (an answer stage goes on in the session of the stage it answers); empty when no stored run has it."""
        return [dict(r) for r in self.db.execute("SELECT * FROM stages WHERE session_id = ? ORDER BY run_id, seq", (session_id,))]

    # --- workflows (workflow.md 6.3, 6.6) ---------------------------------------------------------------------------

    def start_workflow(self, workflow_id, project, task_ref, kind, state="designing", reason="started"):
        """Insert the workflow and its first transition; ActiveRun when the task has a workflow that has not ended."""
        try:
            with self.transaction():
                self.db.execute("INSERT INTO workflows (id, project, task_ref, kind, state, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                (workflow_id, project, task_ref, kind, state, self.now()))
                self.db.execute("INSERT INTO transitions (workflow_id, at, from_state, to_state, actor, reason) VALUES (?, ?, NULL, ?, 'owner', ?)",
                                (workflow_id, self.now(), state, reason))
        except sqlite3.IntegrityError:
            if self.active_workflow(project, task_ref):
                raise ActiveRun(f"{project}/{task_ref} already has an active workflow") from None
            raise
        self.changed()

    def workflow(self, workflow_id):
        row = self.db.execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        return dict(row) if row else None

    def require_workflow(self, workflow_id):
        """The workflow row of a run that names it: LookupError when it is not there."""
        row = self.workflow(workflow_id)
        if row is None:
            raise LookupError(f"no workflow {workflow_id}")
        return row

    def child_by_task(self, project, task_ref):
        """The child row whose tracker item is `task_ref` of `project`, or None: a task that belongs to a workflow's plan."""
        row = self.db.execute("SELECT c.* FROM children c JOIN workflows w ON w.id = c.workflow_id WHERE w.project = ? AND c.task_ref = ?",
                              (project, task_ref)).fetchone()
        return dict(row) if row else None

    def created_by_switchyard(self, project, task_ref):
        """Whether `task_ref` of `project` is a task the store holds as created from a proposal or a design."""
        if self.child_by_task(project, task_ref):
            return True
        return bool(self.db.execute("SELECT 1 FROM proposals p JOIN runs r ON r.id = p.run_id WHERE r.project = ? AND p.task_ref = ?",
                                    (project, task_ref)).rows)

    def active_workflow(self, project, task_ref):
        row = self.db.execute("SELECT * FROM workflows WHERE project = ? AND task_ref = ? AND ended_at IS NULL", (project, task_ref)).fetchone()
        return dict(row) if row else None

    def workflows(self, active_only=False):
        where = " WHERE ended_at IS NULL" if active_only else ""
        return [dict(r) for r in self.db.execute(f"SELECT * FROM workflows{where} ORDER BY created_at, id")]

    def workflows_of(self, project, task_ref):
        return [dict(r) for r in self.db.execute("SELECT * FROM workflows WHERE project = ? AND task_ref = ? ORDER BY created_at DESC, id DESC",
                                                 (project, task_ref))]

    def transition(self, workflow_id, to_state, actor, reason, run_id=None, expect=None, **fields):
        """Move the workflow and write the transition row in one transaction. `expect`: the state(s) it must be in, else StoreError (a
        double click or a racing outcome). `fields` set columns of the workflow in the same step. Entering `ready`, `stopped` or
        `failed` ends it; leaving `failed` (Retry) clears the end, and a StoreError names a task that has another active workflow."""
        row = None
        columns = {"design_path", "design_branch", "design_pr", "approved_sha", "revisions"}
        if to_state not in WORKFLOW_STATES:
            raise StoreError(f"to_state must be one of {WORKFLOW_STATES}, not {to_state!r}")
        if expect is None:
            raise StoreError("a transition names the state it expects: a late outcome must not move a workflow that has moved on")
        if set(fields) - columns:
            raise StoreError(f"cannot set {sorted(set(fields) - columns)} on a workflow")
        if actor not in ("owner", "switchyard"):
            raise StoreError(f"actor must be owner or switchyard, not {actor!r}")
        try:
            with self.transaction():
                row = self.db.execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
                if row is None:
                    raise StoreError(f"no workflow {workflow_id}")
                if row["ended_at"] is not None and row["state"] != "failed":
                    raise StoreError(f"the workflow has ended ({row['state']}); only a failed one can be retried")
                if expect is not None and row["state"] not in ((expect,) if isinstance(expect, str) else tuple(expect)):
                    raise StoreError(f"the workflow is {row['state']}, not {expect}")
                ended = self.now() if to_state in WORKFLOW_ENDED else None
                sets = ["state = ?", "ended_at = ?"] + [f"{k} = ?" for k in fields]
                self.db.execute(f"UPDATE workflows SET {', '.join(sets)} WHERE id = ?", [to_state, ended, *fields.values(), workflow_id])
                self.db.execute("INSERT INTO transitions (workflow_id, at, from_state, to_state, actor, reason, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (workflow_id, self.now(), row["state"], to_state, actor, reason, run_id))
        except sqlite3.IntegrityError as err:
            if row is not None and self.active_workflow(row["project"], row["task_ref"]) not in (None, self.workflow(workflow_id)):
                raise StoreError(f"{row['project']}/{row['task_ref']} already has an active workflow") from None
            raise StoreError(f"the transition was refused by the store: {err}") from None
        self.changed()

    def transitions_of(self, workflow_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM transitions WHERE workflow_id = ? ORDER BY id", (workflow_id,))]

    def add_child(self, workflow_id, plan_id, depends_on, entry_hash):
        """The row that is written before the tracker is asked to create the item (workflow.md 6.5)."""
        if not isinstance(depends_on, (list, tuple)):
            raise StoreError("depends_on is a list of plan ids")
        try:
            with self.transaction():
                self.db.execute("INSERT INTO children (workflow_id, plan_id, depends_on, entry_hash) VALUES (?, ?, ?, ?)",
                                (workflow_id, plan_id, json.dumps(list(depends_on)), entry_hash))
        except sqlite3.IntegrityError:
            raise StoreError(f"{workflow_id} has a child {plan_id} already") from None
        self.changed()

    def set_child(self, workflow_id, plan_id, **fields):
        allowed = {"task_ref", "task_key", "depends_on", "entry_hash", "dropped_at"}
        if set(fields) - allowed:
            raise StoreError(f"cannot set {sorted(set(fields) - allowed)} on a child")
        if not fields:
            raise StoreError("set_child needs a field to set")
        if "depends_on" in fields:
            if not isinstance(fields["depends_on"], (list, tuple)):
                raise StoreError("depends_on is a list of plan ids")
            fields["depends_on"] = json.dumps(list(fields["depends_on"]))
        with self.transaction():
            done = self.db.execute(f"UPDATE children SET {', '.join(f'{k} = ?' for k in fields)} WHERE workflow_id = ? AND plan_id = ?",
                                   [*fields.values(), workflow_id, plan_id])
            if done.rowcount != 1:
                raise StoreError(f"{workflow_id} has no child {plan_id}")
        self.changed()

    def children_of(self, workflow_id):
        return [dict(r, depends_on=json.loads(r["depends_on"])) for r in
                self.db.execute("SELECT * FROM children WHERE workflow_id = ? ORDER BY rowid", (workflow_id,))]

    def add_scores(self, run_id, seq, rubric, scores):
        """The scores of one review stage, all or none. `scores`: [(dimension, value, reason)]."""
        for dimension, value, reason in scores:
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10 or not isinstance(dimension, str) or not str(reason).strip():
                raise StoreError(f"not a score: {(dimension, value, reason)!r}")
        with self.transaction():
            for dimension, value, reason in scores:
                self.db.execute("INSERT INTO scores (run_id, seq, rubric, dimension, value, reason) VALUES (?, ?, ?, ?, ?, ?)",
                                (run_id, seq, rubric, dimension, value, reason))
        self.changed()

    def scores_of(self, run_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM scores WHERE run_id = ? ORDER BY seq, rowid", (run_id,))]

    def event(self, kind, data, run_id=None, *, task=None):
        """Append to the record of what Switchyard did; nothing updates a row and only `prune_events` deletes one.
        The level is `level_of(kind, data)`. `task`: the value given, else the key of the run's task, else NULL. `data` is scrubbed of
        the known secrets, and a warn or error event is also written to the log (source store, with run, task and the workflow of
        `data["workflow"]`), so a writer needs one call."""
        self._write_event(kind, data, run_id, task, mirror=True)

    def _write_event(self, kind, data, run_id, task, mirror):
        if kind not in EVENT_KINDS:
            raise StoreError(f"event kind must be one of {tuple(EVENT_KINDS)}, not {kind!r}")
        secrets = logs.known_secrets()
        data = _scrubbed(data, secrets)
        level = level_of(kind, data)
        if task is None and run_id is not None:
            task = self._run_task(run_id)
        task = _scrubbed(task, secrets)     # a ref the caller gave can be anything the caller typed
        self.db.execute("INSERT INTO events (at, run_id, kind, data, level, task) VALUES (?, ?, ?, ?, ?, ?)",
                        (self.now(), run_id, kind, json.dumps(data, sort_keys=True), level, task))
        if kind != "usage":                 # a usage reading changes nothing the run views show
            self.changed()
        if mirror and level != "info":      # the log never calls the store, so it cannot come back here
            if getattr(self._unlogged, "lines", None) is not None:
                self._unlogged.lines.append((kind, data, run_id, task, level))      # inside a transaction: after its commit
            else:
                self._log_event(kind, data, run_id, task, level)

    def _run_task(self, run_id):
        """The key of the run's task, or None."""
        row = self.db.execute("SELECT task_snapshot FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._snapshot_key(row["task_snapshot"]) if row else None

    @staticmethod
    def _log_event(kind, data, run_id, task, level):
        try:
            write = LOG.error if level == "error" else LOG.warn
            workflow = data.get("workflow")
            write(f"{kind}: {message_of(kind, data)}", run=run_id, task=task, wf=workflow if isinstance(workflow, str) else None)
        except Exception:                   # the log must not fail the write it reports
            pass

    def failure(self, kind, data, run_id=None, *, task=None, throttle=False):
        """Log a failure and keep it as an event; never raises. True when an event was written.
        The log line (ERROR, WARN when `level_of` says warn) is written every time. With `throttle`, an event whose key
        (`throttle_key`) was written less than THROTTLE_S seconds ago is held back and counted, and the next one written carries
        the count in `data["suppressed"]`. When the store cannot take the event, a line says so. Inside a transaction that does
        not commit the event is gone, and its key is given back with the count, as after a failed write."""
        shown = task                        # the task of the log lines: the one given, else the run's
        try:
            data = _scrubbed(data, logs.known_secrets())    # before the log line: message_of cuts, and half a secret is not recognised
            level = level_of(kind, data)
            if shown is None and run_id is not None:
                try:
                    shown = self._run_task(run_id)
                except Exception:           # a store that cannot be read must not cost the log line
                    pass
            self._log_event(kind, data, run_id, shown, "warn" if level == "warn" else "error")
            key = throttle_key(kind, data, run_id, task)
            now, previous, suppressed = self.clock(), None, 0
            if throttle:
                with self._held_lock:
                    if self._hold_back(key, now):
                        return False
                    previous = self._held.get(key)
                    suppressed = previous[1] if previous else 0
                    self._held[key] = [now, 0]
                    if len(self._held) > THROTTLE_KEYS_MAX:
                        self._held = {k: v for k, v in self._held.items() if k == key or now - v[0] < THROTTLE_S}

            def release():                  # not written: the next failure is not held back, and the count is kept
                with self._held_lock:
                    current = self._held.get(key)
                    self._held[key] = [previous[0] if previous else float("-inf"), suppressed + (current[1] if current else 0)]

            try:
                self._write_event(kind, {**data, "suppressed": suppressed} if suppressed else data, run_id, task, mirror=False)
            except BaseException:
                if throttle:
                    release()
                raise
            if throttle and getattr(self._unlogged, "lines", None) is not None:
                self._unlogged.releases.append(release)     # written inside a transaction: it may still be rolled back
            return True
        except Exception as err:
            try:
                LOG.error(f"event not stored: {type(err).__name__}: {err}", run=run_id, task=shown)
            except Exception:               # never raises, whatever the log does
                pass
            return False

    def _hold_back(self, key, now):
        """Count one more failure of `key` when its event was written less than THROTTLE_S ago. The caller holds `_held_lock`."""
        previous = self._held.get(key)
        if previous and now - previous[0] < THROTTLE_S:
            previous[1] += 1
            return True
        return False

    # --- standing source errors (design observability.md 4.6) -----------------------------------------------------

    def failing_sources(self):
        """The sources whose last recorded error has had no recovery since, from this process or one before it. Never raises.
        None when that cannot be read, which is not the same as no source."""
        try:
            return [r["source"] for r in self.db.execute("SELECT source FROM source_errors").rows]
        except Exception as err:
            LOG.error(f"failing sources not read: {type(err).__name__}: {err}")
            return None

    def source_failed(self, source, error):
        """`failure` for a `source_error`, throttled, but no second event for the text already recorded for `source` with no recovery
        since (a restart meets a standing error again). Never raises. True when the error is recorded, now or before."""
        logged = False                      # whether the error's own line is written
        data = None                         # set once scrubbed: nothing else of the error is ever logged
        try:
            data = _scrubbed({"source": source, "error": error}, logs.known_secrets())
            error = data["error"]
            with self._held_lock:           # before the transaction: a held-back event never waits for the database
                held = self._hold_back(throttle_key("source_error", data, None, None), self.clock())
            if held:
                self._log_event("source_error", data, None, None, level_of("source_error", data))
                return False
            with self.transaction():                # the event and what is remembered of it, together or not at all
                row = self.db.execute("SELECT error FROM source_errors WHERE source = ?", (source,)).rows
                if row and row[0]["error"] == error:
                    LOG.info(f"source still failing, already recorded: {source}")
                    return True
                logged = True
                if not self.failure("source_error", data, throttle=True):
                    return False
                self.db.execute("INSERT OR REPLACE INTO source_errors (source, error) VALUES (?, ?)", (source, error))
            return True
        except Exception as err:
            if not logged and data:         # `failure` was not reached: the error still gets its line
                self._log_event("source_error", data, None, None, level_of("source_error", data))
            LOG.error(f"source error not recorded: {source}: {type(err).__name__}: {err}")
            return False

    def source_recovered(self, source):
        """Forget the recorded error of `source`, so its return is an event again. Never raises. False when that could not be written."""
        try:
            self.db.execute("DELETE FROM source_errors WHERE source = ?", (source,))
        except Exception as err:
            LOG.error(f"source recovery not recorded: {source}: {type(err).__name__}: {err}")
            return False
        return True

    def prune_events(self, before, protect):
        """Delete the events older than `before` (epoch seconds) whose kind is not in `protect`; the only deletion of events.
        Returns the number of rows deleted."""
        protect = tuple(protect)
        marks = ", ".join("?" for _ in protect)
        cur = self.db.execute(f"DELETE FROM events WHERE at < ?{f' AND kind NOT IN ({marks})' if protect else ''}", (int(before), *protect))
        if cur.rowcount:
            self.changed()
        return cur.rowcount

    # --- approvals (design workflow.md 5F.1) ---------------------------------------------------------------------

    def approval(self, project, task_ref):
        row = self.db.execute("SELECT * FROM approvals WHERE project = ? AND task_ref = ?", (project, task_ref)).rows
        return dict(row[0]) if row else None

    def approvals(self, project):
        """{task_ref: row} of one project."""
        return {r["task_ref"]: dict(r) for r in self.db.execute("SELECT * FROM approvals WHERE project = ?", (project,)).rows}

    def put_approval(self, project, task_ref, state, by="owner", run_id=None, rule=None, digest=None):
        """Approve or withdraw (`state`): one row per task, changed in place. The tracker's copy is not yet known to match
        (`mirror` pending); a later change bumps `version`, so a mirror that finishes late cannot mark a newer state mirrored.
        `digest` is that of the text approved (`tracker.content_digest`)."""
        if state not in APPROVAL_STATES or by not in APPROVAL_BY:
            raise StoreError(f"an approval is {APPROVAL_STATES} by {APPROVAL_BY}, not {state!r} by {by!r}")
        with self.lock:                     # read the version and write the next one as a single step
            old = self.approval(project, task_ref)
            version = (old["version"] if old else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO approvals (project, task_ref, state, by, at, run_id, rule, mirror, version, tries, next_try, digest) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, 0, 0, ?)",
                            (project, task_ref, state, by, self.now(), run_id, rule, version, digest))
        self.changed()
        return version

    def lapse_approval(self, project, task_ref, marked):
        """A model wrote the task's text (assistant.md 8.3): an approval of it lapses, whatever the text reads back as, and nothing is
        recorded as approved anew. `marked`: the tracker's ready mark stood with no record here, so a lapsed record of the owner's is
        written to overrule the mark. The tracker's copy is left as it is, as for any lapse. Whether there was anything to lapse."""
        with self.lock:
            old = self.approval(project, task_ref)
            if old is None:
                if not marked:
                    return False
                self.db.execute("INSERT INTO approvals (project, task_ref, state, by, at, mirror, version, digest) "
                                "VALUES (?, ?, 'approved', 'owner', ?, 'ok', 1, ?)", (project, task_ref, self.now(), LAPSED_DIGEST))
            elif old["state"] != "approved":
                return False
            else:
                self.db.execute("UPDATE approvals SET digest = ? WHERE project = ? AND task_ref = ?", (LAPSED_DIGEST, project, task_ref))
        self.changed()
        return True

    # --- the tasks a model wrote (assistant.md 8.3, Its own tasks) -------------------------------------------------

    def add_assistant_task(self, project, task_ref):
        self.db.execute("INSERT OR IGNORE INTO assistant_tasks (project, task_ref, at) VALUES (?, ?, ?)", (project, task_ref, self.now()))

    def assistant_wrote(self, project, task_ref):
        return bool(self.db.execute("SELECT 1 FROM assistant_tasks WHERE project = ? AND task_ref = ?", (project, task_ref)).rows)

    def mirror_ok(self, project, task_ref, version):
        cur = self.db.execute("UPDATE approvals SET mirror = 'ok', tries = 0, next_try = 0 WHERE project = ? AND task_ref = ? AND version = ?",
                              (project, task_ref, version))
        if cur.rowcount:
            self.changed()
        return bool(cur.rowcount)

    def mirror_failed(self, project, task_ref, version, next_try):
        self.db.execute("UPDATE approvals SET tries = tries + 1, next_try = ? WHERE project = ? AND task_ref = ? AND version = ?",
                        (next_try, project, task_ref, version))
        self.changed()

    def pending_mirrors(self, now, limit, max_tries):
        return [dict(r) for r in self.db.execute("SELECT * FROM approvals WHERE mirror = 'pending' AND next_try <= ? AND tries < ? "
                                                 "ORDER BY at LIMIT ?", (now, int(max_tries), int(limit))).rows]

    # --- refusal comments (design automation.md section 3) -------------------------------------------------------

    def claim_refusal_comment(self, project, task_ref, reason):
        """Record that the ticket comment of a refusal is about to be posted, so that it is posted once also when the server dies
        before the refusal's event is written. False when it was claimed before."""
        return self.db.execute("INSERT OR IGNORE INTO refusal_comments (project, task_ref, reason) VALUES (?, ?, ?)",
                               (project, task_ref, reason)).rowcount == 1

    def release_refusal_comment(self, project, task_ref, reason):
        """The tracker did not take the comment: it may be posted again."""
        self.db.execute("DELETE FROM refusal_comments WHERE project = ? AND task_ref = ? AND reason = ?", (project, task_ref, reason))

    # --- proposals (design workflow.md 5F.2) ---------------------------------------------------------------------

    @staticmethod
    def proposal_dict(row):
        return dict(row, criteria=json.loads(row["criteria"]))

    def add_proposals(self, run_id, entries):
        """The proposals of one run, in order: [{id, ...}]. Call inside `transaction` with the event that records them."""
        out = []
        for seq, e in enumerate(entries, 1):
            pid = uuid.uuid4().hex[:12]
            self.db.execute("INSERT INTO proposals (id, run_id, seq, title, kind, brief, criteria, status, task_ref, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', NULL, ?)",
                            (pid, run_id, seq, e["title"], e["kind"], e["brief"], json.dumps(e["criteria"]), self.now()))
            out.append(pid)
        self.changed()
        return out

    def proposal(self, proposal_id):
        rows = self.db.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).rows
        return self.proposal_dict(rows[0]) if rows else None

    def proposals_of(self, run_id):
        return [self.proposal_dict(r) for r in self.db.execute("SELECT * FROM proposals WHERE run_id = ? ORDER BY seq", (run_id,)).rows]

    def open_proposals(self, limit=50):
        """The proposals waiting for the owner, oldest first."""
        return [self.proposal_dict(r) for r in self.db.execute(
            "SELECT * FROM proposals WHERE status = 'proposed' ORDER BY created_at, seq LIMIT ?", (int(limit),)).rows]

    def update_proposal(self, proposal_id, **fields):
        """Edit a proposal that is still waiting, or record its task or its end."""
        allowed = {"title", "kind", "brief", "criteria", "status", "task_ref"}
        if not fields or set(fields) - allowed:
            raise StoreError(f"a proposal update sets some of {sorted(allowed)}")
        if "status" in fields and fields["status"] not in PROPOSAL_STATUSES:
            raise StoreError(f"status must be one of {PROPOSAL_STATUSES}, not {fields['status']!r}")
        if "criteria" in fields:
            fields["criteria"] = json.dumps(fields["criteria"])
        cur = self.db.execute(f"UPDATE proposals SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?", (*fields.values(), proposal_id))
        if cur.rowcount != 1:
            raise StoreError(f"no proposal {proposal_id!r}")
        self.changed()

    def reviewed_runs(self):
        """The ids of the runs the owner marked reviewed (an `owner_action` with the action `reviewed`)."""
        rows = self.db.execute("SELECT run_id, data FROM events WHERE kind = 'owner_action' AND run_id IS NOT NULL").rows    # stop, answer, reviewed: per run
        return {r["run_id"] for r in rows if json.loads(r["data"]).get("action") == "reviewed"}

    def tried_now(self, agent):
        """The newest `owner_action` `try_now` that names `agent` (the owner's Try now, usage-limit.md U4), with its id and time, or None."""
        rows = self.db.execute("SELECT id, at, data FROM events WHERE kind = 'owner_action' AND data LIKE '%\"try_now\"%' ORDER BY id DESC").rows
        for row in rows:
            data = json.loads(row["data"])
            if data.get("action") == "try_now" and data.get("agent") == agent:
                return {"id": row["id"], "at": row["at"]}
        return None

    def events(self, run_id=None, kind=None, limit=None):
        """Events in order; with `limit`, the newest `limit` of them (still in order)."""
        clauses, args = [], []
        if run_id is not None:
            clauses.append("run_id = ?"); args.append(run_id)
        if kind is not None:
            clauses.append("kind = ?"); args.append(kind)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        if limit:
            rows = self.db.execute(f"SELECT * FROM events{where} ORDER BY id DESC LIMIT ?", [*args, int(limit)]).rows
            rows.reverse()
        else:
            rows = self.db.execute(f"SELECT * FROM events{where} ORDER BY id", args).rows
        return [dict(r, data=json.loads(r["data"])) for r in rows]
