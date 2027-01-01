// The assistants (assistant.md section 8): open a project's or the general one in the session terminal, see which there are, stop one.
import {api} from "./api.js";
import {OTHER} from "./constants.js";
import {ago, el, empty, lamp, row} from "./dom.js";
import {now, show, state} from "./state.js";
import {closeTerminal, hasTrustTerminal, openTerminal, openTrustTerminal, stopsWith} from "./windows.js";

const NAME = "switchyard-assistant";      // every assistant's session name starts with it (agents/assistant.py)

let list = [];                  // GET /api/assistants, as last read
let listError = "";             // why the last read failed
let listed = false;             // a read has succeeded, so an empty list means none
let unconfigured = false;       // the server has no claude agent: there is nothing to open
let asked = 0;                  // the number of the newest read: an older one that answers late changes nothing
let seen;                       // what the state last said of the assistants' sessions: a change is a reason to read the list again
const refusals = new Map();     // project -> why its last start or stop did not happen, in the server's words
// project -> {id, folder, why, ended, gone}: its last start was refused for trust, as `why` says; `ended`: that terminal closed;
// `gone`: the server no longer opens one
const offers = new Map();
const starting = new Set();     // the projects (null: the general one) whose start is out
const stopping = new Map();     // session id -> the stop that is out, so that a second press sends nothing
const leftOut = new Map();      // session id -> the granted folders its start left out, with why

const title = project => project === null ? "General assistant" : project + " assistant";

async function refresh() {
  const seq = ++asked;
  try {
    const out = await api("/api/assistants");
    if (seq !== asked) return;
    list = out.assistants;
    listError = "";
    listed = true;
    unconfigured = false;
  } catch (err) {
    if (seq !== asked) return;
    unconfigured = err.status === 404;
    listError = unconfigured ? "" : err.message;
  }
  draw();
}

const terminal = a => openTerminal({session_id: a.session_id, id: a.id, name: a.name});

// An assistant's window, also one opened from the Sessions panel, stops it as its row does.
stopsWith(s => {
  const found = list.find(a => a.id === s.id);
  return found ? () => stop(found) : null;
});

// Starts the project's assistant, or gets the running one, and shows its terminal.
async function open(project) {
  if (starting.has(project)) return;
  starting.add(project);
  refusals.delete(project);
  dropOffer(project);
  draw();
  try {
    const out = await api("/api/assistants", "POST", {project});
    if (!out.already) leftOut.set(out.id, out.left_out);
    const previous = list.find(a => a.project === project);
    if (previous && previous.id !== out.id) closeTerminal(previous.session_id);     // the server stopped it
    if (!list.some(a => a.id === out.id)) list = [...list.filter(a => a.project !== project), {...out, running: true}];
    terminal(out);
    refresh();
  } catch (err) {
    refusals.set(project, `${title(project)} not started: ${err.message}`);
    if (err.body?.trust) offers.set(project, {...err.body.trust, why: refusals.get(project), ended: false, gone: false});
  } finally {
    starting.delete(project);
    draw();
  }
}

// Stops one and closes its window. A second call while the first is out gets the same promise. A failure is thrown, for the window's note.
function stop(a) {
  let out = stopping.get(a.id);
  if (out) return out;
  if (!offers.has(a.project)) refusals.delete(a.project);     // a stop ends no offer on the server, so its buttons stay
  out = api(`/api/assistants/${encodeURIComponent(a.id)}/stop`, "POST").then(() => {
    list = list.filter(x => x.id !== a.id);
    leftOut.delete(a.id);
    closeTerminal(a.session_id);
    refresh();
  }, err => {
    refusals.set(a.project, `${title(a.project)} not stopped: ${err.message}`);
    refresh();                  // it may be gone already: stopped or replaced from another tab
    throw err;
  }).finally(() => { stopping.delete(a.id); draw(); });
  stopping.set(a.id, out);
  draw();
  return out;
}

// The server takes the offer back at a new start, so its window goes with it.
function dropOffer(project) {
  const offer = offers.get(project);
  if (!offer) return;
  offers.delete(project);
  closeTerminal(offer.id);
}

