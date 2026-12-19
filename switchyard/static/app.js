// Switchyard dashboard. State arrives on /api/events, read with fetch so the token header is sent.
// Every value from a tracker, gh or a CLI is inserted as text, never as HTML.
"use strict";

const TOKEN_KEY = "switchyard-token";   // localStorage: the token is stable across restarts (design 9.2)
const FILTER_KEY = "switchyard-project";
const TOKEN_HEADER = "X-Switchyard-Token";
const RETRY_MS = 5000;
const SILENCE_MS = 45000;          // the server sends at least a keepalive every 15 s
const ENDED = new Set(["done", "stopped", "failed"]);
const WINDOW_LABEL = {five_hour: "5h", seven_day: "7d"};
const OTHER = "other";             // sessions outside every configured project
const TRANSCRIPT_MS = 3000;        // how often an open transcript asks for new lines

let token = null;
let last = null;                   // last state received
let clockOffset = 0;               // server time minus local time, seconds
let filter = sessionStorage.getItem(FILTER_KEY) || "";
let drawerLoad = null;             // reloads what the drawer shows
let drawerSeq = 0;                 // only the latest load may fill the drawer
let askAbort = null;               // stops the running Ask when the drawer closes
let askConversation = null;        // session id of the Ask conversation shown in the drawer
const openFolds = new Set();       // folds the owner opened, kept open across re-renders

// --- helpers -------------------------------------------------------------------------------------------

function el(tag, attrs, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) e.append(c instanceof Node ? c : String(c));
  return e;
}

function link(url, text, cls) {
  return /^https?:\/\//.test(url || "") ? el("a", {href: url, target: "_blank", rel: "noopener", class: cls}, text)
                                       : el("span", {class: cls}, text);
}

const lamp = (kind, title) => el("span", {class: "lamp " + kind, title, "aria-label": title});
const now = () => Date.now() / 1000 + clockOffset;

function ago(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return s + "s";
  if (s < 5400) return Math.round(s / 60) + "m";
  if (s < 172800) return Math.round(s / 3600) + "h";
  return Math.round(s / 86400) + "d";
}

function row(lampNode, main, side, cls) {
  const items = [side].flat().filter(x => x != null && x !== "").map(x => x instanceof Node ? x : el("span", null, x));
  return el("div", {class: "row" + (cls ? " " + cls : "")}, lampNode || el("span"), el("div", {class: "main"}, main),
            el("div", {class: "side"}, items));
}

const empty = text => el("div", {class: "empty"}, text);

// A folded list that always shows its count. `key` names it across re-renders.
function fold(key, summary, rows) {
  const d = el("details", {open: openFolds.has(key)}, el("summary", null, summary), rows);
  d.addEventListener("toggle", () => { if (d.open) openFolds.add(key); else openFolds.delete(key); });
  return d;
}
const show = project => !filter || project === filter;

// A 401 means the token was rotated; only the printed URL gives the new one. Another tab may already hold it in
// localStorage (shared by every tab of the origin), so remove only the token this tab sent.
function forgetToken() {
  if (localStorage.getItem(TOKEN_KEY) === token) localStorage.removeItem(TOKEN_KEY);
}

async function api(path, method, payload) {
  const headers = {[TOKEN_HEADER]: token};
  if (payload !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, {method: method || "GET", headers, cache: "no-store",
                                 body: payload === undefined ? undefined : JSON.stringify(payload)});
  const body = await res.json().catch(() => ({}));
  if (res.status === 401) forgetToken();
  if (!res.ok) {
    const err = new Error(body.error || (body.refused ? `refused at the ${body.refused} gate: ${body.message}` : "HTTP " + res.status));
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}

// --- sessions: live means the process exists (status is given only then, per the agent-view docs) --------

const live = s => s.status != null;
const needsYou = s => live(s) && (s.state === "blocked" || s.status === "waiting");
const ended = s => !live(s) && ENDED.has(s.state);
const notRunning = s => !live(s) && !ENDED.has(s.state);   // its last state says blocked or working, but no process

function sessionLamp(s) {
  if (!live(s)) return lamp("stale", "not running");
  if (needsYou(s)) return lamp("red", "needs you");
  if (s.status === "busy") return lamp("green", "busy");
  return lamp("", s.status);
}

// The lamp says live or not; the text says what the session is doing or waiting for.
function sessionState(s) {
  if (needsYou(s)) return s.waiting_for || s.state;
  return live(s) ? s.status : s.state;
}

function copyAttach(button, id) {
  const command = "claude attach " + id;
  navigator.clipboard.writeText(command).then(
    () => { button.textContent = "copied"; setTimeout(() => { button.textContent = id; }, 1200); },
    () => { button.title = command; });
}

// The run a session is: the session of a run's stage works in the run's worktree, which is its cwd.
const runOfSession = s => ((last && last.runs) || []).find(r => r.worktree && r.worktree === s.cwd);

function sessionRow(s) {
  const run = runOfSession(s);
  const side = [el("span", null, sessionState(s)), ago(now() - s.started_at / 1000)];
  if (s.id) {
    side.push(el("button", {type: "button", title: "Copy claude attach " + s.id,
                            onclick: e => copyAttach(e.currentTarget, s.id)}, el("code", null, s.id)));
    if (live(s)) side.push(el("button", {type: "button", onclick: () => openLogs(s)}, "Logs"));
  }
  side.push(el("button", {type: "button", title: s.id && live(s) ? "Open its terminal" : "Read its transcript",
                          onclick: () => (s.id && live(s) ? openTerminal(s) : openTranscript(s))}, "Open"));
  return row(sessionLamp(s), [s.name || s.session_id.slice(0, 8), " ", el("span", {class: "tag"}, s.project || OTHER),
              ...(run ? [" ", el("span", {class: "tag"}, "run"), " ", el("a", {href: "#", class: "title", title: "Open the run this session is",
                                                                              onclick: e => { e.preventDefault(); openRun(run.id); }},
                                                                         [run.key || run.id.slice(0, 8), run.stage ? " " + run.stage.name : ""].join(""))] : []),
              ...(s.activity ? [el("div", {class: "activity"}, s.activity)] : [])],
             side);
}

// --- panels ----------------------------------------------------------------------------------------------

function sessionsShown(st) { return st.hand_sessions.filter(s => show(s.project || OTHER)); }

function renderNeeds(st) {
  const sessions = sessionsShown(st);
  const needs = sessions.filter(needsYou);
  const stale = sessions.filter(notRunning);
  const pending = (st.pending || []).filter(p => p.expires_at > now());
  const {runs, finished, newest} = needsRuns(st);
  const designs = (st.workflows || []).filter(w => show(w.project) && needsOwner(w, st.workflows));      // a failed one has ended, and still waits for Retry
  const proposed = proposalGroups(st);
  const total = pending.length + runs.length + designs.length + finished.length + proposed.length + needs.length;
  document.getElementById("n-needs").textContent = total;
  const box = document.getElementById("needs");
  const sig = JSON.stringify([pending.map(p => [p.id, p.summary]), runs, designs.map(w => [w.id, w.project, w.state, w.revisions, w.design_pr, w.key, w.title]), finished.map(r => [r.id, r.pr_url]), proposed, needs, stale.map(s => s.id)]);
  if (box.dataset.sig === sig) return;                 // nothing in it changed: leave it, so a click or a half-typed answer is not lost
  box.dataset.sig = sig;
  const typed = new Map([...box.querySelectorAll(".answer textarea")].map(t => [t.dataset.run, {v: t.value, focus: document.activeElement === t,
                                                                                               from: t.selectionStart, to: t.selectionEnd}]));
  const edited = new Map([...box.querySelectorAll(".proposal [data-field]")].map(f => [f.dataset.field, {v: f.value, focus: document.activeElement === f,
                                                                                                         from: f.selectionStart, to: f.selectionEnd}]));
  box.replaceChildren(
    ...pending.map(pendingCard),
    ...runs.map(r => r.status === "waiting" ? el("div", null, runRow(r, earlierText(newest, r)), answerForm(r)) : runRow(r, earlierText(newest, r))),
    ...designs.map(workflowRow),
    ...finished.map(r => finishedRow(r, earlierText(newest, r))),
    ...proposed.map(proposalCard),
    ...(needs.length ? needs.map(sessionRow) : total ? [] : [empty("Nothing is waiting for you.")]),
    ...(stale.length ? [fold("not-running", stale.length + " not running", stale.map(sessionRow))] : []));
  for (const t of box.querySelectorAll(".answer textarea")) {
    const k = typed.get(t.dataset.run);
    if (!k) continue;
    t.value = k.v;
    if (k.focus) { t.focus(); t.setSelectionRange(k.from, k.to); }
  }
  for (const f of box.querySelectorAll(".proposal [data-field]")) {         // half-edited proposals survive a redraw
    const k = edited.get(f.dataset.field);
    if (!k || f.disabled) continue;
    f.value = k.v;
    if (k.focus) { f.focus(); if (f.setSelectionRange && k.from != null) f.setSelectionRange(k.from, k.to); }
  }
}

// --- runs: the Running panel, pending actions, the run detail (design workflow.md P2c-4, S§8, S§9.5) ------------

const BAD_OUTCOME = new Set(["checks_failed", "capped", "failed", "design_change"]);
const OUTCOME_LABEL = {review_ready: "ready for review", checks_failed: "checks failed", capped: "hit a cap", failed: "failed", stopped: "stopped", design_change: "needs a design change"};
let runDetail = null;              // {id} while the drawer shows a run
let noticeTimer = null;

function notice(text, bad) {
  const n = document.getElementById("notice");
  n.textContent = text;
  n.className = "notice" + (bad ? " bad" : "");
  n.hidden = !text;
  clearTimeout(noticeTimer);
  if (text) noticeTimer = setTimeout(() => { n.hidden = true; }, 20000);
}

// A POST the owner chose to make; a refusal (a gate, a claim) is shown as it came, not as an error page.
async function act(path, body, done) {
  try {
    const out = await api(path, "POST", body);
    notice(done || "Done.");
    return out;
  } catch (err) {
    notice(err.message, true);
    return null;
  }
}

function startRun(project, task) {
  if (!confirm(`Start an agent run on ${task.key} (${task.title})?\nIt uses your Claude plan and ends in a pull request for you to review.`)) return;
  act("/api/runs", {project, task_ref: task.ref}, `Run started on ${task.key}.`);
}

// Approval is Switchyard's own record, copied to the tracker (workflow.md 5F.1). Only the page can make or undo it.
const taskPath = (project, task, what) => `/api/tasks/${encodeURIComponent(project)}/${encodeURIComponent(task.ref)}/${what}`;
// A child of an approved design runs from the design's drawer and needs no approval: the owner's Run there is it (workflow.md 6.3). The children are
// the tasks whose parent is the task of a design that is past its review.
const isDesignChild = (projectId, t) => !!t && !!t.parent_ref && ((last && last.workflows) || []).some(w =>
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

const runLabel = r => el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openRun(r.id); }}, [r.key, " ", r.title].join(""));
const mmss = s => { s = Math.max(0, Math.round(s)); return s >= 3600 ? `${Math.floor(s / 3600)}h${String(Math.floor(s % 3600 / 60)).padStart(2, "0")}m` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`; };

function capsText(r) {
  const st = r.stage;
  if (!st) return "starting";
  const sec = st.started_at && r.status === "running" ? now() - st.started_at : 0;
  const c = st.caps;
  const quiet = silentFor(r);
  return [st.name, `${mmss(sec)}${c ? "/" + mmss(c.seconds) : ""}`, `${st.turns ?? 0}${c ? "/" + c.turns : ""} turns`,
          ...(quiet === null ? [] : [`· output ${quiet < 5 ? "now" : mmss(quiet) + " ago"}${quiet > STALL_S ? " (quiet: may be stuck)" : ""}`])].join(" ");
}
// How long the running stage's agent has written nothing. A display aid only (the stage's wall-clock and turn caps still decide): a model thinking
// or a long tool call is quiet too, so past STALL_S it is flagged, not stopped.
const STALL_S = 300;
const silentFor = r => (r.status === "running" && r.stage && r.stage.last_output_at) ? Math.max(0, now() - r.stage.last_output_at) : null;
const stalled = r => (silentFor(r) || 0) > STALL_S;

// Follow-up work a run proposed (workflow.md 5F.2): the owner edits it, approves it into a task, or dismisses it.
function proposalGroups(st) {
  const groups = new Map();
  for (const p of st.proposals || []) {
    if (!show(p.project)) continue;
    if (!groups.has(p.run_id)) groups.set(p.run_id, {run_id: p.run_id, key: p.key, title: p.run_title, items: []});
    groups.get(p.run_id).items.push(p);
  }
  return [...groups.values()];
}

function proposalCard(g) {
  return el("div", {class: "pending"},
            el("div", null, el("b", null, `${g.key} ${g.title}: proposed follow-up work`), " ",
               el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openRun(g.run_id); }}, "open the run")),
            ...g.items.map(proposalForm));
}

function proposalForm(p) {
  const title = el("input", {type: "text", value: p.title, maxlength: "200", "aria-label": "Title", class: "wide"});
  const kinds = (last && last.kinds && last.kinds.length) ? last.kinds : [p.kind];
  const kind = el("select", {"aria-label": "Kind"}, ...kinds.map(k => el("option", {value: k, selected: k === p.kind}, k)));
  for (const [name, f] of [["title", title], ["kind", kind]]) f.dataset.field = `${p.id}:${name}`;
  const brief = el("textarea", {rows: "5", maxlength: "8000", "aria-label": "Brief"});
  brief.value = p.brief;
  const criteria = el("textarea", {rows: "4", "aria-label": "Acceptance criteria, one per line"});
  criteria.value = p.criteria.join("\n");
  brief.dataset.field = `${p.id}:brief`;
  criteria.dataset.field = `${p.id}:criteria`;
  const created = !!p.task_ref;                  // the task exists already (a retry): its fields are edited in the tracker
  for (const f of [title, kind, brief, criteria]) f.disabled = created;
  const decide = async (what, body, run) => {
    if (run && !confirm(`Create a task from "${title.value}", approve it and start an agent run?\nIt uses your Claude plan and ends in a pull request for you to review.`)) return;
    const buttons = [...box.querySelectorAll("button")];
    buttons.forEach(b => { b.disabled = true; });
    const out = await act(`/api/proposals/${encodeURIComponent(p.id)}/${what}`, body,
                          what === "dismiss" ? "Dismissed." : run ? "Task created and approved." : "Task created and approved.");
    if (!out) buttons.forEach(b => { b.disabled = false; });
    else if (out.run && out.run.refused) notice(`Created and approved ${out.key}, but the run was refused at ${out.run.refused}: ${out.run.message}`, true);
    else if (out.run) notice(`Created ${out.key}, approved it and started a run.`);
    else if (out.mirrored === false) notice(`${out.key} is approved here, not yet marked in the tracker (${out.mirror_error}). It will be retried.`, true);
  };
  const edits = () => ({title: title.value, kind: kind.value, brief: brief.value, criteria: criteria.value.split("\n").map(s => s.trim()).filter(Boolean)});
  const box = el("div", {class: "proposal"},
                 el("label", null, "Title ", title), " ", el("label", null, "Kind ", kind),
                 el("label", {class: "block"}, "Brief", brief), el("label", {class: "block"}, "Acceptance criteria, one per line", criteria),
                 el("div", {class: "pending-act"},
                    el("button", {type: "button", title: "Create the task and approve it", onclick: () => decide("approve", created ? {} : {edits: edits()}, false)}, "Approve"),
                    el("button", {type: "button", title: "Create the task, approve it and start a run", onclick: () => decide("approve", created ? {run: true} : {edits: edits(), run: true}, true)}, "Approve and run"),
                    created ? el("span", {class: "muted"}, "the task exists; approving it again finishes the job")
                            : el("button", {type: "button", onclick: () => decide("dismiss", {}, false)}, "Dismiss")));
  return box;
}

// A run that ended `review_ready` waits for the owner to read it until Reviewed (workflow.md 5F.1).
// A design run of a workflow is not one: the workflow is what waits for the owner, once, whatever its number of revisions (workflowRow).
// A design that waits for the owner (to approve or ask for changes), or one that failed or needs rework: one row, whatever its number of runs.
const NEEDS_OWNER = new Set(["awaiting_owner", "failed", "rework"]);
// A failed design that the owner has started over (a live design of the same task) is not waiting for Retry any more.
const needsOwner = (w, all) => NEEDS_OWNER.has(w.state) && !(w.state === "failed" && all.some(x => x.id !== w.id && !x.ended_at && x.project === w.project && x.task_ref === w.task_ref));
// A design run (a workflow's run that is not a child's) is not a row of its own once its design has left designing and revising: the design is what
// waits for the owner (workflowRow), or the owner has decided (approved, stopped). While the design is still designing or revising, as when its end
// was not recorded, the run stays a row, so that no review is lost.
const ownedByDesign = r => !!r.workflow_id && !r.plan_id && !["designing", "revising", null, undefined].includes(r.workflow_state);
// A run whose task has a merged pull request (the observer saw it) was read by the owner, who merged it: it does not wait for Reviewed.
const taskMerged = r => !!(last && last.merged && last.merged[`${r.project}/${r.task_ref}`]);
// A later run of a task (or of the same piece of a design) supersedes the earlier ones: Needs you shows the newest, and its row says how many earlier
// runs it stands for. The earlier runs stay in the run history.
const taskKey = r => `${r.project}/${r.task_ref}/${r.plan_id || ""}`;
// A run the owner stopped does not supersede an earlier one that still waits to be read, and a run without a task is never folded.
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
function needsRuns(st) {
  const newest = newestRuns(st.runs);
  return {newest, runs: (st.runs || []).filter(r => show(r.project) && !ownedByDesign(r) && !newest.superseded(r) && (r.status === "waiting" || (r.status === "ended" && BAD_OUTCOME.has(r.outcome)))),
          finished: (st.runs || []).filter(r => isFinished(r) && show(r.project) && !newest.superseded(r))};
}
const earlierText = (newest, r) => { const n = newest.earlier(r); return n ? `${n} earlier run${n > 1 ? "s" : ""} of it` : null; };
const isFinished = r => r.status === "ended" && r.outcome === "review_ready" && !r.reviewed && !ownedByDesign(r) && !(r.pr_url && taskMerged(r));
function workflowRow(w) {
  const bad = w.state !== "awaiting_owner";
  const name = [w.key, w.title].filter(Boolean).join(" ") || w.task_ref;
  return row(lamp(bad ? "red" : "green", bad ? w.state : "waits for your review"), [w.project + " ", el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openWorkflow(w.id); }}, name)],
             [{awaiting_owner: "design: review", failed: "design failed", rework: "design: rework"}[w.state] || w.state, w.revisions ? `rev ${w.revisions}` : null, w.design_pr ? `PR #${w.design_pr}` : null,
              el("button", {type: "button", title: "Open the design: its runs, reviews and the buttons to approve or ask for changes", onclick: () => openWorkflow(w.id)}, "Open")]);
}

