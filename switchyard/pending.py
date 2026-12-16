"""Pending actions (design S§9.5): what a model proposes through the MCP server waits here until the owner confirms it on the page.

They live in memory: a restart drops them and the owner asks again. A pending action expires after `TTL_S` seconds unconfirmed."""
import secrets
import threading
import time
from dataclasses import dataclass

TTL_S = 600


@dataclass(frozen=True)
class PendingAction:
    id: str
    tool: str             # McpTool.name
    method: str
    path: str             # the resolved API path
    body: dict
    summary: str          # one line the page shows, built by the server, not by the model
    created_at: float
    expires_at: float


class Pending:
    def __init__(self, clock=time.time, record=None, on_change=None):
        self.clock = clock
        self.record = record or (lambda kind, data: None)        # an event for the audit trail, when there is a store
        self.on_change = on_change or (lambda: None)
        self.items = {}
        self.lock = threading.Lock()

    def prune(self):
        now = self.clock()
        with self.lock:
            gone = [a for a in self.items.values() if a.expires_at <= now]
            for a in gone:
                del self.items[a.id]
        for a in gone:
            self.record("action_expired", {"id": a.id, "tool": a.tool})
        return bool(gone)

    def propose(self, tool, method, path, body, summary):
        now = self.clock()
        action = PendingAction(secrets.token_urlsafe(8), tool, method, path, body, summary, now, now + TTL_S)
        with self.lock:
            self.items[action.id] = action
        self.record("action_proposed", {"id": action.id, "tool": tool, "path": path, "summary": summary})
        self.on_change()
        return action

    def take(self, action_id):
        """Remove and return the action when it exists and has not expired, else None."""
        self.prune()
        with self.lock:
            return self.items.pop(action_id, None)

    def listing(self):
        """For `/api/state`: what the page shows. The body is left out; the summary is what the owner confirms."""
        self.prune()
        with self.lock:
            return [{"id": a.id, "tool": a.tool, "summary": a.summary, "created_at": a.created_at, "expires_at": a.expires_at}
                    for a in sorted(self.items.values(), key=lambda a: a.created_at)]
