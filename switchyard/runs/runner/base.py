"""What the parts of `Runner` share: the attributes `Runner.__init__` sets and the methods that one part calls on another.

Every part (gates, finish, views, owner, recovery) derives from `RunnerBase`, so a type checker knows that `self.store` is a `Store`
in each of them. The attributes are declarations only (no value, so nothing runs); the method stubs exist for the checker alone and
the real methods are in `Runner` and in the parts that define them. The exception is `config` and `projects`, which are real here: a
save of the settings replaces them while runs are going, and each thread of a run reads the ones it started with (S§6.1).
"""
import contextlib
import dataclasses
import functools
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


def one_config(method):
    """A method that starts a run reads one config from its first gate to the claim, the newest there is (also when a run's thread calls it)."""
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.pinned():
            return method(self, *args, **kwargs)
    return wrapped


class RunnerBase:
    _config: Config
    _projects: dict[str, Project]
    pins: threading.local                # per thread: `held`, (config, projects) of the run this thread works on

    @property
    def config(self) -> Config:
        held = getattr(self.pins, "held", None)
        if held is None:
            return self._config
        return dataclasses.replace(held[0], usage=self._config.usage)         # the usage gate's settings are live for every run

    @config.setter
    def config(self, value: Config) -> None:
        self._config = value

    @property
    def projects(self) -> dict[str, Project]:
        held = getattr(self.pins, "held", None)
        return self._projects if held is None else held[1]

    @projects.setter
    def projects(self, value: dict[str, Project]) -> None:
        self._projects = value

    @contextlib.contextmanager
    def pinned(self, config: Config | None = None):
        """While in the block, this thread reads `config` (the newest when None), whatever is saved meanwhile."""
        before = getattr(self.pins, "held", None)
        with self.lock:                        # `reconfigure` swaps the two under it: never the config of one save with the projects of another
            newest, projects = self._config, self._projects
        config = config or newest
        self.pins.held = (config, projects if config is newest else {p.id: p for p in config.projects})
        try:
            yield
        finally:
            self.pins.held = before

    store: Store
    collector: Collector | None
    gh: str
    clock: Callable[[], float]
    marker_current: Callable[[], Any]
    active: dict[str, Active]            # run id -> Active
    threads: dict[str, threading.Thread]
    lock: threading.RLock
    start_lock: threading.Lock           # taken before `lock`, never while holding it
    worktree_lock: threading.Lock        # taken before `lock`, never while holding it
    marking: set[tuple[str, str]]        # (project, task) being marked done
    hold: Callable[[], str | None] | None
    runs_cache: tuple[int, float, list[dict], dict | None] | None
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
        def open_items(self, pipeline: Any, stages: list) -> list[str]: ...
        def open_design_change(self, pipeline: Any, stages: list) -> str: ...
        def waiting_run(self, run_id: str) -> dict | None: ...
        def stranded_claim(self, run: dict) -> str | None: ...
        def send_back_of(self, run: dict) -> dict: ...
        def gate_send_back_known(self, run: dict) -> str | None: ...
        def configured(self, run: dict, config: Config | None = None) -> tuple[Project, Task, Any]: ...
        def context(self, run: dict, config: Config | None = None) -> tuple[Project, Task, Any]: ...
        def finish(self, run: dict, project: Project, task: Task, pipeline: Any, outcome: str, summary: Any) -> None: ...
        @staticmethod
        def session_running(path: str, session_id: str) -> bool: ...
        def trigger_of(self, run_id: str) -> Any: ...
        def merged_run(self, runs: list[dict], merges: dict[str, set[str | None]], left_out: set[str]) -> dict | None: ...
        def merges(self, events: list[dict] | None = None) -> dict[str, set[str | None]]: ...
        def left_out_ids(self, events: list[dict], merges: dict[str, set[str | None]]) -> set[str]: ...
        def runs_by_task(self) -> dict[tuple[str, str], list[dict]]: ...
        def limit_wait(self, run_id: str, stage: dict | None) -> dict | None: ...
        def tests_unverified(self, run_id: str, project: Project, pipeline: Any) -> dict | None: ...