function finishedRow(r, earlier) {
  return row(lamp("green", "finished"), [r.project + " ", runLabel(r)],
             ["finished, ready for your review", earlier ? el("span", {class: "muted"}, earlier) : null, r.pr_url ? link(r.pr_url, "pull request") : null,
              el("button", {type: "button", title: "Open the run's report", onclick: () => openRun(r.id)}, "Open"),
              el("button", {type: "button", title: "Done reading it: take this off the list",
                            onclick: () => act(`/api/runs/${encodeURIComponent(r.id)}/reviewed`, {}, "Marked as reviewed.")}, "Reviewed")]);
}

function runRow(r, earlier) {
  const lampKind = r.status === "running" ? (stalled(r) ? "amber" : "green") : r.status === "waiting" || BAD_OUTCOME.has(r.outcome) ? "red" : r.status === "lost" ? "stale" : "";
  const side = [r.status === "ended" ? [OUTCOME_LABEL[r.outcome] || r.outcome, r.turns ? ` · ${r.turns} turns, ${mmss(r.seconds)}` : ""].join("") : r.status === "waiting" ? "waiting for your answer" :
                el("span", {"data-run-id": r.id}, capsText(r)),
                earlier ? el("span", {class: "muted"}, earlier) : null, r.pr_url ? link(r.pr_url, "pull request") : null];
  if (r.status === "running" || r.status === "waiting")
    side.push(el("button", {type: "button", onclick: () => act(`/api/runs/${encodeURIComponent(r.id)}/stop`, undefined, "Stopping.")}, "Stop"));
  return row(lamp(lampKind, r.status), [r.project + " ", runLabel(r)], side);
}

// The history is one row per task (the newest run), with its earlier runs folded under it; a task with one run is one row.
function historyRows(runs) {
  const groups = new Map();
  for (const r of [...runs].sort((a, b) => b.started_at - a.started_at)) {
    const k = r.task_ref ? taskKey(r) : r.id;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(r);
  }
  return [...groups].map(([k, list]) => list.length === 1 ? runRow(list[0]) :
    el("div", null, runRow(list[0], `${list.length} runs`), fold("runs-" + k, `${list.length - 1} earlier`, list.slice(1).map(r => runRow(r)))));
}

function renderRuns(st) {
  const runs = (st.runs || []).filter(r => show(r.project));
  const active = runs.filter(r => r.status === "running" || r.status === "lost");
  const needs = needsRuns(st);
  const listed = new Set([...needs.runs, ...needs.finished].map(r => r.id));       // those are in Needs you; the rest of the ended runs are the history
  const rest = runs.filter(r => r.status === "ended" && !listed.has(r.id));
  document.getElementById("n-runs").textContent = active.length;
  const total = st.pilot;           // the pilot total line (workflow.md 5D.5): crossings in the failure colour when not 0
  document.getElementById("pilot").replaceChildren(...(total && total.runs ? [`${total.runs} runs in all, ${total.review_ready} ended ready for review, gate crossings: `,
    el("span", {class: total.crossings ? "bad" : "", title: "Runs whose audit found a pull request merged, the task closed, or the branch on the default branch before the owner acted. Switchyard never does these; 0 is what it should be."}, total.crossings)] : []));
  const sig = JSON.stringify(runs.map(r => [r.id, r.status, r.outcome, r.stage && [r.stage.name, r.stage.status, r.stage.turns], r.pr_url, r.reviewed, stalled(r)]));
  if (document.getElementById("runs").dataset.sig === sig) return;
  document.getElementById("runs").dataset.sig = sig;
  document.getElementById("runs").replaceChildren(
    ...(active.length ? active.map(r => runRow(r)) : [empty("No run in progress.")]),
    ...(rest.length ? [fold("recent-runs", rest.length + " recent runs", historyRows(rest))] : []));
}

const expiry = p => { const left = Math.max(0, Math.round(p.expires_at - now())); return `expires in ${Math.floor(left / 60)}m${String(left % 60).padStart(2, "0")}s; nothing happens until you confirm`; };

function pendingCard(p) {
  const once = how => async e => {                      // one press: the action is spent whatever comes of it
    for (const b of e.target.parentNode.querySelectorAll("button")) b.disabled = true;
    await act(`/api/pending/${encodeURIComponent(p.id)}/${how}`, undefined, how === "confirm" ? "Confirmed." : "Cancelled.");
  };
  return el("div", {class: "pending"},
            el("div", null, el("b", null, "A model proposed:")),
            el("div", {class: "pending-text"}, p.summary),
            el("div", {class: "pending-act"},
               el("button", {type: "button", onclick: once("confirm")}, "Confirm"),
               el("button", {type: "button", onclick: once("cancel")}, "Cancel"),
               el("span", {class: "muted", "data-pending-id": p.id}, expiry(p))));
}

// Once a second only the clocks change: elapsed time and expiry are rewritten in place, nothing is rebuilt.
function tick() {
  if (!last) return;
  for (const n of document.querySelectorAll("[data-run-id]")) {
    const r = (last.runs || []).find(x => x.id === n.dataset.runId);
    if (r && r.status === "running") n.textContent = capsText(r);
  }
  for (const n of document.querySelectorAll("[data-pending-id]")) {
    const p = (last.pending || []).find(x => x.id === n.dataset.pendingId);
    if (p) n.textContent = expiry(p);
  }
  if ((last.pending || []).some(p => p.expires_at <= now())) renderNeeds(last);
}

function answerForm(run) {
  const text = el("textarea", {rows: "3", maxlength: "4000", "aria-label": "Your answer", placeholder: "Your answer", "data-run": run.id});
  return el("div", {class: "answer"},
            el("div", {class: "muted"}, "The agent asked:"),
            run.questions ? el("div", {class: "md"}, ...markdown(run.questions)) : el("pre", {class: "log"}, "(no questions found in its output)"),
            text, el("button", {type: "button", onclick: async () => {
              const v = text.value.trim();
              if (!v) return;
              if (await act(`/api/runs/${encodeURIComponent(run.id)}/answer`, {text: v}, "Answer sent.")) text.value = "";
            }}, "Send answer"));
}

// What a stage ran on (workflow.md 5E.1): what Switchyard passed, what the CLI says it used, and why `auto` chose.
function stageModelNote(s) {
  let plugins = [];
  try { plugins = s.plugins ? Object.entries(JSON.parse(s.plugins)).map(([id, on]) => `${id} ${on ? "on" : "off"}`) : []; } catch { /* a value that is not JSON shows nothing */ }
  const passed = [s.model ? `model ${s.model}` : null, s.effort ? `effort ${s.effort}` : null].filter(Boolean).join(", ");
  const parts = [passed ? `passed: ${passed}` : "passed: nothing (the CLI's own default)", s.model_seen ? `ran on: ${s.model_seen}` : null,
                 s.model_reason ? `choice: ${s.model_reason}` : null, plugins.length ? `plugins set: ${plugins.join(", ")}` : null].filter(Boolean);
  return el("div", {class: "muted"}, parts.join(" · "));
}

function runDetailNodes(d) {
  const meta = [d.project, d.key, d.branch, d.status === "ended" ? (OUTCOME_LABEL[d.outcome] || d.outcome) : d.status];
  const caps = d.run_caps ? `${d.turns}/${d.run_caps.turns} turns, ${mmss(d.seconds)}/${mmss(d.run_caps.seconds)} in all` : `${d.turns} turns`;
  const stage = s => fold("stage:" + d.id + ":" + s.seq,
    [`${s.seq}. ${s.name}: ${s.status}`, el("span", {class: "muted"}, ` ${s.turns ?? 0} turns` + (s.started_at && s.ended_at ? `, ${mmss(s.ended_at - s.started_at)}` : "") +
       (s.exit_code != null && s.exit_code !== 0 ? `, exit ${s.exit_code}` : ""))],
    el("div", null, stageModelNote(s), s.output ? el("div", {class: "md"}, ...markdown(s.output)) : empty("(no output)")));
  const nodes = [el("div", {class: "meta"}, ...meta.filter(Boolean).map(m => el("span", null, m))),
                 el("p", null, caps, d.pr_url ? [" · ", link(d.pr_url, "pull request")] : null, " ",
                    d.status === "running" || d.status === "waiting"
                      ? el("button", {type: "button", onclick: () => act(`/api/runs/${encodeURIComponent(d.id)}/stop`, undefined, "Stopping.")}, "Stop") : null)];
  if (d.status === "waiting") nodes.push(answerForm(d));
  if (d.pilot) {
    const pilot = d.pilot;
    nodes.push(el("h3", null, "Pilot"), el("div", {class: "meta"}, ...[`started by ${pilot.trigger === "auto" ? "the scheduler" : "you"}`,
      `${pilot.interventions} intervention${pilot.interventions === 1 ? "" : "s"}`,
      pilot.review_seconds != null ? `review ${mmss(pilot.review_seconds)} after the run ended (pull request ${String(pilot.pr).toLowerCase()})` : "no review time seen yet",
      pilot.crossing ? "GATE CROSSING" : null].filter(Boolean).map(m => el("span", {class: m === "GATE CROSSING" ? "bad" : ""}, m))));
  }
  nodes.push(el("h3", null, "Stages", el("span", null, d.stages.length)),
             ...(d.stages.length ? d.stages.map(stage) : [empty("No stage has started.")]));
  nodes.push(el("h3", null, "Summary"), d.summary ? el("div", {class: "md"}, ...markdown(d.summary)) : empty(d.status === "ended" ? "No summary was written." : "Written when the run ends."));
  nodes.push(fold("events:" + d.id, d.events.length + " events", d.events.map(e =>
    el("div", {class: "event"}, el("span", {class: "muted"}, new Date(e.at * 1000).toLocaleTimeString() + " "), e.kind + " ", el("span", {class: "muted"}, JSON.stringify(e.data).slice(0, 300))))));
  return nodes;
}

