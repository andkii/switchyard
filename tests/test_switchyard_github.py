"""Tests for the GitHub tracker adapter (switchyard/adapters/github.py): the adapter runs as a process with a fake `gh`
on PATH that records its arguments and answers from fixtures (docs/designs/github-tracker.md section 9). The fixtures
are written by hand in the shape of GitHub's documented responses, not captured from real ones.
Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from switchyard.integrations import tracker  # noqa: E402

PROJECT = "octo/demo"
REPO = "repos/octo/demo"
API = "https://api.github.com/"
FIRST_OPEN = f"{REPO}/issues?per_page=100&state=open"
CLOSED_PAGE = f"{REPO}/issues?per_page=100&state=closed&sort=updated&direction=desc"

# A `gh` that logs its arguments and answers `gh api -i ... <path>` from fixtures.json; a path without one is a 404. A write
# is found under "<METHOD> <path>", and it is also logged to writes.log with what came on stdin. A list of answers is given
# in turn, the last one from then on.
FAKE_GH = """#!{python}
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.log"), "a") as log:
    log.write(json.dumps(argv) + "\\n")
method = argv[argv.index("--method") + 1] if "--method" in argv else "GET"
if method != "GET":
    sent = json.loads(sys.stdin.read()) if "--input" in argv else None
    with open(os.path.join(here, "writes.log"), "a") as log:
        log.write(json.dumps([method, argv[-1], sent, time.monotonic()]) + "\\n")     # the adapter's clock: the wall clock can step
with open(os.path.join(here, "fixtures.json")) as f:
    key = argv[-1] if method == "GET" else method + " " + argv[-1]
    fixtures = json.load(f)
answer = fixtures.get(key, {{"status": 404, "body": {{"message": "Not Found"}}}})
if isinstance(answer, list):
    answer, rest = answer[0], answer[1:]
    fixtures[key] = rest or answer
    with open(os.path.join(here, "fixtures.json"), "w") as f:
        json.dump(fixtures, f)
time.sleep(answer.get("sleep", 0))
if "raw" in answer:
    sys.stdout.write(answer["raw"])
    sys.exit(0)
status = answer.get("status", 200)
head = "".join(f"{{name}}: {{value}}\\r\\n" for name, value in answer.get("headers", {{}}).items())
sys.stdout.write(f"HTTP/2.0 {{status}} X\\n{{head}}\\r\\n" + json.dumps(answer["body"]))
if status >= 400:
    sys.stderr.write(f"gh: {{answer['body'].get('message')}} (HTTP {{status}})\\n")
    sys.exit(1)
