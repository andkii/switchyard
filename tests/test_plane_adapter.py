"""Tests for the Plane tracker adapter (switchyard/adapters/plane.py), without network.

The live check against a Plane project is recorded in docs/research/agent-orchestrators.md (P0).
Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

ADAPTERS = os.path.join(os.path.dirname(__file__), "..", "switchyard", "adapters")
sys.path.insert(0, ADAPTERS)

import plane  # noqa: E402

CTX = {
    "base": "https://plane.example", "workspace": "ws", "project": "p1", "identifier": "EX",
    "states": {"s-todo": {"name": "Todo", "group": "unstarted"},
               "s-prog": {"name": "In Progress", "group": "started"},
               "s-rev": {"name": "Blocked/In Review", "group": "started"},
               "s-done": {"name": "Done", "group": "completed"}},
    "labels": {"l-ready": "agent-ready", "l-inv": "kind:investigate", "l-bug": "bug"},
}
DESC = ("<h2>Brief</h2><p>Add a hello file.</p><h2>Acceptance criteria</h2>"
        "<ol><li>AC1 hello.txt exists.</li><li>AC2 It contains &quot;hello&quot;.</li></ol>")


def item(seq, state, labels, desc=DESC, **more):
    return dict({"id": f"id-{seq}", "sequence_id": seq, "name": f"Task {seq}", "state": state,
                 "labels": labels, "description_html": desc}, **more)


PROJECT = "acf81054-f4ef-42a4-a5f8-4cb9cda8362b"
ENV = {"PLANE_API_KEY": "k", "PLANE_BASE_URL": "https://plane.example", "PLANE_WORKSPACE_SLUG": "ws"}


def plane_states(order=None):
    """The `/states/` results for CTX, in the given id order, each with Plane's `sequence`."""
    ids = order or list(CTX["states"])
    return [{"id": k, "name": CTX["states"][k]["name"], "group": CTX["states"][k]["group"], "sequence": 15000 + 10000 * i}
            for i, k in enumerate(ids)]


def handle_with(items, req, states=None, env=ENV, calls=None):
    """plane.handle(req) against a synthetic Plane (the shape of the REST v1 list pages); `calls` collects (method, path, body)."""
    def call(self_, method, path, body=None):
        if calls is not None:
            calls.append((method, path[len(self_.root):], body))
        results = {"/": {"identifier": "EX"}, "/states/": states or plane_states(),
                   "/labels/": [{"id": k, "name": v} for k, v in CTX["labels"].items()],
                   "/work-items/": items}
        key = path[len(self_.root):].split("?")[0]
        if key == "/":
            return results["/"]
        if method == "POST" and key == "/work-items/":
            return {"id": "new-id", "sequence_id": 9}
        if method != "GET":
            return {}
        if key.startswith("/work-items/") and key != "/work-items/":          # one work item, by id
            return next(i for i in items if i["id"] == key.split("/")[2])
        return {"results": results[key], "next_page_results": False}

    saved_env, saved_call = dict(os.environ), plane.Plane.call
    os.environ.update(env)
    plane.Plane.call = call
    try:
        return plane.handle(req)
    finally:
        plane.Plane.call = saved_call
        os.environ.clear()
        os.environ.update(saved_env)


class SplitDescription(unittest.TestCase):
    def test_criteria_under_heading_brief_elsewhere(self):
        brief, criteria = plane.split_description(DESC)
        self.assertEqual(criteria, ("AC1 hello.txt exists.", 'AC2 It contains "hello".'))
        self.assertEqual(brief, "Brief\nAdd a hello file.")

    def test_no_heading_means_no_criteria(self):
        self.assertEqual(plane.split_description("<p>Just text</p><ul><li>a</li></ul>"), ("Just text\na", ()))

    def test_empty(self):
        self.assertEqual(plane.split_description(None), ("", ()))

    def test_inline_formatting_stays_on_one_line(self):
        brief, _ = plane.split_description("<p>Run <strong>make test</strong> before <code>merge</code>.</p>")
        self.assertEqual(brief, "Run make test before merge.")

    def test_nested_list_item_is_one_criterion(self):
        _, criteria = plane.split_description(
            "<h2>Acceptance criteria</h2><ul><li>AC1 API returns 200<ul><li>for GET</li></ul></li><li>AC2 x</li></ul>")
        self.assertEqual(criteria, ("AC1 API returns 200 for GET", "AC2 x"))

    def test_heading_variants_and_paragraph_criteria(self):
        for heading in ("Acceptance criteria:", "ACCEPTANCE CRITERIA", "Acceptance criteria (v2)"):
            _, criteria = plane.split_description(f"<h3>{heading}</h3><p>AC1 one</p><p>AC2 two</p>")
            self.assertEqual(criteria, ("AC1 one", "AC2 two"), heading)

    def test_text_after_criteria_heading_switches_back(self):
        brief, criteria = plane.split_description(
            "<h2>Acceptance criteria</h2><ol><li>AC1</li></ol><h2>Notes</h2><p>later</p>")
        self.assertEqual((brief, criteria), ("Notes\nlater", ("AC1",)))


