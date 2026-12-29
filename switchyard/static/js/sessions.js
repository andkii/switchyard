// Sessions: what the process list says (live, needs you, ended), a session row, the Sessions panel, and a background session's log tail.
import {api} from "./api.js";
import {ENDED, OTHER} from "./constants.js";
import {ago, el, empty, fold, lamp, row} from "./dom.js";
import {openDrawer} from "./drawer.js";
import {notice} from "./notice.js";
import {runOfSession} from "./runmodel.js";
import {openRun} from "./runs.js";
import {now, show, state} from "./state.js";
import {openTranscript} from "./transcript.js";
import {openTerminal} from "./windows.js";

const live = s => s.status != null;

export const needsYou = s => live(s) && (s.state === "blocked" || s.status === "waiting");

const ended = s => !live(s) && ENDED.has(s.state);

export const notRunning = s => !live(s) && !ENDED.has(s.state);   // its last state says blocked or working, but no process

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
  // a plain http page on the local network has no clipboard
  (navigator.clipboard ? navigator.clipboard.writeText(command) : Promise.reject(new Error("no clipboard on plain http"))).then(
    () => { button.textContent = "copied"; setTimeout(() => { button.textContent = id; }, 1200); },
    () => { button.title = command; notice("Copy it by hand: " + command, true); });          // a tap shows no title
}

// The run a session is: the session of a run's stage works in the run's worktree, which is its cwd.
const runOfThis = s => runOfSession(((state.snapshot && state.snapshot.runs) || []), s);

export function sessionRow(s) {
  const run = runOfThis(s);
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

export function sessionsShown(st) { return st.hand_sessions.filter(s => show(s.project || OTHER)); }

export function renderSessions(st) {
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

function openLogs(s) {
  openDrawer("Logs: " + (s.name || s.id), async () => {
    const logs = await api(`/api/sessions/${encodeURIComponent(s.id)}/logs`);
    const pre = el("pre", {class: "log"}, logs.text || "No output.");
    requestAnimationFrame(() => { if (pre.isConnected) { const scroller = /** @type {HTMLElement} */ (pre.parentNode); scroller.scrollTop = scroller.scrollHeight; } });
    return pre;
  });
}
