"""The store (design switchyard.md section 6.4): runs, stages and events in one sqlite file under state_dir.

Nothing here copies what a source of truth owns (D5): the tracker owns the task, the git host the PR. A run keeps
only what it needs to be audited: the task as the agents were told it, the branch, and what each stage did.
"""
import json
import contextlib
import sqlite3
import sys
import threading
import time
import uuid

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
"""
OUTCOMES = ("review_ready", "checks_failed", "capped", "failed", "stopped")
APPROVAL_STATES = ("approved", "withdrawn")
APPROVAL_BY = ("owner", "policy")
STATUSES = ("queued", "running", "succeeded", "needs_input", "capped", "failed", "stopped")
EVENT_KINDS = ("dispatch_refused", "run_started", "stage_started", "stage_ended", "usage", "tracker_call",
               "tracker_error", "owner_action", "settings_changed", "pr_created", "run_summary", "action_proposed", "action_confirmed",
               "action_cancelled", "action_expired", "guard_missing", "run_audit", "run_ended", "run_error",
               "proposals_created", "proposals_invalid", "proposal_approved", "proposal_dismissed", "task_rearmed", "pr_closed")
STAGE_COLUMNS_ADDED = ("model", "effort", "model_seen", "model_reason", "plugins")      # P2g: not in the first schema
PROPOSAL_STATUSES = ("proposed", "approved", "dismissed")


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
        self.raw.close()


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
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(stages)")}
        for column in STAGE_COLUMNS_ADDED:               # a store made before these columns existed gains them (workflow.md 5E.1)
            if column not in have:
                self.db.execute(f"ALTER TABLE stages ADD COLUMN {column} TEXT")

    @contextlib.contextmanager
    def transaction(self):
        """A row and its audit event together or not at all, one writer at a time (other processes wait)."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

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
                    print(f"store: telling the page failed: {type(err).__name__}: {err}", file=sys.stderr, flush=True)

    def close(self):
        self.db.close()

    def start_run(self, run_id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, trigger="owner"):
        """Insert the run, which is the claim on the task; ActiveRun when the task already has an active one."""
        try:
            with self.transaction():
                self.db.execute("INSERT INTO runs (id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, started_at)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (run_id, project, task_ref, json.dumps(task_snapshot, sort_keys=True), author, worktree, branch,
                                 base_commit, self.now()))
                self.event("run_started", {"project": project, "task_ref": task_ref, "branch": branch, "trigger": trigger}, run_id)
        except sqlite3.IntegrityError:
            # the claim, not a reused run id or a missing column: the open run of this task is there to be seen
            if self.active_run(project, task_ref):
                raise ActiveRun(f"{project}/{task_ref} already has an active run") from None
            raise

    def end_run(self, run_id, outcome):
        """Set the outcome once. A run that has ended keeps its first outcome: a second call raises."""
        if outcome not in OUTCOMES:
            raise StoreError(f"outcome must be one of {OUTCOMES}, not {outcome!r}")
        with self.transaction():
            cur = self.db.execute("UPDATE runs SET outcome = ?, ended_at = ? WHERE id = ? AND ended_at IS NULL",
                                  (outcome, self.now(), run_id))
            if cur.rowcount != 1:
                raise StoreError(f"run {run_id!r} does not exist or has already ended")
            self.event("run_ended", {"outcome": outcome}, run_id)

    def run(self, run_id):
        row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def active_run(self, project, task_ref):
        row = self.db.execute("SELECT * FROM runs WHERE project = ? AND task_ref = ? AND ended_at IS NULL",
                              (project, task_ref)).fetchone()
        return dict(row) if row else None

    def runs(self, active_only=False):
        where = " WHERE ended_at IS NULL" if active_only else ""
        return [dict(r) for r in self.db.execute(f"SELECT * FROM runs{where} ORDER BY started_at, id")]

    def runs_of(self, project, task_ref):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE project = ? AND task_ref = ? ORDER BY started_at DESC, id DESC", (project, task_ref))]

    def recent_ended(self, limit):
        return [dict(r) for r in self.db.execute("SELECT * FROM runs WHERE ended_at IS NOT NULL ORDER BY ended_at DESC, id LIMIT ?", (int(limit),))]

    def add_stage(self, run_id, seq, name, agent, status="queued", session_id=None, model=None, effort=None, model_reason=None,
                  plugins=None):
        if status not in STATUSES:
            raise StoreError(f"status must be one of {STATUSES}, not {status!r}")
        self.db.execute("INSERT INTO stages (run_id, seq, name, agent, session_id, status, model, effort, model_reason, plugins) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, seq, name, agent, session_id, status, model, effort, model_reason, None if plugins is None else json.dumps(plugins, sort_keys=True)))
        self.changed()

    def update_stage(self, run_id, seq, **fields):
        allowed = {"status", "session_id", "started_at", "ended_at", "turns", "exit_code", "output", "cli_version", "model_seen"}
        if not fields or set(fields) - allowed:
            raise StoreError(f"a stage update sets some of {sorted(allowed)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise StoreError(f"status must be one of {STATUSES}, not {fields['status']!r}")
        cur = self.db.execute(f"UPDATE stages SET {', '.join(k + ' = ?' for k in fields)} WHERE run_id = ? AND seq = ?",
                              (*fields.values(), run_id, seq))
        if cur.rowcount != 1:
            raise StoreError(f"run {run_id!r} has no stage {seq}")
        self.changed()

    def stages(self, run_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM stages WHERE run_id = ? ORDER BY seq", (run_id,))]

    def event(self, kind, data, run_id=None):
        """Append to the record of what Switchyard did; nothing updates or deletes a row."""
        if kind not in EVENT_KINDS:
            raise StoreError(f"event kind must be one of {EVENT_KINDS}, not {kind!r}")
        self.db.execute("INSERT INTO events (at, run_id, kind, data) VALUES (?, ?, ?, ?)",
                        (self.now(), run_id, kind, json.dumps(data, sort_keys=True)))
        if kind != "usage":                 # a usage reading changes nothing the run views show
            self.changed()

    # --- approvals (design workflow.md 5F.1) ---------------------------------------------------------------------

    def approval(self, project, task_ref):
        row = self.db.execute("SELECT * FROM approvals WHERE project = ? AND task_ref = ?", (project, task_ref)).rows
        return dict(row[0]) if row else None

    def approvals(self, project):
        """{task_ref: row} of one project."""
        return {r["task_ref"]: dict(r) for r in self.db.execute("SELECT * FROM approvals WHERE project = ?", (project,)).rows}

    def put_approval(self, project, task_ref, state, by="owner", run_id=None, rule=None):
        """Approve or withdraw (`state`): one row per task, changed in place. The tracker's copy is not yet known to match
        (`mirror` pending); a later change bumps `version`, so a mirror that finishes late cannot mark a newer state mirrored."""
        if state not in APPROVAL_STATES or by not in APPROVAL_BY:
            raise StoreError(f"an approval is {APPROVAL_STATES} by {APPROVAL_BY}, not {state!r} by {by!r}")
        with self.lock:                     # read the version and write the next one as a single step
            old = self.approval(project, task_ref)
            version = (old["version"] if old else 0) + 1
            self.db.execute("INSERT OR REPLACE INTO approvals (project, task_ref, state, by, at, run_id, rule, mirror, version, tries, next_try) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, 0, 0)",
                            (project, task_ref, state, by, self.now(), run_id, rule, version))
        self.changed()
        return version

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