class ToTask(unittest.TestCase):
    def test_fields(self):
        task = plane.to_task(item(7, "s-todo", ["l-ready", "l-inv"]), CTX)
        self.assertEqual((task["ref"], task["key"], task["state"], task["kind"], task["plan_approved"]),
                         ("id-7", "EX-7", "Todo", "investigate", True))
        self.assertEqual(task["url"], "")

    def test_two_kind_labels_name_no_pipeline(self):
        ctx = dict(CTX, labels=dict(CTX["labels"], **{"l-res": "kind:research"}))
        task = plane.to_task(item(9, "s-todo", ["l-ready", "l-inv", "l-res"]), ctx)
        self.assertEqual(task["kind"], "investigate,research")

    def test_no_label_not_approved_no_kind(self):
        task = plane.to_task(item(8, "s-todo", ["l-bug"]), CTX)
        self.assertEqual((task["kind"], task["plan_approved"]), (None, False))


class OfCategories(unittest.TestCase):
    ITEMS = [item(1, "s-todo", ["l-ready"]), item(2, "s-todo", []), item(3, "s-prog", ["l-ready"]),
             item(4, "s-rev", ["l-ready"]), item(5, "s-done", ["l-ready"])]

    def keys(self, categories, limit=None, items=None):
        return [t["key"] for t in plane.of_categories(items or self.ITEMS, categories, CTX, limit)]

    def test_by_state_category(self):
        self.assertEqual(self.keys(["unstarted"]), ["EX-1", "EX-2"])
        self.assertEqual(self.keys(["started"]), ["EX-3", "EX-4"])
        self.assertEqual(self.keys(["completed"]), ["EX-5"])
        self.assertEqual(self.keys(["cancelled"]), [])
        self.assertEqual(self.keys(["unstarted", "started"]), ["EX-1", "EX-2", "EX-3", "EX-4"])

    def test_each_task_carries_its_state_and_category(self):
        tasks = plane.of_categories(self.ITEMS, ["started"], CTX)
        self.assertEqual([(t["state"], t["category"]) for t in tasks],
                         [("In Progress", "started"), ("Blocked/In Review", "started")])

    def test_limit_keeps_the_newest_by_update_time(self):
        items = [item(1, "s-done", [], updated_at="2026-01-01T00:00:00Z"), item(2, "s-done", [], updated_at="2026-03-01T00:00:00Z"),
                 item(3, "s-done", [], updated_at="2026-02-01T00:00:00Z"), item(4, "s-todo", [], updated_at="2026-04-01T00:00:00Z")]
        self.assertEqual(self.keys(["completed"], limit=2, items=items), ["EX-2", "EX-3"])


