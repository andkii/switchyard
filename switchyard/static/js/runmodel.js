// What counts as waiting on the owner, and which runs fold into which: the rules over the runs the server sends, with no DOM.

/** How long the running stage's agent has written nothing, in seconds; null when the run is not running a stage that has written. @param {Run} r @param {number} at the time now, in seconds */
export const silentFor = (r, at) => (r.status === "running" && r.stage && r.stage.last_output_at) ? Math.max(0, at - r.stage.last_output_at) : null;

const DEFAULT_STALL_S = 300;

/** A running stage that has been quiet for longer than the server's `stall_after` (a display aid: nothing is stopped). @param {Run} r @param {number} at */
export const stalled = (r, at) => (silentFor(r, at) ?? 0) > ((r.stage && r.stage.stall_after) || DEFAULT_STALL_S);

export const BAD_OUTCOME = new Set(["checks_failed", "capped", "failed", "design_change"]);

// A run that ended `review_ready` waits for the owner to read it until Reviewed (workflow.md 5F.1).
// A design run of a workflow is not one: the workflow is what waits for the owner, once, whatever its number of revisions (workflowRow).
// A design that waits for the owner (to approve or ask for changes), or one that failed or needs rework: one row, whatever its number of runs.
const NEEDS_OWNER = new Set(["awaiting_owner", "failed", "rework"]);

// A failed design that the owner has started over (a live design of the same task) is not waiting for Retry any more.
/**
 * @param {Workflow} w
 * @param {Workflow[]} all
 */
export const needsOwner = (w, all) => NEEDS_OWNER.has(w.state) && !(w.state === "failed" && all.some(x => x.id !== w.id && !x.ended_at && x.project === w.project && x.task_ref === w.task_ref));

// A design run (a workflow's run that is not a child's) is not a row of its own once its design has left designing and revising: the design is what
// waits for the owner (workflowRow), or the owner has decided (approved, stopped). While the design is still designing or revising, as when its end
// was not recorded, the run stays a row, so that no review is lost.
/** @param {Run} r */
const ownedByDesign = r => !!r.workflow_id && !r.plan_id && !["designing", "revising", null, undefined].includes(r.workflow_state);

// A run whose task has a merged pull request (the observer saw it) was read by the owner, who merged it: it does not wait for Reviewed.
/**
 * @param {Run} r
 * @param {Snapshot} st
 */
const taskMerged = (r, st) => !!(st.merged && st.merged[`${r.project}/${r.task_ref}`]);

// A later run of a task (or of the same piece of a design) supersedes the earlier ones: Needs you shows the newest, and its row says how many earlier
// runs it stands for. The earlier runs stay in the run history.
/** @param {{project: string, task_ref: string | null, plan_id?: string | null}} r */
export const taskKey = r => `${r.project}/${r.task_ref}/${r.plan_id || ""}`;

// A run the owner stopped does not supersede an earlier one that still waits to be read, and a run without a task is never folded.
/** @param {Run[] | undefined} runs */
function newestRuns(runs) {
  const newest = new Map(), count = new Map();
  for (const r of runs || []) {
    if (!r.task_ref) continue;
    const k = taskKey(r);
    count.set(k, (count.get(k) || 0) + 1);
    if (r.outcome !== "stopped" && (!newest.has(k) || r.started_at > newest.get(k).started_at)) newest.set(k, r);
  }
  return {superseded: r => !!r.task_ref && newest.has(taskKey(r)) && newest.get(taskKey(r)).id !== r.id, earlier: r => (count.get(taskKey(r)) || 1) - 1};
}

// The runs Needs you lists: the ones that wait for an answer or ended badly, and the finished ones not yet read; the newest run of each task only.
/**
 * @param {Snapshot} st
 * @param {(project: string) => boolean} show whether the project filter lets a project through
 */
export function needsRuns(st, show) {
  const newest = newestRuns(st.runs);
  return {newest, runs: (st.runs || []).filter(r => show(r.project) && !ownedByDesign(r) && !newest.superseded(r) && (r.status === "waiting" || (r.status === "ended" && BAD_OUTCOME.has(r.outcome)))),
          finished: (st.runs || []).filter(r => isFinished(r, st) && show(r.project) && !newest.superseded(r))};
}

/**
 * @param {ReturnType<typeof newestRuns>} newest
 * @param {Run} r
 */
export const earlierText = (newest, r) => { const n = newest.earlier(r); return n ? `${n} earlier run${n > 1 ? "s" : ""} of it` : null; };

/**
 * @param {Run} r
 * @param {Snapshot} st
 */
const isFinished = (r, st) => r.status === "ended" && r.outcome === "review_ready" && !r.reviewed && !ownedByDesign(r) && !(r.pr_url && taskMerged(r, st));
