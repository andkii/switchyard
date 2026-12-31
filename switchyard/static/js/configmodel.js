// What the Settings drawer knows about the config, with no DOM: which values are guarded, how the config is walked and edited, what each setting is
// called and which section it is in, and how many changes are unsaved. The page edits an overlay (state_dir/settings.json) over the owner's file;
// the guard marks here mirror switchyard/settings.py (the server decides, the page only shows the mark).

export const WORK_KINDS = ["design", "investigate", "implement", "fix", "review", "check"];

const FREE_TOP = ["usage", "limits", "ask", "assistant", "term", "work", "retention"];

const FREE_PROJECT = ["tracker_project", "state_in_progress", "state_in_review", "default_kind"];

export const keyOfList = path => path.length === 1 && path[0] === "projects" ? "id"
                        : path.length === 3 && path[0] === "pipelines" && path[2] === "stages" ? "name" : null;          // settings.KEYED; a test compares the two

export const sameJson = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// The paths the server asks the owner to confirm even though their section is free (settings.py GUARDED_UNDER_FREE): a file the server reads, and the
// models of the quality gates.
const GUARDED_UNDER_FREE = [["usage", "claude_snapshot"], ["work", "review"], ["work", "check"]];

// `tracker_project` of a project whose `trust_tracker` is on: the owner's statement was about that tracker project (settings.changes)
const vouched = (path, config) => path[0] === "projects" && path[2] === "tracker_project" && !!config?.projects?.some(p => p.id === path[1] && p.trust_tracker);

/** Whether saving a change to this path asks the owner to confirm it. @param {string[]} path @param {any} [config] the merged config */
export const isGuarded = (path, config) => vouched(path, config) || GUARDED_UNDER_FREE.some(p => p[0] === path[0] && p[1] === path[1]) || (path[0] === "work" && path[2] === "plugins")
  || !(FREE_TOP.includes(path[0]) || (path[0] === "projects" && path.length >= 3 && FREE_PROJECT.includes(path[2])));


// Every value of the config as [path, value]: tables go down, the keyed lists go down by their key.
export function leaves(value, path = [], out = []) {
  const key = Array.isArray(value) ? keyOfList(path) : null;
  if (key && value.every(e => e && typeof e === "object")) for (const e of value) leaves(e, [...path, String(e[key])], out);
  else if (value && typeof value === "object" && !Array.isArray(value)) { for (const [k, v] of Object.entries(value)) leaves(v, [...path, k], out); }
  else out.push([path, value]);
  return out;
}

