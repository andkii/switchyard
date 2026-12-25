// A session's transcript window: Claude's messages, tool calls and their results, read while the session runs.
import {api} from "./api.js";
import {TRANSCRIPT_MS} from "./constants.js";
import {el, empty} from "./dom.js";
import {openWindow} from "./windows.js";

/**
 * A tool call of the transcript: its line, the result once it arrives, and the group it joined (if any).
 * @typedef {{node: ToolNode, status: HTMLElement, out: HTMLElement, name: string, group: ToolGroup | null}} ToolCall
 * A run of two or more tool calls folded into one line.
 * @typedef {{node: ToolNode, label: HTMLElement, status: HTMLElement, list: HTMLElement, calls: ToolCall[]}} ToolGroup
 * A line of the transcript; a tool call's or a group's line points back at its record.
 * @typedef {HTMLElement & {call?: ToolCall, group?: ToolGroup}} TranscriptNode
 * @typedef {HTMLDetailsElement & TranscriptNode} ToolNode
 */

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
  const node = /** @type {ToolNode} */ (el("details", {class: "msg tool"},
                  el("summary", null, el("span", {class: "who"}, "tool"),
                     el("span", {class: "text"}, el("b", null, m.name), " ", m.text), status),
                  out));           // opened, the summary shows the whole input
  /** @type {ToolCall} */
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
  const node = /** @type {ToolNode} */ (el("details", {class: "msg tool group"},
                  el("summary", null, el("span", {class: "who"}, "tools"), label, status), list));
  /** @type {ToolGroup} */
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

export function openTranscript(s) {
  const note = s.note || (s.id ? "Read-only: the session is not running." :
    "Read-only. To drive a session from here, start it with claude --bg.");
  const w = openWindow(s.session_id, s.name || s.session_id.slice(0, 8), note, "Close");
  if (!w) return;
  const body = w.body;
  const log = el("div", {class: "transcript"});
  body.append(log);
  const calls = new Map();         // tool_use id -> call, for results that arrive later
  let since = null, closed = false, timer = null, none = null;       // none: the "No messages yet." line, until there is one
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
    const tail = /** @type {TranscriptNode | null} */ (log.lastElementChild);
    if (node.call && tail && tail.group) return joinGroup(tail.group, node.call);
    if (node.call && tail && tail.call) {
      const group = toolGroup();
      group.node.open = tail.call.node.open;   // a call being read stays in view
      tail.replaceWith(group.node);
      joinGroup(group, tail.call);
      return joinGroup(group, node.call);
    }
    log.append(node);
  };
  const load = async () => {
    const t = await api(`/api/sessions/${encodeURIComponent(s.session_id)}/transcript` + (since === null ? "" : "?since=" + since));
    if (closed) return;
    if (since === null && t.truncated) log.append(empty("Earlier messages are not shown."));
    const atEnd = body.scrollTop + body.clientHeight >= body.scrollHeight - 4;
    if (none && t.messages.length) { none.remove(); none = null; }
    for (const m of t.messages) {
      const node = show(m);
      if (node) place(node);
    }
    if (since === null && !t.messages.length) log.append(none = empty("No messages yet."));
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
