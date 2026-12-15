# Switchyard

Switchyard is a web dashboard for your coding agents. It runs on your own machine.

It shows, on one page:

- the Claude Code sessions running on your machine, and which ones are waiting for you;
- the tasks in your tracker;
- your open pull requests and their checks;
- how much of your Claude and Codex plan you have used.

You can also ask it questions in plain language, such as "which tasks are in review, and do any of their PRs fail checks?"

Today Switchyard only shows information. The next phase lets it start the work: you pick a ready task, and an agent does the work in its own git worktree and opens a pull request for you to review.

Switchyard uses your existing Claude and Codex subscriptions. It needs no API keys, and it never reads your Claude or Codex login. It is written in plain Python with no dependencies. It works with any task tracker through a small adapter; an adapter for Plane is included.

The agents Switchyard runs follow a set of engineering rules, which live in a separate repository: [eng-laws](https://github.com/andkii/eng-laws).

## Status

| Phase | What it adds | State |
|---|---|---|
| P0 | Groundwork, and the Plane adapter | done |
| P1, P1.5 | The dashboard: sessions, tasks, pull requests and usage on one screen | done |
| P1.6 | Asking questions, on the page or from your own Claude Code | done |
| P1.7 | Install with one command; setup and health checks; run as a service | done |
| P2 | Start an agent on a task from the page. It works in a worktree, gets reviewed by separate agents, and opens a pull request | next |
| P3 | Several agents at once, without you watching, within your usage limits | planned |
| P4 | Codex as an agent and as a reviewer; edit the engineering rules from the page | planned |

The design is in `docs/designs/switchyard.md`, and the research behind it is in `docs/research/agent-orchestrators.md`.

## Install

You need:

- Linux, or Windows with WSL;
- Python 3.11 or newer;
- `git`;
- the GitHub CLI, `gh`, signed in;
- Claude Code, `claude`, signed in.

Codex is optional.

```bash
pipx install "git+https://github.com/andkii/switchyard@main"
switchyard init      # asks a few questions and writes your config file
switchyard doctor    # checks that everything Switchyard needs is in place
switchyard serve     # starts the dashboard
```

`serve` prints a link like `http://127.0.0.1:8790/#<token>`. Open it once. Your browser then remembers the token, so `http://127.0.0.1:8790/` is all you need from then on, even after a restart. To open the dashboard in a different browser, run `switchyard url` to get the full link again.

### Connect your tracker

`init` sets Switchyard up for Plane. Plane needs three environment variables, set wherever `serve` runs: `PLANE_API_KEY`, `PLANE_BASE_URL` and `PLANE_WORKSPACE_SLUG`.

To use a different tracker, write an adapter: a small program that answers JSON requests. The format is in section 6.3 of the design.

### Run it in the background

```bash
switchyard service install
```

This creates a systemd service and prints the commands that turn it on. It needs systemd. On WSL, add these lines to `/etc/wsl.conf`, then restart WSL:

```
[boot]
systemd=true
```

A service doesn't see your shell's environment, so put the Plane variables in `~/.config/switchyard/env`, one `NAME=value` per line, and run `chmod 600` on that file.

### Open it from another computer

Run `ssh -L 8790:127.0.0.1:8790 <your-host>` on the other computer, then open the link there.

## Using it

**The page.** Everything fits on one screen:

- At the top, a row of counts: what needs you, busy sessions, open pull requests, failing checks, tasks by state, and your usage.
- Below it, four panels: *Needs you*, *Sessions*, *Pull requests* and *Tasks*.
- Use the project buttons to show one project at a time.
- Click a task to read its description and acceptance criteria.
- Click a running session to see the end of its log.

**Asking questions.** Type a question in the box at the top of the page. Switchyard answers from its own data. You can ask follow-up questions. The assistant can only read Switchyard's data: it has no shell and no access to your files. If you're close to your usage limit, Switchyard won't start a new answer.

**From your own Claude Code.** Run `claude mcp add switchyard -- switchyard mcp` once. After that, any Claude Code session can read the same data Switchyard shows.

## Security

- The dashboard only listens on your own machine (`127.0.0.1`). It also checks each request's `Host` and `Origin` headers, so websites open in your browser can't use it.
- Every request also needs a secret token, which keeps other programs on your computer out. On WSL that includes Windows programs, which can reach WSL through `localhostForwarding`. This matters more from P2 on, when Switchyard can start agents that change your code.
- The token is saved in `~/.local/state/switchyard/endpoint`, which only you can read, and it stays the same across restarts. To get a new one, stop Switchyard, delete that file, and start it again.
- Switchyard runs the `claude`, `codex` and `gh` commands you're already signed in to. It never opens their login files.

## Configuration

`switchyard init` writes the config file `~/.config/switchyard/switchyard.toml`. It has these sections:

| Section | What it sets |
|---|---|
| `[server]` | the port, and where Switchyard keeps its files |
| `[usage]` | the usage levels at which Switchyard stops starting new work |
| `[agents.claude]`, `[agents.codex]` | how to run each agent |
| `[trackers.plane]` | how to run the tracker adapter |
| `[ask]` | the model and time limit for answering questions |
| `[[projects]]` | one entry per repository, with its tracker project |

Section 6.1 of the design lists every setting, including ones for later phases.

## Development

Run the tests:

```bash
python3 -m unittest discover -s tests
```

To run Switchyard from a checkout without installing it, use `python3 -m switchyard <command>`.

| File | What it does |
|---|---|
| `switchyard/web.py`, `switchyard/static/` | the web server and the page |
| `switchyard/collector.py` | keeps the page's data up to date |
| `switchyard/drivers/` | reads sessions and usage from Claude Code and Codex |
| `switchyard/tracker.py`, `switchyard/adapters/` | talks to the tracker; the Plane adapter |
| `switchyard/githost.py` | reads pull requests and checks through `gh` |
| `switchyard/ask.py`, `switchyard/mcp.py`, `switchyard/prompts/` | answering questions, and the MCP server |
| `switchyard/config.py`, `init.py`, `doctor.py`, `service.py`, `endpoint.py` | the config file, `init`, `doctor`, the service, and the saved token |

Changes are listed in `CHANGELOG.md`.

## The engineering rules

The rules the agents follow live in [eng-laws](https://github.com/andkii/eng-laws), in `ENGINEERING_LAWS.md`. They cover:

- working in worktrees;
- reviewing work with a fresh reviewer;
- testing;
- keeping changes small;
- keeping records.

The same repository is also a Claude Code plugin that enforces some of the rules. For example, it blocks commits and pushes to `main`.

Switchyard doesn't start agents yet, so it doesn't use the rules yet. From P2 on, every agent it starts will run with the plugin turned on and with the rules in its instructions. Until then, if you want your own Claude Code sessions to follow them, install the plugin and add the rules to your projects as the eng-laws README explains.
