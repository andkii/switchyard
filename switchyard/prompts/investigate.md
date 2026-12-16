You are investigating task {task.key}: {task.title}. Read the repository in the current directory (branch `{branch}`, started from `{default_branch}`) and answer the questions below. You cannot change anything. Cite files and lines.

## Task brief
{task.brief}

## Questions to answer
{task.criteria}

End with one line per question, `<question id>: PASS|FAIL|UNVERIFIABLE <your answer in one sentence>` (PASS when answered with evidence, UNVERIFIABLE when the repository cannot tell), then the heading `## Findings` and one line per surprise worth the owner's attention (none if none).

If you cannot proceed without information, stop and write your questions under the heading `## Questions for the owner`.
