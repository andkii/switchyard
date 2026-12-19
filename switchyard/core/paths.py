"""Where the package's own files are, in one place, so that moving a module never changes what it reads.

`PACKAGE_DIR` is the `switchyard/` directory; `PACKAGE_PARENT` is the directory that holds it (what `PYTHONPATH` needs for `python3 -m switchyard`).
"""
import os

PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE_PARENT = os.path.dirname(PACKAGE_DIR)
STATIC_DIR = os.path.join(PACKAGE_DIR, "static")
PROMPT_DIR = os.path.join(PACKAGE_DIR, "prompts")
HOOK_TEMPLATES_DIR = os.path.join(PACKAGE_DIR, "hooks")
