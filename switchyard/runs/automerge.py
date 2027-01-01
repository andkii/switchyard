"""`auto_merge` (docs/designs/automation.md section 4): a project's setting under which the pull request of a reviewed run is merged.

The scheduler calls `run` at its tick. Each pull request that waits for the owner is judged again from the store, the repository and `gh`,
and merged only when every condition of the design's table holds. Anything that cannot be read holds it. Why a pull request is not merged
is on the run's card (`why`); a refusal is also a `policy_action`, written once per run and reason. A merge that could not be recorded
when it was sent is recorded once it is seen (`record`).
"""
import os

from ..core import logs
from ..integrations import githost
from . import verdict

PER_TICK = 5                    # runs judged per tick
SETTLE_S = 600                  # after the run ended, so after its push: late checks have appeared
RETRY_S, RETRY_MAX_S = 600, 86400       # after a merge `gh` did not take: the wait before it is sent again, doubled at each failure up to the cap
MERGE, REFUSE = "merge", "refuse merge"
FIELDS = "url,title,state,isDraft,headRefName,headRefOid,baseRefName,mergeStateStatus,statusCheckRollup,reviewDecision,latestReviews"
DESIGN = "a design's pull request is merged by you, not by auto_merge"
SENT = "the merge was sent to GitHub, and the pull request is not seen as merged yet"
SENT_LONG = SENT + ": after over an hour, look at it on GitHub (a merge queue can drop it)"
SENT_LONG_S = 3600
UNREADABLE = "the pull request could not be read"
NOT_TAKEN = "gh did not report a merge of the pull request: see the events"
NO_DIFF_CHECK = "the check of the changed files could not run"
LATER = ("UNKNOWN",)            # a mergeStateStatus GitHub has not worked out yet
MARK = "(Switchyard run "       # in the squash commit's body, before the run's id: how `record` knows a merge of its own

LOG = logs.logger("scheduler")


class Held(Exception):
    """Why a pull request is not merged now. `refused`: a condition does not hold; else it may hold by itself at a later tick."""

    def __init__(self, reason, refused=True):
        super().__init__(reason)
        self.reason, self.refused = reason, refused


def protected(paths, repo, hooks):
    """The `paths` (relative to the repository) in `.claude/`, `.github/` or the hooks directory `hooks` (`core.hooksPath`, relative or
    absolute). The hooks directory is looked at as written and with its links resolved; one that is the repository itself holds every path.
    Case is ignored: a file system may."""
    dirs = {".claude", ".github"}
    full = os.path.normpath(os.path.join(repo, hooks))
    for path, root in ((full, os.path.normpath(repo)), (os.path.realpath(full), os.path.realpath(repo))):
        inside = os.path.relpath(path, root)
        if inside == ".":
            return list(paths)
        if inside != ".." and not inside.startswith("../"):
            dirs.add(inside)
    folded = {d.casefold() for d in dirs}
    return [p for p in paths if any(p.casefold() == d or p.casefold().startswith(d + "/") for d in folded)]


