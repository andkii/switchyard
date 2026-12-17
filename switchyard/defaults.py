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


def standard():
    """A copy of the standard additions to the draft: the guard plugin and roles of the Claude agent, and the pipelines."""
    return {"agents": {"claude": {"guard_plugin": GUARD_PLUGIN, "roles": copy.deepcopy(ROLES)}},
            "pipelines": copy.deepcopy(PIPELINES)}