"""


def repo(private=True, full_name=PROJECT, **more):
    return dict({"full_name": full_name, "private": private, "has_issues": True}, **more)


def issue(number, state="open", labels=(), body="", reason=None, updated="2026-01-01T00:00:00Z", home=PROJECT, **more):
    more.setdefault("author_association", "OWNER")
    return dict({"number": number, "title": f"Task {number}", "body": body, "state": state, "state_reason": reason,
                 "labels": [{"name": name} for name in labels], "updated_at": updated,
                 "html_url": f"https://github.com/{home}/issues/{number}", "repository_url": f"{API}repos/{home}"}, **more)


def pull(number, **more):
    return issue(number, pull_request={"url": f"{API}repos/octo/demo/pulls/{number}"}, **more)


def ok(body, **headers):
    return {"body": body, "headers": headers}


def link(path):
    return f'<{API}{path}>; rel="next", <{API}{path}>; rel="last"'


class Adapter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        path = os.path.join(self.dir, "gh")
        with open(path, "w") as f:
            f.write(FAKE_GH.format(python=sys.executable))
        os.chmod(path, 0o755)
        self.fixtures = {REPO: ok(repo())}

    def run_adapter(self, req, **env):
        with open(os.path.join(self.dir, "fixtures.json"), "w") as f:
            json.dump(self.fixtures, f)
        env = {"PATH": self.dir + os.pathsep + os.environ["PATH"], "PYTHONPATH": ROOT, **env}
        return subprocess.run([sys.executable, "-m", "switchyard.adapters.github"], input=json.dumps(req),
                              capture_output=True, text=True, env=env, timeout=60)

    def answer(self, req, **env):
        proc = self.run_adapter(req, **env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def refused(self, req):
        proc = self.run_adapter(req)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stderr

    def calls(self):
        try:
            with open(os.path.join(self.dir, "calls.log")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def paths(self):
        return [call[-1] for call in self.calls()]

    def logged_writes(self):
        try:
            with open(os.path.join(self.dir, "writes.log")) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def writes(self):
        """[(method, path, the JSON body)] of the calls that were not GETs."""
        return [tuple(entry[:3]) for entry in self.logged_writes()]

    def fetch(self, one, **env):
        self.fixtures[f"{REPO}/issues/{one['number']}"] = ok(one)
        return self.answer({"op": "fetch", "project": PROJECT, "ref": str(one["number"])}, **env)


class States(Adapter):
    def test_states_reads_the_repository_and_answers_the_six_states_in_board_order(self):
        out = self.answer({"op": "states", "project": PROJECT})
        self.assertEqual([(s["name"], s["category"]) for s in out["states"]],
                         [("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("In Review", "started"),
                          ("Done", "completed"), ("Cancelled", "cancelled")])
        self.assertEqual(self.calls(), [["api", "-i", "--hostname", "github.com", REPO]])

    def test_the_ready_label_makes_a_task_ready_on_a_private_repository_only(self):
        ready = issue(1, labels=("agent-ready",))
        self.fixtures[FIRST_OPEN] = ok([ready])
        self.fixtures[f"{REPO}/issues/3"] = ok(issue(3))
        self.fixtures[f"{REPO}/issues/3/sub_issues?per_page=100"] = ok([ready])
        for answered, approved in ((repo(), True), (repo(visibility="private"), True), (repo(private=False), False),
                                   (repo(private=False, visibility="public"), False), (repo(visibility="internal"), False),
                                   ({"full_name": PROJECT}, False)):
            with self.subTest(repo=answered):
                self.fixtures[REPO] = ok(answered)
                self.assertIs(self.fetch(ready)["plan_approved"], approved)
                listed = self.answer({"op": "list", "project": PROJECT, "categories": ["unstarted"]})["tasks"]
                children = self.answer({"op": "list_children", "project": PROJECT, "ref": "3"})["tasks"]
                self.assertEqual([t["plan_approved"] for t in [*listed, *children]], [approved, approved])
                # `trusted` is the same test (automation.md section 3): only a repository known to be private
                self.assertEqual([t["trusted"] for t in [self.fetch(ready), *listed, *children]], [approved] * 3)

    def test_only_an_issue_of_someone_with_access_is_trusted_on_a_private_repository(self):
        self.fixtures[REPO] = ok(repo())
        for association, trusted in (("OWNER", True), ("MEMBER", True), ("COLLABORATOR", True), ("CONTRIBUTOR", False),
                                     ("NONE", False), (None, False)):
            with self.subTest(association=association):
                self.assertIs(self.fetch(issue(1, author_association=association))["trusted"], trusted)

    def test_the_adapter_runs_by_its_file_path(self):
        with open(os.path.join(self.dir, "fixtures.json"), "w") as f:
            json.dump(self.fixtures, f)
        # -S: without site-packages, where an editable install would make `switchyard` importable anyway
        proc = subprocess.run([sys.executable, "-I", "-S", os.path.join(ROOT, "switchyard", "adapters", "github.py")],
                              input=json.dumps({"op": "states", "project": PROJECT}), capture_output=True, text=True,
                              env={"PATH": self.dir + os.pathsep + os.environ["PATH"]}, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(json.loads(proc.stdout)["states"]), 6)

    def test_a_renamed_repository_is_refused(self):
        self.fixtures[REPO] = ok(repo(full_name="octo/other"))
        self.assertIn("renamed or moved", self.refused({"op": "states", "project": PROJECT}))

    def test_a_failing_gh_exits_1_with_what_it_said_and_the_retry_after(self):
        self.fixtures[REPO] = {"status": 429, "body": {"message": "rate limit"}, "headers": {"Retry-After": "60"}}
        proc = self.run_adapter({"op": "states", "project": PROJECT})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("rate limit", proc.stderr)
        self.assertIn("retry-after 60", proc.stderr)
        self.assertEqual(len(self.calls()), 1)

    def failed(self, proc):
        self.assertEqual((proc.returncode, proc.stdout), (1, ""), proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stderr

    def test_a_missing_gh_exits_1(self):
        os.remove(os.path.join(self.dir, "gh"))
        proc = subprocess.run([sys.executable, "-m", "switchyard.adapters.github"],
                              input=json.dumps({"op": "states", "project": PROJECT}), capture_output=True, text=True,
                              env={"PATH": self.dir, "PYTHONPATH": ROOT}, timeout=60)
        self.assertIn(f"gh api {REPO}", self.failed(proc))

    def test_a_gh_that_does_not_answer_in_time_exits_1(self):
        self.fixtures[REPO] = dict(ok(repo()), sleep=30)
        with open(os.path.join(self.dir, "fixtures.json"), "w") as f:
            json.dump(self.fixtures, f)
        code = "import sys; from switchyard.adapters import github; github.TIMEOUT = 1; sys.exit(github.main())"
        proc = subprocess.run([sys.executable, "-c", code], input=json.dumps({"op": "states", "project": PROJECT}),
                              capture_output=True, text=True, timeout=20,
                              env={"PATH": self.dir + os.pathsep + os.environ["PATH"], "PYTHONPATH": ROOT})
        self.assertIn("timed out", self.failed(proc))

    def test_an_answer_without_response_headers_exits_1(self):
        self.fixtures[REPO] = {"raw": json.dumps(repo())}
        self.assertIn("no response headers", self.failed(self.run_adapter({"op": "states", "project": PROJECT})))

    def test_an_answer_that_cannot_be_parsed_exits_1(self):
        req = {"op": "fetch", "project": PROJECT, "ref": "1"}
        for body in ('{"full_name": "octo', "<html></html>"):
            with self.subTest(body=body):
                self.fixtures[REPO] = {"raw": f"HTTP/2.0 200 OK\r\n\r\n{body}"}
                self.assertIn("github adapter: failed: JSONDecodeError", self.failed(self.run_adapter(req)))
        self.fixtures[REPO] = ok(repo())
        without_title = issue(1)
        del without_title["title"]
        self.fixtures[f"{REPO}/issues/1"] = ok(without_title)
        self.assertIn("github adapter: failed: KeyError('title')", self.failed(self.run_adapter(req)))

    def test_bad_arguments_never_reach_gh(self):
        cases = [["not", "an", "object"], {"op": "delete", "project": PROJECT}, {"op": "states", "project": "../x"},
                 {"op": "states", "project": "octo/.."}, {"op": "states", "project": "octo/demo/issues"},
                 {"op": "states", "project": "octo/demo?x=1"}, {"op": "fetch", "project": PROJECT, "ref": "1/../2"},
                 {"op": "list_children", "project": PROJECT, "ref": 1},
                 {"op": "list", "project": PROJECT, "categories": []},
                 {"op": "list", "project": PROJECT, "categories": ["ready"]},
                 {"op": "list", "project": PROJECT, "categories": ["started"], "limit": 0}]
        child = {"op": "create_child", "project": PROJECT, "parent_ref": "1", "title": "t", "brief": "b", "criteria": [],
                 "kind": None, "marker": "switchyard-proposal r1/p1"}
        cases += [{"op": "comment", "project": PROJECT, "ref": "1"}, {"op": "comment", "project": PROJECT, "ref": "x", "body": "b"},
                  {"op": "set_state", "project": PROJECT, "ref": "1", "state": "Shipped", "allow_closed": True},
                  {"op": "mark_ready", "project": PROJECT, "ref": "1", "ready": "yes"},
                  dict(child, parent_ref="1/../2"), dict(child, title=" "), dict(child, criteria="c"), dict(child, kind=4),
                  dict(child, marker="free text"),
                  {"op": "update_child", "project": PROJECT, "ref": "1", "title": "t", "brief": None, "criteria": []}]
        for req in cases:
            with self.subTest(req=req):
                self.refused(req)
        self.assertEqual(self.calls(), [])


class Fetch(Adapter):
    def test_fields(self):
        task = self.fetch(issue(7, labels=("agent-ready", "kind:investigate", "bug"), body="Do it.",
                                parent_issue_url=f"{API}{REPO}/issues/3"))
        self.assertEqual(task, {"ref": "7", "key": "GH-7", "title": "Task 7", "url": "https://github.com/octo/demo/issues/7",
                                "state": "Todo", "category": "unstarted", "parent_ref": "3", "kind": "investigate",
                                "brief": "Do it.", "criteria": [], "plan_approved": True, "marker": None, "trusted": True})
        self.assertEqual(self.paths(), [REPO, f"{REPO}/issues/7"])
        self.assertEqual(tracker.to_task(task).key, "GH-7")          # the core accepts it

    def test_labels_two_kinds_and_renamed_labels(self):
        task = self.fetch(issue(1, labels=("kind:b", "kind:a"), body=None))
        self.assertEqual((task["kind"], task["plan_approved"], task["brief"], task["parent_ref"]), ("a,b", False, "", None))
        task = self.fetch(issue(1, labels=("go", "type/a", "agent-ready")),
                          SWYD_GITHUB_READY_LABEL="go", SWYD_GITHUB_KIND_PREFIX="type/")
        self.assertEqual((task["kind"], task["plan_approved"]), ("a", True))

    def test_the_state_comes_from_open_or_closed_and_the_status_label(self):
        for state, reason, labels, name in (("open", None, (), "Todo"), ("open", "reopened", ("status:backlog",), "Backlog"),
                                            ("open", None, ("status:in-progress",), "In Progress"),
                                            ("open", None, ("status:in-review",), "In Review"),
                                            ("open", None, ("status:elsewhere",), "Todo"),
                                            ("closed", "completed", ("status:in-review",), "Done"), ("closed", None, (), "Done"),
                                            ("closed", "not_planned", (), "Cancelled"), ("closed", "duplicate", (), "Cancelled")):
            with self.subTest(state=state, reason=reason, labels=labels):
                self.assertEqual(self.fetch(issue(1, state, labels, reason=reason))["state"], name)

    def test_labels_are_compared_without_case(self):
        task = self.fetch(issue(1, labels=("Status:In-Progress", "Agent-Ready", "KIND:investigate")))
        self.assertEqual((task["state"], task["plan_approved"], task["kind"]), ("In Progress", True, "investigate"))
        task = self.fetch(issue(1, labels=("go", "type/a")), SWYD_GITHUB_READY_LABEL="Go", SWYD_GITHUB_KIND_PREFIX="Type/")
        self.assertEqual((task["plan_approved"], task["kind"]), (True, "a"))

    def test_two_status_labels_read_as_the_later_one_and_are_reported(self):
        self.fixtures[f"{REPO}/issues/4"] = ok(issue(4, labels=("status:in-review", "status:backlog")))
        proc = self.run_adapter({"op": "fetch", "project": PROJECT, "ref": "4"})
        self.assertEqual(json.loads(proc.stdout)["state"], "In Review", proc.stderr)
        self.assertIn("issue #4 has the status labels status:backlog, status:in-review", proc.stderr)

    def test_a_ref_that_names_a_pull_request_is_refused(self):
        self.fixtures[f"{REPO}/issues/9"] = ok(pull(9))
        for op in ("fetch", "list_children"):
            with self.subTest(op=op):
                self.assertIn("#9 is a pull request", self.refused({"op": op, "project": PROJECT, "ref": "9"}))
        self.assertNotIn(f"{REPO}/issues/9/sub_issues?per_page=100", self.paths())

    def test_an_issue_of_another_repository_is_refused(self):
        self.fixtures[f"{REPO}/issues/9"] = ok(issue(9, home="octo/elsewhere"))
        self.assertIn("not in this repository", self.refused({"op": "fetch", "project": PROJECT, "ref": "9"}))

    def test_a_parent_in_another_repository_is_no_parent(self):
        self.assertIsNone(self.fetch(issue(2, parent_issue_url=f"{API}repos/octo/elsewhere/issues/3"))["parent_ref"])


class Body(Adapter):
    def split(self, body):
        task = self.fetch(issue(1, body=body))
        return task["brief"], task["criteria"], task["marker"]

    def test_criteria_under_the_heading_and_the_rest_is_the_brief(self):
        body = ("## Problem\r\n\r\nIt breaks.\r\n\r\n## Acceptance criteria:\r\n\r\n- [ ] AC1 returns 200\r\n  for GET\r\n"
                "  - [x] also HEAD\r\n- AC2 logs it\r\nlazily\r\n\r\nAC3 a paragraph\r\non two lines\r\n\r\n### Later\r\n\r\n"
                "1. AC4\r\n\r\n   continued\r\n\r\n## Notes\r\n\r\nlast")
        self.assertEqual(self.split(body), ("## Problem\n\nIt breaks.\n\n## Notes\n\nlast",
                                            ["AC1 returns 200 for GET also HEAD", "AC2 logs it lazily", "AC3 a paragraph on two lines",
                                             "Later", "AC4 continued"], None))

    def test_a_heading_inside_a_fence_is_not_one(self):
        body = "```\n## Acceptance criteria\n- no\n```"
        self.assertEqual(self.split(body), (body, [], None))
        _, criteria, _ = self.split("## Acceptance criteria\n- AC1\n\n  ```\n  # not a heading\n\n  x\n  ```\n- AC2")
        self.assertEqual(criteria, ["AC1 ``` # not a heading x ```", "AC2"])

    def test_the_marker_is_taken_off_and_every_other_html_comment_is_removed(self):
        body = ("Before <!-- hidden one --> after.\n\n<!--\n## Acceptance criteria\n- hidden two\n-->\n\n"
                "inline <!-- hidden\nthree --> end\n\n## Acceptance criteria\n- AC1 <!-- hidden four -->\n\n"
                "<!-- switchyard-child w1/S1 -->\n")
        self.assertEqual(self.split(body), ("Before [comment removed] after.\n\n[comment removed]\n\n"
                                            "inline [comment removed] end", ["AC1 [comment removed]"], "switchyard-child w1/S1"))

    def test_a_link_reference_definition_to_a_bare_hash_is_removed(self):
        one = "[comment removed]"
        for body, brief in (("[//]: # (hidden)", one), ('[//]: # "hidden"', one), ("[comment]: <#> 'hidden'", one),
                            ("[//]:# (hidden)", one), ("[//]: #", one), ("   [//]: # (hidden)", f"   {one}"),
                            ("> - [//]: # (hidden)", f"> - {one}"), ("[//]: # (hidden\nhidden too)\nshown", f"{one}\nshown"),
                            ("[//]: #\n(hidden)\nshown", f"{one}\nshown"), ("[//]:\n# (hidden)\nshown", f"{one}\nshown")):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], brief)
        self.assertEqual(self.split("## Acceptance criteria\n[//]: # (hidden)\n\n- [//]: # (hidden)\n- AC1"),
                         (f"{one}\n{one}", ["AC1"], None))

    def test_other_definitions_and_the_heading_after_a_label_are_kept(self):
        for body in ('[a]: #section "shown"', "[a]: https://example.test/#x", "see [a]: # (shown)"):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], body)
        self.assertEqual(self.split("[a]:\n# Acceptance criteria\n- AC1"), ("[a]:", ["AC1"], None))

    def test_an_unclosed_title_does_not_run_into_a_heading_or_a_list(self):
        for opened, closed in (('"', '"'), ("'", "'"), ("(", ")")):
            for first in (f"[//]: # {opened}TODO", f"[//]: #\n{opened}TODO"):
                with self.subTest(first=first):
                    brief = first if "#\n" not in first else f"[comment removed]\n{opened}TODO"
                    self.assertEqual(self.split(f"{first}\n## Acceptance criteria\n- AC1 works{closed}")[:2],
                                     (brief, [f"AC1 works{closed}"]))
                    self.assertEqual(self.split(f"## Acceptance criteria\n{first}\n- AC1 works{closed}")[1][-1],
                                     f"AC1 works{closed}")
        for line in ("***", "___", "===", "---", "```", "~~~", "1. one", "* one", "+ one", "> ## A"):
            body = f"[//]: # (TODO\n{line}\nend)"
            with self.subTest(line=line):
                self.assertEqual(self.split(body)[0], body)

    def test_a_definition_followed_by_other_text_is_shown_and_kept(self):
        for body in ("[//]: # (TODO", "[//]: # (a) shown", "[//]: # shown", "[//]: # (a (b) c)"):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], body)

    def test_a_definition_label_may_run_over_lines(self):
        one = "[comment removed]"
        for body, brief in (("[hidden\ntext]: #", one), ("[//\n]: # (hidden)", one), ("> [hidden\n> text]: #", f"> {one}"),
                            ("[hidden\\\ntext]: #", one)):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], brief)
        for body in ("[shown\n\ntext]: #", "[shown\n## Head\ntext]: #", "[shown\n- item\ntext]: #"):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], body)

    def test_a_criteria_heading_that_begins_with_a_comment_is_recognised(self):
        for heading in ("## <!-- hint --> Acceptance criteria", "## **<!-- hint -->Acceptance criteria**"):
            with self.subTest(heading=heading):
                self.assertEqual(self.split(f"{heading}\n- AC1"), ("", ["AC1"], None))

    def test_tabs_nest_in_a_criteria_list(self):
        body = "## Acceptance criteria\n- AC1\n\t- [ ] sub\n\n\tmore\n- AC2"
        self.assertEqual(self.split(body)[1], ["AC1 sub more", "AC2"])

    def test_a_marker_that_is_not_the_last_line_is_only_a_comment(self):
        self.assertEqual(self.split("<!-- switchyard-proposal r1/p1 -->\ntext"), ("[comment removed]\ntext", [], None))

    def test_a_backtick_in_a_link_title_does_not_keep_a_comment(self):
        self.assertEqual(self.split('[a](u "`") <!-- hidden --> `b`')[0], '[a](u "`") [comment removed] `b`')

    def test_a_comment_closed_past_a_heading_is_removed_before_the_split(self):
        self.assertEqual(self.split("See <!--\n## Acceptance criteria\n- hidden\n--> end"),
                         ("See [comment removed] end", [], None))

    def test_a_comment_in_code_is_removed_too_and_the_loss_shows(self):
        for body, brief in (("```html\n<!-- hidden -->\n```", "```html\n[comment removed]\n```"),
                            ("Write `<!-- hidden -->` there.", "Write `[comment removed]` there.")):
            with self.subTest(body=body):
                self.assertEqual(self.split(body)[0], brief)

    def test_an_unclosed_comment_removes_the_rest_of_the_body(self):
        for body, brief in (("shown\n<!-- never closed\nhidden", "shown\n[comment removed]"),
                            ("a <!-- hidden\n\n## Acceptance criteria\n- hidden", "a [comment removed]"),
                            ("Example:\n\n    <!--\n\nhidden", "Example:\n\n    [comment removed]")):
            with self.subTest(body=body):
                self.assertEqual(self.split(body), (brief, [], None))

    def test_a_criteria_block_of_only_removed_comments_is_not_a_criterion_and_stays_in_the_brief(self):
        one = "[comment removed]"
        for hint, brief in (("<!-- list them -->", one), ("<!--\nlist\nthem\n-->", one), ("- [ ] <!-- describe -->", one),
                            ("<!-- a --> <!-- b -->", f"{one} {one}"), ("### <!-- group -->", one)):
            with self.subTest(hint=hint):
                self.assertEqual(self.split(f"## Acceptance criteria\n{hint}\n\n- [ ] x"), (brief, ["x"], None))
        self.assertEqual(self.split("## Acceptance criteria\n- AC1\n\n<!--\n- lost"), ("[comment removed]", ["AC1"], None))

    def test_a_removed_span_that_takes_a_fence_opening_leaves_the_criteria_in_the_brief(self):
        body = "Strip `<!--` tags.\n```mermaid\nA --> B\n```\n## Acceptance criteria\n- AC1"
        self.assertEqual(self.split(body), ("Strip `[comment removed] B\n```\n## Acceptance criteria\n- AC1", [], None))

    def test_an_indented_fence_ends_with_its_list_item(self):
        brief, criteria, _ = self.split("- a\n  ```\n  cmd\n## Acceptance criteria\n- AC1")
        self.assertEqual((brief, criteria), ("- a\n  ```\n  cmd", ["AC1"]))

    def test_a_long_quote_or_rule_or_many_blank_lines_do_not_stall(self):
        for body in ("> " * 40 + "x", "-  " * 40 + "x", "x" + "\n" * 60000 + "y"):
            with self.subTest(body=body[:20]):
                self.assertEqual(self.split(body)[0], body)          # the adapter's run is limited to 60 s

    def test_the_zero_width_space_after_an_at_sign_is_removed(self):
        self.fixtures[f"{REPO}/issues/1"] = ok(dict(issue(1, body="ask @\u200bsomeone"), title="@\u200bclass"))
        task = self.answer({"op": "fetch", "project": PROJECT, "ref": "1"})
        self.assertEqual((task["title"], task["brief"]), ("@class", "ask @someone"))


class List(Adapter):
    def list(self, categories, **more):
        return self.answer({"op": "list", "project": PROJECT, "categories": categories, **more})

    def test_pages_are_followed_and_pull_requests_are_never_tasks(self):
        second = "repositories/1/issues?per_page=100&state=open&page=2"
        self.fixtures[FIRST_OPEN] = ok([issue(1), pull(2), issue(3, labels=("status:in-progress",))], Link=link(second))
        self.fixtures[API + second] = ok([pull(4), issue(5), issue(1)])
        out = self.list(["unstarted"])
        self.assertEqual([t["key"] for t in out["tasks"]], ["GH-1", "GH-5"])
        self.assertEqual(len(out["states"]), 6)
        self.assertEqual(self.paths(), [REPO, FIRST_OPEN, API + second])

    def test_an_issue_of_another_repository_fails_the_list(self):
        self.fixtures[FIRST_OPEN] = ok([issue(1), issue(2, home="octo/elsewhere")])
        self.assertIn("not in this repository", self.refused({"op": "list", "project": PROJECT, "categories": ["unstarted"]}))

    def test_closed_categories_read_closed_issues(self):
        self.fixtures[CLOSED_PAGE] = ok([issue(1, "closed"), issue(2, "closed", reason="not_planned")])
        self.assertEqual([t["ref"] for t in self.list(["cancelled"])["tasks"]], ["2"])
        self.assertEqual(self.paths(), [REPO, CLOSED_PAGE])

    def test_a_limit_keeps_the_newest_and_stops_at_the_page_that_reaches_it(self):
        self.fixtures[CLOSED_PAGE] = ok([issue(1, "closed", updated="2026-03-01T00:00:00Z"), pull(2),
                                         issue(3, "closed", updated="2026-02-01T00:00:00Z")], Link=link("not-to-be-read"))
        self.assertEqual([t["ref"] for t in self.list(["completed"], limit=2)["tasks"]], ["1", "3"])
        self.assertEqual(self.paths(), [REPO, CLOSED_PAGE])

    def test_a_limit_over_open_and_closed_keeps_the_newest_of_both(self):
        opened = FIRST_OPEN + "&sort=updated&direction=desc"
        self.fixtures[opened] = ok([issue(1, updated="2026-02-01T00:00:00Z")])
        self.fixtures[CLOSED_PAGE] = ok([issue(2, "closed", updated="2026-03-01T00:00:00Z")])
        self.assertEqual([t["ref"] for t in self.list(["unstarted", "completed"], limit=1)["tasks"]], ["2"])

    def test_an_issue_that_both_lists_give_is_taken_once_from_the_later(self):
        opened = FIRST_OPEN + "&sort=updated&direction=desc"
        # #1 was closed between the two calls, #2 was closed as not planned
        self.fixtures[opened] = ok([issue(1, updated="2026-02-01T00:00:00Z"), issue(2, updated="2026-02-01T00:00:00Z"),
                                    issue(3, updated="2026-01-01T00:00:00Z")])
        self.fixtures[CLOSED_PAGE] = ok([issue(1, "closed", updated="2026-03-01T00:00:00Z"),
                                         issue(2, "closed", reason="not_planned", updated="2026-03-01T00:00:00Z")])
        tasks = self.list(["unstarted", "completed"], limit=2)["tasks"]
        self.assertEqual([(t["ref"], t["state"]) for t in tasks], [("1", "Done"), ("3", "Todo")])

    def test_a_page_that_fails_after_the_first_fails_the_list(self):
        self.fixtures[FIRST_OPEN] = ok([issue(1)], Link=link("repositories/1/issues?page=2"))      # page 2: a 404
        proc = self.run_adapter({"op": "list", "project": PROJECT, "categories": ["unstarted"]})
        self.assertEqual((proc.returncode, proc.stdout), (1, ""), proc.stderr)

    def test_a_closed_issue_with_an_unknown_reason_fails_the_list(self):
        self.fixtures[CLOSED_PAGE] = ok([issue(1, "closed", reason="moved")])
        proc = self.run_adapter({"op": "list", "project": PROJECT, "categories": ["completed"]})
        self.assertEqual((proc.returncode, proc.stdout), (1, ""), proc.stderr)
        self.assertIn("'moved', which is not known", proc.stderr)

    def test_a_next_page_outside_the_api_is_not_followed(self):
        self.fixtures[FIRST_OPEN] = ok([], Link='<https://example.test/x>; rel="next"')
        proc = self.run_adapter({"op": "list", "project": PROJECT, "categories": ["unstarted"]})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.paths(), [REPO, FIRST_OPEN])


class ListChildren(Adapter):
    def test_the_sub_issues_of_the_issue_without_pull_requests(self):
        children = f"{REPO}/issues/3/sub_issues?per_page=100"
        self.fixtures[f"{REPO}/issues/3"] = ok(issue(3))
        self.fixtures[children] = ok([issue(5, parent_issue_url=f"{API}{REPO}/issues/3"), pull(6)])
        out = self.answer({"op": "list_children", "project": PROJECT, "ref": "3"})
        self.assertEqual([(t["ref"], t["parent_ref"]) for t in out["tasks"]], [("5", "3")])
        self.assertEqual(self.paths(), [REPO, f"{REPO}/issues/3", children])


    def test_a_sub_issue_of_another_repository_is_refused(self):
        self.fixtures[f"{REPO}/issues/3"] = ok(issue(3))
        self.fixtures[f"{REPO}/issues/3/sub_issues?per_page=100"] = ok([issue(5, home="octo/elsewhere")])
        self.assertIn("not in this repository", self.refused({"op": "list_children", "project": PROJECT, "ref": "3"}))


ISSUE = f"{REPO}/issues/7"
ADD = f"POST {ISSUE}/labels"


class Write(Adapter):
    def on(self, state="open", labels=(), body="", **more):
        """Issue #7 as GitHub has it."""
        self.fixtures[ISSUE] = ok(issue(7, state, labels, body, **more))

    def repository_has(self, *names):
        for name in names:
            self.fixtures[f"{REPO}/labels/{name}"] = ok({"name": name})

    def run_op(self, op, **more):
        return self.answer({"op": op, "project": PROJECT, "ref": "7", **more})

    def refused_op(self, op, **more):
        return self.refused({"op": op, "project": PROJECT, "ref": "7", **more})

    def assert_json_on_stdin(self):
        """Every write's body went as `--input -`, none as a field argument, and the path stayed last."""
        sent = [call for call in self.calls() if "--method" in call]
        self.assertTrue(sent)
        for call in sent:
            method = call[call.index("--method") + 1]
            extra = [] if method == "DELETE" else ["--input", "-"]
            self.assertEqual(call[:-1], ["api", "-i", "--hostname", "github.com", "--method", method, *extra])


