// The Designs panel and the design drawer: the review, the owner's buttons and the flow graph of a design's pieces.
import {api} from "./api.js";
import {el, empty, fold, row} from "./dom.js";
import {openDrawer} from "./drawer.js";
import {act, notice} from "./notice.js";
import {capsText, openRun} from "./runs.js";
import {totalText} from "./runmodel.js";
import {show, state} from "./state.js";
import {designFinished, designPrOpen, designPrText, piecesByDependency} from "./taskmodel.js";

const FLOW_STATE = {designing: "designing", awaiting_owner: "waits for your review", revising: "revising", approved: "approved",
                    implementing: "implementing", rework: "needs rework", ready: "ready", stopped: "stopped", failed: "failed"};

export function renderFlows(st) {
  const flows = (st.workflows || []).filter(w => show(w.project));
  const sig = JSON.stringify(flows.map(w => [w.id, w.state, w.revisions, w.key, w.title, w.design_pr, designPrOpen(st, w), designFinished(st, w), (w.children || []).filter(c => !c.dropped).length]));
  const box = document.getElementById("flows");
  document.getElementById("n-flows").textContent = flows.filter(w => !w.ended_at).length;
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  const designRow = w => row(null,
    el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openWorkflow(w.id); }}, [w.project, w.key ? ` ${w.key} ${w.title || ""}`.trimEnd() : ` ${w.task_ref} (${w.kind})`].join("")),
    [el("span", {class: w.state === "failed" ? "bad" : ""}, FLOW_STATE[w.state] || w.state), w.revisions ? `${w.revisions} revisions` : null,
     (w.children || []).filter(c => !c.dropped).length ? `${w.children.filter(c => !c.dropped).length} pieces` : null, designPrText(st, w)]);
  const listed = flows.filter(w => !designFinished(st, w)), finished = flows.filter(w => designFinished(st, w));
  box.replaceChildren(...(listed.length ? listed.map(designRow) : [empty(finished.length ? "No design in progress." : "No design started.")]),
    ...(finished.length ? [fold("finished-designs", finished.length + " finished", finished.map(designRow))] : []));
}

export function openWorkflow(id) {
  openDrawer("Design", async () => workflowNodes(await api("/api/workflows/" + encodeURIComponent(id))));
  state.flowOpen = {id};
}

// While a design is open in the drawer it is fetched again when its state or revision count changes (a revision finishing shows its buttons).
export async function refreshWorkflow() {
  const open = state.flowOpen;
  if (!open) return;
  const seq = state.drawerSeq;
  try {
    const nodes = workflowNodes(await api("/api/workflows/" + encodeURIComponent(open.id)));
    if (state.flowOpen === open && seq === state.drawerSeq) {
      const body = document.getElementById("drawer-body");
      const answer = /** @type {HTMLTextAreaElement | null} */ (body.querySelector(".answer textarea"));
      const typed = answer ? answer.value : "";
      body.replaceChildren(...nodes.filter(n => n != null && n !== false));
      const box = /** @type {HTMLTextAreaElement | null} */ (body.querySelector(".answer textarea"));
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
  /** @type {any[]} */
  const nodes = [el("div", {class: "meta"}, ...[d.project, d.task_ref, d.kind, FLOW_STATE[d.state] || d.state, `${d.revisions}/${d.max_revisions} revisions`,
    designPrText(state.snapshot, d)].filter(Boolean).map(m => el("span", null, m)))];
  if (totalText(d.figures)) nodes.push(el("p", {class: "muted"}, "All its runs: " + totalText(d.figures)));          // the design's and its pieces' runs together (SWYD-36)
  for (const problem of doc.problems || []) nodes.push(el("div", {class: "err"}, problem));
  if (d.graph && d.graph.nodes.length) nodes.push(el("div", {class: "flowwrap"}, flowGraph(d.graph)));
  // The runs of the graph that are working now, with the live fields of the Running panel (SWYD-35): the stage, its time and turns against the caps, the tool in use, the last output.
  const live = ((state.snapshot && state.snapshot.runs) || []).filter(r => r.status === "running" && d.graph && d.graph.nodes.some(n => n.run_id === r.id));
  for (const r of live) nodes.push(el("p", {class: "muted"}, `${r.key || r.id.slice(0, 8)}: `, el("span", {"data-run-id": r.id}, capsText(r))));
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
    const mine = (state.snapshot && state.snapshot.workflows || []).find(w => w.id === d.id);          // the same design as the page's state has it: its pieces' merge state is there
    const status = new Map(mine ? piecesByDependency(state.snapshot, mine).map(p => [p.child.plan_id, p]) : []);
    const ordered = mine ? [...piecesByDependency(state.snapshot, mine).map(p => byId[p.child.plan_id]).filter(Boolean)] : d.children;       // by what each depends on
    nodes.push(el("h3", null, "Children, by what they depend on", el("span", null, d.children.length)), ...ordered.map(c => {
      const run = latest(c.plan_id);
      const after = c.depends_on.map(id => (byId[id] || {}).task_key || id);
      const blocker = status.get(c.plan_id);
      return el("div", {class: "event"}, el("b", null, `${c.plan_id} ${c.task_key || "(not created)"}`), after.length ? ` after ${after.join(", ")}` : "", " ",
        el("span", {class: "muted"}, c.dropped_at ? "dropped" : run ? (run.ended_at ? run.outcome : "running") : "not run"), " ",
        blocker && !c.dropped_at ? el("span", {class: blocker.ready ? "good" : "muted"}, "· " + blocker.text) : null, " ",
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
