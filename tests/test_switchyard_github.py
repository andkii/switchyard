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

# A `gh` that logs its arguments and answers `gh api -i ... <path>` from fixtures.json; a path without one is a 404.
FAKE_GH = """#!{python}
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.log"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
with open(os.path.join(here, "fixtures.json")) as f:
    answer = json.load(f).get(sys.argv[-1], {{"status": 404, "body": {{"message": "Not Found"}}}})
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

    def test_a_public_repository_is_refused_and_the_message_says_why(self):
        self.fixtures[REPO] = ok(repo(private=False))
        for req in ({"op": "states"}, {"op": "list", "categories": ["unstarted"]}, {"op": "fetch", "ref": "1"},
                    {"op": "list_children", "ref": "1"}):
            with self.subTest(op=req["op"]):
                said = self.refused({**req, "project": PROJECT})
                self.assertIn("is a public repository", said)
                self.assertIn("change the text after it is approved", said)
        self.assertEqual(set(self.paths()), {REPO})          # no issue of it is read

    def test_a_repository_whose_visibility_is_not_private_is_refused(self):
        self.fixtures[REPO] = ok(repo(visibility="internal"))
        self.assertIn("has the visibility 'internal'", self.refused({"op": "states", "project": PROJECT}))
        self.fixtures[REPO] = ok(repo(visibility="private"))
        self.answer({"op": "states", "project": PROJECT})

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

    def test_bad_arguments_never_reach_gh_and_write_ops_are_refused(self):
        cases = [["not", "an", "object"], {"op": "delete", "project": PROJECT}, {"op": "states", "project": "../x"},
                 {"op": "states", "project": "octo/.."}, {"op": "states", "project": "octo/demo/issues"},
                 {"op": "states", "project": "octo/demo?x=1"}, {"op": "fetch", "project": PROJECT, "ref": "1/../2"},
                 {"op": "list_children", "project": PROJECT, "ref": 1},
                 {"op": "list", "project": PROJECT, "categories": []},
                 {"op": "list", "project": PROJECT, "categories": ["ready"]},
                 {"op": "list", "project": PROJECT, "categories": ["started"], "limit": 0}]
        cases += [{"op": op, "project": PROJECT, "ref": "1", "state": "Done", "allow_closed": True, "body": "x", "ready": True}
                  for op in ("comment", "set_state", "mark_ready", "create_child", "update_child")]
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
                                "brief": "Do it.", "criteria": [], "plan_approved": True, "marker": None})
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


class Projects(Adapter):
    def test_the_repositories_with_issues_from_every_page(self):
        second = "user/repos?per_page=100&page=2"
        self.fixtures["user/repos?per_page=100"] = ok([repo(), repo(full_name="octo/no-issues", has_issues=False)], Link=link(second))
        self.fixtures[API + second] = ok([repo(full_name="octo/more")])
        self.assertEqual(self.answer({"op": "projects"}),
                         {"projects": [{"id": "octo/demo", "name": "octo/demo"}, {"id": "octo/more", "name": "octo/more"}]})


if __name__ == "__main__":
    unittest.main()
