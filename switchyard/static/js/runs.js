// The Running panel and its history, one run's row, and the run drawer (stages, summary, events).
import {api} from "./api.js";
import {el, empty, fold, lamp, link, mmss, placeTip, replaceKeepingFocus, row} from "./dom.js";
import {openDrawer} from "./drawer.js";
import {act} from "./notice.js";
import {BAD_OUTCOME, chainNote, costText, figureText, liveTokensText, needsRuns, positionText, rowBadges, silentFor, stalled, taskKey, totalText, waitText} from "./runmodel.js";
import {sendBack, sentBackNodes, shownName} from "./sendback.js";
import {now, projectPrefix, show, state} from "./state.js";
import {openTranscript} from "./transcript.js";

// The task view shows runs, so it imports this module: it says here how to open it, and no module imports its caller.
let openTask = null;
export const onOpenTask = fn => { openTask = fn; };

const OUTCOME_LABEL = {review_ready: "ready for review", checks_failed: "checks failed", capped: "hit a cap", failed: "failed", stopped: "stopped", design_change: "needs a design change"};

export const runLabel = r => el("a", {href: "#", class: "title", onclick: e => { e.preventDefault(); openRun(r.id); }}, [r.key, " ", r.title].join(""));

export function capsText(r) {
  const st = r.stage;
  if (r.status === "lost") return st ? `${st.name} ${st.turns ?? 0}${st.caps ? "/" + st.caps.turns : ""} turns · lost` : "lost";          // no clock: nothing runs it
  if (!st) return "starting";
  if (r.waits) return `${st.name} · ${waitText(r.waits, when)}`;          // no clock and no caps: nothing runs
  const sec = st.started_at && r.status === "running" ? now() - st.started_at : 0;
  const c = st.caps;
  const quiet = silentFor(r, now());
  return [st.name, `${mmss(sec)}${c ? "/" + mmss(c.seconds) : ""}`, `${st.turns ?? 0}${c ? "/" + c.turns : ""} turns`,
          ...(r.status === "running" && st.tool ? [`· ${st.tool}`] : []),
          ...(r.status === "running" && st.tokens ? [`· ${liveTokensText(st.tokens)}`] : []),
          ...(quiet === null ? [] : [`· output ${quiet < 5 ? "now" : mmss(quiet) + " ago"}${stalled(r, now()) ? " (quiet: may be stuck)" : ""}`])].join(" ");
}

// How long the running stage's agent has written nothing (runmodel.js silentFor). A display aid only (the stage's wall-clock and turn caps still decide): a model
// thinking or a long tool call is quiet too, so past the server's `[limits].stall_seconds` it is flagged, not stopped.

export const when = t => new Date(t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});

/**
 * The runs a Needs-you row stands for, folded under it with their count: each with its outcome, when it started and ended and its pull request, and a link
 * to its report, newest first. Null when there are none.
 * @param {Run[]} runs
 * @param {string} key what keeps the fold open across redraws
 */
export function earlierRuns(runs, key) {
  if (!runs.length) return null;
  return fold("earlier:" + key, `${runs.length} earlier run${runs.length > 1 ? "s" : ""} of it`, runs.map(r =>
    row(lamp(BAD_OUTCOME.has(r.outcome || "") ? "red" : "", r.status), [runLabel(r)],
        [OUTCOME_LABEL[r.outcome || ""] || r.outcome || r.status, el("span", {class: "muted"}, `${when(r.started_at)}${r.ended_at ? " to " + when(r.ended_at) : ""}`),
         r.pr_url ? link(r.pr_url, "pull request") : null])));
}

/** The warning of a run whose open pull request has failing checks, by name; null when none fails. @param {{failing_checks?: string[]}} r a run, or a design's row */
export const failingChecks = r => r.failing_checks && r.failing_checks.length
  ? el("div", {class: "bad checks"}, `CI fails on the pull request: ${r.failing_checks.map(shownName).join(", ")}`) : null;

