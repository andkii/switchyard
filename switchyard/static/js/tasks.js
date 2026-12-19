// The Tasks panel: the tree of tasks and the pieces of a design, the owner's actions on a task (run, approve, design, mark done) and the task drawer.
import {api} from "./api.js";
import {el, empty, fold, lamp, link, openFolds, row} from "./dom.js";
import {openDrawer} from "./drawer.js";
import {act, notice} from "./notice.js";
import {redraw} from "./redraw.js";
import {now, show, state} from "./state.js";
import {openTaskView} from "./taskview.js";

function startRun(project, task) {
  if (!confirm(`Start an agent run on ${task.key} (${task.title})?\nIt uses your Claude plan and ends in a pull request for you to review.`)) return;
  act("/api/runs", {project, task_ref: task.ref}, `Run started on ${task.key}.`);
}

// Approval is Switchyard's own record, copied to the tracker (workflow.md 5F.1). Only the page can make or undo it.
const taskPath = (project, task, what) => `/api/tasks/${encodeURIComponent(project)}/${encodeURIComponent(task.ref)}/${what}`;

// A child of an approved design runs from the design's drawer and needs no approval: the owner's Run there is it (workflow.md 6.3). The children are
// the tasks whose parent is the task of a design that is past its review.
const isDesignChild = (projectId, t) => !!t && !!t.parent_ref && ((state.snapshot && state.snapshot.workflows) || []).some(w =>
  w.project === projectId && w.task_ref === t.parent_ref && ["approved", "implementing", "rework", "ready"].includes(w.state));

const approvable = (projectId, t) => t && !t.ready && ["backlog", "unstarted"].includes(t.category) && !isDesignChild(projectId, t);

async function approveTask(project, task, run) {
  if (run && !confirm(`Approve ${task.key} (${task.title}) and start an agent run?\nIt uses your Claude plan and ends in a pull request for you to review.`)) return null;
  const out = await act(taskPath(project, task, "approve"), {run}, `Approved ${task.key}.`);
  if (out && !out.mirrored) notice(`${task.key} is approved here, not yet marked in the tracker (${out.mirror_error}). It will be retried.`, true);
  if (out && out.run && out.run.refused) notice(`Approved, but the run was refused at ${out.run.refused}: ${out.run.message}`, true);
  else if (out && out.run) notice(`Approved ${task.key} and started a run.`);
  return out;
}

const withdrawTask = (project, task) => act(taskPath(project, task, "withdraw"), {}, `Withdrew the approval of ${task.key}.`);

function approvalText(t) {
  const a = t.approval;
  const gaveUp = a && a.mirror === "pending" && a.tries >= 8 ? " (gave up copying it; click again to retry)" : "";
  if (a && a.state === "approved") return a.mirror === "pending" ? "approved here, not yet marked in the tracker" + gaveUp : a.by === "policy" ? "approved by policy" : "approved";
  if (a && a.state === "withdrawn") return a.mirror === "pending" ? "withdrawn here, not yet removed in the tracker" + gaveUp : "not approved (withdrawn)";
  return t.plan_approved ? "approved in the tracker" : "not approved";
}

// Closed tasks of a project, read when its Closed fold first opens (workflow.md 5B.4): {tasks} or {error}.
const closedTasks = {};

const closedLoading = new Set();

async function loadClosed(projectId) {
  if (closedLoading.has(projectId)) return;       // a re-render's toggle event must not start a second read
  closedLoading.add(projectId);
  try { closedTasks[projectId] = Object.assign(await api("/api/closed/" + encodeURIComponent(projectId)), {at: now()}); }
  catch (err) { closedTasks[projectId] = {error: err.message, at: now()}; }
  finally { closedLoading.delete(projectId); }
  redraw();
}

// Children under their parent (SWYD-50). A design's children are the pieces of its plan: each says which pieces it comes after.
const expanded = new Set();                  // "project/ref" of the parents whose children are shown

const planChild = (projectId, t) => { for (const w of (state.snapshot && state.snapshot.workflows) || []) { const c = w.project === projectId ? (w.children || []).find(c => c.task_ref === t.ref) : null; if (c) return {w, c}; } return null; };

function afterText(projectId, t) {
  const hit = planChild(projectId, t);
  if (!hit) return null;
  const live = id => hit.w.children.find(x => x.plan_id === id && !x.dropped);           // a dropped piece never runs: nothing waits for it
  const deps = hit.c.depends_on.map(live).filter(Boolean);
  const merged = c => !!(state.snapshot && state.snapshot.merged && state.snapshot.merged[`${projectId}/${c.task_ref}`]);
  if (merged(hit.c)) return "merged";
  const waiting = deps.filter(c => !merged(c));       // a piece may run once the pull request of each piece it comes after is merged (workflow.md 6.3)
  return waiting.length ? "waits for " + waiting.map(c => c.task_key).join(", ") : deps.length ? "ready: " + deps.map(c => c.task_key).join(", ") + " merged" : "ready: first piece";
}

