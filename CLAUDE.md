# Switchyard: instructions for agents working in this repository

@.eng-laws/ENGINEERING_LAWS.md

The engineering laws above are the `.eng-laws` submodule (pinned; a bump is a deliberate commit). If the directory is empty, run `git submodule update --init`. Switchyard adds rules below; where an agent that Switchyard runs cannot do what a law asks (it does not push or open pull requests, and it cannot run an interpreter), "How to work" below says what it does instead.

Switchyard is a local dashboard and runner for coding agents. Python 3.11 or later. A third-party package needs a reason in the pull request and a range with an upper bound in `pyproject.toml` `dependencies` (`docs/designs/settings.md` S1); a test fails on any import under `switchyard/` that is not the standard library, `switchyard` or a declared dependency. Run the tests from a virtual environment holding the dependencies: `python3 -m venv .venv && .venv/bin/pip install -e .`. Types are checked with `pip install pyrefly==1.5.3 && pyrefly check` (CI runs it on the newest Python); it reports no errors, and any error fails it. The design is in `docs/designs/switchyard.md` (S§n) and `docs/designs/workflow.md`; read the section a change touches before changing it.

## How to work

- You work in your own git worktree on your own branch. Commit your work there with `git add` and `git commit`. You do not push, open pull requests, merge, change git config or touch the tracker: Switchyard does the push and the pull request when the run ends.
- You cannot run an interpreter (`python3`, `node`, `sh` and the like are refused in your session), so you cannot run the tests. Read the code and the tests carefully instead; CI runs `python3 -m unittest discover -s tests` on the pull request and the reviewers read your diff.
- A change in behaviour has a test that fails without it, next to the tests of that module (`tests/test_switchyard_<module>.py`), and its own file `changes/<ticket key>.md` (`changes/<slug>.md` without a ticket) holding its changelog entry; `CHANGELOG.md` is edited at a release only (`changes/README.md`). A change to what the design says is a change to the design section in the same commit.
- Keep a change to what the task asks. Do not reformat, rename or tidy code you are not changing, and do not delete or shorten existing comments.
- Commit messages are Conventional Commits with the ticket key at the end of the subject (`fix(runner): ... [SWYD-27]`).

## Do not

- Edit `.githooks/`, `.claude/`, `.github/workflows/`, the state directory, or any file holding credentials. These are the owner's controls; your session refuses them and a diff that touches them is a gate crossing.
- Put a secret, a token, a host name, a private project name or a personal path in code, tests, docs or commit messages. This repository is public.
- Read or print environment variables such as `PLANE_*`.
- Add a dependency, a network call from Switchyard's own code to anything but the configured tracker adapter and `gh`, or a path by which an agent could push, merge or reach the tracker. A model may propose an action (a `Proposal` in the route table, `docs/designs/assistant.md` section 3.5); the owner's click on the page performs it, or a permission the owner gave (a project's `assistant_may`, section 8.3, for that project's assistant only).
- Answer a question you cannot answer from the code or the design by guessing: say so in the report, or ask under "Questions for the owner".

## Layout

`switchyard/` is packages by what they own (S§5 lists the modules): `core/` (types, log, credentials, `enforce.py`, `paths.py`), `integrations/` (`tracker.py`, `githost.py`), `configuration/` (`config.py`, `settings.py`, setup and init), `agents/` (`drivers/` for the Claude and Codex CLIs, `selftest.py`, `mcp.py`, the assistants and the terminal), `cli/` (doctor, preflight, service), `runs/` (`store.py` SQLite, `collector.py` sources and state, `runner/` the stage executor and the parts of `Runner` that are mixins of it, the scheduler, approvals, proposals, designs), `web/` (HTTP in `__init__.py`, the route table in `router.py`, the routes of `Handler` as mixins in `routes/`, `static/` the page), `adapters/` (trackers; named by configs, so they stay at the root), `prompts/` (stage prompts). The root holds `__main__.py` and the packages only; a test keeps it so. Tests mirror the modules in `tests/`.
