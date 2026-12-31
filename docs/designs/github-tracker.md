# GitHub Issues as a tracker

Status: accepted; slices H1 to H4 (section 9) are done, H3 with its browser check and H4 as the trial section 10 records. Tracked as SWYD-96.

## 1. Problem and scope

A project needs a tracker apart from its repository (Plane today). A user with only a GitHub repository should be able to use Switchyard fully.

A new adapter, `switchyard/adapters/github.py`, speaks the tracker command protocol (`switchyard.md` S§6.3, `workflow.md` 5A.3, 5B.2, 5F.1, 6.5) that `plane.py` speaks. Nothing outside `adapters/` learns that the tracker is GitHub.

Not in scope: GitHub Projects (section 8), GitHub Enterprise hosts, issue dependencies, issue types, webhooks. `switchyard init` still writes Plane; the setup page is the main path (S§9.6).

## 2. Decisions

| | Decision | Why |
|---|---|---|
| G1 | The adapter calls `gh api`. It declares no environment variables and no secrets. | `gh` is already the git host client (S D8) and holds the login. No new dependency, no new credential. |
| G2 | Workflow state is carried by the issue's open or closed state and at most one `status:` label. | Owner decision, 2026-12-28. |
| G3 | `ref` is the issue number, `project` is `owner/name`, `key` is `GH-<number>`. | A key goes into branch names (`agent/{key}-{run8}`) and is matched as a word (`workflow.md` 5A.1), so it has no `#`. Matching is per project, so two repositories may both have `GH-1`. |
| G4 | Criteria are read from the body, under a heading that starts with "Acceptance criteria". | The same rule as Plane, in Markdown. |
| G5 | On a public repository the `agent-ready` label does not by itself make a task ready: `plan_approved` is false, and approval is given on the page. On a private repository the label counts, as in Plane. The page still copies an approval to the label on both. Owner decision, 2026-12-28. | An issue template can label a stranger's issue (section 6). |

## 3. States

| State name | Category | On the issue |
|---|---|---|
| Backlog | backlog | open, label `status:backlog` |
| Todo | unstarted | open, no `status:` label |
| In Progress | started | open, label `status:in-progress` |
| In Review | started | open, label `status:in-review` |
| Done | completed | closed, `state_reason` `completed` or none |
| Cancelled | cancelled | closed, `state_reason` `not_planned` or `duplicate` |

```python
@dataclass(frozen=True)
class State:
    name: str
    category: str               # one of the five
    closed_as: str | None       # None: an open state
    label: str | None           # the status label; None for Todo and the closed states

STATES: tuple[State, ...]       # the table above, in board order
```

- The `status:`, ready and kind labels are matched casefolded. The name after the kind prefix is kept as written, and a pipeline's name is exact. So `create_child` refuses a kind label whose name after the prefix differs from the kind in case only, as it refuses a missing one: the adapter does not know the configured pipelines when it reads a task, so it cannot give one their casing. A second Approve of a follow-up compares the kind exactly too.
- An open issue with two or more `status:` labels of the table reads as the one latest in the table, and the adapter writes a line naming the issue to stderr. A `status:` label that is not in the table is ignored.
- `set_state` to an open state adds the new label and then removes the other `status:` labels of the table, one call each. It never sends the whole label list, so a label added by someone else in between is kept. A crash between the calls leaves two labels, which reads as above.
- `set_state` to an open state on a closed issue is refused: it would reopen it.
- `set_state` to a closed state needs `allow_closed` (S§1); it closes the issue with the state's `state_reason` and removes the `status:` labels. An issue that is closed already is refused. The close comes first: a label that then cannot be removed is reported on stderr and the call succeeds, since the issue is in the state asked for and the labels of a closed issue are not read.
- A project sets `state_in_progress = "In Progress"` and `state_in_review = "In Review"` as it does for Plane.

