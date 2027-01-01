"""Tests for model and effort per kind of work (P2g, docs/designs/workflow.md 5E): the [work.<kind>] table, precedence, `auto`,
what is recorded, the store migration and the settings guard. The runner and the fake `claude` are those of test_switchyard_runner."""
import copy
import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config, defaults, schema, settings
from switchyard.agents import selftest
from switchyard.runs import runner, store  # noqa: E402
from switchyard.agents.drivers import claude  # noqa: E402
from switchyard.core.model import AutoRule as AutoRuleOf  # noqa: E402
from test_switchyard_runner import Base, PASS  # noqa: E402
from test_switchyard_runs import raw_config  # noqa: E402

AUTO = {"low": {"model": "haiku", "effort": "low"}, "high": {"model": "opus", "effort": "max"}, "low_at_pct": 50, "high_at_criteria": 2}


def argv_of(record):
    a = record["argv"]
    return {flag: a[a.index(flag) + 1] for flag in ("--model", "--effort") if flag in a}


class Parse(unittest.TestCase):
    """AC1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = raw_config(self.tmp.name)
        config.parse(copy.deepcopy(self.raw))                  # the base is valid, so a refusal below is the edit's

    def parsed(self, edit):
        raw = copy.deepcopy(self.raw)
        edit(raw)
        return config.parse(raw)

    def rejected(self, edit):
        with self.assertRaises(config.ConfigError):
            self.parsed(edit)

    def test_the_six_kinds_with_model_effort_and_auto(self):
        cfg = self.parsed(lambda r: r.update(work={k: {"model": "sonnet", "effort": "high", "auto": AUTO} for k in schema.WORK_KINDS}))
        self.assertEqual(sorted(cfg.work), sorted(schema.WORK_KINDS))
        row = cfg.work["review"]
        self.assertEqual((row.model, row.effort, row.auto.low, row.auto.high, row.auto.low_at_pct, row.auto.high_at_criteria),
                         ("sonnet", "high", AUTO["low"], AUTO["high"], 50.0, 2))
        self.assertEqual(self.parsed(lambda r: r.update(work={"fix": {"auto": {}}})).work["fix"].auto.low_at_pct, None)
        self.assertEqual(self.parsed(lambda r: None).work, {})

    def test_a_stage_takes_a_kind_of_work(self):
        cfg = self.parsed(lambda r: r["pipelines"]["deliver"]["stages"][0].update(work="implement"))
        self.assertEqual(cfg.pipelines["deliver"].stages[0].work, "implement")
        self.rejected(lambda r: r["pipelines"]["deliver"]["stages"][0].update(work="coding"))
        self.rejected(lambda r: r["pipelines"]["deliver"]["stages"][0].update(work=3))

    def test_each_bad_value_is_refused(self):
        bad = [
            {"nope": {"model": "x"}}, {"fix": {"colour": "x"}}, {"fix": {"auto": {"colour": 1}}}, {"fix": {"auto": {"low": {"colour": "x"}}}},
            {"fix": {"auto": {"high": {"speed": "x"}}}}, {"fix": {"model": ""}}, {"fix": {"effort": ""}}, {"fix": {"model": 3}}, {"fix": "x"}, {"fix": {"auto": 3}},
            {"fix": {"model": "-x"}}, {"fix": {"model": "a b"}}, {"fix": {"model": "--model"}}, {"fix": {"model": "a\nb"}},
            {"fix": {"effort": "extreme"}}, {"fix": {"effort": "HIGH"}},
            {"fix": {"auto": {"low": {"model": "-x"}}}}, {"fix": {"auto": {"high": {"effort": "x"}}}}, {"fix": {"auto": {"low": "x"}}},
            {"fix": {"auto": {"low_at_pct": 0}}}, {"fix": {"auto": {"low_at_pct": 101}}}, {"fix": {"auto": {"low_at_pct": True}}},
            {"fix": {"auto": {"low_at_pct": "60"}}}, {"fix": {"auto": {"high_at_criteria": 0}}}, {"fix": {"auto": {"high_at_criteria": 2.5}}},
            {"fix": {"auto": {"high_at_criteria": True}}}, {"fix": {"auto": {"high_at_criteria": "3"}}},
        ]
        for work in bad:
            with self.subTest(work=work):
                self.rejected(lambda r: r.update(work=work))
        self.rejected(lambda r: r.update(work=[]))

    def test_a_stages_own_model_and_effort_are_checked_too(self):
        for key, value in (("model", "-x"), ("model", "a b"), ("model", ""), ("effort", "extreme"), ("effort", "")):
            with self.subTest(key=key, value=value):
                self.rejected(lambda r: r["pipelines"]["deliver"]["stages"][0].update({key: value}))
        for value in ("sonnet", "claude-sonnet-5-5", "opus[1m]", "a.b:c_d", "claude-3-5-sonnet@20240620", "arn:aws:bedrock:r:1:profile/x"):
            self.parsed(lambda r: r["pipelines"]["deliver"]["stages"][0].update(model=value))


class Choose(Base):
    """AC2 and AC3: the argv a fake `claude` records, and the stage row."""

    def make_work(self, work, stage_edit=None):
        def edit(raw):
            raw["work"] = work
            for st in raw["pipelines"]["deliver"]["stages"]:
                st["work"] = {"author": "implement", "review": "review", "fix": "fix", "final_check": "check"}[st["name"]]
            for st in raw["pipelines"]["investigate"]["stages"]:
                st["work"] = {"investigate": "investigate", "criteria_check": "check"}[st["name"]]
            if stage_edit:
                stage_edit(raw)
        return self.make(edit)

    def usage(self, r, pct, window="five_hour", observed_at=None, resets_at=None):
        now = r.clock()
        r.store.event("usage", {"agent": "claude", "window": window, "used_pct": pct, "resets_at": resets_at or int(now) + 3600,
                                "source": "claude_rate_limit_event", "observed_at": observed_at or int(now)})

    def runs_of(self, r, ref):
        return r.store.runs_of("ex", ref)[0]["id"]

    def rows(self, r, run_id):
        return {s["name"]: s for s in r.store.stages(run_id)}

    def test_the_row_gives_model_and_effort_and_a_stage_wins_per_value(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high"}, "review": {"model": "opus"}},
                           lambda raw: raw["pipelines"]["deliver"]["stages"][1].update(effort="low"))
        self.behavior({"review": {"text": PASS}, "author": {}})
        run, run_id = self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "sonnet", "--effort": "high"})
        self.assertEqual(argv_of(self.records("review")[0]), {"--model": "opus", "--effort": "low"})       # model from the row, effort from the stage
        rows = self.rows(r, run_id)
        self.assertEqual((rows["author"]["model"], rows["author"]["effort"], rows["author"]["model_reason"]), ("sonnet", "high", None))

    def test_a_stages_own_value_beats_the_row_and_no_value_anywhere_passes_nothing(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high"}},
                           lambda raw: raw["pipelines"]["deliver"]["stages"][0].update(model="haiku"))
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "haiku", "--effort": "high"})
        self.assertEqual(argv_of(self.records("review")[0]), {})                              # no row for review: the CLI's default applies
        self.assertEqual(self.records("review")[0]["argv"].count("--model"), 0)

    def test_a_stage_without_work_takes_nothing_from_the_table(self):
        r = self.make_work({"implement": {"model": "sonnet"}}, lambda raw: raw["pipelines"]["deliver"]["stages"][0].pop("work"))
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {})

    def test_usage_at_or_over_the_threshold_takes_low_and_wins_over_size(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high", "auto": AUTO}})
        self.usage(r, 50)
        self.usage(r, 5, "seven_day")
        self.behavior({"review": {"text": PASS}})
        run, run_id = self.run_to_end(r, "1")                    # task 1 has two criteria: size would say high
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "haiku", "--effort": "low"})
        reason = self.rows(r, run_id)["author"]["model_reason"]
        self.assertTrue(reason.startswith("usage: five_hour 50%"), reason)

    def test_below_the_threshold_size_takes_high_and_else_the_base(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high", "auto": AUTO}})
        self.usage(r, 49.9)
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")                      # two criteria: at least high_at_criteria
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "opus", "--effort": "max"})
        self.assertTrue(self.rows(r, run_id)["author"]["model_reason"].startswith("size: 2 criteria"))
        self.run_to_end(r, "2")                                  # one criterion: the base
        self.assertEqual(argv_of(self.records("author")[1]), {"--model": "sonnet", "--effort": "high"})

    def test_a_stale_or_reset_reading_does_not_trigger_low(self):
        r = self.make_work({"implement": {"model": "sonnet", "auto": dict(AUTO, high_at_criteria=9)}})
        # a minute past each limit, not seconds: the wall clock can be stepped back while the run goes (by 7 s in one seen on WSL2)
        self.usage(r, 70, observed_at=int(r.clock()) - r.config.usage.max_age_s - 60)
        self.usage(r, 70, "seven_day", resets_at=int(r.clock()) - 60)
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "sonnet"})
        self.assertEqual(self.rows(r, run_id)["author"]["model_reason"], "base")

    def test_a_stages_own_values_are_never_changed_by_auto(self):
        r = self.make_work({"implement": {"auto": AUTO}}, lambda raw: raw["pipelines"]["deliver"]["stages"][0].update(model="haiku", effort="medium"))
        self.usage(r, 70)
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "haiku", "--effort": "medium"})
        self.assertEqual(self.rows(r, run_id)["author"]["model_reason"], "base")           # auto changed nothing

    def test_a_value_auto_does_not_name_keeps_the_base(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high", "auto": {"low": {"model": "haiku"}, "low_at_pct": 50}}})
        self.usage(r, 70)
        self.behavior({"review": {"text": PASS}})
        self.run_to_end(r, "1")
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "haiku", "--effort": "high"})

    def test_a_failure_while_choosing_loses_auto_only_the_rows_values_still_apply(self):
        r = self.make_work({"implement": {"model": "sonnet", "effort": "high", "auto": AUTO}})
        real = r.fresh_readings

        def broken(agent, usage=None):           # the usage gate reads fine; only `auto` hits the unusable reading
            if sys._getframe(1).f_code.co_name == "choose_model":
                raise TypeError("a reading without used_pct")
            return real(agent, usage)

        r.fresh_readings = broken
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")      # two criteria: the size rule alone still applies
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "opus", "--effort": "max"})
        r.config.work["implement"] = dataclasses.replace(r.config.work["implement"], auto=dataclasses.replace(AutoRuleOf(), low=AUTO["low"], low_at_pct=50.0))
        self.run_to_end(r, "2")
        self.assertEqual(argv_of(self.records("author")[1]), {"--model": "sonnet", "--effort": "high"})
        self.assertEqual(self.rows(r, self.runs_of(r, "2"))["author"]["model_reason"], "base")

    def test_a_usage_rule_that_changes_nothing_leaves_the_size_rule_its_turn(self):
        auto = {"low": {"model": "haiku"}, "high": {"effort": "max"}, "low_at_pct": 50, "high_at_criteria": 2}
        r = self.make_work({"implement": {"auto": auto}}, lambda raw: raw["pipelines"]["deliver"]["stages"][0].update(model="sonnet"))
        self.usage(r, 70)
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")                      # low would only change the model, which the stage owns
        self.assertEqual(argv_of(self.records("author")[0]), {"--model": "sonnet", "--effort": "max"})
        self.assertTrue(self.rows(r, run_id)["author"]["model_reason"].startswith("size"))

    def test_an_empty_auto_never_changes_the_base_and_a_row_without_auto_has_no_reason(self):
        r = self.make_work({"implement": {"model": "sonnet", "auto": {}}, "review": {"model": "opus"}})
        self.usage(r, 70)
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        rows = self.rows(r, run_id)
        self.assertEqual((rows["author"]["model"], rows["author"]["model_reason"]), ("sonnet", "base"))
        self.assertEqual((rows["review"]["model"], rows["review"]["model_reason"]), ("opus", None))

    def test_an_answer_stage_reuses_the_resumed_stages_values_and_does_not_ask_auto_again(self):
        r = self.make_work({"investigate": {"model": "sonnet", "effort": "high", "auto": AUTO}})
        self.behavior({"investigate": {"texts": ["## Questions for the owner\nwhich file?", "found it"]},
                       "answers": {"text": "Q1: PASS cited\nQ2: PASS cited\n## Findings\n"}})
        out = r.dispatch("ex", "3", wait=True)
        run_id = out["run_id"]
        self.assertEqual(r.store.run(run_id)["outcome"], None)
        first = self.rows(r, run_id)["investigate"]
        self.assertTrue(first["model_reason"].startswith("size"))                           # two criteria
        self.usage(r, 70)                                                                    # now usage says low: not asked again
        self.assertNotIn("error", r.answer(run_id, "the first one"))
        r.join(run_id, 60)
        resumed = self.rows(r, run_id)["answer:investigate"]
        self.assertEqual((resumed["model"], resumed["effort"], resumed["model_reason"]), (first["model"], first["effort"], first["model_reason"]))
        resumes = [x for x in self.records() if "--resume" in x["argv"]]
        self.assertEqual(argv_of(resumes[0]), {"--model": "opus", "--effort": "max"})

    def test_model_seen_is_stored_from_the_init_line_and_null_without_it(self):
        r = self.make_work({})
        self.behavior({"author": {"model_seen": "claude-sonnet-5-5"}, "review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        rows = self.rows(r, run_id)
        self.assertEqual((rows["author"]["model_seen"], rows["review"]["model_seen"]), ("claude-sonnet-5-5", None))
        self.assertEqual((rows["author"]["model"], rows["author"]["effort"], rows["author"]["model_reason"]), (None, None, None))

    def test_the_run_detail_carries_the_four_columns(self):
        r = self.make_work({"implement": {"model": "sonnet"}})
        self.behavior({"author": {"model_seen": "m-1"}, "review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        stage = r.run_detail(run_id)["stages"][0]
        self.assertEqual((stage["model"], stage["model_seen"], stage["effort"], stage["model_reason"]), ("sonnet", "m-1", None, None))


class Migration(unittest.TestCase):
    """AC4: a store made before the columns existed gains them without losing a row."""

    def test_an_old_stages_table_is_extended_at_open_and_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.db")
            db = sqlite3.connect(path)
            db.executescript(store.SCHEMA.replace("  model        TEXT,\n  effort       TEXT,\n  model_seen   TEXT,\n  model_reason TEXT,\n", ""))
            db.execute("INSERT INTO runs (id, project, task_ref, task_snapshot, author, worktree, branch, base_commit, started_at) "
                       "VALUES ('r1', 'p', 't', '{}', 'claude', 'w', 'b', 'c', 1)")
            db.execute("INSERT INTO stages (run_id, seq, name, agent, status, output) VALUES ('r1', 1, 'author', 'claude', 'succeeded', 'kept')")
            db.commit()
            self.assertNotIn("model_seen", [r[1] for r in db.execute("PRAGMA table_info(stages)")])
            db.close()
            for _ in range(2):                               # a second open changes nothing
                opened = store.Store(path)
                try:
                    have = [r["name"] for r in opened.db.execute("PRAGMA table_info(stages)")]
                    for column in ("model", "effort", "model_seen", "model_reason", *store.STAGE_FIGURE_COLUMNS):
                        self.assertEqual(have.count(column), 1)
                    [row] = opened.stages("r1")
                    self.assertEqual((row["output"], row["model"], row["model_seen"], row["cost_usd"], row["input_tokens"]), ("kept", None, None, None, None))        # an old row has no figures
                finally:
                    opened.close()


class StandardPipelines(unittest.TestCase):
    """The pipelines setup adds, and the built-in design pipeline, name their kinds of work (5E.1): else the table does nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.raw = raw_config(self.tmp.name)

    def test_a_row_for_each_kind_reaches_the_stages_of_that_kind(self):
        self.raw["pipelines"] = defaults.standard()["pipelines"]
        for table, entries in defaults.built_in({}, self.raw).items():
            self.raw.setdefault(table, {}).update(entries)
        self.raw["work"] = {kind: {"model": f"model-{kind}"} for kind in schema.WORK_KINDS}
        cfg = config.parse(self.raw)
        db = store.Store(os.path.join(self.tmp.name, "s.db"))
        self.addCleanup(db.close)
        choose = runner.Runner(cfg, db).choose_model
        got = {name: [choose(stage, None, "claude")[0] for stage in p.stages] for name, p in cfg.pipelines.items()}
        want = {"deliver": ["implement", "review", "check", "fix", "check", "review", "fix", "check"], "investigate": ["investigate", "check"], "design": ["design"] * 4}
        self.assertEqual(got, {name: [f"model-{kind}" for kind in kinds] for name, kinds in want.items()})

    def test_a_config_with_its_own_copy_of_the_pipelines_is_not_changed(self):
        cfg = config.parse(settings.effective(self.raw, {}))
        for name in ("deliver", "investigate"):
            self.assertEqual({stage.work for stage in cfg.pipelines[name].stages}, {None}, name)


