# The assistant, and using Switchyard from another device

Status: accepted by the owner, 2026-12-28 (SWYD-97). R1 is built (SWYD-106), not yet tried through Tailscale (U3, U4); the rest is not built.

## 1. What the owner asked for

An interactive Claude session inside Switchyard that answers questions, sets up projects and drives the operations the owner drives. Its changes wait on the owner. It may read and write the folders the owner gives it. The dashboard and the assistant are usable from the owner's other devices, from anywhere.

## 2. What exists

- The Ask box: one headless `claude -p` whose only tools are Switchyard's (`agents/ask.py`, S§9.5). It cannot read a folder.
- A terminal in the page that attaches to a background Claude session (`agents/term.py`, `workflow.md` 4).
- MCP action tools that only propose: `start_run`, `stop_run`, `answer_run`, `send_back_run`, `stop_session`. The owner confirms on the page (`runs/pending.py`, `web/__init__.py` `post_action`).
- Routes marked `only=` refuse a model: settings, setup, credentials, approve, review, design actions, restart (`web/router.py`).

## 3. The assistant

### 3.1 A background session, in the page's terminal

Switchyard starts `claude --bg` and the page shows it in the existing terminal. The conversation persists and permission prompts are answered there.

It runs on the owner's subscription, so starting it is refused above the usage ceiling, as the Ask box is now. A new `[assistant] model` setting names its model. It has no turn or time cap, like a session the owner starts by hand.

### 3.2 How it is started

```
claude --bg --restricted --permission-mode manual
       --tools "Read,Glob,Grep,Edit,Write"
       --strict-mcp-config --mcp-config <switchyard only>
       --allowedTools "mcp__switchyard__*"
       --add-dir <each granted folder> --settings <deny rules>
       --append-system-prompt <prompts/assistant.md> --name switchyard-assistant
```

Its working directory is an empty directory of its own, `<state_dir>/assistant`, as the Ask box uses `<state_dir>/ask`. `--restricted` lets it read that directory and the granted folders only. The MCP server is `python -m switchyard --config <the server's config> mcp`, which reads the URL and token from the endpoint file, so no token is on a command line. A1 checks that Claude Code accepts this directory without a trust prompt and that the MCP server finds the running serve.

Probed on Claude Code 2.1.358 on 2026-12-28, in background sessions:

| Observation | Result |
|---|---|
| `--restricted`, read outside the working directory | refused |
| `--restricted` without `--permission-mode manual` | the session ran in `auto` mode and wrote a file without asking |
| `--restricted` without `--tools` | the session still had `Agent`, `WebSearch`, `SendMessage`, the artifact publishing tools and others |
| with `--permission-mode manual` and `--tools` | exactly the five file tools; a write waited on a permission prompt |
| `--add-dir` of a folder that Claude Code does not trust | the start is refused |
| Switchyard's MCP tools in the first turn | not yet connected, so not called |

So both `--permission-mode manual` and `--tools` are required, and a test reads the argument list for them.

**What a write prompt does not guarantee.** The prompt offers to allow edits for the rest of the session, and Switchyard cannot remove that choice from the terminal. If the owner takes it, later writes in the granted folders are not asked about. `claude --help` states that `--restricted` ignores user, project and local settings files, so an allow rule there does not apply; A1 checks it. The deny rules of `--settings` also cover writes to `.git/`, `.claude/`, `.githooks/` and `.github/workflows/` in every grant, which hold whatever the mode; A1 checks that too.

### 3.3 No shell, no web (section 7)

A session with a shell runs as the owner. It can read the page's token (`switchyard url`) and call the API as the page, so it could confirm its own proposals. Without `Bash` and web tools it can change things in two ways only: a file write the owner approves at the prompt, and a proposal the owner confirms on the page.

What this costs: it cannot run tests, `git` or `gh` itself. Code changes are tasks that the pipeline builds, and what the owner or the assistant needs from `gh` or the tracker is a tool (3.5).

### 3.4 Folders

