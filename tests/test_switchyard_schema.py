"""Tests for switchyard/configuration/schema.py: the models are the one declaration of the tables they cover (docs/designs/settings.md).
Run: python3 -m unittest discover -s tests -p "test_switchyard_schema.py" -v
"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.configuration import config, schema, settings  # noqa: E402
from switchyard.core import model  # noqa: E402


class Coverage(unittest.TestCase):
    """A section is declared once: by a model, or (until it moves) by the hand-written key set of `config.SECTIONS`."""

    def test_every_section_of_the_config_is_modelled_or_listed_as_not_yet(self):
        modelled = set(schema.Settings.model_fields)
        self.assertEqual(modelled | set(schema.UNMODELLED), set(config.SECTIONS))
        self.assertEqual(modelled & set(schema.UNMODELLED), set())

    def test_a_modelled_section_has_no_second_declaration_in_config_py(self):
        for name in schema.Settings.model_fields:
            with self.subTest(section=name):
                self.assertIsNone(config.SECTIONS[name])

    def test_every_field_has_a_label_for_the_page(self):
        def walk(node, path):
            for key, prop in node.get("properties", {}).items():
                with self.subTest(setting=".".join(path + [key])):
                    self.assertTrue(prop.get("title"))
                walk(prop, path + [key])
        walk(schema.json_schema(), [])

    def test_the_defaults_are_those_of_the_runtime_objects(self):
        limits = schema.Limits()
        self.assertEqual(limits.model_dump(), model.Limits().__dict__)
        self.assertEqual(config.parse_term({}), 4)
        self.assertEqual(config.parse_assistant({}), "sonnet")
        self.assertEqual(config.parse_assistant({"model": "opus"}), "opus")
        with self.assertRaisesRegex(config.ConfigError, r"^\[assistant\]\.model: "):
            config.parse_assistant({"model": "--add-dir"})              # never read as an option
        self.assertEqual(config.parse_retention({}), model.Retention())


class PipelinesWorkRubricsWorkflows(unittest.TestCase):
    CAPS = {"turns": 5, "seconds": 60}

    def stage(self, name, role="write", **more):
        return {"name": name, "role": role, "agent": "author", "prompt": "p.md", "caps": self.CAPS, **more}

    def pipeline(self, **changes):
        return config.validate(schema.Pipeline, {"output": "pr", "run_caps": self.CAPS, "stages": [self.stage("a"), self.stage("b", "read")], **changes}, "[pipelines.x]")

    def refused(self, pattern, parse, raw, where="[x]"):
        with self.assertRaisesRegex(config.ConfigError, pattern):
            config.validate(parse, raw, where)

    def test_a_pipeline_agrees_with_its_output(self):
        self.assertEqual(self.pipeline().output, "pr")
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: a report pipeline has read stages only$"):
            self.pipeline(output="report")
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: a pr pipeline needs a write stage$"):
            self.pipeline(stages=[self.stage("a", "read")])
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: stages: duplicate stage name$"):
            self.pipeline(stages=[self.stage("a"), self.stage("a", "read")])
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: proposals_from must name one of the pipeline's stages$"):
            self.pipeline(proposals_from="nope")
        self.assertEqual(self.pipeline(proposals_from="b").proposals_from, "b")

    def test_a_stage_continues_only_an_earlier_write_stage_of_its_own_agent(self):
        def pipeline(*stages):
            return self.pipeline(stages=list(stages))
        a, read = self.stage("a"), self.stage("r", "read")
        self.assertEqual(pipeline(a, read, self.stage("b", continues="a")).stages[2].continues, "a")
        cases = {
            "only a write stage may continue a session": (a, self.stage("b", "read", continues="a")),
            "the pipeline has no stage of that name": (a, self.stage("b", continues="nope")),
            "must name an earlier stage": (self.stage("b", continues="a"), a),
            "must name a write stage": (a, read, self.stage("b", continues="r")),
            r"must name a stage of the same agent \('claude', not 'author'\)": (a, self.stage("b", agent="claude", continues="a")),
        }
        for message, stages in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: stages 'b'\.continues '\w+': " + message + "$"):
                pipeline(*stages)
        with self.assertRaisesRegex(config.ConfigError, "must name an earlier stage"):          # itself
            pipeline(a, self.stage("b", continues="b"))

    def test_a_stage_is_judged_from_an_earlier_stage_and_only_when_it_has_a_condition(self):
        a, read = self.stage("a"), self.stage("r", "read")
        self.assertEqual(self.pipeline(stages=[a, read, self.stage("b", when="on_findings", since="r")]).stages[2].since, "r")
        cases = {
            "only a stage that runs on findings or after a fix takes it": (a, self.stage("b", since="a")),
            "must name an earlier stage": (self.stage("b", when="on_findings", since="a"), a),
        }
        for message, stages in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]: stages 'b'\.since 'a': " + message + "$"):
                self.pipeline(stages=list(stages))
        with self.assertRaisesRegex(config.ConfigError, "must name an earlier stage"):          # no such stage
            self.pipeline(stages=[a, self.stage("b", when="after_fix", since="nope")])

    def test_a_stage_with_an_unknown_role_is_refused_with_its_path(self):
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]\.stages\[0\]\.role: Input should be 'write' or 'read'$"):
            self.pipeline(stages=[self.stage("a", "root")])

    def test_a_stage_takes_its_choices_from_the_declared_values(self):
        with self.assertRaisesRegex(config.ConfigError, r"^\[pipelines\.x\]\.stages\[1\]\.when: Input should be 'always', 'on_findings' or 'after_fix'$"):
            self.pipeline(stages=[self.stage("a"), self.stage("b", "read", when="never")])
        with self.assertRaisesRegex(config.ConfigError, r"\.stages\[0\]\.effort: Input should be 'low', 'medium', 'high', 'xhigh' or 'max'"):
            self.pipeline(stages=[self.stage("a", effort="extreme")])
        with self.assertRaisesRegex(config.ConfigError, r"\.stages\[0\]\.model: String should match pattern"):
            self.pipeline(stages=[self.stage("a", model="-rf")])
        with self.assertRaisesRegex(config.ConfigError, r"\.stages\[0\]\.caps\.turns: Input should be greater than 0"):
            self.pipeline(stages=[self.stage("a", caps={"turns": 0, "seconds": 5})])

    def test_work_takes_a_rule_for_choosing_by_usage_and_size(self):
        work = config.validate(schema.Work, {"model": "opus", "auto": {"low": {"model": "sonnet"}, "low_at_pct": 80, "high_at_criteria": 5}}, "[work.design]")
        self.assertEqual((work.auto.low.model, work.auto.low_at_pct, work.auto.high_at_criteria), ("sonnet", 80.0, 5))
        self.refused(r"^\[work\.design\]\.auto\.low_at_pct: Input should be greater than or equal to 1$", schema.Work, {"auto": {"low_at_pct": 0}}, "[work.design]")
        self.refused(r"\.auto\.high_at_criteria: Input should be greater than or equal to 1", schema.Work, {"auto": {"high_at_criteria": 0}}, "[work.design]")

    def test_a_rubric_has_dimensions_with_unique_lower_case_ids(self):
        dim = {"id": "fit", "question": "Does it fit?", "high_means": "every part maps"}
        self.assertEqual(config.validate(schema.Rubric, {"dimensions": [dim]}, "[rubrics.r]").dimensions[0].id, "fit")
        self.refused(r"^\[rubrics\.r\]: dimensions: duplicate id$", schema.Rubric, {"dimensions": [dim, dim]}, "[rubrics.r]")
        self.refused(r"\.dimensions\[0\]\.id: String should match pattern", schema.Rubric, {"dimensions": [{**dim, "id": "Fit"}]}, "[rubrics.r]")
        self.refused(r"\.dimensions\[0\]\.question: must not be empty", schema.Rubric, {"dimensions": [{**dim, "question": " "}]}, "[rubrics.r]")

    def test_a_workflow_lists_design_first_and_each_phase_once(self):
        design, implement = {"name": "design", "pipeline": "d"}, {"name": "implement", "pipeline": "i"}
        self.assertEqual(config.validate(schema.Workflow, {"phases": [design, implement]}, "[workflows.w]").max_revisions, 3)
        self.refused(r"^\[workflows\.w\]: phases must list each of design and implement at most once, design first$", schema.Workflow, {"phases": [implement, design]}, "[workflows.w]")
        self.refused(r"^\[workflows\.w\]: phases must list each", schema.Workflow, {"phases": [design, design]}, "[workflows.w]")
        self.refused(r"\.design_dir: must be a relative path of plain segments", schema.Workflow, {"phases": [design], "design_dir": "../x"}, "[workflows.w]")
        self.refused(r"\.phases\[0\]\.name: Input should be 'design' or 'implement'", schema.Workflow, {"phases": [{"name": "review", "pipeline": "d"}]}, "[workflows.w]")


class Kinds(unittest.TestCase):
    """Design S10: a setting that names an entry of another table, or a name that others refer to, says so in its model (the page draws a select, or a name that is
    not changed). This lists them, so a change to one is deliberate; a field that should be annotated and is not is for the review to see."""
    EXPECTED = {("projects", "id"): ("identity", True), ("projects", "tracker"): ("refers_to", "trackers"), ("projects", "author"): ("refers_to", "agents"),
                ("projects", "default_kind"): ("refers_to", "pipelines"),
                ("pipelines", "output"): ("identity", True), ("pipelines", "stages", "name"): ("identity", True), ("pipelines", "stages", "agent"): ("refers_to", "agents"),
                ("pipelines", "stages", "continues"): ("refers_to", "stages"), ("pipelines", "stages", "since"): ("refers_to", "stages"),
                ("pipelines", "proposals_from"): ("refers_to", "stages"), ("rubrics", "dimensions", "id"): ("identity", True),
                ("workflows", "phases", "name"): ("identity", True), ("workflows", "phases", "pipeline"): ("refers_to", "pipelines"), ("workflows", "phases", "rubric"): ("refers_to", "rubrics")}

    def annotated(self):
        found, self.types = {}, {}

        def walk(node, path):
            for key, prop in node.get("properties", {}).items():
                for kind in ("identity", "refers_to"):
                    if kind in prop:
                        found[path + (key,)] = (kind, prop[kind])
                        self.types[path + (key,)] = prop.get("type")
                        self.here = getattr(self, "here", set()) | ({path + (key,)} if prop.get("here") else set())
                walk(prop, path + (key,))
            if isinstance(node.get("items"), dict):
                walk(node["items"], path)
            if isinstance(node.get("additionalProperties"), dict):
                walk(node["additionalProperties"], path)
        walk(schema.json_schema(), ())
        return found

    def test_the_settings_that_refer_to_something_are_the_ones_listed(self):
        self.assertEqual(self.annotated(), self.EXPECTED)

    def test_a_reference_names_a_table_of_the_config_and_an_identity_is_a_string(self):
        for path, (kind, value) in self.annotated().items():
            with self.subTest(path=path):
                if kind == "refers_to":
                    if path in self.here:                   # a table inside the same entry: a pipeline's own stages
                        self.assertEqual(value, "stages")
                    else:
                        self.assertIn(value, config.SECTIONS)
                else:
                    self.assertEqual(self.types[path], "string")


class StallSeconds(unittest.TestCase):
    def test_the_quiet_time_before_a_stage_is_flagged_is_a_limit_with_a_default_and_a_bound(self):
        self.assertEqual(config.parse_limits({}).stall_seconds, 300)
        self.assertEqual(config.parse_limits({"stall_seconds": 90}).stall_seconds, 90)
        with self.assertRaisesRegex(config.ConfigError, r"^\[limits\]\.stall_seconds: Input should be greater than 0$"):
            config.parse_limits({"stall_seconds": 0})


class Problems(unittest.TestCase):
    """A save that fails names each wrong setting (`ConfigError.problems`), by the path the page draws it at."""

    def problems(self, parse, raw, *args):
        with self.assertRaises(config.ConfigError) as caught:
            parse(raw, *args)
        return caught.exception.problems

    def test_a_stage_is_named_by_its_name_and_a_phase_by_its_place(self):
        caps = {"turns": 5, "seconds": 60}
        raw = {"deliver": {"output": "pr", "run_caps": caps, "stages": [
            {"name": "author", "role": "write", "agent": "author", "prompt": "p", "caps": caps},
            {"name": "review", "role": "read", "agent": "author", "prompt": "p", "caps": caps, "when": "never"}]}}
        self.assertEqual(self.problems(config.parse_pipelines, raw, {}),
                         [{"path": ["pipelines", "deliver", "stages", "review", "when"], "message": "Input should be 'always', 'on_findings' or 'after_fix'"}])
        phases = {"feature": {"phases": [{"name": "design", "pipeline": "d"}, {"name": "review", "pipeline": "d"}]}}
        self.assertEqual(self.problems(config.parse_workflows, phases, {"d": object()}, {}),
                         [{"path": ["workflows", "feature", "phases", 1, "name"], "message": "Input should be 'design' or 'implement'"}])

    def test_every_wrong_setting_of_a_table_is_listed_and_a_missing_or_unknown_key_marks_its_table(self):
        found = self.problems(config.parse_limits, {"max_parallel": 0, "bogus": 1})
        self.assertEqual({tuple(p["path"]): p["message"] for p in found},
                         {("limits",): "unknown key bogus", ("limits", "max_parallel"): "Input should be greater than 0"})
        self.assertEqual(self.problems(config.parse_limits, {"max_parallel": "x"})[0]["path"], ["limits", "max_parallel"])

    def test_a_rule_that_spans_tables_has_no_problems_and_keeps_its_text(self):
        with self.assertRaisesRegex(config.ConfigError, "is not a pipeline in") as caught:
            config.parse_workflows({"feature": {"phases": [{"name": "design", "pipeline": "nope"}]}}, {}, {})
        self.assertEqual(caught.exception.problems, [])


class KeyedLists(unittest.TestCase):
    """The overlay merges a list of tables by its key (settings.KEYED) so one entry can be changed, added or removed; the key is the entry's identity field. A list that
    is not keyed is replaced whole by the overlay (a workflow's phases: an overlay may drop the built-in design phase), and the page edits it as cards."""
    REPLACED_WHOLE = {("workflows", "*", "phases"), ("rubrics", "*", "dimensions")}

    def lists_of_tables(self):
        found = {}

        def walk(node, path):
            for key, prop in node.get("properties", {}).items():
                items = prop.get("items")
                if prop.get("type") == "array" and isinstance(items, dict) and "properties" in items:
                    ids = [k for k, v in items["properties"].items() if v.get("identity")]
                    self.assertEqual(len(ids), 1, f"{'.'.join(path + (key,))}: one identity field names an entry")
                    found[path + (key,)] = ids[0]
                    walk(items, path + (key,))
                elif isinstance(prop.get("additionalProperties"), dict):
                    walk(prop["additionalProperties"], path + (key, "*"))
                else:
                    walk(prop, path + (key,))
        walk(schema.json_schema(), ())
        return found

    def test_every_list_of_tables_is_merged_by_its_identity_field_or_replaced_whole(self):
        found = self.lists_of_tables()
        self.assertEqual({p: k for p, k in found.items() if p not in self.REPLACED_WHOLE}, settings.KEYED)
        self.assertEqual(set(found) & self.REPLACED_WHOLE, self.REPLACED_WHOLE)


class JsonSchema(unittest.TestCase):
    def test_no_reference_is_left_for_the_page_to_resolve(self):
        text = repr(schema.json_schema())
        self.assertNotIn("$ref", text)
        self.assertNotIn("$defs", text)

    def test_a_nested_table_is_inlined_with_its_bounds_and_the_hint_of_its_use(self):
        ceiling = schema.json_schema()["properties"]["usage"]["properties"]["ceiling_pct"]
        self.assertEqual(sorted(ceiling["properties"]), ["five_hour", "seven_day"])
        self.assertEqual(ceiling["properties"]["five_hour"]["exclusiveMinimum"], 0)
        self.assertEqual(ceiling["properties"]["five_hour"]["maximum"], 100)
        self.assertEqual(ceiling["title"], "Usage ceilings")

    def test_a_choice_of_names_is_in_the_schema(self):
        per_agent = schema.json_schema()["properties"]["limits"]["properties"]["max_parallel_per_agent"]
        self.assertEqual(per_agent["propertyNames"]["enum"], list(model.AGENT_NAMES))


class Errors(unittest.TestCase):
    """A value the schema refuses is refused with the path of the field (the settings page marks that row)."""

    def refused(self, parse, raw, pattern):
        with self.assertRaisesRegex(config.ConfigError, pattern):
            parse(raw)

    def test_a_port_out_of_range(self):
        self.refused(config.parse_server, {"port": 70000}, r"^\[server\]\.port: Input should be less than or equal to 65535$")

    def test_a_value_of_another_type_is_not_converted(self):
        self.refused(config.parse_server, {"port": "8790"}, r"^\[server\]\.port: Input should be a valid integer")
        self.refused(config.parse_usage, {"ceiling_pct": {"five_hour": True, "seven_day": 85}, "max_age_s": 900}, r"^\[usage\]\.ceiling_pct\.five_hour: ")

    def test_an_entry_of_a_table_of_names_names_its_key(self):
        self.refused(config.parse_limits, {"max_parallel_per_agent": {"claude": 0}}, r"^\[limits\]\.max_parallel_per_agent\.claude: Input should be greater than 0$")
        self.refused(config.parse_limits, {"max_parallel_per_agent": {"gemini": 1}}, r"^\[limits\]\.max_parallel_per_agent\.gemini")

    def test_an_unknown_key_and_a_missing_one(self):
        self.refused(config.parse_usage, {"ceiling_pct": {"five_hour": 80, "seven_day": 85, "hourly": 1}, "max_age_s": 900},
                     r"^\[usage\]\.ceiling_pct: unknown key\(s\) hourly$")
        self.refused(config.parse_usage, {"max_age_s": 900}, r"^\[usage\]: missing ceiling_pct$")

    def test_a_table_that_is_not_a_table(self):
        self.refused(config.parse_term, [1], r"^\[term\] must be a table$")


class ProjectsAgentsTrackers(unittest.TestCase):
    PROJECT = {"id": "p", "repo": "/r", "default_branch": "main", "tracker": "t", "tracker_project": "P"}

    def project(self, **changes):
        return config.validate(schema.Project, {**self.PROJECT, **changes}, "[[projects]] 'p'")

    def refused(self, pattern, **changes):
        with self.assertRaisesRegex(config.ConfigError, pattern):
            self.project(**changes)

    def test_a_project_with_only_what_it_needs_takes_the_defaults(self):
        project = self.project()
        self.assertEqual((project.author, project.default_kind, project.worktree_dir, project.branch), ("claude", "deliver", ".claude/worktrees", "agent/{key}-{run8}"))

    def test_the_worktree_directory_stays_inside_the_repository(self):
        self.refused(r"^\[\[projects\]\] 'p'\.worktree_dir: must be relative to the repository and stay inside it$", worktree_dir="../out")
        self.refused(r"\.worktree_dir: must be relative", worktree_dir="/abs")

    def test_the_branch_template_names_the_run(self):
        self.refused(r"\.branch: must contain \{run8\}", branch="agent/{key}")
        self.refused(r"\.branch: must contain \{run8\}", branch="agent/{run8:>3}")
        self.refused(r"\.branch: is not a valid template", branch="agent/{run8")
        self.assertEqual(self.project(branch="x/{key}/{run8}").branch, "x/{key}/{run8}")

    def test_worktree_setup_is_a_list_of_commands(self):
        self.assertEqual(self.project(worktree_setup=[["npm", "ci"]]).worktree_setup, [["npm", "ci"]])
        self.refused(r"\.worktree_setup\[0\]: List should have at least 1 item", worktree_setup=[[]])
        self.refused(r"\.worktree_setup\[0\]\[1\]: String should have at least 1 character", worktree_setup=[["npm", ""]])

    def test_a_project_declares_its_tests_as_an_argv_and_has_none_by_default(self):
        self.assertIsNone(self.project().tests)
        tests = self.project(tests={"command": ["runner", "--all"], "timeout_s": 900}).tests
        self.assertEqual((tests.command, tests.cwd, tests.timeout_s, tests.max_output_bytes, tests.env, tests.kind, tests.sandbox, tests.network),
                         (["runner", "--all"], ".", 900, 20000, [], "process", "bwrap", False))

    def test_the_tests_setting_refuses_a_shell_string_an_unbuilt_kind_and_a_path_outside_the_worktree_with_the_fields_path(self):
        self.refused(r"^\[\[projects\]\] 'p'\.tests\.command: Input should be a valid list", tests={"command": "runner --all"})
        self.refused(r"\.tests\.command: List should have at least 1 item", tests={"command": []})
        self.refused(r"\.tests\.command\[1\]: String should have at least 1 character", tests={"command": ["runner", ""]})
        self.refused(r"\.tests\.kind: Input should be 'process'", tests={"command": ["r"], "kind": "container"})
        self.refused(r"\.tests\.cwd: must be relative to the repository and stay inside it", tests={"command": ["r"], "cwd": "../out"})
        self.refused(r"\.tests\.sandbox: Input should be 'bwrap' or 'none'", tests={"command": ["r"], "sandbox": "docker"})
        self.refused(r"\.tests\.timeout_s: Input should be less than or equal to 3600", tests={"command": ["r"], "timeout_s": 7200})
        self.refused(r"\.tests\.env\[0\]: String should match pattern", tests={"command": ["r"], "env": ["lower"]})

    def test_the_tests_setting_takes_named_checks_and_refuses_a_bad_one_with_the_fields_path(self):
        tests = self.project(tests={"command": ["r"], "checks": [{"name": "types", "command": ["t"]}, {"name": "lint-2_x", "command": ["l", "."]}]}).tests
        self.assertEqual([(c.name, c.command) for c in tests.checks], [("types", ["t"]), ("lint-2_x", ["l", "."])])
        self.assertEqual(self.project(tests={"command": ["r"]}).tests.checks, [])

        def refused(pattern, *checks):
            self.refused(pattern, tests={"command": ["r"], "checks": list(checks)})

        for bad in ("Types", "1types", "a b", "", "t" * 33, "types\n"):
            refused(r"\.tests\.checks\[0\]\.name: String should match pattern", {"name": bad, "command": ["t"]})
        refused(r"\.tests\.checks\[0\]\.name: 'tests' is the name of the command itself", {"name": "tests", "command": ["t"]})
        refused(r"\.tests\.checks: \[1\]\.name 'types' is used twice", {"name": "types", "command": ["t"]}, {"name": "types", "command": ["u"]})
        refused(r"\.tests\.checks\[0\]\.command: Input should be a valid list", {"name": "types", "command": "t --all"})
        refused(r"\.tests\.checks\[0\]\.command: List should have at least 1 item", {"name": "types", "command": []})

    def test_the_states_of_a_project_agree(self):
        self.refused(r"^\[\[projects\]\] 'p': auto_dispatch needs state_in_progress and state_in_review", auto_dispatch=True)
        self.refused(r": state_in_progress and state_in_review must be different states", state_in_progress="Doing", state_in_review="Doing")
        self.refused(r": state_done must differ", state_in_progress="Doing", state_in_review="Review", state_done="Review")
        self.refused(r"\.state_done: must not be empty", state_done="  ")
        self.refused(r"auto_done needs state_done", auto_done=True)

    def test_a_tool_of_the_fixed_forbidden_set_is_refused_with_its_position(self):
        with self.assertRaisesRegex(config.ConfigError, r"^\[agents\.claude\]\.roles\.write\.allow\[1\]: 'Bash' .*fixed forbidden set"):
            config.validate(schema.Agent, {"command": "c", "roles": {"write": {"allow": ["Read", "Bash"]}}}, "[agents.claude]")
        with self.assertRaisesRegex(config.ConfigError, r"\.roles\.read\.allow\[0\]: 'Edit' .*read role is read-only"):
            config.validate(schema.Agent, {"command": "c", "roles": {"read": {"allow": ["Edit"]}}}, "[agents.claude]")

    def test_a_tracker_command_is_a_list_of_non_empty_strings(self):
        with self.assertRaisesRegex(config.ConfigError, r"^\[trackers\.t\]\.command\[1\]: String should have at least 1 character"):
            config.validate(schema.Tracker, {"command": ["python3", ""]}, "[trackers.t]")


if __name__ == "__main__":
    unittest.main()