A merge closes an issue when the pull request body or a commit message has a closing keyword before its number. The pull request body carries model text, and its title, which can become the squash commit's subject, does too, so in both `githost` puts a zero-width space between such a keyword and the reference (`#12`, `GH-12`, `owner/name#12` or the issue's URL, with a colon, Markdown punctuation, HTML tags, HTML comments or character references allowed between, and the `#` itself written as one). Where a link follows the keyword (inline, by reference, or `<a href>`) and leads to an issue or pull request, the space goes into its destination, which breaks the link. A link's text holds brackets to any depth; they are paired both with and without the ones in code spans, HTML tags and autolinks, and a destination either pairing finds is guarded. A reference's definition counts also in a quote or a list item, ordered or not. Commit messages are not rewritten: a commit that says "fixes #12" closes the issue when it is merged, and Mark done then reports that it is already closed.

## 4. Operations

`{r}` is `repos/<owner>/<name>`. The repository's issue list also returns pull requests; an entry with a `pull_request` key is dropped everywhere, and a `ref` that names one is refused. Every op that names a project first does `GET {r}`, and refuses a repository whose `full_name` is no longer the project (renamed or moved). A repository counts as private only when `private` is true and `visibility`, when present, is `private` (G5). Every call is `gh api -i --hostname github.com`. An op that names an issue gets it first, so that a pull request and a moved issue are refused before a write.

| `op` | GitHub calls |
|---|---|
| `states` | `GET {r}`, so that a missing login or a wrong repository fails; answers `STATES` |
| `list` | `GET {r}` and `GET {r}/issues?per_page=100&state=open` for open categories, `state=closed&sort=updated&direction=desc` for closed ones; with `limit`, open ones are sorted the same way, each list stops at the page that reaches it, and the newest of both are kept; an issue that both give (closed between the two) is taken from the closed list. Answers `states` with the tasks (5B.2) |
| `fetch` | `GET {r}` and `GET {r}/issues/{n}` |
| `list_children` | `GET {r}`, `GET {r}/issues/{n}` (a pull request is refused), then `GET {r}/issues/{n}/sub_issues?per_page=100` |
| `comment` | `GET` the issue, then `POST {r}/issues/{n}/comments` |
| `set_state` | `GET` the issue, then the label calls or `PATCH` of section 3 |
| `mark_ready` | `GET` the issue, then `POST {r}/issues/{n}/labels` or `DELETE {r}/issues/{n}/labels/agent-ready`, or nothing when the issue is as asked |
| `create_child` | `GET` the parent for its database `id`, `GET {r}/labels/{kind label}`, then `POST {r}/issues` with `parent_issue_id` |
| `update_child` | `GET` the issue, check its marker, `PATCH` title and body |
| `create` | as `create_child` without the parent: `GET {r}/labels/{kind label}`, then `POST {r}/issues` |
| `update` | `GET` the issue, `PATCH` the title, the body, or both; a new body is written as a child's is, with the issue's marker when it has one |
| `projects` | `GET user/repos`; entries with `has_issues`; `id` and `name` are `full_name` |