The owner grants folders on the page (page only). Switchyard refuses the home directory itself, and a folder that is, contains, or lies inside one in `REFUSED_FOLDERS`. Claude Code must already trust the folder; if not, the page says to run `claude` there once. Switchyard never sets that trust. The deny rules of `--settings` keep `Read` from the files in `SECRET_FILES`. The documentation calls the effect of a `Read` rule on `Grep` and `Glob` best-effort (<https://code.claude.com/docs/en/permissions>), so A1 probes that neither returns a denied file's contents; if one does, that tool is dropped. A secret kept in a file with another name is readable: grant folders with that in mind.

```python
@dataclass(frozen=True)
class Grant:
    path: str              # resolved, absolute
    granted_at: float

REFUSED_FOLDERS = (state_dir, config_dir, "~/.claude", "~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", switchyard_install)
SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "*credentials*.json")     # Read deny rules in every grant
```

### 3.5 Tools, as data

Today the actions a model may propose are not in the route table: `post_action` answers them when no route matches, from the `if` chain `Handler.action_for` (five proposable actions, and worktree removal, which is page only). `dispatch` refuses a model on every `only=` route. So those actions move into `ROUTES` with their Origin check, `dispatch` changes to let a model through to a `Proposal`, and worktree removal stays without one.

A route whose path captures a verb (`approve|withdraw|done`, the design actions, a proposal's `approve|dismiss`, a setup step) has one `Proposal` for each verb that a model may propose, and no other verb is open:

```python
@dataclass(frozen=True)
class Proposal:
    tool: str                      # McpTool.name
    check: str                     # Handler method: refuse now what the page would refuse
    summary: str                   # Handler method: what the card shows, built by the server
    pin: str | None = None         # Handler method: what must still be true at Confirm (a head sha, a digest)

Route(..., only=OWNER, proposals={"approve": Proposal("approve_task", ...), "withdraw": Proposal("withdraw_task", ...)})
```

A verb or route with no `Proposal` stays closed to a model. Which setup steps are proposable is written here before A3 is built.

| Proposable | Never proposable |
|---|---|
| approve and withdraw a task, mark done, mark a run reviewed | credentials |
| start, stop, answer, send back a run; design actions | confirming or cancelling a proposal |
| change a setting, set up a project, restart | granting a folder |
| create, update and comment on a task | |
| merge a pull request (pinned to its head sha, shown with its checks) | |

New read tools: a pull request's diff, checks and review text; settings; the event log. A card shows the whole change: old and new for a setting, the full text of a task or a comment.

### 3.6 What this changes in the rules

The rule that no agent has a path to push, merge or reach the tracker (`CLAUDE.md`, `workflow.md`) stays for stage agents. For the assistant it becomes: it proposes, and only the owner's click on the page performs. The same holds for approval (`workflow.md` 5F.1). `CLAUDE.md`, `workflow.md` and `switchyard.md` (sections 1 and 9) change in the slice that adds the tool.

### 3.7 Untrusted text

Tickets, pull requests and logs are written by others. The assistant reads them and the granted folders, has no network of its own, and everything it sends outward is a card the owner reads first.

## 4. Using Switchyard from another device

Today the server binds `127.0.0.1` and accepts only that `Host` and `Origin` (S§9.2; `web/__init__.py`). S§9.2 names an SSH tunnel for remote use.

Proposed: Tailscale Serve, which gives the local port an HTTPS address that only the owner's tailnet reaches (<https://tailscale.com/docs/features/tailscale-serve>).

- With the proxy the server still binds `127.0.0.1`. Tailscale Funnel (public) is not supported.
- A new guarded setting `[server] public_origin` adds one `Host` and one `Origin` to the two accepted now.
- `static/term.js` opens `ws://`; it uses `wss://` when the page is HTTPS.
- `switchyard url` prints the remote address too.
- The token stays the login. A device that holds it is the owner: a lost device means a new token (S§9.2).

**On the local network, without Tailscale** (owner, 2026-12-28; the contract is S§9.2). Without a proxy the other device got a 403, its `Host` not being allowed, and the owner wants nothing to type that changes, such as an IP address:

- A guarded switch `[server] local_network` (default off) makes the server listen on every interface and accept this computer's private and link-local addresses and its host name or that name's first label, with or without `.local`. No other domain name is accepted.
- A 6-character login code, stored hashed, is exchanged at the page for the token, with a growing wait after 5 wrong codes.
- This is **plain http**: anyone on the network who can capture traffic can read the code and the token. The owner was told and chose to have it; the proxy above remains the encrypted way.

The computer running Switchyard must be on and awake. R1 also updates `switchyard.md` S§9.2 and D13, which say remote use is `ssh -L` and only the loopback `Host` is accepted.

## 5. Not known yet

| | Question | Settled by |
|---|---|---|
| U1 | Do the MCP tools connect for later turns of a background session? | slice A1, first step |
| U2 | Do `--restricted`, `--tools` and `--append-system-prompt` survive `claude respawn` and a supervisor restart? The documentation does not say. | A1; if not, Switchyard never respawns it and starts a new one |
| U3 | What `Host` and `Origin` does Tailscale Serve send, and does it pass WebSockets? The documentation does not say. | R1, by trying it |
| U4 | Can the terminal's permission prompt be answered on a phone? | R1, on a phone |
| U5 | Do the terminal and the assistant work in setup mode, before any project exists? | A1 |

## 6. Slices

| Slice | Content | Done when |
|---|---|---|
| R1 | Remote access (section 4) | the dashboard and a terminal work from a second device over the tailnet; a foreign `Host` is still refused |
| A1 | Start, show and stop the assistant; folder grants; today's tools | it answers a question and edits a granted file after a prompt; a read outside the grants is refused |
| A2 | `Proposal` in the route table; task, run and design actions | each has a test that a model gets a card and the page's request performs it |
| A3 | Settings and project setup | on a new install it sets up a project, with cards only |
| A4 | Tracker and pull request tools, merge | a merge is refused if the head moved after the proposal |
| A5 | Remove the Ask box; an existing `[ask]` section is still accepted, ignored and warned about | its route, module and prompt are gone, and a config with `[ask]` still loads |

## 7. Decided by the owner, 2026-12-28

1. No shell (3.3).
2. The assistant may propose a merge and an approval, which the owner confirms (3.5, 3.6).
3. Tailscale for remote access (section 4).
4. The assistant replaces the Ask box (A5).