function openRun(id) {
  openDrawer("Run " + id.slice(0, 8), async () => runDetailNodes(await api("/api/runs/" + encodeURIComponent(id))));
  runDetail = {id};
}

// While a run is open in the drawer the page keeps it current: it is fetched again after every change of the state.
async function refreshRunDetail() {
  const open = runDetail;
  if (!open) return;
  const seq = drawerSeq;
  try {
    const nodes = runDetailNodes(await api("/api/runs/" + encodeURIComponent(open.id)));
    if (runDetail === open && seq === drawerSeq) {
      const body = document.getElementById("drawer-body");
      const typed = body.querySelector(".answer textarea") ? body.querySelector(".answer textarea").value : "";
      body.replaceChildren(...nodes.filter(n => n != null && n !== false));
      const box = body.querySelector(".answer textarea");
      if (box && typed) box.value = typed;                  // a half-written answer survives the refresh
    }
  } catch (err) { /* the next change tries again */ }
}

function renderSessions(st) {
  const sessions = sessionsShown(st);
  const active = sessions.filter(s => live(s) && !needsYou(s));
  active.sort((a, b) => b.started_at - a.started_at);
  const endedByProject = [...st.projects.map(p => p.id), OTHER].map(id => [id, sessions.filter(s => ended(s) && (s.project || OTHER) === id)])
    .filter(([, list]) => list.length)
    .map(([id, list]) => fold("ended:" + id, `${list.length} ended in ${id}`, list.map(sessionRow)));
  document.getElementById("n-sessions").textContent = active.length;
  document.getElementById("sessions").replaceChildren(
    ...(active.length ? active.map(sessionRow) : [empty("No running sessions.")]), ...endedByProject);
}

const CHECK_LAMP = {passing: ["green", "checks passing"], failing: ["red", "checks failing"],
                    pending: ["amber", "checks running"], none: ["", "no checks"]};
const REVIEW = {APPROVED: "approved", CHANGES_REQUESTED: "changes", REVIEW_REQUIRED: "review"};

function renderPrs(st) {
  const out = [];
  let total = 0;
  for (const p of st.projects.filter(p => show(p.id))) {
    const prs = st.prs[p.id];
    if (prs === undefined) { out.push(el("h3", null, p.id, el("span", {class: "err"}, "loading"))); continue; }
    if (prs.error) { out.push(el("h3", null, p.id, el("span", {class: "err"}, prs.error))); continue; }
    total += prs.length;
    out.push(el("h3", null, p.id, el("span", null, prs.length)));
    for (const pr of prs) {
      const [kind, title] = CHECK_LAMP[pr.checks];
      out.push(row(lamp(kind, title), [link(pr.url, "#" + pr.number, "key"), pr.title],
                   [REVIEW[pr.review] || "", ago(now() - Date.parse(pr.updated_at) / 1000)], pr.draft ? "draft" : null));
    }
  }
  document.getElementById("n-prs").textContent = total;
  document.getElementById("prs").replaceChildren(...(out.length ? out : [empty("No projects.")]));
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
  render();
}

// Children under their parent (SWYD-50). A design's children are the pieces of its plan: each says which pieces it comes after.
const expanded = new Set();                  // "project/ref" of the parents whose children are shown
const planChild = (projectId, t) => { for (const w of (last && last.workflows) || []) { const c = w.project === projectId ? (w.children || []).find(c => c.task_ref === t.ref) : null; if (c) return {w, c}; } return null; };
function afterText(projectId, t) {
  const hit = planChild(projectId, t);
  if (!hit) return null;
  const live = id => hit.w.children.find(x => x.plan_id === id && !x.dropped);           // a dropped piece never runs: nothing waits for it
  const deps = hit.c.depends_on.map(live).filter(Boolean);
  const merged = c => !!(last && last.merged && last.merged[`${projectId}/${c.task_ref}`]);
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
                               onclick: () => { if (expanded.has(key)) expanded.delete(key); else expanded.add(key); render(); }},
                    `${open ? "▾" : "▸"} ${mine.length} under it: ${summary}`);
  return el("div", null, head, el("div", {class: "branch-line"}, toggle),
            ...(open ? [el("div", {class: "nested"}, ...mine.map(c => taskBranch(projectId, c, kids, [el("span", {class: "tag"}, c.state), afterText(projectId, c) ? el("span", {class: "muted"}, afterText(projectId, c)) : null], seen)))] : []));
}

const taskRow = (projectId, t, extra) => row(null, [link(t.url, t.key, "key"),
  el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openTask(projectId, t); }}, t.title)],
  [...(extra || []), t.kind ? el("span", {class: "tag"}, t.kind) : null,
   waitingReason(projectId, t) ? el("span", {class: "muted", title: waitingReason(projectId, t)}, "waits: " + waitingReason(projectId, t).slice(0, 60)) : null,
   t.ready && last && last.runner && !hasWorkflow(projectId, t) ? el("button", {type: "button", title: "Start an agent run", onclick: () => startRun(projectId, t)}, "Run") : null,
   approvable(projectId, t) && last && last.runner ? el("button", {type: "button", title: "Approve this task: it can then run", onclick: () => approveTask(projectId, t, false)}, "Approve") : null,
   designable(projectId, t) ? el("button", {type: "button", title: "Start a design: a design document and a plan, reviewed before any code", onclick: () => startDesign(projectId, t)}, "Start design") : null,
   markable(projectId, t) ? el("button", {type: "button", title: "The pull request is merged: move the task to " + doneState(projectId), onclick: () => markDone(projectId, t)}, "Mark done") : null]);

// Start design (workflow.md 6.3): for a task whose kind has a workflow with a design phase and no workflow that has not ended.
// A task whose kind has a workflow does not run as one pipeline (the runner refuses it): the page offers Start design and no Run.
const hasWorkflow = (projectId, t) => (last.workflow_kinds || []).includes(t.kind || ((last.projects.find(p => p.id === projectId) || {}).default_kind));
const designable = (projectId, t) => last && last.runner && t.ready && hasWorkflow(projectId, t)
  && !(last.workflows || []).some(w => w.project === projectId && w.task_ref === t.ref && !w.ended_at);
function startDesign(projectId, t) {
  if (!confirm(`Start a design for ${t.key} (${t.title})?\nIt uses your Claude plan and ends in a draft pull request for you to review.\nA design agent with write access to a draft branch runs first, then a read-only reviewer, then the same writer once more to fix what the review found, then the reviewer again; the guard blocks a push to the default branch, a merge and any config change. What each stage may do is under [pipelines.design] in Settings.`)) return;
  act("/api/workflows", {project: projectId, task_ref: t.ref}, `Design started for ${t.key}.`);
}

// Why the scheduler is not starting a ready task (workflow.md 5D.3).
const waitingReason = (projectId, t) => {
  const w = last && last.scheduler && last.scheduler.waiting && last.scheduler.waiting[`${projectId}/${t.ref}`];
  return w && t.ready ? w.message : null;
};

// Mark done (workflow.md 5D.7): the owner's click, shown when the observer saw a merge and the project names its done state.
const doneState = projectId => ((last && last.projects.find(p => p.id === projectId)) || {}).state_done;
const markable = (projectId, t) => last && last.merged && last.merged[`${projectId}/${t.ref}`] && doneState(projectId) && !["completed", "cancelled"].includes(t.category);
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
function renderTasks(st) {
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
  document.getElementById("n-tasks").textContent = total;
  document.getElementById("tasks").replaceChildren(...out);
}

// --- header: filter, usage, track, signals ----------------------------------------------------------------

function renderFilter(st) {
  const ids = st.projects.map(p => p.id);
  if (st.hand_sessions.some(s => !s.project)) ids.push(OTHER);
  if (filter && !ids.includes(filter)) filter = "";
  const chip = (id, text) => el("button", {type: "button", "aria-pressed": String(filter === id),
    onclick: () => { filter = id; sessionStorage.setItem(FILTER_KEY, id); render(); }}, text);
  document.getElementById("filter").replaceChildren(chip("", "All"), ...ids.map(id => chip(id, id)));
}

function renderUsage(st) {
  const lim = st.usage_limits;
  document.getElementById("usage").replaceChildren(...st.usage.map(u => {
    const ceiling = lim.ceiling_pct[u.window];
    const stale = now() - u.observed_at > lim.max_age_s;
    const fill = el("span", {class: "fill"});
    const tick = el("span", {class: "tick"});
    fill.style.width = Math.min(100, u.used_pct) + "%";
    tick.style.left = ceiling + "%";
    const title = `${u.agent} ${WINDOW_LABEL[u.window]}: ${u.used_pct}% used, ceiling ${ceiling}%, resets in ` +
                  `${ago(u.resets_at - now())}, ${u.source} ${ago(now() - u.observed_at)} ago` + (stale ? " (stale)" : "");
    return el("div", {class: "meter" + (u.used_pct >= ceiling ? " over" : "") + (stale ? " stale" : ""), title},
              el("span", null, u.agent + " " + WINDOW_LABEL[u.window]), el("span", {class: "gauge"}, fill, tick),
              el("span", {class: "val"}, Math.round(u.used_pct) + "%"), el("span", {class: "sub"}, ago(u.resets_at - now())));
  }));
}

function renderTrack(st) {
  const count = {ready: 0, in_progress: 0, in_review: 0};
  let prs = 0, failing = 0, reviewSet = false;
  for (const p of st.projects.filter(p => show(p.id))) {
    const tasks = st.tasks[p.id];
    if (Array.isArray(tasks)) {
      for (const t of tasks) {
        if (t.ready) count.ready++;
        if (t.state === p.state_in_review) count.in_review++;
        else if (p.state_in_progress ? t.state === p.state_in_progress : t.category === "started") count.in_progress++;
      }
    }
    if (p.state_in_review) reviewSet = true;
    const list = st.prs[p.id];
    if (Array.isArray(list)) { prs += list.length; failing += list.filter(pr => pr.checks === "failing").length; }
  }
  const station = (n, label, extra) => el("li", null, el("span", {class: "count"}, n), el("span", {class: "label"}, label), extra);
  document.getElementById("track").replaceChildren(
    station(count.ready, "Ready"), station(count.in_progress, "In progress"),
    reviewSet ? station(count.in_review, "In review") : station("–", "In review", el("span", {class: "sub"}, "not set")),
    station(prs, "Open PRs", failing ? el("span", {class: "bad"}, failing + " failing") : null));
  const sessions = sessionsShown(st);
  const signal = (kind, n, label) => el("span", null, lamp(kind, label), el("b", null, n), label);
  document.getElementById("signals").replaceChildren(
    signal(sessions.some(needsYou) ? "red" : "", sessions.filter(needsYou).length, "needs you"),
    signal("green", sessions.filter(s => s.status === "busy").length, "busy"),
    signal("stale", sessions.filter(notRunning).length, "not running"));
}

function renderAuto(st) {
  // The Auto lamp (workflow.md 5D.3): shown only when a project has auto_dispatch; the button pauses or resumes, and says why it is paused.
  const button = document.getElementById("auto"), auto = st.scheduler;
  button.hidden = !auto || !auto.enabled.length;
  if (button.hidden) return;
  button.textContent = auto.paused ? "Auto: paused" : "Auto: on";
  button.className = "gear " + (auto.paused ? "bad" : "ok");
  const waiting = Object.entries(auto.waiting || {}).map(([k, w]) => `${k || "all"}: ${w.message}`);
  button.title = [auto.paused ? "Unattended runs are paused" + (auto.reason ? ": " + auto.reason : "") + ". Click to resume." : "Unattended runs are on. Click to pause.",
                  auto.last_error ? "scheduler error: " + auto.last_error : "", auto.observer_error ? "PR check: " + auto.observer_error : "", ...waiting]
    .filter(Boolean).join("\n");
  button.onclick = async () => {
    try { await api("/api/scheduler", "POST", {paused: !auto.paused}); }
    catch (err) { notice(err.message, true); }
  };
}

// --- designs (workflow.md 6.7): the list, and the review drawer with the owner's actions --------------------------------

const FLOW_STATE = {designing: "designing", awaiting_owner: "waits for your review", revising: "revising", approved: "approved",
                    implementing: "implementing", rework: "needs rework", ready: "ready", stopped: "stopped", failed: "failed"};
let flowOpen = null;               // {id, sig} while the drawer shows a design

function renderFlows(st) {
  const flows = (st.workflows || []).filter(w => show(w.project));
  const sig = JSON.stringify(flows.map(w => [w.id, w.state, w.revisions, w.key, w.title, w.design_pr, (w.children || []).filter(c => !c.dropped).length]));
  const box = document.getElementById("flows");
  document.getElementById("n-flows").textContent = flows.filter(w => !w.ended_at).length;
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.replaceChildren(...(flows.length ? flows.map(w => row(null,
    el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openWorkflow(w.id); }}, [w.project, w.key ? ` ${w.key} ${w.title || ""}`.trimEnd() : ` ${w.task_ref} (${w.kind})`].join("")),
    [el("span", {class: w.state === "failed" ? "bad" : ""}, FLOW_STATE[w.state] || w.state), w.revisions ? `${w.revisions} revisions` : null,
     (w.children || []).filter(c => !c.dropped).length ? `${w.children.filter(c => !c.dropped).length} pieces` : null, w.design_pr ? `PR #${w.design_pr}` : null])) : [empty("No design started.")]));
}

function openWorkflow(id) {
  openDrawer("Design", async () => workflowNodes(await api("/api/workflows/" + encodeURIComponent(id))));
  flowOpen = {id};
}