- **Children are created in one call**, with the parent in the create request, so a crash leaves no orphan that a retry would not find. The field is the parent's database `id`, not its number [U1]. GitHub documents at most 100 sub-issues per parent and eight levels; follow-up proposals collect under one parent, and GitHub's refusal is reported as it is. GitHub drops `labels` without an error for a caller without push access, so the adapter checks the labels of the answer and fails when the `kind:` label was lost. That issue exists and carries its marker, so a second Approve of a follow-up proposal finds it; Switchyard refuses it until it has the proposal's kind, which the owner sets with the label on GitHub.
- **Comments and written text.** Comment text is partly model text, and GitHub notifies every `@name` in it. Outside code spans and fences, the adapter puts a zero-width space after each `@` in what it writes, and removes it from what it reads. A span may run over lines, so in a paragraph with a backtick that has no partner on its own line, or with an escaped backtick, every `@` outside an address gets the space. GitHub splits a table's row on `|` before it reads code spans, so on a line that holds a `|` every `@` gets the space, one in a link too, which then breaks. Elsewhere an `@` stays as it is in an address GitHub links by itself (`http://`, `https://`, `www.`, `mailto:`) and in the destination of an inline link or of a link reference definition; a destination is not looked for in a paragraph whose backticks are not decided. An address ends at a `)`, `]` or `>` it did not open. A link's text may hold images and brackets two deep, but no link, nor brackets that a definition names. A definition has a label that is not blank, and opens a paragraph or follows a definition or a heading. From a line that may open an HTML block, also behind quote and list marks, to where such a block ends, no code and no link is read; a fence line is left as code only when it is code with and without those blocks. A title gets the space after every `@`. Where it is not sure what is code, the `@` gets the space: an ordered list mark other than 1 under a line that is not blank may open no fence, and a backtick that may stand in an HTML tag, an autolink or a link's destination or title leaves its paragraph undecided.
- **Length.** GitHub refuses an issue or comment body over 65,536 characters, so the adapter shortens one and says so in it. A comment has its middle cut out, before the `@` guard, so that its end, with the errors and warnings, stays; the note comes first, and a code fence or HTML comment the first part leaves open does not take in the end. A child's body loses the end of its brief, then the end of its criteria; the note follows the brief and the marker stays last.
- **A child's body** is the brief, the criteria as a numbered list under `## Acceptance criteria`, and the marker comment. It must read back as given (section 4.1): a criterion that begins like a task-list box gets a zero-width space before it, which is removed again; a criteria heading in the brief is escaped with `\`, a code fence the brief leaves open is closed, and `<!--` is written with a zero-width space after `<`, which is removed again after comments are taken off on reading. A link reference definition to `#` gets one between its `]` and `:` in the same way, so it is shown and not removed.
- **Request bodies** are JSON on `gh api --input -`. Never `-F`, which reads a file for a value that starts with `@`.
- **Labels.** `agent-ready`, `status:*` and `kind:*` are labels of the repository. `SWYD_GITHUB_READY_LABEL` and `SWYD_GITHUB_KIND_PREFIX` rename the first and third, as Plane's variables do. The adapter creates the ready label and a `status:` label when it first needs it (`GET {r}/labels/{name}`, and on a 404 `POST {r}/labels`), since a new repository has neither and the setup page has no step for it. When the `POST` fails, the label is looked for again, and one that another process made in between is used. A missing `kind:` label refuses `create_child`, as the Plane adapter does.
- **Removing a label** is done only for a label the issue has, and a 404 on the removal is success.
- **Paging.** `gh api -i`, one page a call, following the `Link` header's `rel="next"`. `--paginate` cannot stop early, and `gh` 2.45.0 has no `--slurp`.
- **Arguments.** `project` must match `owner/name` of GitHub's characters and `ref` must be digits, checked before either reaches a URL path.
- **Moved issues.** An answer whose `repository_url` is not the project's repository is refused, for reads and writes [U6]. One sub-issue in another repository refuses the whole `list_children` call.
- **Errors.** Exit 1 on failure with the end of `gh`'s stderr, 2 on a refused request, as S§6.3. Writes are at least one second apart within one adapter call. A 403 or 429 is reported with its `retry-after`; nothing retries inside the adapter.

### 4.1 From issue to task

| Task field | From the issue |
|---|---|
| `ref` | `number`, as text |
| `key` | `GH-<number>` |
| `title`, `url` | `title`, `html_url` |
| `state`, `category` | section 3 |
| `parent_ref` | the last segment of `parent_issue_url` when the parent is in the same repository, else null [U2] |
| `kind` | the name after the kind prefix; several are joined with `,`, which no pipeline is named |
| `brief`, `criteria` | the body, after the marker is taken off and every other HTML comment is replaced by `[comment removed]`, since a reader of the rendered issue does not see it |
| `plan_approved` | the ready label, subject to G5 |
| `marker` | the last line of the body, `<!-- switchyard-child <workflow>/<entry> -->` or the `switchyard-proposal` form |

