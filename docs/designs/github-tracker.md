# GitHub Issues as a tracker

Status: draft, not built. Tracked as SWYD-96.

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

- An open issue with two or more `status:` labels of the table reads as the one latest in the table, and the adapter writes a line naming the issue to stderr. A `status:` label that is not in the table is ignored.
- `set_state` to an open state adds the new label and then removes the other `status:` labels of the table, one call each. It never sends the whole label list, so a label added by someone else in between is kept. A crash between the calls leaves two labels, which reads as above.
- `set_state` to an open state on a closed issue is refused: it would reopen it.
- `set_state` to a closed state needs `allow_closed` (S§1); it closes the issue with the state's `state_reason` and removes the `status:` labels.
- A project sets `state_in_progress = "In Progress"` and `state_in_review = "In Review"` as it does for Plane.

Switchyard writes no closing keyword ("Closes #12") in a pull request, so a merge does not close the issue.

## 4. Operations

`{r}` is `repos/<owner>/<name>`. The repository's issue list also returns pull requests; an entry with a `pull_request` key is dropped everywhere, and a `ref` that names one is refused.

| `op` | GitHub calls |
|---|---|
| `states` | none: `STATES` |
| `list` | `GET {r}/issues?state=open` for open categories, `state=closed&sort=updated&direction=desc` for closed ones; with `limit`, pages until that many issues are found |
| `fetch` | `GET {r}/issues/{n}` |
| `list_children` | `GET {r}/issues/{n}/sub_issues` |
| `comment` | `POST {r}/issues/{n}/comments` |
| `set_state` | `GET` the issue, then the label calls or `PATCH` of section 3 |
| `mark_ready` | `POST {r}/issues/{n}/labels` or `DELETE {r}/issues/{n}/labels/agent-ready` |
| `create_child` | `POST {r}/issues` with `parent_issue_id` |
| `update_child` | `GET` the issue, check its marker, `PATCH` title and body |
| `projects` | `GET user/repos`; entries with `has_issues`; `id` and `name` are `full_name` |

- **Children are created in one call**, with the parent in the create request, so a crash leaves no orphan that a retry would not find. The field is the parent's database `id`, not its number [U1]. GitHub documents at most 100 sub-issues per parent and eight levels.
- **Parent.** `parent_ref` is the last segment of the issue's `parent_issue_url`, or null when the field is absent or null [U2].
- **Marker.** The last line of the body, `<!-- switchyard-child <workflow>/<entry> -->`, hidden in the rendered issue. A line shaped like a marker is removed from a brief before the adapter appends its own.
- **Comments.** Comment text is partly model text, and GitHub notifies every `@name` in it. The adapter puts a zero-width space after each `@`, in comments and in the title and body it writes.
- **Labels.** `agent-ready`, `status:*` and `kind:*` are labels of the repository. The adapter creates `agent-ready` and a `status:` label when it first needs it. A missing `kind:` label refuses `create_child`, as the Plane adapter does.
- **Paging.** `gh api --paginate --jq '.[]'`, one JSON object per line. `gh` 2.45.0 has no `--slurp`.
- **Arguments.** `project` must match `owner/name` of GitHub's characters and `ref` must be digits, checked before either reaches a URL path.
- **Errors.** Exit 1 on failure with the end of `gh`'s stderr, 2 on a refused request, as S§6.3.

## 5. Shared code

The marker pattern is in `plane.py` and `local.py`; a third copy is due. `MARKER`, the criteria-heading test and the marker scrub move to `switchyard/adapters/common.py`. It has no `DESCRIPTION`, so the setup page does not offer it.

`DESCRIPTION = {"name": "github", "env": [], "secrets": []}`. The setup page's adapter list, project list and state list then work as they are. `doctor`'s tracker hint and the service file's comment name Plane only and gain GitHub's `gh auth login`.

## 6. Who can do what, on a public repository

- Anyone may open an issue, and its title and body are then text from a stranger. Labels sent by a caller without push access are dropped by GitHub, so a stranger cannot create an issue that is already marked ready.
- Applying a label needs the Triage role or higher (GitHub's organization role table); for a personal repository this is [U3]. Anyone with that role can therefore approve a task by label.
- The author of an issue can edit its text after it is approved [U4]. SWYD-98 makes an approval lapse when the text changes. **SWYD-98 is built before the adapter is used on a public repository.**

## 7. Request budget

`list` costs one request per 100 open issues and pull requests, once a minute per project. GitHub allows 5,000 requests an hour for a user, shared with the owner's other use of `gh`: about 80 a minute. A repository with 1,000 open items costs 10 a minute. No caching or conditional requests in the first version.

## 8. Rejected: GitHub Projects for status

A project needs the `project` token scope beyond the default login, belongs to a user or organization and not to the repository, takes one call to add an item and another to set its status, and has built-in workflows that change status on close and merge.

## 9. Tests and slices

Tests run the adapter as a process with a fake `gh` on `PATH` that records its arguments and answers from fixtures taken from real responses, sanitized.

| Slice | Content | Acceptance |
|---|---|---|
| H1 | `common.py`; `github.py` read ops: `states`, `list`, `fetch`, `list_children`, `projects` | A test per op; pull requests never appear as tasks; `plane` and `local` tests pass unchanged except imports. |
| H2 | Write ops: `comment`, `set_state`, `mark_ready`, `create_child`, `update_child` | A test per op; no request closes or reopens an issue without `allow_closed`. |
| H3 | Setup, doctor and service wording; README | The setup page adds a GitHub project; checked in a browser on a scratch server. |
| H4 | Trial on a scratch repository | One task from approval to a pull request, and one design split into sub-issues. Settles section 10. |

## 10. Not verified

- **U1.** `parent_issue_id` in "Create an issue" takes the database `id`. The docs list the field without saying which.
- **U2.** `parent_issue_url` is present on the responses of the list and get calls for a sub-issue. It is in the documented schema; no sub-issue was read.
- **U3.** The role needed to label an issue in a personal repository.
- **U4.** That an author without a role can edit their own issue's body. The docs imply it and do not say it.
- **U5.** The time one `gh api` process takes, which a `set_state` pays several times.

## Sources

Read 2026-12-28: docs.github.com REST pages for issues, sub-issues, labels and rate limits; "Adding sub-issues" (the limits); "Repository roles for an organization" (labels); cli.github.com `gh_api`; and `gh api --help` of 2.45.0.
