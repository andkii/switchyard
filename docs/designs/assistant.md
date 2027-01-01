# The assistant, and using Switchyard from another device

Status: accepted by the owner, 2026-12-28 (SWYD-97). R1 is built (SWYD-106), not yet tried through Tailscale (U3, U4). A1a is built (SWYD-112): folder grants and what the session is started with. A1b is built (server SWYD-113, page SWYD-114): read-only assistants are opened, listed and stopped from the page; not yet tried with a real session (`../unverified.md`). A2 is built (SWYD-115): the route table holds the proposals, and a model may propose task, review, run and design actions. A3 is built (SWYD-116): a model reads the settings and proposes a settings change (a new project included) and a restart; setup mode stays closed to it (3.5). Of A4, the session key and `assistant_may` with `approve`, `runs` and `done` are built (SWYD-117), and the task tools with `tasks` (SWYD-118), and the tools that read a pull request (SWYD-119); `merge` is not. A5 is built (SWYD-120): the Ask box is removed. The rest is not built. **Changed by the owner, 2026-12-30** (section 8): the assistant manages work and edits no files, there is one per project and a general one, and it may act without a card where the owner permits it. Section 8 wins over sections 1 to 7 where they differ.

## 1. What the owner asked for

An interactive Claude session inside Switchyard that answers questions, sets up projects and drives the operations the owner drives. Its changes wait on the owner. It may read and write the folders the owner gives it. The dashboard and the assistant are usable from the owner's other devices, from anywhere.

## 2. What exists

- The Ask box: one headless `claude -p` whose only tools are Switchyard's (`agents/ask.py`, S§9.5). It cannot read a folder. (Removed by A5.)
- A terminal in the page that attaches to a background Claude session (`agents/term.py`, `workflow.md` 4).
- MCP action tools that only propose: `start_run`, `stop_run`, `answer_run`, `send_back_run`, `stop_session`, and the task, review, design, settings and restart actions (3.5). The owner confirms on the page (`runs/pending.py`, `web/routes/cards.py`).
- Routes marked `only=` refuse a model where they have no `Proposal` (3.5): the settings page's own read, setup, credentials, grants, assistants (`web/router.py`).

## 3. The assistant

### 3.1 A background session, in the page's terminal

Switchyard starts `claude --bg` and the page shows it in the existing terminal. The conversation persists and permission prompts are answered there.

It runs on the owner's subscription, so starting it is refused above the usage ceiling. A new `[assistant] model` setting names its model. It has no turn or time cap, like a session the owner starts by hand.

### 3.2 How it is started

Section 8 changes this: the tools are `Read,Glob,Grep`, `--model <[assistant] model>` is passed, the working directory and `--name` differ between assistants, the MCP config of a project's assistant is `assistant-mcp-<project>.json`, and there is no write deny rule. The command and the table below are of 2026-12-28.

```
claude --bg --restricted --permission-mode manual
       --tools "Read,Glob,Grep,Edit,Write"
       --strict-mcp-config --mcp-config <switchyard only>
       --allowedTools "mcp__switchyard__*"
       --add-dir <each granted folder> --settings <deny rules>
       --append-system-prompt <prompts/assistant.md> --name switchyard-assistant
```

Its working directory is an empty directory of its own, `<state_dir>/assistant`. `--restricted` lets it read that directory and the granted folders only. The MCP server is `python -m switchyard mcp --config <the server's config>` (the option after the subcommand: before it, the parser fails with "invalid choice"), which reads the URL and token from the endpoint file, so no token is on a command line. A1b checks that the MCP server finds the running serve.

The MCP config and the settings are files, `<state_dir>/assistant-mcp.json` and `assistant-settings-<digest>.json` (mode 0600), outside the working directory; `agents/assistant.py` `build` writes them and returns the argument list. The settings file is named by a digest of its content, so a later start with other grants does not change the rules an earlier argument list points at. There is one file for each distinct set of rules, and none is removed.