class AutoMerge:
    def __init__(self, scheduler):
        self.sched, self.runner, self.store = scheduler, scheduler.runner, scheduler.store
        self.enabled = [p.id for p in scheduler.config.projects if p.auto_merge]
        self.attempted = {}             # run id -> time of the last attempt
        self.why = {}                   # run id (and a design's workflow id) -> why its pull request is not merged, for /api/state
        self.said = set()               # (run id, reason) of the waits logged
        self.looked = set()             # run ids whose seen merge `record` has looked at
        self.unsent: dict[str, tuple[int, float]] = {}      # run id -> (merges `gh` did not take, time of the last); a restart forgets it

    def stopped(self):
        return (self.sched.read_state()["paused"] or self.sched.stopped.is_set() or self.sched.is_restarting()
                or self.runner.restarting)

    def show(self, why):
        if why != self.why:
            self.why = why
            self.store.changed()

    def record(self):
        """The `merge` of a merge that `merge` did not record: `gh` timed out after GitHub took it, or the process or the write of the event
        failed after it. Once the observer has seen the pull request merged, the squash commit on the default branch says whether it was
        Switchyard's command (`MARK`). Also while paused: it merges nothing."""
        recorded = {e["run_id"] for e in self.store.events(kind="policy_action") if e["data"]["action"] == MERGE}
        due = {}                        # project id -> its runs to look at
        for event in self.store.events(kind="pr_closed"):
            if event["data"].get("state") != "MERGED" or event["run_id"] in recorded or event["run_id"] in self.looked:
                continue
            run = self.store.run(event["run_id"])
            if run and run["project"] in self.enabled:
                due.setdefault(run["project"], []).append(run)
        for project_id, runs in due.items():
            project = self.runner.projects.get(project_id)
            if project is None:                      # a save removed it since the tick began
                LOG.info(f"auto_merge of {project_id}: no merge is recorded, the project is no longer in the config")
                continue
            try:
                githost.fetch_origin(project.repo)
                messages = githost.messages_holding(project.repo, f"refs/remotes/origin/{project.default_branch}", MARK)
            except githost.GitHostError as err:
                self.store.failure("git_error", {"what": "auto merge: record a merge", "error": str(err)}, runs[0]["id"], throttle=True)
                continue
            for run in runs:
                if f"{MARK}{run['id']})" in messages:
                    why = f"seen on {project.default_branch} after the merge was sent"
                    self.policy_event(MERGE, run, why)
                    LOG.info(f"auto_merge of {run['project']}/{run['task_ref']}: {why}: recorded", run=run["id"])
                self.looked.add(run["id"])

    def run(self, now):
        if self.enabled:
            self.record()
        if not self.enabled or self.stopped():
            self.show({})
            return
        _, pr_runs = self.sched.awaiting_runs(now)        # an ended run with a pull request that is not seen merged or closed
        runs = [r for r in pr_runs if r["project"] in self.enabled]
        why = {r["id"]: self.why[r["id"]] for r in runs if r["id"] in self.why}
        runs.sort(key=lambda r: self.attempted.get(r["id"], 0))         # least recently attempted first: a failing one starves no other
        for run in runs[:PER_TICK]:
            if self.stopped():                  # no lock here: judging reads git and GitHub, and Pause must not wait for that (`merge`)
                break
            self.attempted[run["id"]] = now
            try:
                why[run["id"]] = self.act(run, now)
            except Exception as err:            # one run's bug must not cost the others their turn
                LOG.error(f"auto_merge of {run['project']}/{run['task_ref']}: {type(err).__name__}: {err}", run=run["id"])
                self.sched.failed("auto_merge", err)
                why[run["id"]] = "the check of this pull request failed: see the events"
        # a design run has no row of its own once its design waits for the owner: the design's row says it, under the workflow's id
        designs = {r["workflow_id"]: DESIGN for r in runs if why.get(r["id"]) == DESIGN and r["workflow_id"] and not r["plan_id"]}
        self.show({**why, **designs})

    def act(self, run, now):
        """Merge the pull request of the run, or say why not: what the run's card says from now on."""
        try:
            config = self.runner.config                 # what it is judged by: a save from here on holds the merge
            number, head, title = self.judge(run, now)
            self.merge(run, number, head, title, config)
            return SENT
        except Held as held:
            if held.refused:
                self.refuse(run, held.reason)
            elif (run["id"], held.reason) not in self.said:
                self.said.add((run["id"], held.reason))
                LOG.info(f"auto_merge of {run['project']}/{run['task_ref']} waits: {held.reason}", run=run["id"])
            return held.reason

    def judge(self, run, now):
        """(number, head, title) of the pull request when every condition holds (automation.md section 4), else Held."""
        project = self.runner.projects.get(run["project"])
        if project is None:
            raise Held("the project is no longer in the config", refused=False)
        key = (run["project"], run["task_ref"])
        sent = next((e for e in self.store.events(run["id"], "policy_action") if e["data"]["action"] == MERGE), None)
        if sent:
            raise Held(SENT_LONG if now - sent["at"] > SENT_LONG_S else SENT, refused=False)
        if self.store.active_run(*key):
            raise Held("a run of the task is active", refused=False)
        if (self.store.newest_run(*key) or run)["id"] != run["id"]:
            raise Held("a newer run of the task was made")
        if run["workflow_id"] and not run["plan_id"]:
            raise Held(DESIGN)
        if run["outcome"] != "review_ready":
            raise Held(f"the run ended {run['outcome']}, not review_ready")
        audits = self.store.events(run["id"], "run_audit")
        if audits and (audits[-1]["data"].get("crossing") or any(str(k).endswith("_error") for k in audits[-1]["data"])):
            raise Held("the run's audit found a gate crossing, or could not finish: see the run")
        head = self.reviewed(run, project)
        if now - run["ended_at"] < SETTLE_S:
            raise Held(f"the checks are judged {SETTLE_S // 60} minutes after the push, so that late ones have appeared", refused=False)
        url = self.store.events(run["id"], "pr_created")[-1]["data"]["url"]
        try:
            number = self.runner.pr_number(url)
        except githost.GitHostError:
            raise Held("the pull request's number is not known") from None
        if any(w["project"] == run["project"] and (w["design_branch"] == run["branch"] or w["design_pr"] == number) for w in self.store.workflows()):
            raise Held(DESIGN)
        failures, at = self.unsent.get(run["id"], (0, 0))
        if failures and now - at < min(RETRY_S * 2 ** (failures - 1), RETRY_MAX_S):
            raise Held(NOT_TAKEN, refused=False)           # before anything is asked of GitHub
        self.changed_files(run, project, head)
        return number, head, self.pull_request(run, project, url, number, head)

    def reviewed(self, run, project):
        """The head commit the run's reviews and tests saw, when the store says they all passed it: the conditions that need no `gh`."""
        try:
            pipeline = self.runner.context(run)[2]
            stages = self.store.stages(run["id"])
            if pipeline.output != "pr":
                raise Held("its pipeline makes no pull request of code")
            reviews = {s.name for s in pipeline.stages if s.role == "read" and s.work == "review" and s.when == "always"}
            if len(reviews) < 2:
                raise Held("its pipeline has no second review (two read stages with work = \"review\" that always run)")
            if not reviews <= {r["name"].removeprefix("answer:") for r in stages if r["status"] == "succeeded"}:
                raise Held("not every review of its pipeline ran")
            found = self.runner.verdict_row(pipeline, stages)
            if found is None or found[1].with_status("FAIL") or not found[1].with_status("PASS"):
                raise Held("the last verdict has a failing line, or no passing one")
            if self.unfixed(pipeline, stages) or self.runner.open_items(pipeline, stages):
                raise Held("the run has open findings: see its summary")
        except (LookupError, TypeError, ValueError, StopIteration):
            raise Held("the run cannot be judged by the pipeline as it is configured now") from None
        head = (self.store.step_data(run["id"], "publish") or {}).get("head")
        if not head:
            raise Held("the commit the run ended at is not known")
        ended = {e["data"]["seq"]: e["data"].get("head") for e in self.store.events(run["id"], "stage_ended")}
        if ended.get(found[0]["seq"]) != head:
            raise Held("the last verdict is not known to be of the head commit")
        # a write after the last review (a fix for red tests only, say) is code that no review saw
        last = max(r["seq"] for r in stages if r["status"] == "succeeded" and r["name"].removeprefix("answer:") in reviews)
        if ended.get(last) != head:
            raise Held("the head commit was made after the last review")
        if project.tests:
            tests = self.store.tests(run["id"])
            if not tests or tests[-1]["status"] != "passed" or ended.get(tests[-1]["after_seq"]) != head:
                raise Held("the project's tests have no passed result for the head commit")
        return head

    def unfixed(self, pipeline, stages):
        """Whether a read stage has findings that no fix was given: no `on_findings` write stage that is judged on it (its `since`) succeeded
        after it. `open_items`, what the run's summary lists, does not have these; a write stage that always runs is not a fix."""
        names = [s.name for s in pipeline.stages]
        rows = [(r, self.runner.spec_of(pipeline, r)) for r in stages if r["status"] == "succeeded"]
        fixes = [(r["seq"], names.index(sp.since) if sp.since in names else 0) for r, sp in rows if sp.role == "write" and sp.when == "on_findings"]
        return any(verdict.parse(r["output"] or "").findings and not any(seq > r["seq"] and names.index(sp.name) >= first for seq, first in fixes)
                   for r, sp in rows if sp.role == "read")

    def changed_files(self, run, project, head):
        """Held unless the pull request changes nothing in `.claude/`, the hooks directory or `.github/`, and that check ran."""
        try:
            githost.fetch_origin(project.repo)
            hooks = githost.configured_hooks_dir(project.repo)
            base = githost.merge_base(project.repo, f"refs/remotes/origin/{project.default_branch}", head)
            paths = githost.paths_between(project.repo, base, head)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "auto merge: changed files", "error": str(err)}, run["id"], throttle=True)
            raise Held(NO_DIFF_CHECK, refused=False) from None
        if hooks is None:
            raise Held("core.hooksPath is not set, so the hooks directory is not known")
        flagged = protected(paths, project.repo, hooks)
        if flagged:
            raise Held("the diff changes .claude/, the hooks directory or .github/: " + ", ".join(map(githost.printable, flagged[:5])))

    def pull_request(self, run, project, url, number, head):
        """The title of the pull request when `gh` says it can be merged now, else Held. A missing or unknown answer is not a pass."""
        try:
            view = githost.pr_view(project.repo, number, command=self.sched.gh, fields=FIELDS)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "auto merge: pull request", "error": str(err)}, run["id"], throttle=True)
            raise Held(UNREADABLE, refused=False) from None
        rollup = view.get("statusCheckRollup", "missing")
        if not (all(isinstance(view.get(k), str) for k in ("url", "title", "state", "headRefName", "headRefOid", "baseRefName", "mergeStateStatus"))
                and isinstance(view.get("isDraft"), bool)
                and isinstance(view.get("reviewDecision", 0), (str, type(None)))
                and isinstance(view.get("latestReviews"), list) and all(isinstance(r, dict) for r in view["latestReviews"])
                and (rollup is None or isinstance(rollup, list) and all(isinstance(c, dict) for c in rollup))):
            raise Held(UNREADABLE, refused=False)
        if view["url"] != url or view["headRefName"] != run["branch"]:
            raise Held("the pull request that was read is not the run's")
        if view["state"] != "OPEN":
            raise Held("the pull request is not open", refused=False)
        if view["isDraft"]:
            raise Held("the pull request is a draft")
        if view["baseRefName"] != project.default_branch:
            raise Held(f"the pull request does not merge into {project.default_branch}")
        if view["headRefOid"] != head:
            raise Held("the pull request's head is not the commit the reviews saw")
        if view["reviewDecision"] == "CHANGES_REQUESTED" or any(r.get("state") == "CHANGES_REQUESTED" for r in view["latestReviews"]):
            raise Held("a review on GitHub requests changes")
        checks = githost.check_entries(rollup)
        failing = [c["name"] for c in checks if c["state"] == "failing"]
        if failing:
            raise Held("a check fails: " + ", ".join(map(githost.printable, failing[:5])))
        if any(c["state"] == "pending" for c in checks):
            raise Held("checks are pending", refused=False)
        if not checks and not project.tests:
            raise Held("the pull request has no checks and the project has no tests")
        if not project.tests and not any("SUCCESS" in (c.get("conclusion"), c.get("state")) for c in rollup or []):
            raise Held("no check succeeded (all were skipped or neutral) and the project has no tests")
        state = view["mergeStateStatus"]
        if state != "CLEAN":
            raise Held(f"GitHub reports the merge state {githost.printable(state)}, not CLEAN", refused=state not in LATER)
        return view["title"]

    def merge(self, run, number, head, title, config):
        """Send the merge. Gate crossings are looked for again first: one that no tick has handled yet pauses now. The lock is Pause's: it
        is held for that look and while the command starts, so once Pause has answered no further merge is sent; one already sent goes on.
        `config` is the one the pull request was judged by: after a save it is judged again at a later tick. A save takes the same lock
        (`Scheduler.reconfigure`) before it is answered."""
        try:
            with self.sched.lock:
                self.sched.check_crossings()
                if run["project"] not in self.enabled:          # a save turned it off while the pull request was judged
                    raise Held("auto_merge was turned off for the project", refused=False)
                if (self.stopped() or self.store.active_run(run["project"], run["task_ref"])
                        or (self.store.newest_run(run["project"], run["task_ref"]) or run)["id"] != run["id"]):
                    raise Held("unattended runs were paused, or a run of the task started", refused=False)
                if self.runner.config is not config:
                    raise Held("the settings were saved while the pull request was judged", refused=False)
                project = self.runner.projects[run["project"]]
                sent = githost.start_merge(project.repo, number, head, f"{title} (#{number})",
                                           f"Merged by the project's auto_merge setting, not by the owner {MARK}{run['id']}).",
                                           command=self.sched.gh)
            githost.finish_merge(sent)
        except githost.GitHostError as err:
            self.store.failure("git_error", {"what": "auto merge", "error": str(err)}, run["id"], throttle=True)
            self.unsent[run["id"]] = (self.unsent.get(run["id"], (0, 0))[0] + 1, self.attempted[run["id"]])
            raise Held(NOT_TAKEN) from None
        why = f"every condition held for PR #{number} at {head[:12]}"
        LOG.info(f"auto_merge of {run['project']}/{run['task_ref']}: {why}: merge sent", run=run["id"])
        self.sched.observed.pop(run["id"], None)        # the next tick looks at the pull request and records the merge
        self.policy_event(MERGE, run, why)

    def refuse(self, run, reason):
        if not any(e["data"]["action"] == REFUSE and e["data"]["reason"] == reason for e in self.store.events(run["id"], "policy_action")):
            self.policy_event(REFUSE, run, reason)
            LOG.info(f"auto_merge of {run['project']}/{run['task_ref']}: {REFUSE}: {reason}", run=run["id"])

    def policy_event(self, action, run, reason):
        self.store.event("policy_action", {"action": action, "ref": run["task_ref"], "run_id": run["id"], "reason": reason,
                                           "project": run["project"]}, run["id"])