A criteria heading is an ATX heading (`#` to `######`) whose text starts with "Acceptance criteria", outside a code fence. Every block after it, up to the next heading of the same or a higher level, is criteria: a list item is one criterion with its nested items and continuation lines appended, a task-list box (`[ ]`, `[x]`) is removed, and any other paragraph is one criterion. The rest is the brief. A line shaped like a marker is removed from a brief before the adapter appends its own.

After the marker is taken off, and before the body is split into brief and criteria, every `<!--` up to the next `-->` is replaced by the visible text `[comment removed]`, anywhere in the body, code spans and fences included. A `<!--` with no `-->` removes the rest of the body the same way. No parsing of code, links or paragraphs decides it. This loses a comment someone wrote inside code on purpose; the placeholder makes the loss visible.

A link reference definition whose destination is `#` or `<#>` (the `[//]: # (text)` comment idiom) is not rendered either. It is replaced by `[comment removed]` in the same way, with its title; quote and list marks before it stay. Its label and title may run over lines, but not into a line that ends the paragraph: a blank line, a heading or its underline, a list item, a code fence or a rule. A line with other text after the destination or the title, an unclosed title included, is no definition: GitHub shows it, so it stays. Here too no other parsing decides, so such a line inside code or a paragraph is also removed.

A block under the criteria heading that holds only placeholders, such as an issue template's hint, is no criterion: its text goes to the brief, so nobody is asked to judge it and the loss stays visible. A removed span can also take the line that opens a code fence with it (`<!--` in the text above the fence, `-->` inside it). The line that closed that fence then opens one, so a criteria heading after it is read as code: the task has no criteria and the heading and its text stay in the brief. This follows from the rule above and is accepted here rather than parsed around.

A deeper heading inside the criteria is one criterion. A closed issue with a `state_reason` outside section 3 fails the call.

## 5. Shared code

The marker pattern is in `plane.py` and `local.py`; a third copy is due. `MARKER`, the criteria-heading test and the marker scrub move to `switchyard/adapters/common.py`, and with H2 the check of a `create_child` or `update_child` request's fields.

`DESCRIPTION = {"name": "github", "env": [], "secrets": []}`, so the setup page offers the adapter and asks for no key; its adapter list, project list and state list work as they are. A missing or signed-out `gh` is reported by `doctor`'s `gh`, `gh auth` and `tracker` checks. `doctor`'s tracker hint, the service file's comment and the message of `service install` say that GitHub Issues needs no key, only `gh auth login`.

## 6. Who can do what, on a public repository

