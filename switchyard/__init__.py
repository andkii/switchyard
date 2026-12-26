"""Switchyard: parallel agent runs from tracker to pull request, with a web dashboard.

Design: docs/designs/switchyard.md. Standard library only.
"""
import os

# A replace ref (git-replace(1)) makes git show one object in place of another, while a push still sends the real one, and the shell of a stage can
# write `.git/refs/replace`: no git that Switchyard runs, or that `gh` runs for it, reads them (design section 10). Set here, for every child process.
os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