**Trust.** Claude Code must trust the working directory too: an untrusted empty `<state_dir>/assistant` is refused with "Workspace not trusted. Run `claude` in ... once". The page says so (A1b) and offers the prompt in a terminal (8.2); Switchyard never sets trust.

Probed on Claude Code 2.1.358 on 2026-12-28, in background sessions:

| Observation | Result |
|---|---|
| `--restricted`, read outside the working directory | refused |
| `--restricted` without `--permission-mode manual` | the session ran in `auto` mode and wrote a file without asking |
| `--restricted` without `--tools` | the session still had `Agent`, `WebSearch`, `SendMessage`, the artifact publishing tools and others |
| with `--permission-mode manual` and `--tools` | exactly the five file tools; a write waited on a permission prompt |
| `--add-dir` of a folder that Claude Code does not trust | the start is refused |
| Switchyard's MCP tools in the first turn | not yet connected, so not called |

Probed on Claude Code 2.1.358 on 2026-12-30:

| Observation | Result |
|---|---|
| start in an empty, untrusted `<state_dir>/assistant` | refused: "Workspace not trusted. Run `claude` in ... once" |
| Switchyard's MCP tools in later turns | connected (U1) |
| after `claude respawn` | the same five tools plus the MCP ones; the deny rule holds; a write still waits at a permission prompt (U2) |
| a `Read` deny rule of `--settings` | `Read` refused; `Grep` and `Glob` did not find the file |

So both `--permission-mode manual` and `--tools` are required, and a test reads the argument list for them.

**What a write prompt does not guarantee.** The prompt offers to allow edits for the rest of the session, and Switchyard cannot remove that choice from the terminal. If the owner takes it, later writes in the granted folders are not asked about. `claude --help` states that `--restricted` ignores user, project and local settings files, so an allow rule there does not apply; A1b checks it. The deny rules of `--settings` also cover writes to `.git/`, `.claude/`, `.githooks/` and `.github/workflows/` in every grant, at any depth, which hold whatever the mode; A1b checks that too. A `.git` file (a linked worktree or a submodule) takes no write either, and a granted `.github` directory keeps its `workflows/`. A grant that is itself inside one of these (a worktree under `.claude/worktrees/`) takes no write at all.

### 3.3 No shell, no web (section 7)

A session with a shell runs as the owner. It can read the page's token (`switchyard url`) and call the API as the page, so it could confirm its own proposals. Without `Bash` and web tools it can change things in two ways only: a file write the owner approves at the prompt, and a proposal the owner confirms on the page.

What this costs: it cannot run tests, `git` or `gh` itself. Code changes are tasks that the pipeline builds, and what the owner or the assistant needs from `gh` or the tracker is a tool (3.5).

### 3.4 Folders

Section 8 changes this: Switchyard's install and `sys.prefix` (`switchyard_install`) are no longer in `REFUSED_FOLDERS`, and there are no write deny rules. `switchyard_install` in the list and the block below is of 2026-12-28.

The owner grants folders on the page (page only): `GET` and `POST /api/grants` `{path, project?}`, `POST /api/grants/remove` `{path, project?}`. A grant may name a project of the config (another is refused), and the same folder may be granted to more than one; who reads it is in 8.2. Removing takes away the one grant with that path and project, also after the project has left the config. The grants are stored in `<state_dir>/grants.json` (mode 0600); a change to them, and the writing of the session's files, hold a file lock on `grants.json.lock`, so a second `serve` waits too. Symbolic links and `..` are resolved first. Switchyard refuses a path that is not an existing directory, the home directory itself, and a folder that is, contains, or lies inside one in `REFUSED_FOLDERS`; `config_dir` is both the directory of the config's path and that of the file a link there points to, and `switchyard_install` is the `switchyard/` package directory and the server's Python environment (`sys.prefix`). A `config_dir` that holds the home directory is left out, or nothing could be granted. The login folders that `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GH_CONFIG_DIR` and `XDG_CONFIG_HOME` move are refused too. It also refuses a folder with `*`, `?`, `[`, `]`, `\`, `(`, `)` or an unprintable character in its path (parentheses until it is shown how a rule with them is read): the path goes into the deny rules, which are gitignore patterns, and the permission documentation gives no way to escape these there. When the session is started each grant is checked again; one that is gone, or now leads elsewhere, is left out and reported. Claude Code must already trust the folder; if not, the page says to run `claude` there once. Switchyard never sets that trust. The deny rules of `--settings` keep `Read` from the files in `SECRET_FILES`, at any depth, as `Read(//<folder>/**/<name>)`. The documentation calls the effect of a `Read` rule on `Grep` and `Glob` best-effort (<https://code.claude.com/docs/en/permissions>); probed on 2.1.358 (3.2), neither found a denied file, so both stay. A secret kept in a file with another name is readable: grant folders with that in mind.

