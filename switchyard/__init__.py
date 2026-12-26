"""Switchyard: parallel agent runs from tracker to pull request, with a web dashboard.

Design: docs/designs/switchyard.md. Standard library only.
"""
import os

# A replace ref (git-replace(1)) makes git show one object in place of another, while a push still sends the real one, and the shell of a stage can
# write `.git/refs/replace`: no git that Switchyard runs, or that `gh` runs for it, reads them (design section 10). Set here, for every child process.
os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
# Nor do they read the commit-graph, a cache of each commit's tree and parents that the same shell can write and that git believes without looking at
# the commit (git-commit-graph(1)): `core.commitGraph=false`, given by environment (git-config(1), GIT_CONFIG_COUNT) after what is already given so.
_given = os.environ.get("GIT_CONFIG_COUNT", "")
_at = int(_given) if _given.isdigit() else 0
os.environ.update({"GIT_CONFIG_COUNT": str(_at + 1), f"GIT_CONFIG_KEY_{_at}": "core.commitGraph", f"GIT_CONFIG_VALUE_{_at}": "false"})
