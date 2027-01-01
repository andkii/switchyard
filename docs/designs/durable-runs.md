# Durable runs (SWYD-38)

A run's position in its pipeline is stored, one function advances a run whether it has just started or was found after a restart, and the end of a run is made of steps that are each recorded when done. This document is the design; the build is in pieces (section 8) and none is started until the owner has accepted the decisions marked "Question" in section 9. Each claim about today's code cites the file it was read in; what has not been measured is marked **[unverified]** and is settled by the spike named for it before the piece that needs it.

Read with: `docs/designs/switchyard.md` S§7 (flows; "A server that dies takes its stage processes with it"), `docs/designs/workflow.md` 6.3 (workflow states, already stored), `docs/designs/observability.md` (events, failures), `docs/unverified.md` (the recovery gap this task restates), PR #65 (SWYD-37, the patch this replaces).

## 1. What is true today

Read in the code on 2026-12-19, not assumed.

- **The position of a run is a Python call stack.** `Runner.execute` calls `run_pipeline`, which does the start-up work and calls `run_stages`, whose `for index in range(start_index, len(pipeline.stages))` holds the position (`runs/runner/__init__.py`). Nothing stores "the next stage is N": the store holds the stages that ran (`stages` rows), the run (`runs`) and events.
- **Recovery infers a position.** `Recovery.recover` (`runs/runner/recovery.py`) walks the runs with no `ended_at` and not waiting; `resume_point` reads the stage rows and returns a stage index only when every earlier row is `succeeded` or `needs_input` and the last is `queued` with no start or `succeeded`; it refuses when any of `pr_created`, `run_summary`, `run_audit` exists (the end of the run had begun), when the pipeline changed, when a stage is `running`, when an answer was on its way, when the worktree is busy or the selftest marker is stale. Everything else is ended `failed` and the ticket is told. Retry reruns the pipeline from its first stage (about $2.8 for one design, per the ticket).
- **A running stage's output is in memory.** `run_stage` collects the agent's lines in a list (`lines`) while `read_lines` also appends each line to `<state_dir>/logs/<run id>/<seq>.jsonl` (mode 0600) and the process runs; the status, turns, output and session id are computed from the list after the process ends and written in one `update_stage`. A death between the process ending and that write loses the output, though the log file holds every line.
- **The owner's answer is a thread argument.** `Runner.answer` (`runs/runner/owner.py`) starts `execute(..., answer=text)`; the text is not stored (the event `owner_action {action: "answer"}` carries no text). A death after the click and before the answer stage's row exists loses the answer; the run is then "waiting" again with the owner's text gone.
- **The end of a run is one function with no memory of its steps.** `Finishing.finish` (`runs/runner/finish.py`) pushes the branch, creates the pull request (`githost.create_pr`), records proposals, writes the `run_summary` event and the tracker comment, sets the tracker state, audits and ends the run, in that order, with no record of which steps are done. `pr_created`, `run_summary` and `run_audit` events happen to exist after their steps, which is all `resume_point` can use.
- **A stage's process outlives a crashed server.** It is started with `start_new_session=True` (`start_stage_process`); `Runner.shutdown` kills the groups on an orderly stop only. After a crash (SIGKILL, power) the process may still be writing to the worktree; `worktree_busy` (a `/proc/*/cwd` scan) is the only guard, and it is Linux only.
- **A run reads one config.** `Runner` holds the newest `Config` (`self.config`), which a save replaces without a restart; a run's thread reads the one it was claimed with until it ends, `usage.ceiling_pct` and `usage.max_age_s` excepted (S§6.1). A run recovered after a restart takes the config of that start.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| R1 | **The position is stored in the `runs` row**: `phase` (`setup`, `stages`, `finishing`, `waiting`, `done`) and `next_stage` (the index into the pipeline of the stage to run next, null outside `stages`). It is written in the same transaction as the fact that moves it: the stage row's end moves `next_stage`; a `needs_input` end moves `phase` to `waiting`. | The position is data, so a restart reads it instead of inferring it from rows and events. `resume_point` and `END_WORK_EVENTS` are deleted by the piece that replaces them (D1). |
| R2 | **One function, `advance(run_id)`, does the next unit of work for a run and returns**, and the run's thread is a loop over it: `while advance(run_id): pass`. A start inserts the run with `phase = "setup"`; a restart calls the same loop for every run with no `ended_at`. There is no `resume_at`, no `answer=` argument and no `try_resume`. | Recovery is the normal path, not a special one (the ticket). One function has one set of tests. |
| R3 | **The units are**: the setup steps (R4), one stage, the answer stage, each end-of-run step (R4), the end. Each unit stores its result before the position moves; a unit that died half way is run again from its own start, and R4 says how each one is made safe to repeat. | A unit is the smallest thing whose repeat is decided. |
| R4 | **Steps are rows**: table `run_steps (run_id, step, done_at, data)`, primary key `(run_id, step)`. The setup steps are `start_comment`, `state_in_progress`, `worktree`, `worktree_setup`; the end steps are `push`, `pull_request`, `proposals`, `summary`, `state_in_review`, `audit`, `end`. A step is skipped when its row exists; `data` holds what a later step needs (the pull request URL). One row is a marker and not a step: `worktree_reused`, written with the run's row when the run's worktree is already there, and never marked done. It is what a failed `worktree_setup` says (`send-back.md` B6). A run claimed by an older server has no marker and says nothing about reuse, also when it did reuse a worktree. | The end of a run is safe to repeat, each step recorded as done once it is (the ticket). |
| R5 | **A step is made repeatable by what it is**: `push` of the same commit to the same branch is idempotent in git; `pull_request` first looks for an open pull request of the branch (`githost.prs_of_branch`, already used by `finish_design`) and creates only when there is none; `worktree` is skipped when the directory is a worktree of the branch at the base commit's line; `proposals`, `audit` and `end` write rows keyed by run. The two that are not repeatable by themselves, the tracker comment (`start_comment`, `summary`) and the tracker state, are recorded **after** the call (at-least-once, see Question Q2). | The window left is one that no design closes: the external write succeeded and the server died before the record. It is named, not hidden. |
| R6 | **A stage that ended is finalised from its log**: the lines of `<state_dir>/logs/<run id>/<seq>.jsonl` are read back through the same `claude.read_stage` the live path uses. A stage row that is `running` with a process that is no longer ours and a log holding a `result` line is finalised exactly as if the process had just ended; its `exit_code` is stored as null (unknown). | The lines are already on disk; the loss is only that the in-memory list is gone. |
| R7 | **A stage that was running** (no `result` line in its log, the process gone): see Question Q1. The default is **continue it from its agent session** (`--resume <session_id>` with a fixed short prompt), **after the spike S1** has measured what that does. Until S1 is done the behaviour stays as today: the run is ended `failed`, with the reason. | Whether `--resume` of an interrupted `claude -p` session is safe is not decided anywhere in the repository (`docs/unverified.md`); it is measured, not assumed. |
| R8 | **A process is tied to the server's life by a recorded identity**: the stage row stores `pid` and `pid_started` (the process start time from `/proc/<pid>/stat`, field 22, so a reused pid is not mistaken for it) when the process starts. At start-up, before resuming, the recovery kills the group of a recorded process that is still the same process. `worktree_busy` stays as a second guard. | No orphan keeps writing to a worktree the recovery is about to use (the ticket). Linux only, like `worktree_busy`; elsewhere the recovery refuses as it does today. **[unverified]** that `/proc/<pid>/stat` field 22 is stable across the platforms the owner runs on: S2 checks it on this machine before the piece. |
| R9 | **The owner's answer is stored before the stage starts**: `runs.pending_answer` (text), set in the same transaction that moves `phase` from `waiting` to `stages`, cleared when the answer stage's process has started, or the stage ended without one (until SWYD-67: when its row existed, which lost the text of a stage that waited at the usage gate; docs/designs/usage-limit.md section 5). | A death after the click loses nothing. |
| R10 | **The page shows the stored position** in the run drawer ("next: review", "ending: pull request done", "resumed after a restart at stage N") and the run's row says "resumed" when the event `run_resumed` exists. | The ticket's acceptance criterion; no new endpoint, the run view gains `position`. |
| R11 | **Settings read at the moment of use** are out of the first pieces. The ones that matter to a recovered run are listed in section 7 so the owner can say which to include. | The usage ceilings are a separate, smaller task (the ticket). |
| R12 | **Nothing that `recover` ended `failed` before is ended `failed` now**, except the cases section 5 lists with their reason. | The ticket's criterion. |

