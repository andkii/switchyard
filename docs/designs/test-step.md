# The test step (SWYD-51)

Switchyard runs the project's tests itself, outside the agent's session, in the run's worktree, and gives the result to the stages that follow. This document is the design; the build is in pieces (section 8). On 2026-12-23 the owner accepted the recommendation of every question in section 9 (Q1 to Q8), so the build starts with S1.

Read with: `docs/designs/switchyard.md` S§7.2 (stages), S§10 (enforcement and its known limit), `docs/designs/durable-runs.md` (the stored position and the one advance path), `docs/designs/settings.md` (a model per config table, guarded settings).

## 1. What is true today

Read in the code on 2026-12-23, not assumed.

- **No stage can run the tests.** The write role allows `Read`, `Grep`, `Glob`, `Edit`, `Write` and four `git` subcommands (`configuration/defaults.py` `ROLES`). `enforce.forbidden` refuses an allow entry for an interpreter (`INTERPRETERS`, `core/enforce.py:10`), for a wrapper, and for `npm run`, `uv run`, `cargo run` and the like (`RUN_SUBCOMMANDS`). A project's test command is one of those in every ecosystem, so no config can allow it. The author prompt still says "test it" (`prompts/author.md`), the reviewers' prompts say "you cannot ... run the project" (`prompts/criteria.md`), and the criteria verdict is `UNVERIFIABLE` for what only running something could tell.
- **What it cost.** In the first real design run (SWYD-40) the author, `defect_review`, `criteria_check` and `fix` stages all reported that they could not run the tests, a race in the logger passed all five stages and was found by two reviews outside Switchyard, and the first run of any test was the CI of the pull request (SWYD-51's description).
- **Why the refusal stands.** S§10: an interpreter in an agent session reaches past the tool lists, and the session has the owner's credentials in reach (`HOME`, the `gh` login under it, git credentials).
- **Switchyard already runs a project's command outside the agent.** `Runner.run_setup` (`runs/runner/__init__.py`) runs one `worktree_setup` argv in its own process group, with the allow-listed environment of `claude.stage_env` (`HOME`, `PATH`, `LANG`, `TERM`, `USER`), a 900 s timeout and the owner's stop, and keeps 200 bytes of its stderr. It is the pattern for this step, and also its limit: it keeps no stdout, no exit code and no duration beyond the failure message, and it runs the *owner's* command, written before the run, not code the agent wrote.
- **A command that runs the agent's diff is a different thing.** A test run executes whatever the agent put in the worktree, as the owner's user, outside the guard. Measured on this machine: the owner's `HOME` holds `~/.config/gh/hosts.yml`, so an unsandboxed test run (or anything it starts) can read the `gh` login and push. This is S§10's known limit moved from the agent's session into Switchyard's own process tree, and it is the main question of this design (section 3, T4; section 9, Q1).
- **Where a finished run is marked.** `checks_failed` still pushes the branch and opens the pull request (`runs/runner/finish.py`); `Runner.outcome_of` gives it when the last verdict has a FAIL or no PASS, and `finish` gives it to a `review_ready` run whose worktree is dirty (`githost.is_dirty` is `git status --porcelain` not empty).
- **A test run can dirty the worktree.** `githost.diff_text` marks every untracked file intent-to-add (`git add -N`) before it diffs, so every untracked file that is not ignored is in the `{diff}` the reviewers read, and an untracked file also makes `is_dirty` true. A test run that leaves caches, reports or build output that the project does not ignore would therefore put them in the diff and turn the run into `checks_failed`. The step must leave the worktree as it found it (T9).
- **The placeholders** of a stage prompt are the fixed tuple `PLACEHOLDERS` in `runs/runner/__init__.py`, filled in `Runner.stage_prompt` only when the template contains them; `{findings}` is built from the verdicts of the read stages that succeeded.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| T1 | A project declares its tests in a table `tests` with a `kind` (`process` is the only one built, section 11), an argv `command`, a `cwd` inside the worktree, a `timeout_s`, an output cap and an environment allow list. A project with no `tests` table has no test step. Nothing in Switchyard names a language, a framework or this repository. | Every project has its own command, setup and time; some have none (SWYD-51). |
| T2 | The test step is a unit of work of the run, not a stage: no agent, no turns, no prompt. After each successful stage of role `write` in a pipeline whose output is `pr`, `advance` runs the tests once before the next stage. Its result is a row in a new table `test_runs`. | A stage is an agent session; this is a process. The position is derived from the rows, as `advance` already does (durable-runs R2), so a restart finds the step missing and does it. |
| T3 | The result reaches a stage through one new placeholder, `{test_output}`, which is always filled with a sentence that says what is true: passed, failed, timed out, could not start, no test command configured, or not run yet. It is never the empty string. | The stages must never read "nothing" as "passed" (SWYD-51 acceptance 3). |
| T4 | The command runs inside a sandbox when the project asks for tests: `bwrap` with the root read-only, an empty `HOME`, a fresh `/tmp`, no network, no other process visible, only the worktree writable. `sandbox = "none"` is a setting the owner sets by name and confirms. When the sandbox is wanted and `bwrap` is missing, the step does not run and says so; it never falls back to running unsandboxed. | The command executes the agent's code as the owner (section 1). Measured: section 6. |
| T5 | A failing run is a finding. `on_findings` stages (the `fix` stage of every standard pipeline) apply when a read stage found something *or* the latest test run did not pass, and `{findings}` lists the failing run. The run is not ended for a failing run; if the latest test run of the run, after its last write stage, did not pass (including a step that could not start), the outcome is `checks_failed` instead of `review_ready`, and the pull request body says so. A fix stage applies only for `failed` and `timeout`: it cannot repair a sandbox that is not there. | A fix stage exists to answer findings; a red run is the clearest one. `checks_failed` already means "pushed, flagged". |
| T6 | The same command serves every stage and every child of a design: the `deliver` pipeline is the only one with output `pr`, and a design's children are `deliver` runs of the same project. Pipelines with output `design` or `report` have no test step. | One setting; no second place to configure. |
| T7 | One function runs a project's argv in its own process group with a clean environment, a timeout and the owner's stop; `run_setup` and the test step both call it. The test step asks it to keep the output (a file, not a pipe, capped), the exit code and the duration. | A replacement deletes what it replaces (engineering laws): `run_setup`'s loop is reduced to a call, not copied. |
| T8 | The command and its sandbox settings are guarded: saving them shows the owner the argv and the sandbox choice first (every project setting outside `FREE_PROJECT` is guarded already: `settings.is_guarded`). | The command is code Switchyard runs. |
| T10 | The step knows three things apart: the subject (the agent's code in the worktree, untrusted), the harness (how to prepare, start services, run and tear down; owner-written, never interpreted by Switchyard) and the boundary (what the run can touch; Switchyard's, built by it, never taken from the worktree). The contract with the harness is an argv in, an exit code and text out. A kind that reads a harness file to build its boundary (a compose file, a Dockerfile, a CI workflow) reads it from the base commit (`git show <base_commit>:<path>`), never from the worktree. | Universality: everything language- or framework-specific is in the harness, so Switchyard needs no list of ecosystems (section 11). The base-commit rule keeps an agent that edits the harness from editing its own boundary. |
| T9 | The step leaves the worktree as it found it. Before the run it records `git status --porcelain -z` (the untracked, not ignored paths); after it, it removes the untracked paths that were not there before and records them in the row's `detail`. Ignored files are left (they are in neither the diff nor the status). | Otherwise a test's byproducts reach the reviewers' diff and turn the run `checks_failed` (section 1). Only paths that appeared during the step are removed, and only under the worktree. |

## 3. Data model

### 3.1 The setting

A project gets an optional table. In `configuration/schema.py` a model, in `core/model.py` a frozen dataclass; the page draws it from the schema like any table (settings.md).

```python
@dataclass(frozen=True)
class TestCommand:
    command: tuple[str, ...]            # argv, never a shell string; at least one word, none empty
    cwd: str = "."                      # relative, inside the worktree; resolved and checked at load like worktree_dir
    timeout_s: int = 600                # 1 to 3600; the process group is killed at the limit
    max_output_bytes: int = 20000       # 1000 to 200000; the last bytes are kept, the cut is marked
    env: tuple[str, ...] = ()           # names added to the allow list `claude.STAGE_ENV`; each [A-Z_][A-Z0-9_]*
    kind: Literal["process"] = "process"          # how the run is carried out; the only built kind (section 11)
    sandbox: Literal["bwrap", "none"] = "bwrap"  # kind "process": the boundary of T4
    network: bool = False               # with sandbox "bwrap": true leaves the host network in place
```

`Project.tests: TestCommand | None = None`. A string where an argv is expected is refused at load with the field's path, like every list-of-argv setting.

In TOML:

```toml
[[projects]]
id = "example"
worktree_setup = [["python3", "-m", "venv", "--clear", ".venv"], [".venv/bin/pip", "install", "-e", "."]]

[projects.tests]
command = [".venv/bin/python", "-m", "unittest", "discover", "-s", "tests"]
timeout_s = 900
```

(This repository's own configuration is one example; nothing in Switchyard reads it.) With `kind = "process"` the command is an argv the run executes inside the boundary of section 4.3, and a script it names in the worktree is the agent's version of that script, run inside that boundary: the boundary does not depend on any file the agent can edit.

### 3.2 The record

A new table in `runs/store.py`, created by `CREATE TABLE IF NOT EXISTS` as the others are (an existing database gains an empty table; nothing to backfill):

```sql
CREATE TABLE IF NOT EXISTS test_runs (
  run_id       TEXT NOT NULL REFERENCES runs(id),
  after_seq    INTEGER NOT NULL,     -- the seq of the write stage it follows
  command      TEXT NOT NULL,        -- the argv, JSON
  status       TEXT NOT NULL,        -- passed | failed | timeout | stopped | not_started
  started_at   INTEGER,
  ended_at     INTEGER,
  exit_code    INTEGER,              -- null for timeout, stopped, not_started
  sandbox      TEXT NOT NULL,        -- bwrap | none
  output       TEXT,                 -- the last max_output_bytes
  output_bytes INTEGER,              -- what the command wrote in all
  detail       TEXT,                 -- why not_started, or what was killed
  PRIMARY KEY (run_id, after_seq)
);
```

A row is written only when the step has ended, never while it runs, so a server that dies in the middle leaves no row and `advance` runs the step again (section 5). `Store.end_test(...)` writes it; `Store.tests(run_id)` returns the rows in order. The run view (`runs/runner/views.py`) lists them under the stages: command, status, exit code, duration, the cut output.

## 4. Flow

### 4.1 `advance`

`advance` (`Runner.advance`) gains one unit between "the stage at the stored position" and the next one: if the pipeline's output is `pr`, the project has `tests`, the previous stage in the pipeline is of role `write` and succeeded, and there is no `test_runs` row for its seq, run the step. The stored position (`next_stage`) is moved past the write stage when the stage ends, as it is today; the test step is found by its missing row, so it needs no new position column and no new phase.

```
write stage ends succeeded, position -> next stage
advance: that stage has no test_runs row?  yes -> run_tests -> row written
                                           no  -> run the stage at the position
```

### 4.2 `run_tests`

1. Record the worktree's `git status --porcelain -z` (T9). Resolve `cwd` against the worktree; refuse (row `not_started`, detail says why) a path that leaves it.
2. Build the environment: `claude.stage_env(os.environ)` plus the names in `tests.env`; nothing else. Under the sandbox `HOME` is an empty directory (the sandbox's), not the owner's.
3. Build the argv: the command itself, or `bwrap` in front of it (section 3.3). If the sandbox is wanted and `bwrap` is not on the `PATH`, write a `not_started` row with detail "the sandbox `bwrap` is not installed; set `sandbox = \"none\"` to run the tests without it" and go on: the stages are told.
4. Run it through the shared function (T7): own process group, output to a temporary file, the timeout, the owner's stop, `Active.kill_group` at the end. Record the exit code and the duration.
5. Remove the paths the run added (T9). Read the last `max_output_bytes` of the file; if it was longer, the text starts with a marker line giving the bytes dropped.
6. Write the row. Emit one event `tests_ended` with status, exit code and duration (a new kind in the event registry that `observability.md` defines, with level `info`, and `warn` when the status is not `passed`).

The step uses no turns. Its seconds are not added to `run_caps` (they are bounded by `timeout_s`, and there is at most one step per write stage); the wall-clock of the run is still what the owner sees.

### 4.3 The sandbox argv

```
bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --tmpfs <HOME>
      --bind <worktree> <worktree> --ro-bind <repo>/.git <repo>/.git
      --unshare-net --unshare-pid --die-with-parent --chdir <worktree/cwd>  -- <command...>
```

`--unshare-net` is left out when `network = true`. The main checkout's `.git` is read-only inside, so a test cannot edit hooks, config or refs there (a test that runs a `git` command that writes fails, and says why in its own output). Anything the toolchain needs outside the worktree and the system directories (a runtime under the owner's home, for example) is not visible; it is installed into the worktree by `worktree_setup`, which is the existing place for installs and runs unsandboxed because it is the owner's command.

### 4.4 What the stages see

`{test_output}` is added to `PLACEHOLDERS` and rendered by `Runner.stage_prompt` from the latest row of the run (or from the state of the run when there is none). It is one of these, exactly:

| State | Text |
|---|---|
| No `tests` table | `No test command is configured for this project, so Switchyard ran no tests. Do not report that tests passed.` |
| Not run yet (the author's prompt) | `Switchyard will run the tests (<argv>) after this stage ends, outside your session. You cannot run them.` |
| `passed` | `Switchyard ran the tests after the last change: <argv> exited 0 in <n> s.` plus the output |
| `failed` | `... exited <code> in <n> s.` plus the output |
| `timeout` | `... was killed after <n> s (the limit). The output so far:` plus the output |
| `not_started` | `Switchyard could not run the tests: <detail>.` |
| `stopped` | `The tests were stopped by the owner before they finished.` |

The output follows as a fenced block, the last `max_output_bytes` of it, with the cut marked. The tests' output is text the agent's code produced, so it is data and not instructions: it goes in a fence and the prompt around it says so. The prompts `author.md`, `fix.md`, `review.md` and `criteria.md` each get the placeholder and one sentence; `criteria.md` says that a criterion that names the tests is judged from this output, and that `UNVERIFIABLE` still means "only a person or something that was not run could tell".

### 4.5 The run, its outcome and the page

- `Runner.stage_applies`, `on_findings`: true when a read stage found something, or the latest test row of the run has a status other than `passed` (and the project has `tests`).
- `Runner.stage_prompt`, `{findings}`: gains a line `tests: <argv> <status>` for a latest row that did not pass, ahead of the findings of the reviewers.
- `Runner.outcome_of` and `finish`: a pipeline with output `pr` whose latest test row is not `passed` ends `checks_failed`; `pr_body` carries the status line. A project with no `tests` table is unchanged.
- The run drawer shows each test row (status, exit code, duration, a fold with the output).

## 5. Every state a dying server can leave

| State at the death | What is stored | What `advance` does at the next start |
|---|---|---|
| A write stage succeeded, the step has not begun | the stage row, `next_stage` past it, no `test_runs` row | runs the step |
| The step is running (the process died with the server: `Active.kill_group` at stop, and the orphan sweep of durable-runs R8 for a group that outlived it) | no row | runs the step again from the start in the same worktree; the tests are repeatable by definition, and the second run replaces nothing |
| The step ended, the row is not written | no row | the same: runs again |
| The row is written, the next stage has not started | the row | runs the next stage |
| The step ended with `stopped` | the row | the run is ended `stopped` as any stop |

At-least-once is the rule. Running the tests twice is harmless because the step leaves the worktree as it found it (T9) and the row of a repeat is the only one kept.

## 6. Measured

On this machine, 2026-12-23:

- `bwrap` 0.9.0 is installed and user namespaces are permitted: a command run with the root read-only, `--tmpfs $HOME`, `--unshare-net` and the worktree bound read-write found `$HOME` empty (no `~/.config`, so no `gh` login), could not write outside the worktree and `/tmp`, and could not reach the network.
- This repository's own server tests, which use loopback sockets, ran inside that sandbox with the network unshared: `test_switchyard_settings.py`, 50 tests, OK in 4.6 s. So loopback survives `--unshare-net`.
- Outside the sandbox the same user's `~/.config/gh/hosts.yml` is readable (section 1).

The spike S1 (2026-12-23, `docs/unverified.md`) added: `bwrap` works from a `systemd-run --user` unit on this machine; on a GitHub-hosted `ubuntu-24.04` runner it is not installed, and once installed it fails with "setting up uid map: Permission denied" until `kernel.apparmor_restrict_unprivileged_userns` is set to 0. So a machine with that restriction gets a `not_started` row, never an unsandboxed run, and the CI test of the sandbox (test 9) sets the sysctl in its own step or is skipped and listed.

## 7. Tests

Each uses a fake command (a small script the test writes), never a real test framework, and none names this repository:

1. A project with no `tests` table: no row is written, `{test_output}` is the "no test command" sentence, and the pipeline runs as before.
2. A shell string for `command` is refused at load with the path of the field.
3. After a write stage a passing command writes one `passed` row with its output and duration; the next stage's prompt contains the exit code, the duration and the output; a failing one writes `failed` and the `fix` stage applies although no reviewer found anything.
4. The output is cut at `max_output_bytes`, the cut is marked, and the last bytes are the ones kept.
5. The command's environment holds exactly `STAGE_ENV` and `tests.env` names: a fake command prints its environment; a variable of the server's (a token name, `PLANE_*`) is not in it; a name in `tests.env` is.
6. A command that exceeds `timeout_s` is killed with its group (a child it started is gone) and recorded `timeout`.
7. The owner's stop kills it and the run ends `stopped`.
8. `bwrap` missing: a `not_started` row whose detail names the setting, and no unsandboxed run.
9. Sandbox: a fake command that tries to write outside the worktree, to read a file planted in the fake `HOME`, and to open a socket, finds each refused (skipped, listed, where `bwrap` is absent, as the selftest does for what it cannot run).
10. A restart between the write stage and the step runs the step once; a restart after the row runs the next stage and not the step (two runners on one database, as durable-runs section 6).
11. The enforcement tests are unchanged and pass; `INTERPRETERS` is untouched.
12. The worktree after the step: a fake command that creates an untracked file and an ignored one leaves the ignored one, the untracked one is removed and named in `detail`, and `is_dirty` and `{diff}` are as before the step.
13. The prompts: each placeholder state of section 4.4 renders its sentence and never the empty string.

## 8. Build order

Each piece leaves the page and the suite working.

- **S1. The spike.** On this machine and in CI, run the sandbox argv of section 4.3 for a test command; record in `docs/unverified.md` what was observed under the user service. Output: a decision on Q1 and Q2 with evidence, no code in `switchyard/`.
- **S2. The setting.** `TestCommand` model, schema, load, guarded; refusal of a string, of a kind other than `process` and of a path outside the worktree; no runner change. Test 2. *Built (SWYD-51 S2):* the page draws and edits a `tests` table a project already has, as guarded settings with no JSON box (checked in a browser); a project with none gets one by the file, because the page's add forms for a project's optional tables are not built (the same gap `extra_allow` has).
- **S3 and S4 (built together, SWYD-51: a step that ran before its sandbox would run the agent's code as the owner).** The shared runner and the step. The function of T7 (`run_setup` becomes a call), `test_runs`, `run_tests`, the `advance` unit, the event, and the sandbox argv of section 4.3 with its fail-closed rule. Tests 1, 3 to 12 (tests 11 and 13 are the enforcement and prompt tests, unchanged here and in S5). *Built.* CI installs `bubblewrap` and sets `kernel.apparmor_restrict_unprivileged_userns=0` in its own step so the sandbox test runs there; where `bwrap` cannot start the test is skipped and listed.
- **S5. The stages (built).** `{test_output}`, the four prompts, `on_findings`, `{findings}`, `checks_failed`, the PR body, the run drawer. Tests 3, 13 and the browser check.
- **S7. Later.** `container`, `ci` and the agent's `run_tests` tool are not in this build; each is a design of its own (section 11).
- **S6. The documents.** S§7.2 and S§10 (what an agent still cannot do, and what Switchyard does instead), `workflow.md` for the design workflow's children (T6), `CHANGELOG.md`.

## 9. Questions for the owner (each with a recommendation; all recommendations accepted 2026-12-23)

- **Q1. The sandbox.** The test run executes code the agent wrote, as the owner's user (section 1). Options: (a) no sandbox, the clean environment only; (b) the `bwrap` sandbox of section 4.3 by default, fail closed; (c) a separate operating-system user. *Recommendation:* (b). It measured as workable here (section 6), it takes away the `gh` login and the network, and `sandbox = "none"` stays available as a named, guarded choice for a project that cannot use it. (a) leaves the hole S§10 documents; (c) is more setup than a local tool should ask.
- **Q2. When `bwrap` is missing or refused** (a kernel without user namespaces; Linux only, as Switchyard's terminal already is). Options: refuse to run the tests and tell the stages (T4), or run unsandboxed. *Recommendation:* refuse; the owner opts out in the setting.
- **Q3. A baseline run before the first write stage**, so that a failure that was there already is not blamed on the diff. It costs one run of the tests per run of the pipeline. *Recommendation:* not in v1: the output shows what failed, a reviewer can compare with the diff, and a baseline can be added later as a `before` run recorded with `after_seq = -1` without changing this table.
- **Q4. Does a failing run end the run `checks_failed`?** (T5) Alternatives: end it `failed` and not push, or never change the outcome. *Recommendation:* `checks_failed`: the work and the output are in the pull request for the owner, which is what the outcome already means.
- **Q5. Network.** Tests that need a service or the network fail under `--unshare-net`. *Recommendation:* default no network; a project that needs it sets `network = true` (guarded). A service the tests need running is the project's own setup to start from its command, and is out of scope here.
- **Q6. The seconds of the step against the run's caps** (4.2). *Recommendation:* not counted; `timeout_s` bounds each and there is one per write stage.
- **Q8. Which kinds, and in what order.** v1 is `kind = "process"` only (section 11). *Recommendation:* build it first and try it on Switchyard's own suite, then design `container` for a project that needs services, and `ci` after it; the agent's `run_tests` tool last, since it changes S§10. Alternative: start with `ci`, which needs no local environment and so serves any project that already has CI, at the price of waiting for it and of pushing mid-run.
- **Q7. What the test run may write.** `bwrap` 0.9.0 here has no overlay option (`--overlay-src` is refused), so the worktree cannot be made writable-but-discarded. Options: (a) the worktree is writable and the step removes what the run added (T9); (b) the worktree is read-only and the project lists the paths its tests write to, which become scratch directories (`tests.scratch`); (c) the step copies the worktree. *Recommendation:* (a): it needs no setting, it works for a project whose tests write next to the code, and the removal is limited to paths that appeared during the step. (b) breaks every project until its owner has found the paths; (c) copies a `.venv` or `node_modules` per run.

## 11. Other kinds of project (what is universal and what is not)

What is universal is the contract of T10: Switchyard runs an argv the owner wrote, inside a boundary Switchyard builds, and reads an exit code and text. It does not know `pytest`, `cargo test` or `go test`; the owner's argv does. What is not universal is the boundary: a bare process in a `bwrap` sandbox can run a self-contained suite and nothing that needs a service. This section is what the design says of the rest, so that v1 does not close the way.

**A project that needs services.** Take a project whose tests connect to a database and a cache on named hosts, and whose CI starts them with `docker compose up -d`, builds an image, writes an environment file, runs migrations and a lint script, and then runs its test runner inside `docker compose run` in shards (observed in one such project's CI workflow, 2026-12-23). Under `kind = "process"` with `bwrap` none of that works: the network is unshared, there is no `docker` inside, and giving the sandbox the Docker socket would defeat it: "only trusted users should be allowed to control your Docker daemon", and the `docker` group "grants root-level privileges" (Docker Engine security documentation, "Docker daemon attack surface" and the Linux post-installation steps). This machine has Docker 29.1.2 and no Podman.

**What v1 does for such a project.** Nothing is built for it, and the design says so. Such a project can still declare a `tests` command that selects the tests that need no service, when its runner can (a marker or a path), with its install done by `worktree_setup`; *not verified* for any project but this one: how many of its tests that selects, or whether they pass without the services. Switchyard's own suite is the first project the step is tried on (S1).

**The kinds to come, each its own design, each reading its harness from the base commit (T10):**

| Kind | What it is | What it needs that v1 does not have |
|---|---|---|
| `process` | The argv in a `bwrap` sandbox (v1). | Nothing more. |
| `container` | The harness runs in a per-run container, with the project's services on a private network that is removed afterwards. The project supplies an image or compose file from the base commit. | A container runtime driven by Switchyard and never reachable from the test code: Docker's own documentation sets rootless mode as the way to run it without root, and it is not installed here; a design of how the compose file is checked (host mounts, privileged mode, the socket) before it runs. |
| `ci` | Switchyard pushes the branch and reads the project's own CI result through `gh`. The project's workflow is the harness. | A push before the end of the run (Switchyard already pushes at the end, S§7.4), a wait with a bound, and a rule for a workflow the agent changed (a workflow file differing from the base commit's is not trusted: the run reports it instead of waiting for it). |

**A later improvement, not designed here:** a `run_tests` tool, served by Switchyard to the agent's own session, so the author iterates during its stage and does not see a result only after it. It would put an MCP server in a session that has none (`--strict-mcp-config` with no servers, S§7.2), which S§10 has to be changed to allow, so it needs its own design and the owner's decision.

## 10. Acceptance criteria

1. A project declares its tests as an argv with an optional working directory and timeout; one that declares none gets no test step and its stages are told so; a shell string is refused at load; nothing under `switchyard/` names a language, a framework or this repository. Check: tests 1, 2 of section 7 and `grep -rniE "unittest|pytest|python" switchyard/runs switchyard/configuration/schema.py` shows no hit in the new code.
2. The command runs after a write stage in the worktree with a cleaned environment: test 5.
3. The reviewers' and the fix stage's prompts receive the exit code, the duration and the cut output, and a missing run is said in words: tests 3, 4, 13.
4. A failing run feeds the fix stage and shows in the run detail with the command, exit code and output; a command past its timeout is killed with its whole group and recorded: tests 3, 6, and a browser check on a scratch server with a failing fake command, a screenshot in the S5 pull request.
5. The agent still has no interpreter: the enforcement tests pass unchanged (test 11); a diff that touches `enforce.py` `INTERPRETERS` is a gate crossing as before.
6. The sandbox is on by default and fails closed: tests 8, 9, and the S1 note in `docs/unverified.md`.
7. A kind other than `process` is refused at load with the field's path and the words "not built yet", and section 11 says what each later kind needs: test 2 and a read of section 11.
8. `docs/designs/switchyard.md` S§7 and S§10 and `workflow.md` describe the step and its limits, and `CHANGELOG.md` has an Unreleased entry per piece.

## Known gaps (from the cold review of the first two pieces, 2026-12-23)

- The sandbox hides only the home directory: the root is read-only but readable, so a file outside the home (a state directory or a credentials file kept elsewhere) can be read by the command and printed into the stored output. A project whose secrets live outside the home sets nothing today to hide them; a list of paths to hide is a later setting.
- The worktree is writable, so the command can change or delete tracked files, and T9 reverts untracked files only. Such a change shows in the diff the reviewers read.
- `remove_added` also removes a directory the command's removed files left empty, including one that was empty before the run.
- The `fix` stage's own test row is read as the latest one; a custom prompt that uses `{findings}` without `{test_output}` names a test output it does not show.

## 12. More than the tests: named checks (SWYD-63)

**Why.** Run 9c6de14d (SWYD-41) ended `review_ready` with both test runs green, and CI then failed on the type check, which the step did not run. A project usually has tests, a type check and a lint. On 2026-12-23 the owner accepted named checks in the project's config over a wrapper script, which would live in the worktree where the agent can edit it.

**Data.** `TestCommand` gains one optional list; every entry is the same shape:

```python
@dataclass(frozen=True)
class Check:
    name: str                    # [a-z][a-z0-9_-]{0,31}, unique in the list, not "tests"
    command: tuple[str, ...]     # argv, as TestCommand.command

# TestCommand:
    checks: tuple[Check, ...] = ()
```

```toml
[projects.tests]
command = [".venv/bin/python", "tests/timing_run.py"]
checks = [{ name = "types", command = [".venv/bin/pyrefly", "check"] }]
```

**Flow.** The step runs `command` (named `tests`) and then each check in order, all with the same working directory, environment, sandbox, network choice and `timeout_s` (each command has the limit to itself). A failing command does not stop the ones after it, so one run shows every failure. The owner's stop does, and so does a sandbox that cannot start. T9 (leave the worktree as found) applies after each command, so a check does not see the files the tests left. The page adds further checks; the first one of a project is written in the file.

**Record.** Still one `test_runs` row per step, with no new column. `command` stays the JSON argv of `tests`. `status` is the worst of the commands: `stopped`, then `not_started`, `timeout`, `failed`, `passed`. `exit_code` is that of the first command with that status. `output` holds one block per command, headed `== <name>: <status>, exit <n> ==`, the failed ones last so that a reader of the tail sees them; `max_output_bytes` is shared between the blocks and a cut block is marked. `detail` names each command that did not pass. With no `checks` the row is exactly what it is today, with no heading.

Three details fixed in the build. A command with no exit code (`timeout`, `stopped`, `not_started`) has a heading without one. The share of `max_output_bytes` counts the commands' own bytes (the headings and cut marks are on top): a short block is kept whole and the longer ones share the rest equally. `detail` begins `did not pass: ` and names the commands, including one that a stop or the sandbox kept from running (`not run`); `output_bytes` is what all the commands wrote.

**Stages, outcome, page.** They read the row's status, exit code, output and detail. One rule is new: a `not_started` row whose `detail` names a command as `failed` or `timeout` makes `on_findings` true and is listed in `{findings}`, so that a check that cannot start does not hide a failure that can be fixed; a `not_started` row with no such command still applies no fix stage. The sentence of `{test_output}`, the line of `{findings}` and the pull request's `Tests` line name the commands that did not pass.

**Acceptance.** A project with no `checks` behaves as before (the existing tests pass unchanged). A check that fails after passing tests gives a `failed` row, makes the `fix` stage apply and ends the run `checks_failed`. A check's output is in the last bytes of the row's output although the tests printed more than the limit. A bad name, a duplicate name and a shell string are refused at load with the field's path. A check runs with the same environment and sandbox as the tests.