class Comment(Write):
    def test_a_comment_is_posted_as_json_on_stdin(self):
        self.on()
        self.fixtures[f"POST {ISSUE}/comments"] = {"status": 201, "body": {"id": 1}}
        self.assertEqual(self.run_op("comment", body="@file.txt"), {})
        self.assertEqual(self.writes(), [("POST", f"{ISSUE}/comments", {"body": "@\u200bfile.txt"})])
        self.assert_json_on_stdin()

    def posted(self, body):
        self.on()
        self.fixtures[f"POST {ISSUE}/comments"] = {"status": 201, "body": {"id": 1}}
        self.run_op("comment", body=body)
        return self.writes()[-1][2]["body"]

    def test_a_repository_that_is_not_known_to_be_private_gets_the_public_body(self):
        self.on()
        self.fixtures[f"POST {ISSUE}/comments"] = {"status": 201, "body": {"id": 1}}
        for known, written in ((repo(), "all"), (repo(private=False), "short"), (repo(visibility="internal"), "short"),
                               ({"full_name": PROJECT}, "short")):
            with self.subTest(repository=known):
                self.fixtures[REPO] = ok(known)
                self.run_op("comment", body="all", public_body="short")
                self.assertEqual(self.writes()[-1][2], {"body": written})
        self.run_op("comment", body="all")          # no shorter text: the comment is one anyone may read
        self.assertEqual(self.writes()[-1][2], {"body": "all"})
        self.assertIn("public_body must be a string", self.refused_op("comment", body="all", public_body=1))

    def test_a_fence_mark_that_paragraph_text_may_hold_opens_no_code(self):
        z = "@\u200b"
        for body, written in (("text\n2. ```\n   @bob", f"text\n2. ```\n   {z}bob"), ("text\n10) ~~~\n    @bob", f"text\n10) ~~~\n    {z}bob"),
                              # the second mark interrupts the paragraph, so it opens a fence that holds `@b`
                              ("text\n2. ```\n@a\n```\n@b", f"text\n2. ```\n{z}a\n```\n@b")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)
        for body in ("text\n1. ```\n   @a\n   ```", "\n2. ```\n   @a\n   ```\nx", "text\n- ```\n  @a\n  ```"):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), body)

    def test_a_backtick_inside_a_tag_or_an_address_makes_no_code(self):
        z = "@\u200b"
        for body, written in (('x <a title="`">@bob`', f'x <a title="`">{z}bob`'),
                              ("<https://a.test/`>@bob`", f"<https://a.test/`>{z}bob`"),
                              ('x <a title=">`">@bob`', f'x <a title=">`">{z}bob`'),
                              ('x <a\ntitle="`">@bob `y`\n`', f'x <a\ntitle="`">{z}bob `y`\n`'),
                              ('[l](u "`") @bob`', f'[l](u "`") {z}bob`')):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)
        for body in ("`<a>` and `@a`", "x <em>y</em> `@a`", '[`x`](./@b "title") `@a`'):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), body)

    def test_only_an_at_sign_that_is_surely_code_can_notify(self):
        z = "@\u200b"
        for body, written in (("ask @a, not `@b` or ``x ` @c``", f"ask {z}a, not `@b` or ``x ` @c``"),
                              ("```\n@a\n```\n@b", f"```\n@a\n```\n{z}b"),
                              ("```\r\ncode\r\n```\r\n@a", f"```\ncode\n```\n{z}a"),
                              ("`foo\nbar` @a `x`", f"`foo\nbar` {z}a `x`"),                  # a span over two lines
                              ("\\`@a\\`", f"\\`{z}a\\`"),                                    # no span at all
                              (f"{z}a", f"{z}a")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_every_at_sign_of_a_line_with_a_pipe_gets_the_space(self):
        z = "@\u200b"
        for body, written in (("| a | b |\n|---|---|\n| `x | @a` | y |", f"| a | b |\n|---|---|\n| `x | {z}a` | y |"),
                              ("`@a` | b", f"`{z}a` | b"), ("x | https://a.test/@b", f"x | https://a.test/{z}b"),
                              ("`@a`\n`@b|`", f"`@a`\n`{z}b|`")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_an_at_sign_in_an_address_or_a_link_destination_stays(self):
        for body in ("see https://a.test/@b/c", "<https://a.test/@b>", "(www.a.test/x@2)", "https://user@a.test/x",
                     "http://localhost:8080/@fs/x", "mailto:someone@a.test", "[types](node_modules/@types/x)",
                     '[`x`](./@b "title")', "![i](<img/@2x.png>)", "[a]: ./@b\n[c]: https://a.test/@d", "a ` b https://a.test/@c"):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), body)

    def test_an_at_sign_beside_an_address_or_in_what_is_no_link_gets_the_space(self):
        z = "@\u200b"
        for body, written in (("https://a.test/x @b", f"https://a.test/x {z}b"),
                              ("https://a.test/`x`@b", f"https://a.test/`x`{z}b"),
                              ("](@b)", f"]({z}b)"), ("\\[a](@b)", f"\\[a]({z}b)"), ("[a](x @b)", f"[a](x {z}b)"),
                              ('[a](x "@b")', f'[a](x "{z}b")'), ("[@b](x)", f"[{z}b](x)"),
                              ("`[a`](@b)", f"`[a`]({z}b)"), ("`x\n[a`](@b)", f"`x\n[a`]({z}b)"),
                              ("text\n[a]: @b", f"text\n[a]: {z}b"), ("[^1]: @b", f"[^1]: {z}b"), ("[a]: @b c", f"[a]: {z}b c"),
                              ("<div>\n[a](@b)\n</div>", f"<div>\n[a]({z}b)\n</div>")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_text_attached_to_the_end_of_a_link_is_not_part_of_it(self):
        z = "@\u200b"
        for body, written in (("[x](https://a.test/p)@bob", f"[x](https://a.test/p){z}bob"),
                              ("<https://a.test/>@bob", f"<https://a.test/>{z}bob"),
                              ("[see https://a.test/](u)@bob", f"[see https://a.test/](u){z}bob"),
                              ("[x](https://a.test)@bob.example", f"[x](https://a.test){z}bob.example"),
                              ("https://a.test/w_(x)/@c?a[]=@d", "https://a.test/w_(x)/@c?a[]=@d")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_no_code_and_no_link_is_read_in_what_may_be_an_html_block(self):
        z = "@\u200b"
        for body, written in (("> <div>\n> [a](@bob)\n> </div>", f"> <div>\n> [a]({z}bob)\n> </div>"),
                              ("- <div>\n  `@bob`", f"- <div>\n  `{z}bob`"),
                              ("<p>`@bob`</p>", f"<p>`{z}bob`</p>"),
                              ("<div>\n```\n@bob\n```\n</div>", f"<div>\n```\n{z}bob\n```\n</div>"),
                              ("<div>\n```\n</div>\n\n@bob\n```", f"<div>\n```\n</div>\n\n{z}bob\n```"),
                              ("<pre>\n\n`@bob`\n</pre>\n\n`@a`", f"<pre>\n\n`{z}bob`\n</pre>\n\n`@a`"),
                              # a tag that opens no block: the fence is one, and what follows it is no code
                              ("x\n<em>\n```\na\n\n```\n@bob", f"x\n<em>\n```\na\n\n```\n{z}bob")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_a_blank_label_makes_no_definition_and_a_heading_ends_before_one(self):
        self.assertEqual(self.posted("[ ]: @someone"), "[ ]: @\u200bsomeone")
        self.assertEqual(self.posted("## H\n[a]: ./@b"), "## H\n[a]: ./@b")

    def test_a_link_text_may_hold_brackets_and_images_but_no_link(self):
        z = "@\u200b"
        for body in ("[a [b]](./@c)", "[![i](x)](./@c)", "[![i](./@x)](./@c)", "[a [b [c]]](./@d)"):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), body)
        for body, written in (("[[b](x)](@c)", f"[[b](x)]({z}c)"), ("[a [b][r]](@c)", f"[a [b][r]]({z}c)"),
                              ("[a [B]](@c)\n\n[b]: /u", f"[a [B]]({z}c)\n\n[b]: /u")):
            with self.subTest(body=body):
                self.assertEqual(self.posted(body), written)

    def test_a_comment_over_the_limit_is_shortened_and_says_so(self):
        sent = self.posted("start `@a` " + "x" * 70000)
        self.assertEqual(len(sent), 65536)
        self.assertTrue(sent.startswith("*Switchyard shortened this text"), sent[:80])
        self.assertIn("\n\nstart `@a` xxx", sent)
        # the cut falls inside a code span, whose `@` could then notify
        sent = self.posted("x" * 40000 + "\n\n`" + "y" * 40000 + " @b`")
        self.assertLessEqual(len(sent), 65536)
        self.assertTrue(sent.endswith(" @\u200bb`"), sent[-80:])
        # the zero-width spaces count too
        self.assertLessEqual(len(self.posted("@" * 40000)), 65536)

    def test_the_middle_of_a_long_comment_is_cut_and_its_end_stays(self):
        end = "Error: it broke.\nWARNING: look at the diff."
        for start in ("", "```\n", "<!-- "):          # what the first part leaves open does not take in the end
            with self.subTest(start=start):
                sent = self.posted(start + "x" * 70000 + "\n\n" + end)
                self.assertLessEqual(len(sent), 65536)
                self.assertTrue(sent.endswith("\n\n" + end), sent[-80:])
                self.assertIn("left out the middle", sent)
                self.assertNotIn("<!--", sent)
                if start == "```\n":
                    self.assertIn("x\n```\n\n*[…]", sent)

    def test_a_pull_request_takes_no_comment(self):
        self.fixtures[ISSUE] = ok(pull(7))
        self.assertIn("is a pull request", self.refused_op("comment", body="x"))
        self.assertEqual(self.writes(), [])

    def test_a_failing_write_exits_1_with_what_gh_said_and_the_retry_after(self):
        self.on()
        self.fixtures[f"POST {ISSUE}/comments"] = {"status": 403, "body": {"message": "secondary limit"},
                                                   "headers": {"Retry-After": "30"}}
        proc = self.run_adapter({"op": "comment", "project": PROJECT, "ref": "7", "body": "x"})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn(f"gh api --method POST {ISSUE}/comments", proc.stderr)
        self.assertIn("retry-after 30", proc.stderr)
        self.assertEqual(len(self.writes()), 1)


class SetState(Write):
    def test_the_new_label_is_added_and_then_the_other_status_labels_are_removed(self):
        self.on(labels=("bug", "Status:Backlog", "status:in-review", "status:elsewhere"))
        self.repository_has("status:in-progress")
        self.fixtures[ADD] = ok([])
        self.fixtures[f"DELETE {ISSUE}/labels/Status:Backlog"] = ok([])
        self.fixtures[f"DELETE {ISSUE}/labels/status:in-review"] = ok([])
        self.assertEqual(self.run_op("set_state", state="In Progress"), {})
        self.assertEqual(self.writes(), [("POST", f"{ISSUE}/labels", {"labels": ["status:in-progress"]}),
                                         ("DELETE", f"{ISSUE}/labels/Status:Backlog", None),
                                         ("DELETE", f"{ISSUE}/labels/status:in-review", None)])
        self.assert_json_on_stdin()
        times = [entry[3] for entry in self.logged_writes()]
        self.assertTrue(all(later - earlier >= 0.95 for earlier, later in zip(times, times[1:])), times)      # a second apart

    def test_a_status_label_the_repository_lacks_is_created_first(self):
        self.on()
        self.fixtures[f"POST {REPO}/labels"] = {"status": 201, "body": {"name": "status:backlog"}}
        self.fixtures[ADD] = ok([])
        self.run_op("set_state", state="Backlog")
        self.assertEqual(self.writes(), [("POST", f"{REPO}/labels", {"name": "status:backlog", "color": "ededed"}),
                                         ("POST", f"{ISSUE}/labels", {"labels": ["status:backlog"]})])

    def test_a_label_another_process_created_in_between_is_added_all_the_same(self):
        self.on()
        label = f"{REPO}/labels/status:backlog"
        missing = {"status": 404, "body": {"message": "Not Found"}}
        exists = {"status": 422, "body": {"message": "Validation Failed"}}
        self.fixtures[label] = [missing, ok({"name": "status:backlog"})]
        self.fixtures[f"POST {REPO}/labels"] = exists
        self.fixtures[ADD] = ok([])
        self.run_op("set_state", state="Backlog")
        self.assertEqual(self.writes()[-1], ("POST", f"{ISSUE}/labels", {"labels": ["status:backlog"]}))
        # a label that is still not there: the failure stands, and nothing is put on the issue
        self.fixtures[label] = missing
        os.remove(os.path.join(self.dir, "writes.log"))
        proc = self.run_adapter({"op": "set_state", "project": PROJECT, "ref": "7", "state": "Backlog"})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Validation Failed", proc.stderr)
        self.assertEqual([path for _, path, _ in self.writes()], [f"{REPO}/labels"])

    def test_todo_removes_the_status_labels_and_a_404_on_removal_is_success(self):
        self.on(labels=("status:in-review",))
        self.assertEqual(self.run_op("set_state", state="Todo"), {})          # no fixture for the DELETE: a 404
        self.assertEqual(self.writes(), [("DELETE", f"{ISSUE}/labels/status:in-review", None)])

    def test_another_error_on_removal_fails(self):
        self.on(labels=("status:in-review",))
        self.fixtures[f"DELETE {ISSUE}/labels/status:in-review"] = {"status": 500, "body": {"message": "boom"}}
        proc = self.run_adapter({"op": "set_state", "project": PROJECT, "ref": "7", "state": "Todo"})
        self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_the_state_the_issue_already_has_writes_nothing(self):
        self.on(labels=("status:in-progress",))
        self.run_op("set_state", state="In Progress")
        self.assertEqual(self.writes(), [])

    def test_a_closed_state_with_allow_closed_closes_and_removes_the_status_labels(self):
        for state, reason in (("Done", "completed"), ("Cancelled", "not_planned")):
            with self.subTest(state=state):
                for name in ("calls.log", "writes.log"):
                    if os.path.exists(os.path.join(self.dir, name)):
                        os.remove(os.path.join(self.dir, name))
                self.on(labels=("status:in-review",))
                self.fixtures[f"PATCH {ISSUE}"] = ok(issue(7, "closed", reason=reason))
                self.run_op("set_state", state=state, allow_closed=True)
                self.assertEqual(self.writes(), [("PATCH", ISSUE, {"state": "closed", "state_reason": reason}),
                                                 ("DELETE", f"{ISSUE}/labels/status:in-review", None)])

    def test_a_label_that_stays_on_a_closed_issue_is_reported_and_the_close_stands(self):
        self.on(labels=("status:in-review",))
        self.fixtures[f"PATCH {ISSUE}"] = ok(issue(7, "closed"))
        self.fixtures[f"DELETE {ISSUE}/labels/status:in-review"] = {"status": 500, "body": {"message": "boom"}}
        proc = self.run_adapter({"op": "set_state", "project": PROJECT, "ref": "7", "state": "Done", "allow_closed": True})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("is closed, but its label 'status:in-review' stays", proc.stderr)

    def test_no_request_closes_or_reopens_an_issue_without_allow_closed(self):
        self.on()
        for state in ("Done", "Cancelled"):
            for flag in ({}, {"allow_closed": False}, {"allow_closed": "yes"}, {"allow_closed": 1}):
                with self.subTest(state=state, flag=flag):
                    self.assertIn("never closes a task", self.refused_op("set_state", state=state, **flag))
        self.assertEqual(self.calls(), [])
        self.on("closed", body="<!-- switchyard-child w1/S1 -->", labels=("status:in-review",))
        for state in ("Backlog", "Todo", "In Progress", "In Review"):
            for flag in ({}, {"allow_closed": True}):          # nothing reopens, with the flag either
                with self.subTest(state=state, flag=flag):
                    self.assertIn("would reopen it", self.refused_op("set_state", state=state, **flag))
        self.assertIn("already closed", self.refused_op("set_state", state="Done", allow_closed=True))
        self.assertEqual(self.writes(), [])
        # the other writes on a closed issue say nothing about its state
        self.repository_has("agent-ready")
        self.fixtures[ADD] = ok([])
        self.fixtures[f"POST {ISSUE}/comments"] = {"status": 201, "body": {"id": 1}}
        self.fixtures[f"PATCH {ISSUE}"] = ok(issue(7, "closed"))
        self.run_op("comment", body="x")
        self.run_op("mark_ready", ready=True)
        self.run_op("update_child", title="t", brief="b", criteria=[])
        self.assertEqual(len(self.writes()), 3)
        for _, _, sent in self.writes():
            self.assertFalse({"state", "state_reason"} & set(sent))


class MarkReady(Write):
    def test_the_label_is_added_and_removed_by_itself(self):
        self.on(labels=("bug",))
        self.repository_has("agent-ready")
        self.fixtures[ADD] = ok([])
        self.run_op("mark_ready", ready=True)
        self.assertEqual(self.writes(), [("POST", f"{ISSUE}/labels", {"labels": ["agent-ready"]})])
        self.assert_json_on_stdin()
        self.on(labels=("bug", "Agent-Ready"))
        self.fixtures[f"DELETE {ISSUE}/labels/Agent-Ready"] = ok([])
        self.run_op("mark_ready", ready=False)
        self.assertEqual(self.writes()[1:], [("DELETE", f"{ISSUE}/labels/Agent-Ready", None)])

    def test_a_label_already_as_asked_writes_nothing_and_a_404_on_removal_is_success(self):
        self.on()
        self.assertEqual(self.run_op("mark_ready", ready=False), {})          # the issue lacks it
        self.on(labels=("agent-ready",))
        self.run_op("mark_ready", ready=True)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.run_op("mark_ready", ready=False), {})          # no fixture for the DELETE: a 404
        self.assertEqual(self.writes(), [("DELETE", f"{ISSUE}/labels/agent-ready", None)])


