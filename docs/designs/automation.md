# Automation: what runs without a click

Status: built: `auto_dispatch`, `auto_done` (M1, SWYD-109), `auto_approve` (M2, SWYD-110), `trust_tracker` (SWYD-111), the second review of M3 (SWYD-121) and `auto_merge` (M3, SWYD-123). The assistant's merge permission (`assistant.md` 8.3) is not built.

## 1. What the owner asked for

The gates are the owner's choice. Work that wants to be automatic can be, from a task to a merged and closed one.

## 2. Settings

Per project, each off by default, each a guarded setting:

```python
auto_approve:  bool = False   # exists (M2)
auto_dispatch: bool = False   # exists: the scheduler starts approved tasks
auto_merge:    bool = False   # exists (M3): needs auto_dispatch's states
auto_done:     bool = False   # new: needs state_done
trust_tracker: bool = False   # exists (SWYD-111): not an automation; the owner's statement about who writes tasks (section 3)
```

The scheduler's pause stops all four. Its limits (`max_auto_runs_per_day`, `max_unreviewed`) and the usage ceilings hold as today. Each automatic act writes a `policy_action {action, ref, run_id, reason}` event, and each refusal to act says why on the task, once.

## 3. Approve

The scheduler records an `approvals` row with `by = "policy"` (the table has the value already, `workflow.md` 5F.1) for a task that:

- is open in an **unstarted** state, not the backlog, which stays the place for work that waits;
- has acceptance criteria;
- has no approval row: a withdrawn task stays withdrawn, and an owner's approval that lapsed stays lapsed. A policy approval that lapsed is recorded again;
- is **trusted**: the adapter says so, or it says nothing and the project's `trust_tracker` is on. Both default to no, so without the owner's statement an adapter that says nothing never gets automatic approval.

```python
Task.trusted: bool | None = None   # the adapter's answer; None: it does not say. GitHub: True only in a repository known to be private (rule G5's test)
Project.trust_tracker: bool = False   # guarded; read only where Task.trusted is None
```

"Trusted" means only the owner's people can write tasks there. It is an optional boolean of a task in the tracker protocol (`switchyard.md` 6.3); an answer without it says nothing, and `null` or another type is refused.

| Adapter | Answers `trusted` | Basis | Effect of `trust_tracker` |
|---|---|---|---|
| GitHub Issues | always: yes on a repository known to be private, for an issue whose `author_association` is `OWNER`, `MEMBER` or `COLLABORATOR`; else no | the test of rule G5 (`github-tracker.md`), from the repository's own answer; unknown visibility is not trusted. The author counts too, since the repository may have been public when the issue was opened | none |
| Plane | never | the adapter reads every work item of the project and nothing it reads limits who wrote one | its tasks are trusted |
| `local` | never | the adapter reads whatever file it is given and checks neither its owner nor its permissions | its tasks are trusted |
| a custom adapter | its own answer, or none | whoever writes it says who can write its tasks | only for a task it gives no answer for |

**`trust_tracker`** (SWYD-111). Switchyard cannot know who may write a task in a Plane project; the owner can. Turning it on states that only people the owner trusts can create or edit tasks in this tracker project, and the settings page says so. It never overrides an answer the adapter gives, so it cannot widen GitHub trust: the GitHub adapter always answers, however its command is written, and the visibility and author checks stay. The setting is read by `auto_approve` only: not `plan_approved`, the ready label or rule G5. Every other condition above still holds, and a task trusted this way that is refused gets the ticket comment. The statement is about one tracker project, so while `trust_tracker` is on a save that changes `tracker_project`, otherwise a free setting, is guarded: the owner confirms it, and the setting stays on for the new project. Turning `trust_tracker` off, like turning `auto_approve` off, leaves the approvals already recorded; Withdraw takes one back.

A task Switchyard created from a proposal or a design is never approved by this setting, also when its own approval failed at creation: it is recognised by the `task_ref` the store holds for proposals and workflow children, and by the marker Switchyard writes on every task it creates (a crash, or a tracker answer that failed, can leave the store without the ref). Approving those without a click is `workflow.md` 5F.4, which keeps code-writing work with the owner. A design's piece gets no refusal either: the design's approval is its approval, and nothing waits for another. A proposal's task gets none while the proposals are being approved (it exists a moment before its approval is recorded); one whose approval failed gets it at a later tick.

**How.** The scheduler does this at its tick (`runs/autoapprove.py`), before it dispatches, and only while it is not paused and the last check for gate crossings worked. It chooses from the tasks as last listed, at most 5 a tick, the least recently attempted first, and reads each again from the tracker (a `list` that leaves out brief and criteria cannot say whether a policy approval lapsed, so such a task with one is read too): the conditions are judged on that read, and on the approval row as it is under the lock a withdrawal is written under, so a click made meanwhile is not written over. The approval is recorded and mirrored as a click's is (`workflow.md` 5F.1), with `rule = "auto_approve"` and no `owner_action`. Turning the setting off leaves the approvals it recorded; Withdraw takes one back.

