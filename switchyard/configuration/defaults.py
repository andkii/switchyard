"""The standard agent roles and pipelines (docs/designs/switchyard.md section 6.1 and workflow.md 5C.3), as data.

Setup from the page adds them to the draft with one button, so a first run needs no hand-written `[pipelines.*]`. They are
guarded values: the save that writes them shows them to the owner first (workflow.md 5C.2).
"""
import copy
from typing import Any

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
        "run_caps": {"turns": 305, "seconds": 13500},      # every stage at its cap, and one answer stage of author size (switchyard.md 14.2)
        "stages": [
            {"name": "author", "role": "write", "agent": "author", "prompt": "prompts/author.md",
             "caps": {"turns": 50, "seconds": 2700}, "asks": True, "work": "implement"},
            {"name": "defect_review", "role": "read", "agent": "claude", "prompt": "prompts/review.md",
             "caps": {"turns": 25, "seconds": 900}, "work": "review"},
            {"name": "criteria_check", "role": "read", "agent": "claude", "prompt": "prompts/criteria.md",
             "caps": {"turns": 25, "seconds": 900}, "work": "check"},
            {"name": "fix", "role": "write", "agent": "author", "prompt": "prompts/fix.md",
             "caps": {"turns": 40, "seconds": 1800}, "when": "on_findings", "asks": True, "work": "fix"},
            {"name": "final_check", "role": "read", "agent": "claude", "prompt": "prompts/criteria.md",
             "caps": {"turns": 25, "seconds": 900}, "when": "after_fix", "work": "check"},
            # A second cold review of the fixed diff, its findings fixed and checked once (docs/designs/automation.md section 7). `second_fix`
            # is judged from `final_check` on, so a finding that check left open is fixed with the second review's, and the first review's are not.
            {"name": "second_review", "role": "read", "agent": "claude", "prompt": "prompts/review.md",
             "caps": {"turns": 25, "seconds": 900}, "work": "review"},
            {"name": "second_fix", "role": "write", "agent": "author", "prompt": "prompts/fix.md",
             "caps": {"turns": 40, "seconds": 1800}, "when": "on_findings", "since": "final_check", "asks": True, "work": "fix"},
            {"name": "second_final_check", "role": "read", "agent": "claude", "prompt": "prompts/criteria.md",
             "caps": {"turns": 25, "seconds": 900}, "when": "after_fix", "since": "second_fix", "work": "check"},
        ],
    },
    "investigate": {
        "output": "report",
        "run_caps": {"turns": 125, "seconds": 6300},
        "proposals_from": "investigate",
        "stages": [
            {"name": "investigate", "role": "read", "agent": "author", "prompt": "prompts/investigate.md",
             "caps": {"turns": 50, "seconds": 2700}, "asks": True, "work": "investigate"},
            {"name": "criteria_check", "role": "read", "agent": "claude", "prompt": "prompts/answers.md",
             "caps": {"turns": 25, "seconds": 900}, "work": "check"},
        ],
    },
}

# The author writes the design, a cold review scores it and lists its findings, the author fixes those once, and a second cold review
# scores the result: the findings do not wait for the owner unanswered (workflow.md 6.4).
PIPELINES["design"] = {
    "output": "design",
    "run_caps": {"turns": 280, "seconds": 10800},
    "stages": [
        {"name": "design", "role": "write", "agent": "author", "prompt": "prompts/design.md",
         "caps": {"turns": 50, "seconds": 2700}, "asks": True, "work": "design"},
        {"name": "design_review", "role": "read", "agent": "claude", "prompt": "prompts/design-review.md",
         "caps": {"turns": 25, "seconds": 900}, "work": "design"},
        {"name": "fix", "role": "write", "agent": "author", "prompt": "prompts/design-fix.md",
         "caps": {"turns": 40, "seconds": 1800}, "when": "on_findings", "asks": True, "work": "design"},
        {"name": "final_check", "role": "read", "agent": "claude", "prompt": "prompts/design-review.md",
         "caps": {"turns": 25, "seconds": 900}, "when": "after_fix", "work": "design"},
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


def built_in(file_raw, merged):
    """What is built in and applies without any setting: the `design` pipeline, the `design` rubric and the workflow of the kind `feature`
    (a design phase, then `deliver` per child). They are the lowest layer: the file, then the overlay, are merged over them, so the owner can
    change any part, replace an entry whole, or set it to null in the overlay to switch it off. `file_raw` says which entries the owner's file
    has (those are not built in); `merged` (the file with the overlay over it) says whether the install can run them: the Claude agent needs
    the `write` and `read` roles, there must be a `deliver` pipeline and no pipeline named `feature` (a kind with a workflow no longer runs as
    one pipeline, S§7). Returns the entries to put under the file, in the shape of a config."""
    roles = ((merged.get("agents") or {}).get("claude") or {}).get("roles") or {}
    pipelines = merged.get("pipelines") or {}
    if not {"write", "read"} <= set(roles) or "deliver" not in pipelines or "feature" in pipelines:
        return {}
    mine = lambda table: file_raw.get(table) or {}
    out: dict[str, Any] = {}
    if "design" not in mine("pipelines"):
        out["pipelines"] = {"design": copy.deepcopy(PIPELINES["design"])}
    if "design" not in mine("rubrics"):
        out["rubrics"] = copy.deepcopy(RUBRICS)
    design_output = pipelines["design"].get("output", "design") if "design" in pipelines else "design"    # the owner's (file or overlay) over the built-in one
    if "feature" not in mine("workflows") and design_output == "design":      # a design pipeline of the owner's that is not one gets no built-in workflow
        out["workflows"] = copy.deepcopy(WORKFLOWS)
    return out


def standard():
    """A copy of the standard additions to the draft: the guard plugin and roles of the Claude agent and the pipelines. The design
    pipeline, its rubric and the `feature` workflow are built in (`built_in`), not written into the config."""
    pipelines = {name: copy.deepcopy(p) for name, p in PIPELINES.items() if name != "design"}
    return {"agents": {"claude": {"guard_plugin": GUARD_PLUGIN, "roles": copy.deepcopy(ROLES)}}, "pipelines": pipelines}