class States(unittest.TestCase):
    """`states` and `list` against a synthetic `/states/` response in the shape the adapter reads (REST v1 list page
    with `sequence`). That the real response carries `sequence` is not verified (design workflow.md section 9)."""

    def test_states_in_sequence_order_with_category(self):
        out = handle_with([], {"op": "states", "project": PROJECT},
                          states=plane_states(["s-done", "s-prog", "s-todo", "s-rev"]))
        self.assertEqual(out["states"], [{"name": "Done", "category": "completed"}, {"name": "In Progress", "category": "started"},
                                         {"name": "Todo", "category": "unstarted"}, {"name": "Blocked/In Review", "category": "started"}])

    def test_sequence_decides_not_the_order_received(self):
        states = list(reversed(plane_states()))
        out = handle_with([], {"op": "states", "project": PROJECT}, states=states)
        self.assertEqual([s["name"] for s in out["states"]], ["Todo", "In Progress", "Blocked/In Review", "Done"])

    def test_a_group_outside_the_five_fails(self):
        states = plane_states() + [{"id": "s-x", "name": "Odd", "group": "triage", "sequence": 99999}]
        with self.assertRaisesRegex(RuntimeError, "triage"):
            handle_with([], {"op": "states", "project": PROJECT}, states=states)

    def test_list_returns_the_asked_categories_and_the_states(self):
        items = [item(1, "s-todo", ["l-ready"]), item(2, "s-prog", []), item(3, "s-done", [])]
        out = handle_with(items, {"op": "list", "project": PROJECT, "categories": ["unstarted", "started"]})
        self.assertEqual([(t["key"], t["category"]) for t in out["tasks"]], [("EX-1", "unstarted"), ("EX-2", "started")])
        self.assertEqual([s["name"] for s in out["states"]], ["Todo", "In Progress", "Blocked/In Review", "Done"])

    def test_list_limit(self):
        items = [item(n, "s-done", [], updated_at=f"2026-01-0{n}T00:00:00Z") for n in (1, 2, 3)]
        out = handle_with(items, {"op": "list", "project": PROJECT, "categories": ["completed"], "limit": 2})
        self.assertEqual([t["key"] for t in out["tasks"]], ["EX-3", "EX-2"])

    def test_a_state_without_sequence_fails(self):
        states = [dict(s) for s in plane_states()]
        del states[0]["sequence"]
        with self.assertRaisesRegex(RuntimeError, "no sequence"):
            handle_with([], {"op": "states", "project": PROJECT}, states=states)

    def test_limit_without_updated_at_fails(self):
        with self.assertRaisesRegex(RuntimeError, "updated_at"):
            handle_with([item(1, "s-done", [])], {"op": "list", "project": PROJECT, "categories": ["completed"], "limit": 5})

    def test_fetch_and_list_children_name_the_parent_too(self):
        parent = "303ffb0e-10a8-46e4-95ea-889467fc1b77"
        child = item(2, "s-todo", [], parent=parent)
        out = handle_with([child], {"op": "list_children", "project": PROJECT, "ref": parent})
        self.assertEqual([t["parent_ref"] for t in out["tasks"]], [parent])
        self.assertEqual(plane.to_task(child, CTX)["parent_ref"], parent)

    def test_a_task_names_its_parent(self):
        items = [item(1, "s-todo", [], parent="pp"), item(2, "s-todo", [], parent=None), item(3, "s-todo", [])]
        out = handle_with(items, {"op": "list", "project": PROJECT, "categories": ["unstarted"]})
        self.assertEqual([t["parent_ref"] for t in out["tasks"]], ["pp", None, None])


