# Automation: what runs without a click

Status: proposed. Nothing here is built except `auto_dispatch`.

## 1. What the owner asked for

The gates are the owner's choice. Work that wants to be automatic can be, from a task to a merged and closed one.

## 2. Settings

Per project, each off by default, each a guarded setting:

```python
auto_approve:  bool = False   # new
auto_dispatch: bool = False   # exists: the scheduler starts approved tasks
auto_merge:    bool = False   # new: needs auto_dispatch's states
auto_done:     bool = False   # new: needs state_done
```

The scheduler's pause stops all four. Its limits (`max_auto_runs_per_day`, `max_unreviewed`) and the usage ceilings hold as today. Each automatic act writes a `policy_action {action, ref, run_id, reason}` event, and each refusal to act says why on the task, once.

## 3. Approve

The scheduler records an `approvals` row with `by = "policy"` (the table has the value already, `workflow.md` 5F.1) for a task that:

- is open in an **unstarted** state, not the backlog, which stays the place for work that waits;
- has acceptance criteria;
- has no approval row: a withdrawn task stays withdrawn, and an owner's approval that lapsed stays lapsed. A policy approval that lapsed is recorded again;
- is not **untrusted**: the adapter says whether a stranger may have written it.

```python
Task.untrusted: bool = False   # set by the adapter; GitHub: every task of a public repository
```

A task Switchyard created from a proposal or a design is out of scope here: the owner approved it when it was created, and chains are `workflow.md` 5F.4.

## 4. Merge

After a run ends, Switchyard merges its pull request when all hold:

| Condition | Source |
|---|---|
| the outcome is `review_ready`: every verdict passed, the project's tests did not fail | the run |
| no open finding and no warning that the diff touches hooks, `.claude/` or workflow files | the run's summary |
| the pull request's head is the commit the reviews saw | `gh pr merge --match-head-commit` |
| its checks are passing | `gh pr list`, `statusCheckRollup` |
| it is not a design's pull request | the owner's design approval stays |

It never passes `--admin`, so branch protection holds. A repository with no checks qualifies only if the project has `tests` that passed and no check has appeared for 10 minutes. A condition that does not hold leaves the pull request for the owner, with the reason on the run's card. Agents still hold no credential: Switchyard merges.

## 5. Done

When the observer records a merge into the default branch (`workflow.md` 5D.4), Switchyard does what Mark done does (5D.7).

## 6. What this changes in the rules

`switchyard.md` section 1 and `workflow.md` 5B.3 say Switchyard never merges and never sets a closed state. Both become: only under the project's setting. The engineering laws Switchyard's own agents follow reserve Done for the user; a project that turns `auto_done` on is that user's choice for that project.

## 7. Risk

With all four on, a task written in the tracker reaches the default branch with no person reading the code. Cold review is not a guarantee: on 2026-12-28 and 29 a second review after the pipeline passed found important defects in several of Switchyard's own pull requests, one of them a path to losing uncommitted work. So `auto_merge` should follow a second review stage in the pipeline, and is built last.

## 8. Slices

| Slice | Content |
|---|---|
| M1 | `auto_done` |
| M2 | `auto_approve` and `Task.untrusted` |
| M3 | a second defect review in the standard pipeline, then `auto_merge` |