```python
@dataclass(frozen=True)
class Grant:
    path: str              # resolved, absolute
    granted_at: float
    project: str | None = None    # None: the general assistant's only

REFUSED_FOLDERS = (state_dir, config_dir, "~/.claude", "~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.codex", switchyard_install)
SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "*credentials*.json")     # Read deny rules in every grant
```

### 3.5 Tools, as data

The actions a model may propose are entries of `ROUTES` (`web/router.py`, A2). `dispatch` refuses a model on every `only=` route, and every POST is one, but lets it through to a `Proposal`: the request then makes a card and reaches no handler (`web/routes/cards.py`). Confirm hands the card's body and pin to the route's handler, so it is checked and performed as the page's own request. Worktree removal, a run's follow-up proposals and Try now have no `Proposal`.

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

A card names the task's key and title; an approval's also shows the whole text. Pinned: an approval the digest of the task's text (compared again where the approval is recorded), a design approval the pull request's head commit, a retry of a design the workflow's state, and sending back or dismissing design changes the changes shown (compared again where the action runs, under `rework_lock`, which a child run's end takes to add one). A task the tracker does not give (closed, or the tracker is down) is named as its newest run was given it, a design's piece without a run by its entry in the approved plan, and one with neither by its ref.

A verb or route with no `Proposal` stays closed to a model. No setup step is proposable (see **Setup mode** below).

**Tasks** (SWYD-118, `runs/taskwrites.py`). Three tools:

| Tool | Request | Tracker op |
|---|---|---|
| `create_task` | `POST /api/tasks/{project}` `{title, brief, criteria?, kind?}` | `create` |
| `update_task` | `POST /api/tasks/{project}/{ref}/update` `{title?, brief?, criteria?}`, open tasks only | `update` |
| `comment_task` | `POST /api/tasks/{project}/{ref}/comment` `{text}` | `comment` |

`create` and `update` are new ops of the tracker protocol (S§6.3): `create_child` needs a parent and `update_child` only changes an item Switchyard made. `update` leaves what it is not given, and a marker, as they are. The brief and criteria are one text in Plane and GitHub Issues, so an edit of either writes the description anew, and what the old one held beyond them (formatting, images, hidden comments) is lost; the card says so. A created task has no parent, is not marked ready and carries the marker `switchyard-assistant <32 hex>`. A title is at most 250 characters, a brief with its criteria and a comment at most 20,000. Lines shaped like a marker are removed, and titles and criteria are put on one line, before the card shows them.

A card shows the whole text written; an edit's shows the old and the new, pins the digest of the old (compared again under the lock an approval of that task is recorded under) and is refused when it changed. A comment begins `Switchyard, from the assistant (a model):`, and no closing keyword in it closes an issue (`githost.not_closing`). The GitHub adapter guards its mentions, and on a repository that is not private a project with `public_comments = "limited"` posts only `Switchyard: the assistant commented on this task.` (`github-tracker.md` section 6).

**Settings and restart** (A3). Three tools:

| Tool | Request | What it does |
|---|---|---|
| `get_settings` | `GET /api/settings/read` | the settings in effect, the overlay, the paths the overlay sets, whether a restart is pending or blocked, and with `schema` the JSON Schema of the config |
| `change_settings` | `POST /api/settings` `{changes}` | a card; adding a project is a change that adds an element to `projects` |
| `restart_server` | `POST /api/restart` | a card |

