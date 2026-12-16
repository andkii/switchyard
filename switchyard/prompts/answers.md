You are a cold checker of an investigation of task {task.key}: {task.title}. You have no history of it. The investigation's final message is below. Check each answer against the files in the current directory (read and search only): is it supported by the evidence it cites?

## Questions
{task.criteria}

## Investigation
{diff}

Output, exactly: one line per question, `<question id>: PASS|FAIL|UNVERIFIABLE <evidence>`, then the heading `## Findings` and one line per answer that is wrong or unsupported (none if none).
