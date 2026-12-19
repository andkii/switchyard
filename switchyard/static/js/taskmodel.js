// What the Tasks panel decides about tasks, with no DOM and no page state: the snapshot comes in as an argument, so a test can feed it any shape.

// A child of an approved design runs from the design's drawer and needs no approval: the owner's Run there is it (workflow.md 6.3). The children are
// the tasks whose parent is the task of a design that is past its review.
/**
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Task | null | undefined} t
 */
const isDesignChild = (snap, projectId, t) => !!t && !!t.parent_ref && ((snap && snap.workflows) || []).some(w =>
  w.project === projectId && w.task_ref === t.parent_ref && ["approved", "implementing", "rework", "ready"].includes(w.state));

/**
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Task | null | undefined} t
 */
export const approvable = (snap, projectId, t) => !!t && !t.ready && ["backlog", "unstarted"].includes(t.category) && !isDesignChild(snap, projectId, t);

/** What the approval of a task says, from Switchyard's record when there is one and from the tracker's mark otherwise. @param {Task} t */
export function approvalText(t) {
  const a = t.approval;
  const gaveUp = a && a.mirror === "pending" && a.tries >= 8 ? " (gave up copying it; click again to retry)" : "";
  if (a && a.state === "approved") return a.mirror === "pending" ? "approved here, not yet marked in the tracker" + gaveUp : a.by === "policy" ? "approved by policy" : "approved";
  if (a && a.state === "withdrawn") return a.mirror === "pending" ? "withdrawn here, not yet removed in the tracker" + gaveUp : "not approved (withdrawn)";
  return t.plan_approved ? "approved in the tracker" : "not approved";
}

/**
 * The design and the piece of its plan that a task is, if it is one.
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Task} t
 */
function planChild(snap, projectId, t) {
  for (const w of (snap && snap.workflows) || []) {
    const c = w.project === projectId ? (w.children || []).find(c => c.task_ref === t.ref) : null;
    if (c) return {w, c};
  }
  return null;
}

/**
 * Whether the pull request of a design is still open: the pull requests the page lists are the open ones, so a design PR that is not among them is
 * merged or closed (which of the two the page is not told), and no piece can run while it is open (workflow.md 6.3).
 * @param {Snapshot | null} snap
 * @param {Workflow} w
 */
export const designPrOpen = (snap, w) => {
  const open = snap && snap.prs && snap.prs[w.project];          // a project whose pull requests could not be read has {error}, not a list
  return !!w.design_pr && Array.isArray(open) && open.some(p => p.number === w.design_pr);
};

/** How a design's pull request is named: its number, and "open" while it is. @param {Snapshot | null} snap @param {Workflow} w */
export const designPrText = (snap, w) => w.design_pr ? `PR #${w.design_pr}${designPrOpen(snap, w) ? " open" : ""}` : null;

/**
 * Where a piece of a design stands: merged, waiting for the pieces it comes after, or free to run. Null for a task that is not a piece.
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Task} t
 * @returns {string | null}
 */
export function afterText(snap, projectId, t) {
  const hit = planChild(snap, projectId, t);
  if (!hit) return null;
  const live = id => hit.w.children.find(x => x.plan_id === id && !x.dropped);           // a dropped piece never runs: nothing waits for it
  const deps = hit.c.depends_on.map(live).filter(Boolean);
  const merged = c => !!(snap && snap.merged && snap.merged[`${projectId}/${c.task_ref}`]);
  if (merged(hit.c)) return "merged";
  if (designPrOpen(snap, hit.w)) return `waits for design PR #${hit.w.design_pr} to merge`;
  const waiting = deps.filter(c => !merged(c));       // a piece may run once the pull request of each piece it comes after is merged (workflow.md 6.3)
  return waiting.length ? "waits for " + waiting.map(c => c.task_key).join(", ") : deps.length ? "ready: " + deps.map(c => c.task_key).join(", ") + " merged" : "ready: first piece";
}

/**
 * Children under their parent (SWYD-50). A task hangs under its parent when the parent is in the list and in a state that is shown; what hangs under a task
 * that is not itself under another is drawn nested, and a loop of parents has no such task and is listed flat.
 * @param {Task[]} tasks
 * @param {string[]} groups the states shown, in order
 */
export function taskTree(tasks, groups) {
  const byRef = new Map(tasks.map(t => [t.ref, t]));
  const hasParent = t => !!t.parent_ref && byRef.has(t.parent_ref) && groups.includes(byRef.get(t.parent_ref).state) && t.parent_ref !== t.ref;
  /** @type {Map<string, Task[]>} */
  const kids = new Map();
  for (const t of tasks) if (hasParent(t)) kids.set(t.parent_ref, [...(kids.get(t.parent_ref) || []), t]);
  const reached = new Set();
  const walk = t => { if (reached.has(t.ref)) return; reached.add(t.ref); for (const c of kids.get(t.ref) || []) walk(c); };
  for (const t of tasks) if (!hasParent(t)) walk(t);
  for (const [k, v] of kids) kids.set(k, v.filter(c => reached.has(c.ref)));
  return {kids, nested: t => hasParent(t) && reached.has(t.ref)};
}

/**
 * The tasks of one state shown at the top level, and how many more hang under them, each counted once.
 * @param {Task[]} tasks
 * @param {string} name the state
 * @param {{kids: Map<string, Task[]>, nested: (t: Task) => boolean}} tree
 */
export function groupOf(tasks, name, {kids, nested}) {
  const here = tasks.filter(t => t.state === name && !nested(t));
  const counted = new Set(here.map(t => t.ref));
  const below = t => (kids.get(t.ref) || []).reduce((n, c) => counted.has(c.ref) ? n : (counted.add(c.ref), n + 1 + below(c)), 0);
  return {here, under: here.reduce((n, t) => n + below(t), 0)};
}