- Anyone may open an issue, and its title and body are then text from a stranger. Labels sent by a caller without push access are dropped by GitHub, but an issue template may add labels to whatever anyone opens [U7]. Hence G5.
- Applying a label needs the Triage role or higher (GitHub's organization role table); for a personal repository this is [U3]. On a private repository anyone with that role can therefore approve a task by label.
- The author of an issue can edit its text after it is approved [U4]. SWYD-98 makes an approval lapse when the text changes. It is built, so the adapter reads and writes a public repository.
- **Anyone can read the comments.** Owner decision, 2026-12-28: a project's `public_comments` is `limited` (default) or `full`; changing it is a guarded change on the settings page. With `limited`, a ticket comment that holds more than fixed text is sent with a `public_body` (S§6.3), which the adapter posts instead of `body` unless the repository is known to be private:

  | Comment | `public_body` |
  |---|---|
  | a run that ended | the run, its outcome, the pull request's link, and the warning that the diff touches the hooks directory or `.claude/` (or that the check failed), without paths |
  | waiting for an answer | that the run waits, without the questions |
  | a usage limit | that the run is paused |
  | a design workflow record | the step only, with no text of the owner or an agent |
  | a comment of the assistant | that the assistant commented, without its text |

  The other comments (a run's start, Mark done, a child dropped from a design) are fixed text and are not shortened. The limit covers tracker comments only. Owner decision: pull request text (its title and description, the review comments, the design workflow records posted there and the comment of a sent-back run) stays as it is on a public repository too, because reviewing a pull request needs it. The Plane and local adapters ignore `public_body`.

## 7. Request budget

`list` costs one request for the repository and one per 100 open issues and pull requests, once a minute per project. GitHub allows 5,000 requests an hour for a user, shared with the owner's other use of `gh`: about 80 a minute. A repository with 1,000 open items costs 11 a minute. No caching or conditional requests in the first version.

## 8. Rejected: GitHub Projects for status

A project needs the `project` token scope beyond the default login, belongs to a user or organization and not to the repository, takes one call to add an item and another to set its status, and has built-in workflows that change status on close and merge.

## 9. Tests and slices

Tests run the adapter as a process with a fake `gh` on `PATH` that records its arguments and answers from fixtures taken from real responses, sanitized.

| Slice | Content | Acceptance |
|---|---|---|
| H1 | `common.py`; `github.py` read ops: `states`, `list`, `fetch`, `list_children`, `projects` | A test per op; pull requests never appear as tasks; `plane` and `local` tests pass unchanged except imports. |
| H2 | Write ops: `comment`, `set_state`, `mark_ready`, `create_child`, `update_child`; the closing-keyword guard in `githost` | A test per op; no request closes or reopens an issue without `allow_closed`. |
| H3 | `DESCRIPTION`; setup, doctor and service wording; README | The setup page adds a GitHub project; checked in a browser on a scratch server. |
| H4 | Trial on a scratch repository | One task from approval to a pull request, and one design split into sub-issues. Settles section 10. |

## 10. Not verified

**The H4 trial** (2026-12-30, a private scratch repository, `gh` 2.45.0) ran a task from an issue to a merged pull request (approved by `auto_approve`, moved to Done by `auto_done`), and a design split into two sub-issues. It settled U1, U2 and part of U9; what is marked settled is no longer open.

- **U1.** Settled: `parent_issue_id` in "Create an issue" takes the database `id`; a sub-issue was made with it.
- **U2.** Settled: `parent_issue_url` is on the responses of the get, repository issue list and sub-issue list calls for a sub-issue.
- **U3.** The role needed to label an issue in a personal repository.
- **U4.** That an author without a role can edit their own issue's body. The docs imply it and do not say it.
- **U5.** The time one `gh api` process takes, which a `set_state` pays several times.
- **U6.** What `gh` does with the redirect of a transferred issue.
- **U7.** That template labels are applied for an author without access, and whether `GH-12` after a closing keyword closes an issue.
- **U8.** H1's test fixtures are written by hand in the documented shapes, not taken from real responses as section 9 asks. H4 ran the adapter on real responses but did not replace the fixtures, so this stays open and no slice holds it. What H1 expects of `gh api` itself was checked by the owner with real `gh` 2.45.0 on 2026-12-28: `-i` prints the status line and the headers before the body, on a 404 too (exit 1), and a full `https://api.github.com/...` URL is accepted as the path.

- **U9.** The write requests of section 4 against GitHub itself, the closing keywords and reference forms the guard of section 3 covers, and that a zero-width space keeps a keyword from closing an issue or an `@` from notifying. Also not verified: that GitHub counts the 65,536 of a body in Unicode code points, as the adapter does, and which addresses it links by itself. H2's tests use a fake `gh`. Settled by H4: the write operations work against GitHub; for the trial the guarded forms of `closes #n`, `fixes owner/repo#n`, `Resolves: GH-n` and `Close <issue URL>` were put by hand into a pull request body and its squash commit body (Switchyard rewrites no commit message), and the merge left the four issues open, while an unguarded `closes #n` closed its issue; an `@` the adapter wrote into a comment was not rendered as a mention, while an unguarded one was. Still open: the other forms the guard covers, whether each form closes without the guard, the body limit and the links.

Not detected: constructs GitHub does not render other than HTML comments and link reference definitions to `#` (section 4.1). Their text reaches the brief and the criteria.

## Sources

Read 2026-12-28: docs.github.com REST pages for issues, sub-issues, labels and rate limits; "Adding sub-issues" (the limits); "Repository roles for an organization" (labels); cli.github.com `gh_api`; and `gh api --help` of 2.45.0.
