"""Follow-up work proposed by a run, approved by the owner on the page (design workflow.md 5F.2).

A stage may end its answer with `## Follow-ups` and a json block; `record` reads it when the run ends. Nothing becomes a task
until the owner approves: approving creates the task under the run's task through the tracker, then approves it as the
owner's click (5F.1). Every step can be repeated: the task carries a marker, so a retry finds it instead of creating a second.
"""
import json
import threading

from ..integrations import tracker
from . import verdict
from .approvals import ApprovalError


class ProposalError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Proposals:
    def __init__(self, config, store, approvals, dispatch=None):
        self.config, self.store, self.approvals, self.dispatch = config, store, approvals, dispatch
        self.projects = {p.id: p for p in config.projects}
        self.lock = threading.RLock()

    def reconfigure(self, config):
        """Take a saved config (S§6.1)."""
        self.projects = {p.id: p for p in config.projects}
        self.config = config

    def kinds(self):
        return set(self.config.pipelines)

    # --- when a run ends ------------------------------------------------------------------------------------------

    def record(self, run, pipeline, stages, kinds):
        """Write the proposals a finished run made, and the event that says so. The text read is the output of the pipeline's
        `proposals_from` stage (its first stage by default); the reviewers' output is never read. `kinds` are those of the config the
        run reads, the ones its prompt named (S§6.1)."""
        source = pipeline.proposals_from or pipeline.stages[0].name
        texts = [s["output"] for s in stages if s["name"].removeprefix("answer:") == source and s["status"] == "succeeded" and s["output"]]
        if not texts:
            return
        found, problems = verdict.parse_followups(texts[-1], kinds)
        if not found and not problems:
            return
        with self.store.transaction():
            if found:
                ids = self.store.add_proposals(run["id"], found)
                self.store.event("proposals_created", {"count": len(found), "ids": ids}, run["id"])
            if problems:
                self.store.event("proposals_invalid", {"problems": problems}, run["id"])

    # --- the page -------------------------------------------------------------------------------------------------

    def listing(self):
        """For `/api/state`: the proposals waiting for the owner, each with the run and task it came from."""
        out = []
        for p in self.store.open_proposals():
            run = self.store.run(p["run_id"])
            if run is None:
                continue
            snap = json.loads(run["task_snapshot"])
            out.append({k: p[k] for k in ("id", "run_id", "seq", "title", "kind", "brief", "criteria", "task_ref")}
                       | {"project": run["project"], "key": snap.get("key"), "run_title": snap.get("title")})
        return out

    def approve(self, proposal_id, edits=None, run=False):
        with self.lock:
            p = self.store.proposal(proposal_id)
            if p is None:
                raise ProposalError(404, f"no proposal {proposal_id!r}")
            if p["status"] != "proposed":
                raise ProposalError(409, f"that proposal is already {p['status']}")
            origin = self.store.run(p["run_id"])
            project = self.projects.get(origin["project"])
            if project is None:
                raise ProposalError(404, f"the project {origin['project']!r} is not in the config")
            if edits is not None:
                if not isinstance(edits, dict) or set(edits) - {"title", "kind", "brief", "criteria"}:
                    raise ProposalError(400, "edits is an object with some of title, kind, brief and criteria")
                if p["task_ref"] and edits:
                    raise ProposalError(409, "the task was already created from this proposal: edit it in the tracker")
                merged, why = verdict.check_proposal({k: p[k] for k in ("title", "kind", "brief", "criteria")} | edits, self.kinds())
                if merged is None:
                    raise ProposalError(400, why)
                self.store.update_proposal(proposal_id, **merged)
                p = self.store.proposal(proposal_id)
            command = self.config.trackers[project.tracker]
            ref, key = p["task_ref"], None
            if not ref:
                marker = f"switchyard-proposal {p['run_id']}/{proposal_id}"
                try:
                    found = next((t for t in tracker.list_children(command, project.tracker_project, origin["task_ref"])
                                  if t.marker == marker), None)
                    kind = None if p["kind"] == project.default_kind else p["kind"]
                    if found:
                        # A tracker may have made the item and lost its kind (GitHub drops labels): approved, it would run as the default kind
                        if kind is not None and found.kind != kind:      # a pipeline's name is exact, case included
                            raise tracker.TrackerError(f"{found.key} exists but does not have the kind {kind!r}: set it on that item in the "
                                                       "tracker, then approve again")
                        ref, key = found.ref, found.key
                    else:
                        made = tracker.create_child(command, project.tracker_project, origin["task_ref"], p["title"], p["brief"],
                                                    p["criteria"], kind, marker)
                        ref, key = made["ref"], made["key"]
                except tracker.TrackerError as err:
                    self.store.failure("tracker_error", {"what": "proposal: create child", "project": project.id, "error": str(err)},
                                       task=json.loads(origin["task_snapshot"]).get("key") or origin["task_ref"])
                    raise ProposalError(502, f"the task could not be created in the tracker: {err}") from None
                self.store.update_proposal(proposal_id, task_ref=ref)
            try:
                out = self.approvals.approve(project.id, ref)
            except ApprovalError as err:
                raise ProposalError(err.status, f"the task exists ({key or ref}) but could not be approved: {err}; approve it again") from None
            self.store.update_proposal(proposal_id, status="approved")
            self.store.event("proposal_approved", {"proposal": proposal_id, "task_ref": ref, "key": out["key"]}, p["run_id"])
        result = dict(out, proposal=proposal_id, task_ref=ref, project=project.id)
        if run and self.dispatch is not None:
            result["run"] = self.dispatch(project.id, ref)       # every gate is checked, as for a Run click; the approval stands either way
        return result

    def dismiss(self, proposal_id):
        with self.lock:
            p = self.store.proposal(proposal_id)
            if p is None:
                raise ProposalError(404, f"no proposal {proposal_id!r}")
            if p["status"] != "proposed":
                raise ProposalError(409, f"that proposal is already {p['status']}")
            if p["task_ref"]:
                raise ProposalError(409, "the task was already created from this proposal: approve it again to finish, or remove the task in the tracker")
            self.store.update_proposal(proposal_id, status="dismissed")
            self.store.event("proposal_dismissed", {"proposal": proposal_id, "task_ref": p["task_ref"]}, p["run_id"])
        return {"proposal": proposal_id, "dismissed": True}
