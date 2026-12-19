"""Tests for switchyard/configuration/schema.py: the models are the one declaration of the tables they cover (docs/designs/settings.md).
Run: python3 -m unittest discover -s tests -p "test_switchyard_schema.py" -v
"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from switchyard.configuration import config, schema  # noqa: E402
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
        self.assertEqual(config.parse_ask({}), config.AskConfig(model="sonnet", max_turns=15, seconds=180))
        self.assertEqual(config.parse_term({}), 4)


class Kinds(unittest.TestCase):
    """Design S10: a setting that names an entry of another table, or a name that others refer to, says so in its model (the page draws a select, or a name that is
    not changed). This lists them, so a change to one is deliberate; a field that should be annotated and is not is for the review to see."""
    EXPECTED = {("projects", "id"): ("identity", True), ("projects", "tracker"): ("refers_to", "trackers"), ("projects", "author"): ("refers_to", "agents"),
                ("projects", "default_kind"): ("refers_to", "pipelines")}

    def annotated(self):
        found = {}

        def walk(node, path):
            for key, prop in node.get("properties", {}).items():
                for kind in ("identity", "refers_to"):
                    if kind in prop:
                        found[path + (key,)] = (kind, prop[kind])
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
        schema_ = schema.json_schema()
        for path, (kind, value) in self.annotated().items():
            with self.subTest(path=path):
                if kind == "refers_to":
                    self.assertIn(value, config.SECTIONS)
                else:
                    self.assertEqual(schema_["properties"][path[0]]["items"]["properties"][path[1]]["type"], "string")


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
        self.refused(config.parse_ask, [1], r"^\[ask\] must be a table$")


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

    def test_the_states_of_a_project_agree(self):
        self.refused(r"^\[\[projects\]\] 'p': auto_dispatch needs state_in_progress and state_in_review", auto_dispatch=True)
        self.refused(r": state_in_progress and state_in_review must be different states", state_in_progress="Doing", state_in_review="Doing")
        self.refused(r": state_done must differ", state_in_progress="Doing", state_in_review="Review", state_done="Review")
        self.refused(r"\.state_done: must not be empty", state_done="  ")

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