class CreateAndUpdate(Write):
    """The `create` and `update` ops (assistant.md 3.5)."""

    def test_create_makes_an_issue_with_no_parent_and_notifies_nobody(self):
        self.fixtures[f"POST {REPO}/issues"] = {"status": 201, "body": issue(12)}
        out = self.answer({"op": "create", "project": PROJECT, "title": "Ask @someone", "brief": "b", "criteria": ["c"], "kind": None,
                           "marker": "switchyard-assistant 0a1b"})
        self.assertEqual(out["ref"], "12")
        body = "b\n\n## Acceptance criteria\n\n1. c\n\n<!-- switchyard-assistant 0a1b -->"
        self.assertEqual(self.writes(), [("POST", f"{REPO}/issues", {"title": "Ask @\u200bsomeone", "body": body, "labels": []})])
        self.assert_json_on_stdin()

    def test_update_patches_only_what_it_is_given_and_keeps_a_marker(self):
        self.fixtures[f"PATCH {ISSUE}"] = ok(issue(7))
        self.on(body="Old.\n\n<!-- switchyard-child w1/S1 -->")
        self.run_op("update", title="New")
        self.run_op("update", brief="New @bob.", criteria=[])
        self.on(body="Mine.")          # an issue Switchyard did not make gets no marker
        self.run_op("update", brief="Other.", criteria=[])
        self.assertEqual([sent for _, _, sent in self.writes()],
                         [{"title": "New"}, {"body": "New @\u200bbob.\n\n<!-- switchyard-child w1/S1 -->"}, {"body": "Other."}])
        self.assertIn("given together", self.refused_op("update", brief="b"))


