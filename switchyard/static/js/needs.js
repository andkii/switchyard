// The Needs you panel: pending actions, runs that wait for an answer, finished runs, designs that wait, proposed follow-up work, sessions that are blocked.
import {openWorkflow} from "./designs.js";
import {el, empty, fold, lamp, link, row} from "./dom.js";
import {errorLines} from "./events.js";
import {act, notice} from "./notice.js";
import {needsOwner, needsRuns} from "./runmodel.js";
import {answerForm, earlierRuns, failingChecks, mergeNote, openRun, runLabel, runRow} from "./runs.js";
import {keepProposal, sendBack} from "./sendback.js";
import {needsYou, notRunning, sessionRow, sessionsShown} from "./sessions.js";
import {now, projectPrefix, show, state} from "./state.js";

export function renderNeeds(st) {
  const sessions = sessionsShown(st);
  const needs = sessions.filter(needsYou);
  const stale = sessions.filter(notRunning);
  const pending = (st.pending || []).filter(p => p.expires_at > now());
  const {runs, finished, newest} = needsRuns(st, show);
  const designs = (st.workflows || []).filter(w => show(w.project) && needsOwner(w, st.workflows));      // a failed one has ended, and still waits for Retry
  const proposed = proposalGroups(st);
  const total = pending.length + runs.length + designs.length + finished.length + proposed.length + needs.length + st.events.count;     // errors belong to no project: the filter does not hide them
  document.getElementById("n-needs").textContent = total;
  const box = document.getElementById("needs");
  const sig = JSON.stringify([pending.map(p => [p.id, p.summary]), runs, designs.map(w => [w.id, w.project, w.state, w.revisions, w.design_pr, w.key, w.title, designFailing(st, w)]), finished.map(r => [r.id, r.pr_url, r.send_back, r.failing_checks]), st.scheduler && st.scheduler.merge, proposed, needs, stale.map(s => s.id), st.events.count, st.events.events.map(e => e.id)]);
  if (box.dataset.sig === sig) return;                 // nothing in it changed: leave it, so a click or a half-typed answer is not lost
  box.dataset.sig = sig;
  const typed = new Map([.../** @type {NodeListOf<HTMLTextAreaElement>} */ (box.querySelectorAll(".answer textarea"))].map(t => [t.dataset.run, {v: t.value, focus: document.activeElement === t,
                                                                                               from: t.selectionStart, to: t.selectionEnd}]));
  const edited = new Map([.../** @type {NodeListOf<HTMLInputElement>} */ (box.querySelectorAll(".proposal [data-field]"))].map(f => [f.dataset.field, {v: f.value, focus: document.activeElement === f,
                                                                                                         from: f.selectionStart, to: f.selectionEnd}]));
  box.replaceChildren(
    ...pending.map(pendingCard),
    ...runs.map(endedOrWaitingRow(st, newest)),
    ...designs.map(w => el("div", null, workflowRow(w), failingChecks({failing_checks: designFailing(st, w)}), mergeNote(st, w))),
    ...finished.map(r => {
      const back = sendBack(r);
      return el("div", null, finishedRow(r, back.button), failingChecks(r), mergeNote(st, r), back.form, earlierRuns(newest.earlier(r), r.id));
    }),
    ...proposed.map(proposalCard),
    ...(needs.length ? needs.map(sessionRow) : total ? [] : [empty("Nothing is waiting for you.")]),
    ...errorLines(st),                                   // last: a burst of failures must not push a waiting run off the screen
    ...(stale.length ? [fold("not-running", stale.length + " not running", stale.map(sessionRow))] : []));
  for (const t of /** @type {NodeListOf<HTMLTextAreaElement>} */ (box.querySelectorAll(".answer textarea"))) {
    const k = typed.get(t.dataset.run);
    if (!k) continue;
    if (t.dataset.draft === undefined) t.value = k.v;      // a send-back field has its draft's text already, which may be newer (failing checks)
    if (k.focus) { t.focus(); t.setSelectionRange(k.from, k.to); }
  }
  for (const f of /** @type {NodeListOf<HTMLInputElement>} */ (box.querySelectorAll(".proposal [data-field]"))) {         // half-edited proposals survive a redraw
    const k = edited.get(f.dataset.field);
    if (!k || f.disabled) continue;
    f.value = k.v;
    if (k.focus) { f.focus(); if (f.setSelectionRange && k.from != null) f.setSelectionRange(k.from, k.to); }
  }
}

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
  const kinds = (state.snapshot && state.snapshot.kinds && state.snapshot.kinds.length) ? state.snapshot.kinds : [p.kind];
  const kind = el("select", {"aria-label": "Kind"}, ...kinds.map(k => el("option", {value: k, selected: k === p.kind}, k)));
  for (const [name, f] of /** @type {[string, HTMLElement][]} */ ([["title", title], ["kind", kind]])) f.dataset.field = `${p.id}:${name}`;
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

