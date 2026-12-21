# Not yet verified

What was built but never observed working against the real thing. Each row says what would settle it. Remove a row when it is observed, and say where. The older spike items are in `docs/research/agent-orchestrators.md` and section 15 of `docs/designs/switchyard.md`.

## Page (driven in a browser against a scratch server: 2026-12-18)

Checked: the flow graph for one design with two children and a node click, Designs list and drawer, Approve, Request changes refusal, children with Run and its refusal, Start design, the Settings drawer with the built-in design entries (no button; Start design's confirm text not driven yet), the Set up drawer opening, the pilot total line.

| Not checked | What settles it |
|---|---|
| Auto lamp (the scheduler on and off) | A scratch config with `[scheduler]`, click the lamp, see the state change |
| Mark done | A merged pull request in the observer and a project done state; click it, see the ticket move |
| Pilot block in a run drawer | Open a finished run's drawer |
| Set up drawer steps beyond opening | A fresh state directory: walk every step |
| Flow view with many children, long labels, or a design with several revisions | A scratch workflow with 6 children and 3 revisions; screenshot |
| Layout at narrow widths | Screenshots at 800 and 500 px |

## Tracker (Plane)

| Not checked | What settles it |
|---|---|
| `create_child` accepts `parent` and `labels` | One real create against a test project |
| `update_child` PATCH shape (`name`, `description_html`) | One real update, then read it back |
| `list_children` filter and the marker's idempotence | Create twice with the same marker; expect one item |
| Project list response shape | `switchyard doctor` against the real server |

## GitHub (`gh`)

| Not checked | What settles it |
|---|---|
| `gh pr view --json` fields `headRefOid`, `state`, `comments`, `reviews`, `headRefName`, `isDraft`, `baseRefName` against the `gh` docs | Compare with `gh pr view --help` JSON fields |
| Owner comments only from the `gh api user` login | A real design PR with an owner comment and a third-party one |

## End to end

| Not checked | What settles it |
|---|---|
| A real design run produces a plan the parser accepts | The first real `kind:feature` task |
| Child runs after the design PR is merged by hand | Same run |
| `design_change` from a real child agent | Needs a child whose task contradicts the design |
| `switchyard selftest` after the design workflow is added | Owner runs it |

## Resuming a killed session (spike S1 of SWYD-38, measured 2026-12-21)

Claude Code 2.1.353, model `haiku`, one scratch repository, one run. A `claude -p --session-id <id>` stage was told to run `sleep 40` in Bash and reply DONE; its process group was killed with SIGKILL 5 s after the `tool_use` line appeared in the stream (no `result` line). The session file then held 33 lines and ended with an `assistant` line whose content is the `tool_use`, with no tool result after it. `claude -p --resume <id>` with the prompt `continue` (same allowed tools) exited 0 and: kept the same session id; said "The earlier `sleep 40` was interrupted, so I'm running it again"; ran the tool call again; replied DONE; `result` subtype `success`, 2 turns, cost 0.00078 USD.

What this shows: for a tool call that is repeatable, the interrupted call is run again, and the session continues to its end. What it does not show: a call that is not repeatable (a commit, a push, an install, a write that is half done) was not tried, so whether the agent checks before repeating it is not known; one sample on one model; the same behaviour for a stage killed while the model was writing text. A first attempt with a command Bash refused for approval ended in a normal `result` and told nothing. D7 of `docs/designs/durable-runs.md` (Q1) rests on this.

## Known gaps, decided not to fix yet

Recovery after a restart (SWYD-37) resumes a run only between stages. A stage that was `running` when the server died still fails the run, and Retry reruns the pipeline: its agent session is partial and whether `--resume` of it is safe is not decided. Resume refuses a worktree that a process is using only on Linux (`/proc`), and a death inside `finish` between the push or pull request and its event can still repeat the push and the comments on a resumed run (a second `gh pr create` then fails and the run ends failed, as before). The orphan stage of a server that was killed without SIGTERM is found only by that working-directory check. A usage ceiling saved from the page still needs a restart to apply, and the page refuses a restart while a run is active (the other half of SWYD-37).

A design run whose `fix` or `final_check` fails, is capped or leaves uncommitted changes fails as a whole and the design that passed its first review is not pushed (workflow.md 6.4); Retry reruns it.

Built-in design entries: an entry the owner defines only in the overlay is merged over the built-in one field by field, not instead of it (stages by name); the page cannot switch a built-in off; a workflow row of kind `feature` in the store has no config if the built-in later switches off (a pipeline named `feature` is added, `deliver` is renamed, the roles go), and the runner indexes the workflow without a guard.

The `## Design change needed` heading is not code-fence aware. A `depends_on` change does not refresh an existing item's brief line. `approve` holds the lock across git and tracker calls. The document is not cached per head sha. Review output is not redacted before it is posted on the public pull request. Inline diff-line review comments are not read.