// While a design is open in the drawer it is fetched again when its state or revision count changes (a revision finishing shows its buttons).
async function refreshWorkflow() {
  const open = flowOpen;
  if (!open) return;
  const seq = drawerSeq;
  try {
    const nodes = workflowNodes(await api("/api/workflows/" + encodeURIComponent(open.id)));
    if (flowOpen === open && seq === drawerSeq) {
      const body = document.getElementById("drawer-body");
      const typed = body.querySelector(".answer textarea") ? body.querySelector(".answer textarea").value : "";
      body.replaceChildren(...nodes.filter(n => n != null && n !== false));
      const box = body.querySelector(".answer textarea");
      if (box && typed) box.value = typed;
    }
  } catch (err) { /* the next change tries again */ }
}

// The flow view (workflow.md 6.7): the server sends the nodes and edges (`d.graph`), this draws them left to right in SVG. A node with a run opens that run.
const SVG = "http://www.w3.org/2000/svg";
function svg(tag, attrs, ...children) {
  const e = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null) e.setAttribute(k, v);
  for (const c of children) if (c != null) e.append(c);
  return e;
}
function flowGraph(g) {
  const W = 128, H = 30, GX = 36, GY = 14, pad = 8;
  const x = n => pad + n.col * (W + GX), y = n => pad + n.row * (H + GY);
  const byId = Object.fromEntries(g.nodes.map(n => [n.id, n]));
  const cols = Math.max(...g.nodes.map(n => n.col)) + 1, rows = Math.max(...g.nodes.map(n => n.row)) + 1;
  const width = pad * 2 + cols * W + (cols - 1) * GX, height = pad * 2 + rows * H + (rows - 1) * GY;
  const edges = g.edges.filter(([a, b]) => byId[a] && byId[b]).map(([a, b]) => {
    const from = byId[a], to = byId[b], x1 = x(from) + W, y1 = y(from) + H / 2, x2 = x(to), y2 = y(to) + H / 2, mid = (x1 + x2) / 2;
    return svg("path", {d: `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`, class: "fg-edge"});
  });
  const boxes = g.nodes.map(n => svg("g", {class: "fg-node fg-" + n.state + (n.run_id ? " fg-click" : ""), transform: `translate(${x(n)},${y(n)})`,
      tabindex: n.run_id ? "0" : null, role: n.run_id ? "button" : null}, svg("rect", {width: W, height: H, rx: 4}),
    svg("title", null, `${n.label}: ${String(n.state).replace(/_/g, " ")}`), svg("text", {x: 8, y: 13, class: "fg-label"}, n.label.slice(0, 20)), svg("text", {x: 8, y: 25, class: "fg-state"}, String(n.state).replace(/_/g, " "))));
  g.nodes.forEach((n, i) => {
    if (!n.run_id) return;
    boxes[i].addEventListener("click", () => openRun(n.run_id));
    boxes[i].addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openRun(n.run_id); } });
  });
  return svg("svg", {viewBox: `0 0 ${width} ${height}`, width, height, class: "flowgraph", role: "group", "aria-label": "Workflow graph"}, ...edges, ...boxes);
}

function workflowNodes(d) {
  const doc = d.document || {};
  const act2 = (what, body, done) => async () => {
    const out = await act(`/api/workflows/${encodeURIComponent(d.id)}/${what}`, body, done);
    if (out) { openWorkflow(d.id); if (out.children_error) notice(out.children_error, true); }     // approved, but some children are missing: say why
  };
  const nodes = [el("div", {class: "meta"}, ...[d.project, d.task_ref, d.kind, FLOW_STATE[d.state] || d.state, `${d.revisions}/${d.max_revisions} revisions`,
    d.design_pr ? `PR #${d.design_pr}` : null].filter(Boolean).map(m => el("span", null, m)))];
  for (const problem of doc.problems || []) nodes.push(el("div", {class: "err"}, problem));
  if (d.graph && d.graph.nodes.length) nodes.push(el("div", {class: "flowwrap"}, flowGraph(d.graph)));
  const buttons = [];
  if (d.state === "awaiting_owner") {
    const text = el("textarea", {rows: 4, placeholder: "What should change (also add comments on the pull request)", maxlength: 20000});
    buttons.push(text,
      el("button", {type: "button", title: "Start a revision on the same branch", disabled: d.revisions >= d.max_revisions, onclick: async e => {
        e.target.disabled = true;
        if (await act(`/api/workflows/${encodeURIComponent(d.id)}/request_changes`, {text: text.value}, "A revision started.")) openWorkflow(d.id);
        else e.target.disabled = false;
      }}, "Request changes"),
      el("button", {type: "button", title: "Approve the design as shown at this head", disabled: !doc.head_sha || !doc.plan,
        onclick: e => {
          if (!confirm(`Approve the design at ${doc.head_sha.slice(0, 8)}?\nThe plan has ${doc.plan.length} entries: ${doc.plan.map(e => e.id).join(", ")}.`)) return;
          e.target.disabled = true;         // a second click would be a 409 that hides "Approved."
          act2("approve", {head_sha: doc.head_sha}, "Approved.")().then(() => { e.target.disabled = false; });
        }}, "Approve"));
  }
  if (d.state === "rework") {
    const why = el("textarea", {rows: 3, placeholder: "Why the design stands (needed to dismiss)", maxlength: 20000});
    buttons.push(why,
      el("button", {type: "button", title: "Run a revision with these design changes as its comments, on a new branch and pull request", disabled: d.revisions >= d.max_revisions,
        onclick: act2("send_back", {}, "Sent back to design.")}, "Send back to design"),
      el("button", {type: "button", title: "Keep the design as it is and go on", onclick: () => act2("dismiss", {reason: why.value}, "Dismissed.")()}, "Dismiss"));
  }
  if (d.state === "failed") buttons.push(el("button", {type: "button", onclick: act2("retry", {}, "Retrying.")}, "Retry"));
  if (d.state === "approved") buttons.push(el("button", {type: "button", title: "Some child tasks could not be created: make the missing ones", onclick: act2("retry", {}, "Children created.")}, "Create missing children"));
  if (!d.ended_at) buttons.push(el("button", {type: "button", onclick: () => { if (confirm("Stop this design? Children already created stay in the tracker.")) act2("stop", {}, "Stopped.")(); }}, "Stop"));
  nodes.push(el("div", {class: "answer"}, ...buttons));
  if (d.state === "rework") {
    const changes = d.design_changes || [];
    nodes.push(el("h3", null, "Design changes needed", el("span", null, changes.length)), ...changes.map(c => el("div", {class: "event"}, c.slice(0, 2000))));
  }
  if (d.children.length) {
    const byId = Object.fromEntries(d.children.map(c => [c.plan_id, c]));
    const latest = id => (d.runs || []).filter(r => r.plan_id === id).sort((a, b) => b.started_at - a.started_at)[0];
    nodes.push(el("h3", null, "Children", el("span", null, d.children.length)), ...d.children.map(c => {
      const run = latest(c.plan_id);
      const after = c.depends_on.map(id => (byId[id] || {}).task_key || id);
      return el("div", {class: "event"}, el("b", null, `${c.plan_id} ${c.task_key || "(not created)"}`), after.length ? ` after ${after.join(", ")}` : "", " ",
        el("span", {class: "muted"}, c.dropped_at ? "dropped" : run ? (run.ended_at ? run.outcome : "running") : "not run"), " ",
        d.state === "implementing" && !c.dropped_at && c.task_ref && !(run && !run.ended_at) ? el("button", {type: "button",
          title: "Run this child with the implement pipeline; refused until the design and its dependencies are merged",
          onclick: act2("run_child", {plan_id: c.plan_id}, `Run started for ${c.task_key}.`)}, run ? "Run again" : "Run") : null);
    }));
  }
  if (d.state === "awaiting_owner" && !doc.plan) nodes.push(el("div", {class: "err"}, "The plan cannot be approved yet: " + (doc.plan_error || "the design could not be read")));
  if (doc.plan) nodes.push(el("h3", null, "Plan", el("span", null, doc.plan.length)), ...doc.plan.map(e => el("div", {class: "event"},
    el("b", null, `${e.id} ${e.title}`), e.depends_on.length ? ` (after ${e.depends_on.join(", ")})` : "", el("div", {class: "muted"}, e.criteria.join("; ")))));
  nodes.push(el("h3", null, "Reviews", el("span", null, d.reviews.length)));
  for (const review of d.reviews) {
    const mine = (d.scores[review.run_id] || []).filter(s => s.seq === review.seq);
    nodes.push(fold(`review:${review.run_id}:${review.seq}`, `${review.stage} (run ${review.run_id.slice(0, 8)})`,
      el("div", null, ...mine.map(s => el("div", {class: "event"}, `${s.dimension}: `, el("b", null, `${s.value}/10`), el("span", {class: "muted"}, " " + s.reason))),
        el("div", {class: "md"}, ...markdown(review.output || "")))));
  }
  if (!d.reviews.length) nodes.push(empty("No scored review yet."));
  if ((doc.comments || []).length) nodes.push(el("h3", null, "Your comments on the pull request since the last revision", el("span", null, doc.comments.length)),
    ...doc.comments.map(c => el("div", {class: "event"}, c.body.slice(0, 400))));
  nodes.push(el("h3", null, "Document"), doc.text ? fold("doc:" + d.id, "Source", el("pre", null, doc.text)) : empty("Not available."));
  nodes.push(fold("transitions:" + d.id, d.transitions.length + " transitions", d.transitions.map(t =>
    el("div", {class: "event"}, el("span", {class: "muted"}, new Date(t.at * 1000).toLocaleTimeString() + " "), `${t.from_state || "-"} to ${t.to_state} by ${t.actor}: `, el("span", {class: "muted"}, (t.reason || "").slice(0, 200))))));
  return nodes;
}

function render() {
  if (!last) return;
  const st = last;
  document.getElementById("errors").replaceChildren(
    ...Object.entries(st.errors).map(([source, msg]) => el("div", null, source + ": " + msg)));
  renderFilter(st); renderUsage(st); renderTrack(st);
  renderAuto(st); renderNeeds(st); renderRuns(st); renderFlows(st); renderSessions(st); renderPrs(st); renderTasks(st);
  document.getElementById("setup-open").textContent = st.setup ? "Set up" : "Checks";   // the way back into the setup, and later the checks
  if (st.setup && !setupShown) { setupShown = true; openSetup(); }          // a server with no complete config opens the setup once
  if (flowOpen && !document.getElementById("drawer").hidden) {
    const sig = JSON.stringify((st.workflows || []).find(w => w.id === flowOpen.id) || null);
    if (sig !== flowOpen.sig) { flowOpen.sig = sig; refreshWorkflow(); }
  }
  if (runDetail && !document.getElementById("drawer").hidden) {
    const sig = JSON.stringify((st.runs || []).find(r => r.id === runDetail.id) || null);
    if (sig !== runDetail.sig) { runDetail.sig = sig; refreshRunDetail(); }       // only when this run changed, not on every tick of the state
  }
}

// --- drawer ----------------------------------------------------------------------------------------------

// Shows the drawer with a title and stops whatever filled it before.
function showDrawer(title, reloadable) {
  runDetail = null;
  flowOpen = null;
  stopAsk();
  drawerSeq++;
  drawerLoad = null;
  document.getElementById("drawer-title").replaceChildren(title);
  document.getElementById("drawer-reload").hidden = !reloadable;
  document.getElementById("drawer").style.zIndex = String(++topZ);   // in front of every session window
  document.getElementById("drawer").hidden = false;
}

function openDrawer(title, load) {
  showDrawer(title, true);
  drawerLoad = load;
  document.getElementById("drawer-close").focus();
  reloadDrawer();
}

async function reloadDrawer(fresh) {
  const seq = ++drawerSeq;
  const body = document.getElementById("drawer-body");
  body.replaceChildren(empty("Loading."));
  let nodes;
  try {
    nodes = [await drawerLoad(fresh === true)].flat();
  } catch (err) {
    nodes = [el("div", {class: "bad"}, err.message)];
  }
  if (seq === drawerSeq) body.replaceChildren(...nodes.filter(n => n != null && n !== false));   // a null in the list would be shown as the text "null"   // a newer load or a close makes this one stale
}

function closeDrawer() {
  runDetail = null;
  flowOpen = null;
  document.getElementById("drawer").hidden = true;
  document.getElementById("drawer-body").replaceChildren();        // nothing typed into a field stays in a hidden page
  drawerLoad = null;
  drawerSeq++;
  stopAsk();
}

// --- Ask: a claude -p session that reads Switchyard through its MCP tools (design section 9.5) ------------

function stopAsk() {
  if (askAbort) askAbort.abort();      // the server kills claude when the response is closed
  askAbort = null;
}

function askForm(onAsk) {
  const input = el("input", {type: "text", maxlength: "4000", autocomplete: "off", placeholder: "Follow-up question",
                             "aria-label": "Follow-up question"});
  return el("form", {class: "ask follow", onsubmit: e => {
    e.preventDefault();
    if (input.value.trim()) { onAsk(input.value.trim()); input.value = ""; }
  }}, input);
}

async function ask(text, followUp) {
  const stopped = askAbort !== null;     // this question replaces one still running
  const drawer = document.getElementById("drawer");
  const body = document.getElementById("drawer-body");
  if (!followUp || drawer.hidden || !body.querySelector(".ask-log")) {
    showDrawer("Ask", false);
    askConversation = null;
    body.replaceChildren(el("div", {class: "ask-log"}), askForm(q => ask(q, true)));
    body.querySelector(".follow input").focus();
  }
  stopAsk();
  const log = body.querySelector(".ask-log");
  const answer = el("div", {class: "a"});
  const tools = el("div", {class: "tools"});
  log.append(el("div", {class: "q"}, text), tools, answer);
  const abort = new AbortController();
  askAbort = abort;
  const used = [];
  const follow = body.querySelector(".follow input");
  follow.disabled = true;                // one question at a time; the next one needs this one's conversation id
  try {
    const request = () => fetch("/api/ask", {method: "POST", cache: "no-store", signal: abort.signal,
      headers: {[TOKEN_HEADER]: token, "Content-Type": "application/json"},
      body: JSON.stringify({text, conversation: followUp ? askConversation : null})});
    let res = await request();
    // A question this page just stopped holds the server's slot until the server sees the disconnect (< 1 s).
    for (let i = 0; res.status === 409 && stopped && i < 8; i++) {
      await new Promise(r => setTimeout(r, 250));
      res = await request();
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || "HTTP " + res.status);
    }
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buf = "";
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += value;
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const event = JSON.parse(buf.slice(0, i));
        buf = buf.slice(i + 1);
        if (event.type === "text") answer.append(event.text);
        else if (event.type === "tool") { used.push(event.name); tools.textContent = "read " + used.join(", "); }
        else if (event.type === "done") {
          if (event.conversation) askConversation = event.conversation;
          if (event.error) answer.append(el("div", {class: "bad"}, event.error));
        }
        body.scrollTop = body.scrollHeight;
      }
    }
  } catch (err) {
    if (err.name !== "AbortError") answer.append(el("div", {class: "bad"}, err.message));
  } finally {
    if (askAbort === abort) askAbort = null;
    follow.disabled = false;
    if (!document.getElementById("drawer").hidden) follow.focus();
  }
}

