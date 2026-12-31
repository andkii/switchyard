"""What a sent-back run is made of (docs/designs/send-back.md): the pipeline derived from the task's and the criterion added to the task. Pure functions."""
import dataclasses

from ...core.model import FINDINGS_FIX, Pipeline, Task

CRITERION = "Every finding the {} sent back is fixed"       # {}: who sent them, `owner` or `assistant`


def derive(pipeline: Pipeline) -> Pipeline | None:
    """The pipeline of a sent-back run (section 4): `findings_fix`, a copy of the first write stage that runs `on_findings` which always runs, then
    every stage but the write stages that always run. None when the pipeline has no such stage or makes no pull request."""
    fix = next((s for s in pipeline.stages if s.role == "write" and s.when == "on_findings"), None)
    if pipeline.output != "pr" or fix is None:
        return None
    stages = (dataclasses.replace(fix, name=FINDINGS_FIX, when="always"), *(s for s in pipeline.stages if not (s.role == "write" and s.when == "always")))
    source = pipeline.proposals_from if pipeline.proposals_from in {s.name for s in stages} else None      # the author stage is gone: the first stage
    return dataclasses.replace(pipeline, stages=stages, proposals_from=source)


def with_findings(task: Task, text: str, by: str = "owner") -> Task:
    """The task with the criterion of B4 added last: what every stage of a sent-back run is told. Not stored in the run's snapshot."""
    return dataclasses.replace(task, criteria=(*task.criteria, f"{CRITERION.format(by)}: {text}"))
