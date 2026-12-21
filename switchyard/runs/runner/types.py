"""The two small types of a run in progress, shared by the parts of `Runner`: a refusal at a gate, and the thread and process of a run that is active."""
import os
import signal
import threading


def process_start(pid):
    """The start time of process `pid` in clock ticks since boot (field 22 of /proc/<pid>/stat), or None when there is no such process, it is a
    zombie, or there is no /proc. With the pid it names one process for good: a pid that is given out again starts later (docs/designs/durable-runs.md R8)."""
    try:
        with open(f"/proc/{int(pid)}/stat") as stat:
            text = stat.read()
        rest = text[text.rindex(")") + 2:].split()         # the name in field 2 may hold spaces and brackets: count from its closing bracket
        return None if rest[0] == "Z" else int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


class Refused(Exception):
    def __init__(self, gate, message):
        super().__init__(message)
        self.gate, self.message = gate, message


class Active:
    """The live process of the stage a run is in, and the owner's stop flag."""

    def __init__(self, agent):
        self.agent = agent
        self.proc = None
        self.stop = threading.Event()
        self.killed_for = None             # "wall_clock" or "guard_missing", set by the runner that killed it
        self.tool = None                   # the name of the tool the agent has called and not yet had the result of, from the stream; only the name, kept in memory

    def kill(self):
        proc = self.proc
        if proc and proc.poll() is None:
            self.kill_group(proc)

    @staticmethod
    def kill_group(proc):
        """SIGKILL the stage's whole process group: the agent's own children (a dev server, a watcher) die with it."""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