function openTask(projectId, t) {
  openDrawer(t.key + " " + t.title, async fresh => {
    const task = await api(`/api/tasks/${encodeURIComponent(projectId)}/${encodeURIComponent(t.ref)}` + (fresh ? "?fresh=1" : ""));
    return [
      el("div", {class: "meta"}, link(task.url, task.key, "key"), task.state, task.kind && "kind " + task.kind,
         el("span", null, lamp(task.ready ? "green" : "", ""), " " + approvalText(task))),
      el("p", null, el("button", {type: "button", onclick: () => openTaskView(projectId, task.ref)}, "Task view"), " ",
         last && last.runner && task.ready ? el("button", {type: "button", onclick: () => startRun(projectId, task)}, "Run") : null, " ",
         last && last.runner && approvable(projectId, task) ? [el("button", {type: "button", onclick: async () => { if (await approveTask(projectId, task, false)) openTask(projectId, t); }}, "Approve"), " ",
                                                    el("button", {type: "button", onclick: async () => { if (await approveTask(projectId, task, true)) openTask(projectId, t); }}, "Approve and run")] : null,
         last && last.runner && task.ready && ["backlog", "unstarted"].includes(task.category)
           ? el("button", {type: "button", onclick: async () => { if (await withdrawTask(projectId, task)) openTask(projectId, t); }}, "Withdraw") : null),
      el("h3", null, "Brief"), el("p", {class: "brief"}, task.brief || "No brief."),
      el("h3", null, "Acceptance criteria"),
      task.criteria.length ? el("ol", null, task.criteria.map(c => el("li", null, c))) : empty("No criteria."),
    ];
  });
}

// --- task view: one task with its children, open PRs and sessions (design workflow.md section 5A) -----------
// It takes the place of the panels. Its address is ?task=<project>/<ref>, a query because the fragment carries the
// token. The tracker part is cached by the server for 30 s, so asking again on every state event is cheap.

let taskView = null;               // {project, ref} while the view is open
let taskViewSeq = 0;               // only the latest request may fill the view

function taskViewFromAddress() {
  const m = /[?&]task=([^&]*)/.exec(location.search);
  const parts = m ? m[1].split("/") : [];
  if (parts.length !== 2) return null;
  try { return {project: decodeURIComponent(parts[0]), ref: decodeURIComponent(parts[1])}; } catch { return null; }
}

function showTaskView(target) {
  const changed = !target !== !taskView || (target && taskView && (target.project !== taskView.project || target.ref !== taskView.ref));
  taskView = target;
  document.querySelector("main.board").hidden = !!target;
  document.getElementById("taskview").hidden = !target;
  if (!changed) return;
  taskViewSeq++;
  if (target) {
    document.getElementById("taskview").replaceChildren(empty("Loading."));
    refreshTaskView();
  }
}

function openTaskView(project, ref) {
  closeDrawer();
  history.pushState({tv: 1}, "", location.pathname + "?task=" + encodeURIComponent(project) + "/" + encodeURIComponent(ref));
  showTaskView({project, ref});
}

function closeTaskView() {
  if (history.state && history.state.tv) { history.back(); return; }   // opened in this page: step back (popstate follows)
  history.replaceState(null, "", location.pathname);                  // opened from an address: no entry to step back to
  showTaskView(null);
}

function syncTaskView() { showTaskView(taskViewFromAddress()); }

async function refreshTaskView() {
  if (!taskView) return;
  const seq = ++taskViewSeq, target = taskView;
  let nodes;
  try {
    nodes = renderTaskView(target.project, await api(
      `/api/tasks/${encodeURIComponent(target.project)}/${encodeURIComponent(target.ref)}/view`));
  } catch (err) {
    nodes = [taskViewBar(null), el("div", {class: "bad"}, err.message)];
  }
  if (seq !== taskViewSeq || taskView !== target) return;
  const box = document.getElementById("taskview"), top = box.scrollTop;
  box.replaceChildren(...nodes);
  box.scrollTop = top;               // a refresh on a state event must not jump the page to the top
}

function taskViewBar(task) {
  return el("div", {class: "tv-head"}, el("button", {type: "button", onclick: closeTaskView}, "Back"),
            task ? el("h2", null, link(task.url, task.key, "key"), " ", task.title) : el("h2", null, "Task view"));
}

function renderTaskView(project, v) {
  const t = v.task;
  const list = (title, rows, none) => [el("h3", null, title, el("span", null, rows.length)), ...(rows.length ? rows : [empty(none)])];
  const children = v.children === null
    ? [el("h3", null, "Children"), el("div", {class: "bad"}, v.children_error)]
    : list("Children", v.children.map(c => row(null,
        [el("a", {href: "#", class: "key", onclick: e => { e.preventDefault(); openTaskView(project, c.ref); }}, c.key), c.title],
        [c.state, link(c.url, "tracker")])), "No child tasks.");
  const prs = v.prs.map(pr => {
    const [kind, title] = CHECK_LAMP[pr.checks] || ["", "checks unknown"];
    return row(lamp(kind, title), [link(pr.url, "#" + pr.number, "key"), pr.title],
               [pr.draft ? "draft" : "open", REVIEW[pr.review] || ""], pr.draft ? "draft" : null);
  });
  return [taskViewBar(t),
          el("div", {class: "meta"}, t.state, t.kind && "kind " + t.kind),
          el("h3", null, "Brief"), el("p", {class: "brief"}, t.brief || "No brief."),
          el("h3", null, "Acceptance criteria"),
          t.criteria.length ? el("ol", null, t.criteria.map(c => el("li", null, c))) : empty("No criteria."),
          ...children,
          ...list("Runs", (v.runs || []).map(runRow), "No runs on this task."),
          ...(v.prs_error ? [el("h3", null, "Pull requests"), el("div", {class: "bad"}, v.prs_error)]
                          : list("Pull requests", prs, "No open PRs.")),
          ...list("Sessions", v.sessions.map(sessionRow), "No sessions.")];
}

function openLogs(s) {
  openDrawer("Logs: " + (s.name || s.id), async () => {
    const logs = await api(`/api/sessions/${encodeURIComponent(s.id)}/logs`);
    const pre = el("pre", {class: "log"}, logs.text || "No output.");
    requestAnimationFrame(() => { if (pre.isConnected) pre.parentNode.scrollTop = pre.parentNode.scrollHeight; });
    return pre;
  });
}

// --- settings: credentials (design workflow.md 5C.1) -----------------------------------------------------------
// A secret is typed into a password field, sent once and the field is emptied; the server never sends one back, so the
// page can only show where a value comes from (stored, environment, unset).

function credentialRow(c, refresh) {
  const input = el("input", {type: c.secret ? "password" : "text", autocomplete: c.secret ? "new-password" : "off",
                             spellcheck: "false", maxlength: "4096", "aria-label": c.name,
                             placeholder: c.secret ? (c.source === "unset" ? "not set" : "set: type to replace") : "",
                             value: !c.secret && c.value ? c.value : ""});
  const note = el("span", {class: "note"});
  const save = el("button", {type: "button", onclick: async () => {
    const value = input.value;
    if (!value) { note.textContent = "Type a value first."; return; }
    input.value = "";                                  // the secret leaves the page as soon as it is sent, saved or not
    try {
      await api("/api/credentials", "POST", {name: c.name, value});
      await refresh(c.name);
    } catch (err) { note.textContent = err.message + " (type it again)"; }
  }}, "Save");
  const clear = el("button", {type: "button", disabled: c.source !== "stored", onclick: async () => {
    try { await api(`/api/credentials/${encodeURIComponent(c.name)}/clear`, "POST"); await refresh(c.name); }
    catch (err) { note.textContent = err.message; }
  }}, "Clear");
  const source = {stored: "stored here", environment: "from the server's environment", unset: "not set"}[c.source];
  return el("div", {class: "cred"}, el("div", {class: "cred-name"}, c.name, el("span", {class: "src " + c.source}, source),
            el("span", {class: "muted"}, c.secret ? "secret" : "", " ", c.trackers.join(", "))),
            el("div", {class: "cred-edit"}, input, save, clear), note);
}

function checkButton(tracker) {
  const out = el("span", {class: "note"});
  const btn = el("button", {type: "button", onclick: async () => {
    out.textContent = "Checking.";
    try {
      const r = await api("/api/credentials/check", "POST", {tracker});
      out.textContent = r.ok ? `Connected (project ${r.project}, ${r.states} states).` : `Failed (project ${r.project}): ${r.error}`;
      out.className = "note " + (r.ok ? "good" : "bad");
    } catch (err) { out.textContent = err.message; out.className = "note bad"; }
  }}, "Check connection");
  return el("div", {class: "cred-check"}, el("span", {class: "muted"}, tracker), btn, out);
}

// --- settings: the config (design workflow.md 5C.2) ---------------------------------------------------------------
// The page edits an overlay (state_dir/settings.json) over the owner's file. A value is edited in place; a change to a
// guarded value is shown with its old and new values and saved only after Confirm. Applying it needs a restart.

const WORK_KINDS = ["design", "investigate", "implement", "fix", "review", "check"];
const FREE_TOP = ["usage", "limits", "ask", "term", "work"];
const FREE_PROJECT = ["tracker_project", "state_in_progress", "state_in_review", "default_kind"];
const keyOfList = path => path.length === 1 && path[0] === "projects" ? "id"
                        : path.length === 3 && path[0] === "pipelines" && path[2] === "stages" ? "name" : null;
const sameJson = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const isGuarded = path => (path[0] === "work" && (path[1] === "review" || path[1] === "check" || path[2] === "plugins")) || !(FREE_TOP.includes(path[0]) || (path[0] === "projects" && path.length >= 3 && FREE_PROJECT.includes(path[2])));

// Every value of the config as [path, value]: tables go down, the keyed lists go down by their key.
function leaves(value, path = [], out = []) {
  const key = Array.isArray(value) ? keyOfList(path) : null;
  if (key && value.every(e => e && typeof e === "object")) for (const e of value) leaves(e, [...path, String(e[key])], out);
  else if (value && typeof value === "object" && !Array.isArray(value)) { for (const [k, v] of Object.entries(value)) leaves(v, [...path, k], out); }
  else out.push([path, value]);
  return out;
}

function setIn(root, path, value) {
  let node = root;
  for (let i = 0; i < path.length - 1; i++) {
    const key = keyOfList(path.slice(0, i + 1));
    if (key) {
      if (!Array.isArray(node[path[i]])) node[path[i]] = [];
      let element = node[path[i]].find(e => e[key] === path[i + 1]);
      if (!element) { element = {[key]: path[i + 1]}; node[path[i]].push(element); }
      node = element;
      i++;
    } else {
      if (!node[path[i]] || typeof node[path[i]] !== "object" || Array.isArray(node[path[i]])) node[path[i]] = {};
      node = node[path[i]];
    }
  }
  node[path[path.length - 1]] = value;
}

// Back to the file's value: the overlay no longer says anything about this path (an element left with only its key goes too).
function deleteIn(root, path) {
  const trail = [];
  let node = root;
  for (let i = 0; i < path.length - 1; i++) {
    const key = keyOfList(path.slice(0, i + 1));
    if (key) {
      const list = node[path[i]];
      const element = Array.isArray(list) && list.find(e => e[key] === path[i + 1]);
      if (!element) return;
      trail.push([node, path[i], list, element, key]);
      node = element;
      i++;
    } else {
      if (!node[path[i]] || typeof node[path[i]] !== "object") return;
      trail.push([node, path[i], null, node[path[i]], null]);
      node = node[path[i]];
    }
  }
  delete node[path[path.length - 1]];
  for (const [parent, name, list, child, key] of trail.reverse()) {                      // drop what is left empty
    const empty = key ? Object.keys(child).every(k => k === key) : Object.keys(child).length === 0;
    if (!empty) break;
    if (list) { list.splice(list.indexOf(child), 1); if (list.length) break; }
    delete parent[name];
  }
}

function valueInput(path, original, current, onChange) {
  const label = path.join(".");
  if (typeof original === "boolean")
    return el("input", {type: "checkbox", "aria-label": label, checked: current, onchange: e => onChange(e.target.checked)});
  if (typeof original === "number")
    return el("input", {type: "number", step: "any", "aria-label": label, value: current, onchange: e => { if (e.target.value !== "" && Number.isFinite(Number(e.target.value))) onChange(Number(e.target.value)); }});
  if (typeof original === "string")
    return el("input", {type: "text", spellcheck: "false", "aria-label": label, value: current, onchange: e => onChange(e.target.value)});
  const box = el("input", {type: "text", spellcheck: "false", "aria-label": label + " (JSON)", value: JSON.stringify(current),
                           onchange: e => { try { onChange(JSON.parse(e.target.value)); e.target.classList.remove("bad"); } catch { e.target.classList.add("bad"); } }});
  return box;
}

let settingsNote = "";             // what the last save said, shown again when the drawer reloads
let restarting = false;

