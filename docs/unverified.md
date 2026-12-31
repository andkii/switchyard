# Not yet verified

What was built but never observed working against the real thing. Each row says what would settle it. Remove a row when it is observed, and say where. The older spike items are in `docs/research/agent-orchestrators.md` and section 15 of `docs/designs/switchyard.md`.

## Page (driven in a browser against a scratch server: 2026-12-18)

Checked: the flow graph for one design with two children and a node click, Designs list and drawer, Approve, Request changes refusal, children with Run and its refusal, Start design, the Settings drawer with the built-in design entries (no button; Start design's confirm text not driven yet), the Set up drawer opening, the pilot total line.

| Not checked | What settles it |
|---|---|
| Reaching the dashboard and a terminal from a second device on the local network, by computer name and `.local`, and the WSL steps of the README | Turn on `[server] local_network`, set a login code, forward the port under WSL, open `http://<name>:<port>/` on the second device |
| The login form, the Login code block in Settings, in a browser | Set a code, open the page in a private window, log in |
| Auto lamp (the scheduler on and off) | A scratch config with `[scheduler]`, click the lamp, see the state change |
| Mark done | A merged pull request in the observer and a project done state; click it, see the ticket move |
| Pilot block in a run drawer | Open a finished run's drawer |
| Set up drawer steps beyond opening | A fresh state directory: walk every step |
| Flow view with many children, long labels, or a design with several revisions | A scratch workflow with 6 children and 3 revisions; screenshot |
| Layout at narrow widths | Screenshots at 800 and 500 px |

## Remote access (SWYD-106)

The tests send the public `Host` and `Origin` to the server directly; no proxy stood in front of it.

| Not checked | What settles it |
|---|---|
| The `Host` and `Origin` that Tailscale Serve passes on, and whether it passes the terminal WebSocket (`docs/designs/assistant.md` U3) | Run Tailscale Serve for the port, set `[server] public_origin`, restart, open the page and a terminal from a second device |
| Whether the terminal's permission prompt can be answered on a phone (`docs/designs/assistant.md` U4) | Answer one on a phone |

## Assistant (SWYD-113)

The tests use a fake `claude`; no real session was started.

| Not checked | What settles it |
|---|---|
| That `claude stop` succeeds for a listed session with no process; where it fails, the start goes on and a session that was alive after all is left for the owner to stop (the log names it) | Press the button of an assistant listed as not running; read the log |
| The text of the refusal for an added folder that Claude Code does not trust | Grant an untrusted folder and start |
| Whether a `--restricted` session loads the repository's `CLAUDE.md` (`docs/designs/assistant.md` U6) | Ask a project's assistant about a rule that only its `CLAUDE.md` holds |
| Whether `--append-system-prompt` survives `claude respawn` and a supervisor restart (U2) | Respawn an assistant and ask what it is |
| Whether a session starts in setup mode, after the setup's agent step (U5); its Switchyard tools cannot work there (`assistant.md` 3.5) | Start the general assistant during a setup |
| That a session calls `change_settings` with changes of the shape the tool describes (SWYD-116) | Ask an assistant to add a project and read the card |
| That a `--restricted` session applies no allow rule of the repository's `.claude/settings.json` | Put an allow rule there and watch for the prompt |

## Tracker (Plane)

| Not checked | What settles it |
|---|---|
| `create_child` accepts `parent` and `labels` | One real create against a test project |
| `update_child` PATCH shape (`name`, `description_html`) | One real update, then read it back |
| `list_children` filter and the marker's idempotence | Create twice with the same marker; expect one item |
| Project list response shape | `switchyard doctor` against the real server |
| `create` with no `parent`, and `update` with only `name` or only `description_html` (SWYD-118) | Ask an assistant to file a task and to retitle it, then read it back |

## GitHub (`gh`)

| Not checked | What settles it |
|---|---|
| `gh pr view --json` fields `headRefOid`, `state`, `comments`, `reviews`, `headRefName`, `isDraft`, `baseRefName` against the `gh` docs | Compare with `gh pr view --help` JSON fields |
| Owner comments only from the `gh api user` login | A real design PR with an owner comment and a third-party one |
| The `create` and `update` ops of the GitHub adapter against real GitHub (SWYD-118) | File a task and edit it through the assistant on a scratch repository |
| The reads of one pull request against real GitHub (SWYD-119; `gh` was not run): `pr view --json` with `url` and `statusCheckRollup`, the members of its entries, the fields `created_at`, `path`, `line`, `original_line` of a comment on a line, and that `pr diff` into a pipe prints no colour codes | Call the three tools on a pull request with a failing check and a comment on a line |

## Events

| Not checked | What settles it |
|---|---|
| `runs.task_snapshot` holds a `key` member for every stored run (the `task` backfill of the events table, observability.md 4.2); where it does not, `task` stays NULL | Open a copy of the real store and count rows where `json_extract(task_snapshot, '$.key')` is null |
| The size of a run's `logs/<id>` directory and of the events table over a month (the `[retention]` defaults are decided in observability.md 4.4 without it; this only says whether to change them) | The sizes of `state_dir/logs/<id>` and of `switchyard.sqlite3` after a week of real runs; then owner questions Q1 and Q2 |
| The Events view, the header button and the error lines of Needs you in a browser (observability.md 4.8): at 1440x900, 800 and 500 px, with 50 and with 500 rows, and no page scroll with the drawer closed | The owner checks of observability.md section 7, with Playwright screenshots |

## The log destination

| Not checked | What settles it |
|---|---|
| `JOURNAL_STREAM` equals `st_dev:st_ino` of descriptor 2 under the user service (systemd.exec(5); not read when this was built) | Read the manual page on the host, then `systemctl --user` start the service and read `state_dir/log-destination.json`: `kind` is `journal` |
| `os.readlink("/proc/self/fd/2")` gives the redirected file's path on WSL | A hand-started server with `>> file`; `state_dir/log-destination.json` holds that path |

## End to end

| Not checked | What settles it |
|---|---|
| A real design run produces a plan the parser accepts | The first real `kind:feature` task |
| Child runs after the design PR is merged by hand | Same run |
| `design_change` from a real child agent | Needs a child whose task contradicts the design |
| `switchyard selftest` after the design workflow is added | Owner runs it |

## Resuming a killed session (spike S1 of SWYD-38, measured 2026-12-21)

Claude Code 2.1.353, model `haiku`, one scratch repository, one run. A `claude -p --session-id <id>` stage was told to run `sleep 40` in Bash and reply DONE; its process group was killed with SIGKILL 5 s after the `tool_use` line appeared in the stream (no `result` line). The session file then held 33 lines and ended with an `assistant` line whose content is the `tool_use`, with no tool result after it. `claude -p --resume <id>` with the prompt `continue` (same allowed tools) exited 0 and: kept the same session id; said "The earlier `sleep 40` was interrupted, so I'm running it again"; ran the tool call again; replied DONE; `result` subtype `success`, 2 turns, cost 0.00078 USD.

What this shows: for a tool call that is repeatable, the interrupted call is run again, and the session continues to its end. What it does not show: a call that is not repeatable (a commit, a push, an install, a write that is half done) was not tried, so whether the agent checks before repeating it is not known; one sample on one model; the same behaviour for a stage killed while the model was writing text. Two further runs used a script that appends `ran`, sleeps 40 s and appends `finished` (a step that is not safe to repeat), killed in the middle: in both the resumed agent checked `counter.txt` before doing anything, said the earlier run was interrupted, and did not run the script again (in the first the kill had not reached the script, which finished by itself and the agent saw both lines; in the second the script was killed and the agent saw only `ran`, read `run.sh`, and reported the run cut off instead of repeating it). Cost 0.0012 and 0.0018 USD. **Also measured: `kill -9` of the stage's process group did not kill the tool's own processes**: `sh run.sh` and its `sleep 40` were still running afterwards, so the Bash tool's children are not in the stage's group on this CLI version. A first attempt with a command Bash refused for approval ended in a normal `result` and told nothing. D7 of `docs/designs/durable-runs.md` (Q1) rests on this.

## The test step's sandbox (spike S1 of SWYD-51, measured 2026-12-23)

Measured: `bwrap` 0.9.0 with the root read-only, an empty `HOME`, no network and the worktree writable runs a command on the owner's machine (WSL2) from a login shell and from a `systemd-run --user` unit alike; this repository's own settings tests, which use loopback, pass inside it. On a GitHub-hosted `ubuntu-24.04` runner `bwrap` is not installed; after `apt-get install bubblewrap` it fails with `bwrap: setting up uid map: Permission denied` (without `--unshare-net`) and `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` (with it), because `kernel.apparmor_restrict_unprivileged_userns` is 1 there; with `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` the same command works. So a machine with that restriction (Ubuntu 24.04 by default) refuses the sandbox, and the step says so (`not_started`) and does not run unsandboxed.

| Not checked | What settles it |
|---|---|
| The sandbox under the installed `switchyard service` user unit itself (only `systemd-run --user` was tried) | Install the service on a scratch user and run a stage's tests through it |
| A kernel with user namespaces disabled outright (`max_user_namespaces` 0) | A VM or container with the sysctl at 0: the step must write `not_started` |

## Known gaps, decided not to fix yet

Recovery after a restart (SWYD-37, SWYD-38): a stage that was `running` when the server died is continued from its session with `--resume` (see the measurement above); whether it checks a half-done step first rests on the three samples above, on one model. A stage whose process left no `result` line and whose session cannot be resumed (the process died before the CLI wrote the session) fails the run when the resume fails. Recovery refuses a worktree that a process is using only on Linux (`/proc`). A process that a stage's tool started (the Bash tool's shell) is not in the stage's process group: it survives the kill of the group (measured below), so a stage process started by a dead server can leave such a child behind that the recorded pid cannot find. The process tree below a live stage is now killed with it (`descendants`); a child whose parent already exited (the stage ended by itself, or died first) is not found. A usage ceiling or the oldest usage reading used, saved from the page, applies without a restart (SWYD-37); every other saved setting still needs one, and the page refuses a restart while a run is active.

A design run whose `fix` or `final_check` fails, is capped or leaves uncommitted changes fails as a whole and the design that passed its first review is not pushed (workflow.md 6.4); Retry reruns it.

Built-in design entries: an entry the owner defines only in the overlay is merged over the built-in one field by field, not instead of it (stages by name); the page cannot switch a built-in off; a workflow row of kind `feature` in the store has no config if the built-in later switches off (a pipeline named `feature` is added, `deliver` is renamed, the roles go), and the runner indexes the workflow without a guard.

The `## Design change needed` heading is not code-fence aware. A `depends_on` change does not refresh an existing item's brief line. `approve` holds the lock across git and tracker calls. The document is not cached per head sha. Review output is not redacted before it is posted on the public pull request. Inline diff-line review comments are not read.
- Pull request read tools (SWYD-119): whether `gh pr diff` answers for a pull request over GitHub's diff limits (if refused, the tool answers 502), and whether `gh pr view --json reviews` marks a hidden review with `isMinimized`.
