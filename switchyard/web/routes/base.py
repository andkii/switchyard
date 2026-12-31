"""What the route parts share: the request handler they all extend, its `server`, and what one part calls on `Handler` or on another part.

Each part derives from `RouteBase`, so a type checker knows `self.server` is a `Server` and `self.send_json` exists in every part.
The method stubs exist for the checker alone; the real methods are in `Handler` and in the part that defines each.
"""
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, Callable

from ...core import logs
from ...runs.store import scrubbed_message

LOG = logs.logger("web")

if TYPE_CHECKING:
    from .. import Server
    from ...agents.assistant import Assistant
    from ...runs.runner import Runner


class RouteBase(BaseHTTPRequestHandler):
    server: "Server"          # pyrefly: ignore[bad-override-mutable-attribute]  (socketserver sets it; the base class declares it as a plain BaseServer)
    query: dict[str, list[str]]
    MAX_FIELD: int
    MAX_ANSWER: int
    MAX_FINDINGS: int
    answered: "list | None"               # set while a confirmed card's handler runs: where its answer goes (`Handler.perform`)
    replayed: dict | None
    after_answer: "Callable[[], None] | None"        # and what that handler leaves to do once the answer is sent
    caller: "Assistant | None"           # the assistant whose session key the request carries
    actor: str                           # "owner", or "assistant" while its permitted action runs

    @property
    def runner(self) -> "Runner":
        """The server's runner, for the routes that are answered with `no_runner()` before they get here when there is none."""
        runner = self.server.runner
        if runner is None:
            raise RuntimeError("this route needs a runner and the server has none")
        return runner

    def failure(self, kind: str, data: dict, *, task: str | None = None, throttle: bool = False) -> None:
        """A route's caught failure: `Store.failure` (a log line and an event, never raises). With no store (setup mode, or runs are not
        configured) the log line is all there is."""
        runner = self.server.runner
        if runner is not None:
            runner.store.failure(kind, data, task=task, throttle=throttle)
        else:
            LOG.error(f"{kind}: {scrubbed_message(kind, data)}", task=task)

    if TYPE_CHECKING:
        def send_json(self, code: int, value: Any) -> None: ...
        def send_body(self, code: int, body: bytes, content_type: str, csp: str = ...) -> None: ...
        def send_fixed_headers(self, content_type: str, csp: str = ...) -> None: ...
        def read_json_body(self, limit: int = ...) -> tuple[Any, tuple[int, str] | None]: ...
        def origin_ok(self) -> bool: ...
        def from_mcp(self) -> bool: ...
        def usage_refusal(self) -> str | None: ...
        def perform(self, route: Any, words: list[str], body: dict) -> tuple[int, dict]: ...
        def no_runner(self) -> tuple[int, dict]: ...
        def owner_body(self) -> "tuple[Runner, dict] | None": ...
        def session(self, match: Callable[[dict], bool]) -> dict | None: ...
        def open_task(self, project: Any, ref: str) -> Any: ...

        @staticmethod
        def plain(text: str, limit: int | None = None, keep_newlines: bool = False) -> str: ...
