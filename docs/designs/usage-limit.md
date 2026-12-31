# A run that hits the usage limit or a cap (SWYD-64)

A run whose stage is refused by the plan's usage limit waits for the reset and goes on. A run that really reached a turn or time cap ends `capped`, as now, but its commits reach a draft pull request. This document is the design; section 8 says what is built. On 2026-12-24 the owner accepted the recommendation of every question in section 7.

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
| U1 | A stage refused by the usage limit is not `capped`: it is cut off. Its row ends `failed` with a fixed output that says so (`LIMITED`, beside `INTERRUPTED`) and with its turns, tokens and cost, and the run goes back to that stage to continue the same session, as it does after a restart. | Nothing about the work is wrong or used up, and the way to continue a cut-off session exists (`pending_answer`, `answer_unit`, `--resume`). |
| U2 | The refusal is stored as a fact of the agent: an event `stage_limited` with the time to wait until, written in the same transaction as the cut-off. `until` is the later of the reset time and the time of the refusal, plus 60 s. | The usage readings cannot carry it: they are dropped after `max_age_s`, they know two windows only, and they are not stored when a stage is finalised from its log. The margin covers a clock that runs ahead of the service, and a reset that passed while the server was down. |
| U3 | While an agent has a `stage_limited` whose `until` is ahead, the usage gate refuses it. One function answers this, and every place that starts a session asks it: a stage, a dispatch and an assistant's start (until SWYD-120, the Ask box). | The route that starts a session outside a stage filters readings by age in its own code, so it would start a session that is refused at once. |
| U4 | The wait ends early when a newer reading of the refused window is under 100 %, or when the owner presses **Try now**. | A reset the owner redeems early is seen by the status-line snapshot, but that is optional and no stage runs to bring a reading. Without a button such an install would wait for nothing. |
| U5 | A refusal that names no reset time is `capped`, as now. So is the fifth cut-off of one stage since the last Try now. | Without a time there is nothing to wait for; the bound stops a loop that nobody foresaw, and a refusal after Try now is one the owner asked for. |
| U6 | The waiting run holds its slot, as a stage waiting at the gate does today. | Every run of the same agent is refused by the same gate. It matters once a second agent runs stages (SWYD-6). |
| U7 | The page and one ticket comment say what the run waits for: "waits for the claude weekly limit, until 22:01". Once per wait. | A run that is quiet for days must not look stuck. |
| U8 | A server that stops in order leaves a waiting stage as it is; only the owner's Stop ends the run. The page allows a restart while every active run is waiting. | `Runner.shutdown` sets the same flag as Stop, so today it would end the run `stopped`. |
| U9 | A run that ends `capped` with commits, in a pipeline whose output is `pr`, is pushed and gets a **draft** pull request. The outcome stays `capped`. | The work is not lost and not hidden. A draft, because reviews are missing and it must not look ready. |
| U10 | The body of that pull request, and the ticket comment, name the cap, the stages that did not run, and whether the tests and the last verdict are of the last commits. | A `fix` stage may commit and then hit its cap: the test row and the verdict before it say nothing about those commits. |
| U11 | A `capped` run with a pull request counts wherever a `checks_failed` one does: the scheduler's unreviewed work, the observer, and `Workflows.child_merged`. Its merge also makes the child done for `Workflows.check_ready`, as that of a `checks_failed` one does (since SWYD-79 `child_merged` and `check_ready` count a seen merge of any run of a child: workflow.md 5D.4). | Otherwise its merge is not seen, the children that depend on it stay blocked, and the workflow never becomes `ready`: a merged child cannot run again. |
| U12 | A capped child whose last write stage says `## Design change needed` is not pushed; the text goes into the ticket comment, which also names the local branch that holds the commits. The outcome stays `capped`. When the last write stage is the capped one and does not say it, the last write stage that succeeded decides: its heading still holds the push back, also when the capped stage committed. | The author said the work is wrong; workflow.md P2e-2 pushes nothing in that case. A stage that was cut off gave no final report, so nothing says that its commits settled the note; the owner decides from the branch. |
| U13 | `failed` and `stopped` runs, and capped design runs, are not changed: no push. | `failed` includes a push that was refused and a worktree that could not be made; `stopped` is the owner's own act. |

## 3. Data model

No new table and no new column.

```python
# runs/runner/recovery.py, beside INTERRUPTED and CONTINUE_PROMPT
LIMITED = "refused by the usage limit; its session is continued after the reset"
CUT_OFF = (INTERRUPTED, LIMITED)       # what resume_point compares a row's output with
LIMITED_PROMPT: str                    # the usage limit stopped this session; check whether the last step took effect, then go on
LIMIT_MARGIN_S = 60
CUT_OFFS_MAX = 5                       # of one stage of a run

# agents/drivers/claude.py
@dataclass
class StageRead:
    limited_window: str | None = None  # rateLimitType of the refusal, known window or not
    limited_until: int | None = None   # its resetsAt; None: no refusal, or no usable time

# runs/runner/gates.py
def limited(self, agent) -> dict | None:       # {window, until} of the stage_limited in force with the latest until, else None
def limit_wait(self, run_id, stage) -> dict | None:   # {agent, window, until, text} while the run's queued stage waits for it; `run_view.waits`
```

