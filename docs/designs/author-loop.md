# One author session that writes, tests and fixes (SWYD-82)

A second pipeline, to be compared with `deliver`: the author gets a shell, so it can run code while it writes, and the findings of the review go back to the same session. The owner approved this document on 2026-12-25. Built: S2 of section 8 (`shell`, its sandbox and the selftest; `switchyard.md` section 10 says what the code does) and S3 (`continues`, SWYD-89; `switchyard.md` S§7.2). Section 1 describes the code before that.

Read with: `docs/designs/switchyard.md` S§7.2 (stages) and S§10 (enforcement), `docs/designs/test-step.md`, `docs/designs/send-back.md`.

## 1. What is true today

- A write stage may read, edit and run four `git` subcommands. It cannot run code. `enforce.forbidden` refuses unrestricted `Bash`, interpreters and wrappers in any config (`switchyard/core/enforce.py`).
- Switchyard runs the tests itself after a write stage ends (`test-step.md`). The author sees the result only through a later stage.
- The `fix` stage is a new session. It reads the task and the code again.
- Measured on this repository's run history on 2026-12-25 (about 36 runs, so read it as a first look): the three checking stages were $41 of $107; runs that ended `capped` were $30; the fix stage ran in 29 runs; 8 of 52 test runs failed. How many stage findings were real was not measured.

## 2. What Claude Code offers

From the Claude Code documentation (settings reference and the sandbox pages at `code.claude.com/docs`), read on 2026-12-25:

- A Bash sandbox (`sandbox.enabled`), built on `bubblewrap` and `socat` on Linux and WSL2.
- `sandbox.failIfUnavailable`: refuse to start without a working sandbox. `sandbox.allowUnsandboxedCommands = false`: no retry outside it. `sandbox.autoAllowBashIfSandboxed`: run sandboxed commands without a prompt.
- Writes are limited to the working directory and temporary directories. Reads cover most of the filesystem, credential files included, unless `filesystem.denyRead` names them.
- Network access goes through a domain allow list (`network.allowedDomains`, empty by default; `network.strictAllowlist` denies instead of prompting).
- In a linked worktree the repository's common `.git` directory is writable, so `git commit` works. The documentation warns that a sandboxed command can plant files there which `git` later runs outside the sandbox.
- `sandbox.excludedCommands` runs the named commands outside the sandbox, with no sandbox limits. Its documented example is `docker compose *`.

## 3. Decisions

| # | Decision | Why |
|---|---|---|
| L1 | A write stage may declare `shell = true`. It gets `Bash`, inside Claude Code's sandbox, with settings that Switchyard writes: `failIfUnavailable`, `allowUnsandboxedCommands = false`, `autoAllowBashIfSandboxed`, `strictAllowlist`. No role list can allow `Bash` by itself: `enforce.forbidden` is unchanged. | One named way to get a shell, always with its boundary. |
| L2 | The sandbox denies reading Switchyard's state directory (API token, stored tracker credentials, run store), its configuration directory, the credential paths of `gh`, git and SSH, and the logins of the agent CLIs (`~/.claude/.credentials.json`, `~/.claude.json`, `~/.codex/auth.json`, and the same files under `CLAUDE_CONFIG_DIR` and `CODEX_HOME`). It denies writing `<repo>/.git/hooks`, `<repo>/.git/config`, the hooks directory and `.claude/settings*` in both trees, and what of `<repo>/.git` a commit from the worktree does not write (the list is in `switchyard.md` section 10). No domain is allowed unless the project names it. | The `Read` and `Edit` deny rules of `enforce.deny_rules` do not bind a shell, so the sandbox must repeat them. Without network and login the shell cannot push or merge, and Switchyard runs `git` in the main checkout, where planted hooks or config would run unsandboxed. |
| L3 | A project may set `docker = true`, which runs `docker compose *`, and no other command, outside the sandbox. Switchyard itself adds the allow entry for it (`enforce.forbidden` keeps refusing `docker` in a role list). The setting is guarded and the page says that it gives the agent everything the owner's user has, and root, so push and merge too. | A project that develops in containers has no sandboxed way to run its tests. The owner chooses this per project; it is never a default. |
| L4 | A later write stage may declare `continues = "<stage>"`. It resumes that stage's session with its own prompt. A read stage can never declare it, so a review stays cold (D10). | The author already knows the code. |
| L5 | The test step is unchanged. Switchyard still runs the tests after each write stage and decides the outcome from its own run, not from what the agent says. | An agent's report that tests passed is not evidence. |
| L7 | A stage with a shell is told so: the sentences that say it cannot run tests (`prompts/author.md`, `{test_output}` before the first test run) are replaced for it. | Otherwise the agent follows its prompt and never runs them. |
| L8 | `continues` resumes the named stage's session with the model, effort and plugins that stage started with. In a derived pipeline that has no such stage (a sent-back run), the stage starts a new session. | A send-back removes the author stage. |
| L9 | `[projects.shell]` and the generated sandbox settings are part of the selftest marker, and the selftest runs under them. | A changed boundary must be tested before it is used. |
| L6 | `deliver` is unchanged. The new pipeline is added beside it. | A comparison needs both. |

