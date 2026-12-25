"""The retention setting and sweep (docs/designs/observability.md 4.4), against a real store and real directories.
Run: python3 -m unittest tests.test_switchyard_retention
"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config, settings  # noqa: E402
from switchyard.core import model
from switchyard.runs import retention, scheduler, store
from test_switchyard_logs import LINE
from test_switchyard_runs import raw_config  # noqa: E402

DAY = 86400
NOW = 1000 * DAY


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state = os.path.join(os.path.realpath(self.dir), "state")
        os.makedirs(self.state)
        self.now = NOW
        self.store = store.Store(os.path.join(self.state, "switchyard.sqlite3"), clock=lambda: self.now)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def config(self, **rules):
        raw = raw_config(self.dir)
        raw["server"] = {"state_dir": self.state}
        raw["retention"] = rules
        return config.parse(raw)

    def files(self, run_id):
        path = os.path.join(self.state, "logs", run_id)
        os.makedirs(path)
        with open(os.path.join(path, "1.jsonl"), "w") as f:
            f.write("{}\n")
        return path

    def run_row(self, run_id, started, ended=None):
        """A run started `started` days ago and, when given, ended `ended` days ago, with its files."""
        self.now = NOW - started * DAY
        self.store.start_run(run_id, "ex", run_id, {}, "claude", "/w", f"b-{run_id}", "base")
        if ended is not None:
            self.now = NOW - ended * DAY
            self.store.end_run(run_id, "review_ready")
        self.now = NOW
        return self.files(run_id)

    def sweep(self, active=(), **rules):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            result = retention.sweep(self.config(**rules), self.store, set(active), NOW)
        return result, [line for line in err.getvalue().splitlines() if " retention " in line]

    def events(self, kind):
        return self.store.events(kind=kind)


class RunFiles(Base):
    def test_only_the_files_of_a_run_ended_long_ago_go_and_every_row_stays(self):
        old = self.run_row("old-run", 40, ended=31)
        self.store.add_stage("old-run", 1, "author", "claude")
        self.store.add_scores("old-run", 1, "design", [("fit", 7, "ok")])
        recent = self.run_row("recent-run", 40, ended=29)
        unended = self.run_row("unended-run", 100)
        active = self.run_row("active-run", 100, ended=90)
        before = len(self.store.events())
        result, _ = self.sweep(active=["active-run"])
        self.assertFalse(os.path.exists(old))
        for path in (recent, unended, active):
            self.assertTrue(os.path.exists(path), path)
        self.assertEqual((result.run_files, result.run_ids), (1, ("old-run",)))
        self.assertIsNotNone(self.store.run("old-run"))
        self.assertEqual(len(self.store.stages("old-run")), 1)
        self.assertEqual(len(self.store.scores_of("old-run")), 1)
        self.assertEqual(len(self.store.events()), before + 1)                   # the retention event, and nothing gone

    def test_a_link_named_like_a_run_directory_is_not_followed(self):
        path = self.run_row("linked-run", 40, ended=31)
        outside = os.path.join(self.dir, "outside")
        os.rename(path, outside)
        os.symlink(outside, path)
        result, lines = self.sweep()
        self.assertEqual(result.run_files, 0)
        self.assertTrue(os.path.exists(os.path.join(outside, "1.jsonl")))
        self.assertIn(" WARN retention [run=linked-r] ", lines[0])
        self.assertEqual(self.events("retention"), [])

    def test_zero_removes_nothing(self):
        path = self.run_row("old-run", 400, ended=300)
        self.now = NOW - 400 * DAY
        self.store.event("usage", {"agent": "claude"})
        self.now = NOW
        self.sweep(run_files_days=0, events_days=0)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(len(self.events("usage")), 1)

    def test_a_directory_that_cannot_be_removed_is_raised_after_the_rest_is_done(self):
        stuck = self.run_row("a-stuck", 40, ended=31)
        other = self.run_row("b-other", 40, ended=31)
        real = retention.shutil.rmtree

        def rmtree(path):
            if path == stuck:
                raise PermissionError("no")
            real(path)
        with mock.patch.object(retention.shutil, "rmtree", rmtree), mock.patch.object(sys, "stderr", io.StringIO()), \
                self.assertRaises(PermissionError):
            retention.sweep(self.config(), self.store, set(), NOW)
        self.assertFalse(os.path.exists(other))
        [event] = self.events("retention")
        self.assertEqual(event["data"]["run_files"], 1)

    def test_a_directory_removed_only_in_part_is_counted_and_recorded(self):
        path = self.run_row("half-run", 40, ended=31)

        def rmtree(target):
            os.unlink(os.path.join(target, "1.jsonl"))
            raise PermissionError("no")
        err = io.StringIO()
        with mock.patch.object(retention.shutil, "rmtree", rmtree), mock.patch.object(sys, "stderr", err), \
                self.assertRaises(PermissionError):
            retention.sweep(self.config(), self.store, set(), NOW)
        self.assertTrue(os.path.isdir(path))
        [event] = self.events("retention")
        self.assertEqual((event["data"]["run_files"], event["data"]["run_ids"]), (1, ["half-run"]))
        self.assertIn(" INFO retention removed the files of 1 run(s)", err.getvalue())

    def test_a_run_that_is_no_longer_ended_or_became_active_keeps_its_files(self):
        path = self.run_row("old-run", 40, ended=31)
        read = self.store.run
        active = set()

        def unended(run_id):
            return {**read(run_id), "ended_at": None}

        def became_active(run_id):
            active.add(run_id)
            return read(run_id)
        for reread in (unended, became_active):
            with self.subTest(reread=reread.__name__), mock.patch.object(self.store, "run", reread), \
                    mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(retention.sweep(self.config(), self.store, active, NOW).run_files, 0)
                self.assertTrue(os.path.exists(path))

    def test_the_record_names_the_first_20_runs_and_counts_them_all(self):
        for n in range(21):
            self.run_row(f"run-{n:02d}", 40, ended=31)
        result, _ = self.sweep()
        self.assertEqual((result.run_files, result.run_ids), (21, tuple(f"run-{n:02d}" for n in range(20))))


class Failures(Base):
    def setUp(self):
        super().setUp()
        self.path = self.run_row("old-run", 40, ended=31)
        self.now = NOW - 181 * DAY
        self.store.event("usage", {"agent": "claude"})
        self.now = NOW

    def raising(self, expected, *patches):
        """Sweep with each `(store method, error)` raising; `expected` is raised. Returns what was written to stderr."""
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            mocks = [mock.patch.object(self.store, name, side_effect=error) for name, error in patches]
            for patch in mocks:
                patch.start()
            try:
                with self.assertRaisesRegex(type(expected), str(expected)):
                    retention.sweep(self.config(), self.store, set(), NOW)
            finally:
                for patch in mocks:
                    patch.stop()
        return err.getvalue()

    def test_an_event_step_that_raises_leaves_the_files_removed_and_recorded(self):
        self.raising(OSError("prune"), ("prune_events", OSError("prune")))
        self.assertFalse(os.path.exists(self.path))
        [event] = self.events("retention")
        self.assertEqual((event["data"]["run_files"], event["data"]["events"]), (1, 0))

    def test_a_file_step_that_raises_leaves_the_events_deleted_and_recorded(self):
        self.raising(OSError("list"), ("runs", OSError("list")))
        self.assertEqual(self.events("usage"), [])
        [event] = self.events("retention")
        self.assertEqual((event["data"]["run_files"], event["data"]["events"]), (0, 1))

    def test_a_record_that_cannot_be_written_is_raised_after_the_line(self):
        out = self.raising(OSError("record"), ("event", OSError("record")))
        self.assertIn(" INFO retention removed the files of 1 run(s)", out)

    def test_an_earlier_error_is_raised_and_the_record_error_is_logged(self):
        out = self.raising(OSError("prune"), ("prune_events", OSError("prune")), ("event", OSError("record")))
        self.assertIn(" ERROR retention the sweep also failed: OSError: record", out)


class Events(Base):
    def test_old_events_go_by_the_keep_flag_alone(self):
        self.now = NOW - 181 * DAY
        self.store.event("run_started", {"trigger": "owner"})                    # keep
        self.store.event("run_error", {"error": "seen"})
        seen = self.events("run_error")[0]["id"]
        self.store.event("run_error", {"error": "unseen"})
        self.store.event("usage", {"agent": "claude"})
        self.store.event("owner_action", {"action": "seen", "events": [seen]})   # keep
        self.now = NOW - 179 * DAY
        self.store.event("run_error", {"error": "young"})
        self.now = NOW
        result, _ = self.sweep()
        self.assertEqual(result.events, 3)
        self.assertEqual([e["data"]["error"] for e in self.events("run_error")], ["young"])
        self.assertEqual(self.events("usage"), [])
        self.assertEqual(len(self.events("run_started")), 1)
        self.assertEqual(len(self.events("owner_action")), 1)


class Record(Base):
    def test_a_sweep_that_removed_something_writes_one_event_and_one_line(self):
        self.run_row("0123456789abcdef", 40, ended=31)
        self.now = NOW - 181 * DAY
        self.store.event("usage", {"agent": "claude"})
        self.now = NOW
        _, lines = self.sweep()
        [event] = self.events("retention")
        self.assertEqual(event["level"], "info")
        self.assertEqual(event["data"], {"run_files": 1, "run_ids": ["01234567"], "events": 1})
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], LINE)
        self.assertIn(" INFO retention removed the files of 1 run(s) (01234567), deleted 1 event(s)", lines[0])

    def test_a_sweep_that_removed_nothing_writes_neither(self):
        self.run_row("recent-run", 40, ended=29)
        _, lines = self.sweep()
        self.assertEqual((lines, self.events("retention")), ([], []))


class Setting(Base):
    def test_the_defaults_and_the_bounds(self):
        self.assertEqual(self.config().retention, model.Retention(30, 180, 50))
        for key, value in (("run_files_days", True), ("run_files_days", -1), ("events_days", 3651), ("log_max_mb", -1),
                           ("log_max_mb", False), ("log_max_mb", 100001)):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(config.ConfigError, rf"\[retention\]\.{key}"):
                self.config(**{key: value})
        with self.assertRaisesRegex(config.ConfigError, "bogus"):
            self.config(bogus=1)

    def test_a_save_of_the_setting_needs_no_confirmation(self):
        path = os.path.join(self.dir, "switchyard.toml")
        with open(path, "w") as f:
            f.write(f"""
