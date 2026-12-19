# 

Status: design for the owner's review. Follows the owner's review of SWYD-32: "Every setting shows as file", "some settings use JSON, which isn't user friendly", settings that need a structure "should not be exposed bare". The owner chose pydantic (2026-12-19). Part of the system design `docs/designs/switchyard.md` (S§6.1 the config, S§8 the page); read `docs/designs/workflow.md` 5C.2 for the overlay.

## 1. Problem (measured on the code, not assumed)

- **What the page can draw.** `valueInput` in `static/js/settings.js` draws a checkbox for a boolean, a number box for a number, a text box for a string or an unset value, and a one-line text box holding JSON for everything else. Of the 6 list values in the owner's live config (the Claude `roles.read.allow`, `roles.read.deny` and `roles.write.allow` tool lists; the Plane tracker's `command`, `env` and `secrets`) all are JSON text. Lists of tables (`projects`, `pipelines.*.stages`, `workflows.*.phases`, `rubrics.*.dimensions`) are flattened into one row per leaf, with no way to add or remove an entry.
- **The "file" mark.** The overlay on the live server is `{}` (`GET /api/settings`: `overlay: {}`, `from_overlay: []`), so every value does come from `switchyard.toml`. The mark is true and carries nothing: it is drawn on every row.
- **Nothing declares a setting.** What a setting is lives in three places that do not know of each other: `configuration/config.py` (key sets such as `PROJECT_KEYS` and about 38 hand-written `isinstance` checks, 97 `raise ConfigError` sites in 660 lines), `configuration/settings.py` (which paths are guarded) and `static/js/configmodel.js` (20 hand-written labels). The page therefore cannot tell a list of strings from a command line from a choice of values, and cannot offer the right control. This is what the laws' "Declarative Before Imperative" and "Design Docs Must Specify the Data Model" ask to be fixed.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| S1 | **The dependency rule changes.** `switchyard/` may use a third-party package when the pull request says what it does that the standard library does not, and `pyproject.toml` declares it with a range that has an upper bound. The stdlib test becomes a declared-dependencies test: every import under `switchyard/` is the standard library, `switchyard`, or a package named in `dependencies`. There is no per-directory carve-out: where pydantic improves the code (the config, the settings overlay, the JSON the tracker adapters and the web API exchange, the stored records) it may be used, one pull request at a time. The page stays vanilla JavaScript (D13 has its own reasons). D1 and D17 say "standard library only in v1": that was a scoping choice made on 2026-12-14 for a tool that starts CLIs, before the config became a 660-line hand validator; the design records no security reason for it. The hook templates in `switchyard/hooks/` are `sh` scripts, so the rule does not touch them. |
| S2 | **pydantic v2 is the dependency.** The first use is the configuration layer; other uses are separate pull requests, each deleting the hand validation it replaces. Checked: it installs on the owner's Python 3.14 (pydantic 2.14.4 with `pydantic_core` 2.50.5, `typing_extensions`, `annotated_types`, `typing_inspection`; 24 MB), requires Python 3.11 or later (its `pyproject.toml`), generates JSON Schema Draft 2020-12 with `model_json_schema()` (its docs), and reports each error with the path of the field (a bad `stages[0].role` gave the location `('stages', 0, 'role')`). Not checked: wheels for every Python and platform; the lowest pydantic version that works (decided in S1's pull request by running the suite on it). | One declaration gives validation, the schema for the page, and typed attributes. |
| S3 | **The models describe the document, not the runtime objects.** `config.parse` keeps building the frozen dataclasses of `core/model.py`, which the whole program uses; the pydantic models are what `switchyard.toml` and the overlay may contain. Folding the two into one is a later step if it pays. | Smallest blast radius: `Config` is used in 100+ places and 9 test files; the page and the errors need only the document's shape. |
| S4 | **The server sends the schema** with `GET /api/settings` as `schema` (the models' JSON Schema, `$ref`s resolved so the page need not), with a `widget` annotation where the type alone does not say. The guard stays a function of the path (`settings.is_guarded`, mirrored by `configmodel.js` and checked for drift): it also covers whole entries, which a per-field annotation cannot state. | One source for labels, hints, types, ranges, choices. `configmodel.js`'s label table is deleted. |
| S5 | **The page draws from the schema** (section 4): no setting is a JSON box. A JSON box remains only inside a closed "Advanced: edit as JSON" fold, validated by the server like any other save. | The owner's concern: breaking a field name by accident. |
| S6 | **The overlay merge and the guards do not change** (`settings.merge`, `settings.plan`, the confirm digest). Pydantic validates the merge, the same step that `config.parse` is today. | 5C.2 is built and tested; this changes what validates, not what is merged. |
| S7 | **Errors name the field.** A failed save returns the list `[{path, message}]`; the page marks the row (or the card and the field in it). `ConfigError`'s text stays for the file at start-up. | The owner sees which setting is wrong and why. |
| S8 | **A mark only when it says something.** The row shows `overlay` when the overlay sets the value (with a "back to the file's value" control) and nothing when the file does. The guarded mark stays. | The "file" mark on every row is noise. |
| S9 | **Hand-written checks are deleted as the models take them over**, section by section, in the same pull request that moves them (the laws: a replacement deletes what it replaces). Cross-field rules that a field type cannot say (the guard plugin cannot be switched off, a pipeline's stages reference agents that exist, unique names) stay as validators on the model or in `check_*`, with their messages. | No second copy of a rule. |
| S10 | **A setting is one of four kinds, declared in its model, and the page offers only what the kind allows.** *Free*: a value of a type (a number, a path, a prompt file). *Choice*: a fixed set of values (`role`, `when`, `output`, `effort`, a phase name): a select, never a text box. *Reference*: names an entry of another table (`projects.tracker`, `projects.author`, `stage.agent`, `default_kind`, `phases.pipeline`, `phases.rubric`, `proposals_from`): a select of the entries that exist, so a name that is not defined cannot be typed. *Identity*: a name that the program or other settings refer to (a stage's `name`, a project's `id`, a pipeline's name, an agent's name): chosen when the entry is created and read-only after, because a rename breaks what refers to it; to change one, remove the entry and add a new one. A choice is the schema's `enum`; a reference and an identity are annotations the model adds (`json_schema_extra`: `{"refers_to": "trackers"}`, `{"identity": true}`), and a test lists the annotated fields (`tests/test_switchyard_schema.py` `Kinds`), checks that a reference names a table of the config and that an identity is a string, so a change to one is deliberate; a field that should be annotated and is not (a string that names another table) is for the review to see: a test cannot know what a string means. | Read from the code on 2026-12-19: `runner/__init__.py:238` looks for a stage named `fix` to decide whether an `after_fix` stage runs; `runs/proposals.py:35` reads the stage that `proposals_from` names, or the first one; workflows look for phases named `design` and `implement`; the run history stores stage names. A stage name is therefore both an identifier others use and, for some values, behaviour. |
| S11 | **Nested settings are shown nested.** A table keyed by names, a list of tables and a group of fields are folds, not flat rows with a long path in the label: a pipeline is a fold; in it, the pipeline's own fields (output, run caps) and a fold per stage, each stage a card headed by its name, with its fields in groups (caps as one group of two numbers). A fold shows how many of its settings there are and, while editing, how many are changed. The label of a row is its own title, never its path. | The flat rows of `pipelines` today are 78 rows headed by paths such as `design · stages · final check · caps · turns`, which is what the owner objected to. |
| S12 | **Adding and removing an entry is part of the page** (named entries and cards, pieces S6 and S7): a new stage is a card with a name field (an identity: editable until it is saved), the choices as selects and its caps as numbers; a removed entry that others refer to is refused with the names of what refers to it. | The same objection: the structure of a pipeline is not something to type as strings. |

## 3. Data model

One pydantic model per table of the config, `extra="forbid"` (an unknown key is an error, as `check_keys` does today). Fields use the standard types and `Annotated` constraints; `Field(title=..., description=...)` carries the label and hint that `configmodel.js` holds now. The models below are the shapes of `config.py` as read on 2026-12-19; a field's bounds are those of its `parse_*`.

```python
class Server(Model):        port: int = 8790 (0..65535);  state_dir: str = "~/.local/state/switchyard"      # no comma
class Ask(Model):           model: ModelName = "sonnet";  max_turns: PositiveInt = 15;  seconds: PositiveInt = 180
class Term(Model):          max_open: PositiveInt = 4
class Usage(Model):         ceiling_pct: dict[Window, Pct]      # Window = "five_hour" | "seven_day"; Pct = 0 < x <= 100
                            max_age_s: PositiveInt;  claude_snapshot: str | None = None
class Limits(Model):        max_parallel: PositiveInt = 2;  max_parallel_per_agent: dict[AgentName, PositiveInt] = {"claude": 2}
                            max_diff_bytes: PositiveInt = 200000;  max_unreviewed: PositiveInt = 3;  max_auto_runs_per_day: PositiveInt = 6
class RoleTools(Model):     allow: list[ToolPattern];  deny: list[ToolPattern] = []     # ToolPattern checked against the fixed forbidden set (core/enforce.py)
class Agent(Model):         command: str;  guard_plugin: str | None;  plugins: dict[str, bool] = {};  roles: dict[Role, RoleTools] = {}
class Tracker(Model):       command: Annotated[list[str], MinLen(1)];  env: list[VarName] = [];  secrets: list[VarName] = []
class Project(Model):       id: str;  repo: AbsDir;  default_branch: str;  tracker: str;  tracker_project: str;  author: AgentName = "claude"
                            state_in_progress / state_in_review / state_done: str | None;  auto_dispatch: bool = False
                            default_kind: PipelineName = "deliver";  worktree_dir: RelPath = ".claude/worktrees"
                            branch: BranchTemplate = "agent/{key}-{run8}";  worktree_setup: list[Argv] = [];  extra_allow: dict[Role, list[ToolPattern]] = {}
class Caps(Model):          turns: PositiveInt;  seconds: PositiveInt
class Stage(Model):         name: str;  role: Role;  agent: "author" | AgentName;  prompt: str;  caps: Caps;  when: Literal[always, on_findings, after_fix] = "always"
                            asks: bool = False;  model: ModelName | None;  effort: Effort | None;  work: WorkKind | None
class Pipeline(Model):      output: Literal[pr, report, design];  run_caps: Caps;  stages: Annotated[list[Stage], MinLen(1)];  proposals_from: str | None
class Auto(Model):          low: Choice | None;  high: Choice | None;  low_at_pct: float | None (1..100);  high_at_criteria: int | None (>= 1)
class Work(Model):          model: ModelName | None;  effort: Effort | None;  auto: Auto | None;  plugins: dict[str, bool] | None
class Dimension(Model):     id: DimensionId;  question: str;  high_means: str          # plus the fields of `core/model.Dimension` not read here
class Rubric(Model):        dimensions: Annotated[list[Dimension], MinLen(1)]
class Phase(Model):         name: "design" | "implement";  pipeline: PipelineName;  rubric: str | None
class Workflow(Model):      phases: list[Phase];  design_dir: RelPath;  max_revisions: PositiveInt
class Settings(Model):      server: Server;  usage: Usage;  limits: Limits;  term: Term;  ask: Ask;  agents: dict[AgentName, Agent];  trackers: dict[str, Tracker]
                            projects: Annotated[list[Project], MinLen(1)];  pipelines: dict[PipelineName, Pipeline];  work: dict[WorkKind, Work]
                            rubrics: dict[PipelineName, Rubric];  workflows: dict[PipelineName, Workflow];  laws: Laws | None
```

Fields of `Dimension`, `Phase`, `Workflow` and `Laws` beyond those shown are read from `parse_rubrics`, `parse_workflows` and `SECTIONS` when the model for them is written (S6 of section 5); the coverage test below fails until every key the parser accepts is in a model. The compound types (`ModelName`, `ToolPattern`, `Argv`, `BranchTemplate`, `AbsDir`, `RelPath`, `VarName`) are `Annotated` aliases that carry the existing rules (the model-name pattern, the forbidden tool set, a list of non-empty strings, `{run8}` required, an existing absolute directory, a relative path that stays inside the repository, `credentials.check_name`).

## 4. The page draws from the schema

| Schema says | Widget |
|---|---|
| `boolean` | checkbox |
| `integer`, `number` with bounds | number box with its range as the hint; out of range marks the row before Save |
| `enum` / `Literal` | select |
| `string` | text box (`widget: path` for a directory: shown as a path, not validated by the page) |
| `array` of `string` | list editor: one box per entry, add, remove, reorder; for a command, labelled "Command, then its arguments" |
| `array` of `array` of `string` (`worktree_setup`) | a list of command lists: each command is a list editor |
| tool patterns (`ToolPattern`) | list editor with the forbidden entries refused as typed, and the tool names the role knows as suggestions |
| `object` with fixed properties | a group: its properties as rows |
| `object` whose keys are names (`additionalProperties`: agents, trackers, pipelines, work, rubrics, workflows) | named entries: add (name checked against the schema's pattern), remove (with confirmation), each entry a group |
| `array` of `object` (`projects`, `stages`, `phases`, `dimensions`) | cards: add, remove, reorder where order matters (stages, phases), each card a group |
| anything the page has no widget for | the closed "Advanced: edit as JSON" fold for that group |

A row shows the schema's `title` and `description` as its label and hint, the `overlay` mark only when the overlay sets it (S8), and the `guarded` mark from the server. A group or card shows how many of its settings are changed. The settings bar (SWYD-32) keeps counting unsaved changes.

## 5. Order of building

Each piece is one pull request that leaves the page working.

| Piece | What | Done when |
|---|---|---|
| S1 | The dependency: `pyproject.toml` (`dependencies = ["pydantic>=2.14,<3"]`: 2.14 is the version tested; the floor is lowered, if wanted, when S3 first uses pydantic and the suite is run on the lower version), D1 and D17 amended, `CLAUDE.md` rule reworded, `tests/test_switchyard_stdlib.py` allows the standard library, `switchyard` and the packages named in `dependencies`, a CI install step (see Questions), setup notes for running the tests. | `pipx install` of the checkout gives a working `switchyard`; the dependency test still fails on any undeclared import. |
| S2 | The "file" mark (S8). Independent of S1 and can go first. | A row shows `overlay` only when the overlay sets it; a node test. |
| S3 (built: `configuration/schema.py`) | Models for the scalar sections (server, ask, term, usage, limits) and the schema in `GET /api/settings`; the coverage test; the hand checks for those sections deleted. `laws` stays in `UNMODELLED`: the parser checks only its key names, and the types of its two keys are not stated anywhere to be read. The `guarded` annotation is added in S4, with the renderer that reads it. | Every key the parser accepts for them is in a model (test), the existing config tests pass unchanged except for messages that changed, and `schema` is in the response. |
| S4 (built: `schemamodel.js`) | The page names, hints, orders and bounds a modelled setting from the schema: `fieldAt` (label and hint, a table keyed by names labelled with its title and key), `orderOf` (the order the model declares), `violation` (a number outside the schema's bounds is marked and not taken); `configmodel.js`'s label entries for the modelled tables are deleted. The list editor, the select and the `guarded` annotation move to S5: no modelled table holds a list or a choice of values yet (the six list values of the live config are in `agents` and `trackers`), so a widget built now would have no caller; and the guard is a function of the path that also covers whole entries (a project, a stage, a plugin map), which a per-field annotation cannot say, so `isGuarded` and its drift test stay. | A row of `usage`, `limits` and `ask` carries the schema's title and hint; `101` in a percentage is marked in a browser; node tests of the three functions. |
| S5 (built) | Models for agents, trackers and projects in `schema.py`; their hand checks deleted (`parse_roles`, `tool_list`, `parse_project_extras`, the key sets). The checks that need the file system or another table stay in `config.py` (the repository exists, the tracker and the author are defined, ids are unique, a tracker's variable names begin with its id). The page draws a list of strings (a tool list, a command, the names a tracker reads) and a list of commands (`worktree_setup`) with a list editor (`listedit.js`), and a choice of values (`author`) as a select. | As S3, and the list values of the live config are list editors with no JSON box. |
| S6 (built) | The four kinds of setting (S10) on the models built so far (agents, trackers, projects): selects for choices and references, a project's `id` read-only after it is saved, the test that every field has a kind; nested folds (S11) for a project, an agent and its roles. | A project's `tracker`, `author` and `default_kind` are selects of what is defined; a project's `id` cannot be typed over; a project is one fold; checked in a browser. |
| S7 (models and folds built; add and remove are S9 below) | Models for pipelines, work, rubrics and workflows with their kinds (stage `role`, `agent`, `when`, `output`, `effort` as choices, `proposals_from` and phase `pipeline` and `rubric` as references, a stage's `name`, a phase's `name` and a dimension's `id` identities), their hand checks deleted (`parse_stage`, `parse_caps`, `check_value` and the key sets); a pipeline as a fold with a card per stage (S11). A list of tables is merged by its identity field when `settings.KEYED` names it (projects, stages), so one entry is edited, added or removed; a workflow's phases and a rubric's dimensions are replaced whole by the overlay (an overlay may drop the built-in design phase), so the page edits each as a list of cards that is saved whole; a test checks that every list of tables is one or the other. Cross-table rules stay in `config.py`: a stage's agent is defined and has a driver and the role, a phase's pipeline and rubric exist and its pipeline's output fits. | As S3; the pipelines are folds with a card per stage and no flat path in any label; a stage's name is read-only; no setting is drawn as a bare JSON box. |
| S8 | Errors by field (S7 above). | A bad value marks its row and names why; a test of the response. |

## 6. Questions for the owner

1. **Models describe the document; the dataclasses stay (S3).** Recommended: yes for now. Folding them into one is a later step once the models exist and the type-hint work has landed.
2. **CI must install the dependency.** The workflow runs `python tests/timing_run.py` straight from the checkout, with no install. S1 adds a `pip install` step to `.github/workflows/`, which the repository's rules keep to the owner. Recommended: allow that one edit, as for the page steps.
3. **Running the tests locally** will need pydantic in the interpreter that runs them. Recommended: a virtual environment with `pip install -e .`, written in `CLAUDE.md`; the pipx install of `switchyard` already has it.
4. **Error text.** Pydantic words its own type errors; the rules we keep keep their messages. Recommended: accept the new wording for type errors and update the tests that assert it, naming each change in the pull request.
5. **The "Advanced: edit as JSON" fold** stays as the way out for anything the page has no widget for. Recommended: yes, closed by default, one per group, never for a guarded group.

## 7. Acceptance criteria

- No setting in the Settings drawer is a one-line JSON box: checked in a browser on the live config (the six list values are list editors) with the closed Advanced folds as the only JSON.
- `GET /api/settings` returns `schema`, and a test fails when a key that `config.parse` accepts is in no model, or a model field that the parser rejects exists.
- A value that the schema says is wrong (a port of 70000, a stage with an unknown role, a command with no entries) is refused on Save with the path of the field in the answer; a test for each of the three.
- Every third-party import under `switchyard/` is a package named in `dependencies` (the test reads `pyproject.toml`); the test fails on an undeclared one.
- `pipx install` from a clean checkout runs `switchyard doctor` and `switchyard serve`; the suite passes on Python 3.11 and the newest.
- Every deleted hand check is named in its pull request with the model field that replaces it.
- `docs/designs/switchyard.md` (D1, D17, S§6.1, S§8) and `CLAUDE.md` describe the new rule and the schema, and `CHANGELOG.md` has an Unreleased entry per piece.
