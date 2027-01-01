# <img src="docs/assets/logo.png" alt="" height="80" align="absbottom"> Switchyard

**Orchestrate coding agents across your projects: from a tracker task through investigation, design, implementation and cold review to a pull request, attended or unattended, from one dashboard on your own machine.**

Switchyard is a local orchestrator and manager with a dashboard on top: it does not only show the work, it starts it, steers it and gates it. Your tracker keeps the tasks; Switchyard connects them to the agents (Claude Code today, Codex next) and to git and your pull requests, so a piece of work can be investigated, designed, planned, implemented, reviewed and handed to you for merging without you leaving one page, and so you can see, at every step, what is happening, what it cost and what is waiting for you.

It runs on your own machine, uses your existing Claude and Codex subscriptions (no API keys; it never reads your logins), and is plain Python with one dependency (pydantic). Plane and GitHub Issues are the supported trackers; others can be added with a small adapter.

![The Switchyard dashboard](https://i.imgur.com/ZtuLaQA.png)

## 💡 The idea

Coding agents are good at a step of the work and bad at owning all of it. The rest is management: deciding what to work on, giving each piece a clear statement of done, keeping agents inside safe limits, checking what they produce with fresh eyes, noticing when plan usage or quality drifts, and keeping a record of what happened and why. Switchyard is that management layer.

Three rules shape everything:

- **Approve once, and the work runs.** Switchyard gives the agent its own worktree, has fresh agents review the result, pushes the branch, opens the pull request and keeps your tracker up to date. With unattended running on, approved tasks start by themselves, and per-project settings, off by default, can also approve tasks, merge reviewed pull requests and mark merged tasks done.
- **Everything is observable.** Every run, stage, model, plugin set, usage reading, decision and refusal is recorded and shown on the page. If an agent did it, you can see when, with what, and what it said.
- **The tracker stays the source of truth.** Switchyard does not replace it. It reads tasks, writes back state, comments and approvals, and creates follow-up tasks you approved.

## 🧭 The lifecycle

Where each part of an engineering lifecycle stands. ✅ built is in the repository now; 📐 designed has a reviewed design in [`docs/designs/`](docs/designs/) and is not built; 🗺️ planned is next in line; 🎯 goal is the direction, not yet designed.

| Stage | What Switchyard does | State |
|---|---|---|
| 📥 Intake | Reads your tracker's tasks and states; you approve a task from the page, or a project setting approves trusted ones, and the approval is mirrored to the tracker | ✅ built |
| 🔎 Investigate | A read-only agent studies a question or a defect and reports; audits and research spikes are investigations | ✅ built |
| ➕ Follow-up | An investigation proposes follow-up work (a fix, a design, a deeper investigation); you edit, approve or dismiss each proposal on the page; approving creates the task under the original one | ✅ built |
| 📝 Design | An agent writes a design as a pull request; cold reviewers score it; you approve, request changes or send it back; approval records the exact version you approved | ✅ built |
| 🧩 Plan | An approved design becomes child tasks with dependencies, shown as a flow | ✅ children built, 📐 flow view designed |
| 🛠️ Implement | An agent works in its own worktree and branch inside a guard; Switchyard pushes the branch and opens the pull request | ✅ built |
| 👀 Review | Fresh agent sessions review the diff and check each acceptance criterion; you review the pull request | ✅ built |
| 🔀 Merge | You merge the pull request, or, where you turn a project's `auto_merge` on, Switchyard does when the reviews, the tests and GitHub's checks pass ([`automation.md`](docs/designs/automation.md)) | ✅ built |
| ⏱️ Unattended running | A scheduler starts approved tasks on its own within limits (daily cap, backlog gate, usage ceiling, a pause switch), and measures how well that works | ✅ built |
| 🔗 Chains | Investigations and designs that propose work can approve it automatically within limits; code-writing work always waits for you | 🗺️ planned |
| ⚙️ Model and plugins per kind of work | Choose the model, effort and plugins for design, investigation, implementation, review and checks, with an optional rule-based automatic choice | ✅ built |
| 🚀 Deployment | Release and roll out what you merged, with the same gates and record | 🎯 goal |
| 📈 Monitoring and feedback | Watch what runs in production and the health of the work itself, and turn what is found into the next tasks | 🎯 goal |
| 🔭 Observability of Switchyard itself | Switchyard's own log is one format with its source, run and task, and known secrets are replaced; old run files and events are removed by a retention rule; an events view and no lost errors are 📐 designed ([`observability.md`](docs/designs/observability.md)) | 🚧 the log format and retention are built |

Deployment, monitoring and what sits between them are the direction of the project, not something it does today. The rule that Switchyard takes no production action on its own stands until it is designed and you decide otherwise.

## ✅ What works today

- **One dashboard** of your Claude Code sessions (and which are waiting for you), your tracker's tasks, your open pull requests with their checks, and how much of your Claude and Codex plan you have used. Open a background session to use its terminal in the page, or read any session's conversation.
- **Runs.** Start an agent on an approved task from the page. It works in its own worktree on its own branch, inside a guard (tool allow-lists, deny rules, and a self-test that proves the guard blocks a push, a merge and a config change before any run is allowed). Switchyard then pushes the branch, opens the pull request and posts a summary comment.
- **Cold review.** Reviews are separate agent sessions with read-only tools and no memory of the author's reasoning.
- **Designs.** For a kind of work with a design phase, Start design writes a design document and a plan as a draft pull request, scored by cold reviewers; you request changes, approve (the plan is shown first), or stop. Approval makes one child task per plan entry, which you run from the design page once the design is merged; a child that finds the design wrong sends the workflow to rework.
- **Automation you switch on per project**, off by default: approve trusted tasks that have acceptance criteria, merge the pull request of a run whose two reviews left nothing open and whose checks pass (never a design's, and none that changes `.claude/`, the hooks directory or `.github/`), and mark a task done once its pull request is merged. With `auto_merge` off, Switchyard never merges.
- **Approval and proposals** from the page, mirrored to the tracker, with finished runs waiting in Needs you until you mark them reviewed.
- **Per-kind settings**: model, effort and plugins for each kind of work, shown per stage in the run detail.
- **Settings and credentials from the page**, including a guarded-change confirmation for anything that affects what agents may do.
- **GitHub Issues or Plane** as the tracker; with GitHub, a repository is all you need.
- **Other devices**: the dashboard on your phone or laptop, on your own network with a short login code, or through Tailscale.
- **Assistant**: a Claude session in the page, one per project and a general one, read-only for now: it reads and searches its folder and the folders granted to it, and edits no file. Under Work, **Assistants**, press `<project> assistant` or **General assistant**; its terminal opens, and you type your question there. Claude Code must already trust the folder (the page says where to run `claude` once). Folders are granted over the page's API (`/api/grants`); the page has no control for them yet. It can propose a settings change, a new project and a restart, which wait for your Confirm; a first project is still set up by hand.
- **MCP server**: `claude mcp add switchyard -- switchyard mcp` gives your own Claude Code your tasks, sessions and pull requests; it can propose actions, and nothing happens until you confirm on the page.

## 🗺️ Roadmap

In the order planned:

1. ✅ Unattended dispatch and pilot measures (scheduler, pause, limits, a "Mark done" button that is yours alone, unless you turn a project's `auto_done` setting on).
2. 🚧 The design phase with owner review, then child tasks and the flow view: the full path from an idea to reviewed pull requests. The design phase, children, rework and the ready state are built; the flow view is next.
3. 🚧 Automation you choose per project ([`automation.md`](docs/designs/automation.md)): approving, merging and closing without a click are built.
4. 🚧 An assistant in the dashboard that sets up projects and drives Switchyard for you ([`assistant.md`](docs/designs/assistant.md)): a read-only one that proposes actions, settings changes and new projects is built; the first setup is yours.
5. Chains: approved-by-policy follow-up work for investigations and designs, with depth and usage limits.
6. Codex as a stage agent next to Claude.
7. Deployment and monitoring, and the loop that feeds what they find back into the tracker. These need their own design first.

The details, the decisions behind them and the open questions are in [`docs/designs/switchyard.md`](docs/designs/switchyard.md) and [`docs/designs/workflow.md`](docs/designs/workflow.md).

## 🔧 Set up

You need Linux or WSL, Python 3.11 or later, `git`, and `gh` and `claude` signed in.

**1. Install and start.**

```bash
pipx install "git+https://github.com/andkii/switchyard@main"
```

**For GitHub Issues, skip `init`** (it writes a config for Plane). `switchyard serve` without a config file starts in setup mode, and the page does the setup:

```bash
switchyard serve     # starts the dashboard; set it up in the page
```

Run `switchyard doctor` after you have finished the setup.

For Plane, write a config first:

```bash
switchyard init      # asks a few questions and writes ~/.config/switchyard/switchyard.toml
switchyard doctor    # checks the setup and says what to fix
switchyard serve     # starts the dashboard
```

`init` asks for a port and, for each project, its repository, its Plane project and which of its states mean "work started" and "in review". It never overwrites an existing file.

With either tracker, open the link `serve` prints once; after that `http://127.0.0.1:8790/` is enough (with the default port), and `switchyard url` prints the full link for another browser. To keep it running in the background, `switchyard service install` (needs systemd).

**2. Connect your tracker, in the page.** GitHub Issues needs no address and no key: it uses the login of `gh auth login` (see [GitHub Issues as the tracker](#-github-issues-as-the-tracker)). For Plane, open Settings and enter your Plane address, workspace and API key under Credentials, then press Check connection. The values are stored in the state directory (`~/.local/state/switchyard`, file mode 0600) and the key is never shown again. You can also set them as environment variables where `serve` runs; a value entered on the page wins.

**3. Change settings, in the page.** The rest of the configuration (limits, usage ceilings, the model, effort and plugins for each kind of work, pipelines and more) is edited in the same Settings drawer. Your `switchyard.toml` is never written: changes go to an overlay beside the state, and anything that affects what agents may do shows its old and new value and waits for your confirmation. A saved change applies as soon as it is saved, and a run that is going keeps the settings it started with. Where something has to wait for a restart, Settings says why beside the buttons.

A project's `worktree_setup` commands (an install, for example) must be repeatable: a send back, and a design revision or retry, run them again in the worktree of the earlier run, and a restart of the server during the step runs them again too. For a Python virtual environment use `["python3", "-m", "venv", "--clear", ".venv"]`; without `--clear` the second run can fail.

**4. Before the first run.** Runs are refused until these hold, and `switchyard doctor` names whichever does not:

- the guard plugin is installed (`init` prints the command: `claude plugin install eng-laws@eng-laws`);
- each project repository has `core.hooksPath` set, with hooks that refuse a push to the default branch (this repository's are in `.githooks`: `git config core.hooksPath .githooks`);
- for a pipeline that opens a pull request, `gh` knows the host of a remote of the repository (`gh auth login`);
- `switchyard selftest` has passed. It starts real agent sessions in a scratch repository and checks that a push, a merge and a config change are all blocked. It uses a few turns of your plan, and has to be run again after the `claude` CLI, the guard plugin or a tool list changes.

Then approve a task in the page and press Run.

**Use it from another device.** The server listens on `127.0.0.1` only, unless you turn on the local network switch (next paragraph). To reach it encrypted, from anywhere on your tailnet, run [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) on the same computer for Switchyard's port; Switchyard does not run or configure it, and Tailscale Funnel (public) is not supported. Then give the HTTPS address it shows as the public origin, under Settings, Remote access (or `public_origin = "https://..."` under `[server]` in `switchyard.toml`), without a path or a final `/`. Saved on the page, it applies at once; after an edit of the file, restart. `switchyard url` prints the remote link next to the local one. The token in it is the login: whoever holds it is you, so after a lost device stop `serve`, delete the `endpoint` file in the state directory and start it again. The computer must be on and awake. This has not yet been tried through Tailscale itself ([not yet verified](docs/unverified.md)). `ssh -L 8790:127.0.0.1:8790 <host>` also works, with no setting.

**On your local network, without Tailscale.** Two things, both under Settings on the computer that runs Switchyard:

1. Turn on **Local network** (under Remote access; or `local_network = true` under `[server]`), save and confirm; it applies at once (after an edit of the file, restart).
2. Under **Login code**, set 6 characters (letters, digits or punctuation; letter case counts).

Then on the other device open `http://<computer name>:8790/`, or with `.local` after the name (the name `hostname` prints, or its first part when it has dots; which form resolves depends on your network), and type the code. A private IP address works too. After 5 wrong codes, further tries are refused for a minute, then for twice as long after each further wrong one, up to a day; setting a new code resets that, and `switchyard url` still works. Clearing the code stops new logins but does not log out a device that has the token: for that, stop `serve`, delete the `endpoint` file in the state directory and start it again.

**What plain http exposes.** This is not encrypted. Anyone on the network who can capture traffic can read the login code, the token and everything the page shows, the terminals included, and can then do whatever you can do in Switchyard. Turn it on only on a network you trust, and do not forward the port from the internet. The server listens on every interface of the computer, but answers only a client whose address is private or link-local, or an IPv6 address in the same /64 as the computer's own; any other connection is closed without an answer. So a network that gives its computers public IPv4 addresses is not served. This does not cover the default WSL forwarding below: there the server sees Windows' address, not the client's, so what Windows and its firewall let in is what reaches Switchyard.

**Under WSL** the other device reaches Windows, not WSL, so Windows has to pass the connection on; Switchyard does not configure Windows. Microsoft's [WSL networking page](https://learn.microsoft.com/en-us/windows/wsl/networking) gives two ways:

- Default (NAT) networking: in an administrator PowerShell, `netsh interface portproxy add v4tov4 listenport=8790 listenaddress=0.0.0.0 connectport=8790 connectaddress=<the address "wsl hostname -I" prints>`. The rule holds a fixed address, so set it again if that address changes. The page gives no Windows Firewall step for this; if the device still cannot connect, check that the firewall lets the port in.
- Mirrored networking (Windows 11 22H2 or later): `networkingMode=mirrored` under `[wsl2]` in `.wslconfig`, then allow the port in the Hyper-V firewall, in an administrator PowerShell: `New-NetFirewallHyperVRule -Name "Switchyard" -DisplayName "Switchyard" -Direction Inbound -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol TCP -LocalPorts 8790`.

The name to type is the one the other device resolves to the Windows computer, and it is accepted only when it is also the name `hostname` prints inside WSL (or its first part). This has not yet been tried from a second device ([not yet verified](docs/unverified.md)).

**Use it from your own Claude Code.** `claude mcp add switchyard -- switchyard mcp` gives it your tasks, sessions, pull requests and runs. It can propose actions; nothing happens until you confirm on the page.

## 🐙 GitHub Issues as the tracker

A repository on github.com is enough: its issues are the tasks. There is no key to enter; sign in with `gh auth login`.

**Set it up.** Start `switchyard serve`, open the link it prints and open Set up. Then, on that page:

1. Under Tracker, choose `github` and press Add tracker.
2. Under Agent, press Use next to `claude`.
3. Under Project, enter a project id (a short name of your choice) and the path of the repository's main checkout. Press "List the tracker's projects" and pick the repository (`owner/name`), choose In Progress for work started and In Review for an open pull request, and press Add project.
4. Press "Add the standard pipelines".
5. Press Finish, check the listed settings, press "Confirm and save", then Restart now.

**States.** An issue's state is whether it is open or closed, plus at most one `status:` label:

| State | On the issue |
|---|---|
| Backlog | open, label `status:backlog` |
| Todo | open, no `status:` label |
| In Progress | open, label `status:in-progress` |
| In Review | open, label `status:in-review` |
| Done | closed as completed |
| Cancelled | closed as not planned or as a duplicate |

An open issue with two or more of these labels reads as the one lowest in the table. Switchyard creates a `status:` label and the `agent-ready` label when it first needs one.

**Tasks.** Acceptance criteria are read from the issue's body, under a heading that starts with "Acceptance criteria". A `kind:<name>` label sets the kind of work. Switchyard creates no `kind:` label: create those yourself, since approving a follow-up is refused while its label is missing.

**Approval.** On a private repository the `agent-ready` label approves a task. **On a public repository the label does not approve**, since an issue template can label a stranger's issue: approve the task on the page. The page copies the approval to the label.

**Comments on a public repository are limited**, because anyone can read them: a run's outcome and pull request link, that it waits or is paused, and the step of a design workflow, with no reports, findings, questions, errors, paths or your own texts. The project setting `public_comments = "full"` gives the whole comments; changing it on the page asks you to confirm. The limit covers issue comments only, not the text of pull requests or the comments on them, nor the issues Switchyard creates: a design's sub-issues and approved follow-ups carry their title, brief and criteria in full.

## 📚 More

- Design: [`docs/designs/switchyard.md`](docs/designs/switchyard.md) (the system) and [`docs/designs/workflow.md`](docs/designs/workflow.md) (the task lifecycle)
- Changes: [`CHANGELOG.md`](CHANGELOG.md)
- The rules its agents follow: [eng-laws](https://github.com/andkii/eng-laws)
- Tests: `python3 tests/timing_run.py` (with a timing report) or `python3 -m unittest discover -s tests`
