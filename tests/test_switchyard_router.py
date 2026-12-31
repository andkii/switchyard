"""Tests for switchyard/web/router.py: the route table is consistent with `Handler`, and a path reaches the route it names."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from switchyard import web
from switchyard.agents import mcp
from switchyard.web import router


class Table(unittest.TestCase):
    def test_every_route_names_a_handler_method(self):
        for entry in router.ROUTES:
            with self.subTest(route=f"{entry.method} {entry.pattern.pattern}"):
                self.assertTrue(callable(getattr(web.Handler, entry.handler, None)), entry.handler)

    def test_every_proposal_names_handler_methods_and_an_action_tool_of_its_own_path(self):
        tools = {t.name: t for t in mcp.TOOLS if t.action}
        named = []
        for entry in router.ROUTES:
            for verb, proposal in entry.proposals.items():
                with self.subTest(tool=proposal.tool):
                    self.assertEqual(proposal.may is None, proposal.target is None)       # a permission needs a target to judge
                    for method in (proposal.check, proposal.summary, proposal.pin, proposal.target, proposal.unless):
                        self.assertTrue(method is None or callable(getattr(web.Handler, method, None)), method)
                    path = re.sub(r"\{[a-z_]+\}", "x", tools[proposal.tool].path)
                    found, segments = router.find("POST", path)
                    self.assertEqual((found, found.proposal(segments)[0]), (entry, proposal))
                    named.append(proposal.tool)
        self.assertEqual(sorted(named), sorted(tools))          # every action tool has its one proposal

    def test_a_method_and_path_are_in_the_table_once(self):
        seen = [(entry.method, entry.pattern.pattern) for entry in router.ROUTES]
        self.assertEqual(len(seen), len(set(seen)))

    def test_every_design_action_has_a_call_and_the_other_way_round(self):
        self.assertEqual(set(router.DESIGN_ACTIONS.split("|")), set(web.Handler.DESIGN_CALLS))

    def test_a_path_reaches_its_route_with_its_segments(self):
        for method, path, handler, segments in (
                ("GET", "/api/state", "show_state", ()),
                ("GET", "/api/tasks/p/L-1", "task_detail", ("p", "L-1")),
                ("GET", "/api/tasks/p/L-1/view", "task_view", ("p", "L-1")),
                ("GET", "/api/sessions/abc/term", "terminal", ("abc",)),
                ("POST", "/api/tasks/p/L-1/approve", "task_decision", ("p", "L-1", "approve")),
                ("POST", "/api/workflows", "workflow_start", ()),
                ("POST", "/api/workflows/w1/run_child", "workflow_action", ("w1", "run_child")),
                ("POST", "/api/credentials/NAME/clear", "clear_credential", ("NAME",)),
                ("POST", "/api/layout/reset", "reset_layout", ())):
            with self.subTest(route=f"{method} {path}"):
                found, got = router.find(method, path)
                self.assertEqual((found.handler, got), (handler, segments))

    def test_a_path_that_names_nothing_is_not_a_route(self):
        for method, path in (("GET", "/api/nothing"), ("POST", "/api/state"), ("GET", "/api/tasks/p"),
                             ("POST", "/api/workflows/w1/explode"), ("GET", "/api/runs/a/b"), ("POST", "/api/tasks/p/L-1/approve/extra")):
            with self.subTest(route=f"{method} {path}"):
                self.assertIsNone(router.find(method, path)[0])

    def test_only_the_terminal_and_the_login_take_no_token_header(self):
        self.assertEqual(sorted(entry.handler for entry in router.ROUTES if not entry.token), ["login", "terminal"])


if __name__ == "__main__":
    unittest.main()