class SetState(unittest.TestCase):
    def send(self, state, calls):
        return handle_with([], {"op": "set_state", "project": PROJECT, "ref": PROJECT, "state": state}, calls=calls)

    def test_sets_a_state_by_name(self):
        calls = []
        self.send("In Progress", calls)
        self.assertEqual([c for c in calls if c[0] == "PATCH"], [("PATCH", f"/work-items/{PROJECT}/", {"state": "s-prog"})])

    def test_a_name_not_in_the_project_is_refused(self):
        for name in ("Doing", "in_progress", "ready"):
            calls = []
            with self.assertRaisesRegex(plane.Refused, "found 0"):
                self.send(name, calls)
            self.assertEqual([c for c in calls if c[0] == "PATCH"], [], name)

    def test_completed_and_cancelled_states_are_refused(self):
        states = plane_states() + [{"id": "s-can", "name": "Cancelled", "group": "cancelled", "sequence": 99999}]
        for name in ("Done", "Cancelled"):
            calls = []
            with self.assertRaisesRegex(plane.Refused, "never closes"):
                handle_with([], {"op": "set_state", "project": PROJECT, "ref": PROJECT, "state": name}, states=states, calls=calls)
            self.assertEqual([c for c in calls if c[0] == "PATCH"], [], name)

    def test_a_closed_state_is_sent_only_with_allow_closed_true(self):
        for flag, sent in ((True, True), ("yes", False), (1, False), (None, False)):
            calls = []
            request = {"op": "set_state", "project": PROJECT, "ref": PROJECT, "state": "Done"}
            if flag is not None:
                request["allow_closed"] = flag
            try:
                handle_with([], request, calls=calls)
            except plane.Refused:
                pass
            self.assertEqual(bool([c for c in calls if c[0] == "PATCH"]), sent, flag)

    def test_the_old_state_environment_variables_are_not_ignored(self):
        for name, key in (("SWYD_PLANE_STATE_IN_PROGRESS", "state_in_progress"), ("SWYD_PLANE_STATE_IN_REVIEW", "state_in_review")):
            with self.assertRaisesRegex(RuntimeError, key):
                handle_with([], {"op": "states", "project": PROJECT}, env=dict(ENV, **{name: "In Progress"}))

    def test_the_old_variable_exits_non_zero_naming_the_new_key(self):
        env = {"PATH": os.environ["PATH"], "PLANE_API_KEY": "k", "PLANE_BASE_URL": "http://127.0.0.1:9",
               "PLANE_WORKSPACE_SLUG": "ws", "SWYD_PLANE_STATE_IN_PROGRESS": "In Progress"}
        proc = subprocess.run([sys.executable, "-I", os.path.join(ADAPTERS, "plane.py")],
                              input=json.dumps({"op": "states", "project": PROJECT}), capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("state_in_progress", proc.stderr)


class Refusals(unittest.TestCase):
    def run_adapter(self, req):
        env = {"PATH": os.environ["PATH"]}       # no Plane credentials: refusals must not reach the network
        return subprocess.run([sys.executable, "-I", os.path.join(ADAPTERS, "plane.py")],
                              input=json.dumps(req), capture_output=True, text=True, env=env)

    def test_set_state_done_refused(self):
        for state in ("done", "Done", "closed", "ready", None):
            proc = self.run_adapter({"op": "set_state", "project": "p1", "ref": "id-1", "state": state})
            self.assertEqual(proc.returncode, 2, state)
            self.assertIn("refused", proc.stderr)

    def test_unknown_op_refused(self):
        self.assertEqual(self.run_adapter({"op": "delete", "project": "p1"}).returncode, 2)

    def test_malformed_requests_refused(self):
        project = "acf81054-f4ef-42a4-a5f8-4cb9cda8362b"
        cases = [
            ["not", "an", "object"],
            {"op": "list", "project": project, "state": "ready"},
            {"op": "list", "project": project, "states": ["ready"]},
            {"op": "list", "project": project, "categories": []},
            {"op": "list", "project": project, "categories": ["ready"]},
            {"op": "list", "project": project, "categories": "started"},
            {"op": "list", "project": project, "categories": ["started"], "limit": 0},
            {"op": "list", "project": project, "categories": ["started"], "limit": True},
            {"op": "states", "project": "../members"},
            {"op": "fetch", "project": "../members", "ref": project},
            {"op": "set_state", "project": project, "ref": "../../members/x", "state": "in_progress"},
            {"op": "comment", "project": project, "ref": project, "body": None},
            {"op": "list_children", "project": project, "ref": "../x"},
            {"op": "list_children", "project": "../members", "ref": project},
        ]
        for req in cases:
            proc = self.run_adapter(req)
            self.assertEqual(proc.returncode, 2, req)
            self.assertNotIn("Traceback", proc.stderr)

    def test_unreachable_host_fails_cleanly(self):
        env = {"PATH": os.environ["PATH"], "PLANE_API_KEY": "secret-test-key",
               "PLANE_BASE_URL": "http://127.0.0.1:9", "PLANE_WORKSPACE_SLUG": "ws"}
        req = {"op": "fetch", "project": "acf81054-f4ef-42a4-a5f8-4cb9cda8362b",
               "ref": "303ffb0e-10a8-46e4-95ea-889467fc1b77"}
        proc = subprocess.run([sys.executable, "-I", os.path.join(ADAPTERS, "plane.py")],
                              input=json.dumps(req), capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("plane adapter: failed", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("secret-test-key", proc.stdout + proc.stderr)


class ListChildren(unittest.TestCase):
    """list_children against a synthetic response in the shape the adapter reads (REST v1 list pages). That real
    v1 items carry `parent` is not verified (design workflow.md section 9)."""
    PROJECT = "acf81054-f4ef-42a4-a5f8-4cb9cda8362b"
    PARENT = "303ffb0e-10a8-46e4-95ea-889467fc1b77"

    def test_only_items_whose_parent_is_the_task(self):
        items = [dict(item(2, "s-todo", []), parent=self.PARENT), dict(item(3, "s-prog", []), parent="other"),
                 dict(item(4, "s-done", []), parent=None), item(5, "s-todo", []),
                 dict(item(6, "s-prog", ["l-ready"]), parent=self.PARENT)]

        out = handle_with(items, {"op": "list_children", "project": self.PROJECT, "ref": self.PARENT})
        self.assertEqual([t["key"] for t in out["tasks"]], ["EX-2", "EX-6"])
        self.assertEqual(out["tasks"][1]["plan_approved"], True)


class Transport(unittest.TestCase):
    """The adapter's reads are made at the same time and over kept-open connections (a call is at least 0.55 s
    away from the real Plane; sequential calls with a new handshake each made a task view take about 10 s)."""
    PROJECT = "acf81054-f4ef-42a4-a5f8-4cb9cda8362b"
    DELAY = 0.3

    def setUp(self):
        import http.server
        import threading
        import time
        outer = self
        self.requests, self.connections = [], []
        self.cursor_form = True

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                outer.connections.append(self.client_address)

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append(self.path)
                time.sleep(outer.DELAY)
                path = self.path.split("?")[0].rstrip("/")
                if path.endswith("/states"):
                    body = {"results": [{"id": "s-todo", "name": "Todo", "group": "unstarted", "sequence": 1}], "next_page_results": False}
                elif path.endswith("/labels"):
                    body = {"results": [], "next_page_results": False}
                elif "/work-items/" in self.path + "/" and path.split("/")[-2:-1] == ["work-items"]:
                    body = item(7, "s-todo", [])
                elif path.endswith("/work-items"):
                    cursor = self.path.split("cursor=")[-1] if "cursor=" in self.path else "0"
                    n = int(cursor.split("%3A")[1]) if cursor != "0" and "%3A" in cursor else 0
                    cursor_form = outer.cursor_form
                    body = {"results": [item(n * 10 + 1, "s-todo", [])], "next_page_results": n < 3,
                            "next_cursor": (f"100:{n + 1}:0" if cursor_form else f"opaque{n + 1}"),
                            "total_count": 4, "total_pages": 4}
                    if not cursor_form:
                        n = int(cursor.replace("opaque", "")) if cursor != "0" else 0
                        body["results"] = [item(n * 10 + 1, "s-todo", [])]
                        body["next_page_results"] = n < 3
                        body["next_cursor"] = f"opaque{n + 1}"
                else:
                    body = {"identifier": "EX"}
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.env = {"PLANE_API_KEY": "k", "PLANE_BASE_URL": f"http://127.0.0.1:{self.server.server_address[1]}",
                    "PLANE_WORKSPACE_SLUG": "ws"}
        self.saved = dict(os.environ)
        os.environ.update(self.env)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.server.shutdown()
        self.server.server_close()

    def test_fetch_reads_at_the_same_time(self):
        import time
        started = time.monotonic()
        out = plane.handle({"op": "fetch", "project": self.PROJECT, "ref": "303ffb0e-10a8-46e4-95ea-889467fc1b77"})
        took = time.monotonic() - started
        self.assertEqual(out["key"], "EX-7")
        self.assertEqual(len(self.requests), 4)
        self.assertLess(took, 3 * self.DELAY)          # four sequential reads would take 4 * DELAY

    def test_pages_share_one_connection(self):
        out = plane.handle({"op": "list_children", "project": self.PROJECT, "ref": "303ffb0e-10a8-46e4-95ea-889467fc1b77"})
        self.assertEqual(out, {"tasks": []})
        items = [r for r in self.requests if "/work-items/" in r]
        self.assertEqual(len(items), 4)                # four pages of items
        self.assertEqual(len(self.requests), 7)

    def test_later_pages_are_read_at_the_same_time(self):
        import time
        started = time.monotonic()
        plane.Plane(self.PROJECT).pages(f"/api/v1/workspaces/ws/projects/{self.PROJECT}/work-items/")
        took = time.monotonic() - started
        self.assertEqual(len(self.requests), 4)
        self.assertLess(took, 3 * self.DELAY)          # one page, then three at once; sequential is 4 * DELAY

    def test_other_cursor_forms_are_followed_one_by_one(self):
        import time
        self.cursor_form = False
        started = time.monotonic()
        out = plane.Plane(self.PROJECT).pages(f"/api/v1/workspaces/ws/projects/{self.PROJECT}/work-items/")
        self.assertEqual(len(out), 4)
        self.assertGreaterEqual(time.monotonic() - started, 4 * self.DELAY * 0.9)


class Comment(unittest.TestCase):
    def test_text_escaped_into_paragraphs(self):
        self.assertEqual(plane.text_to_html("a <b>\nline2\n\nnext"), "<p>a &lt;b&gt;<br>line2</p><p>next</p>")


class MarkReady(unittest.TestCase):
    """The ready mark is a label: mark_ready adds or removes it on one work item (design workflow.md 5F.1)."""

    def run_op(self, labels, ready, calls):
        items = [item(1, "s-todo", labels, id=PROJECT)]
        return handle_with(items, {"op": "mark_ready", "project": PROJECT, "ref": PROJECT, "ready": ready}, calls=calls)

    def patches(self, calls):
        return [c for c in calls if c[0] == "PATCH"]

    def test_adds_the_label_and_keeps_the_others(self):
        calls = []
        self.run_op(["l-bug"], True, calls)
        self.assertEqual(self.patches(calls), [("PATCH", f"/work-items/{PROJECT}/", {"labels": ["l-bug", "l-ready"]})])

    def test_removes_only_the_label(self):
        calls = []
        self.run_op(["l-ready", "l-bug"], False, calls)
        self.assertEqual(self.patches(calls), [("PATCH", f"/work-items/{PROJECT}/", {"labels": ["l-bug"]})])

    def test_nothing_to_change_sends_nothing(self):
        for labels, ready in ((["l-ready"], True), (["l-bug"], False)):
            with self.subTest(labels=labels, ready=ready):
                calls = []
                self.run_op(labels, ready, calls)
                self.assertEqual(self.patches(calls), [])

    def test_the_label_name_comes_from_the_environment_and_a_missing_one_is_refused(self):
        with self.assertRaises(plane.Refused) as ctx:
            handle_with([item(1, "s-todo", [], id=PROJECT)], {"op": "mark_ready", "project": PROJECT, "ref": PROJECT, "ready": True},
                        env=dict(ENV, SWYD_PLANE_READY_LABEL="go"))
        self.assertIn("'go'", str(ctx.exception))

    def test_a_label_given_as_an_object_is_read_as_its_id_and_a_duplicate_name_is_refused(self):
        calls = []
        self.run_op([{"id": "l-ready"}, "l-bug"], False, calls)
        self.assertEqual(self.patches(calls), [("PATCH", f"/work-items/{PROJECT}/", {"labels": ["l-bug"]})])
        twice = dict(CTX, labels={**CTX["labels"], "l-ready2": "agent-ready"})
        with mock.patch.dict(CTX, twice):
            with self.assertRaises(plane.Refused):
                self.run_op([], True, [])

    def test_ready_must_be_a_boolean_and_the_ref_a_plane_id(self):
        for req in ({"ready": "yes"}, {"ready": 1}, {}, {"ready": True, "ref": "../x"}):
            with self.subTest(req=req):
                with self.assertRaises(plane.Refused):
                    handle_with([], dict({"op": "mark_ready", "project": PROJECT, "ref": PROJECT}, **req))


class UpdateChild(unittest.TestCase):
    """New name, brief and criteria for an item a `create_child` made; its marker is kept (workflow.md 6.5)."""
    MARKER = "switchyard-child w1/S1"

    def update(self, desc, **more):
        calls = []
        req = {"op": "update_child", "project": PROJECT, "ref": PROJECT, "title": "  New  title ", "brief": "New brief.\nswitchyard-child x/y", "criteria": ["a <b>"]}
        out = handle_with([dict(item(4, "s-todo", [], desc=desc), id=PROJECT)], dict(req, **more), calls=calls)
        return out, calls

    def test_patches_the_name_and_description_and_keeps_the_marker_last(self):
        out, calls = self.update(f"<p>Old.</p><p>{self.MARKER}</p>")
        self.assertEqual(out, {})
        [(method, path, body)] = [c for c in calls if c[0] == "PATCH"]
        self.assertEqual((path, body["name"]), (f"/work-items/{PROJECT}/", "New title"))
        self.assertTrue(body["description_html"].endswith(f"<p>{self.MARKER}</p>"))
        self.assertIn("<li>a &lt;b&gt;</li>", body["description_html"])
        self.assertEqual(body["description_html"].count("switchyard-"), 1)          # a marker-shaped line in the brief is removed

    def test_an_item_without_a_marker_is_refused_and_nothing_is_patched(self):
        calls = []
        with self.assertRaises(plane.Refused):
            handle_with([dict(item(4, "s-todo", [], desc="<p>Mine.</p>"), id=PROJECT)],
                        {"op": "update_child", "project": PROJECT, "ref": PROJECT, "title": "t", "brief": "b", "criteria": []}, calls=calls)
        self.assertEqual([c for c in calls if c[0] == "PATCH"], [])


class CreateChild(unittest.TestCase):
    """A task under a parent, with the kind's label, no ready label and the marker as its last paragraph (design 5F.2)."""
    MARKER = "switchyard-proposal r1/p1"

    def make(self, **more):
        req = {"op": "create_child", "project": PROJECT, "parent_ref": PROJECT, "title": "Raise the deadline", "brief": "It gives up at 3 s.\n\nSecond.",
               "criteria": ["the deadline is 15 s", "it <still> exits early"], "kind": "investigate", "marker": self.MARKER}
        calls = []
        return handle_with([], dict(req, **more), calls=calls), calls

    def test_creates_with_the_parent_the_kind_label_and_the_marker_last(self):
        out, calls = self.make()
        self.assertEqual(out, {"ref": "new-id", "key": "EX-9", "url": ""})
        [(method, path, body)] = [c for c in calls if c[0] == "POST"]
        self.assertEqual((path, body["name"], body["parent"], body["labels"]), ("/work-items/", "Raise the deadline", PROJECT, ["l-inv"]))
        self.assertNotIn("l-ready", body["labels"])
        html_ = body["description_html"]
        self.assertTrue(html_.endswith(f"<p>{self.MARKER}</p>"))
        self.assertIn("<li>it &lt;still&gt; exits early</li>", html_)
        self.assertIn("<p>It gives up at 3 s.</p><p>Second.</p>", html_)

    def test_the_marker_is_read_back_and_is_not_part_of_the_brief_or_the_criteria(self):
        _, calls = self.make()
        description = next(c[2]["description_html"] for c in calls if c[0] == "POST")
        task = plane.to_task(item(4, "s-todo", ["l-inv"], desc=description), CTX)
        self.assertEqual((task["marker"], task["brief"], task["criteria"]), (self.MARKER, "It gives up at 3 s.\nSecond.", ["the deadline is 15 s", "it <still> exits early"]))
        self.assertIsNone(plane.to_task(item(5, "s-todo", []), CTX)["marker"])

    def test_the_marker_is_found_when_plane_adds_attributes_or_empty_paragraphs(self):
        for tail in ('<p class="editor-paragraph-block">%s</p>', '<p>%s</p><p></p>', '<p>%s</p>\n<p class="x"><br></p>'):
            with self.subTest(tail=tail):
                task = plane.to_task(item(4, "s-todo", [], desc="<p>Brief.</p>" + tail % self.MARKER), CTX)
                self.assertEqual((task["marker"], task["brief"]), (self.MARKER, "Brief."))

    def test_a_marker_shaped_line_in_the_brief_or_a_criterion_is_removed(self):
        _, calls = self.make(brief="Real text.\nswitchyard-proposal x/y\nMore.", criteria=["switchyard-child a/b", "kept"])
        description = next(c[2]["description_html"] for c in calls if c[0] == "POST")
        self.assertNotIn("x/y", description)
        self.assertNotIn("a/b", description)
        self.assertEqual(description.count("switchyard-"), 1)        # only the real marker, the last paragraph
        self.assertIn("<li>kept</li>", description)

    def test_a_kind_without_a_label_is_refused_and_nothing_is_created(self):
        calls = []
        with self.assertRaises(plane.Refused) as ctx:
            handle_with([], {"op": "create_child", "project": PROJECT, "parent_ref": PROJECT, "title": "t", "brief": "b", "criteria": [],
                             "kind": "audit", "marker": self.MARKER}, calls=calls)
        self.assertIn("kind:audit", str(ctx.exception))
        self.assertEqual([c for c in calls if c[0] == "POST"], [])

    def test_the_default_kind_needs_no_label(self):
        out, calls = self.make(kind=None)
        [(_, _, body)] = [c for c in calls if c[0] == "POST"]
        self.assertEqual(body["labels"], [])

    def test_bad_requests_are_refused(self):
        for more in ({"parent_ref": "../x"}, {"title": " "}, {"brief": 1}, {"criteria": "a"}, {"criteria": [1]}, {"kind": 3}, {"marker": "free text"}, {"marker": "switchyard-proposal a b"}):
            with self.subTest(more=more):
                with self.assertRaises(plane.Refused):
                    self.make(**more)


class CreateAndUpdate(unittest.TestCase):
    """The `create` and `update` ops (assistant.md 3.5): a task with no parent, and new text for any item."""
    MARKER = "switchyard-assistant 0a1b"

    def test_create_sends_no_parent_and_the_brief_reads_back_line_by_line(self):
        calls = []
        out = handle_with([], {"op": "create", "project": PROJECT, "title": "t", "brief": "One.\nTwo.", "criteria": ["c"], "kind": None,
                               "marker": self.MARKER}, calls=calls)
        self.assertEqual(out["key"], "EX-9")
        [(_, path, body)] = [c for c in calls if c[0] == "POST"]
        self.assertEqual((path, "parent" in body), ("/work-items/", False))
        task = plane.to_task(item(4, "s-todo", [], desc=body["description_html"]), CTX)
        self.assertEqual((task["brief"], task["criteria"], task["marker"]), ("One.\nTwo.", ["c"], self.MARKER))

    def update(self, desc, **more):
        calls = []
        handle_with([dict(item(4, "s-todo", [], desc=desc), id=PROJECT)], {"op": "update", "project": PROJECT, "ref": PROJECT, **more},
                    calls=calls)
        [(_, _, body)] = [c for c in calls if c[0] == "PATCH"]
        return body

    def test_update_of_the_title_leaves_the_description(self):
        self.assertEqual(self.update("<p>Old.</p>", title=" New  title "), {"name": "New title"})

    def test_update_of_the_text_keeps_a_marker_and_adds_none(self):
        body = self.update("<p>Old.</p><p>switchyard-child w1/S1</p>", brief="New.", criteria=["c"])
        self.assertTrue(body["description_html"].endswith("<p>switchyard-child w1/S1</p>"))
        self.assertNotIn("switchyard-", self.update("<p>Old.</p>", brief="New.", criteria=[])["description_html"])


class Projects(unittest.TestCase):
    """The `projects` op of the setup page (workflow.md 5C.3): the workspace's projects as {id, name}. The v1 list answering
    `results`, like the other lists, is [U] until the owner's first Check connection."""

    def ask(self, results):
        asked = []

        def call(self_, method, path, body=None):
            asked.append((method, path))
            return {"results": results, "next_page_results": False}

        saved_env, saved_call = dict(os.environ), plane.Plane.call
        os.environ.update(ENV)
        plane.Plane.call = call
        try:
            return plane.handle({"op": "projects"}), asked
        finally:
            plane.Plane.call = saved_call
            os.environ.clear()
            os.environ.update(saved_env)

    def test_lists_the_workspaces_projects_with_no_project_id_in_the_request(self):
        got, asked = self.ask([{"id": PROJECT, "name": "Switchyard", "identifier": "SWYD"}, {"id": "p2", "name": "Other"}])
        self.assertEqual(got, {"projects": [{"id": PROJECT, "name": "Switchyard"}, {"id": "p2", "name": "Other"}]})
        self.assertEqual(asked, [("GET", "/api/v1/workspaces/ws/projects/?per_page=100")])

    def test_an_entry_without_an_id_and_name_fails_and_is_not_guessed(self):
        with self.assertRaises(RuntimeError):
            self.ask([{"id": PROJECT}])


if __name__ == "__main__":
    unittest.main()