## 3. Data model

```sql
-- runs gains (ALTER TABLE ... ADD COLUMN, as RUN_COLUMNS_ADDED does today):
--   phase          TEXT     -- 'setup' | 'stages' | 'finishing' | 'waiting' | 'done'; null on a run made before this change
--   next_stage     INTEGER  -- index into the run's pipeline of the next stage to run; null unless phase = 'stages'
--   pending_answer TEXT     -- the owner's answer not yet used by its stage
--   pending_outcome TEXT    -- the outcome the run ends with, set when phase becomes 'finishing'

-- stages gains:
--   pid            INTEGER  -- the stage process, while it runs
--   pid_started    INTEGER  -- its start time in clock ticks since boot (/proc/<pid>/stat field 22)

CREATE TABLE IF NOT EXISTS run_steps (
  run_id   TEXT NOT NULL REFERENCES runs(id),
  step     TEXT NOT NULL,          -- one of RUN_STEPS, or the marker 'worktree_reused' (R4)
  begun_at INTEGER NOT NULL,
  done_at  INTEGER,                -- null while begun and not done; always null on the marker
  data     TEXT,                   -- JSON, what a later step needs ({"url": ...} for pull_request)
  PRIMARY KEY (run_id, step)
);
```

```python
RUN_PHASES = ("setup", "stages", "finishing", "waiting", "done")
SETUP_STEPS = ("start_comment", "state_in_progress", "worktree", "worktree_setup")
END_STEPS = ("push", "pull_request", "proposals", "summary", "state_in_review", "audit", "end")
```