## 4. Data model

```python
@dataclass(frozen=True)
class StageSpec:            # two fields added to the existing class
    shell: bool = False             # role "write" only
    continues: str | None = None    # name of an earlier write stage of this pipeline; its session is resumed

@dataclass(frozen=True)
class ShellSettings:        # Project.shell, table [projects.shell], guarded
    allowed_domains: tuple[str, ...] = ()
    docker: bool = False                  # `docker compose *` runs outside the sandbox (L3)
```

Refused when the config is loaded: `shell` or `continues` on a read stage; `continues` naming a stage that is missing, later, not a write stage, or of another agent; `shell` on an agent whose driver is not `claude`.

```toml
[pipelines.deliver_loop]
output = "pr"
run_caps = { turns = 300, seconds = 9900 }
stages = [
  { name = "author",        role = "write", agent = "author", prompt = "prompts/author.md",      caps = { turns = 80, seconds = 3600 }, asks = true, shell = true },
  { name = "defect_review", role = "read",  agent = "claude", prompt = "prompts/review.md",      caps = { turns = 25, seconds = 900 } },
  { name = "fix",           role = "write", agent = "author", prompt = "prompts/fix.md",         caps = { turns = 40, seconds = 1800 }, when = "on_findings", shell = true, continues = "author", asks = true },
  { name = "final_check",   role = "read",  agent = "claude", prompt = "prompts/criteria.md",    caps = { turns = 25, seconds = 900 }, when = "after_fix" },
]
```

`defect_review` already reports one line per acceptance criterion, so this pipeline has no separate `criteria_check`.

## 5. What the shell changes in S§10

S§10 keeps `git push`, `git config` and `gh` out of the tool lists. With a shell that list no longer says what the agent can run. The boundary becomes the sandbox (network, credential reads, writes) plus the guard plugin and the deny rules as a second layer. With `docker = true` there is no boundary at all, since Docker is root. This is an exception to the repository rule against adding a path by which an agent could push, merge or reach the tracker, and only the owner can grant it (Q1). The shell can also write the rest of the shared `.git`, other branches' refs included, because `git commit` needs it.

GitHub branch protection does not close the gap by itself: it binds other logins, and the owner's own login is exempt where "enforce for administrators" is off, as it is on this repository today.

S§10's text changes in the same pull request as the code.

## 6. To measure before the build (S1, a spike, no product code)

Each is unknown today, and a failed one changes the design.

