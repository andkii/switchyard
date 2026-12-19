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


if __name__ == "__main__":
    unittest.main()
