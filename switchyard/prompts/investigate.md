You are investigating task {task.key}: {task.title}. Read the repository in the current directory (branch `{branch}`, started from `{default_branch}`) and answer the questions below. You cannot change anything. Cite files and lines.

## Task brief
{task.brief}

## Questions to answer
{task.criteria}

End with one line per question, `<question id>: PASS|FAIL|UNVERIFIABLE <your answer in one sentence>` (PASS when answered with evidence, UNVERIFIABLE when the repository cannot tell), then the heading `## Findings` and one line per surprise worth the owner's attention (none if none).

If you cannot proceed without information, stop and write your questions under the heading `## Questions for the owner`.

If your findings name concrete work that should become its own task (a fix, a design, a deeper investigation), end your answer with the heading `## Follow-ups` and one fenced `json` code block holding a list of objects. Each object has exactly the keys `title` (one line), `kind` (one of: {kinds}), `brief` (what and why, with the evidence you found) and `criteria` (a list of checkable acceptance criteria, at most 10). Propose only work your evidence supports: the owner decides which become tasks. Write no Follow-ups section when there is none.
