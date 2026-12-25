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
| B2 | The new run starts at the pipeline's first write stage whose `when` is `on_findings` (`fix` in `deliver`). The owner's text is its findings. | It is what that stage and its prompt are for. The author's stage would start the task over. |
| B3 | After the fix, the pipeline's read stages with `when: always` run (`defect_review`, `criteria_check`), then the rest of the pipeline in its order. If they find something, `fix` and `final_check` run once more. | A fix of a finding is new code: in the five pull requests above, nobody reviewed it. |
| B4 | Reviewers see the whole diff of the pull request, not only the new commits. | The criteria are about the whole change, and a fix can break what was right before. |
| B5 | The gates are those of a dispatch, without the approval and the task's state. The click is the owner's approval. Added: the run has ended `review_ready`, `checks_failed` or `capped`; it is the newest run of its task; its pull request is open; the text is not empty. | A send-back to a merged branch would push commits that reach nobody. |
| B6 | Uncommitted changes in the worktree refuse the send-back, with their paths. A branch on the remote that is ahead is fast-forwarded into the worktree; one that has diverged is refused. Nothing is reset or deleted. | The owner may have committed to the branch or left work in the worktree. A design revision resets hard; here that could destroy the owner's work. |
| B7 | A sent-back run counts as reviewed: it leaves Needs you and `max_unreviewed`. The new run takes its place when it ends. | The owner has read it: that is what the text says. |
| B8 | The new run does not change the title or the body of the pull request. It adds one comment: the findings it was given, its outcome, and the last verdict. A draft made by a `capped` run is marked ready when the new run ends `review_ready`. | The body may have been edited by the owner. A draft that is now complete must not look incomplete. |
| B9 | No limit on the number of send-backs. | Each one is a click of the owner. Nothing sends back by itself: the laws forbid an unattended loop between agents. |
| B10 | A child of a design workflow can be sent back in the same way; the new run keeps `workflow_id` and `plan_id`. A workflow that is already `ready` stays so. A design run is refused with the text "use Request changes". | The newest run of a child is what the workflow reads. A design has its own way back. |

## 3. Data model

```sql
ALTER TABLE runs ADD COLUMN sent_back_from TEXT;   -- the id of the run this one goes on from; NULL for an ordinary run
ALTER TABLE runs ADD COLUMN start_commit   TEXT;   -- the branch's tip when the run started; NULL for a run made before this column
```

`base_commit` keeps its meaning, what the diff is taken against. For a sent-back run it is the merge base of `origin/<default_branch>` and the tip of the branch, so a default branch merged in by the owner is not in the diff. "The run made commits" compares the head with `start_commit`, not with `base_commit`, which would be true before the run had done anything.

| Event | Level | Data |
|---|---|---|
| `owner_action`, on the ended run | info, kept | `{action: "send_back", run: <the new run's id>, text: <the findings>}` |
| `run_started` | as now | `trigger: "send_back"` |

The text is stored once, in that event. The event and the row of the new run are written in one transaction, so a server that dies between them leaves both or neither. `reviewed_runs` counts `send_back` as it counts `reviewed`.

```python
# runs/store.py
def findings_given(self, run) -> str | None: ...     # the text of the send_back event of run["sent_back_from"], for this run

# runs/runner/gates.py
def send_back(self, run_id: str, text: str) -> dict: ...     # {"run_id"} or {"refused", "message"}, as dispatch
```

## 4. The stages of a sent-back run

The order comes from the pipeline and is computed, not configured. For `deliver`:

| Position | Stage | Runs |
|---|---|---|
| 1 | `fix`, with the owner's text as the findings | always |
| 2 | `defect_review`, `criteria_check` | always |
| 3 | `fix` | when 2 has findings or the tests fail |
| 4 | `final_check` | after 3 |

The tests run after each write stage, as now. `on_findings` and `after_fix` are judged on the rows after the opening fix, else the opening fix alone would make `final_check` run. The turn and time caps of the run are the pipeline's.

A position (`next_stage`) is an index into the pipeline, and `fix` is there twice, so the opening fix has its own phase, `sent_back`, before `stages`. `RUN_PHASES` gains it, and `resume_point`, which checks that the stages that ran are the ones before the position, takes the opening fix as the first of them; a restart then goes on as for any other stage. A pipeline with no `on_findings` write stage cannot be sent back, and the page says so.

An opening fix that makes no commit ends the run `checks_failed` with the note "the fix stage made no commit for the findings". It is not a pass: the findings are still open.

## 5. The page and the API

- An ended run that can be sent back has **Send back** beside **Reviewed**: a text field and a button. A refusal is shown with its reason and keeps the text.
- `POST /api/runs/<id>/send_back {"text": "..."}`, at most 20,000 characters. The page, and any request with the server's token, sends back at once; a cross Origin is refused.
- Over MCP it is an action like `start_run`: the tool `send_back_run` proposes it, and nothing happens until the owner confirms it on the page, where the text is shown in full. The gates are checked again at the confirmation.
- The drawer of the new run says "sent back from run <id>" and shows the text.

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
| B-1 | The columns, `send_back` with its gates and its route, the opening fix and the stage order | Runner tests: every refusal of B5 and B6; the order of section 4; a server that dies in the opening fix goes on; no commit gives `checks_failed`. Route tests: a cross Origin, an unknown run, a refusal |
| B-2 | The end: `start_commit`, the pull request comment, the draft marked ready, the child of a workflow | Runner tests with the fake `gh` |
| B-3 | The button, the text field, the drawer line, the MCP tool `send_back_run` | Page tests, a test that the tool only proposes, and a check in a browser |

Each piece is one ticket and one pull request. After B-1 and B-2 a send-back works through the API; B-3 puts it on the page. None is built yet.
