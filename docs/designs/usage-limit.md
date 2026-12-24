# A run that hits the usage limit or a cap (SWYD-64)

A run whose stage is refused by the plan's usage limit waits for the reset and goes on. A run that really reached a turn or time cap ends `capped`, as now, but its commits reach a draft pull request. This document is the design; nothing is built. The owner decides section 7 before code.

Read with: `docs/designs/switchyard.md` S§6.5 (stage status), S§7.2 (stages, the usage gate), S§7.4 (the end of a run), `docs/designs/durable-runs.md` R7 (a cut-off session is continued).

## 1. What is true today

Read in the code and in the logs of real runs on 2026-12-24, not assumed.

- **A usage limit ends the run.** `Runner.stage_status` gives `capped` for three different things: the wall-clock kill, `error_max_turns`, and a refused `rate_limit_event` together with an error result. `after_stage` turns `capped` into the end of the run.
- **It was the only cause seen at a stage.** The runs of SWYD-46, SWYD-47 and SWYD-49 ended `capped` in `defect_review`, `final_check` and `fix`. In each log the last `rate_limit_event` has `status: rejected`, the window that refused has `utilization: 1`, and the result line has `is_error: true` and `api_error_status: 429`. Two were the weekly window, one the five-hour window. (The run of SWYD-42 ended `capped` for the other reason, the run's turn cap, which has been raised since.)
- **The log says when the limit ends.** The same event carries `resetsAt` for each window. `claude.usage_readings` already reads it, and the reading is stored as a `usage` event before the stage ends.
- **The gate that should wait forgets.** `start_stage_process` waits when the usage gate refuses, without using the run caps, and the owner can stop the run meanwhile. But `fresh_readings` drops a reading older than `usage.max_age_s` (900 s). With no fresh reading one stage of the agent may start, so a refused stage put back in the queue would start again after 15 minutes, be refused again, and go on so until the reset.
- **A cut-off session can be continued.** `Store.interrupt_stage` ends a `running` row as `failed` with a fixed output, and sends the run back to that stage with a text as the next prompt; `answer_unit` then starts the stage with `--resume`. It is built for a server that died (durable-runs R7) and used only there.
- **Continuing after a usage limit works.** Measured on 2026-12-24 with Claude Code 2.1.358: the `final_check` session of SWYD-47, refused by the weekly limit after 4 turns, was resumed after the reset (`--resume <id> --fork-session`, one turn, no tool). It answered with the ticket, the criterion and the files it had been reading.
- **`capped` never pushes.** `step_publish` pushes and opens a pull request only for `review_ready` and `checks_failed`. A capped run's commits stay on a local branch; the ticket comment names no branch to look at.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| U1 | A stage refused by the usage limit is not `capped`: it is cut off. Its row ends `failed` with a fixed output that says so (`LIMITED`, beside `INTERRUPTED`), and the run goes back to that stage to continue the same session, through `Store.interrupt_stage`. | Nothing about the work is wrong or used up, and the way to continue a cut-off session exists. A second way would be a copy. |
| U2 | U1 applies only when the refused window has a reset time in the future. Otherwise the stage is `capped`, as now. | Without a time there is nothing to wait for, and trying again at once would loop. |
| U3 | A reading at 100 % counts until its window resets, whatever its age; `max_age_s` applies to every other reading. A window whose status is `rejected` is read as 100 %. | A window that is used up stays so until it resets, unless a newer reading says otherwise. The newest reading of a window still wins, so a reset the owner redeems early is seen at the next reading and the run goes on. No new column: the readings are stored events, so the wait survives a restart. |
| U4 | The waiting run holds its slot, as a stage waiting at the gate does today. | Every run of the same agent is refused by the same gate, so the slot has no other use, except for a second agent (Q2). |
| U5 | The page and the ticket say what the run waits for: "waits for the claude weekly limit, resets 22:00". Once per wait, not per check. | A run that is quiet for days must not look stuck. |
| U6 | A run that ends `capped` with commits and a clean or dirty worktree, in a pipeline whose output is `pr`, is pushed and gets a **draft** pull request. The outcome stays `capped`. | The work is not lost and not hidden. A draft, because reviews are missing and it must not look ready. |
| U7 | The body of that pull request, and the ticket comment, name the cap that was reached and the stages that did not run. | "Capped" alone does not tell the owner whether anybody reviewed the diff. |
| U8 | A `capped` run with a pull request counts as one that waits for the owner, and the observer looks for its merge. | Otherwise the scheduler's limit on unreviewed work misses it, and it stays in Needs you after its merge. |
| U9 | `failed` and `stopped` runs are not changed: no push. | `failed` includes a push that was refused and a worktree that could not be made; `stopped` is the owner's own act. |

## 3. Data model

No new table and no new column.

```python
# runs/runner/recovery.py, beside INTERRUPTED and CONTINUE_PROMPT
LIMITED = "refused by the usage limit; its session is continued after the reset"
CUT_OFF = (INTERRUPTED, LIMITED)       # what resume_point and the lists of stages that ran compare a row's output with
LIMITED_PROMPT: str                    # "The usage limit stopped this session ... check whether your last step took effect ..."

# agents/drivers/claude.py
@dataclass
class StageRead:
    limited_until: int | None = None   # resetsAt of the refused window; None: no refusal, or no usable time
```

| Event | Change |
|---|---|
| `stage_limited` | **new**, warn, kept: `seq`, `name`, `window`, `resets_at` |
| `dispatch_refused` | unchanged: the gate's refusal while the stage waits |

## 4. Flow

```
stage process ends, the limit refused it (read.limited and an error result)
  limited_until in the future?  no  -> `capped`, as now
                                yes -> usage events stored (as now)
                                       interrupt_stage(seq, this stage, LIMITED, LIMITED_PROMPT)
                                       event stage_limited; one ticket comment
                                       advance goes on: pending_answer -> answer_unit -> --resume
start_stage_process: the usage gate refuses until resets_at (U3), then the stage starts
```

Order of the checks in `stage_status` is unchanged: the owner's stop, the guard, the wall-clock kill and the turn cap come first. A stage that was stopped by the owner while it was refused is `stopped`.

The turns of a cut-off stage count toward the run's caps, as those of every stage do. Time spent waiting does not, as now.

**A stage that wrote.** The author or fix session may have been cut off between an edit and its commit. The continuation prompt says to check `git status` and `git log` before repeating a step, as the one after a restart does. The test step runs only after a stage that succeeded, so it does not run on the half-made state.

**The end of a capped run.** `step_publish` treats `capped` like `checks_failed` for the push, with `draft=True` (`ensure_pr` has the argument) and without changing the outcome. A dirty worktree is a note, as now. A push that fails is a note and a `git_error`; the outcome stays `capped`, since the cap is what ended the run. A capped design run is not changed: `finish_design` returns before any push.

## 5. States

| Where the server dies | What the next start does |
|---|---|
| Before the row is marked cut off | The log has a `result` line, so `finalise_from_log` ends the stage; it must reach the same decision as a live stage, so the decision lives in `end_stage`, which both call |
| After it, before the continuation has a row | `pending_answer` is stored: the stage continues, and the gate still refuses until the reset (the reading is an event) |
| While it waits at the gate (row `queued`) | Today the run would end `failed`: `run_stage` clears the stored text in the transaction that makes the row, and `resume_point` refuses a run whose last row is an `answer:` stage that did not succeed. **This is a gap in the reuse**, and the wait is long enough to meet it: the build must keep the text until the process has started, and a restart must then go back to it. An owner's answer that waits at the gate has the same gap today |

## 6. How each part is checked

- A fake agent whose log ends as the real ones do (the `rate_limit_event` and result line of SWYD-47, without ids) with a reset 2 s ahead: the run ends `review_ready`, the stage has a cut-off row and a continued one, `--resume` was given the first session's id, and no stage ran twice.
- The same with a reset in the past, and with none: `capped`, one row, no loop.
- A reading at 100 % and 2 hours old refuses until `resets_at`; one at 80 % and 2 hours old does not count; a newer reading at 5 % ends the wait.
- The server dropped in each state of section 5, a second runner on the same database: one continuation.
- A run over its turn cap with commits: one push, one draft pull request, outcome `capped`, the body names the cap and the stages not run. With no commits: as before.
- The scheduler counts it, and the observer's merge takes it off Needs you.

## 7. Questions for the owner

- **Q1. Wait however long the reset is?** A weekly limit can be days away. *Recommendation:* yes, with no limit of its own. The run costs nothing while it waits, the page says until when, and Stop ends it.
- **Q2. Does a waiting run keep its slot?** *Recommendation:* yes for now (U4). It matters only once a second agent runs stages (SWYD-6).
- **Q3. A draft pull request for a run over a real cap?** The alternative is a push with no pull request. *Recommendation:* draft: it is where the test result and the missing stages can be read.
- **Q4. Restart from the page while a run waits.** The page refuses a restart while a run is active, so a wait of days would block it. *Recommendation:* allow it when every active run is waiting at the gate: the wait survives a restart once section 5's gap is closed.

## 8. Build order

| Piece | What | Depends on |
|---|---|---|
| L1 | The gate: a reading at 100 % counts until its reset, `rejected` is 100 % (U3) | nothing |
| L2 | The prompt of a continuation is kept until its process has started (section 5) | nothing |
| L3 | A refused stage is cut off and continued; the event, the page line and the comment (U1, U2, U5) | L1, L2 |
| L4 | The draft pull request of a capped run, the scheduler and the observer (U6 to U8) | nothing |
| L5 | A restart while every run waits (Q4) | L3 |

Not here: sending findings or a new instruction into a run that has ended (SWYD-59).
