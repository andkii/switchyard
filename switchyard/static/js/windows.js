// Floating windows for a background session's terminal: placing, dragging, minimizing and the terminal itself.
import {api} from "./api.js";
import {el} from "./dom.js";
import {state} from "./state.js";

// Each opened session gets a window that can be moved (by its title bar), resized (by its corner) and minimized
// to a tab in the dock at the bottom. Opening a session again brings its window back. A minimized window keeps
// its size and stays loaded, only hidden, so a terminal keeps its connection and the PTY keeps its size.

const windows = new Map();         // session id -> its window, terminal or transcript (one per session)

const MIN_W = 360, MIN_H = 200;

function raise(w) { w.node.style.zIndex = String(++state.topZ); }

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
  // on a phone the style sheet fills the screen with a window: that place is not the window's own, so it is not saved as it
  if (globalThis.matchMedia?.("(max-width: 640px)").matches) return;
  for (const w of windows.values()) {
    const r = w.node.getBoundingClientRect();
    keepOnScreen(w.node, r.left, r.top);
  }
});

function setBox(node, left, top, width, height) {
  Object.assign(node.style, {left: left + "px", top: top + "px", width: width + "px", height: height + "px"});
}

// What a window holds can grow while it is open (a run's session goes on into another stage), so bringing it back names it again.
function retitle(w, title) {
  w.heading.textContent = w.tab.textContent = title;
  w.tab.title = "Restore " + title;
  w.node.setAttribute("aria-label", title);
}

// A new window, or null after bringing back the one already open for `key`.
export function openWindow(key, title, note, closeLabel) {
  const existing = windows.get(key);
  if (existing) { retitle(existing, title); restore(existing); return null; }
  const w = {key, cleanup: []};
  w.note = el("span", {class: "win-note", title: note}, note);
  w.actions = el("span", {class: "win-actions"});
  w.body = el("div", {class: "win-body"});
  w.heading = el("h2", null, title);
  const head = el("div", {class: "win-head"}, w.heading, w.note, w.actions,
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

// The window of a session that was stopped from outside it.
export function closeTerminal(sessionId) {
  const w = windows.get(sessionId);
  if (w) closeWindow(w);
}

// A session some other part of the page stops its own way (an assistant: assistants.js). Asked when Stop session is pressed,
// so it holds however the window was opened.
let ownStop = _s => null;
export function stopsWith(find) { ownStop = find; }

export function openTerminal(s) {
  const old = windows.get(s.session_id);
  if (old && !old.terminal) closeWindow(old);      // its transcript, opened while it had no process: the terminal takes its place
  const w = openWindow(s.session_id, s.name || s.id, "Detach leaves the session running.", "Detach");
  if (!w) return;
  w.terminal = true;
  const stop = el("button", {type: "button", onclick: async () => {
    stop.disabled = true;
    try {
      const own = ownStop(s);
      await (own ? own() : api(`/api/sessions/${encodeURIComponent(s.id)}/stop`, "POST"));
      closeWindow(w);
    } catch (err) {
      w.note.textContent = "Stop failed: " + err.message;
      stop.disabled = false;
    }
  }}, "Stop session");
  w.actions.append(stop);
  terminalFrame(w, s.id, "Terminal of " + s.id);
}

function terminalFrame(w, id, title) {
  const frame = el("iframe", {src: "/term/" + encodeURIComponent(id), title});
  w.body.append(frame);
  // Clicks inside the terminal reach its frame, not this page; the frame is same-origin, so listen there.
  frame.addEventListener("load", () => {
    frame.contentDocument.addEventListener("pointerdown", () => raise(w), true);
    frame.contentWindow.focus();
  });
  return frame;
}

// Whether the window of this trust offer still has its terminal: opening it again only brings it back.
export function hasTrustTerminal(id) {
  const w = windows.get(id);
  return !!w && !w.over && !w.away;
}

// Plain `claude` in a folder that a start was refused for (assistant.md 8.2): closing the window ends it. `ended` is called
// when the window closes, and when the terminal closes inside it (`claude` exited). Not when another window took the terminal
// over: it goes on there. Opened again after either, a new terminal takes the window's place.
export function openTrustTerminal(offer, ended) {
  const old = windows.get(offer.id);
  if (old && !hasTrustTerminal(offer.id)) closeWindow(old);
  const title = "claude in " + offer.folder;
  const w = openWindow(offer.id, title, "Closing this window ends this claude.", "Close");
  if (!w) return;
  w.cleanup.push(() => { if (!w.away) ended(); });
  const frame = terminalFrame(w, offer.id, title);
  frame.addEventListener("terminal-closed", () => {
    w.over = true;
    ended();
  });
  frame.addEventListener("terminal-taken", () => { w.away = true; });
}
