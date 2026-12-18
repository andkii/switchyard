"""The standard agent roles and pipelines (docs/designs/switchyard.md section 6.1 and workflow.md 5C.3), as data.

Setup from the page adds them to the draft with one button, so a first run needs no hand-written `[pipelines.*]`. They are
guarded values: the save that writes them shows them to the owner first (workflow.md 5C.2).
"""
import copy

GUARD_PLUGIN = "eng-laws@eng-laws"

ROLES = {
    "write": {"allow": ["Read", "Grep", "Glob", "Edit", "Write", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git add:*)",
                        "Bash(git commit:*)"]},
    "read": {"allow": ["Read", "Grep", "Glob", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)"],
             "deny": ["Edit", "Write", "NotebookEdit"]},
}

PIPELINES = {
    "deliver": {
        "output": "pr",
        "run_caps": {"turns": 215, "seconds": 9900},
        "stages": [
            {"name": "author", "role": "write", "agent": "author", "prompt": "prompts/author.md",
             "caps": {"turns": 50, "seconds": 2700}, "asks": True},
            {"name": "defect_review", "role": "read", "agent": "claude", "prompt": "prompts/review.md",
             "caps": {"turns": 25, "seconds": 900}},
            {"name": "criteria_check", "role": "read", "agent": "claude", "prompt": "prompts/criteria.md",
             "caps": {"turns": 25, "seconds": 900}},
            {"name": "fix", "role": "write", "agent": "author", "prompt": "prompts/fix.md",
             "caps": {"turns": 40, "seconds": 1800}, "when": "on_findings", "asks": True},
            {"name": "final_check", "role": "read", "agent": "claude", "prompt": "prompts/criteria.md",
             "caps": {"turns": 25, "seconds": 900}, "when": "after_fix"},
        ],
    },
    "investigate": {
        "output": "report",
        "run_caps": {"turns": 125, "seconds": 6300},
        "proposals_from": "investigate",
        "stages": [
            {"name": "investigate", "role": "read", "agent": "author", "prompt": "prompts/investigate.md",
             "caps": {"turns": 50, "seconds": 2700}, "asks": True},
            {"name": "criteria_check", "role": "read", "agent": "claude", "prompt": "prompts/answers.md",
             "caps": {"turns": 25, "seconds": 900}},
        ],
    },
}

PIPELINES["design"] = {
    "output": "design",
    "run_caps": {"turns": 100, "seconds": 5400},
    "stages": [
        {"name": "design", "role": "write", "agent": "author", "prompt": "prompts/design.md",
         "caps": {"turns": 50, "seconds": 2700}, "asks": True},
        {"name": "design_review", "role": "read", "agent": "claude", "prompt": "prompts/design-review.md",
         "caps": {"turns": 25, "seconds": 900}},
    ],
}

# The rubric the design review scores against, and the workflow of the kind `feature` (a task labelled `kind:feature`): a design phase with
# owner review, then one implement run per plan entry (workflow.md 6.2 and 6.4).
RUBRICS = {
    "design": {"dimensions": [
        {"id": "fit", "question": "Does it solve the task's problem and only that?", "high_means": "every part maps to the brief"},
        {"id": "data_model", "question": "Is the data model concrete (types, schema, states)?", "high_means": "an implementer needs no guesses"},
        {"id": "reuse", "question": "Does it reuse existing code and patterns before adding new ones?", "high_means": "nothing duplicated"},
        {"id": "scope", "question": "Is it free of over-engineering?", "high_means": "smallest sufficient; nothing speculative"},
        {"id": "checkable", "question": "Is every acceptance criterion checkable by a command or observation?", "high_means": "all of them"},
    ]},
}

WORKFLOWS = {
    "feature": {"phases": [{"name": "design", "pipeline": "design", "rubric": "design"}, {"name": "implement", "pipeline": "deliver"}],
                "design_dir": "docs/designs", "max_revisions": 3},
}


def design_additions(kind, merged):
    """The settings that give an already set-up install a design workflow for `kind`: the `design` pipeline and rubric when `merged` (the
    config as it stands) has none of that name, and `[workflows.<kind>]` pointing at them and at `deliver`. ValueError says what is in the way."""
    if kind in (merged.get("workflows") or {}):
        raise ValueError(f"{kind!r} already has a workflow")
    roles = ((merged.get("agents") or {}).get("claude") or {}).get("roles") or {}
    if not {"write", "read"} <= set(roles):
        raise ValueError("the design pipeline uses the Claude agent's `write` and `read` roles, and they are not both there: add the standard roles first")
    pipelines = merged.get("pipelines") or {}
    if kind in pipelines:          # a kind with a workflow no longer runs as one pipeline (S§7): its plain tasks would be refused
        raise ValueError(f"{kind!r} is the name of a pipeline: tasks of that kind run as it, and a workflow would refuse them; use another kind")
    if "deliver" not in pipelines:
        raise ValueError("the implement phase runs the `deliver` pipeline, and there is none: add the standard pipelines first")
    out = {"workflows": {kind: copy.deepcopy(WORKFLOWS["feature"])}}
    if "design" not in pipelines:
        out["pipelines"] = {"design": copy.deepcopy(PIPELINES["design"])}
    elif pipelines["design"].get("output") != "design":
        raise ValueError("a pipeline named `design` exists and is not a design pipeline")
    if "design" not in (merged.get("rubrics") or {}):
        out["rubrics"] = copy.deepcopy(RUBRICS)
    return out


def standard():
    """A copy of the standard additions to the draft: the guard plugin and roles of the Claude agent, the pipelines, the design rubric
    and the `feature` workflow."""
    return {"agents": {"claude": {"guard_plugin": GUARD_PLUGIN, "roles": copy.deepcopy(ROLES)}},
            "pipelines": copy.deepcopy(PIPELINES), "rubrics": copy.deepcopy(RUBRICS), "workflows": copy.deepcopy(WORKFLOWS)}
