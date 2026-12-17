# <img src="docs/assets/logo.png" alt="" height="80" align="absbottom"> Switchyard

**One place to manage the whole engineering lifecycle, from the first question to the merged pull request and on, with coding agents doing the work, you holding the gates, and every step in view.**

Switchyard is a local orchestrator and manager with a dashboard on top: it does not only show the work, it starts it, steers it and gates it. Your tracker keeps the tasks; Switchyard connects them to the agents (Claude Code today, Codex next) and to git and your pull requests, so a piece of work can be investigated, designed, planned, implemented, reviewed and handed to you for merging without you leaving one page, and so you can see, at every step, what is happening, what it cost and what is waiting for you.

It runs on your own machine, uses your existing Claude and Codex subscriptions (no API keys; it never reads your logins), and is plain Python with no dependencies. Plane is the supported tracker; others can be added with a small adapter.

## The idea

Coding agents are good at a step of the work and bad at owning all of it. The rest is management: deciding what to work on, giving each piece a clear statement of done, keeping agents inside safe limits, checking what they produce with fresh eyes, noticing when plan usage or quality drifts, and keeping a record of what happened and why. Switchyard is that management layer.

Three rules shape everything:

- **You hold the gates.** You approve work before it runs (in Switchyard; the approval is mirrored to the tracker). You review and merge what comes out. Agents never merge, never push the default branch, never mark a task done, and never touch your tracker or remote directly: Switchyard does the push, the pull request and the comments.
- **Everything is observable.** Every run, stage, model, plugin set, usage reading, decision and refusal is recorded and shown on the page. If an agent did it, you can see when, with what, and what it said.
- **The tracker stays the source of truth.** Switchyard does not replace it. It reads tasks, writes back state, comments and approvals, and creates follow-up tasks you approved.

## The lifecycle

Where each part of an engineering lifecycle stands. "Built" is in the repository now; "designed" has a reviewed design in [`docs/designs/`](docs/designs/) and is not built; "goal" is the direction, not yet designed.

| Stage | What Switchyard does | State |
|---|---|---|
| Intake | Reads your tracker's tasks and states; you approve a task from the page, and the approval is mirrored to the tracker | built |
| Investigate | A read-only agent studies a question or a defect and reports; audits and research spikes are investigations | built |
| Follow-up | An investigation proposes follow-up work (a fix, a design, a deeper investigation); you edit, approve or dismiss each proposal on the page; approving creates the task under the original one | built |
| Design | An agent writes a design as a pull request; cold reviewers score it; you approve, request changes or send it back; approval records the exact version you approved | designed |
| Plan | An approved design becomes child tasks with dependencies, shown as a flow | designed |
| Implement | An agent works in its own worktree and branch inside a guard; Switchyard pushes the branch and opens the pull request | built |
| Review | Fresh agent sessions review the diff and check each acceptance criterion; you review the pull request | built |
| Merge | You merge. Switchyard never does | by design |
| Unattended running | A scheduler starts approved tasks on its own within limits (daily cap, backlog gate, usage ceiling, a pause switch), and measures how well that works | designed |
| Chains | Investigations and designs that propose work can approve it automatically within limits; code-writing work always waits for you | planned |
| Model and plugins per kind of work | Choose the model, effort and plugins for design, investigation, implementation, review and checks, with an optional rule-based automatic choice | built |
| Deployment | Release and roll out what you merged, with the same gates and record | goal |
| Monitoring and feedback | Watch what runs in production and the health of the work itself, and turn what is found into the next tasks | goal |

Deployment, monitoring and what sits between them are the direction of the project, not something it does today. The rule that Switchyard takes no production action on its own stands until it is designed and you decide otherwise.

## What works today

- **One dashboard** of your Claude Code sessions (and which are waiting for you), your tracker's tasks, your open pull requests with their checks, and how much of your Claude and Codex plan you have used. Open a background session to use its terminal in the page, or read any session's conversation.
- **Runs.** Start an agent on an approved task from the page. It works in its own worktree on its own branch, inside a guard (tool allow-lists, deny rules, and a self-test that proves the guard blocks a push, a merge and a config change before any run is allowed). Switchyard then pushes the branch, opens the pull request and posts a summary comment.
- **Cold review.** Reviews are separate agent sessions with read-only tools and no memory of the author's reasoning.
- **Approval and proposals** from the page, mirrored to the tracker, with finished runs waiting in Needs you until you mark them reviewed.
- **Per-kind settings**: model, effort and plugins for each kind of work, shown per stage in the run detail.
- **Settings and credentials from the page**, including a guarded-change confirmation for anything that affects what agents may do.
- **Ask**: ask a question about your tasks, sessions and pull requests in plain language. An MCP server (`claude mcp add switchyard -- switchyard mcp`) gives your own Claude Code the same data; it can propose actions, and nothing happens until you confirm on the page.

## Roadmap

In the order planned:

1. Unattended dispatch and pilot measures (scheduler, pause, limits, a "Mark done" button that is yours alone).
2. The design phase with owner review, then child tasks and the flow view: the full path from an idea to reviewed pull requests.
3. Chains: approved-by-policy follow-up work for investigations and designs, with depth and usage limits.
4. Codex as a stage agent next to Claude.
5. Deployment and monitoring, and the loop that feeds what they find back into the tracker. These need their own design first.

The details, the decisions behind them and the open questions are in [`docs/designs/switchyard.md`](docs/designs/switchyard.md) and [`docs/designs/workflow.md`](docs/designs/workflow.md).

## Install

You need Linux or WSL, Python 3.11+, `git`, and `gh` and `claude` signed in.

```bash
pipx install "git+https://github.com/andkii/switchyard@main"
switchyard init      # writes your config
switchyard doctor    # checks your setup
switchyard serve     # starts the dashboard
```

Open the link `serve` prints once. After that, `http://127.0.0.1:8790/` is enough. For another browser, `switchyard url` prints the full link.

For Plane, declare `env = ["PLANE_BASE_URL", "PLANE_WORKSPACE_SLUG"]` and `secrets = ["PLANE_API_KEY"]` in `[trackers.plane]` and enter the three values under Settings in the page (stored in `<state_dir>/credentials.json`, mode 0600), or set them where `serve` runs: a value stored on the page wins. The rest of the config can be edited on the same page: changes are saved to `<state_dir>/settings.json` over your file (which is never written) and applied by `Restart now`.

To run it in the background, use `switchyard service install` (needs systemd).

To use Switchyard's data in your own Claude Code: `claude mcp add switchyard -- switchyard mcp`.

## More

- Design: [`docs/designs/switchyard.md`](docs/designs/switchyard.md) (the system) and [`docs/designs/workflow.md`](docs/designs/workflow.md) (the task lifecycle)
- Changes: [`CHANGELOG.md`](CHANGELOG.md)
- The rules its agents follow: [eng-laws](https://github.com/andkii/eng-laws)
- Tests: `python3 -m unittest discover -s tests`
- Git hooks (refuse a push to, and a commit on, `main`): `git config core.hooksPath .githooks`. Switchyard refuses to start a run in a repository without a `core.hooksPath`.
