// One terminal: xterm.js on a WebSocket to `claude attach <id>`, where closing it leaves the session running, or to the plain
// `claude` of a trust offer, which closing it ends (design workflow.md section 4.2).
// The token goes as the first text message; resizes are text messages; keystrokes are binary messages.
"use strict";

const TOKEN_KEY = "switchyard-token";   // the dashboard keeps it here; same origin, same storage
const CLOSE_TEXT = {4401: "The token was refused. Open the URL that switchyard serve printed.",
                    4409: "This session was opened in another window.",
                    1000: "The terminal closed."};

function status(text) {
  const s = document.getElementById("term-status");
  s.textContent = text;
  s.hidden = !text;
}

function start() {
  const id = decodeURIComponent(location.pathname.split("/")[2]);
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) { status("No token: open the URL that switchyard serve printed."); return; }
  const term = new Terminal({cursorBlink: true, scrollback: 5000,
                             fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace", fontSize: 13,
                             theme: {background: "#10181c", foreground: "#dbe5e8"}});
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById("term"));
  fit.fit();
  const encoder = new TextEncoder();
  const scheme = location.protocol === "https:" ? "wss" : "ws";          // a browser refuses ws:// from an https page
  const ws = new WebSocket(`${scheme}://${location.host}/api/sessions/${encodeURIComponent(id)}/term`);
  ws.binaryType = "arraybuffer";
  const resize = () => { if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({resize: [term.cols, term.rows]})); };
  ws.onopen = () => { ws.send(token); resize(); term.focus(); };
  ws.onmessage = e => { if (e.data instanceof ArrayBuffer) term.write(new Uint8Array(e.data)); };
  ws.onclose = e => {
    status(CLOSE_TEXT[e.code] || `The terminal closed (${e.code}${e.reason ? ": " + e.reason : ""}).`);
    // the dashboard's window of this terminal hears it; taken over (4409), the terminal goes on in the other window
    window.frameElement?.dispatchEvent(new Event(e.code === 4409 ? "terminal-taken" : "terminal-closed"));
  };
  term.onData(d => { if (ws.readyState === WebSocket.OPEN) ws.send(encoder.encode(d)); });
  // onBinary strings carry one byte per character (xterm.d.ts).
  term.onBinary(d => { if (ws.readyState === WebSocket.OPEN) ws.send(Uint8Array.from(d, c => c.charCodeAt(0))); });
  term.onResize(resize);
  window.addEventListener("resize", () => fit.fit());
}

start();