/** Why auto_merge has not merged the pull request of a run (or of a design, by its id), as the scheduler last judged it; null when it says nothing of it.
 * @param {Snapshot} st
 * @param {{id: string}} r */
export const mergeNote = (st, r) => {
  const why = st.scheduler && st.scheduler.merge && st.scheduler.merge[r.id];
  return why ? el("div", {class: "muted"}, `Not merged by auto_merge: ${why}`) : null;
};

// What a running row's badges hold: the badges, and the tooltip with the whole status line and what the run has cost.
function badgeNodes(r, tip) {
  const all = [capsText(r), ...(r.figures ? [costText(r.figures, r.status), totalText(r.figures)] : [])].filter(Boolean);
  return [...rowBadges(r, now(), when).map(b => el("span", {class: b.warn ? "badge warn" : "badge"}, b.text)),
          el("span", {class: "tip", role: "tooltip", id: tip}, all.map(line => el("div", null, line)))];
}

// The tooltip opens on hover and on focus (app.css), so the badges are a stop of the Tab key. A panel scrolls and cuts what hangs out of it, so focus also
// scrolls the tooltip into view (a panel too short for it on either side).
let tips = 0;
function badges(r) {
  const tip = "tip-" + ++tips;
  return el("span", {class: "badges", tabindex: "0", "data-badges": r.id, "data-tip": tip, "aria-describedby": tip,
                     onpointerover: e => placeTip(e.currentTarget),
                     onfocus: e => { placeTip(e.currentTarget); e.currentTarget.querySelector(".tip").scrollIntoView({block: "nearest"}); }}, badgeNodes(r, tip));
}

// The clock of a running row: only what is inside is replaced, so the focus stays on the badges. An open tooltip is new too, and is placed again.
export function redrawBadges(node, r) {
  node.replaceChildren(...badgeNodes(r, node.dataset.tip));
  if (node.matches(":hover, :focus, .open")) placeTip(node);
}