class CreateChild(Write):
    REQUEST = {"op": "create_child", "project": PROJECT, "parent_ref": "7", "title": "  Raise   the @limit ",
               "brief": "It gives up, says @someone.", "criteria": ["the deadline is 15 s", " @all  pass "], "kind": None,
               "marker": "switchyard-proposal r1/p1"}

    def made(self, **more):
        self.on(id=7007)
        self.fixtures[f"POST {REPO}/issues"] = {"status": 201, "body": issue(12, **more)}

    def test_the_child_is_made_with_its_parent_in_one_call(self):
        self.made()
        self.assertEqual(self.answer(self.REQUEST), {"ref": "12", "key": "GH-12", "url": "https://github.com/octo/demo/issues/12"})
        body = ("It gives up, says @\u200bsomeone.\n\n## Acceptance criteria\n\n1. the deadline is 15 s\n2. @\u200ball pass\n\n"
                "<!-- switchyard-proposal r1/p1 -->")
        self.assertEqual(self.writes(), [("POST", f"{REPO}/issues", {"title": "Raise the @\u200blimit", "body": body,
                                                                     "parent_issue_id": 7007, "labels": []})])
        self.assert_json_on_stdin()

    def test_the_brief_and_criteria_are_read_back_as_written(self):
        for brief in ("Plain.\n\nSecond.", "Strip `<!--` tags.\nAnd <!-- this --> too.", "```\nnot closed", "~~~~\n```\nstill open",
                      "## Acceptance criteria\n- not one of them", "", "[//]: # (keep the old flag)",
                      "Text.\n\n> - [comment]: <#> 'shown'\n[//]: #\n(on the next line)", '[a]: # "\n[b]: #\n"'):
            with self.subTest(brief=brief):
                self.made()
                self.answer(dict(self.REQUEST, brief=brief))
                sent = self.writes()[-1][2]["body"]
                self.assertNotIn("<!--", sent.removesuffix("<!-- switchyard-proposal r1/p1 -->"))
                task = self.fetch(issue(12, body=sent))
                self.assertEqual((task["criteria"], task["marker"]), (["the deadline is 15 s", "@all pass"], "switchyard-proposal r1/p1"))
                if brief.startswith("## "):
                    self.assertEqual(task["brief"], "\\" + brief)
                elif brief.startswith(("```", "~~~")):
                    self.assertEqual(task["brief"], f"{brief}\n{brief.split(chr(10))[0].split()[0]}")
                else:
                    self.assertEqual(task["brief"], brief)

    def test_a_criterion_that_begins_like_a_task_list_box_is_read_back_as_given(self):
        given = ["[x] is shown for a done one", "[ ] is shown for an open one", "[X]", "a [x] in the middle"]
        self.made()
        self.answer(dict(self.REQUEST, criteria=given))
        self.assertEqual(self.fetch(issue(12, body=self.writes()[-1][2]["body"]))["criteria"], given)

    def test_the_kind_label_goes_with_it_and_a_missing_one_refuses(self):
        self.made(labels=("kind:audit",))
        self.assertIn("no label named 'kind:audit'", self.refused(dict(self.REQUEST, kind="audit")))
        self.assertEqual(self.writes(), [])
        self.repository_has("kind:audit")
        self.answer(dict(self.REQUEST, kind="audit"))
        self.assertEqual(self.writes()[0][2]["labels"], ["kind:audit"])

    def test_a_kind_label_that_differs_in_case_refuses(self):
        self.made(labels=("Kind:audit",))
        label = f"{REPO}/labels/kind:audit"
        self.fixtures[label] = ok({"name": "kind:Audit"})
        self.assertIn("differs in case from the kind 'audit'", self.refused(dict(self.REQUEST, kind="audit")))
        self.assertEqual(self.writes(), [])
        self.fixtures[label] = ok({"name": "Kind:audit"})          # the prefix is matched without case
        self.answer(dict(self.REQUEST, kind="audit"))
        self.assertEqual(self.writes()[0][2]["labels"], ["Kind:audit"])

    def test_a_body_over_the_limit_is_shortened_and_keeps_the_criteria_and_the_marker(self):
        note = "*Switchyard shortened this text: it was over GitHub's limit of 65536 characters.*"
        self.made()
        self.answer(dict(self.REQUEST, brief="```\n" + "x" * 70000))          # the cut leaves a fence open
        sent = self.writes()[-1][2]["body"]
        self.assertLessEqual(len(sent), 65536)
        self.assertIn(f"x\n```\n\n{note}\n\n## Acceptance criteria", sent)
        task = self.fetch(issue(12, body=sent))
        self.assertEqual((task["criteria"], task["marker"]), (["the deadline is 15 s", "@all pass"], "switchyard-proposal r1/p1"))
        # criteria that do not fit on their own are shortened too
        self.made()
        self.answer(dict(self.REQUEST, criteria=["first", "y" * 70000, "last"]))
        sent = self.writes()[-1][2]["body"]
        self.assertEqual(len(sent), 65536)
        task = self.fetch(issue(12, body=sent))
        self.assertEqual((task["brief"], task["criteria"][0], len(task["criteria"]), task["marker"]),
                         (note, "first", 2, "switchyard-proposal r1/p1"))

    def test_a_kind_label_that_github_dropped_fails(self):
        self.made()
        self.repository_has("kind:audit")
        proc = self.run_adapter(dict(self.REQUEST, kind="audit"))
        self.assertEqual((proc.returncode, proc.stdout), (1, ""), proc.stderr)
        self.assertIn("#12 was made without the label 'kind:audit'", proc.stderr)

    def test_a_pull_request_has_no_children(self):
        self.fixtures[ISSUE] = ok(pull(7))
        self.assertIn("is a pull request", self.refused(self.REQUEST))
        self.assertEqual(self.writes(), [])


