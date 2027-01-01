// Settings: credentials and the config, with the overlay, guarded values and the restart.
import {api} from "./api.js";
import {el, empty, fold, openFolds} from "./dom.js";
import {openDrawer, reloadDrawer} from "./drawer.js";
import {WORK_KINDS, changeCount, deleteIn, editSetting, isGuarded, keyOfList, leaves, onPage, sameJson, sectionsOf, setIn, settingLabel, sourceMark, unsetRetention, valueText, withEntry, withTableEntry, withoutEntry, withoutTableEntry} from "./configmodel.js";
import {entryHolding, entryOf, entryReady, fieldAt, fileValueOf, newEntryFields, orderOf, referrers, unsetProjectValues, violation, widgetFor} from "./schemamodel.js";
import {commandList, stringList} from "./listedit.js";
import {tableList} from "./tablelist.js";
import {sizeOf, treeOf} from "./settingstree.js";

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

// The login code of another device (S§9.2). It is sent once and the field is emptied; the server only says whether one is set.
function loginCode(data) {
  const state = el("span", {class: "muted"});
  const note = el("span", {class: "note", role: "status"});
  const input = el("input", {type: "password", autocomplete: "new-password", spellcheck: "false", maxlength: "6", "aria-label": "Login code", placeholder: "6 characters"});
  const show = set => { state.textContent = set ? "set" : "not set: the page accepts no code"; clear.disabled = !set; };
  const send = async (code, question) => {
    if (!confirm(question)) return;
    try {
      show((await api("/api/login_code", "POST", {code, confirm: true})).set);
      note.textContent = "Done.";
    } catch (err) { note.textContent = err.message; }
  };
  const save = el("button", {type: "button", onclick: () => {
    const code = input.value;
    input.value = "";
    if (!code) { note.textContent = "Type a code first."; return; }
    send(code, "Set this login code? Whoever types it on a device that reaches this server is you.");
  }}, "Set");
  const clear = el("button", {type: "button", onclick: () => send(null, "Remove the login code? The page will accept no code.")}, "Clear");
  show(data.set);
  if (data.error) {                          // a code may be stored: say so, and leave it removable
    state.textContent = "cannot be read";
    clear.disabled = false;
    note.textContent = data.error;
  }
  return [el("h3", null, "Login code"),
          el("div", {class: "muted"}, "Guarded. A device that reaches the dashboard without a link logs in with it. Over the local network it travels in plain http."),
          el("div", {class: "cred-edit"}, input, save, clear, state), note];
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
// guarded value is shown with its old and new values and saved only after Confirm. The server applies it at the save; the few
// settings that wait for a restart are told by the response's restart_pending (S§6.1).

/** A select of `options`; a value that is not among them is kept as the first, so a name that is wrong stays visible. A setting that may be unset has an empty choice. */
function chooser(label, options, current, onChange, nullable) {
  const all = nullable ? ["", ...options] : options;
  const value = current == null ? "" : current;
  return el("select", {"aria-label": label, onchange: e => onChange(e.target.value)},
            (all.includes(value) ? all : [value, ...all]).map(o => el("option", {value: o, selected: o === value}, o === "" ? "(not set)" : o)));
}

/**
 * @param {string[]} path
 * @param {any} original the value in the file
 * @param {any} current
 * @param {(value: any) => void} onChange
 * @param {import("./schemamodel.js").Field} [field] what the server's schema says of the setting
 * @param {(table: string, inside?: string[]) => string[]} [namesIn] the names defined in a table of the config, or in the table of the same name inside the entry at `inside`, for a setting that refers to one
 */
function valueInput(path, original, current, onChange, field, namesIn = (_table, _inside) => []) {
  const label = path.join(".");
  const widget = field && widgetFor(field);          // what the schema says needs more than a box: a name not to be changed, a reference, a choice, a list
  if (widget && widget.kind === "identity")
    return el("input", {type: "text", readonly: true, "aria-label": label, value: valueText(current), title: "Other settings refer to this name, so it is not changed here: remove the entry and add a new one."});
  if (widget && widget.kind === "reference") return chooser(label, [...widget.also, ...namesIn(widget.table, widget.here ? entryHolding(path, widget.table) : undefined)], current, onChange, field && field.nullable);
  if (widget && widget.kind === "choice") return chooser(label, widget.options, current, onChange, field && field.nullable);
  if (widget && widget.kind === "tables" && Array.isArray(current))
    return tableList(widget.fields, current, onChange, label, (subpath, subfield, value, change, fresh) =>
      valueInput(subpath, value, value, change, fresh && subfield.identity ? {...subfield, identity: false} : subfield, namesIn));          // a card's own settings are drawn like any other
  if (widget && widget.kind === "list" && Array.isArray(current)) return stringList(current, onChange, label);
  if (widget && widget.kind === "commands" && Array.isArray(current)) return commandList(current, onChange, label);
  if (typeof original === "boolean")
    return el("input", {type: "checkbox", "aria-label": label, checked: current, onchange: e => onChange(e.target.checked)});
  if (typeof original === "number")
    return el("input", {type: "number", step: field && field.type === "integer" ? "1" : "any", "aria-label": label, value: current, onchange: e => {
      if (e.target.value === "" || !Number.isFinite(Number(e.target.value))) return;
      const why = field ? violation(field, Number(e.target.value)) : null;          // a value the schema refuses is marked and not taken
      e.target.classList.toggle("bad", !!why);
      e.target.title = why || "";
      if (!why) onChange(Number(e.target.value));
    }});
  if (typeof original === "string" || original == null)              // a value that is not set yet is an empty box
    return el("input", {type: "text", spellcheck: "false", "aria-label": label, value: valueText(current), onchange: e => onChange(e.target.value)});
  const box = el("input", {type: "text", spellcheck: "false", "aria-label": label + " (JSON)", value: valueText(current),
                           onchange: e => { try { onChange(JSON.parse(e.target.value)); e.target.classList.remove("bad"); } catch { e.target.classList.add("bad"); } }});
  return box;
}

let settingsNote = "";             // what the last save said, shown again when the drawer reloads

let restarting = false;

const seenSections = new Set();         // the sections the drawer has already opened by default, so the owner's closing one is kept

function configNodes(data) {
  let draft = JSON.parse(JSON.stringify(data.overlay));
  let merged = data.merged;                     // the config with the entries added or removed in this edit, so the cards show them before they are saved
  const status = el("div", {class: "note", role: "status"}, settingsNote);
  settingsNote = "";
  const review = el("div", {class: "guarded", hidden: true});
  const actions = el("div", {class: "settings-bar"});
  const unsaved = el("span", {class: "unsaved"});
  const counters = [];             // the "n changed" of each fold, kept up to date as the owner edits
  const refreshCount = () => {
    const n = changeCount(draft, data.overlay);
    unsaved.textContent = n ? `${n} unsaved change${n > 1 ? "s" : ""}` : "No unsaved changes";
    unsaved.classList.toggle("dirty", n > 0);
    for (const {under, span} of counters) { const here = changeCount(draft, data.overlay, under); span.textContent = here ? ` · ${here} changed` : ""; }
  };
  const namesIn = (table, inside) => {          // the entries of a table of the config, or of the one inside the entry at `inside` (a pipeline's own stages)
    const t = inside ? inside.reduce((node, key) => (node == null ? node : Array.isArray(node) ? node.find(e => e.id === key || e.name === key) : node[key]), merged)?.[table] : merged[table];
    return Array.isArray(t) ? t.map(e => e.name ?? e.id) : t && typeof t === "object" ? Object.keys(t) : [];
  };
  refreshCount();
  let restartBtn = null;
  const say = (text, bad) => { status.textContent = text; status.className = "note " + (bad ? "bad" : "good"); };

  /** Whether the path is inside an entry of a keyed list that the saved config does not have: one added in this edit, whose values are all the overlay's. */
  const inAddedEntry = path => path.some((_, k) => keyOfList(path.slice(0, k)) && k < path.length && !leaves(data.merged).some(([p]) => path.slice(0, k + 1).every((x, i) => p[i] === x)));

  const row = ([path, original]) => {
    const found = fieldAt(data.schema, path);          // what the server's schema says of this setting; null for a table that has no model yet
    const fromOverlay = data.from_overlay.some(p => sameJson(p, path));
    let current = original;
    const mark = sourceMark(fromOverlay);
    const note = mark ? el("span", {class: "src stored", title: "Set in the overlay saved beside the state"}, mark) : null;
    const guard = isGuarded(path, merged) ? el("span", {class: "guard", title: "Saving a change to this asks you to confirm it"}, "guarded") : null;
    const back = el("button", {type: "button", class: "back", hidden: !fromOverlay, title: "Back to the file's value of " + path.join(".") + " (shown after Save)", onclick: () => { deleteIn(draft, path); input.replaceWith(input = valueInput(path, original, fileValue, setValue, found && found.field, namesIn)); say("Save to go back to the file's value of " + path.join(".") + "."); back.hidden = true; refreshCount(); }}, "↺ file");
    const fileValue = fileValueOf(path, original, found ? found.field : undefined, data.file_leaves);
    const setValue = value => {
      current = value;
      editSetting(draft, path, value, {fileValue, nullable: found ? found.field.nullable : false, added: inAddedEntry(path)});
      say("Not saved yet.");
      refreshCount();
      back.hidden = false;
    };
    let input = valueInput(path, original, current, setValue, found && found.field, namesIn);
    const hint = found && found.description;
    return el("div", {class: "setting"}, el("label", {class: "setting-name", title: hint || path.join(".")}, (found && found.title) || settingLabel(path), hint ? el("span", {class: "hint", "aria-label": hint}, " ?") : null),
              el("div", {class: "setting-edit"}, input), el("div", {class: "setting-marks"}, back, note, guard));
  };

  const folded = (key, title, under, size, children, open) => {
    if (open && !seenSections.has(key)) { seenSections.add(key); openFolds.add(key); }       // opened once; after that the owner's choice stands
    const changed = el("span", {class: "changed"});
    counters.push({under, span: changed});
    return fold(key, [`${title} (${size})`, changed], children);
  };

  /** The form that adds an entry to a keyed list (design S12): the fields its model requires, with the choices as selects, and Add once they are all filled in. */
  const addForm = (listPath, key) => {
    const item = fieldAt(data.schema, [...listPath, "_"]);
    if (!item) return null;
    const fields = newEntryFields(item.field);
    const values = Object.fromEntries(fields.map(f => [f.path.join("."), f.initial]));
    const sample = f => f.type === "integer" || f.type === "number" ? 0 : f.type === "boolean" ? false : "";
    const holder = el("div", {class: "add-entry"});
    const taken = () => leaves(merged).some(([path]) => path.length === listPath.length + 2 && path[listPath.length + 1] === key && listPath.every((k, i) => path[i] === k) && sameJson(path[listPath.length], values[key]));
    const draw = () => {
      const add = el("button", {type: "button", class: "list-add"}, `Add ${(item.field.title || "entry").toLowerCase()}`);
      const refresh = () => { add.disabled = !entryReady(fields, values) || taken(); add.title = taken() ? `There is already one named ${values[key]}.` : ""; };
      add.onclick = () => {
        const entry = entryOf(fields, values);
        merged = withEntry(merged, listPath, key, entry);
        for (const [path, value] of leaves(entry)) if (path.join(".") !== key) setIn(draft, [...listPath, entry[key], ...path], value);
        say(`${entry[key]} is added; not saved yet.`);
        drawParts();
      };
      holder.replaceChildren(el("div", {class: "muted"}, `New ${(item.field.title || "entry").toLowerCase()}:`),
        ...fields.map(f => el("div", {class: "setting"}, el("label", {class: "setting-name", title: f.field.description || f.path.join(".")}, f.field.title || f.path.join(".")),
          el("div", {class: "setting-edit"}, valueInput([...listPath, "new", ...f.path], sample(f.field), values[f.path.join(".")], value => { values[f.path.join(".")] = value; refresh(); },
                                                       {...f.field, identity: false}, namesIn)))),
        add);
      refresh();
    };
    draw();
    return holder;
  };

  /** The tables whose entries are added and removed here (design S12): the ones the schema keys by a name and whose entries have fields to fill in. */
  const NAMED_TABLES = ["agents", "trackers", "pipelines", "rubrics", "workflows"];

  /**
   * The form that adds a named entry to a table (an agent, a tracker, a pipeline, a rubric, a workflow): its name, which for an agent is one of the drivers not yet in the config, and the fields its model requires,
   * among them the first entry of a list that must hold one (a pipeline's first stage, a rubric's first dimension, a workflow's first phase).
   * What is added is shown in full when the owner confirms the save: every added setting is guarded.
   */
  const addTableForm = table => {
    const item = fieldAt(data.schema, [table, "_"]);
    const names = fieldAt(data.schema, [table]);
    if (!item || !names) return null;
    const taken = () => Object.keys(merged[table] || {});
    const allowed = names.field.propertyNames && names.field.propertyNames.enum;
    const free = () => allowed ? allowed.filter(n => !taken().includes(n)) : null;
    if (free() && !free().length) return null;
    const fields = newEntryFields(item.field);
    const values = Object.fromEntries(fields.map(f => [f.path.join("."), f.initial]));
    let name = free() ? free()[0] : "";
    const sample = f => f.type === "array" ? [] : f.type === "integer" || f.type === "number" ? 0 : f.type === "boolean" ? false : "";
    const holder = el("div", {class: "add-entry"});
    const draw = () => {
      const add = el("button", {type: "button", class: "list-add"}, `Add ${table.replace(/s$/, "")}`);
      const refresh = () => {
        const clash = taken().includes(name);
        add.disabled = !name || clash || !entryReady(fields, values);
        add.title = clash ? `There is already one named ${name}.` : "";
      };
      add.onclick = () => {
        const entry = entryOf(fields, values);
        merged = withTableEntry(merged, table, name, entry);
        for (const [path, value] of leaves(entry, [table, name])) setIn(draft, path, value);          // a pipeline's stages go in by their names, as the overlay keys them
        say(`${name} is added to ${table}; not saved yet.`);
        drawParts();
      };
      const nameInput = free() ? chooser(`${table}.new.name`, free(), name, value => { name = value; refresh(); }, false)
                               : el("input", {type: "text", spellcheck: "false", "aria-label": `${table}.new.name`, value: name, onchange: e => { name = e.target.value.trim(); refresh(); }});
      holder.replaceChildren(el("div", {class: "muted"}, `New ${table.replace(/s$/, "")}:`),
        el("div", {class: "setting"}, el("label", {class: "setting-name"}, "Name"), el("div", {class: "setting-edit"}, nameInput)),
        ...fields.map(f => el("div", {class: "setting"}, el("label", {class: "setting-name", title: f.field.description || f.path.join(".")}, f.field.title || f.path.join(".")),
          el("div", {class: "setting-edit"}, valueInput([table, "new", ...f.path], sample(f.field), values[f.path.join(".")], value => { values[f.path.join(".")] = value; refresh(); },
                                                       {...f.field, identity: false}, namesIn)))),
        add);
      refresh();
    };
    draw();
    return holder;
  };

  /** The button that takes an entry out of a table of named entries; one that other settings name is refused with their names. */
  const removeTableButton = (table, name) => el("button", {type: "button", class: "list-btn", title: `Remove ${name}`, "aria-label": `Remove ${table}.${name}`, onclick: () => {
    const refs = referrers(data.schema, leaves(merged), table, name, []);
    if (refs.length) { say(`${name} is named by ${refs.map(p => p.join(".")).join(", ")}: change those first.`, true); return; }
    if (!confirm(`Remove ${name} from ${table}? It is taken out when you save.`)) return;
    merged = withoutTableEntry(merged, table, name);
    const saved = leaves(data.merged).some(([path]) => path[0] === table && path[1] === name);
    if (saved) setIn(draft, [table, name], null);          // a table entry of the file or the overlay is taken away by a null
    else delete (draft[table] || {})[name];                  // one added in this edit is just not added
    say(`${name} is removed; not saved yet.`);
    drawParts();
  }}, "Remove");

  /** The button that takes an entry out of a keyed list; one that other settings name is refused with their names (design S12). */
  const removeButton = (listPath, key, name) => el("button", {type: "button", class: "list-btn", title: `Remove ${name}`, "aria-label": `Remove ${listPath.join(".")}.${name}`, onclick: () => {
    const refs = referrers(data.schema, leaves(merged), listPath[listPath.length - 1], name, listPath.slice(0, -1));
    if (refs.length) { say(`${name} is named by ${refs.map(p => p.join(".")).join(", ")}: change those first.`, true); return; }
    if (!confirm(`Remove ${name} from ${listPath.join(".")}? It is taken out when you save.`)) return;
    merged = withoutEntry(merged, listPath, key, name);
    const saved = leaves(data.merged).some(([path]) => listPath.every((k, i) => path[i] === k) && path[listPath.length] === name);
    if (saved) setIn(draft, [...listPath, name, "_remove"], true);          // an entry of the file or the overlay is removed by the overlay
    else draft = withoutEntry(draft, listPath, key, name);                  // one added in this edit is just not added
    say(`${name} is removed; not saved yet.`);
    drawParts();
  }}, "Remove");

  const entryTools = path => {          // the controls of the group at `path`: remove it when it is an entry of a keyed list, add to a list it holds
    const nodes = [];
    const parentKey = path.length >= 2 ? keyOfList(path.slice(0, -1)) : null;
    if (parentKey) nodes.push(removeButton(path.slice(0, -1), parentKey, path[path.length - 1]));
    else if (path.length === 2 && NAMED_TABLES.includes(path[0])) nodes.push(removeTableButton(path[0], path[1]));
    const ownKey = keyOfList([...path, "stages"]);
    if (ownKey) nodes.push(addForm([...path, "stages"], ownKey));
    return nodes;
  };
  const group = (section, g, depth) => folded(`config:${section.id}:${g.id.join("\u0000")}`, g.title, [section.id, ...g.id], sizeOf(g),
                                              [...entryTools([section.id, ...g.id]), ...g.rows.map(row), ...g.groups.map(child => group(section, child, depth + 1))], depth === 0 && section.open);
  const parts = el("div", {class: "settings-parts"});
  const drawParts = () => {
    counters.length = 0;
    const all = leaves(merged).filter(([path]) => onPage(path));
    for (const [key, unset] of /** @type {[string, any][]} */ ([["public_origin", null], ["local_network", false]]))
      if (!all.some(([path]) => path[0] === "server" && path[1] === key)) all.push([["server", key], unset]);          // offered while nothing sets it
    if (!all.some(([path]) => path[0] === "assistant" && path[1] === "model")) all.push([["assistant", "model"], data.schema.properties.assistant.properties.model.default]);
    for (const kind of WORK_KINDS) for (const key of ["model", "effort"])         // a kind of work with no value yet can still be given one here
      if (!all.some(([path]) => path[0] === "work" && path[1] === kind && path[2] === key)) all.push([["work", kind, key], ""]);
    all.push(...unsetRetention(all, data.schema), ...unsetProjectValues(all, data.schema));
    parts.replaceChildren(...sectionsOf(all, path => orderOf(data.schema, path)).map(section => {
      const root = treeOf(section.settings, data.schema);          // a project, an agent, a tracker and the groups in it are folds; what has no model yet stays flat
      const listKey = keyOfList([section.id]);                       // the projects: a new one is added under them
      return folded("config:" + section.id, section.title, [section.id], sizeOf(root),
                    [...root.rows.map(row), ...root.groups.map(g => group(section, g, 0)), ...(listKey ? [addForm([section.id], listKey)] : []),
                       ...(NAMED_TABLES.includes(section.id) ? [addTableForm(section.id)] : [])], section.open);
    }));
    refreshCount();
  };
  drawParts();
  const server = leaves(merged).filter(([path]) => !onPage(path));

  /** Marks each setting a refused save names (`problems`: [{path, message}] from the server) with what is wrong; a mark goes when the value is edited. Returns how many were found on the page. */
  function markProblems(problems) {
    const scope = actions.parentElement || document;
    scope.querySelectorAll(".setting.invalid").forEach(row => { row.classList.remove("invalid"); row.querySelectorAll(":scope > .field-error").forEach(e => e.remove()); });
    let marked = 0;
    for (const {path, message} of problems || []) {
      const control = scope.querySelector(`[aria-label="${CSS.escape(path.join("."))}"]`);
      const row = control && control.closest(".setting");
      if (!row) continue;
      marked++;
      row.classList.add("invalid");
      row.append(el("div", {class: "field-error", role: "alert"}, message));
      for (let d = row.closest("details"); d; d = d.parentElement && d.parentElement.closest("details")) d.open = true;          // the fold it is in is shown
      const clear = () => { row.classList.remove("invalid"); row.querySelectorAll(":scope > .field-error").forEach(e => e.remove()); };
      row.addEventListener("input", clear, {once: true});
      row.addEventListener("change", clear, {once: true});
      if (marked === 1) row.scrollIntoView({block: "center"});
    }
    return marked;
  }

  async function save(confirm) {
    review.hidden = true;
    try {
      const made = {overlay: draft, base: data.base};          // refused when something else was saved since these settings were loaded
      const r = await api("/api/settings", "POST", confirm ? {...made, confirm} : made);
      settingsNote = r.changed.length ? `Saved ${r.changed.length} change(s).` + (r.restart_pending ? " Restart to apply." : "") +
          (r.selftest_needed ? " The selftest marker is not current for these settings: run `switchyard selftest` before the next run." : "") : "Nothing changed.";
      if (!restarting) await reloadDrawer();             // sources, banner and inputs as saved
      return r;
    } catch (err) {
      if (err.status === 409 && err.body && err.body.guarded) { showReview(err.body); return null; }
      const marked = markProblems(err.body && err.body.problems);
      say(marked ? `${err.message}${marked > 1 ? ` (${marked} settings marked)` : ""}` : err.message, true);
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

  /** Asks for a restart once no run is active, or takes that back; the panel then says which it is. */
  async function whenIdle(when) {
    if (when === "idle" && !confirm("Restart once no run is active? Until then nothing starts without your click. Pending confirmations and open terminals are dropped by the restart.")) return;
    try {
      const r = await api("/api/restart", "POST", {when});
      if (r.started && r.waiting === undefined) return await reconnect(r.started);        // no run was active after all: it restarts now
      await reloadDrawer();
    } catch (err) { say(err.message, true); }
  }

  async function reconnect(started) {
    restarting = true;
    say("Restarting. This page reconnects when the server is back.");
    for (let i = 0; i < 60; i++) {
      await new Promise(r => setTimeout(r, 1000));
      try { if ((await api("/api/state")).started !== started) { location.reload(); return; } } catch { /* not back yet */ }
    }
    say("The server did not come back within a minute: check its log.", true);
  }

  async function restart() {
    if (!confirm("Restart the server now? Pending confirmations and open terminals are dropped. The page reconnects by itself.")) return;
    try {
      await reconnect((await api("/api/restart", "POST")).started);
    } catch (err) { say(err.message, true); }
  }

  restartBtn = el("button", {type: "button", onclick: restart}, "Restart now");
  const saveRestart = el("button", {type: "button", onclick: async () => {
    let r = await save(); if (r) await restart();
  }}, "Save and restart");
  const restartBox = el("div", {class: "restart-state"});          // beside the buttons, each on its own line of the bar
  const why = text => el("div", {class: "note bad"}, text);
  const RESTART_KEYS = ["restart_possible", "restart_blocker", "restart_why", "restart_note", "restart_waiting", "restart_can_wait"];
  const restartSig = d => JSON.stringify(RESTART_KEYS.map(k => d[k]));
  function drawRestart(state) {
    for (const button of [restartBtn, saveRestart]) {
      button.disabled = !state.restart_possible;
      button.title = state.restart_blocker || "";
    }
    restartBox.replaceChildren();
    if (state.restart_why) restartBox.append(why("Saved, not applied yet: " + state.restart_why));
    if (state.restart_note) restartBox.append(why("The restart that waited was not made: " + state.restart_note));
    if (state.restart_waiting) {
      restartBox.append(why("A restart is waiting for the active runs to end; nothing starts without your click meanwhile."),
                        el("button", {type: "button", onclick: () => whenIdle("cancel")}, "Cancel the waiting restart"));
    } else if (state.restart_blocker) {
      restartBox.append(why("Restart is not possible now: " + state.restart_blocker));
      if (state.restart_can_wait) restartBox.append(el("button", {type: "button", onclick: () => whenIdle("idle")}, "Restart when no run is active"));
    }
  }
  drawRestart(data);
  // Runs end and held settings apply while the panel is open: only this part is drawn again, so unsaved edits stay.
  let drawn = restartSig(data);
  const watch = setInterval(async () => {
    if (!restartBox.isConnected || restarting) return clearInterval(watch);
    try {
      const fresh = await api("/api/settings");
      if (restartSig(fresh) !== drawn) { drawn = restartSig(fresh); drawRestart(fresh); }
    } catch { /* the next look */ }
  }, 5000);
  actions.append(unsaved, status, el("button", {type: "button", onclick: () => save()}, "Save"), saveRestart, restartBtn, restartBox);
  actions.append(review);                  // the review of guarded changes is in the bar, so it is seen wherever the list is scrolled to
  return [actions,                       // the bar stays in view while the list scrolls (app.css .settings-bar)
          el("h3", null, "Configuration"),
          el("div", {class: "muted"}, "Values come from your switchyard.toml unless marked overlay. Edits are saved to an overlay beside the state; your file is never changed. " +
                                     "A value of a project that nothing sets is shown with its default and can be set here. " +
                                     "A guarded value asks you to confirm. Tool lists and the guard plugin also need `switchyard selftest` again. Projects, stages, agents, trackers, pipelines, rubrics and workflows are added and removed here; the first entry of a table that has none is written in the file."),
          data.restart_pending ? el("div", {class: "note bad"}, "Saved settings differ from the running server: restart to apply.") : null,
          parts,
          el("div", {class: "muted"}, "server (file only): " + server.map(([p, v]) => `${p[1]} = ${JSON.stringify(v)}`).join(", "))];
}

export function openSettings() {
  openDrawer("Settings", async () => {
    const [creds, config, code] = await Promise.all([api("/api/credentials"), api("/api/settings").catch(err => ({unavailable: err.message})),
                                                     api("/api/login_code").catch(err => ({set: false, error: err.message}))]);
    if (config.merged) config.file_leaves = new Map(leaves(config.file).map(([p, v]) => [p.join("\u0000"), v]));
    const configPart = [...(config.unavailable ? [el("h3", null, "Configuration"), empty(config.unavailable)] : configNodes(config)), ...loginCode(code)];
    const data = creds;
    if (!data.credentials.length) return [...configPart, el("h3", null, "Credentials"), empty("No tracker declares credentials, so there is nothing to enter here. A tracker that reads some names them in env and secrets of its [trackers.<id>] table.")];
    const trackers = [...new Set(data.credentials.flatMap(c => c.trackers))];
    const rows = new Map();
    // Only the row that changed is replaced: what is typed in the others and a Check result stay.
    const refresh = async name => {
      const fresh = (await api("/api/credentials")).credentials.find(x => x.name === name);
      const old = rows.get(name);
      if (fresh && old && old.isConnected) { const next = credentialRow(fresh, refresh); old.replaceWith(next); rows.set(name, next); }
    };
    const missing = data.credentials.filter(c => c.source === "unset").length;
    if (missing && !seenSections.has("credentials-missing")) { seenSections.add("credentials-missing"); openFolds.add("credentials"); }       // open once while one is unset
    return [...configPart,
            fold("credentials", `Credentials (${data.credentials.length - missing} set${missing ? `, ${missing} not set` : ""})`, [
              el("div", {class: "muted"}, "A secret is never shown again. Other values are shown here and are not hidden in error messages: put a token in a secret, not in a URL."),
              data.error ? el("div", {class: "bad"}, data.error + " Saving or clearing a value replaces the file.") : null,
              ...data.credentials.map(c => { const r = credentialRow(c, refresh); rows.set(c.name, r); return r; }),
              ...trackers.map(checkButton)])];
  });
}