// Under a refusal for trust: the terminal in which the owner answers Claude Code's prompt, and, once it closed, the start again.
function trustButtons(project) {
  const offer = offers.get(project);
  if (!offer) return null;
  const ended = () => {
    if (offers.get(project) !== offer) return;
    offer.ended = true;
    draw();
  };
  const answer = async () => {
    if (!hasTrustTerminal(offer.id)) {          // a new terminal: ask first, as its socket cannot say why it was refused
      try {
        await api(`/api/assistants/trust/${encodeURIComponent(offer.id)}`);
      } catch (err) {
        if (offers.get(project) !== offer) return;
        offer.gone = err.status === 404;
        refusals.set(project, `claude was not opened in ${offer.folder}: ${err.message}`);
        draw();
        return;
      }
      if (offers.get(project) !== offer) return;          // a new start came meanwhile
      refusals.set(project, offer.why);
    }
    openTrustTerminal(offer, ended);
    offer.ended = false;          // its terminal is open: the start again waits until that one closed
    draw();
  };
  return [" ", offer.gone ? null : el("button", {type: "button", onclick: answer}, "Open claude in " + offer.folder), " ",
          offer.ended || offer.gone ? el("button", {type: "button", onclick: () => open(project)}, `Start ${title(project)} again`) : null];
}

function assistantRow(a) {
  const waiting = a.running && (a.state === "blocked" || a.status === "waiting");
  const [kind, label] = !a.running ? ["stale", "not running"] : waiting ? ["red", "needs you"] : a.status === "busy" ? ["green", "busy"] : ["", a.status || "running"];
  const text = !a.running ? "not running" : waiting ? a.waiting_for || a.state : a.status || "running";
  const out = stopping.has(a.id);
  const side = [el("span", null, text), ago(now() - a.started_at),
                a.running ? el("button", {type: "button", onclick: () => terminal(a)}, "Open") : null,
                el("button", {type: "button", disabled: out, onclick: () => stop(a).catch(() => {})}, out ? "Stopping" : "Stop")];   // the failure is shown above the rows
  const folders = leftOut.get(a.id) || [];
  return [row(lamp(kind, label), title(a.project), side, "acts"),
          folders.length ? el("div", {class: "left-out"}, "Folders left out of it:", el("ul", null, folders.map(f => el("li", null, f.path + ": " + f.why)))) : null];
}

function draw() {
  const st = state.snapshot;
  if (!st) return;
  if (unconfigured) {
    document.getElementById("n-assistants").textContent = "0";
    document.getElementById("assistants").replaceChildren(empty("No claude agent is configured, so there are no assistants."));
    return;
  }
  const openButton = project => el("button", {type: "button", disabled: starting.has(project), onclick: () => open(project)},
                                   starting.has(project) ? "Starting " + title(project) : title(project));
  const shown = list.filter(a => a.project === null || show(a.project || OTHER));
  document.getElementById("n-assistants").textContent = String(shown.filter(a => a.running).length);
  document.getElementById("assistants").replaceChildren(...[
    el("div", {class: "assistant-open"}, "Open:", openButton(null), st.projects.filter(p => show(p.id)).map(p => openButton(p.id))),
    ...[...refusals].map(([project, why]) => el("div", {class: "notice bad", role: "alert"}, why, trustButtons(project))),
    listError ? el("div", {class: "notice bad"}, "The assistants could not be listed: " + listError + " ",
                   el("button", {type: "button", onclick: refresh}, "Retry")) : null,
    ...(shown.length ? shown.flatMap(assistantRow) : [listed && !listError ? empty("No assistant is running.") : null]),
  ].filter(Boolean));
}

export function renderAssistants(st) {
  const next = JSON.stringify(st.hand_sessions.filter(s => (s.name || "").startsWith(NAME)).map(s => [s.id, s.state, s.status, s.waiting_for]));
  if (next !== seen) {
    seen = next;
    refresh();
  }
  draw();
}
