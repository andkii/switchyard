"""Running a project's argv outside the agent's session: its own process group, a clean environment, a timeout and the owner's stop
(`Runner.run_setup` for a `worktree_setup` command, `Runner.run_tests` for the test step: docs/designs/test-step.md T7)."""
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass

from .types import Active


@dataclass
class Ran:
    """How one command ended. `exit_code` is None when it did not start, was stopped or timed out."""
    exit_code: int | None = None
    timed_out: bool = False
    stopped: bool = False
    start_error: str | None = None
    started_at: float = 0.0
    seconds: float = 0.0
    output: bytes = b""             # the last `keep` bytes of what it wrote
    output_bytes: int = 0           # what it wrote in all


def run_argv(argv, cwd, env, timeout_s, active, poll_s, keep=200, both=False):
    """Run `argv` in `cwd` with exactly `env`, in a process group of its own that is killed whole when it ends or is stopped. Its stderr goes to
    a file, not a pipe (a chatty command cannot fill it and stall), and with `both` so does its stdout; the last `keep` bytes are returned."""
    sink = tempfile.TemporaryFile("w+b")
    ran = Ran(started_at=time.time())
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink if both else subprocess.DEVNULL, stderr=sink,
                                env=env, start_new_session=True)
    except OSError as err:
        sink.close()
        ran.start_error = str(err)
        return ran
    active.proc = proc
    began = time.monotonic()
    deadline = began + timeout_s
    while proc.poll() is None:
        if active.stop.is_set():
            ran.stopped = True
            break
        if time.monotonic() > deadline:
            ran.timed_out = True
            break
        time.sleep(poll_s)
    Active.kill_group(proc, active.run_id)
    proc.wait()
    ran.seconds = time.monotonic() - began
    active.proc = None
    size = sink.seek(0, os.SEEK_END)
    sink.seek(max(0, size - keep))
    ran.output, ran.output_bytes = sink.read(), size
    sink.close()
    ran.stopped = ran.stopped or (active.stop.is_set() and not ran.timed_out)         # the owner's stop kills the process itself, so the loop may see it already gone
    if not (ran.stopped or ran.timed_out):
        ran.exit_code = proc.returncode
    return ran