class UpdateChild(Write):
    def test_title_and_body_change_and_the_marker_stays(self):
        self.on(body="Old.\r\n\r\n<!-- switchyard-child w1/S1 -->")
        self.fixtures[f"PATCH {ISSUE}"] = ok(issue(7))
        self.assertEqual(self.run_op("update_child", title=" New  title ", brief="New.\nswitchyard-child x/y", criteria=["new"]), {})
        body = "New.\n\n## Acceptance criteria\n\n1. new\n\n<!-- switchyard-child w1/S1 -->"
        self.assertEqual(self.writes(), [("PATCH", ISSUE, {"title": "New title", "body": body})])
        self.assert_json_on_stdin()

    def test_an_issue_without_a_marker_is_not_changed(self):
        self.on(body="Written by a person.")
        self.assertIn("not made by Switchyard", self.refused_op("update_child", title="t", brief="b", criteria=[]))
        self.assertEqual(self.writes(), [])


class Projects(Adapter):
    def test_the_repositories_with_issues_from_every_page(self):
        second = "user/repos?per_page=100&page=2"
        self.fixtures["user/repos?per_page=100"] = ok([repo(), repo(full_name="octo/no-issues", has_issues=False)], Link=link(second))
        self.fixtures[API + second] = ok([repo(full_name="octo/more")])
        self.assertEqual(self.answer({"op": "projects"}),
                         {"projects": [{"id": "octo/demo", "name": "octo/demo"}, {"id": "octo/more", "name": "octo/more"}]})


if __name__ == "__main__":
    unittest.main()
