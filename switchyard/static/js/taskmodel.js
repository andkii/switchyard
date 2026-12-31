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

// A lapsed approval is still on record, and its mark in the tracker: withdrawing it keeps the text put back from approving the task again.
/** @param {Task} t */
export const withdrawable = t => (t.ready || !!(t.approval && t.approval.lapsed)) && ["backlog", "unstarted"].includes(t.category);

/** What the approval of a task says, from Switchyard's record when there is one and from the tracker's mark otherwise. @param {Task} t */
export function approvalText(t) {
  const a = t.approval;
  const gaveUp = a && a.mirror === "pending" && a.tries >= 8 ? " (gave up copying it; click again to retry)" : "";
  if (a && a.lapsed) return "not approved (the title, brief or criteria changed since it was approved)" + (a.mirror === "pending" ? ", not yet marked in the tracker" + gaveUp : "");
  if (a && a.state === "approved") return a.mirror === "pending" ? "approved here, not yet marked in the tracker" + gaveUp : a.by === "policy" ? "approved by policy" : a.by === "assistant" ? "approved by the assistant" : "approved";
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

// The most open pull requests the server lists for a project (`OPEN_PRS_LIMIT` in `githost.py`).
const OPEN_PRS_LIMIT = 100;

/**
 * Whether the Designs panel folds a design away: it is ready or stopped and its pull request is not open. A failed one can be retried, so it stays listed.
 * A design with a pull request stays listed while its project's list was not read (none yet, or `{error}`) or is as long as it can be (it may be cut):
 * that pull request may be open. A project no longer in the config has no list to wait for.
 * @param {Snapshot | null} snap
 * @param {Workflow} w
 */
export const designFinished = (snap, w) => {
  if (!["ready", "stopped"].includes(w.state)) return false;
  if (!w.design_pr || snap && snap.projects && !snap.projects.some(p => p.id === w.project)) return true;
  const open = snap && snap.prs && snap.prs[w.project];
  return Array.isArray(open) && open.length < OPEN_PRS_LIMIT && !designPrOpen(snap, w);
};

/** How a design's pull request is named: its number, and "open" while it is. @param {Snapshot | null} snap @param {Workflow} w */
export const designPrText = (snap, w) => w.design_pr ? `PR #${w.design_pr}${designPrOpen(snap, w) ? " open" : ""}` : null;

/**
 * Where a piece of a design stands, in words: merged; what it waits for (the design's own pull request while it is open, the pieces it comes after that are
 * not merged); its task being already started or finished, which no run can start; or free to run.
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Workflow} w the design the piece belongs to
 * @param {WorkflowChild} c the piece
 * @returns {string}
 */
function pieceStatus(snap, projectId, w, c) {
  const live = /** @param {string} id */ id => w.children.find(x => x.plan_id === id && !x.dropped);           // a dropped piece never runs: nothing waits for it
  const deps = c.depends_on.map(live).filter(Boolean);
  const merged = /** @param {WorkflowChild} x */ x => !!(snap && snap.merged && snap.merged[`${projectId}/${x.task_ref}`]);
  if (merged(c)) return "merged";
  if (designPrOpen(snap, w)) return `waits for design PR #${w.design_pr} to merge`;
  const waiting = deps.filter(x => !merged(x));       // a piece may run once the pull request of each piece it comes after is merged (workflow.md 6.3)
  if (waiting.length) return "waits for " + waiting.map(x => x.task_key).join(", ");
  const list = snap && snap.tasks && snap.tasks[projectId];
  const task = Array.isArray(list) ? list.find(t => t.ref === c.task_ref) : null;
  if (task && !["backlog", "unstarted"].includes(task.category)) return `its task is ${task.state}: no run can start it`;          // the gates refuse a task that is not unstarted
  return deps.length ? "ready: " + deps.map(x => x.task_key).join(", ") + " merged" : "ready: first piece";
}

/**
 * Where a piece of a design stands, for the task that is the piece. Null for a task that is not a piece.
 * @param {Snapshot | null} snap
 * @param {string} projectId
 * @param {Task} t
 * @returns {string | null}
 */
export function afterText(snap, projectId, t) {
  const hit = planChild(snap, projectId, t);
  return hit ? pieceStatus(snap, projectId, hit.w, hit.c) : null;
}

/**
 * A design's pieces by what they depend on: those with nothing to wait for first, then each level after the pieces it comes after, with what blocks each.
 * A dropped piece is last. A loop in `depends_on` does not hang it: a piece counts its way down at most once.
 * @param {Snapshot | null} snap
 * @param {Workflow} w
 * @returns {{child: WorkflowChild, depth: number, text: string, ready: boolean}[]}
 */
export function piecesByDependency(snap, w) {
  const byId = new Map(w.children.map(c => [c.plan_id, c]));
  /** @type {Map<string, number>} */
  const depth = new Map();
  /** @param {string} id @param {string[]} [seen] @returns {number} */
  const level = (id, seen = []) => {
    if (!depth.has(id)) depth.set(id, 1 + Math.max(0, ...(byId.get(id)?.depends_on || []).filter(d => byId.has(d) && !seen.includes(d) && d !== id && !byId.get(d)?.dropped).map(d => level(d, [...seen, id]))));
    return /** @type {number} */ (depth.get(id));
  };
  const rows = w.children.map((child, i) => ({child, i, depth: child.dropped ? Infinity : level(child.plan_id), text: child.dropped ? "dropped: nothing waits for it" : pieceStatus(snap, w.project, w, child)}));
  rows.sort((a, b) => a.depth - b.depth || a.i - b.i);
  return rows.map(r => ({child: r.child, depth: r.depth, text: r.text, ready: r.text.startsWith("ready")}));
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

/**
 * Where a task shown on its own belongs when it has a parent that is not above it in the list (SWYD-50): the parent's key when the list has it
 * (in a state the list does not show), else the start of the parent's reference, which is all the page has for a parent that is not in the list or
 * is in another project. Empty for a task with no parent.
 * @param {Task[]} tasks
 * @param {Task} t
 */
export function parentNote(tasks, t) {
  if (!t.parent_ref) return "";
  const parent = tasks.find(x => x.ref === t.parent_ref);
  return parent ? `under ${parent.key} (${parent.state})` : `under a task not in this list (${t.parent_ref.slice(0, 8)})`;
}
