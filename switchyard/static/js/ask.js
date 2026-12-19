// Ask Switchyard: a read-only `claude -p` session that reads Switchyard through its MCP tools (design section 9.5).
import {TOKEN_HEADER} from "./constants.js";
import {el} from "./dom.js";
import {onDrawerReplaced, showDrawer} from "./drawer.js";
import {state} from "./state.js";

let askAbort = null;               // stops the running Ask when the drawer closes

let askConversation = null;        // session id of the Ask conversation shown in the drawer

function stopAsk() {
  if (askAbort) askAbort.abort();      // the server kills claude when the response is closed
  askAbort = null;
}
onDrawerReplaced(stopAsk);

function askForm(onAsk) {
  const input = el("input", {type: "text", maxlength: "4000", autocomplete: "off", placeholder: "Follow-up question",
                             "aria-label": "Follow-up question"});
  return el("form", {class: "ask follow", onsubmit: e => {
    e.preventDefault();
    if (input.value.trim()) { onAsk(input.value.trim()); input.value = ""; }
  }}, input);
}

export async function ask(text, followUp) {
  const stopped = askAbort !== null;     // this question replaces one still running
  const drawer = document.getElementById("drawer");
  const body = document.getElementById("drawer-body");
  if (!followUp || drawer.hidden || !body.querySelector(".ask-log")) {
    showDrawer("Ask", false);
    askConversation = null;
    body.replaceChildren(el("div", {class: "ask-log"}), askForm(q => ask(q, true)));
    /** @type {HTMLInputElement} */ (body.querySelector(".follow input")).focus();
  }
  stopAsk();
  const log = body.querySelector(".ask-log");
  const answer = el("div", {class: "a"});
  const tools = el("div", {class: "tools"});
  log.append(el("div", {class: "q"}, text), tools, answer);
  const abort = new AbortController();
  askAbort = abort;
  const used = [];
  const follow = /** @type {HTMLInputElement} */ (body.querySelector(".follow input"));
  follow.disabled = true;                // one question at a time; the next one needs this one's conversation id
  try {
    const request = () => fetch("/api/ask", {method: "POST", cache: "no-store", signal: abort.signal,
      headers: {[TOKEN_HEADER]: state.token, "Content-Type": "application/json"},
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