// The names of the failing checks of a design's pull request. The design's row stands for its runs (`ownedByDesign`), so it carries their warning; it is
// read from the pull requests, because the state lists only the newest ended runs. From `pr_failures`, which a failed read does not change.
function designFailing(st, w) {
  return ((st.pr_failures || {})[w.project] || {})[w.design_pr] || [];
}

function workflowRow(w) {
  const bad = w.state !== "awaiting_owner";
  const name = [w.key, w.title].filter(Boolean).join(" ") || w.task_ref;
  return row(lamp(bad ? "red" : "green", bad ? w.state : "waits for your review"), [projectPrefix(w.project), el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openWorkflow(w.id); }}, name)],
             [{awaiting_owner: "design: review", failed: "design failed", rework: "design: rework"}[w.state] || w.state, w.revisions ? `rev ${w.revisions}` : null, w.design_pr ? `PR #${w.design_pr}` : null,
              el("button", {type: "button", title: "Open the design: its runs, reviews and the buttons to approve or ask for changes", onclick: () => openWorkflow(w.id)}, "Open")]);
}

// A run in Needs you that waits for an answer (the field is under its row) or ended badly (Reviewed, and Send back when it can be sent back).
const endedOrWaitingRow = (st, newest) => r => {
  const back = sendBack(r);          // nothing for a run that has not ended: the server offers none
  const actions = r.status === "ended" ? el("span", {class: "pending-act"}, reviewedButton(r), back.button) : null;
  const main = runRow(r, undefined, actions);
  if (back.button) main.className += " acts";          // three buttons do not fit beside the title
  return el("div", null, main, failingChecks(r), mergeNote(st, r), r.status === "waiting" ? answerForm(r) : null, back.form, earlierRuns(newest.earlier(r), r.id));
};

function finishedRow(r, sendBackButton) {
  return row(lamp("green", "finished"), [projectPrefix(r.project), runLabel(r)],
             ["finished, ready for your review", r.pr_url ? link(r.pr_url, "pull request") : null,
              el("button", {type: "button", title: "Open the run's report", onclick: () => openRun(r.id)}, "Open"),
              reviewedButton(r), sendBackButton], sendBackButton ? "acts" : "");
}

function reviewedButton(r) {
  return el("button", {type: "button", title: "Done reading it: take this off the list",
                       onclick: () => act(`/api/runs/${encodeURIComponent(r.id)}/reviewed`, {}, "Marked as reviewed.")}, "Reviewed");
}

export const expiry = p => { const left = Math.max(0, Math.round(p.expires_at - now())); return `expires in ${Math.floor(left / 60)}m${String(left % 60).padStart(2, "0")}s; nothing happens until you confirm`; };

function pendingCard(p) {
  const once = how => async e => {                      // one press: the action is spent whatever comes of it
    for (const b of e.target.parentNode.querySelectorAll("button")) b.disabled = true;
    const out = await act(`/api/pending/${encodeURIComponent(p.id)}/${how}`, undefined, how === "confirm" ? "Confirmed." : "Cancelled.", err => {
      const back = err.body && err.body.proposed;       // a refused send-back: its text goes to the run's field, so that it is not lost with the card
      if (back) keepProposal(back.run, back.text, err.message, err.body.changes);
    });
    if (out && out.children_error) notice(out.children_error, true);     // approved, but some children are missing: say why
    if (out && out.saved)                                                // a settings card: say what the Settings drawer says of a save
      notice("Saved." + (out.restart_pending ? " Restart to apply." : "") +
             (out.selftest_needed ? " The selftest marker is not current for these settings: run `switchyard selftest` before the next run." : ""), out.selftest_needed);
  };
  return el("div", {class: "pending"},
            el("div", null, el("b", null, "A model proposed:")),
            el("div", {class: "pending-text"}, p.summary),
            el("div", {class: "pending-act"},
               el("button", {type: "button", onclick: once("confirm")}, "Confirm"),
               el("button", {type: "button", onclick: once("cancel")}, "Cancel"),
               el("span", {class: "muted", "data-pending-id": p.id}, expiry(p))));
}