1. Under `claude -p --permission-prompts none`, do sandboxed commands run without a prompt, and is a command that needs a domain denied rather than left waiting?
2. Does `git commit` work in a run's worktree with `.git/hooks` and `.git/config` denied?
3. Do `gh`, `git push` and reading the `gh` login fail from inside the shell?
4. Do this repository's tests, which use `bubblewrap` themselves and bind local ports, run inside the sandbox?
5. Does `docker compose` run outside the sandbox under `--permission-prompts none` with Switchyard's allow entry, also with variables in front or in a pipeline?
6. `socat` is not installed on the owner's machine; the sandbox needs it.
7. Does reading each path of L2 fail from the shell, and can a settings file in the worktree widen the generated sandbox settings?

### 6.1 Results of the spike (2026-12-25)

Claude Code 2.1.358 on WSL2, a scratch repository with a linked worktree, `claude -p --permission-prompts none` with the settings of L1 to L3 passed by `--settings`, model Haiku. One trial of each. Switchyard's guard plugin, deny rules and allow list were not loaded.

| # | Result |
|---|---|
| 1 | A sandboxed script ran without a prompt. A domain that is not allowed was refused at once (HTTP 403 from the sandbox proxy), not left waiting. A command written `PYTHONPATH=. <interpreter> ... \| grep ...` needed approval and was denied; the same line inside a script file ran. The cause was not looked into. |
| 2 | `git commit` works. Writing `.git/hooks` and `.git/config` of the main repository fails. `git update-ref` of another branch succeeds, as section 5 expects. |
| 3 | `gh` finds no login and no domain is reachable. `git push` to a bare repository under a temporary directory succeeds: a remote that is a writable local path is not protected. |
| 4 | `test_switchyard_testing` (one test skipped, which outside the sandbox runs) and `test_switchyard_web` pass, local ports included. `bwrap` cannot create a namespace inside the sandbox, so a project whose tests need it cannot run them there. The whole suite was not run. |
| 5 | A bare `docker compose ls` runs outside the sandbox. With a variable in front it needs approval and is denied. In a pipeline it stays in the sandbox and cannot reach the Docker socket. So L3 works only for a bare `docker compose` command, and the stage prompt has to say so. `build` and `run` were not tried. |
| 6 | `socat` was installed for the spike. |
| 7 | The `gh` configuration and Switchyard's configuration directory read as empty, and the other denied files cannot be read. A `.claude/settings.json` in the worktree that added an allowed domain, an `allowRead` and an `allowWrite` widened none of the three. Its `excludedCommands` entry was not tested in a way that shows the result. |

What this changes: Q1 stands. The build must keep the run's remote out of the writable paths (row 3), `{test_output}` and the stage prompt must give the `docker compose` form that works (row 5), and Switchyard's selftest must check row 7 for `excludedCommands` before the setting is offered.

## 7. Comparison

- Five tasks of different size, each run through both pipelines from the same base commit, with the same model and effort set on every stage of both.
- Per run: cost, wall time, outcome, turns, and the number of important findings an outside `/code-review medium` then confirms.
- `deliver_loop` replaces `deliver` as the default only if it has no more confirmed important findings in total, and costs or takes less. Anything else is reported to the owner with the numbers. Five tasks show a large difference and not a small one.

## 8. Build order

S1 the spike of section 6. S2 `shell` and the generated sandbox settings, with the selftest showing the blocks. S3 `continues`. S4 `[projects.shell]`, the guarded setting and the page text. S5 the comparison.

## 9. Questions for the owner

- **Q1. Sandboxed shell by default, unsandboxed only for named patterns?** *Recommendation:* yes (L1 to L3), with `docker = true` only for a project that needs it. The alternative is a shell with no sandbox, as in a session you start yourself: simpler and works with every tool, but a run nobody watches can then push and merge.
- **Q2. Drop `criteria_check` in the new pipeline?** *Recommendation:* yes, as above. Keeping it would isolate the effect of the shell and the continued session, at the price of testing something other than what was proposed.
- **Q3. Is a separate `run_tests` tool (SWYD-83) still wanted?** *Recommendation:* decide after the spike. If the sandbox runs a project's tests, the tool adds nothing.