| Event | Level | Data |
|---|---|---|
| **new** `stage_limited` | warn, kept | `seq`, `name`, `agent`, `window`, `resets_at`, `until` |
| `owner_action` | as now | `{action: "try_now", agent}`: a `stage_limited` older than it is not in force |
| **new** `limit_wait` | info, kept | `seq`, `agent`, `window`, `until`: the ticket was told of the wait of the stage row `seq` |

**Try now and the ceiling.** The refused stage stored a reading of 100 % that is fresh for `max_age_s`, so the ceiling would hold the stage that Try now was pressed for. A reading of 100 % of a window whose refusal Try now set aside therefore counts only when it says something newer than the press: printed after it, or, without `printed_at`, seen after it with a later `resets_at`. One of our own readings that was stored before the press is never newer, whatever the times say: the order of the events decides, because a system clock can be set back. When the refusal named no window, or one that is neither of the two we read, every full reading is set aside, until one is printed after the press. A reading under 100 % still meets its ceiling. A stage that is refused again writes a new `stage_limited`, which is in force. An assistant's start sets the same readings aside. So does `auto` (workflow.md 5E), which shares the gate's readings: a reading set aside does not trigger `low_at_pct`, and the stage may start on the base or the high model.

**What a waiting run says.** The row and the drawer write "waits for the <agent> <window> limit, until <time>" (`five-hour`, `weekly`, else the CLI's own name of the window) in place of the stage's clock and caps; a queued stage has no output time, so it is never flagged as quiet. The ticket gets the same words once per wait: a wait is that of one stage row's `seq`, which a restart keeps. A comment the tracker refuses is tried again at the next start; whatever else stops the comment is a `background_error`, and the stage goes on waiting. While the comment is posted and marked the run counts as busy, so no restart from the page begins, and an orderly stop of the server waits for both; a server that dies between the two posts it again at the next start. `POST /api/runs/<id>/try_now` is the page's only and answers 409 when the run does not wait for a limit.

A `stage_limited` of the agent is in force when its `until` is ahead, no later `try_now` names the agent, and no reading of the same window printed after it is under 100 %. A stage is read at its end, so its reading may be older than the refusal of a stage beside it: `printed_at` (the `written_at` of the log line) says how old the figure is, and the newest reading of a window is chosen by it. A reading without it (the status-line snapshot, whose time is that of the drawing and not of the figure) ends the wait only when its `resets_at` is later than that of the refusal; a reset redeemed early that keeps the same `resets_at` is seen only when a stage that is still running prints a figure, else it needs Try now. A refusal that a later line of the same stage takes back (the window is allowed again) is no refusal. `limited` answers with the one in force that has the latest `until`: two runs may be refused side by side in different windows, and a later, shorter wait does not replace a longer one.

## 4. Flow

```
end_stage (a live stage, and one finalised from its log: one decision for both)
  read.limited and an error result, limited_until known, this cut-off of the stage not the CUT_OFFS_MAX-th?
    no  -> `capped`, as now
    yes -> one transaction: the row with all its figures, status failed, output LIMITED
                            the position back at this stage, pending_answer = LIMITED_PROMPT
                            the event stage_limited
           one ticket comment; advance goes on: pending_answer -> answer_unit -> --resume
start_stage_process: the gate refuses while limited(agent); then the stage starts
```

The checks of `stage_status` keep their order: the owner's stop, the guard, the wall-clock kill and the turn cap come first. `Store.interrupt_stage` is not used here: it writes no figures, and only to a row that is still `running`.

The turns of a cut-off stage count toward the run's caps, as those of every stage do. Time spent waiting does not, as now.

**A stage that wrote.** An author or fix session may have been cut off between an edit and its commit. The continuation prompt says to check `git status` and `git log` before repeating a step. The test step runs only after a stage that succeeded, so it does not run on the half-made state.

**The end of a capped run.** `step_publish` treats `capped` like `checks_failed` for the design-change check and the push, with `draft=True` (`ensure_pr` has the argument) and without changing the outcome. A dirty worktree is a note. A push that fails is a note and a `git_error`; the outcome stays `capped`, since the cap is what ended the run. Whether the tests and the last verdict are of the last commits is told by commit, not by time: `stage_ended` carries `head`, the commit the stage left, and the end of the run compares it with the branch. A capped stage's event also carries `cap`, the cap in words. A capped `fix` that does not say `## Design change needed` was cut off, so it settles no such note of the author stage before it: that run is not pushed.

## 5. A server that stops while a run waits

The waiting stage has a row `queued` and no process. Before L1 its text was gone (`run_stage` cleared `pending_answer` in the transaction that makes the row) and `resume_point` refuses a run whose last row is an `answer:` stage that did not succeed, so the run ended `failed`. An owner's answer that waits at the gate had the same gap.

| Where the server stops | What the next start does |
|---|---|
| Dies before the cut-off is stored | `finalise_from_log` reads the refusal from the log and `end_stage` decides as for a live stage. A reset that has passed meanwhile gives `until` = now + 60 s |
| Dies after it, no row for the continuation yet | `pending_answer` is stored: the stage continues, and `limited` still refuses until then |
| Dies while the continuation waits (`queued`) | The text is still stored, because it is cleared when the process has started and not before; the `queued` row is dropped and made again |
| Dies when the continuation's process has started and before its row says so (`queued`, no pid) | The text is still stored and was not given to that process: `run_stage` writes the prompt to its stdin only after the row says `running`. So the stage is made again as in the line above, and the session gets the text once. While that process is still in the worktree the run is not resumed: an answer is asked for again, and `Runner.answer` refuses while a process of the session runs there (`session_running`), so no second agent starts beside it; any other continuation fails the run |
| Stops in order (Ctrl-C, a restart from the page) | `Runner.shutdown` marks each active run the owner has not stopped as closed (`Active.closed`) before it wakes the waiting threads. A thread woken at the gate in a closed run leaves the row and the text as they are and ends without `finish`. Then as the line above |
| The owner presses Stop | The run ends `stopped`, as now |

**The restart from the page.** `Runner.begin_restart` checks that every active run waits at the gate (`Runner.busy`) and sets `restarting` under `start_lock`, the lock under which a stage passes the gate and starts, so none does between the two. From then on no stage leaves the gate and Stop is refused until the server is back. A run at the gate goes on by itself at the start, so the restart is refused, with the reason, when the saved config would make that start fail it: its project or pipeline is gone, its stages changed, or the config needs a new selftest; and when its worktree is gone or a process (the owner's shell, for one) is open in it (`Runner.stranded`). A check that fails partway restarts nothing and lets the stages go on. Stopping a workflow is refused, and the workflow left as it is, when its run cannot be stopped because the server is stopping or restarting.

**An answer that cannot be used at the start** (a stale selftest marker, a worktree that is gone) puts the run back to waiting for the owner, as one whose stage had no row does (durable-runs D4). A stage that ends without a process (Stop, a prompt that cannot be made) takes its text with it.

## 6. How each part is checked

- A fake agent whose log ends as the real ones do (the `rate_limit_event` and the result line, without ids): the run ends `review_ready`, the stage has a cut-off row with its figures and a continued one, `--resume` was given the first session's id, and no stage ran twice. The clock of the runner is a parameter, so no test waits for the margin.
- A refusal in a window that is not one of the two known ones waits too. One with no reset time is `capped`. The fifth cut-off of a stage is `capped`.
- `limited`: in force with every usage reading too old; ended by a newer reading under 100 %, by `try_now`, and by the time. An assistant's start is refused while it is in force.
- Each row of section 5, with a second runner on the same database: one continuation, no lost text, no run ended.
- A run over its turn cap with commits: one push, one draft pull request, outcome `capped`, and a body that names the cap and the stages not run. With a `fix` stage that committed and was capped, the body says that the tests and the verdict are older than the last commits. With no commits: as before. With a design change: no push, the text in the comment.
- The scheduler counts it, the observer's merge takes it off Needs you, and a child that depends on it can start after the merge.

## 7. Questions, decided by the owner on 2026-12-24

- **Q1. Wait however long the reset is?** Yes, with no limit of its own. The run costs nothing while it waits, the page says until when, and Stop ends it.
- **Q2. Does a waiting run keep its slot?** Yes for now (U6).
- **Q3. A draft pull request for a run over a real cap?** Yes (U9).
- **Q4. A restart from the page while every active run waits?** Yes (U8).

## 8. Build order

| Piece | What | Depends on |
|---|---|---|
| L1 (built, SWYD-67) | A waiting stage survives a stop of the server: the text is kept until the process has started, the orderly shutdown, the restart from the page (U8, section 5's last four rows) | nothing |
| L2 (built, SWYD-69) | The refusal is read and stored, the stage is cut off and continued, `limited` in the gate and in Ask (U1 to U3, U5). `limited` ends by the time and by a newer reading (U4's first half); `try_now` has no writer until L3, which adds both | L1 |
| L3 (built, SWYD-70) | The page line, the ticket comment and Try now (U4, U7) | L2 |
| L4 (built, SWYD-68) | The draft pull request of a capped run, its body, the scheduler, the observer and the children (U9 to U13) | nothing |

Not here: sending findings or a new instruction into a run that has ended (SWYD-59).