A pipeline step list is code, not config: the end steps depend on `pipeline.output` (`pr` runs all of them; `report` has no `push` or `pull_request`; `design` replaces them with `finish_design`'s), and a step that does not apply is not written. Each of those three lists is one declared tuple; the code that runs a step is a table from the step name to a function, so a fourth step is a row, not another `if`.

**Migration.** The columns are added at open (`Store.__init__`, next to `STAGE_COLUMNS_ADDED` and `RUN_COLUMNS_ADDED`); `run_steps` is `CREATE TABLE IF NOT EXISTS` in `SCHEMA`. A run with `phase` null (made by an older server and still active) has no stored position and is ended failed at the first start-up, as every run lost by a restart was before SWYD-37 (D1's deviation: no backfill by the old inference). Ended runs are never touched.

## 4. The advance function

```
advance(run_id) -> bool        # True while the run has more to do in this thread
  run = store.run(run_id); pipeline = config.pipelines[...]
  phase = run.phase
  setup:      the first SETUP_STEP with no row -> do it, record it -> True; all done -> phase = stages, next_stage = 0
  stages:     spec = pipeline.stages[next_stage]
                 skip when not applicable (stage_applies) -> next_stage += 1
                 cap left? -> phase = finishing with outcome capped
                 run one stage (run_stage) -> its row ends; the same transaction sets next_stage, or phase = waiting, or phase = finishing with the outcome
  waiting:    returns False (the thread ends); Runner.answer sets pending_answer and phase = stages and starts the loop
  finishing:  the first END_STEP with no row -> do it, record it -> True; the last records `end`, sets phase = done, ends the run
  done:       False
```

`start` = insert the run with `phase = "setup"` and start the loop. `recover` = for every run with no `ended_at` and `phase != "waiting"`: kill a recorded orphan (R8), finalise or decide the running stage (R6, R7), then start the same loop. The outcome the run will end with is stored when `phase` becomes `finishing`, in `runs.pending_outcome`: a stage result is in the stage rows, but a cap reached before a stage, a refused setup step and the owner's stop have no stage row to say it.

## 5. Every state a dying server can leave (acceptance criterion 1)

| Where the server died | What is stored | What the next start does | Runs a stage again? |
|---|---|---|---|
| Before the run row exists | nothing | nothing; the task is still ready in the tracker | n/a |
| Setup, between steps (`start_comment` done, `worktree` not) | `phase = setup`, `run_steps` rows | the next step with no row | no |
| Setup, inside a step (the comment posted, the row not written) | the step has no row | the step runs again: the start comment may appear twice (Q2) | no |
| Between stages | `phase = stages`, `next_stage = N` | `advance` runs stage N | no |
| Stage row `queued`, process not started | the row, no `pid` | the row is dropped (as `drop_unstarted_stage` does now), the stage runs | the same stage, never run |
| Stage `running`, process alive (orphan after a crash) | `pid`, `pid_started` | the group is killed (R8), then the next row | see next row |
| Stage `running`, process gone, no `result` line in its log | the row, the log, `session_id` | continue from the session (R7, D7) | the same stage continues, or runs again if Q1 is answered so |
| Stage process ended, row not written (the `result` line is in the log) | the row `running`, the log with a `result` line | finalise from the log (R6); then as "between stages" | no |
| Stage ended, `next_stage` moved | the row `succeeded`, `next_stage = N+1` | as "between stages" | no |
| Stage ended `needs_input` | `phase = waiting` | nothing; the run waits | no |
| Waiting; the owner answered, the answer stage not started | `pending_answer`, `phase = stages` | the answer stage runs with the stored text (R9) | the answer stage, never run |
| Answer stage `running`, process gone | as "stage running" | as "stage running" (an answer stage is a resumed session: `--resume` is its normal start) | see above |
| Finishing, between steps | `phase = finishing`, `run_steps` rows | the next step with no row (R4, R5) | no |
| Finishing, inside `push` | no `push` row | `push` again: the same commit to the same branch, idempotent | no |
| Finishing, inside `pull_request` | no row; the pull request may exist | look for an open pull request of the branch; create only when none | no |
| Finishing, inside a tracker comment or state | no row; the tracker may have it | the step runs again: **at-least-once**, a second comment is possible (Q2) | no |
| Finishing, `audit` done, `end` not | `audit` row | `end` | no |
| After `end` | `phase = done`, `ended_at` | nothing | no |

Cases that still end `failed`, with the reason written to the event and the ticket (R12): the pipeline in the config no longer holds the stage the position names, or the stages that ran are not in the order the pipeline has them (a pipeline the owner changed); the project or its repository is gone from the config; the worktree directory is gone before `finishing` needs it; the selftest marker is stale (as today); and, until S1 is done, a stage that was running with no `result` line. A run the owner stopped (`stop` flag) is not resumed: its `phase` is `finishing` with `pending_outcome = stopped` once the stop is seen, so the next start finishes it as stopped.

## 6. The tests (acceptance criteria 2 to 4)

- **One test per row of the table in section 5** that has a recovery action: build the store state the row describes by running a fake agent run (the harness of `tests/test_switchyard_runner.py`) up to that point, **drop the runner and open a second one on the same database** (the server's death simulated), run `recover`, and assert the run ends as an uninterrupted one would, with each stage row appearing once, except where the table says a stage runs again.
- **End of run, failed after each step**: a hook that raises after step K for each K; recover; assert one `git push` call, one `gh pr create`, one summary comment and one state change in the fake tracker's and the fake `gh`'s call logs, for every K. The two at-least-once steps are asserted as at-most-two with the second marked in the log if Q2 is answered "at-least-once"; they are asserted as exactly one if Q2 is answered "at-most-once" (and then the summary may be missing, which the run drawer shows).
- **A fake agent that outlives the server**: the stage process is started by the first runner, the first runner is dropped without `shutdown`, the second runner's recovery must kill the group before it starts anything in the worktree, and the test asserts no process of the first remains.
- **No regression of the old behaviour**: the cases `recover` ended `failed` before and that section 5 does not list are each a test that they are not ended `failed` now.

## 7. Settings read at the moment of use (R11; for the owner to choose from)

What a recovered or a long-lived run reads from `self.config` after it has started: `limits.max_diff_bytes` (each review stage), `limits.stall_seconds` (the page), the pipeline stage list and caps (`run_caps_left`, `stage_applies`), the agent's tool lists (`role_lists`) and plugins, `work` rows (`choose_model`), the usage ceilings. A change that applies without a restart means `Runner.config` is replaced when a setting is saved and a run reads it at each unit. The risk is a pipeline changed under a run that is part way through it; the "pipeline changed" refusal of section 5 is the guard, and it would then fire on a saved change. **Recommendation: leave this out of SWYD-38** and make it its own task after the position is stored, since a stored position is what makes "this run keeps the pipeline it started with" a statement the code can check (store the pipeline's stage names in the run, compare at each unit).

## 8. Build order

Each piece leaves the server working and ends with its own tests, a CHANGELOG entry and a design edit.

| Piece | What | Depends on |
|---|---|---|
| D1 (built) | `runs.phase` and `runs.next_stage`, `RUN_PHASES`, `Store.set_position`, the position moved in the transaction of each stage's end (`run_stage`), a stage that does not apply, the answer stage and the end of the run; `resume_point` reads the stored position and checks it against the rows instead of inferring it; the position and "resumed" in the run view and the drawer (R1, R10). **Deviations from the plan above, each for a reason:** `run_steps`, `pending_answer` and `pending_outcome` are added by the pieces that use them (D2 to D4), not here, since a table or column nothing reads is dead weight; there is **no backfill**: a run with no stored position (active across the upgrade, which `begin_restart` makes a crash and nothing else) is ended failed as every such run was before SWYD-37, and `resume_point`'s old inference is deleted rather than kept for one start; `advance` as one function is not built yet: the loop is still `run_stages`, and D2 and D3 give it its setup and end units, so R2 is completed there; `END_WORK_EVENTS` stays until D2 replaces it with the step rows. | none |
| D2 (built) | `run_steps` (`begun_at`, `done_at`, `data`) and `runs.pending_outcome` (JSON `{outcome, summary}`, stored with the `finishing` position); `finish` is the loop over `END_STEPS` (`publish`, `reviews`, `pr_comment` (a sent-back run's comment, `send-back.md` B11; at-least-once), `proposals`, `summary`, `state_in_review`, `audit`, `end`), each `step_<name>` recorded when done and skipped when recorded; `publish` stores the outcome the run will end with and what later steps need; a pull request is reused (this run's `pr_created` event, else an open one of the branch via `gh pr list --json url`) and never made twice; the summary says "Repeated after a restart" when it was begun before (Q2: at-least-once); recovery finishes a run in phase `finishing` from its stored outcome (`ending_of`, `execute(..., ending=...)`), with no stage and no marker or worktree check; `END_WORK_EVENTS` is gone. **The setup steps (D3) and the loop as one `advance` function are still to do.** One gap this does not close and the design's table did not list: a death between `end_run` and the workflow hooks that follow it (`on_child_end`, `on_design_end`): the run has ended, so the recovery, which looks at active runs, never sees it; as before D2. | D1 |
| D3 (built) | The setup steps as rows: `run_pipeline` is the loop over `SETUP_STEPS` (`start_comment`, `state_in_progress`, `worktree`, `worktree_setup`), each `setup_<name>` recorded when done and skipped when recorded; the start comment is at-most-once (`begin_step`: a repeat does not post it again); a worktree directory that is already there is used, not made again; the setup commands run again, so they must be repeatable (`python3 -m venv --clear .venv`, not `python3 -m venv .venv`). Recovery of a run in phase `setup` goes through `execute` as a start does, from the first step with no record, then the stages; it needs the selftest marker (stages follow) and a worktree that no process holds. **The one `advance` function (R2) was not built in D3; it is built after D5 (see the row below)**: the setup loop, the stages loop and the end loop are three loops with the same shape, and writing them as one function is a refactor with no behaviour change, left for after D4 to D6 so that it is done once, over the final set of units. | D1 |
| D4 (built) | `runs.pending_answer`: `Store.begin_answer` moves the run from `waiting` to `stages` (the asking stage's turn again) and stores the text in one transaction, before the answer's thread starts; it is cleared in the transaction that adds the answer stage's row (since SWYD-67, in the one that records the start of its process); a run with an answer on its way is not "waiting" (`waiting_run`), so it cannot be answered twice. Recovery resumes the answer with the stored text (the asking stage's session, nothing runs again); when it cannot (marker stale, worktree gone or busy, config changed) the run is put back to `waiting` and the owner answers again, **not** ended failed (a change from the plan, which ended it: the answer is the owner's work and the run still waits for it). A run that began waiting before positions were stored has no phase and counts as waiting. | D1 |
| D5 (built) | `Recovery.finalise_from_log`, called for every active run at start-up after the orphan kill: a stage row `running` whose process is gone (no pid, or the pid no longer has the stored start time) and whose log `logs/<run>/<seq>.jsonl` holds a `result` line is finalised through `Runner.end_stage`, the code the live path also uses (status, review scores, the row and the position in one transaction, `stage_ended`); the exit code is judged as 0 and stored as null; the stale `usage` readings of the log are not replayed. A `stage_finalised_from_log` event records it. The run then goes on from the position the finalising stored (or waits, for `needs_input`). A log with no `result` line leaves the row, and the run fails as before (D7 may change that). | D1 |
| `advance` (built) | `Runner.advance(run, project, task, pipeline, active)` does the next unit from the stored row: the first setup step with no record (phase `setup`), the owner's stored answer (`answer_unit`), the end of the pipeline (the outcome), a stage that does not apply (passed, position moved) or the stage at `next_stage`. `execute` is `while advance(...) is None` then `finish`; `run_pipeline`, `run_stages`, `run_answer`, and the `answer` and `resume_at` arguments of `execute` are gone: a start, an answer and a restart call the same thing and the row says where the run is. No change in behaviour; the existing tests of sections 5 and 6 pass unchanged. The end steps stay in `finish` (a loop over `END_STEPS`), run after `advance` says how the run ends. | D5 |
| D6 (built) | `stages.pid` and `stages.pid_started`, written with the `running` status when the process has started (`run_stage`); `Recovery.kill_orphans`, called for every active run at start-up before it is resumed, kills the process group of a `running` row whose pid still has the stored start time (`process_start`, `/proc/<pid>/stat` field 22 read after the last `)`, so a name with spaces or brackets is safe; a zombie counts as gone) and writes an `orphan_killed` event. The kill also takes the processes below the stage in the process tree (`descendants`, found before the kill, each checked against its start time), because the agent's tools run in sessions of their own and survive the kill of the group (measured, `docs/unverified.md`). The pid is kept on the row after the stage ends (only a `running` row is looked at). A server that died between starting the process and writing the row leaves a `queued` row with no pid: `worktree_busy` is the guard for that gap, as before. **Spike S2 measured** on this machine (Linux 6.18 under WSL2, `CLK_TCK` 100, `pid_max` 4194304): the start time is the same on every read of a process; two processes started back to back can share a start tick, so the start time alone does not tell them apart, the pair with the pid does; a pid given out again was not forced (the range is 4.19 million), so that case is covered by a test that stores a start time one tick off, not by a real reuse. | D1 |
| D7 (built) | `Recovery.continue_interrupted`, after the orphan kill and the finalising from the log: a `running` stage row with a session id, no live process and no `result` line ends `failed` with the output `INTERRUPTED` and the run goes back to that stage with `CONTINUE_PROMPT` (check whether a step took effect before repeating it) as a stored answer (`Store.interrupt_stage`, one transaction); the answer path then resumes the session as for an owner's answer (the continuation is a stage row named `answer:<stage>`). A `stage_interrupted` event records it. `resume_point` accepts an `INTERRUPTED` row among the done rows and leaves it out of the stages that ran. A run that cannot be resumed (marker, worktree, config) fails, as before. **Q1 answered "continue" on the evidence of spike S1**, three samples, one model, in `docs/unverified.md`. | D5, D6 |

**Spike S1** (before D7): with the real `claude` CLI on this machine and a scratch repository, start a stage with `--session-id`, kill the process group in the middle of a tool call, then start `claude -p --resume <id>` with a short prompt, and record what it does: whether it continues, repeats the interrupted tool call, or refuses; what the transcript holds; what it costs. The result goes into `docs/unverified.md` as a measurement. **Spike S2**: read `/proc/<pid>/stat` field 22 for a process, kill it, start another, and confirm the pair (`pid`, start time) tells them apart on this machine.

## 9. Questions for the owner (each with a recommendation)

- **Q1. A stage that was running when the server died**: continue it from its agent session, run it again from its start in the same worktree, or end the run failed as now. *Recommendation:* continue from the session, but only after S1 shows it is safe; until then, failed. Running the stage again from its start in a worktree that holds a half-made change is the worst of the three: the agent sees files it did not expect.
- **Q2. A tracker comment or state write that may have happened before the death**: repeat it (at-least-once: a second comment is possible) or skip it (at-most-once: a comment may be missing). *Recommendation:* at-least-once for the summary comment and the state, because a missing summary is worse than a repeated one, and the second one says "(repeated after a restart)". The start comment is at-most-once (it adds nothing the run row does not say).
- **Q3. Where the position lives**: columns on `runs` (this design) or a separate `run_position` table. *Recommendation:* columns, because a run has exactly one position and every reader of a run wants it.
- **Q4. Whether a pipeline changed under a run part way through is refused** (as today) or the run keeps the pipeline it started with. *Recommendation:* refused now; "keeps its own pipeline" belongs to the task in section 7.
- **Q5. Whether D7 is built at all.** If Q1 is "failed", D7 and S1 are dropped and a stage that was running always fails the run with its reason. *Recommendation:* decide after S1; build D1 to D6 first, they are independent of it.

## 10. Acceptance criteria

1. This document says where the position is stored (section 3, with the migration), and section 5 covers every state a dying server can leave. **UNVERIFIABLE until read by the owner**; the check is section 5 against `runs/runner/__init__.py` and `finish.py`.
2. `advance` is the only function that moves a run, and start and recovery both call it: a test per row of section 5 (section 6). Check: `python3 -m unittest tests.test_switchyard_runner` after D1 to D5.
3. Each end step is recorded and skipped when recorded: the failure-after-each-step test (section 6).
4. No process of a dead server is left in a worktree: the outlives-the-server test (section 6), after D6.
5. Nothing `recover` ended failed before is ended failed now except section 5's list: the regression tests (section 6).
6. The page shows the stored position and "resumed": checked in a browser on a scratch server with a seeded run in each phase, a screenshot in the D1 pull request.
7. `docs/designs/switchyard.md` S§7 states the stored position and the one advance path, `docs/unverified.md` has the recovery gap removed or restated (S1's measurement), `CHANGELOG.md` has an entry per piece.