`GET /api/settings` stays page only. The model's read holds no secret value: the server token, the stored values of every name that is not declared as non-secret, the environment values of the declared secrets and a login in a URL are replaced by `***` in every string and key. A secret shorter than a stored one may be (8 characters) is not recognised, and one written into the config under no declared name cannot be.

`changes` has the shape of the overlay and names only what changes; the server lays it over the overlay as it is on disk, so a model cannot drop another setting by leaving it out:

```python
settings.compose(overlay, changes)     # tables key by key; `projects` and a pipeline's `stages` element by element, by their key
                                       # a null is kept in the overlay (the key is then not set), {"<key>": ..., "_remove": true} removes an element
```

What alters nothing in the settings in effect is left out before composing (`settings.needed`), so the overlay gains nothing the card does not show: a requested value the file already sets would otherwise mask a later edit of the file.

The card's pin is `{"base": <digest of the file and the overlay>, "overlay": <the composed overlay>, "confirm": <the digest of its guarded changes>}`. Confirm sends `{overlay, confirm, base}` to the page's own handler, which refuses a `base` that is not the file and overlay of now, under the settings lock. The page's own save sends the `base` it loaded too (`workflow.md` 5C.2). The card lists every changed value with its old and new value, `[guarded]` before the guarded ones. Refused at once, with no card: a result that is not a valid config (all its problems), changes that change nothing, and a change to a value that holds a secret (the card could not show it in full).

A restart card is refused at once for what the restart would be refused for, and confirming it checks again. It pins `{"base": <digest of the file and the overlay>}`, since it says whether saved settings wait for the restart: when either changes, Confirm is refused. The server shuts down after the Confirm is answered.

**Setup mode** (A3): no setup step is proposable, and in setup mode `change_settings` and `restart_server` are refused, so that a saved overlay is no way around that. A first project is set up by hand on the page. The assistant cannot do it: on a new install a start is refused (the config has no `claude` agent), and once the setup's agent step has added one, the session's MCP server still answers "not set up yet", because `switchyard mcp` loads the whole config to find the server (`agents/mcp.py` `locate`). Opening setup steps to a model needs both changed first.

| Proposable | Never proposable |
|---|---|
| approve and withdraw a task, mark done, mark a run reviewed | credentials |
| start, stop, answer, send back a run; design actions | confirming or cancelling a proposal |
| change a setting, add a project (not in setup mode), restart | granting a folder |
| create, update and comment on a task | |
| merge a pull request (pinned to its head sha, shown with its checks) | |

New read tools: a pull request's diff, checks and review text; settings; the event log. A card shows the whole change: old and new for a setting, the full text of a task or a comment.

**Pull requests** (SWYD-119, `web/routes/prs.py`). Three reads, for any MCP client, of any pull request (open or not) of a configured project's repository:

| Tool | Request | Read with | Bound |
|---|---|---|---|
| `get_pr_diff` | `GET /api/prs/{project}/{number}/diff` | `gh pr diff` | the first 40,000 characters |
| `get_pr_checks` | `GET /api/prs/{project}/{number}/checks` | `gh pr view` (`statusCheckRollup`) | 100 checks, failing first, then pending; a name 200 and a url 500 characters; a re-run job replaces its old attempt |
| `get_pr_reviews` | `GET /api/prs/{project}/{number}/reviews` | `gh pr view` (`reviews`, `comments`) and `gh api` (the comments on lines) | of each of the three lists the newest that fit in 15,000 characters, a body 8,000 and a path 500; a comment or review hidden on GitHub is left out (not a comment on a line: the REST list does not say), and a comment on a line of an earlier diff is marked `outdated` |

The caller names a project of the config and a number, nothing else: the repository is that project's checkout, and only a positive number reaches `gh`, which would also take a branch or the URL of any repository. A number that is no pull request there is refused by GitHub. Each answer has `cut`, true when anything was left out. The `gh` calls of one answer have 50 s together, less than the 60 s the MCP client waits, so a slow host is answered with what went wrong. Nothing is written to the host.