function taskBranch(projectId, t, kids, extra, seen = new Set()) {
  seen.add(t.ref);                                   // a task is drawn once, whatever the parents say
  const mine = (kids.get(t.ref) || []).filter(c => !seen.has(c.ref));
  const head = taskRow(projectId, t, extra);
  if (!mine.length) return head;
  const key = `${projectId}/${t.ref}`;
  const open = expanded.has(key);
  const counts = new Map();
  for (const c of mine) counts.set(c.state, (counts.get(c.state) || 0) + 1);
  const summary = [...counts].map(([state, n]) => `${n} ${state}`).join(", ");
  const toggle = el("button", {type: "button", class: "branch", "aria-expanded": String(open), title: open ? "Hide the pieces under this task" : "Show the pieces under this task",
                               onclick: () => { if (expanded.has(key)) expanded.delete(key); else expanded.add(key); redraw(); }},
                    `${open ? "▾" : "▸"} ${mine.length} under it: ${summary}`);
  return el("div", null, head, el("div", {class: "branch-line"}, toggle),
            ...(open ? [el("div", {class: "nested"}, ...mine.map(c => taskBranch(projectId, c, kids, [el("span", {class: "tag"}, c.state), afterText(projectId, c) ? el("span", {class: "muted"}, afterText(projectId, c)) : null], seen)))] : []));
}

const taskRow = (projectId, t, extra) => row(null, [link(t.url, t.key, "key"),
  el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openTask(projectId, t); }}, t.title)],
  [...(extra || []), t.kind ? el("span", {class: "tag"}, t.kind) : null,
   waitingReason(projectId, t) ? el("span", {class: "muted", title: waitingReason(projectId, t)}, "waits: " + waitingReason(projectId, t).slice(0, 60)) : null,
   t.ready && state.snapshot && state.snapshot.runner && !hasWorkflow(projectId, t) ? el("button", {type: "button", title: "Start an agent run", onclick: () => startRun(projectId, t)}, "Run") : null,
   approvable(projectId, t) && state.snapshot && state.snapshot.runner ? el("button", {type: "button", title: "Approve this task: it can then run", onclick: () => approveTask(projectId, t, false)}, "Approve") : null,
   designable(projectId, t) ? el("button", {type: "button", title: "Start a design: a design document and a plan, reviewed before any code", onclick: () => startDesign(projectId, t)}, "Start design") : null,
   markable(projectId, t) ? el("button", {type: "button", title: "The pull request is merged: move the task to " + doneState(projectId), onclick: () => markDone(projectId, t)}, "Mark done") : null]);

// Start design (workflow.md 6.3): for a task whose kind has a workflow with a design phase and no workflow that has not ended.
// A task whose kind has a workflow does not run as one pipeline (the runner refuses it): the page offers Start design and no Run.
const hasWorkflow = (projectId, t) => (state.snapshot.workflow_kinds || []).includes(t.kind || ((state.snapshot.projects.find(p => p.id === projectId) || {}).default_kind));

const designable = (projectId, t) => state.snapshot && state.snapshot.runner && t.ready && hasWorkflow(projectId, t)
  && !(state.snapshot.workflows || []).some(w => w.project === projectId && w.task_ref === t.ref && !w.ended_at);

function startDesign(projectId, t) {
  if (!confirm(`Start a design for ${t.key} (${t.title})?\nIt uses your Claude plan and ends in a draft pull request for you to review.\nA design agent with write access to a draft branch runs first, then a read-only reviewer, then the same writer once more to fix what the review found, then the reviewer again; the guard blocks a push to the default branch, a merge and any config change. What each stage may do is under [pipelines.design] in Settings.`)) return;
  act("/api/workflows", {project: projectId, task_ref: t.ref}, `Design started for ${t.key}.`);
}

// Why the scheduler is not starting a ready task (workflow.md 5D.3).
const waitingReason = (projectId, t) => {
  const w = state.snapshot && state.snapshot.scheduler && state.snapshot.scheduler.waiting && state.snapshot.scheduler.waiting[`${projectId}/${t.ref}`];
  return w && t.ready ? w.message : null;
};

// Mark done (workflow.md 5D.7): the owner's click, shown when the observer saw a merge and the project names its done state.
const doneState = projectId => ((state.snapshot && state.snapshot.projects.find(p => p.id === projectId)) || {}).state_done;

const markable = (projectId, t) => state.snapshot && state.snapshot.merged && state.snapshot.merged[`${projectId}/${t.ref}`] && doneState(projectId) && !["completed", "cancelled"].includes(t.category);

function markDone(projectId, t) {
  if (!confirm(`Move ${t.key} (${t.title}) to ${doneState(projectId)}?\nThe pull request is merged. This is your decision; Switchyard never closes a task by itself.`)) return;
  act(taskPath(projectId, t, "done"), {}, `${t.key} marked done.`);
}

