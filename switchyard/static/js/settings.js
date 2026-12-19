// Settings: credentials and the config, with the overlay, guarded values and the restart.
import {api} from "./api.js";
import {el, empty, fold} from "./dom.js";
import {openDrawer, reloadDrawer} from "./drawer.js";

// A secret is typed into a password field, sent once and the field is emptied; the server never sends one back, so the
// page can only show where a value comes from (stored, environment, unset).

export function credentialRow(c, refresh) {
  const input = el("input", {type: c.secret ? "password" : "text", autocomplete: c.secret ? "new-password" : "off",
                             spellcheck: "false", maxlength: "4096", "aria-label": c.name,
                             placeholder: c.secret ? (c.source === "unset" ? "not set" : "set: type to replace") : "",
                             value: !c.secret && c.value ? c.value : ""});
  const note = el("span", {class: "note"});
  const save = el("button", {type: "button", onclick: async () => {
    const value = input.value;
    if (!value) { note.textContent = "Type a value first."; return; }
    input.value = "";                                  // the secret leaves the page as soon as it is sent, saved or not
    try {
      await api("/api/credentials", "POST", {name: c.name, value});
      await refresh(c.name);
    } catch (err) { note.textContent = err.message + " (type it again)"; }
  }}, "Save");
  const clear = el("button", {type: "button", disabled: c.source !== "stored", onclick: async () => {
    try { await api(`/api/credentials/${encodeURIComponent(c.name)}/clear`, "POST"); await refresh(c.name); }
    catch (err) { note.textContent = err.message; }
  }}, "Clear");
  const source = {stored: "stored here", environment: "from the server's environment", unset: "not set"}[c.source];
  return el("div", {class: "cred"}, el("div", {class: "cred-name"}, c.name, el("span", {class: "src " + c.source}, source),
            el("span", {class: "muted"}, c.secret ? "secret" : "", " ", c.trackers.join(", "))),
            el("div", {class: "cred-edit"}, input, save, clear), note);
}

function checkButton(tracker) {
  const out = el("span", {class: "note"});
  const btn = el("button", {type: "button", onclick: async () => {
    out.textContent = "Checking.";
    try {
      const r = await api("/api/credentials/check", "POST", {tracker});
      out.textContent = r.ok ? `Connected (project ${r.project}, ${r.states} states).` : `Failed (project ${r.project}): ${r.error}`;
      out.className = "note " + (r.ok ? "good" : "bad");
    } catch (err) { out.textContent = err.message; out.className = "note bad"; }
  }}, "Check connection");
  return el("div", {class: "cred-check"}, el("span", {class: "muted"}, tracker), btn, out);
}

// The page edits an overlay (state_dir/settings.json) over the owner's file. A value is edited in place; a change to a
// guarded value is shown with its old and new values and saved only after Confirm. Applying it needs a restart.

const WORK_KINDS = ["design", "investigate", "implement", "fix", "review", "check"];

const FREE_TOP = ["usage", "limits", "ask", "term", "work"];

const FREE_PROJECT = ["tracker_project", "state_in_progress", "state_in_review", "default_kind"];

const keyOfList = path => path.length === 1 && path[0] === "projects" ? "id"
                        : path.length === 3 && path[0] === "pipelines" && path[2] === "stages" ? "name" : null;

const sameJson = (a, b) => JSON.stringify(a) === JSON.stringify(b);

const isGuarded = path => (path[0] === "work" && (path[1] === "review" || path[1] === "check" || path[2] === "plugins")) || !(FREE_TOP.includes(path[0]) || (path[0] === "projects" && path.length >= 3 && FREE_PROJECT.includes(path[2])));

// Every value of the config as [path, value]: tables go down, the keyed lists go down by their key.
function leaves(value, path = [], out = []) {
  const key = Array.isArray(value) ? keyOfList(path) : null;
  if (key && value.every(e => e && typeof e === "object")) for (const e of value) leaves(e, [...path, String(e[key])], out);
  else if (value && typeof value === "object" && !Array.isArray(value)) { for (const [k, v] of Object.entries(value)) leaves(v, [...path, k], out); }
  else out.push([path, value]);
  return out;
}

function setIn(root, path, value) {
  let node = root;
  for (let i = 0; i < path.length - 1; i++) {
    const key = keyOfList(path.slice(0, i + 1));
    if (key) {
      if (!Array.isArray(node[path[i]])) node[path[i]] = [];
      let element = node[path[i]].find(e => e[key] === path[i + 1]);
      if (!element) { element = {[key]: path[i + 1]}; node[path[i]].push(element); }
      node = element;
      i++;
    } else {
      if (!node[path[i]] || typeof node[path[i]] !== "object" || Array.isArray(node[path[i]])) node[path[i]] = {};
      node = node[path[i]];
    }
  }
  node[path[path.length - 1]] = value;
}

