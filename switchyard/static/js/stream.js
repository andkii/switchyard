// The event stream: the connection to the server, its status, and the state it carries.
import {forgetToken} from "./api.js";
import {RETRY_MS, SILENCE_MS, TOKEN_HEADER} from "./constants.js";
import {showLogin} from "./login.js";
import {redraw} from "./redraw.js";
import {state} from "./state.js";
import {refreshTaskView} from "./taskview.js";

export function setStatus(text, cls) {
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
  state.snapshot = JSON.parse(data.join("\n"));
  state.clockOffset = state.snapshot.server_time - Date.now() / 1000;
  redraw();
  refreshTaskView();
  setStatus("live " + new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"}), "live");
}

export async function stream() {
  for (;;) {
    const abort = new AbortController();
    let heard = Date.now();
    const watchdog = setInterval(() => { if (Date.now() - heard > SILENCE_MS) abort.abort(); }, 5000);
    try {
      const res = await fetch("/api/events", {headers: {[TOKEN_HEADER]: state.token}, cache: "no-store", signal: abort.signal});
      if (res.status === 401) {
        forgetToken();
        setStatus("token rejected: open the URL that switchyard serve printed, or log in with the code", "down");
        showLogin();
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