class Overlay(unittest.TestCase):
    def test_a_null_in_the_overlay_removes_a_work_value_the_file_set(self):
        merged = settings.merge({"work": {"fix": {"model": "sonnet", "effort": "high"}}}, {"work": {"fix": {"model": None}}})
        self.assertEqual(merged["work"]["fix"], {"effort": "high"})


class Plugins(Base):
    """P2j AC2 and AC3 (docs/designs/workflow.md 5F.3)."""

    def make_plugins(self, work, agent_plugins=None):
        def edit(raw):
            raw["work"] = work
            if agent_plugins is not None:
                raw["agents"]["claude"]["plugins"] = agent_plugins
            for st in raw["pipelines"]["deliver"]["stages"]:
                st["work"] = {"author": "implement", "review": "review", "fix": "fix", "final_check": "check"}[st["name"]]
        return self.make(edit)

    def test_a_row_parses_its_plugins_with_the_agents_checks(self):
        raw = copy.deepcopy(self.raw)
        raw["work"] = {"implement": {"plugins": {"a@m": True, "b@m": False}}}
        self.assertEqual(config.parse(raw).work["implement"].plugins, {"a@m": True, "b@m": False})
        for bad in ({"a@m": "yes"}, {"": True}, ["a@m"], {"a@m": 1}):
            raw["work"] = {"implement": {"plugins": bad}}
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    config.parse(raw)

    def test_the_guard_plugin_cannot_be_switched_off_by_an_agent_or_a_kind(self):
        raw = copy.deepcopy(self.raw)
        guard = raw["agents"]["claude"]["guard_plugin"]
        raw["work"] = {"fix": {"plugins": {guard: False}}}
        with self.assertRaises(config.ConfigError):
            config.parse(raw)
        raw["work"] = {"fix": {"plugins": {guard: True}}}
        config.parse(raw)
        raw["work"] = {}
        raw["agents"]["claude"]["plugins"] = {guard: False}
        with self.assertRaises(config.ConfigError):
            config.parse(raw)

    def test_a_stages_settings_file_holds_the_resolved_map_guard_last(self):
        guard = self.raw["agents"]["claude"]["guard_plugin"]
        r = self.make_plugins({"implement": {"plugins": {"x@m": False, "y@m": True}}, "review": {"plugins": {"other@x": True}}},
                              agent_plugins={"other@x": False, "z@m": True})
        self.behavior({"review": {"text": PASS}})
        _, run_id = self.run_to_end(r, "1")
        rows = {s["name"]: s for s in r.store.stages(run_id)}
        self.assertEqual(json.loads(rows["author"]["plugins"]), {"other@x": False, "z@m": True, "x@m": False, "y@m": True})
        self.assertEqual(json.loads(rows["review"]["plugins"]), {"other@x": True, "z@m": True})       # the row wins over the agent
        self.assertEqual(self.records("author")[0]["settings"]["enabledPlugins"],
                         {"other@x": False, "z@m": True, "x@m": False, "y@m": True, guard: True})        # what the CLI was given
        self.assertEqual(self.records("review")[0]["settings"]["enabledPlugins"], {"other@x": True, "z@m": True, guard: True})
        self.assertEqual(claude.stage_settings(guard, {"x": False}), {"enabledPlugins": {"x": False, guard: True}})
        self.assertEqual(claude.stage_settings(guard, claude.resolved_plugins({"a": True, "b": False}, {"b": True})),
                         {"enabledPlugins": {"a": True, "b": True, guard: True}})

    def test_a_resumed_stage_keeps_the_plugins_it_started_with(self):
        def edit(raw):
            raw["work"] = {"investigate": {"plugins": {"x@m": True}}}
            for st in raw["pipelines"]["investigate"]["stages"]:
                st["work"] = {"investigate": "investigate", "criteria_check": "check"}[st["name"]]
        r = self.make(edit)
        self.behavior({"investigate": {"texts": ["## Questions for the owner\nwhich?", "found"]}, "answers": {"text": "Q1: PASS cited\nQ2: PASS cited\n## Findings\n"}})
        run_id = r.dispatch("ex", "3", wait=True)["run_id"]
        r.config.work["investigate"] = dataclasses.replace(r.config.work["investigate"], plugins={"y@m": True})      # edited while it waits
        self.assertNotIn("error", r.answer(run_id, "this one"))
        r.join(run_id, 60)
        resumes = [x for x in self.records() if "--resume" in x["argv"]]
        self.assertTrue(resumes[0]["settings"]["enabledPlugins"]["x@m"])
        self.assertNotIn("y@m", resumes[0]["settings"]["enabledPlugins"])
        rows = {s["name"]: s for s in r.store.stages(run_id)}
        self.assertEqual(json.loads(rows["answer:investigate"]["plugins"]), json.loads(rows["investigate"]["plugins"]))
        self.assertTrue(json.loads(rows["investigate"]["plugins"])["x@m"])

    def test_the_marker_key_includes_a_kinds_map_and_the_selftest_runs_under_each(self):
        base = self.make_plugins({})
        cfg = base.config
        plain = selftest.marker_key(cfg, "1", "1")
        self.assertNotIn("kind_plugins", selftest.marker_material(cfg))             # a config without kind plugins hashes as it did before P2j
        self.assertEqual(sorted(selftest.marker_material(cfg)), ["attempts", "caps", "deny", "guard", "lists", "plugins"])
        self.assertEqual(selftest.plugin_maps(cfg), [cfg.agents["claude"].plugins])
        with_kind = self.make_plugins({"implement": {"plugins": {"x@m": True}}}).config
        self.assertIn("kind_plugins", selftest.marker_material(with_kind))
        self.assertEqual(len(selftest.plugin_maps(with_kind)), 2)
        self.assertNotEqual(selftest.marker_key(with_kind, "1", "1")["hash"], plain["hash"])
        other = self.make_plugins({"implement": {"plugins": {"x@m": False}}}).config
        self.assertNotEqual(selftest.marker_key(with_kind, "1", "1")["hash"], selftest.marker_key(other, "1", "1")["hash"])
        same = self.make_plugins({"implement": {"plugins": {}}}).config                  # an empty map adds no distinct map
        self.assertEqual(selftest.marker_key(same, "1", "1")["hash"], plain["hash"])

    def test_a_plugin_map_change_is_guarded(self):
        self.assertTrue(settings.is_guarded(("work", "fix", "plugins", "x@m")))
        self.assertTrue(settings.is_guarded(("work", "implement", "plugins")))
        self.assertFalse(settings.is_guarded(("work", "fix", "model")))
        old, new = {"work": {"fix": {"plugins": {"x@m": True}}}}, {"work": {"fix": {"plugins": {"x@m": False}}}}
        self.assertEqual([c["guarded"] for c in settings.changes(old, new)], [True])


class Guard(unittest.TestCase):
    """AC5."""

    def test_work_is_free_except_review_and_check(self):
        for kind in ("design", "investigate", "implement", "fix"):
            for key in ("model", "effort"):
                self.assertFalse(settings.is_guarded(("work", kind, key)))
            self.assertFalse(settings.is_guarded(("work", kind, "auto", "low", "model")))
        for kind in ("review", "check"):
            self.assertTrue(settings.is_guarded(("work", kind, "model")))
            self.assertTrue(settings.is_guarded(("work", kind, "auto", "low_at_pct")))
        self.assertTrue(settings.is_guarded(("pipelines", "deliver", "stages", "author", "work")))
        self.assertTrue(settings.is_guarded(("pipelines", "deliver", "stages", "author", "model")))

    def test_a_save_changing_work_review_names_it_as_guarded(self):
        old, new = {"work": {"fix": {"model": "a"}, "review": {"model": "b"}}}, {"work": {"fix": {"model": "c"}, "review": {"model": "d"}}}
        flags = {tuple(c["path"]): c["guarded"] for c in settings.changes(old, new)}
        self.assertEqual(flags, {("work", "fix", "model"): False, ("work", "review", "model"): True})


if __name__ == "__main__":
    unittest.main()