// Back to the file's value: the overlay no longer says anything about this path (an element left with only its key goes too).
function deleteIn(root, path) {
  const trail = [];
  let node = root;
  for (let i = 0; i < path.length - 1; i++) {
    const key = keyOfList(path.slice(0, i + 1));
    if (key) {
      const list = node[path[i]];
      const element = Array.isArray(list) && list.find(e => e[key] === path[i + 1]);
      if (!element) return;
      trail.push([node, path[i], list, element, key]);
      node = element;
      i++;
    } else {
      if (!node[path[i]] || typeof node[path[i]] !== "object") return;
      trail.push([node, path[i], null, node[path[i]], null]);
      node = node[path[i]];
    }
  }
  delete node[path[path.length - 1]];
  for (const [parent, name, list, child, key] of trail.reverse()) {                      // drop what is left empty
    const empty = key ? Object.keys(child).every(k => k === key) : Object.keys(child).length === 0;
    if (!empty) break;
    if (list) { list.splice(list.indexOf(child), 1); if (list.length) break; }
    delete parent[name];
  }
}

function valueInput(path, original, current, onChange) {
  const label = path.join(".");
  if (typeof original === "boolean")
    return el("input", {type: "checkbox", "aria-label": label, checked: current, onchange: e => onChange(e.target.checked)});
  if (typeof original === "number")
    return el("input", {type: "number", step: "any", "aria-label": label, value: current, onchange: e => { if (e.target.value !== "" && Number.isFinite(Number(e.target.value))) onChange(Number(e.target.value)); }});
  if (typeof original === "string")
    return el("input", {type: "text", spellcheck: "false", "aria-label": label, value: current, onchange: e => onChange(e.target.value)});
  const box = el("input", {type: "text", spellcheck: "false", "aria-label": label + " (JSON)", value: JSON.stringify(current),
                           onchange: e => { try { onChange(JSON.parse(e.target.value)); e.target.classList.remove("bad"); } catch { e.target.classList.add("bad"); } }});
  return box;
}

let settingsNote = "";             // what the last save said, shown again when the drawer reloads

let restarting = false;

