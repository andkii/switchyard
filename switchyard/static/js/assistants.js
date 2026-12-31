// The assistants (assistant.md section 8): open a project's or the general one in the session terminal, see which there are, stop one.
import {api} from "./api.js";
import {OTHER} from "./constants.js";
import {ago, el, empty, lamp, row} from "./dom.js";
import {now, show, state} from "./state.js";
import {closeTerminal, openTerminal} from "./windows.js";

const NAME = "switchyard-assistant";      // every assistant's session name starts with it (agents/assistant.py)

let list = [];                  // GET /api/assistants, as last read
let listError = "";             // why the last read failed
let asked = 0;                  // the number of the newest read: an older one that answers late changes nothing
let seen;                       // what the state last said of the assistants' sessions: a change is a reason to read the list again
let refusal = "";               // why the last start or stop did not happen, in the server's words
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
  } catch (err) {
    if (seq !== asked) return;
    listError = err.message;
  }
  draw();
}

const terminal = a => openTerminal({session_id: a.session_id, id: a.id, name: a.name}, () => stop(a));

// Starts the project's assistant, or gets the running one, and shows its terminal.
async function open(project) {
  if (starting.has(project)) return;
  starting.add(project);
  refusal = "";
  draw();
  try {
    const out = await api("/api/assistants", "POST", {project});
    if (!out.already) leftOut.set(out.id, out.left_out);
    if (!list.some(a => a.id === out.id)) list = [...list.filter(a => a.project !== project), {...out, running: true}];
    terminal(out);
    refresh();
  } catch (err) {
    refusal = `${title(project)} not started: ${err.message}`;
  } finally {
    starting.delete(project);
    draw();
  }
}

// Stops one and closes its window. A second call while the first is out gets the same promise. A failure is thrown, for the window's note.
function stop(a) {
  let out = stopping.get(a.id);
  if (out) return out;
  refusal = "";
  out = api(`/api/assistants/${encodeURIComponent(a.id)}/stop`, "POST").then(() => {
    list = list.filter(x => x.id !== a.id);
    leftOut.delete(a.id);
    closeTerminal(a.session_id);
    refresh();
  }, err => {
    refusal = `${title(a.project)} not stopped: ${err.message}`;
    throw err;
  }).finally(() => { stopping.delete(a.id); draw(); });
  stopping.set(a.id, out);
  draw();
  return out;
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
  const openButton = project => el("button", {type: "button", disabled: starting.has(project), onclick: () => open(project)},
                                   starting.has(project) ? "Starting " + title(project) : title(project));
  const shown = list.filter(a => a.project === null || show(a.project || OTHER));
  document.getElementById("n-assistants").textContent = String(shown.filter(a => a.running).length);
  document.getElementById("assistants").replaceChildren(...[
    el("div", {class: "assistant-open"}, "Open:", openButton(null), st.projects.filter(p => show(p.id)).map(p => openButton(p.id))),
    refusal ? el("div", {class: "notice bad", role: "alert"}, refusal) : null,
    listError ? el("div", {class: "notice bad"}, "The assistants could not be listed: " + listError + " ",
                   el("button", {type: "button", onclick: refresh}, "Retry")) : null,
    ...(shown.length ? shown.flatMap(assistantRow) : [empty("No assistant is running.")]),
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
