// What counts as waiting on the owner, and which runs fold into which: the rules over the runs the server sends, with no DOM.
import {mmss} from "./dom.js";

/** How long the running stage's agent has written nothing, in seconds; null when the run is not running a stage that has written. @param {Run} r @param {number} at the time now, in seconds */
export const silentFor = (r, at) => (r.status === "running" && r.stage && r.stage.last_output_at) ? Math.max(0, at - r.stage.last_output_at) : null;

const DEFAULT_STALL_S = 300;

/** A running stage that has been quiet for longer than the server's `stall_after` (a display aid: nothing is stopped). @param {Run} r @param {number} at */
export const stalled = (r, at) => (silentFor(r, at) ?? 0) > ((r.stage && r.stage.stall_after) || DEFAULT_STALL_S);

/** What a run that waits for a usage limit says (usage-limit.md U7). @param {{text: string, until: number}} waits `run_view.waits` @param {(t: number) => string} time how a time is written */
export const waitText = (waits, time) => `${waits.text}, until ${time(waits.until)}`;

/**
 * The badges of a running run's row (SWYD-85): the stage, its time and turns against the caps, and a warning when it is quiet. A run that waits for a
 * usage limit has no clock: its stage and, in full, what it waits for (usage-limit.md U7). A lost run has no clock either, and says it is lost.
 * @param {Run} r
 * @param {number} at the time now, in seconds
 * @param {(t: number) => string} time how a time is written
 * @returns {{text: string, warn?: boolean}[]}
 */
export function rowBadges(r, at, time) {
  const st = r.stage;
  const lost = r.status === "lost";
  if (!st) return [lost ? {text: "lost", warn: true} : {text: "starting"}];
  const c = st.caps;
  const turns = {text: `${st.turns ?? 0}${c ? "/" + c.turns : ""} turns`};
  if (lost) return [{text: st.name}, turns, {text: "lost", warn: true}];
  if (r.waits) return [{text: st.name}, {text: waitText(r.waits, time), warn: true}];
  const sec = st.started_at && r.status === "running" ? at - st.started_at : 0;
  return [{text: st.name}, {text: mmss(sec) + (c ? "/" + mmss(c.seconds) : "")}, turns,
          ...(stalled(r, at) ? [{text: "quiet " + mmss(silentFor(r, at)), warn: true}] : [])];
}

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

// A run is superseded when a later run of the same task ended `review_ready`: that is the run to read now. A later run that failed, was stopped or is
// still going does not hide an earlier one, so a run that waits to be read is never hidden by one that has nothing to read. Whether the later run was
// read does not matter: marking the latest Reviewed covers the runs it superseded. A run without a task is never folded.
/** @param {Run[] | undefined} runs */
function newestRuns(runs) {
  const readable = new Map();                       // task key -> the newest run of it that ended review_ready
  for (const r of runs || []) {
    if (!r.task_ref || r.outcome !== "review_ready") continue;
    const k = taskKey(r);
    if (!readable.has(k) || r.started_at > readable.get(k).started_at) readable.set(k, r);
  }
  /** @param {Run} r */
  const below = r => (runs || []).filter(x => x.task_ref && taskKey(x) === taskKey(r) && x.started_at < r.started_at).sort((a, b) => b.started_at - a.started_at);
  return {superseded: r => !!r.task_ref && readable.has(taskKey(r)) && readable.get(taskKey(r)).started_at > r.started_at,
          /** the runs the row of `r` stands for, newest first: those before it when it is the run to read, else those of its branch it was sent back from */
          earlier: r => (!r.task_ref ? [] : r.outcome === "review_ready" ? below(r) : r.sent_back_from ? below(r).filter(x => x.superseded && x.branch === r.branch) : [])};
}

// A run that ended badly waits until the owner marks it reviewed, or its task has a merged pull request (the observer saw it).
// A sent-back run that was stopped is one too: it is what its branch waits with (send-back.md B8).
const endedBadly = (r, st) => r.status === "ended" && (BAD_OUTCOME.has(r.outcome) || (r.outcome === "stopped" && !!r.sent_back_from)) && !r.reviewed && !taskMerged(r, st);

// The runs Needs you lists: the ones that wait for an answer or ended badly, and the finished ones not yet read; the newest run of each task only.
/**
 * @param {Snapshot} st
 * @param {(project: string) => boolean} show whether the project filter lets a project through
 */
export function needsRuns(st, show) {
  const newest = newestRuns(st.runs);
  return {newest, runs: (st.runs || []).filter(r => show(r.project) && !r.superseded && !ownedByDesign(r) && !newest.superseded(r) && (r.status === "waiting" || endedBadly(r, st))),
          finished: (st.runs || []).filter(r => isFinished(r, st) && !r.superseded && show(r.project) && !newest.superseded(r))};
}

/**
 * Where a run is, from the position the server stored, in words; null for a run made before the position was stored or one that has ended.
 * @param {{phase: string | null, next_stage: string | null} | null | undefined} position
 * @param {number} [resumed] how many times the run was picked up again after a restart
 */
