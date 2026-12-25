"""What the parts of `Runner` share: the attributes `Runner.__init__` sets and the methods that one part calls on another.

Every part (gates, finish, views, owner, recovery) derives from `RunnerBase`, so a type checker knows that `self.store` is a `Store`
in each of them. The attributes are declarations only (no value, so nothing runs); the method stubs exist for the checker alone and
the real methods are in `Runner` and in the parts that define them.
"""
import threading
from typing import TYPE_CHECKING, Any, Callable

from ..approvals import Approvals
from ..collector import Collector
from ...configuration.config import Config
from ...core.model import Project, Task
from ..proposals import Proposals
from ..store import Store
from ..workflow import Workflows
from .types import Active


class RunnerBase:
    config: Config
    store: Store
    collector: Collector | None
    gh: str
    clock: Callable[[], float]
    marker_current: Callable[[], Any]
    projects: dict[str, Project]
    active: dict[str, Active]            # run id -> Active
    threads: dict[str, threading.Thread]
    lock: threading.RLock
    start_lock: threading.Lock           # taken before `lock`, never while holding it
    worktree_lock: threading.Lock        # taken before `lock`, never while holding it
    marking: set[tuple[str, str]]        # (project, task) being marked done
    hold: Callable[[], str | None] | None
    runs_cache: tuple[int, float, list[dict]] | None
    restarting: bool
    poll_s: float
    approvals: Approvals
    workflows: Workflows
    proposals: Proposals

    if TYPE_CHECKING:
        def event(self, kind: str, data: Any, run_id: str | None = None, *, task: str | None = None) -> None: ...
        def tracker_command(self, project: Project) -> Any: ...
        def tracker_step(self, project: Project, run_id: str, what: str, fn: Callable[..., Any], *args: Any) -> bool: ...
        def set_state(self, project: Project, run_id: str, name: str | None, ref: str, which: str) -> bool: ...
        def spec_of(self, pipeline: Any, row: dict) -> Any: ...
        def end_stage(self, run: dict, pipeline: Any, spec: Any, seq: int, name: str, read: Any, code: int, active: Active, exit_code: int | None) -> tuple[str, str]: ...
        def execute(self, run: dict, project: Project, task: Task, pipeline: Any, ending: Any = None) -> None: ...
        def verdict_row(self, pipeline: Any, stages: list) -> tuple[dict, Any] | None: ...
        def last_verdict(self, pipeline: Any, stages: list) -> Any: ...
        def waiting_run(self, run_id: str) -> dict | None: ...
        def send_back_of(self, run: dict) -> dict: ...
        def gate_send_back_run(self, run: dict) -> None: ...
        def context(self, run: dict, config: Config | None = None) -> tuple[Project, Task, Any]: ...
        def finish(self, run: dict, project: Project, task: Task, pipeline: Any, outcome: str, summary: Any) -> None: ...
        @staticmethod
        def session_running(path: str, session_id: str) -> bool: ...
        def trigger_of(self, run_id: str) -> Any: ...
        def limit_wait(self, run_id: str, stage: dict | None) -> dict | None: ...
        def tests_unverified(self, run_id: str, project: Project, pipeline: Any) -> dict | None: ...