[server]
state_dir = {json.dumps(self.state)}
[usage]
ceiling_pct = {{ five_hour = 80, seven_day = 85 }}
max_age_s = 900
[agents.claude]
command = "claude"
[trackers.t]
command = ["true"]
[[projects]]
id = "ex"
repo = {json.dumps(self.dir)}
default_branch = "main"
tracker = "t"
tracker_project = "P"
""")
        plan = settings.plan(path, {"retention": {"run_files_days": 7, "log_max_mb": 0}})
        self.assertEqual(plan["guarded"], [])
        self.assertEqual(sorted(c["path"] for c in plan["changes"]), [["retention", "log_max_mb"], ["retention", "run_files_days"]])
        self.assertEqual(plan["config"].retention, model.Retention(7, 180, 0))


class Duty(Base):
    def scheduler(self):
        runner = mock.Mock(store=self.store, active={})
        return scheduler.Scheduler(self.config(), runner, None, clock=lambda: self.now)

    def test_the_duty_sweeps_at_most_once_an_hour(self):
        duty = self.scheduler()
        with mock.patch.object(scheduler, "sweep") as sweep:
            for now in (NOW, NOW + 60, NOW + 3599, NOW + 3600):
                duty.retention(now)
        self.assertEqual([c.args[3] for c in sweep.call_args_list], [NOW, NOW + 3600])

    def test_the_duty_sweeps_after_the_clock_is_set_back_and_then_hourly_again(self):
        duty = self.scheduler()
        back = NOW - 10 * DAY
        with mock.patch.object(scheduler, "sweep") as sweep:
            for now in (NOW, back, back + 60, back + 3600):
                duty.retention(now)
        self.assertEqual([c.args[3] for c in sweep.call_args_list], [NOW, back, back + 3600])

    def test_a_sweep_that_raises_in_a_tick_is_a_background_error(self):
        duty = self.scheduler()
        with mock.patch.object(scheduler, "sweep", side_effect=OSError("disk")), mock.patch.object(duty, "check_crossings"), \
                mock.patch.object(duty, "rearm"), mock.patch.object(duty, "observe_prs"), mock.patch.object(duty, "dispatch_ready"), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            duty.tick(NOW)
        [event] = self.events("background_error")
        self.assertEqual(event["data"]["where"], "scheduler.retention")

    def test_the_thread_sweeps_at_start(self):
        duty = self.scheduler()
        duty.stopped.set()                      # the loop ends before its first tick
        with mock.patch.object(scheduler, "sweep") as sweep:
            duty.loop()
        sweep.assert_called_once()

    def test_a_sweep_that_raises_at_start_is_a_background_error_and_the_thread_goes_on(self):
        duty = self.scheduler()
        duty.stopped.set()
        with mock.patch.object(scheduler, "sweep", side_effect=OSError("disk")), mock.patch.object(sys, "stderr", io.StringIO()):
            duty.loop()
        [event] = self.events("background_error")
        self.assertEqual(event["data"]["where"], "scheduler.retention")

    def test_the_duty_keeps_the_files_of_the_runners_active_runs(self):
        active = self.run_row("active-run", 100, ended=90)
        old = self.run_row("old-run", 100, ended=90)
        duty = self.scheduler()
        duty.runner.active = {"active-run": object()}
        with mock.patch.object(sys, "stderr", io.StringIO()):
            duty.retention(NOW)
        self.assertEqual((os.path.exists(active), os.path.exists(old)), (True, False))


if __name__ == "__main__":
    unittest.main()