### 3.6 What this changes in the rules

The rule that no agent has a path to push, merge or reach the tracker (`CLAUDE.md`, `workflow.md`) stays for stage agents. For the assistant it becomes: it proposes, and the owner's click on the page, or a permission the owner gave (8.3), performs. The same holds for approval (`workflow.md` 5F.1). `CLAUDE.md`, `workflow.md` and `switchyard.md` (sections 1 and 9) change in the slice that adds the tool.

### 3.7 Untrusted text

Tickets, pull requests and logs are written by others. The assistant reads them and the granted folders, has no network of its own, and everything it sends outward is a card the owner reads first, or an action the owner permitted (8.3, with the risk that names).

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
| U1 | Do the MCP tools connect for later turns of a background session? | settled 2026-12-30: yes (3.2) |
| U2 | Do `--restricted`, `--tools` and `--append-system-prompt` survive `claude respawn` and a supervisor restart? The documentation does not say. | respawn settled 2026-12-30: the tools, the deny rule and the permission prompt hold (3.2). `--append-system-prompt` and a supervisor restart were not probed: A1b; if they do not survive, Switchyard starts a new one |
| U3 | What `Host` and `Origin` does Tailscale Serve send, and does it pass WebSockets? The documentation does not say. | R1, by trying it |
| U4 | Can the terminal's permission prompt be answered on a phone? | R1, on a phone |
| U5 | Do the terminal and the assistant work in setup mode, before any project exists? | answered for the assistant's tools by the code, 2026-12-31: no (3.5). Whether a session starts there was not tried |

## 6. Slices

| Slice | Content | Done when |
|---|---|---|
| R1 | Remote access (section 4) | the dashboard and a terminal work from a second device over the tailnet; a foreign `Host` is still refused |
| A1a | Folder grants; the argument list, MCP config and deny rules; `prompts/assistant.md` (built, SWYD-112) | tests read the argument list and the rules; a model is refused the grant routes |
| A1b | Start, show and stop the assistant; today's tools | it answers a question and edits a granted file after a prompt; a read outside the grants is refused |
| A2 | `Proposal` in the route table; task, run and design actions | each has a test that a model gets a card and the page's request performs it |
| A3 | Settings, a new project and a restart | once the server is set up, it changes a setting, adds a project and restarts, with cards only (a first project is set up by hand, 3.5) |
| A4 | Tracker and pull request tools, merge | a merge is refused if the head moved after the proposal |
| A5 | Remove the Ask box; an existing `[ask]` section is still accepted, ignored and warned about | its route, module and prompt are gone, and a config with `[ask]` still loads |

## 7. Decided by the owner, 2026-12-28

1. No shell (3.3).
2. The assistant may propose a merge and an approval, which the owner confirms (3.5, 3.6).
3. Tailscale for remote access (section 4).
4. The assistant replaces the Ask box (A5).

## 8. Changed by the owner, 2026-12-30

### 8.1 It manages the work; it does not do it

The assistant creates, orchestrates and follows work through Switchyard. It edits no file: `--tools "Read,Glob,Grep"`, so sections 1, 3.3 and 7 no longer give it writes. Code is changed by runs, in their own worktrees. A settings change is a proposal (3.5): Switchyard writes it to `state_dir/settings.json` after Confirm, as for the settings page; `switchyard.toml` is never written.

Restricted mode does not load the project's `CLAUDE.md` (tested 2026-12-31, Claude Code 2.1.358, with `-p`). The role prompt, one file for every assistant, says to read it before writing or judging a task, as the rules of the working agents and not the assistant's own.

### 8.2 One per project, and a general one

| Assistant | Working directory | Reads | For |
|---|---|---|---|
| a project's | the project's repository | that repository and the folders granted to it | managing that project |
| general | `<state_dir>/assistant` | every granted folder | setup and questions across projects |