export function positionText(position, resumed = 0) {
  if (!position || !position.phase || position.phase === "done") return resumed ? `resumed after a restart${resumed > 1 ? ` (${resumed} times)` : ""}` : null;
  const at = {setup: "starting: the worktree and the tracker are being set up", waiting: "waiting for your answer", finishing: "ending: push, pull request, summary",
              stages: position.next_stage ? `next stage: ${position.next_stage}` : "all stages done"}[position.phase] || position.phase;
  return `${at}${resumed ? `; resumed after a restart${resumed > 1 ? ` (${resumed} times)` : ""}` : ""}`;
}

/**
 * How a run in a task's chain began, in words: who started it, and the outcome of the run before it, which is why there is one more (a run only starts
 * after another when the owner or the scheduler started the task again). The first run has nothing before it.
 * @param {{id: string, outcome: string | null, status: string, trigger: string | null}[]} chain the runs of one task, oldest first
 * @param {number} i the position in the chain
 */
export function chainNote(chain, i) {
  const by = chain[i].trigger === "auto" ? "started by the scheduler" : chain[i].trigger === "owner" ? "started by you" : "started";
  if (i === 0) return by;
  const before = chain[i - 1];
  const after = before.status !== "ended" ? "while the run before was still " + before.status : "after a run that " + ({review_ready: "was ready for review", failed: "failed", stopped: "was stopped", capped: "hit a cap", checks_failed: "failed its checks", design_change: "needed a design change"}[before.outcome || ""] || "ended");
  return `${by} ${after}`;
}

/**
 * The run a session of the Sessions panel is: the session of a run's stage works in the run's worktree, which is its cwd (workflow.md 4.2). A session that is
 * in no run's worktree is not Switchyard's (the owner's own, or another tool's) and has none.
 * @template {{worktree: string | null}} R
 * @param {R[]} runs
 * @param {{cwd?: string | null}} session
 * @returns {R | undefined}
 */
export const runOfSession = (runs, session) => (session.cwd ? runs.find(r => r.worktree && r.worktree === session.cwd) : undefined);

/** A count of tokens as the page writes it: 842, 12.3k, 1.2M. @param {number} n */
export const tokenText = n => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(n);

/**
 * What a stage or a run cost, from the figures of its result line (SWYD-36): the tokens in, out and in the cache, and the CLI's own cost in dollars. Empty when
 * nothing was recorded (a stage that has not ended, or one made before the figures were stored).
 * @param {{input_tokens?: number | null, output_tokens?: number | null, cache_write_tokens?: number | null, cache_read_tokens?: number | null, cost_usd?: number | null}} f
 */
export function figureText(f) {
  if (f.input_tokens == null && f.cost_usd == null) return "";
  const tokens = f.input_tokens == null ? "" : `${tokenText(f.input_tokens)} in, ${tokenText(f.output_tokens ?? 0)} out, cache ${tokenText(f.cache_write_tokens ?? 0)} written, ${tokenText(f.cache_read_tokens ?? 0)} read`;
  const cost = f.cost_usd == null ? "" : "USD " + f.cost_usd.toFixed(2);
  return [tokens, cost].filter(Boolean).join(", ");
}

/**
 * The figures of a whole run (`run_view.figures`), with how many of its stages they are from when that is not all of them.
 * @param {{input: number, output: number, cache_write: number, cache_read: number, cost_usd: number, stages: number, of: number} | null | undefined} t
 */
export function totalText(t) {
  if (!t) return "";
  const text = figureText({input_tokens: t.input, output_tokens: t.output, cache_write_tokens: t.cache_write, cache_read_tokens: t.cache_read, cost_usd: t.cost_usd});
  return t.stages < t.of ? `${text} (from ${t.stages} of ${t.of} stages)` : text;
}


/**
 * @param {Run} r
 * @param {Snapshot} st
 */
const isFinished = (r, st) => r.status === "ended" && r.outcome === "review_ready" && !r.reviewed && !ownedByDesign(r) && !(r.pr_url && taskMerged(r, st));

/**
 * The cost on a run's row (SWYD-54): the dollars of the stages that have ended; "so far" while the run is not over, because a stage still running has recorded none yet. Empty when no cost was recorded.
 * @param {{cost_usd: number}} t `run_view.figures`
 * @param {string} status the run's status
 */
export const costText = (t, status) => t.cost_usd > 0 ? `USD ${t.cost_usd.toFixed(2)}${status === "ended" ? "" : " so far"}` : "";

/**
 * What a running stage has used so far, from its stream: the tokens in and in the cache. No output or dollars: those come only with the stage's last line.
 * @param {{input: number, cache_write: number, cache_read: number} | null | undefined} t
 */
export const liveTokensText = t => t ? `${tokenText(t.input)} in, cache ${tokenText(t.cache_write)} written, ${tokenText(t.cache_read)} read so far` : "";
