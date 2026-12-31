# Send back a finished run with findings (SWYD-59)

A run has ended and its pull request is open. The owner, or a review made outside Switchyard, finds a defect. Today the only way on is to check out the agent's branch and commit by hand. **Send back** makes the owner's text the findings of a new run on the same branch, which fixes, reviews and checks again and pushes to the same pull request.

Status: accepted by the owner on 2026-12-24 (section 7). Section 8 says what is built.

Read with: `docs/designs/switchyard.md` S§7 (runs), `docs/designs/workflow.md` 6.3 (how a design is sent back), `docs/designs/durable-runs.md` R4 (the steps of a run's end), `docs/designs/usage-limit.md` U9 (drafts of capped runs).

## 1. What is true today

Read in the code on 2026-12-24.

- **An ended run stays ended.** `finish` records each step of the end in `run_steps`, and `step_end` sets `ended_at`, which also frees the claim on the task (`one_active_run`). `answer` needs a run that waits.
- **A second run of the same task starts over.** `gate_start` makes a new branch from `origin/<default_branch>`, and `gate_task` refuses a task that is not in a backlog or unstarted state. A task whose run has ended is in review.
- **A design can already go on, on its own branch.** For a design revision `gate_start` reuses the branch and the worktree, and `gate_task(ready=False)` does not ask for approval again. The pull request keeps one history.
- **The fix stage already takes findings.** `prompts/fix.md` has `{findings}`, filled from the read stages of the same run and its failing tests. `fix` runs only `on_findings`, and `final_check` only `after_fix`; both are judged on the rows of the run itself.
- **An open pull request is reused.** `ensure_pr` finds the open one of the branch before it makes one.
- **It is needed often.** A separate `/code-review medium` after the pipeline had passed found 12 defects worth fixing in five pull requests in a row (156, 158, 159, 160 and 161). Each was fixed by hand on the agent's branch, and those fixes had tests but no second review.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| B1 | Send back starts a **new run** on the same branch. The ended run is not opened again and its outcome does not change. | The end of a run is recorded once, step by step. Reopening it would have to undo those records, its summary and its figures. |
| B2 | The new run has a pipeline **derived** from the task's: the stage `findings_fix`, then the pipeline's other stages without its author stage (section 4). `findings_fix` is a copy of the first write stage whose `when` is `on_findings` (`fix` in `deliver`) with its own name and `when: always`; the owner's text is its findings. | A stage with its own name has its own place. An answer, a cut-off by the usage limit, a restart and the notes of a capped run all find a stage by its name and position, so they work with no case of their own. |
| B3 | All reviews run after `findings_fix`; if they find something, `fix` and `final_check` run too. | A fix of a finding is new code: in the five pull requests above, nobody reviewed it. |
| B4 | Reviewers see the whole diff of the pull request, not only the new commits. They also judge one more criterion, the last of the list: "Every finding the owner sent back is fixed" ("the assistant" where a project's assistant sent it back without a card, `assistant.md` 8.3), with the text. | The criteria are about the whole change, and a fix can break what was right before. Without the added criterion a run could end `review_ready` with two of three findings open and nothing saying so. |
| B5 | A run can be sent back when it has ended, is the newest run of its task, has an open pull request, and either ended `review_ready`, `checks_failed` or `capped`, or is itself a sent-back run that ended `failed` or `stopped`. The text is not empty. The other gates are those of a dispatch, without the approval and the task's state. | A send-back to a merged branch would push commits that reach nobody. A sent-back run that failed must not close the way back. The click is the owner's approval. |
| B6 | The new run uses the branch as it is, with local commits that were never pushed. A remote branch that is ahead is fast-forwarded into it; one that has diverged is refused. A worktree that was removed is made again on the existing branch. Nothing is reset or deleted. `worktree_setup` runs again, also in a reused worktree, so its commands must be repeatable (for a virtual environment `python3 -m venv --clear .venv`); when one fails there, the run's error and the ticket comment say that the worktree was reused and that the command must work a second time. A design revision or retry that reuses its worktree says the same. A worktree counts as reused when it was there at the claim, which the run's `worktree_reused` row records (`durable-runs.md` R4). | The owner may have committed to the branch. A design revision resets hard; here that could destroy the owner's work. |
| B7 | Uncommitted changes in the worktree refuse the send-back and are listed. The owner may then send back again with "hand these changes to the agent": the prompt of `findings_fix` names them and says to commit or undo each. | They are the owner's or were left by a stage that was cut off; Switchyard cannot tell which. A `capped` run often leaves some, so there must be a way on from the page. |
| B8 | **One branch waits for the owner once**: for its newest run with a pull request. A run that was sent back leaves Needs you and `max_unreviewed`; the new run takes its place when it ends, whatever its outcome. | Two runs of one pull request are one thing to read. |
| B9 | The new run writes `pr_created` with the known pull request when it starts, and the observer writes `pr_closed` on every ended run of the branch (of a merge: a run whose commits are not in it gets state `CLOSED`, not `MERGED`, `workflow.md` 5D.4). | A run that pushes nothing still belongs to that pull request: its merge must be seen for Mark done and for a workflow's child. |
| B10 | Just before the push the pull request is read again. If it is no longer open, nothing is pushed and no pull request is made: the run ends `failed` with a note that names the local branch. The merge of that pull request is not a gate crossing (`run_audit` says `merged_meanwhile`). | The owner may merge while the run works. `ensure_pr` would open a second pull request, which after a squash merge shows the merged commits again. |
| B11 | The title and the body of the pull request do not change. The run adds one comment, which says that it replaces the body's record of the reviews: the findings, the outcome, the last verdict (said to be older than the last commits when it is), and the run's notes: why it ended so, and what a capped run did not do. The text of a failed push is left out. After a push the pull request is a draft when the run ended `capped`, and ready when it ended `review_ready`; otherwise it stays as it is. A host that refuses the change to a draft (`gh pr ready --undo` depends on the plan) gives a note, and the comment still says what was not reviewed. | The body may have been edited by the owner. A pull request with commits that nobody reviewed must not look ready (`usage-limit.md` U9), and one that is complete must not look like a draft. |
| B12 | `remove_worktree` is refused while an active run has the same path. | Both runs use one worktree; removing it through the old run would delete the work of the new one. |
| B13 | No limit on the number of send-backs. | Each one is a click of the owner. Nothing sends back by itself: the laws forbid an unattended loop between agents. |
| B14 | A child of a design workflow can be sent back in the same way; the new run keeps `workflow_id` and `plan_id`. A workflow that is already `ready` stays so, also when the sent-back child ends `design_change`: the change is then said on the ticket and the design pull request. A child that ended `design_change` and a design run are refused, with the name of their own way back; a `ready` workflow has none, and the refusal says where the change is written. | The newest run of a child is what the workflow reads. |

## 3. Data model

```sql
ALTER TABLE runs ADD COLUMN sent_back_from TEXT;   -- the id of the run this one goes on from; NULL for an ordinary run
ALTER TABLE runs ADD COLUMN start_commit   TEXT;   -- the branch's tip when the run started; NULL for a run made before this column
```

`base_commit` keeps its meaning, what the diff is taken against. For a sent-back run it is the merge base of `origin/<default_branch>` and the tip of the branch, so a default branch merged in by the owner is not in the diff. "This run made commits" compares the head with `start_commit`, not with `base_commit`, which would be true before the run had done anything. "There is something to push" compares the head with the remote branch, so commits of an earlier run that never got there are pushed too.

| Event | Level | Data |
|---|---|---|
| `owner_action`, on the ended run | info, kept | `{action: "send_back", run: <the new run's id>, text: <the findings>, changes: [<uncommitted paths handed over>]}` |
| `run_started` | as now | `trigger: "send_back"` |

The text is stored once, in that event. The event, the row of the new run and its `pr_created` are written in one transaction, so a server that dies between them leaves all or none.

```python
# core/model.py: `configuration/config.py` refuses the name, and `runs/runner/sent_back.py` makes the stage
FINDINGS_FIX = "findings_fix"

# runs/runner/sent_back.py
def derive(pipeline: Pipeline) -> Pipeline | None: ...        # section 4; None when the pipeline has no `on_findings` write stage
def with_findings(task: Task, text: str) -> Task: ...         # the task with the criterion of B4 added last; not stored in the snapshot

# runs/runner/gates.py
def send_back(self, run_id: str, text: str, keep_changes: bool = False) -> dict: ...     # {"run_id"} or {"refused", "message", "changes"?}
```

`Runner.context(run)` is the one place that gives a run its task and pipeline; for a run with `sent_back_from` it applies both functions. `run_view` finds its pipeline by itself today and uses `context` instead. A stage named `findings_fix` in the config is refused by `config.py`.

## 4. The stages of a sent-back run

For `deliver`:

| Index | Stage | `when` |
|---|---|---|
| 0 | `findings_fix`, with the owner's text | `always` |
| 1, 2 | `defect_review`, `criteria_check` | `always` |
| 3 | `fix` | `on_findings`: 1 or 2 has findings, or the tests fail |
| 4 | `final_check` | `after_fix`: 3 ran |
| 5 | `second_review` | `always` |
| 6 | `second_fix` | `on_findings`, from 4 on |
| 7 | `second_final_check` | `after_fix`: 6 ran |

In general: `findings_fix`, then every stage of the pipeline in its order except the write stages whose `when` is `always`. The tests run after each write stage, as now. The turn and time caps of the run are the pipeline's. A pipeline with no `on_findings` write stage, or whose output is not `pr`, cannot be sent back, and the page says so.

When neither `findings_fix` nor `fix` made a commit, the run ends `checks_failed` with the note "no commit was made for the findings", also when the reviews pass: either the findings are still open or they were wrong, and the owner decides which.

## 5. The page and the API

- An ended run that can be sent back has **Send back** beside **Reviewed**: a text field and a button. A refusal is shown with its reason and keeps the text; one for uncommitted changes lists them and offers the choice of B7.
- `POST /api/runs/<id>/send_back {"text": "...", "keep_changes": false}`, at most 20,000 characters. The page, and any request with the server's token, sends back at once; a cross Origin is refused. A request that comes over MCP is a proposal (below).
- `MAX_BODY` in `web/__init__.py` is 16,384 bytes, less than 20,000 characters can need. It becomes 262,144: twelve bytes for each character, the most that JSON's escapes take, and room for the rest. Request changes of a design has the same limit of 20,000 and the same fault.
- Over MCP it is an action like `start_run`: the tool `send_back_run` proposes it, and nothing happens until the owner confirms it on the page, where the text is shown in full: a character that would not show is written there as `<U+XXXX>`, and the agent gets the text as it was proposed. The gates are checked again at the confirmation.
- The drawer of the new run says "sent back from run <id>" and shows the text.
- **Failing checks** (SWYD-91). An ended run whose open pull request has failing checks says so, with their names, in its row in Needs you and in its drawer (`failing_checks` in a run's view, from the pull requests the collector last read, so it can be up to a read old; a read that fails changes nothing, so it is then as old as the last read that worked). Pending and passing checks say nothing. The state also lists an ended run that is older than the newest ten while its checks fail and Needs you still holds it (not reviewed, superseded or merged, and no later run of the task ready for review), so that it has its row. A design run has no row of its own once its design has left designing and revising: the design's row in Needs you names the failing checks of the design pull request (`pr_failures` in the state, which a failed read does not change either), and has no Send back (B14). A design the owner has approved or stopped has no row, so Needs you says nothing about its checks. The Send back field of such a run starts with the names filled in (they are set by whatever reports the check and the text becomes a prompt, so a character that would not show is written as `<U+XXXX>`, a line break too, and a name is cut after 200 characters, in the warning line as well; the filled-in names stop at 10,000 characters, half the field's limit, and a last line counts the rest); the owner edits or empties it, and nothing is sent without a click (B13). Text the owner has changed, or pressed Send back with, is not filled in again. A run marked Reviewed does not come back to Needs you when its checks fail later; its drawer says it. The drawer offers Send back wherever it shows the warning, for a Reviewed run too: the same field as in Needs you, on one draft, so what is typed in either place shows in both. A field opened there stays when the checks pass. An open drawer is fetched again when the failing checks of a pull request change, also for a run that the state no longer lists. Of two fetches of a drawer, its first load included, one that is answered after a newer one has succeeded is dropped; a fetch that fails drops no other.

## 6. What this does not do

- It does not run `/code-review` as a stage. The pipeline already has a cold review, `defect_review`, and it missed the 12 defects of section 1. Whether its prompt, its cap or its input is the reason is not known. That is a measurement on those five diffs and a ticket of its own; adding a second reviewer before knowing would only add cost.
- It does not read comments from the pull request (section 7, answer 2).
- It does not merge the default branch into the branch. A conflict stays the owner's.

## 7. The owner's answers (2026-12-24)

1. **Review after a send-back:** all reviews (B3), not only `final_check`. It costs about 20 to 45 turns more per send-back, by the turns of the last runs, and it is the review those hand-made fixes never had.
2. **Where the findings come from:** the text field only. Comments on the pull request are not read: what the agent is told is exactly what the owner sees.
3. **Who may send back:** the page and a request with the token directly, MCP as a proposal the owner confirms. No setting lets MCP act without the confirmation: nothing needs it now, and it would let any MCP client spend the plan's usage.

## 8. Pieces

| Piece | Content | Checked by |
|---|---|---|
| B-1 | The columns, `derive` and `with_findings`, `send_back` with its gates and its route, the worktree (B1 to B7, B12), `pr_created` at the start, the pull request read again before the push (B10), `MAX_BODY` | Runner tests: every refusal of B5 and B6; the stage order; an answer, a usage-limit cut-off and a restart in `findings_fix`, and a restart before `criteria_check`, each with both reviews run after it; a removed worktree; a capped run with uncommitted changes; a merge during the run pushes nothing. Route tests: a cross Origin, an unknown run, a text of 20,000 characters |
| B-2 | The end and what follows it (B8, B9, B11, B14): one wait per branch, the observer, the comment, draft and ready | Runner and scheduler tests with the fake `gh`: two send-backs count once; a run with no commit whose pull request is merged is seen as merged; a capped send-back names the reviews that did not run and makes the pull request a draft |
| B-3 | The button, the text field, the choice of B7, the drawer line, the MCP tool `send_back_run` | Page tests, a test that the tool only proposes, and a check in a browser |

Each piece is one ticket and one pull request, in this order. After B-1 a send-back works through the API; B-3 puts it on the page. **B-1 is built** (SWYD-71), **B-2 is built** (SWYD-72) and **B-3 is built** (SWYD-73). The check in a browser was made before the merge: the button, the field, a refusal, handing over uncommitted changes and the drawer lines (not the card of a proposal).

*B-3 decisions made while building it.* The page offers Send back from what the store knows (`send_back` in a run's view: the run has ended, has a pull request not seen as closed, is the newest of its task, its outcome and its child's workflow allow it); the open pull request, the task and the usage are asked at the click, and a refusal there is shown under the field. A run whose pipeline has no `on_findings` write stage shows the reason where the button would be. A proposal over MCP is checked against the same store and config gates, and `send_back` checks every gate at the confirmation. It cannot set `keep_changes`: handing uncommitted changes to the agent is the owner's choice on the page. A refused confirmation spends the proposal, so its text is put into the field of the run's row, with the refusal and the uncommitted paths; a run with no row in Needs you has no such field.

*B-2 decisions made while building it.* The comment is a step of the run's end (`pr_comment`), posted for every sent-back run that reaches its end, also one that pushed nothing; when the local branch holds commits that the remote one lacks, the comment says so. "After a push" is a push of this run: a run with nothing to push changes neither draft nor ready, also when its head moved (reset, or pushed by the owner). The pilot measure of review time is counted on the newest run of the branch only. The pull request is read first and `gh pr ready` is called only when its draft state differs. A child's refusal (B14) has the gate `workflow`. A comment the host refuses is a note of the ticket's summary. The check of a child's workflow and the claim are made under the workflows' lock and under a second one, which the move to `rework` at a sibling's end takes: that move cannot take the first, which Stop holds while it waits for a child's end.
