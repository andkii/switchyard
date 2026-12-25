# One author session that writes, tests and fixes (SWYD-82)

A second pipeline, to be compared with `deliver`: the author gets a shell, so it can run code while it writes, and the findings of the review go back to the same session. Nothing here is built. The owner approves this document first.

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
| L2 | The sandbox denies reading the credential paths of `gh`, git and SSH, and denies writing `<repo>/.git/hooks` and `<repo>/.git/config`. No domain is allowed unless the project names it. | Without network and without the login the shell cannot push or merge. Switchyard runs `git` in the main checkout, so planted hooks or config would run outside the sandbox. |
| L3 | A project may name `unsandboxed` command patterns (for Docker: `docker compose *`). The setting is guarded and the page says that such a command can do anything the owner's user can, Docker included (which is root on the machine). | A project that develops in containers has no sandboxed way to run its tests. The owner chooses this per project; it is never a default. |
| L4 | A later write stage may declare `continues = "<stage>"`. It resumes that stage's session with its own prompt. A read stage can never declare it, so a review stays cold (D10). | The author already knows the code. |
| L5 | The test step is unchanged. Switchyard still runs the tests after each write stage and decides the outcome from its own run, not from what the agent says. | An agent's report that tests passed is not evidence. |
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
    unsandboxed: tuple[str, ...] = ()     # command patterns run outside the sandbox (L3)
```

Refused when the config is loaded: `shell` or `continues` on a read stage; `continues` naming a stage that is missing, later, not a write stage, or of another agent; `shell` on an agent whose driver is not `claude`.

```toml
[pipelines.deliver_loop]
output = "pr"
run_caps = { turns = 300, seconds = 9900 }
stages = [
  { name = "author",        role = "write", agent = "author", prompt = "prompts/author.md",      caps = { turns = 80, seconds = 3600 }, asks = true, shell = true },
  { name = "defect_review", role = "read",  agent = "claude", prompt = "prompts/review.md",      caps = { turns = 25, seconds = 900 } },
  { name = "fix",           role = "write", agent = "author", prompt = "prompts/fix.md",         caps = { turns = 40, seconds = 1800 }, when = "on_findings", shell = true, continues = "author" },
  { name = "final_check",   role = "read",  agent = "claude", prompt = "prompts/final_check.md", caps = { turns = 25, seconds = 900 }, when = "on_findings" },
]
```

`defect_review` already reports one line per acceptance criterion, so this pipeline has no separate `criteria_check`.

## 5. What the shell changes in S§10

S§10 keeps `git push`, `git config` and `gh` out of the tool lists. With a shell that list no longer says what the agent can run. The boundary becomes the sandbox (network, credential reads, writes) plus the guard plugin and the deny rules as a second layer. With an `unsandboxed` pattern there is no boundary for those commands.

GitHub branch protection does not close the gap by itself: it binds other logins, and the owner's own login is exempt where "enforce for administrators" is off, as it is on this repository today.

S§10's text changes in the same pull request as the code.

## 6. To measure before the build (S1, a spike, no product code)

Each is unknown today, and a failed one changes the design.

1. Under `claude -p --permission-prompts none`, do sandboxed commands run without a prompt, and is a command that needs a domain denied rather than left waiting?
2. Does `git commit` work in a run's worktree with `.git/hooks` and `.git/config` denied?
3. Do `gh`, `git push` and reading the `gh` login fail from inside the shell?
4. Do this repository's tests, which use `bubblewrap` themselves and bind local ports, run inside the sandbox?
5. Does an `unsandboxed` pattern match `docker compose` when the agent writes it with variables in front or in a pipeline?
6. `socat` is not installed on the owner's machine; the sandbox needs it.

## 7. Comparison

- Five tasks of different size, each run through both pipelines from the same base commit, the same model and effort.
- Per run: cost, wall time, outcome, turns, and the number of important findings an outside `/code-review medium` then confirms.
- `deliver_loop` replaces `deliver` as the default only if it has no more confirmed important findings in total, and costs or takes less. Anything else is reported to the owner with the numbers. Five tasks show a large difference and not a small one.

## 8. Build order

S1 the spike of section 6. S2 `shell` and the generated sandbox settings, with the selftest showing the blocks. S3 `continues`. S4 `[projects.shell]`, the guarded setting and the page text. S5 the comparison.

## 9. Questions for the owner

- **Q1. Sandboxed shell by default, unsandboxed only for named patterns?** *Recommendation:* yes (L1 to L3). The alternative is a shell with no sandbox, as in a session you start yourself: simpler and works with every tool, but a run nobody watches can then push and merge.
- **Q2. Drop `criteria_check` in the new pipeline?** *Recommendation:* yes, as above. Keeping it would isolate the effect of the shell and the continued session, at the price of testing something other than what was proposed.
- **Q3. Is a separate `run_tests` tool (SWYD-83) still wanted?** *Recommendation:* decide after the spike. If the sandbox runs a project's tests, the tool adds nothing.
