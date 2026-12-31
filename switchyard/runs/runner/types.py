"""The two small types of a run in progress, shared by the parts of `Runner`: a refusal at a gate, and the thread and process of a run that is active."""
import os
import signal
import threading

from ...core import logs

LOG = logs.logger("runner")


def process_start(pid):
    """The start time of process `pid` in clock ticks since boot (field 22 of /proc/<pid>/stat), or None when there is no such process, it is a
    zombie, it is
    dead and being reaped (state X or x, proc_pid_stat(5); a zombie passes through it), or there is no /proc. With the pid it names one process for good: a pid that is given out again starts later (docs/designs/durable-runs.md R8)."""
    try:
        with open(f"/proc/{int(pid)}/stat") as stat:
            text = stat.read()
        rest = text[text.rindex(")") + 2:].split()         # the name in field 2 may hold spaces and brackets: count from its closing bracket
        return None if rest[0] in ("Z", "X", "x") else int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def descendants(pid):
    """(pid, start time) of every process below `pid` in the process tree (Linux, /proc), found before `pid` is killed: a process the agent's Bash tool
    started is in a session of its own, so the kill of the stage's process group does not reach it (measured, docs/unverified.md). Empty without /proc."""
    parents = {}
    try:
        names = [n for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return []
    for name in names:
        try:
            with open(f"/proc/{name}/stat") as stat:
                text = stat.read()
            parents[int(name)] = int(text[text.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    found, frontier = [], [int(pid)]
    while frontier:
        parent = frontier.pop()
        for child, ppid in parents.items():
            if ppid == parent and child not in (p for p, _ in found):
                started = process_start(child)
                if started is not None:
                    found.append((child, started))
                    frontier.append(child)
    return found


def kill_descendants(found):
    """SIGKILL what `descendants` found that is still the same process (a pid given out again started later)."""
    for pid, started in found:
        if process_start(pid) == started:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


class Refused(Exception):
    def __init__(self, gate, message, key=None, changes=None):
        super().__init__(message)
        self.gate, self.message = gate, message
        self.key = key                     # the task's key, set by a gate that refuses after the tracker read (observability.md 4.2)
        self.changes = changes             # the uncommitted paths that refused a send-back (docs/designs/send-back.md B7)


class Active:
    """The live process of the stage a run is in, and the owner's stop flag."""

    def __init__(self, agent, run_id=None, config=None):
        self.agent = agent
        self.config = config               # the config the run was claimed with, which its thread reads (S§6.1)
        self.run_id = run_id               # the run its process belongs to, for the log
        self.proc = None
        self.stop = threading.Event()
        self.closed = False                # the server's orderly stop set `stop`, not the owner: a stage that waits at the usage gate is left for the next start
        self.at_gate = False               # its stage waits at the usage gate (set under `Runner.start_lock`): it has a `queued` row and no process
        self.telling = threading.Lock()    # held while its ticket is told of a wait and the telling is marked (`Runner.tell_limit_wait`)
        self.killed_for = None             # "wall_clock" or "guard_missing", set by the runner that killed it
        self.tool = None                   # the name of the tool the agent has called and not yet had the result of, from the stream; only the name, kept in memory
        self.tokens = None                 # (input, cache write, cache read) of the messages of the stage so far, from the stream; counts only, kept in memory (SWYD-35)

    def kill(self):
        proc = self.proc
        if proc and proc.poll() is None:
            self.kill_group(proc, self.run_id)

    @staticmethod
    def kill_group(proc, run=None):
        """SIGKILL the stage's whole process group, and the processes below it that are not in the group (a tool's own session): the agent's own
        children (a dev server, a watcher) die with it."""
        below = descendants(proc.pid)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError as err:             # the process had already exited
            LOG.info(f"process group {proc.pid} was not killed: {err}", run=run)
        kill_descendants(below)