function configNodes(data) {
  const draft = JSON.parse(JSON.stringify(data.overlay));
  const status = el("div", {class: "note", role: "status"}, settingsNote);
  settingsNote = "";
  const review = el("div", {class: "guarded", hidden: true});
  const actions = el("div", {class: "cred-edit"});
  let restartBtn = null;
  const say = (text, bad) => { status.textContent = text; status.className = "note " + (bad ? "bad" : "good"); };

  const row = ([path, original]) => {
    const fromOverlay = data.from_overlay.some(p => sameJson(p, path));
    let current = original;
    const note = el("span", {class: "src " + (fromOverlay ? "stored" : "unset")}, fromOverlay ? "overlay" : "file");
    const guard = isGuarded(path) ? el("span", {class: "muted", title: "Saving a change to this asks you to confirm it"}, "guarded") : null;
    const back = el("button", {type: "button", hidden: !fromOverlay, onclick: () => { deleteIn(draft, path); input.replaceWith(input = valueInput(path, original, fileValue, setValue)); say("Save to go back to the file's value of " + path.join(".") + "."); back.hidden = true; }}, "Back to the file's value");
    const fileValue = data.file_leaves.has(path.join("\u0000")) ? data.file_leaves.get(path.join("\u0000")) : original;
    const setValue = value => {
      current = value;
      if (sameJson(value, fileValue)) deleteIn(draft, path);
      else if (value === "" && path[0] === "work") setIn(draft, path, null);          // a cleared model or effort takes the value away (null), it is not an empty one
      else setIn(draft, path, value);
      say("Not saved yet.");
      back.hidden = false;
    };
    let input = valueInput(path, original, current, setValue);
    return el("div", {class: "cred"}, el("div", {class: "cred-name"}, path.slice(-1)[0], note, guard), el("div", {class: "cred-edit"}, input, back));
  };

  const all = leaves(data.merged).filter(([path]) => path[0] !== "server");
  for (const kind of WORK_KINDS) for (const key of ["model", "effort"])         // a kind of work with no value yet can still be given one here
    if (!all.some(([path]) => path[0] === "work" && path[1] === kind && path[2] === key)) all.push([["work", kind, key], ""]);
  const sections = [...new Set(all.map(([path]) => path[0]))];
  const parts = sections.map(name => fold("config:" + name, name,
    all.filter(([path]) => path[0] === name).map(row)));
  const server = leaves(data.merged).filter(([path]) => path[0] === "server");

  async function save(confirm) {
    review.hidden = true;
    try {
      const r = await api("/api/settings", "POST", confirm ? {overlay: draft, confirm} : {overlay: draft});
      settingsNote = r.changed.length ? `Saved ${r.changed.length} change(s).` + (r.restart_pending ? " Restart to apply." : "") +
          (r.selftest_needed ? " The selftest marker is not current for these settings: run `switchyard selftest` before the next run." : "") : "Nothing changed.";
      if (!restarting) await reloadDrawer();             // sources, banner and inputs as saved
      return r;
    } catch (err) {
      if (err.status === 409 && err.body && err.body.guarded) { showReview(err.body); return null; }
      say(err.message, true);
      return null;
    }
  }

  function showReview(body) {
    review.replaceChildren(el("div", null, "These settings are guarded. Check them, then confirm:"),
      ...body.guarded.map(c => el("div", {class: "event"}, c.path.join("."), ": ", JSON.stringify(c.old), " → ", JSON.stringify(c.new))),
      el("button", {type: "button", onclick: () => save(body.digest)}, "Confirm and save"),
      el("button", {type: "button", onclick: () => { review.hidden = true; say("Not saved."); }}, "Cancel"));
    review.hidden = false;
  }

  async function restart() {
    if (!confirm("Restart the server now? Pending confirmations, an Ask in progress and open terminals are dropped. The page reconnects by itself.")) return;
    try {
      const {started} = await api("/api/restart", "POST");
      restarting = true;
      say("Restarting. This page reconnects when the server is back.");
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 1000));
        try { if ((await api("/api/state")).started !== started) { location.reload(); return; } } catch { /* not back yet */ }
      }
      say("The server did not come back within a minute: check its log.", true);
    } catch (err) { say(err.message, true); }
  }

  restartBtn = el("button", {type: "button", disabled: !data.restart_possible, title: data.restart_blocker || "", onclick: restart}, "Restart now");
  actions.append(el("button", {type: "button", onclick: () => save()}, "Save"),
                 el("button", {type: "button", disabled: !data.restart_possible, title: data.restart_blocker || "", onclick: async () => {
                   let r = await save(); if (r) await restart();
                 }}, "Save and restart"), restartBtn);
  return [el("h3", null, "Configuration"),
          el("div", {class: "muted"}, "Values come from your switchyard.toml unless marked overlay. Edits are saved to an overlay beside the state; your file is never changed. " +
                                     "A guarded value asks you to confirm. Tool lists and the guard plugin also need `switchyard selftest` again. Adding or removing projects, stages or agents is done in the file."),
          data.restart_pending ? el("div", {class: "note bad"}, "Saved settings differ from the running server: restart to apply.") : null,
          data.restart_blocker ? el("div", {class: "muted"}, "Restart is not possible now: " + data.restart_blocker) : null,
          ...parts,
          el("div", {class: "muted"}, "server (file only): " + server.map(([p, v]) => `${p[1]} = ${JSON.stringify(v)}`).join(", ")),
          review, actions, status];
}

export function openSettings() {
  openDrawer("Settings", async () => {
    const [creds, config] = await Promise.all([api("/api/credentials"), api("/api/settings").catch(err => ({unavailable: err.message}))]);
    if (config.merged) config.file_leaves = new Map(leaves(config.file).map(([p, v]) => [p.join("\u0000"), v]));
    const configPart = config.unavailable ? [el("h3", null, "Configuration"), empty(config.unavailable)] : configNodes(config);
    const data = creds;
    if (!data.credentials.length) return [el("h3", null, "Credentials"), empty("No tracker declares credentials. Add env and secrets to a [trackers.<id>] table."), ...configPart];
    const trackers = [...new Set(data.credentials.flatMap(c => c.trackers))];
    const rows = new Map();
    // Only the row that changed is replaced: what is typed in the others and a Check result stay.
    const refresh = async name => {
      const fresh = (await api("/api/credentials")).credentials.find(x => x.name === name);
      const old = rows.get(name);
      if (fresh && old && old.isConnected) { const next = credentialRow(fresh, refresh); old.replaceWith(next); rows.set(name, next); }
    };
    return [el("h3", null, "Credentials"),
            el("div", {class: "muted"}, "A secret is never shown again. Other values are shown here and are not hidden in error messages: put a token in a secret, not in a URL."),
            data.error ? el("div", {class: "bad"}, data.error + " Saving or clearing a value replaces the file.") : null,
            ...data.credentials.map(c => { const r = credentialRow(c, refresh); rows.set(c.name, r); return r; }),
            ...trackers.map(checkButton), ...configPart];
  });
}