A task a model wrote (`assistant.md` 8.3, Its own tasks) is never approved by this setting either.

A policy approval that lapses because the task's text changed is recorded again, and with `auto_dispatch` that edit lets the scheduler run the task again, as an owner's new approval would.

**Answers.** An approval writes `policy_action {action: "approve", ref, run_id: null, reason}`, in the transaction of its `approvals` row. A refusal is one of: Switchyard created the task; it is not trusted; it has no acceptance criteria. It writes `policy_action {action: "refuse approve", ...}` once per task and reason, and the page shows the reason on the task while it holds. A trusted task also gets a ticket comment with the reason; the event is written when the tracker has taken it. The comment is claimed in the store (`refusal_comments`) before it is posted and the claim is given up when the post fails, so a failed event write or a server that dies does not post it twice; a server that dies between the claim and the post leaves it unposted, since the tracker protocol cannot read comments back, and the event and the page still say why. A task that is not trusted gets no comment: anyone may have written it, and a public repository would be commented on issue by issue. A task in the backlog or a started state, one with an approval row, and one the tracker already marks ready get no refusal.

## 4. Merge

After a run ends, Switchyard merges its pull request when all hold:

| Condition | Source |
|---|---|
| the outcome is `review_ready` and the last verdict has no failing line | the run |
| a project with `tests` has a `passed` test row for the head commit; no row is not a pass | `test_runs` |
| the diff touches nothing in `.claude/`, the hooks directory (relative or absolute) or `.github/`, and that check itself ran | a new check: today's warning does not cover workflow files |
| no open finding | the run's summary |
| the pull request's head is the commit the reviews saw | `gh pr merge --match-head-commit` |
| its checks are passing, 10 minutes or more after the push, so that late checks have appeared; every check the branch requires is among them | `gh pr view`, `statusCheckRollup` and `mergeStateStatus` `CLEAN` |
| it is not a design's pull request | the owner's design approval stays |
| the head commit is the one the last review saw: no write stage changed it since | the run's `stage_ended` events |
| the run's last audit found no gate crossing and no error | `run_audit` |
| no review on the pull request requests changes | `reviewDecision`, `latestReviews` |
| with no project `tests`, at least one check succeeded: skipped and neutral ones alone are not a pass | `statusCheckRollup` |

Because the last check is not given a second review's findings one by one, a run whose second review found something has open items and is not merged by this setting.

It never passes `--admin`. Tried on a private scratch repository (2026-12-30, `gh` 2.45.0, an admin login, a required check that never reported): under classic branch protection without `enforce_admins`, `gh pr merge` refused, but `PUT /repos/{owner}/{repo}/pulls/{n}/merge` merged, so the refusal is the client's and GitHub does not stop this login; `mergeStateStatus` read `BLOCKED` there, never `CLEAN`. Under a ruleset with no bypass actor both were refused (`mergeStateStatus` read `UNKNOWN` ten seconds after the ruleset was turned on). M3 therefore judges `mergeStateStatus` and the checks itself, merges only with `gh pr merge`, and does not count on GitHub to refuse. A repository with no checks qualifies only if the project has `tests` that passed and no check has appeared for 10 minutes. A condition that does not hold leaves the pull request for the owner, with the reason on the run's card. Agents still hold no credential: Switchyard merges.

**As built** (SWYD-123, `runs/automerge.py`). The scheduler does this at its tick, after the observer, while it is not paused and the last check for gate crossings worked; it looks again right before a merge, for crossings, the pause and a run of the task made meanwhile. Git and GitHub are read without Pause's lock, so Pause does not wait for them; the lock is held for that last look and while the merge command starts, so once Pause has answered no further merge is sent (one already sent goes on). It judges the pull requests that wait for the owner (5D.4: not merged or closed, not superseded, of a run that ended less than 30 days ago), at most 5 a tick, the least recently judged first. A run that ended before the setting was turned on is judged like any other. In addition to the table:

- The run is the task's newest and no run of the task is active. The pull request is open, not a draft, into the default branch and from the run's branch.
- **The second review** (section 7) is: the run's pipeline, as configured now, has at least two read stages with `work = "review"` that always run, and each of them succeeded in the run. A pipeline that does not say so does not qualify.
- **No open finding**: the open items of the run's summary (`switchyard.md` 6.5), so an `UNVERIFIABLE` criterion holds the merge too, and no finding of a read stage that no fix was given (no `on_findings` write stage judged on it, by its `since`, succeeded after it), which the summary does not list. A write stage that always runs is not a fix.
- **The head** is the commit the run ended at; the last verdict, and the passed test row of a project with `tests`, are of that commit. The 10 minutes are counted from the run's end, which is after the push.
- **The diff** is read from git, from the merge base of `origin/<default_branch>` (fetched first) to the head, a renamed file under both names, without regard to case. The hooks directory is `core.hooksPath` as written and with its links resolved; with `core.hooksPath` unset nothing is merged.
- **The merge** is `gh pr merge --squash --match-head-commit <head>` with a subject (the pull request's title) and a body of Switchyard's, neither of which closes an issue, so the commits' messages are not the squash commit's. A repository that does not allow squash merges is not merged. With a merge queue `gh` only queues the pull request; it is not sent again. A merge `gh` did not take is sent again after 10 minutes, then after twice as long at each failure, up to a day; GitHub is not read for that run meanwhile. The count is in memory, so a restart sends it once more at once.

**Answers.** A merge command that `gh` took writes `policy_action {action: "merge", ref, run_id, reason}`. A condition that does not hold writes `policy_action {action: "refuse merge", ...}`, once per run and reason. What may hold by itself at a later tick (the 10 minutes, pending checks, a merge state GitHub has not worked out, a read that failed) is said on the card and in the log, with no event; a failed read or merge is also a `git_error`, throttled to one in 5 minutes. The card shows the reason as last judged, not while paused; the run's drawer shows it too, and a design's row says why a design's pull request is not merged.

**A merge that was not recorded when it was sent** (`gh` timed out after GitHub took it, or the process or the event write failed afterwards): the squash commit's body names the run (`(Switchyard run <id>)`). When the observer has recorded the pull request of a run of a project with `auto_merge` as merged and the run has no `merge` record, `origin/<default_branch>` is fetched and searched for that line, and a commit that holds it writes the `merge` `policy_action`, also while paused. Without it the merge was not Switchyard's, and nothing is written.

## 5. Done

When the observer records a merge into the default branch (`workflow.md` 5D.4), Switchyard does what Mark done does (5D.7). A design's own pull request never counts: the parent of a workflow is done only when the workflow is `ready` (every piece merged).

`auto_done` needs `state_done`; a config that turns it on without one is refused. The scheduler does this at its tick, after the observer (`runs/autodone.py`), and only while it is not paused. The checks are Mark done's: the task is not closed already, the run's branch has a pull request merged into the default branch, read again now, and for a design's piece none that is open. The run read is the one Mark done reads; a task with an active run waits for its end.

**Only merges recorded while the setting was on.** What counts is when the observer recorded the merge, not when it was merged. `state_dir/auto_done.json` holds for each project with the setting on the newest `pr_closed` event there was when the setting was first seen on, at the server's start before the observer looks at anything; only later ones are acted on. The entry stays across restarts and is removed at a start with the setting off, so turning it on moves no older merged task, also across a restart. A missing or malformed file starts again from now. A file that cannot be read is left as it is: the failure is recorded, and nothing is moved until it can be read. A merge recorded while the scheduler was paused is acted on after Resume. A merge that happened before the setting was on and that the observer had not yet recorded counts as recorded while on.

**Once per merge.** The same file holds, per task, the newest merge record that was answered and every pull request answered so far, all the merged ones of a branch. A task the owner reopens is not closed again by any of them, whether this setting or the owner's Mark done closed it. A task that is found closed already, by hand or by the tracker, is answered the same way, with no event and no comment. An answer the file cannot take is held in memory, counts, and is written at a later tick; a restart before then loses it.

**Answers.** A move writes `policy_action {action: "mark done", ref, run_id, reason}` and a ticket comment that says the project's setting did it, not the owner. A check that fails is a refusal: `policy_action {action: "refuse mark done", ...}` and a comment with the reason, once; the task stays for Mark done. A tracker or `gh` failure answers nothing: it is tried again at a later tick, and its event is throttled to one in 5 minutes. When the move was made and only its comment failed, the file keeps the comment and it is posted at a later tick, while the scheduler is not paused and the setting is still on.

**A design's parent** is moved when its newest workflow is `ready`, every piece that is not dropped has a recorded merge into the default branch, at least one of them recorded while the setting was on, and each is read again. `ready` alone is not enough, since it also covers a piece whose run ended `review_ready` and is not merged (`workflow.md` 6.3). While a task has a workflow that is not `stopped` or `failed`, no other merge of the task moves it.

## 6. What this changes in the rules

`switchyard.md` section 1 and `workflow.md` 5B.3, 5D.7 and 5F.4 say Switchyard never merges and never sets a closed state. Both become: only under the project's setting. M1 changes what they say about Done, M2 what they say about approval (also `workflow.md` 5F.1), M3 what they say about merging. The engineering laws Switchyard's own agents follow reserve Done for the user; a project that turns `auto_done` on is that user's choice for that project.

## 7. Risk

With all four on, a task written in the tracker reaches the default branch with no person reading the code. Cold review is not a guarantee: on 2026-12-28 and 29 a second review after the pipeline passed found important defects in several of Switchyard's own pull requests, one of them a path to losing uncommitted work. So `auto_merge` should follow a second review stage in the pipeline, and is built last. The standard `deliver` pipeline has that stage (SWYD-121, `switchyard.md` section 6.5); a project's own pipeline has it only if its owner adds it.

## 8. Slices

| Slice | Content |
|---|---|
| M1 | `auto_done` |
| M2 | `auto_approve` and `Task.trusted` |
| M3 | a second defect review in the standard pipeline, then `auto_merge` |