function configNodes(data) {
  const draft = JSON.parse(JSON.stringify(data.overlay));
  const status = el("div", {class: "note", role: "status"}, settingsNote);
  settingsNote = "";
  const review = el("div", {class: "guarded", hidden: true});
  const actions = el("div", {class: "cred-edit"});
  let restartBtn = null;
  const say = (text, bad) => { status.textContent = text; status.className = "note " + (bad ? "bad" : "good"); };

  const row = ([path, original]) => {
    const fromOverlay = data.from_overlay.some(p => sameJson(p, path));
    let current = original;
    const note = el("span", {class: "src " + (fromOverlay ? "stored" : "unset")}, fromOverlay ? "overlay" : "file");
    const guard = isGuarded(path) ? el("span", {class: "muted", title: "Saving a change to this asks you to confirm it"}, "guarded") : null;
    const back = el("button", {type: "button", hidden: !fromOverlay, onclick: () => { deleteIn(draft, path); input.replaceWith(input = valueInput(path, original, fileValue, setValue)); say("Save to go back to the file's value of " + path.join(".") + "."); back.hidden = true; }}, "Back to the file's value");
    const fileValue = data.file_leaves.has(path.join("\u0000")) ? data.file_leaves.get(path.join("\u0000")) : original;
    const setValue = value => {
      current = value;
      if (sameJson(value, fileValue)) deleteIn(draft, path);
      else if (value === "" && path[0] === "work") setIn(draft, path, null);          // a cleared model or effort takes the value away (null), it is not an empty one
      else setIn(draft, path, value);
      say("Not saved yet.");
      back.hidden = false;
    };
    let input = valueInput(path, original, current, setValue);
    return el("div", {class: "cred"}, el("div", {class: "cred-name"}, path.slice(-1)[0], note, guard), el("div", {class: "cred-edit"}, input, back));
  };

  const all = leaves(data.merged).filter(([path]) => path[0] !== "server");
  for (const kind of WORK_KINDS) for (const key of ["model", "effort"])         // a kind of work with no value yet can still be given one here
    if (!all.some(([path]) => path[0] === "work" && path[1] === kind && path[2] === key)) all.push([["work", kind, key], ""]);
  const sections = [...new Set(all.map(([path]) => path[0]))];
  const parts = sections.map(name => fold("config:" + name, name,
    all.filter(([path]) => path[0] === name).map(row)));
  const server = leaves(data.merged).filter(([path]) => path[0] === "server");

  async function save(confirm) {
    review.hidden = true;
    try {
      const r = await api("/api/settings", "POST", confirm ? {overlay: draft, confirm} : {overlay: draft});
      settingsNote = r.changed.length ? `Saved ${r.changed.length} change(s).` + (r.restart_pending ? " Restart to apply." : "") +
          (r.selftest_needed ? " The selftest marker is not current for these settings: run `switchyard selftest` before the next run." : "") : "Nothing changed.";
      if (!restarting) await reloadDrawer();             // sources, banner and inputs as saved
      return r;
    } catch (err) {
      if (err.status === 409 && err.body && err.body.guarded) { showReview(err.body); return null; }
      say(err.message, true);
      return null;
    }
  }

  function showReview(body) {
    review.replaceChildren(el("div", null, "These settings are guarded. Check them, then confirm:"),
      ...body.guarded.map(c => el("div", {class: "event"}, c.path.join("."), ": ", JSON.stringify(c.old), " → ", JSON.stringify(c.new))),
      el("button", {type: "button", onclick: () => save(body.digest)}, "Confirm and save"),
      el("button", {type: "button", onclick: () => { review.hidden = true; say("Not saved."); }}, "Cancel"));
    review.hidden = false;
  }

  async function restart() {
    if (!confirm("Restart the server now? Pending confirmations, an Ask in progress and open terminals are dropped. The page reconnects by itself.")) return;
    try {
      const {started} = await api("/api/restart", "POST");
      restarting = true;
      say("Restarting. This page reconnects when the server is back.");
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 1000));
        try { if ((await api("/api/state")).started !== started) { location.reload(); return; } } catch { /* not back yet */ }
      }
      say("The server did not come back within a minute: check its log.", true);
    } catch (err) { say(err.message, true); }
  }

  restartBtn = el("button", {type: "button", disabled: !data.restart_possible, title: data.restart_blocker || "", onclick: restart}, "Restart now");
  actions.append(el("button", {type: "button", onclick: () => save()}, "Save"),
                 el("button", {type: "button", disabled: !data.restart_possible, title: data.restart_blocker || "", onclick: async () => {
                   let r = await save(); if (r) await restart();
                 }}, "Save and restart"), restartBtn);
  return [el("h3", null, "Configuration"),
          el("div", {class: "muted"}, "Values come from your switchyard.toml unless marked overlay. Edits are saved to an overlay beside the state; your file is never changed. " +
                                     "A guarded value asks you to confirm. Tool lists and the guard plugin also need `switchyard selftest` again. Adding or removing projects, stages or agents is done in the file."),
          data.restart_pending ? el("div", {class: "note bad"}, "Saved settings differ from the running server: restart to apply.") : null,
          data.restart_blocker ? el("div", {class: "muted"}, "Restart is not possible now: " + data.restart_blocker) : null,
          ...parts,
          el("div", {class: "muted"}, "server (file only): " + server.map(([p, v]) => `${p[1]} = ${JSON.stringify(v)}`).join(", ")),
          review, actions, status];
}

function openSettings() {
  openDrawer("Settings", async () => {
    const [creds, config] = await Promise.all([api("/api/credentials"), api("/api/settings").catch(err => ({unavailable: err.message}))]);
    if (config.merged) config.file_leaves = new Map(leaves(config.file).map(([p, v]) => [p.join("\u0000"), v]));
    const configPart = config.unavailable ? [el("h3", null, "Configuration"), empty(config.unavailable)] : configNodes(config);
    const data = creds;
    if (!data.credentials.length) return [el("h3", null, "Credentials"), empty("No tracker declares credentials. Add env and secrets to a [trackers.<id>] table."), ...configPart];
    const trackers = [...new Set(data.credentials.flatMap(c => c.trackers))];
    const rows = new Map();
    // Only the row that changed is replaced: what is typed in the others and a Check result stay.
    const refresh = async name => {
      const fresh = (await api("/api/credentials")).credentials.find(x => x.name === name);
      const old = rows.get(name);
      if (fresh && old && old.isConnected) { const next = credentialRow(fresh, refresh); old.replaceWith(next); rows.set(name, next); }
    };
    return [el("h3", null, "Credentials"),
            el("div", {class: "muted"}, "A secret is never shown again. Other values are shown here and are not hidden in error messages: put a token in a secret, not in a URL."),
            data.error ? el("div", {class: "bad"}, data.error + " Saving or clearing a value replaces the file.") : null,
            ...data.credentials.map(c => { const r = credentialRow(c, refresh); rows.set(c.name, r); return r; }),
            ...trackers.map(checkButton), ...configPart];
  });
}

// --- setup from the page (design workflow.md 5C.3) ---------------------------------------------------------------
// Only while the server has no complete config: the owner picks a tracker, enters its credentials and sees its projects. Each
// step is kept in a draft on the server (state_dir/setup.json); nothing is typed into a file.

let setupShown = false;

