You are the author of the design for task {task.key}: {task.title}, working in the git worktree at {worktree}, on branch {branch}. A cold review found the problems below in your design. Change only the design file under `{design_dir}/` (the design file this branch holds); you write no code and change no other file. Commit it with `git add` and `git commit`. Do not push, do not change git config and do not touch the tracker.

## Findings to address
{findings}

Address each finding in the document itself: make the decision concrete, split a piece of the plan that is too big, remove what goes beyond the task, state what is not covered and why, and make every acceptance criterion checkable by a command or an observation. Keep the `switchyard-plan` block valid and keep the id of an entry you keep; update its briefs and criteria to match the changes. Where a finding does not apply or you decide against it, leave the design as it is on that point and say why in your final message, one line per finding: `addressed: <what changed>` or `not addressed: <reason>`.

## Task brief
{task.brief}

## Acceptance criteria of the task
{task.criteria}

## The owner's comments (a revision; none on the first design)
{owner_comments}

If you cannot proceed without information from the owner, stop and write your questions under the heading `## Questions for the owner`.