function closedFold(projectId) {
  const got = closedTasks[projectId];
  const rows = !got ? [empty(closedLoading.has(projectId) ? "Loading." : "Opens to load.")] : got.error ? [el("div", {class: "err"}, got.error)]
             : got.tasks.length ? got.tasks.map(t => taskRow(projectId, t)) : [empty("None.")];
  const reopened = openFolds.has("closed:" + projectId);     // a fold drawn open fires a toggle: not the owner's click
  let drawn = reopened;
  const d = fold("closed:" + projectId, el("span", null, "Closed", got && got.tasks ? el("span", null, got.tasks.length) : null), rows);
  d.addEventListener("toggle", () => {       // read again on an open 30 s after the last read, not on every re-render
    if (drawn) { drawn = false; return; }
    const got = closedTasks[projectId];
    if (d.open && (!got || now() - got.at > 30)) loadClosed(projectId);
  });
  return d;
}

// One group per state of the project, in the tracker's order (workflow.md 5B.4). States differ per project.
export function renderTasks(st) {
  const out = [];
  let total = 0;
  for (const p of st.projects.filter(p => show(p.id))) {
    const tasks = st.tasks[p.id];
    if (tasks === undefined) continue;
    out.push(el("h3", null, p.id, tasks.error ? el("span", {class: "err"}, tasks.error) : null));
    if (tasks.error) continue;
    const states = st.task_states[p.id] || [];
    const names = new Set(states.map(s => s.name));
    const groups = states.filter(s => s.category !== "completed" && s.category !== "cancelled").map(s => s.name);
    for (const t of tasks) if (!names.has(t.state) && !groups.includes(t.state)) groups.push(t.state);   // a state the list did not name
    const byRef = new Map(tasks.map(t => [t.ref, t]));
    const hasParent = t => !!t.parent_ref && byRef.has(t.parent_ref) && groups.includes(byRef.get(t.parent_ref).state) && t.parent_ref !== t.ref;
    const kids = new Map();
    for (const t of tasks) if (hasParent(t)) kids.set(t.parent_ref, [...(kids.get(t.parent_ref) || []), t]);
    const reached = new Set();                       // what hangs under a task that is not itself under another; a loop of parents has no such task and is listed flat
    const walk = t => { if (reached.has(t.ref)) return; reached.add(t.ref); for (const c of kids.get(t.ref) || []) walk(c); };
    for (const t of tasks) if (!hasParent(t)) walk(t);
    for (const [k, v] of kids) kids.set(k, v.filter(c => reached.has(c.ref)));
    const nested = t => hasParent(t) && reached.has(t.ref);
    for (const name of groups) {
      const here = tasks.filter(t => t.state === name && !nested(t));
      const counted = new Set(here.map(t => t.ref));
      const below = t => (kids.get(t.ref) || []).reduce((n, c) => counted.has(c.ref) ? n : (counted.add(c.ref), n + 1 + below(c)), 0);
      const under = here.reduce((n, t) => n + below(t), 0);
      const rows = here.map(t => taskBranch(p.id, t, kids));
      total += here.length + under;
      out.push(el("h4", null, name, el("span", null, under ? `${here.length} +${under}` : here.length)), ...(rows.length ? rows : [empty("None.")]));
    }
    out.push(closedFold(p.id));
  }
  if (!st.projects.some(p => show(p.id) && st.tasks[p.id] !== undefined)) out.unshift(empty("Loading tasks."));
  document.getElementById("n-tasks").textContent = String(total);
  document.getElementById("tasks").replaceChildren(...out);
}

function openTask(projectId, t) {
  openDrawer(t.key + " " + t.title, async fresh => {
    const task = await api(`/api/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(t.ref)}` + (fresh ? "?fresh=1" : ""));
    return [
      el("div", {class: "meta"}, link(task.url, task.key, "key"), task.state, task.kind && "kind " + task.kind,
         el("span", null, lamp(task.ready ? "green" : "", ""), " " + approvalText(task))),
      el("p", null, el("button", {type: "button", onclick: () => openTaskView(projectId, task.ref)}, "Task view"), " ",
         state.snapshot && state.snapshot.runner && task.ready ? el("button", {type: "button", onclick: () => startRun(projectId, task)}, "Run") : null, " ",
         state.snapshot && state.snapshot.runner && approvable(projectId, task) ? [el("button", {type: "button", onclick: async () => { if (await approveTask(projectId, task, false)) openTask(projectId, t); }}, "Approve"), " ",
                                                    el("button", {type: "button", onclick: async () => { if (await approveTask(projectId, task, true)) openTask(projectId, t); }}, "Approve and run")] : null,
         state.snapshot && state.snapshot.runner && task.ready && ["backlog", "unstarted"].includes(task.category)
           ? el("button", {type: "button", onclick: async () => { if (await withdrawTask(projectId, task)) openTask(projectId, t); }}, "Withdraw") : null),
      el("h3", null, "Brief"), el("p", {class: "brief"}, task.brief || "No brief."),
      el("h3", null, "Acceptance criteria"),
      task.criteria.length ? el("ol", null, task.criteria.map(c => el("li", null, c))) : empty("No criteria."),
    ];
  });
}