export function setIn(root, path, value) {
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
export function deleteIn(root, path) {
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

/**
 * A value typed into the drawer, put into the overlay. The file's value again, or a value cleared that had none, takes the setting out of the overlay;
 * an entry added in this edit has no file value, so it keeps what is typed.
 * @param {any} draft
 * @param {string[]} path
 * @param {any} value
 * @param {{fileValue: any, nullable?: boolean, added?: boolean}} of
 */
export function editSetting(draft, path, value, {fileValue, nullable, added}) {
  if (!added && (sameJson(value, fileValue) || (value === "" && fileValue === null))) deleteIn(draft, path);
  else if (value === "" && (nullable || path[0] === "work")) setIn(draft, path, null);          // a cleared model or effort takes the value away (null), it is not an empty one
  else setIn(draft, path, value);
}

/**
 * The sections of the drawer, in the order of how often the owner changes them (usage ceilings and the models first, what is set once last), with the
 * ones shown open. A top-level key not listed here gets a section of its own after these.
 */
const SECTIONS = [
  {id: "usage", title: "Usage limits", open: true},
  {id: "work", title: "Models and effort per kind of work", open: true},
  {id: "projects", title: "Projects", open: true},
  {id: "limits", title: "Concurrency and size limits"},
  {id: "retention", title: "Retention"},
  {id: "agents", title: "Agents"},
  {id: "pipelines", title: "Pipelines and their stages"},
  {id: "workflows", title: "Design workflow"},
  {id: "rubrics", title: "Review rubrics"},
  {id: "trackers", title: "Trackers"},
  {id: "ask", title: "Ask Switchyard"},
  {id: "assistant", title: "Assistant"},
  {id: "term", title: "Terminal"},
  {id: "server", title: "Remote access"},
];

/** Whether the drawer edits this setting: of [server] only `public_origin` and `local_network` (settings.py OVERLAY_SERVER); the rest is set in the file. @param {string[]} path */
export const onPage = path => path[0] !== "server" || path[1] === "public_origin" || path[1] === "local_network";

// Within a section the settings of one project, pipeline or agent stay together (in the order they came), and inside each the named ones come first.
const grouped = (list, rank) => {
  const group = path => (["projects", "pipelines", "agents", "trackers", "work", "workflows", "rubrics"].includes(path[0]) ? path.slice(0, 2) : path.slice(0, 1)).join("\u0000");
  const first = new Map();
  for (const [path] of list) if (!first.has(group(path))) first.set(group(path), first.size);
  return list.map((e, i) => [e, i]).sort(([a, i], [b, j]) => first.get(group(a[0])) - first.get(group(b[0])) || rank(a[0]) - rank(b[0]) || i - j).map(([e]) => e);
};

/**
 * The settings of [retention] that neither the file nor the overlay sets, each at the model's default: they delete although nobody wrote them, so the page
 * shows them to be changed.
 * @param {[string[], any][]} all
 * @param {{properties?: Record<string, any>} | undefined} schema the schema the server sends
 * @returns {[string[], any][]}
 */
export function unsetRetention(all, schema) {
  const fields = schema?.properties?.retention?.properties || {};
  return Object.entries(fields).filter(([key]) => !all.some(([path]) => path[0] === "retention" && path[1] === key))
    .map(([key, field]) => /** @type {[string[], any]} */ ([["retention", key], field.default]));
}

/**
 * The settings grouped into the sections, in order; a section with no setting is left out.
 * @param {[string[], any][]} all
 * @param {(path: string[]) => number} [order] where a setting stands among its siblings in the schema (schemamodel.js orderOf)
 * @returns {{id: string, title: string, open: boolean, settings: [string[], any][]}[]}
 */
export function sectionsOf(all, order = () => 0) {
  const known = new Set(SECTIONS.map(s => s.id));
  const extra = [...new Set(all.map(([path]) => path[0]))].filter(id => !known.has(id)).map(id => ({id, title: id, open: false}));
  const rank = order;                                                  // within a group, in the order the model declares the settings
  return [...SECTIONS, ...extra].map(s => ({id: s.id, title: s.title, open: !!s.open,
                                            settings: grouped(all.filter(([path]) => path[0] === s.id), rank)}))
    .filter(s => s.settings.length);
}

/** The words after the section: underscores are spaces, the parts joined by " · ". @param {string[]} path */
const plainRest = path => path.slice(1).map(p => p.replaceAll("_", " ")).join(" · ");

/**
 * What a setting is called when the server's schema does not know it (a table that has no model): its path after the section, never an empty text.
 * @param {string[]} path
 */
export const settingLabel = path => plainRest(path) || path.join(".");

/**
 * The settings that differ between the overlay as edited and as saved: a value added, changed or taken back to the file's counts once.
 * @param {any} draft
 * @param {any} saved
 * @returns {string[][]}
 */
function changedPaths(draft, saved) {
  const isKey = p => p.length >= 3 && keyOfList(p.slice(0, -2)) === p[p.length - 1];            // the id of a project in the overlay only says which one it is
  const at = root => new Map(leaves(root).filter(([p]) => !isKey(p)).map(([p, v]) => [p.join("\u0000"), [p, JSON.stringify(v)]]));
  const a = at(draft), b = at(saved);
  return [...new Set([...a.keys(), ...b.keys()])].filter(k => (a.get(k) || [])[1] !== (b.get(k) || [])[1]).map(k => (a.get(k) || b.get(k))[0]);
}

/**
 * How many settings differ between the overlay as edited and as saved, in all of it or under a group.
 * @param {any} draft
 * @param {any} saved
 * @param {string[]} [under] only the settings below this path
 */
export function changeCount(draft, saved, under = []) {
  return changedPaths(draft, saved).filter(p => under.every((k, i) => p[i] === k)).length;
}

/**
 * The text of a value as the drawer shows it in a box: a missing value is an empty box, never the word null.
 * @param {any} value
 */
export const valueText = value => value == null ? "" : typeof value === "string" ? value : JSON.stringify(value);

/** The mark on a setting row that says where its value comes from: only an overlay value is marked, since every other value is the file's and the mark said nothing. */
export const sourceMark = fromOverlay => fromOverlay ? "overlay" : null;

/**
 * The config with an entry added to, or taken out of, the keyed list at `listPath` (copies; the argument is not changed). The tables above a keyed list are
 * tables of names (`pipelines.<name>`), so the list's parent is reached by plain keys. An entry that is already there is replaced.
 * @param {any} root
 * @param {string[]} listPath
 * @param {string} key the name of the list's identity field
 * @param {any} entry
 */
export function withEntry(root, listPath, key, entry) {
  const out = JSON.parse(JSON.stringify(root));
  const parent = listPath.slice(0, -1).reduce((node, step) => node[step], out);
  const name = listPath[listPath.length - 1];
  const list = Array.isArray(parent[name]) ? parent[name] : (parent[name] = []);
  const at = list.findIndex(e => e[key] === entry[key]);
  if (at >= 0) list[at] = entry; else list.push(entry);
  return out;
}

/** @param {any} root @param {string} table a table of named entries (agents, trackers) @param {string} name @param {any} entry */
export function withTableEntry(root, table, name, entry) {
  const out = JSON.parse(JSON.stringify(root));
  out[table] = Object.assign(out[table] || {}, {[name]: entry});
  return out;
}

/** @param {any} root @param {string} table @param {string} name */
export function withoutTableEntry(root, table, name) {
  const out = JSON.parse(JSON.stringify(root));
  if (out[table]) delete out[table][name];
  return out;
}

/** @param {any} root @param {string[]} listPath @param {string} key @param {string} identity the identity of the entry to take out */
export function withoutEntry(root, listPath, key, identity) {
  const out = JSON.parse(JSON.stringify(root));
  const parent = listPath.slice(0, -1).reduce((node, step) => node[step], out);
  const name = listPath[listPath.length - 1];
  parent[name] = parent[name].filter(e => e[key] !== identity);
  return out;
}