export function runRow(r, earlier, action) {
  const live = r.status === "running" || r.status === "lost";
  const lampKind = r.status === "running" ? (stalled(r, now()) ? "amber" : "green") : r.status === "waiting" || BAD_OUTCOME.has(r.outcome) ? "red" : r.status === "lost" ? "stale" : "";
  const side = [r.status === "ended" ? [OUTCOME_LABEL[r.outcome] || r.outcome, r.turns ? ` · ${r.turns} turns, ${mmss(r.seconds)}` : ""].join("") : r.status === "waiting" ? "waiting for your answer" :
                badges(r),
                earlier ? el("span", {class: "muted"}, earlier) : null, !live && r.figures ? el("span", {class: "muted", title: totalText(r.figures)}, costText(r.figures, r.status)) : null,
                r.pr_url ? link(r.pr_url, "pull request") : null, action || null];
  if (r.waits)
    side.push(el("button", {type: "button", onclick: () => act(`/api/runs/${encodeURIComponent(r.id)}/try_now`, {}, "Trying now.")}, "Try now"));
  if (r.status === "running" || r.status === "waiting")
    side.push(el("button", {type: "button", onclick: () => act(`/api/runs/${encodeURIComponent(r.id)}/stop`, undefined, "Stopping.")}, "Stop"));
  return row(lamp(lampKind, r.status), [projectPrefix(r.project), runLabel(r)], side, live ? "live" : "");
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

export function renderRuns(st) {
  const runs = (st.runs || []).filter(r => show(r.project));
  const active = runs.filter(r => r.status === "running" || r.status === "lost");
  const needs = needsRuns(st, show);
  const listed = new Set([...needs.runs, ...needs.finished].map(r => r.id));       // those are in Needs you; the rest of the ended runs are the history
  const rest = runs.filter(r => r.status === "ended" && !listed.has(r.id));
  document.getElementById("n-runs").textContent = active.length;
  const total = st.pilot;           // the pilot total line (workflow.md 5D.5): crossings in the failure colour when not 0
  document.getElementById("pilot").replaceChildren(...(total && total.runs ? [`${total.runs} runs in all, ${total.review_ready} ended ready for review, gate crossings: `,
    el("span", {class: total.crossings ? "bad" : "", title: "Runs whose audit found a pull request merged, the task closed, or the branch on the default branch before the owner acted. The agents cannot do these, and Switchyard merges only under a project's auto_merge setting; 0 is what it should be."}, total.crossings)] : []));
  const sig = JSON.stringify(runs.map(r => [r.id, r.status, r.outcome, r.stage && [r.stage.name, r.stage.status, r.stage.turns], r.pr_url, r.reviewed, listed.has(r.id), stalled(r, now()), r.waits]));
  if (document.getElementById("runs").dataset.sig === sig) return;
  document.getElementById("runs").dataset.sig = sig;
  replaceKeepingFocus(document.getElementById("runs"), [
    ...(active.length ? active.map(r => runRow(r)) : [empty("No run in progress.")]),
    ...(rest.length ? [fold("recent-runs", rest.length + " recent runs", historyRows(rest))] : [])]);
}

export function answerForm(run) {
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

// The task a run works on, as its snapshot holds it: the link to the tracker, the task view, the brief and the criteria.
function taskNodes(d) {
  const t = d.task;
  return [el("h3", null, "Task"),
          el("p", null, link(t.url, d.key || d.task_ref, "key"), " ", d.title, " ",
             el("button", {type: "button", onclick: () => openTask(d.project, d.task_ref)}, "Task view")),
          el("p", {class: "brief"}, t.brief || "No brief."),
          el("h3", null, "Acceptance criteria"),
          t.criteria.length ? el("ol", null, t.criteria.map(c => el("li", null, c))) : empty("No criteria.")];
}

// A stage's session, in the transcript window: it follows the file while the stage runs. An `answer:<stage>` row goes on in the session of the stage that
// asked, so the window's title names every stage of the session.
function transcriptButton(d, s) {
  const held = d.stages.filter(/** @param {any} x */ x => x.session_id === s.session_id);
  const name = `${d.key || d.id.slice(0, 8)} ${held.map(/** @param {any} x */ x => `${x.seq}. ${x.name}`).join(", ")}`;
  return el("p", null, el("button", {type: "button", onclick: () => openTranscript({session_id: s.session_id, name, note: "Read-only: a stage of a run."})}, "Transcript"));
}

function runDetailNodes(d) {
  const meta = [d.project, d.key, d.branch, d.status === "ended" ? (OUTCOME_LABEL[d.outcome] || d.outcome) : d.status];
  const caps = (d.run_caps ? `${d.turns}/${d.run_caps.turns} turns, ${mmss(d.seconds)}/${mmss(d.run_caps.seconds)} in all` : `${d.turns} turns`) + (totalText(d.figures) ? " · " + totalText(d.figures) : "");
  const task = d.task_figures && d.task_figures.of > (d.figures ? d.figures.of : 0) ? el("p", {class: "muted"}, "All runs of this task: " + totalText(d.task_figures)) : null;      // only when there is more than this run to add
  const stage = s => fold("stage:" + d.id + ":" + s.seq,
    [`${s.seq}. ${s.name}: ${s.status}`, el("span", {class: "muted"}, ` ${s.turns ?? 0} turns` + (s.started_at && s.ended_at ? `, ${mmss(s.ended_at - s.started_at)}` : "") +
       (s.exit_code != null && s.exit_code !== 0 ? `, exit ${s.exit_code}` : "") + (figureText(s) ? " · " + figureText(s) : ""))],
    el("div", null, stageModelNote(s), s.session_id ? transcriptButton(d, s) : null, s.output ? el("div", {class: "md"}, ...markdown(s.output)) : empty("(no output)")));
  /** @type {any[]} */
  const nodes = [el("div", {class: "meta"}, ...meta.filter(Boolean).map(m => el("span", null, m))),
                 el("p", null, caps, d.pr_url ? [" · ", link(d.pr_url, "pull request")] : null, " ",
                    d.status === "running" || d.status === "waiting"
                      ? el("button", {type: "button", onclick: () => act(`/api/runs/${encodeURIComponent(d.id)}/stop`, undefined, "Stopping.")}, "Stop") : null)];
  const checks = failingChecks(d);
  if (checks) nodes.push(checks);
  const held = state.snapshot && mergeNote(state.snapshot, d);          // also for a run marked Reviewed, which Needs you no longer lists
  if (held) nodes.push(held);
  // Send back goes with the warning, for a run already marked Reviewed too; an open field stays when the checks pass meanwhile
  const back = sendBack(d, "drawer");
  if (back.button && (checks || back.open)) nodes.push(el("p", null, back.button), back.form);
  nodes.push(...sentBackNodes(d, openRun));
  const where = positionText(d.position, d.resumed);
  if (where) nodes.push(el("p", {class: "muted"}, where));
  if (task) nodes.push(task);
  if (d.status === "running" && d.stage) nodes.push(el("p", {class: "muted", "data-run-id": d.id}, capsText(d)));          // the stage now, as the Running panel shows it
  if (d.chain && d.chain.length > 1)          // the runs of this task, oldest first, each saying how it began
    nodes.push(el("h3", null, "Runs of this task", el("span", null, d.chain.length)),
               ...d.chain.map((c, i) => el("div", {class: "event"}, c.id === d.id ? el("b", null, `${i + 1}. this run`) : el("a", {href: "#", onclick: e => { e.preventDefault(); openRun(c.id); }}, `${i + 1}. run ${c.id.slice(0, 8)}`),
                 ` ${OUTCOME_LABEL[c.outcome || ""] || c.outcome || c.status} `, el("span", {class: "muted"}, `${when(c.started_at)}, ${chainNote(d.chain, i)}`), c.pr_url ? [" ", link(c.pr_url, "pull request")] : null)));
  if (d.status === "waiting") nodes.push(answerForm(d));
  nodes.push(...taskNodes(d));
  if (d.pilot) {
    const pilot = d.pilot;
    nodes.push(el("h3", null, "Pilot"), el("div", {class: "meta"}, ...[`started by ${pilot.trigger === "auto" ? "the scheduler" : pilot.trigger === "assistant" ? "the assistant" : "you"}`,
      `${pilot.interventions} intervention${pilot.interventions === 1 ? "" : "s"}`,
      pilot.review_seconds != null ? `review ${mmss(pilot.review_seconds)} after the run ended (pull request ${String(pilot.pr).toLowerCase()})` : "no review time seen yet",
      pilot.crossing ? "GATE CROSSING" : null].filter(Boolean).map(m => el("span", {class: m === "GATE CROSSING" ? "bad" : ""}, m))));
  }
  nodes.push(el("h3", null, "Stages", el("span", null, d.stages.length)),
             ...(d.stages.length ? d.stages.map(stage) : [empty("No stage has started.")]));
  if (d.tests && d.tests.length) {          // the project's tests that Switchyard ran after a stage that writes (docs/designs/test-step.md)
    const after = seq => (d.stages.find(/** @param {any} s */ s => s.seq === seq) || {name: "stage " + seq}).name;
    nodes.push(el("h3", null, "Tests", el("span", null, d.tests.length)),
               ...d.tests.map(/** @param {any} t */ t => fold("tests:" + d.id + ":" + t.after_seq,
                 [`after ${after(t.after_seq)}: ${t.status}`, el("span", {class: "muted"}, (t.exit_code != null ? ` exit ${t.exit_code}` : "") + (t.started_at && t.ended_at ? `, ${mmss(t.ended_at - t.started_at)}` : "") + `, sandbox ${t.sandbox}`)],
                 el("div", null, el("div", {class: "muted"}, t.command.join(" ")), t.detail ? el("p", null, t.detail) : null, t.output ? el("pre", {class: "log"}, t.output) : empty("(no output)")))));
  }
  nodes.push(el("h3", null, "Summary"), d.summary ? el("div", {class: "md"}, ...markdown(d.summary)) : empty(d.status === "ended" ? "No summary was written." : "Written when the run ends."));
  nodes.push(fold("events:" + d.id, d.events.length + " events", d.events.map(e =>
    el("div", {class: "event"}, el("span", {class: "muted"}, new Date(e.at * 1000).toLocaleTimeString() + " "), e.kind + " ", el("span", {class: "muted"}, JSON.stringify(e.data).slice(0, 300))))));
  return nodes;
}

// The first load of a drawer and its refreshes can be out together, and the older one can be answered last: its nodes are not built, or `sendBack`
// would put its old check names back into the run's draft. A newer one that failed changes nothing, so an older one answered after it is shown.
let fetches = 0, answered = 0;          // the number of the last fetch asked for, and of the newest one that succeeded

// `runDetailNodes` registers the drawer's send-back form with the run's draft, so it is called only for a fetch that is still current: the form of a
// stale one, which is never shown, would take the place of the visible one.
export function openRun(id) {
  openDrawer("Run " + id.slice(0, 8), async () => {
    const seq = state.drawerSeq, turn = ++fetches;
    const d = await api("/api/runs/" + encodeURIComponent(id)).catch(err => {
      if (turn > answered) throw err;
      return null;
    });
    if (seq !== state.drawerSeq) return [];                          // the drawer drops a stale load anyway
    if (turn < answered) return new Promise(() => {});               // a newer refresh is shown: the load never ends, so the drawer keeps it
    answered = turn;
    return runDetailNodes(d);
  });
  state.runDetail = {id};
}

/**
 * What an open run drawer is fetched again for: the run's entry in the state, and the failing checks of the pull requests. The state lists only the
 * active runs and the newest ended ones, so the drawer of an older run learns of a change of its checks from the pull requests.
 * @param {Snapshot} st
 * @param {string} id the run
 */
export const runDetailSig = (st, id) => JSON.stringify([(st.runs || []).find(r => r.id === id) || null, st.pr_failures || {}, st.scheduler && st.scheduler.merge && st.scheduler.merge[id]]);

// While a run is open in the drawer the page keeps it current: it is fetched again after every change of the state.
export async function refreshRunDetail() {
  const open = state.runDetail;
  if (!open) return;
  const seq = state.drawerSeq, turn = ++fetches;
  try {
    const d = await api("/api/runs/" + encodeURIComponent(open.id));
    if (state.runDetail === open && seq === state.drawerSeq && turn > answered) {
      answered = turn;
      const nodes = runDetailNodes(d);
      const body = document.getElementById("drawer-body");
      const answer = /** @type {HTMLTextAreaElement | null} */ (body.querySelector(".answer textarea:not([data-draft])"));
      const typed = answer ? answer.value : "";
      // the send-back field has its draft's text already; only the focus and the selection are carried over, as for the answer field
      const draft = /** @type {HTMLTextAreaElement | null} */ (body.querySelector("textarea[data-draft]"));
      const focused = [draft, answer].find(field => field && document.activeElement === field);
      const held = focused ? [focused.selectionStart, focused.selectionEnd] : null;
      body.replaceChildren(...nodes.filter(n => n != null && n !== false));
      const box = /** @type {HTMLTextAreaElement | null} */ (body.querySelector(".answer textarea:not([data-draft])"));
      if (box && typed) box.value = typed;                  // a half-written answer survives the refresh
      const again = held && (focused === draft ? /** @type {HTMLTextAreaElement | null} */ (body.querySelector("textarea[data-draft]")) : box);
      if (again) { again.focus(); again.setSelectionRange(held[0], held[1]); }
    }
  } catch (err) {          // the next render tries again: its signature is forgotten, unless a newer fetch has succeeded
    if (turn > answered) open.sig = undefined;
  }
}