function adapterForm(s, reload) {
  const pick = el("select", {"aria-label": "Tracker"}, ...s.adapters.map(a => el("option", {value: a.name}, a.name)));
  const args = el("span");
  const note = el("span", {class: "note"});
  const inputs = new Map();
  const draw = () => {
    inputs.clear();
    const adapter = s.adapters.find(a => a.name === pick.value);
    args.replaceChildren(...adapter.arguments.map(a => {
      const input = el("input", {type: "text", spellcheck: "false", placeholder: a.label, "aria-label": a.label, size: "40"});
      inputs.set(a.name, input);
      return input;
    }));
  };
  pick.addEventListener("change", draw);
  draw();
  const add = el("button", {type: "button", onclick: async () => {
    try {
      await api("/api/setup/tracker", "POST", {adapter: pick.value, arguments: Object.fromEntries([...inputs].map(([k, v]) => [k, v.value]))});
      await reload();
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "Add tracker");
  return el("div", {class: "cred-check"}, pick, args, add, note);
}

function projectsButton(tracker) {
  const out = el("div", {class: "note"});
  const btn = el("button", {type: "button", onclick: async () => {
    out.textContent = "Checking.";
    try {
      const r = await api("/api/setup/projects", "POST", {tracker});
      out.className = "note " + (r.ok ? "good" : "bad");
      out.textContent = r.ok ? (r.projects.length ? "Connected. Projects: " + r.projects.map(p => `${p.name} (${p.id})`).join(", ") : "Connected, and no project is visible to these credentials.")
                             : "Failed: " + r.error;
    } catch (err) { out.textContent = err.message; out.className = "note bad"; }
  }}, "Check connection and list projects");
  return el("div", {class: "cred-check"}, btn, out);
}

function agentRows(s, refresh) {
  return s.agents.map(a => {
    const note = el("span", {class: "note"});
    const use = el("button", {type: "button", disabled: !a.command, onclick: async () => {
      try { await api("/api/setup/agent", "POST", {name: a.name}); await refresh(); } catch (err) { note.textContent = err.message; note.className = "note bad"; }
    }}, (s.draft.agents || {})[a.name] ? "Use again" : "Use");
    return el("div", {class: "cred-check"}, el("span", null, a.name), el("span", {class: "muted"}, a.command ? `${a.command}${a.version ? " (" + a.version + ")" : ""}` : "not found on PATH"),
              use, (s.draft.agents || {})[a.name] ? el("span", {class: "src stored"}, "added") : null, note);
  });
}

function projectForm(s, refresh) {
  const field = (label, attrs) => el("input", Object.assign({type: "text", spellcheck: "false", placeholder: label, "aria-label": label, size: "30"}, attrs));
  const id = field("Project id (a short name)"), repo = field("Repository path (the main checkout)", {size: "50"});
  const branch = field("Default branch (empty: read from origin/HEAD)", {size: "36"});
  const tracker = el("select", {"aria-label": "Tracker"}, ...s.trackers.map(t => el("option", {value: t}, t)));
  const project = field("Tracker project"), progress = el("select", {"aria-label": "State when work starts"}), review = el("select", {"aria-label": "State when a PR is open"});
  const note = el("span", {class: "note"}), listing = el("div", {class: "muted"});
  const none = el("option", {value: ""}, "(none)");
  const fillStates = states => { for (const sel of [progress, review]) sel.replaceChildren(none.cloneNode(true), ...states.filter(x => !["completed", "cancelled"].includes(x.category)).map(x => el("option", {value: x.name}, x.name))); };
  fillStates([]);
  const find = el("button", {type: "button", onclick: async () => {
    note.textContent = "Asking the tracker."; note.className = "note";
    try {
      const r = await api("/api/setup/projects", "POST", {tracker: tracker.value});
      if (!r.ok) { note.textContent = r.error; note.className = "note bad"; return; }
      note.textContent = "";
      listing.replaceChildren("Projects: ", ...r.projects.map(p => el("button", {type: "button", onclick: async () => {
        project.value = p.id;
        const st = await api("/api/setup/states", "POST", {tracker: tracker.value, project: p.id});
        if (st.ok) fillStates(st.states); else { note.textContent = st.error; note.className = "note bad"; }
      }}, p.name)));
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "List the tracker's projects");
  const add = el("button", {type: "button", onclick: async () => {
    try {
      await api("/api/setup/project", "POST", {id: id.value, repo: repo.value, tracker: tracker.value, tracker_project: project.value,
                                               state_in_progress: progress.value, state_in_review: review.value,
                                               default_branch: branch.value});
      await refresh();
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "Add project");
  const added = (s.draft.projects || []).map(p => el("div", {class: "muted"}, `Added: ${p.id} (${p.repo}, branch ${p.default_branch})`));
  return [...added, el("div", {class: "cred-check"}, id, repo, branch), el("div", {class: "cred-check"}, tracker, find, project), listing,
          el("div", {class: "cred-check"}, el("span", {class: "muted"}, "Work started:"), progress, el("span", {class: "muted"}, "PR open:"), review, add, note)];
}

// Finish: the first answer lists every guarded value (commands, paths, the standard pipelines) grouped by table; Confirm sends the digest.
function finishBlock(refresh) {
  const out = el("div");
  const say = (text, bad) => out.replaceChildren(el("div", {class: "note" + (bad ? " bad" : "")}, text));
  async function restart() {
    try {
      const {started} = await api("/api/restart", "POST");
      say("Restarting. This page reconnects when the server is back.");
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 1000));
        try { if ((await api("/api/state")).started !== started) { location.reload(); return; } } catch { /* not back yet */ }
      }
      say("The server did not come back within a minute: check its log.", true);
    } catch (err) { say(err.message, true); }
  }
  async function finish(confirm) {
    try {
      const r = await api("/api/setup/finish", "POST", confirm ? {confirm} : {});
      out.replaceChildren(el("div", {class: "note good"}, "Saved." + (r.selftest_needed ? " Run `switchyard selftest` before the first run." : "")),
                          el("button", {type: "button", disabled: !r.restart_possible, onclick: restart}, "Restart now"));
    } catch (err) {
      if (err.body && err.body.guarded) {
        const groups = new Map();
        for (const c of err.body.guarded) { const key = c.path.slice(0, 2).join("."); groups.set(key, [...(groups.get(key) || []), c]); }
        out.replaceChildren(el("div", {class: "muted"}, "These settings can change what an agent may do or run. Check them, then confirm."),
          ...[...groups].map(([key, list]) => el("details", null, el("summary", null, `${key} (${list.length})`),
              ...list.map(c => el("div", {class: "muted"}, c.path.join(".") + " = " + JSON.stringify(c.new))))),
          el("button", {type: "button", onclick: () => finish(err.body.digest)}, "Confirm and save"));
      } else say(err.message, true);
    }
  }
  return el("div", null, el("button", {type: "button", onclick: () => finish()}, "Finish"), out);
}

// "Ready to run": the checks of `doctor` (one function on the server) with the action each failing one has. Every action shows the
// exact command first and runs only on the click that confirms it; the plugin is shown to copy, never installed from here.
function readyBlock() {
  const out = el("div"), job = el("div", {class: "muted"});
  let timer = null;
  const pollSelftest = async () => {
    let j;
    try { j = await api("/api/setup/selftest"); } catch { timer = null; return; }
    job.replaceChildren(...j.lines.map(l => el("div", null, l)), j.running ? el("div", {class: "note"}, "Running.") : j.code === null ? "" : el("div", {class: "note " + (j.code === 0 ? "good" : "bad")}, j.code === 0 ? "Passed." : "Failed."));
    if (j.running) timer = setTimeout(pollSelftest, 1500); else timer = null;
  };
  const hooksAction = plan => {
    const note = el("span", {class: "note"});
    if (plan.refused) return el("div", {class: "muted"}, `${plan.project}: ${plan.refused}`);
    const box = el("div", {class: "muted"}, `${plan.project}: `);
    const show = el("button", {type: "button", onclick: async () => {
      try {
        const r = await api("/api/setup/hooks", "POST", {project: plan.project});
        box.replaceChildren(`${plan.project}: this runs `, el("code", null, r.plan.command.join(" ")), " and writes the two hooks into ", el("code", null, r.plan.directory), r.plan.replaces ? " (the hooks already there are replaced). " : ". ", note,
          el("button", {type: "button", onclick: async () => {
            try { await api("/api/setup/hooks", "POST", {project: plan.project, confirm: r.plan.directory}); box.replaceChildren(`${plan.project}: hooks set.`); }
            catch (err) { note.textContent = err.message; note.className = "note bad"; }
          }}, "Confirm"));
      } catch (err) { note.textContent = err.message; note.className = "note bad"; }
    }}, "Set the hooks");
    box.append(show, note);
    return box;
  };
  const runChecks = async withHooks => {
    out.replaceChildren(empty(withHooks ? "Running the checks and the hooks in a scratch repository." : "Running the checks."));
    try {
      const r = await api("/api/setup/checks" + (withHooks ? "?hooks=1" : ""));
      const rows = r.checks.map(c => el("div", {class: "cred-check"}, el("span", {class: "src " + (c.status === "ok" ? "stored" : "unset")}, c.status),
        el("span", null, c.name), c.problem ? el("span", {class: "muted"}, c.problem + (c.status === "fail" || c.status === "warn" ? ` (fix: ${c.fix})` : "")) : null));
      const extra = [];
      const hooksRow = r.checks.find(c => c.name === "git hooks");
      if (hooksRow && hooksRow.status !== "ok") extra.push(...r.hooks.filter(h => !h.current || (hooksRow.problem || "").includes(h.project + ":")).map(hooksAction));
      if (hooksRow && !withHooks) extra.push(el("div", {class: "muted"}, "The hooks are not run until you ask: ", el("button", {type: "button", onclick: () => runChecks(true)}, "Test the hooks in a scratch repository")));
      if (r.guard_plugin) {
        const installed = r.plugins.includes(r.guard_plugin);
        extra.push(el("div", {class: "muted"}, installed ? `The guard plugin ${r.guard_plugin} is installed.` : "The guard plugin is not installed. Switchyard installs no plugin: run this yourself, then run the checks again: ",
          installed ? null : el("code", null, r.guard_install), installed ? null : el("button", {type: "button", onclick: () => navigator.clipboard.writeText(r.guard_install).catch(() => notice("Copy it by hand: " + r.guard_install, true))}, "Copy")),
          el("div", {class: "muted"}, "Plugins you can use in settings (installed): " + (r.plugins.join(", ") || "none")));
      }
      const selftest = el("button", {type: "button", onclick: async () => {
        if (!confirm("The selftest starts real agent sessions and uses a few turns of your plan. Run it?")) return;
        try { await api("/api/setup/selftest", "POST", {}); if (!timer) pollSelftest(); } catch (err) { notice(err.message, true); }
      }}, "Run the selftest");
      out.replaceChildren(...rows, ...extra, selftest);
    } catch (err) { out.replaceChildren(el("div", {class: "bad"}, err.message)); }
  };
  const run = el("button", {type: "button", onclick: () => runChecks(false)}, "Run the checks");
  pollSelftest();                                       // a selftest started before this drawer was opened still shows
  return el("div", null, run, out, job);
}

function openSetup() {
  openDrawer("Set up Switchyard", async () => {
    const s = await api("/api/setup");
    if (!s.setup) return [el("div", {class: "muted"}, "Switchyard is set up. Change its settings under Settings."), el("h3", null, "Ready to run"), readyBlock()];
    const creds = (await api("/api/credentials")).credentials;
    const refresh = async () => reloadDrawer();
    const broken = s.draft_error ? el("div", {class: "bad"}, "The saved steps cannot be used and are ignored: " + s.draft_error + " ",
      el("button", {type: "button", onclick: async () => { await api("/api/setup/discard", "POST", {}); await refresh(); }}, "Discard them and start again")) : null;
    const defaults = el("button", {type: "button", onclick: async () => {
      try { await api("/api/setup/defaults", "POST", {}); await refresh(); } catch (err) { notice(err.message, true); }
    }}, "Add the standard pipelines");
    return [broken,
            el("div", {class: "muted"}, `Not set yet: ${s.missing.join(", ") || "nothing: press Finish"}. Each step is saved as you go; nothing here edits a file.`),
            el("h3", null, "1. Tracker"),
            ...s.trackers.map(t => el("div", null, el("div", {class: "cred-name"}, t, el("span", {class: "src stored"}, "added")),
                ...creds.filter(c => c.trackers.includes(t)).map(c => credentialRow(c, refresh)), projectsButton(t))),
            adapterForm(s, refresh),
            el("h3", null, "2. Agent"), ...agentRows(s, refresh),
            el("h3", null, "3. Project"), ...(s.trackers.length ? projectForm(s, refresh) : [empty("Add a tracker first.")]),
            el("h3", null, "4. Standard pipelines"),
            el("div", {class: "muted"}, "The deliver and investigate pipelines and the tool lists of the agent's roles. Needs the Claude agent."), defaults,
            el("h3", null, "5. Finish"), finishBlock(refresh),
            el("h3", null, "6. Ready to run (after Finish and the restart)"), readyBlock()];
  });
}

// --- session windows: a background session's terminal, or any session's transcript (design workflow.md 4.3) ---
// Each opened session gets a window that can be moved (by its title bar), resized (by its corner) and minimized
// to a tab in the dock at the bottom. Opening a session again brings its window back. A minimized window keeps
// its size and stays loaded, only hidden, so a terminal keeps its connection and the PTY keeps its size.

const windows = new Map();         // session id -> its window, terminal or transcript (one per session)
let topZ = 10;                     // z-index of the window in front; an opening drawer takes the next one
const MIN_W = 360, MIN_H = 200;

function raise(w) { w.node.style.zIndex = String(++topZ); }

// Calls onMove(dx, dy, startRect) while the pointer drags `handle`. Frames ignore the pointer meanwhile, so a
// drag over a terminal is not lost to it.
function track(handle, node, onMove) {
  handle.addEventListener("pointerdown", e => {
    if (e.button !== 0 || e.target.closest("button")) return;
    e.preventDefault();
    const start = node.getBoundingClientRect(), x = e.clientX, y = e.clientY;
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add("dragging");
    const move = m => onMove(m.clientX - x, m.clientY - y, start);
    const up = () => {
      document.body.classList.remove("dragging");
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
  });
}

// At least 80 px of the title bar stays on screen, so a window can always be dragged back.
function keepOnScreen(node, left, top) {
  const width = node.getBoundingClientRect().width;
  node.style.left = Math.min(Math.max(left, 80 - width), innerWidth - 80) + "px";
  node.style.top = Math.min(Math.max(top, 0), innerHeight - 40) + "px";
}

window.addEventListener("resize", () => {
  for (const w of windows.values()) {
    const r = w.node.getBoundingClientRect();
    keepOnScreen(w.node, r.left, r.top);
  }
});

function setBox(node, left, top, width, height) {
  Object.assign(node.style, {left: left + "px", top: top + "px", width: width + "px", height: height + "px"});
}

// A new window, or null after bringing back the one already open for `key`.
function openWindow(key, title, note, closeLabel) {
  const existing = windows.get(key);
  if (existing) { restore(existing); return null; }
  const w = {key, cleanup: []};
  w.note = el("span", {class: "win-note", title: note}, note);
  w.actions = el("span", {class: "win-actions"});
  w.body = el("div", {class: "win-body"});
  const head = el("div", {class: "win-head"}, el("h2", null, title), w.note, w.actions,
                  el("button", {type: "button", onclick: () => minimize(w)}, "Minimize"),
                  el("button", {type: "button", onclick: () => closeWindow(w)}, closeLabel));
  const grip = el("div", {class: "win-grip", title: "Resize"});
  w.node = el("section", {class: "win", role: "dialog", "aria-label": title}, head, w.body, grip);
  w.tab = el("button", {type: "button", class: "dock-tab", title: "Restore " + title, onclick: () => restore(w)}, title);
  const n = windows.size % 6, top = 50 + 28 * n;
  setBox(w.node, 40 + 28 * n, top, Math.max(MIN_W, Math.min(980, innerWidth - 80)),
         Math.max(MIN_H, Math.min(620, innerHeight - top - 40)));
  track(head, w.node, (dx, dy, r) => keepOnScreen(w.node, r.left + dx, r.top + dy));
  track(grip, w.node, (dx, dy, r) => {
    w.node.style.width = Math.max(MIN_W, r.width + dx) + "px";
    w.node.style.height = Math.max(MIN_H, r.height + dy) + "px";
  });
  w.node.addEventListener("pointerdown", () => raise(w));
  windows.set(key, w);
  document.body.append(w.node);
  raise(w);
  return w;
}

function minimize(w) {
  w.node.classList.add("min");
  document.getElementById("dock").append(w.tab);
}

function restore(w) {
  w.node.classList.remove("min");
  w.tab.remove();
  raise(w);
}

// Removing a terminal's frame closes its WebSocket: the server detaches, and the session keeps running.
function closeWindow(w) {
  for (const f of w.cleanup) f();
  w.node.remove();
  w.tab.remove();
  if (windows.get(w.key) === w) windows.delete(w.key);   // a late Stop must not drop a newer window for the session
}

function openTerminal(s) {
  const w = openWindow(s.session_id, s.name || s.id, "Detach leaves the session running.", "Detach");
  if (!w) return;
  const stop = el("button", {type: "button", onclick: async () => {
    stop.disabled = true;
    try {
      await api(`/api/sessions/${encodeURIComponent(s.id)}/stop`, "POST");
      closeWindow(w);
    } catch (err) {
      w.note.textContent = "Stop failed: " + err.message;
      stop.disabled = false;
    }
  }}, "Stop session");
  w.actions.append(stop);
  const frame = el("iframe", {src: "/term/" + encodeURIComponent(s.id), title: "Terminal of " + s.id});
  w.body.append(frame);
  // Clicks inside the terminal reach its frame, not this page; the frame is same-origin, so listen there.
  frame.addEventListener("load", () => {
    frame.contentDocument.addEventListener("pointerdown", () => raise(w), true);
    frame.contentWindow.focus();
  });
}

const TRANSCRIPT_ROLE = {user: "you", assistant: "claude", tool: "tool", tool_result: "result"};

// Your messages and Claude's are Markdown (md.js builds DOM nodes, so their text cannot add markup).
function transcriptLine(m) {
  return el("div", {class: "msg " + m.role}, el("span", {class: "who"}, TRANSCRIPT_ROLE[m.role]),
            el("div", {class: "text md"}, ...markdown(m.text)));
}

// What a note's folded line says: a task notification's summary, a slash command's name, the first line of
// another session's report, else its first line.
function noteTitle(text) {
  const tag = /<(summary|command-name)>([^<]*)<\/\1>/.exec(text);
  if (tag) return tag[2].trim();
  const report = /The report follows:\s*\n\s*(\S[^\n]*)/.exec(text);
  if (report) return report[1].trim();
  return (text.split("\n").find(l => l.replace(/<[^>]*>/g, "").trim()) || "").replace(/<[^>]*>/g, "").trim();
}

// A line Claude Code wrote into the conversation itself (a task notification, another session's message, a
// summary after compaction, a reminder): folded to its label and title, its text inside as Markdown. Lines that
// hold only a wrapping tag (<agent-message ...>, </task-notification>) are left out.
function noteLine(m) {
  let fenced = false;                // a tag alone on a line inside a code block is code, and stays
  const body = m.text.split("\n").filter(l => {
    if (/^\s*(```|~~~)/.test(l)) fenced = !fenced;
    return fenced || !/^\s*<\/?[\w-]+(\s[^>]*)?>\s*$/.test(l);
  }).join("\n")
    .replace(/The report follows:\s*\n/, "The report follows:\n\n");   // the report starts its own paragraph
  return el("details", {class: "msg note"},
            el("summary", null, el("span", {class: "who"}, m.kind), el("span", {class: "text"}, noteTitle(m.text))),
            el("div", {class: "md note-body"}, ...markdown(body)));
}

// A tool call, folded to one line; its result is added inside when it arrives, and marks the line ok or failed.
function toolCall(m) {
  const status = el("span", {class: "status"});
  const out = el("pre", {class: "out"});
  const node = el("details", {class: "msg tool"},
                  el("summary", null, el("span", {class: "who"}, "tool"),
                     el("span", {class: "text"}, el("b", null, m.name), " ", m.text), status),
                  out);           // opened, the summary shows the whole input
  const call = {node, status, out, name: m.name, group: null};
  node.call = call;
  return call;
}

function addResult(call, m) {
  call.out.textContent = m.text || "(no output)";
  call.status.textContent = m.error ? "failed" : "ok";
  call.node.classList.toggle("bad", m.error);
  if (call.group) updateGroup(call.group);
}

// Two or more tool calls in a row fold into one line: how many, which tools, and ok or how many failed once
// every result is in. Opened, it lists the calls, each still folded.
function toolGroup() {
  const label = el("span", {class: "text"}), status = el("span", {class: "status"}), list = el("div", {class: "calls"});
  const node = el("details", {class: "msg tool group"},
                  el("summary", null, el("span", {class: "who"}, "tools"), label, status), list);
  const group = {node, label, status, list, calls: []};
  node.group = group;
  return group;
}

function joinGroup(group, call) {
  group.calls.push(call);
  group.list.append(call.node);
  call.group = group;
  updateGroup(group);
}

function updateGroup(g) {
  const counts = new Map();
  for (const c of g.calls) counts.set(c.name, (counts.get(c.name) || 0) + 1);
  g.label.replaceChildren(el("b", null, `${g.calls.length} tool calls`), "  ",
                          [...counts].map(([name, n]) => n > 1 ? `${name} ×${n}` : name).join(", "));
  const failed = g.calls.filter(c => c.status.textContent === "failed").length;
  g.status.textContent = failed ? `${failed} failed` : g.calls.every(c => c.status.textContent) ? "ok" : "";
  g.node.classList.toggle("bad", failed > 0);
}

function openTranscript(s) {
  const note = s.id ? "Read-only: the session is not running." :
    "Read-only. To drive a session from here, start it with claude --bg.";
  const w = openWindow(s.session_id, s.name || s.session_id.slice(0, 8), note, "Close");
  if (!w) return;
  const body = w.body;
  const log = el("div", {class: "transcript"});
  body.append(log);
  const calls = new Map();         // tool_use id -> call, for results that arrive later
  let since = null, closed = false, timer = null;
  w.cleanup.push(() => { closed = true; clearTimeout(timer); });
  const show = m => {
    if (m.role === "tool") {
      const call = toolCall(m);
      if (m.id) calls.set(m.id, call);
      return call.node;
    }
    if (m.role === "tool_result") {
      const call = calls.get(m.tool_use_id);
      if (call) { addResult(call, m); return null; }
      const orphan = toolCall({name: "result", text: ""});   // its call was before the first line read
      addResult(orphan, m);
      return orphan.node;
    }
    return m.role === "note" ? noteLine(m) : transcriptLine(m);
  };
  // A tool call after another joins it in a group (or the group the last one is already in).
  const place = node => {
    const last = log.lastElementChild;
    if (node.call && last && last.group) return joinGroup(last.group, node.call);
    if (node.call && last && last.call) {
      const group = toolGroup();
      group.node.open = last.call.node.open;   // a call being read stays in view
      last.replaceWith(group.node);
      joinGroup(group, last.call);
      return joinGroup(group, node.call);
    }
    log.append(node);
  };
  const load = async () => {
    const t = await api(`/api/sessions/${encodeURIComponent(s.session_id)}/transcript` + (since === null ? "" : "?since=" + since));
    if (closed) return;
    if (since === null && t.truncated) log.append(empty("Earlier messages are not shown."));
    const atEnd = body.scrollTop + body.clientHeight >= body.scrollHeight - 4;
    for (const m of t.messages) {
      const node = show(m);
      if (node) place(node);
    }
    if (since === null && !t.messages.length) log.append(empty("No messages yet."));
    since = t.next;
    if (atEnd) body.scrollTop = body.scrollHeight;
  };
  // The next poll is scheduled when this one ends, so two never overlap and append the same lines.
  const poll = async () => {
    try {
      await load();
    } catch (err) {
      if (!closed) log.append(el("div", {class: "bad"}, err.message));
      return;
    }
    if (!closed) timer = setTimeout(poll, TRANSCRIPT_MS);
  };
  poll();
}

// --- event stream ----------------------------------------------------------------------------------------

function setStatus(text, cls) {
  const s = document.getElementById("status");
  s.textContent = text;
  s.className = "status " + (cls || "");
}

function handleBlock(block) {
  let event = "message";
  const data = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
  }
  if (event !== "state" || !data.length) return;
  last = JSON.parse(data.join("\n"));
  clockOffset = last.server_time - Date.now() / 1000;
  render();
  refreshTaskView();
  setStatus("live " + new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}), "live");
}

async function stream() {
  for (;;) {
    const abort = new AbortController();
    let heard = Date.now();
    const watchdog = setInterval(() => { if (Date.now() - heard > SILENCE_MS) abort.abort(); }, 5000);
    try {
      const res = await fetch("/api/events", {headers: {[TOKEN_HEADER]: token}, cache: "no-store", signal: abort.signal});
      if (res.status === 401) {
        forgetToken();
        setStatus("token rejected: open the URL that switchyard serve printed", "down");
        return;
      }
      if (!res.ok) throw new Error("HTTP " + res.status);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "";
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        heard = Date.now();
        buf += value;
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          handleBlock(buf.slice(0, i));
          buf = buf.slice(i + 2);
        }
      }
      setStatus("disconnected, retrying", "down");
    } catch (err) {
      setStatus("disconnected (" + err.message + "), retrying", "down");
    } finally {
      clearInterval(watchdog);
    }
    await new Promise(r => setTimeout(r, RETRY_MS));
  }
}

// --- the owner's layout (SWYD-55) ---------------------------------------------------------------------------
// The panels sit in columns. A panel is moved by dragging its grip or with its arrow buttons, a column's width is changed by dragging the divider
// after it (or with the arrow keys on it), and a panel's height by dragging its bottom edge. The layout is kept by the server (layout.json in the
// state directory), so every browser shows the same one; below 1024 px the panels are stacked and the layout is not used.
const MAX_COLUMNS = 4, MIN_WIDTH = 0.3;
let boardLayout = null;                        // {columns: [[panel id]], widths: [fr], heights: {panel id: px}}
let layoutTimer = null;
let draggedPanel = null;
const panelNamed = id => document.querySelector(`.panel[data-panel="${id}"]`);

function layoutFromDom() {
  const cols = [...document.querySelectorAll("#board > [data-col]")];
  return {columns: cols.map(c => [...c.querySelectorAll(":scope > .panel")].map(p => p.dataset.panel)), widths: cols.map(() => 1), heights: {}};
}

function saveLayoutSoon() {
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(async () => {
    try { await api("/api/layout", "POST", {layout: boardLayout}); }
    catch (err) { notice("The layout could not be saved: " + err.message, true); }
  }, 300);
}

function applyLayout(layout) {
  boardLayout = layout;
  const board = document.getElementById("board");
  const cols = layout.columns.map(ids => el("section", {class: "col", "data-col": ""}, ...ids.map(panelNamed).filter(Boolean)));
  const parts = [];
  cols.forEach((col, i) => {
    parts.push(col);
    if (i < cols.length - 1) parts.push(divider(i));
  });
  board.replaceChildren(...parts);
  setBoardCols();
  for (const id of ["needs", "runs", "flows", "sessions", "prs", "tasks"]) {
    const panel = panelNamed(id);
    if (panel) panel.style.height = layout.heights[id] ? layout.heights[id] + "px" : "";
  }
  document.getElementById("layout-reset").hidden = false;
}

function setBoardCols() {
  document.getElementById("board").style.setProperty("--board-cols", boardLayout.widths.map(w => `minmax(0, ${w}fr)`).join(" 6px "));
}

function divider(i) {
  const d = el("div", {class: "divider", role: "separator", tabindex: "0", "aria-orientation": "vertical",
                       "aria-label": `Width of columns ${i + 1} and ${i + 2}: drag, or press the left and right arrow keys`, title: "Drag to resize the columns"});
  const shift = fr => {                                       // fr moves from the column after the divider to the one before it
    const w = boardLayout.widths, a = w[i] + fr, b = w[i + 1] - fr;
    if (a < MIN_WIDTH || b < MIN_WIDTH) return;
    w[i] = Math.round(a * 1000) / 1000; w[i + 1] = Math.round(b * 1000) / 1000;
    setBoardCols();
  };
  d.addEventListener("pointerdown", e => {
    e.preventDefault();
    d.setPointerCapture(e.pointerId);
    d.classList.add("active");
    const board = document.getElementById("board");
    const perFr = (board.clientWidth - 6 * (boardLayout.widths.length - 1)) / boardLayout.widths.reduce((x, y) => x + y, 0);
    let x = e.clientX;
    const move = ev => { shift((ev.clientX - x) / perFr); x = ev.clientX; };
    const up = () => { d.classList.remove("active"); d.removeEventListener("pointermove", move); d.removeEventListener("pointerup", up); saveLayoutSoon(); };
    d.addEventListener("pointermove", move);
    d.addEventListener("pointerup", up);
  });
  d.addEventListener("keydown", e => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    shift(e.key === "ArrowLeft" ? -0.1 : 0.1);
    saveLayoutSoon();
  });
  return d;
}

// Put panel `id` in column `to` at place `at` (a column past the last one is a new one, up to MAX_COLUMNS); a column left empty goes away.
function movePanel(id, to, at) {
  const pairs = boardLayout.columns.map((c, i) => ({ids: c.filter(p => p !== id), w: boardLayout.widths[i]}));
  if (to < 0 || to > pairs.length || to >= MAX_COLUMNS) return false;
  if (to === pairs.length) pairs.push({ids: [], w: 1});
  pairs[to].ids.splice(Math.max(0, Math.min(at, pairs[to].ids.length)), 0, id);
  const kept = pairs.filter(c => c.ids.length);
  const moved = JSON.stringify(kept.map(c => c.ids)) !== JSON.stringify(boardLayout.columns);
  if (!moved) return false;
  applyLayout({columns: kept.map(c => c.ids), widths: kept.map(c => c.w), heights: boardLayout.heights});
  saveLayoutSoon();
  return true;
}

const placeOf = id => { const c = boardLayout.columns.findIndex(ids => ids.includes(id)); return {col: c, at: boardLayout.columns[c].indexOf(id)}; };

function panelTools(panel) {
  const id = panel.dataset.panel, name = panel.dataset.title;
  const go = (label, title, fn) => el("button", {type: "button", title, "aria-label": `${title}: ${name}`, onclick: e => { fn(); const b = panelNamed(id) && panelNamed(id).querySelector(`[data-go="${label}"]`); if (b) b.focus(); }, "data-go": label}, label);
  const grip = el("button", {type: "button", class: "grip", draggable: "true", title: `Drag ${name} to another place`, "aria-label": `Drag ${name}; or use its arrow buttons`, tabindex: "-1"}, "⠿");
  grip.addEventListener("dragstart", e => { draggedPanel = id; e.dataTransfer.setData("text/plain", id); e.dataTransfer.effectAllowed = "move"; panel.classList.add("dragging"); });
  grip.addEventListener("dragend", () => { draggedPanel = null; panel.classList.remove("dragging"); clearDrop(); });
  return el("div", {class: "panel-tools"}, grip,
    go("▲", "Move up", () => { const p = placeOf(id); movePanel(id, p.col, p.at - 1); }),
    go("▼", "Move down", () => { const p = placeOf(id); movePanel(id, p.col, p.at + 1); }),
    go("◀", "Move to the column on the left", () => { const p = placeOf(id); movePanel(id, p.col - 1, p.at); }),
    go("▶", "Move to the column on the right", () => { const p = placeOf(id); if (p.col + 1 < boardLayout.columns.length || boardLayout.columns[p.col].length > 1) movePanel(id, p.col + 1, p.at); }));
}

function clearDrop() {
  for (const n of document.querySelectorAll(".drop-line")) n.remove();
  for (const n of document.querySelectorAll(".col.drop-target")) n.classList.remove("drop-target");
}

function dropPlace(col, y) {
  const panels = [...col.querySelectorAll(":scope > .panel")].filter(p => p.dataset.panel !== draggedPanel);
  const at = panels.findIndex(p => { const r = p.getBoundingClientRect(); return y < r.top + r.height / 2; });
  return {at: at < 0 ? panels.length : at, before: at < 0 ? null : panels[at]};
}

function initLayout() {
  const board = document.getElementById("board");
  for (const panel of board.querySelectorAll(".panel")) {
    const h2 = panel.querySelector(":scope > h2");
    if (h2 && !h2.querySelector(".panel-tools")) h2.append(panelTools(panel));
  }
  board.addEventListener("dragover", e => {
    const col = e.target.closest && e.target.closest("[data-col]");
    if (!draggedPanel || !col) return;
    e.preventDefault();
    clearDrop();
    col.classList.add("drop-target");
    const {before} = dropPlace(col, e.clientY);
    const line = el("div", {class: "drop-line"});
    if (before) col.insertBefore(line, before); else col.append(line);
  });
  board.addEventListener("drop", e => {
    const col = e.target.closest && e.target.closest("[data-col]");
    if (!draggedPanel || !col) return;
    e.preventDefault();
    const at = dropPlace(col, e.clientY).at, to = [...board.querySelectorAll(":scope > [data-col]")].indexOf(col), id = draggedPanel;
    clearDrop();
    movePanel(id, to, at);
  });
  const observer = new ResizeObserver(entries => {
    if (!boardLayout) return;
    let changed = false;
    for (const entry of entries) {
      const panel = entry.target, id = panel.dataset.panel;
      if (!panel.style.height) continue;
      const px = Math.round(panel.getBoundingClientRect().height);
      if (Math.abs((boardLayout.heights[id] || 0) - px) > 1) { boardLayout.heights[id] = px; changed = true; }
    }
    if (changed) saveLayoutSoon();
  });
  for (const panel of board.querySelectorAll(".panel")) observer.observe(panel);
  document.getElementById("layout-reset").addEventListener("click", async () => {
    try { applyLayout((await api("/api/layout/reset", "POST", {})).layout); notice("The layout is back to the default."); }
    catch (err) { notice("The layout could not be reset: " + err.message, true); }
  });
  boardLayout = layoutFromDom();
  api("/api/layout").then(out => applyLayout(out.layout)).catch(() => {});      // the page is usable in its first layout meanwhile
}

function start() {
  const fromHash = location.hash.slice(1);
  if (fromHash) {
    localStorage.setItem(TOKEN_KEY, fromHash);
    history.replaceState(null, "", location.pathname + location.search);   // keep ?task=
  }
  token = localStorage.getItem(TOKEN_KEY);
  document.getElementById("drawer-close").addEventListener("click", closeDrawer);
  document.getElementById("drawer-reload").addEventListener("click", () => reloadDrawer(true));   // Reload skips caches
  document.getElementById("settings-open").addEventListener("click", openSettings);
  document.getElementById("setup-open").addEventListener("click", openSetup);
  setInterval(tick, 1000);
  document.getElementById("ask-form").addEventListener("submit", e => {
    e.preventDefault();
    const input = document.getElementById("ask-input");
    if (input.value.trim()) { ask(input.value.trim(), false); input.value = ""; }
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
  // A rotated token: opening the new URL in the same tab changes only the hash.
  window.addEventListener("hashchange", () => {
    if (location.hash.length > 1) { localStorage.setItem(TOKEN_KEY, location.hash.slice(1)); location.replace(location.pathname + location.search); }
  });
  if (!token) {
    setStatus("no token: open the URL that switchyard serve printed", "down");
    return;
  }
  window.addEventListener("popstate", syncTaskView);
  syncTaskView();
  initLayout();
  setInterval(render, 15000);      // keep ages current between events
  stream();
}

start();
