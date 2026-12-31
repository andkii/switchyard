"""What the assistant's background session is started with: its argument list, its MCP config and its deny rules (assistant.md
3.2, 3.4). Nothing here starts a process.
"""
import hashlib
import json
import os
import sys
from dataclasses import dataclass

from . import grants
from ..core import credentials, logs
from ..core.paths import PACKAGE_PARENT, PROMPT_DIR

LOG = logs.logger("web")
PROMPT_FILE = os.path.join(PROMPT_DIR, "assistant.md")
NAME = "switchyard-assistant"
TOOLS = "Read,Glob,Grep,Edit,Write"
MCP_TOOLS = "mcp__switchyard__*"
DIRECTORY = "assistant"                       # <state_dir>/assistant: the session's empty working directory
MCP_FILE = "assistant-mcp.json"               # both files are in state_dir, outside the working directory
SETTINGS_FILE = "assistant-settings-{}.json"   # named by its content: a later start cannot change the rules an argv points at
SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "*credentials*.json")      # no Read in any grant
NO_WRITE_DIRS = (".git", ".claude", ".githooks", ".github/workflows")          # no Edit or Write in any grant


@dataclass(frozen=True)
class Launch:
    argv: tuple[str, ...]
    cwd: str
    left_out: tuple[tuple[str, str], ...]     # (granted path, why it is not in argv)


def mcp_config(config_path):
    """The one MCP server. It reads the URL and token from the endpoint file, so no token is here. PYTHONPATH: the package is
    found from the empty working directory, installed or not. `-P`: the working directory, where the assistant may be allowed
    to write, is not searched for modules."""
    return {"mcpServers": {"switchyard": {"command": sys.executable,
                                          "args": ["-P", "-m", "switchyard", "mcp", "--config", os.path.abspath(config_path)],
                                          "env": {"PYTHONPATH": PACKAGE_PARENT}}}}


def deny_rules(folders):
    """The `permissions.deny` rules for the granted folders, in the syntax of `core.enforce.deny_rules`: `//` marks an absolute
    path. `**/` also matches no directory at all (gitignore(5)), so the top of a grant is covered. A grant that is itself inside
    one of NO_WRITE_DIRS takes no write at all. A grant that ends with the first part of one (`.github`) holds the rest at its
    top. `.git` is also denied as a file: a linked worktree or a submodule names its git directory in one."""
    rules = []
    for folder in folders:
        root = folder.rstrip("/")
        rules += [f"Read(/{root}/**/{name})" for name in SECRET_FILES]
        if any(f"/{name}/" in f"{root}/" for name in NO_WRITE_DIRS):
            targets = [f"{root}/**"]
        else:
            targets = [f"{root}/**/{name}/**" for name in NO_WRITE_DIRS]
            targets.append(f"{root}/**/.git")
            for parts in (name.split("/") for name in NO_WRITE_DIRS):
                targets += [f"{root}/{'/'.join(parts[i:])}/**" for i in range(1, len(parts))
                            if root.endswith("/" + "/".join(parts[:i]))]
        rules += [f"{tool}(/{target})" for target in targets for tool in ("Edit", "Write")]
    return rules


def usable(state_dir, config_path):
    """(the granted folders that can be passed on, the others with why). Each is checked again as when it was granted: since
    then it may be gone, or be a symbolic link to somewhere else."""
    folders, left_out = [], []
    for grant in grants.read(state_dir):
        try:
            if grants.resolve(grant.path, state_dir, config_path) != grant.path:
                raise grants.GrantError(f"{grant.path} now leads elsewhere: remove the grant and add the folder again")
        except grants.GrantError as err:
            LOG.warn(f"assistant: a granted folder is left out: {err}")
            left_out.append((grant.path, str(err)))
        else:
            folders.append(grant.path)
    return folders, left_out


def build(claude_command, state_dir, config_path):
    """Write the MCP config and the settings (0600) and the working directory, and return the Launch."""
    with grants.locked(state_dir):
        folders, left_out = usable(state_dir, config_path)
        settings = {"permissions": {"deny": deny_rules(folders)}}
        settings_file = SETTINGS_FILE.format(hashlib.sha256(json.dumps(settings).encode()).hexdigest()[:16])
        credentials.write_private(state_dir, MCP_FILE, mcp_config(config_path))
        credentials.write_private(state_dir, settings_file, settings)
    cwd = os.path.join(state_dir, DIRECTORY)
    os.makedirs(cwd, mode=0o700, exist_ok=True)
    with open(PROMPT_FILE, encoding="utf-8") as f:
        system_prompt = f.read()
    argv = [claude_command, "--bg", "--restricted", "--permission-mode", "manual", "--tools", TOOLS,
            "--strict-mcp-config", "--mcp-config", os.path.join(state_dir, MCP_FILE), "--allowedTools", MCP_TOOLS]
    for folder in folders:
        argv += ["--add-dir", folder]
    argv += ["--settings", os.path.join(state_dir, settings_file), "--append-system-prompt", system_prompt, "--name", NAME]
    return Launch(argv=tuple(argv), cwd=cwd, left_out=tuple(left_out))