Each is started when the owner opens it, not before. Claude Code must trust the working directory; Switchyard never sets trust. The deny rules that keep `Read` from `SECRET_FILES` hold in the repository too. Since nothing is written, `REFUSED_FOLDERS` keeps the folders that hold logins and tokens (the state and config directories and the home folders of 3.4); Switchyard's install and `sys.prefix` leave the list, so Switchyard's own repository can have an assistant. The same rule holds for the working directory: a project whose repository is, contains, or lies inside a refused folder gets no assistant, and the page says why. The write deny rules of A1a go.

**Starting, listing, stopping** (A1b). `GET /api/assistants`, `POST /api/assistants` `{project}` (a project's id, or `null` for the general one) and `POST /api/assistants/<id>/stop`, all page only. A project's assistant gets the grants that name its project (3.4); the general one gets every grant, and a grant that names no project is its only. Sessions are started as `switchyard-assistant` (general) or `switchyard-assistant-<project>`, with the environment allow-list of `switchyard.md` section 7.2 and no first prompt. Switchyard finds the new session in `claude agents --json --all` (a background session not listed before, with that name and directory) and records it in `<state_dir>/assistants.json` (mode 0600; `assistants.json.lock` held for a start or stop):

```python
@dataclass(frozen=True)
class Assistant:
    project: str | None    # None: the general one
    id: str                # for `claude attach` and `claude stop`
    session_id: str
    name: str
    cwd: str               # resolved
    started_at: float
```

A start that fails leaves no session running where Switchyard can tell which one it made: a listing that fails is tried again; a session that cannot be recorded, or was made by a `claude` that did not answer, is stopped. Where it cannot be found or stopped the answer says to stop it by hand, and while a running session with that name and directory is in no record no other is started.

A recorded session is **running** while the listing gives it a `status` (its process lives). A second start returns a running one, also above the usage ceiling; one that is not running is replaced by a new session, and if it is still listed it is stopped first, so that none is left unrecorded (a stop that fails then is only logged, and the start goes on). A running one whose project now has another repository is stopped and a new one started. Stop takes only a recorded id; a session no longer listed is only forgotten. A refusal for trust names the folders that Claude Code's message names, or all folders of the start when it names none of them.

**The trust prompt, from the page** (SWYD-127). `claude --bg` refuses an untrusted folder; a plain interactive `claude` there shows Claude Code's trust prompt (seen 2026-12-31 in a new folder). So the answer to a start refused for trust also holds `trust: {id, folder}`, and the page offers to open a terminal running plain `claude` in that folder, where the owner answers the prompt (`workflow.md` 4.2). Switchyard never sets trust, never types into that terminal and never answers the prompt. The server keeps the offer in memory, one for each assistant, until that assistant's next start; a start ends and makes offers under its lock, so a refused one cannot offer after a later one that worked:

```python
@dataclass(frozen=True)
class TrustOffer:
    id: str                # "trust-<random>": what the page opens the terminal by, new with every refused start
    project: str | None    # None: the general one
    folder: str            # the working directory or a granted folder of the refused start, never one from a request
```

`folder` is, of the folders the refusal may mean (those it names, else all of the start), the one after the folder the last terminal was opened in, round and round, else the first. So a refusal that names none goes on to the next folder after the next start, and, since Switchyard does not know whether a prompt was answered, every folder comes round again; a start that works forgets this. The terminal is for the page only: an assistant's key and a request from `switchyard mcp` are refused. A folder that is gone or now leads elsewhere gets none. Opening it is recorded as `owner_action {action: "open trust terminal", project, folder}` (where there is a store) and in the log. It is a full `claude` in that folder, not a restricted session: what the owner types there after the prompt, it does. After its window closed, or `claude` in it exited, the page offers to start the assistant again; opening the terminal again withdraws that offer until this one closes too, and replaces a window whose terminal is over with a new one. A browser's WebSocket cannot read why an upgrade was refused, so before a new terminal the page asks `GET /api/assistants/trust/<id>` (page only). A 404 says why (another start or a server restart ended the offer, or the folder is gone or leads elsewhere): the page shows it, opens no window, and offers the start again in place of the terminal. A window whose terminal another one took over (4409) offers no new start, as `claude` goes on there; opening it again takes the terminal back with a new `claude`.

**On the page** (SWYD-114). Under Work, **Assistants** has a button for the general one and one for each project; it posts the start and opens the session's terminal window (`workflow.md` 4). The server's refusal is shown in its words, one for each assistant until its next start or stop (a refusal that offers a trust terminal stays through a stop, which ends no offer), and `left_out` under that assistant's row until the page is reloaded. Each recorded assistant has a row with its state and Stop, and Open while it is running (one with no process is started again with its button above, which checks usage, repository and grants); a button whose start or stop is out sends nothing more, and a failed stop reads the list again. An assistant's window, however it was opened, stops it as its row does, and its terminal takes the place of a transcript window of the same session. The list is read when the page loads and when the state's sessions named `switchyard-assistant…` change. So that the first prompt can be typed, the terminal also attaches to a session that is recorded here and listed by `claude agents` now, whether or not the dashboard's last reading shows it with a `status`; every other session keeps the rule of `workflow.md` 4.2.

### 8.3 What it may do without a card

```python
AssistantAction = Literal["tasks", "approve", "runs", "merge", "done"]

Project.assistant_may: list[AssistantAction] = []     # guarded
```

| Action | Covers | Checks that still hold |
|---|---|---|
| `tasks` | create, update, comment on a task | the tracker adapter's; see **Its own tasks** |
| `approve` | approve, withdraw | those of the page's button, and for an approve also those of `auto_approve`: the task is trusted and has acceptance criteria and Switchyard did not create it (from a proposal or a design), else a card; an approval the owner withdrew, or one of theirs that lapsed, is a card |
| `runs` | start, stop, answer, send back | the run gates and usage ceiling; a start or send back counts as automatic: `max_auto_runs_per_day`, `max_unreviewed` and the scheduler's pause hold it; a send back also needs the task open and approved as it reads now, else a card |
| `merge` | merge a pull request | every condition of `automation.md` section 4 |
| `done` | mark done | those of Mark done |

Without the permission the same tool makes a card. An action goes without a card only when its target (task, run or pull request) belongs to the assistant's own project, which the server resolves from the target itself; any other target gets a card. `merge` is offered only once `auto_merge`'s checks are built. Never without a card: settings (so it cannot widen its own permission), setup, restart, design actions, marking a run reviewed (it releases the `max_unreviewed` hold, and only a person has reviewed). Never at all: credentials, folder grants, confirming or cancelling a proposal. The automation settings of `automation.md` are separate: they are what Switchyard does with no one asking.

**As built** (SWYD-117, `tasks` SWYD-118). The setting accepts `tasks`, `approve`, `runs` and `done`; it applies at the save, taking it away too (S§6.1). A proposal (3.5) names what covers it, so an action no `may` covers is always a card (`stop_session` is one: it is no run):

```python
Proposal.may: str | None          # the `assistant_may` entry
Proposal.target: str | None       # Handler method: (project, task ref, run id or None) of what is acted on
Proposal.unless: str | None       # Handler method: why it is a card all the same (approve only)
Proposal.automatic: bool          # start_run, send_back_run: the pause, `max_unreviewed` and `max_auto_runs_per_day` hold it
```

A permitted action runs the proposal's pin and check and then the route's handler, as a card confirmed at once would. A run belongs to the project its row names. A task belongs to the project whose tracker it is read from, and to no one project, so it gets a card, where another project has the same tracker command with the same `tracker_project`, or shares the local tracker's file. An assistant's approval changes nothing where the task's approval already stands, so the owner's stays the owner's: the answer then has `unchanged` and no act is recorded. It can approve a task whose approval the owner withdrew, as the page's button can. A send back's `policy_action` is the event that carries its findings, and the run it makes says they are the assistant's, not the owner's: in the prompt of `findings_fix`, the added criterion and the pull request comment.

Before a start or send back without a card the server looks for gate crossings as a tick does before it dispatches; a check that fails holds the start (gate `crossings`). Each act's `policy_action` is written where the owner's click writes `owner_action`: an approval, withdrawal, start, send back and answer in the transaction of what they change, a stop before the stop is made, so that a record that cannot be written stops the act. Mark done's move is the tracker's, which no transaction holds: its record is written right after the tracker took it, and one that cannot be written is a `background_error`, with the ticket comment still saying who marked it.

**Its own tasks.** A task the assistant creates or edits is never approved by `auto_approve`, and an edit of an approved task lapses the approval without recording it again: the store keeps the refs the assistant wrote, as it does for proposals. So `tasks` alone starts nothing.

As built (SWYD-118), this holds for every task a model wrote, a confirmed card's included, and the assistant's own approve of one is a card too. The refs are the table `assistant_tasks (project, task_ref, at)`; a ref stored for one project counts for every project that reads the same tasks, and a new task's marker covers the moment before its ref is stored. Before the tracker is asked for an edit, the ref is stored and the approval's digest is set to `lapsed`, which no text has, so undoing the edit does not bring the approval back, and an edit the tracker then refuses has lapsed it all the same. Where the tracker's ready mark alone approved the task, a lapsed record of the owner's is written over it. Only the owner's Approve makes a new approval. A design's piece still runs from the design page on the owner's click, whoever edited its text.

`create task`, `update task` and `comment task` without a card write their `policy_action` after the tracker took them, as Mark done does; with a card they write `owner_action`.

**Record.** An approval made without a card has `approvals.by = "assistant"`: it lapses like the owner's and is never recorded again by a setting. Every act without a card writes `policy_action {action, project, ref, run_id, by: "assistant", reason}`, where `ref` is the task the target belongs to and `run_id` is null when there is no run; it shows on the page. The other sources of `policy_action` leave `by` out.

**Rules that change in A4.** `workflow.md` 5F.1 (only the page approves; `by` gains `assistant`), 5B.3 and 5D.7, `switchyard.md` sections 1 and 9, `CLAUDE.md`, and sections 3.6 and 3.7 above: "only the owner's click performs" becomes "the owner's click, or a permission the owner gave".

**Who is asking.** The owner's own Claude Code uses the same MCP server and gets no such permission. When Switchyard starts an assistant it puts a key of that session, not the page's token, in an MCP config file of its own (`<state_dir>/assistant-mcp-<project>.json`, mode 0600, in the state directory, which the assistant cannot read); each assistant also has its own session name. The server, never the model, decides from the key which project's permissions apply; the general assistant has none. The server stores the key's hash with the session id, so a `claude respawn` or a restart of `serve` keeps it; stopping the session, or starting that project's assistant again, ends it.

**The risk.** Tickets, pull requests and logs are written by others (3.7). With `approve` and `runs`, planted text could start work nobody looked at, and with `merge` land it. The permissions are off by default, and the checks above are what remains.

### 8.4 Slices

| Slice | Content | Done when |
|---|---|---|
| A1b | read-only argument list, per project and general; start, show, stop; today's tools | it answers a question about the project's code; it has no write tool |
| A2 | `Proposal` in the route table; task, run and design actions | as in section 6 |
| A3 | settings, a new project and a restart | as in section 6 |
| A4 | `assistant_may` and the session key; task and pull request tools | with the permission an action happens without a card, without it a card; another MCP client always gets a card |
| A5 | remove the Ask box | as in section 6 |
| with `auto_merge` | the `merge` permission | a merge is refused when a condition of `automation.md` section 4 fails |

### 8.5 Not known yet

| | Question | Settled by |
|---|---|---|
| U6 | Does a `--restricted` session load the repository's `CLAUDE.md`? | settled 2026-12-31: no (8.1) |

Removing a grant stops the assistants that read it (that project's and the general one), since a running session keeps the folders it started with; a new grant is read from the next start.
