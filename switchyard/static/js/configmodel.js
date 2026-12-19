// What the Settings drawer knows about the config, with no DOM: which values are guarded, how the config is walked and edited, what each setting is
// called and which section it is in, and how many changes are unsaved. The page edits an overlay (state_dir/settings.json) over the owner's file;
// the guard marks here mirror switchyard/settings.py (the server decides, the page only shows the mark).

export const WORK_KINDS = ["design", "investigate", "implement", "fix", "review", "check"];

const FREE_TOP = ["usage", "limits", "ask", "term", "work"];

const FREE_PROJECT = ["tracker_project", "state_in_progress", "state_in_review", "default_kind"];

const keyOfList = path => path.length === 1 && path[0] === "projects" ? "id"
                        : path.length === 3 && path[0] === "pipelines" && path[2] === "stages" ? "name" : null;

export const sameJson = (a, b) => JSON.stringify(a) === JSON.stringify(b);

// The paths the server asks the owner to confirm even though their section is free (settings.py GUARDED_UNDER_FREE): a file the server reads, and the
// models of the quality gates.
const GUARDED_UNDER_FREE = [["usage", "claude_snapshot"], ["work", "review"], ["work", "check"]];

/** Whether saving a change to this path asks the owner to confirm it. @param {string[]} path */
export const isGuarded = path => GUARDED_UNDER_FREE.some(p => p[0] === path[0] && p[1] === path[1]) || (path[0] === "work" && path[2] === "plugins")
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
 * The sections of the drawer, in the order of how often the owner changes them (usage ceilings and the models first, what is set once last), with the
 * ones shown open. A top-level key not listed here gets a section of its own after these.
 */
const SECTIONS = [
  {id: "usage", title: "Usage limits", open: true},
  {id: "work", title: "Models and effort per kind of work", open: true},
  {id: "projects", title: "Projects", open: true},
  {id: "limits", title: "Concurrency and size limits"},
  {id: "agents", title: "Agents"},
  {id: "pipelines", title: "Pipelines and their stages"},
  {id: "workflows", title: "Design workflow"},
  {id: "rubrics", title: "Review rubrics"},
  {id: "trackers", title: "Trackers"},
  {id: "ask", title: "Ask Switchyard"},
  {id: "term", title: "Terminal"},
];

// Within a section the settings of one project, pipeline or agent stay together (in the order they came), and inside each the named ones come first.
const grouped = (list, rank) => {
  const group = path => (["projects", "pipelines", "agents", "trackers", "work", "workflows"].includes(path[0]) ? path.slice(0, 2) : path.slice(0, 1)).join("\u0000");
  const first = new Map();
  for (const [path] of list) if (!first.has(group(path))) first.set(group(path), first.size);
  return list.map((e, i) => [e, i]).sort(([a, i], [b, j]) => first.get(group(a[0])) - first.get(group(b[0])) || rank(a[0]) - rank(b[0]) || i - j).map(([e]) => e);
};

/**
 * The settings grouped into the sections, in order; a section with no setting is left out.
 * @param {[string[], any][]} all
 * @returns {{id: string, title: string, open: boolean, settings: [string[], any][]}[]}
 */
export function sectionsOf(all) {
  const known = new Set(SECTIONS.map(s => s.id));
  const extra = [...new Set(all.map(([path]) => path[0]))].filter(id => !known.has(id)).map(id => ({id, title: id, open: false}));
  const rank = path => { const i = KNOWN.findIndex(([pattern]) => matches(pattern, path)); return i < 0 ? KNOWN.length : i; };         // the named settings first, in the table's order
  return [...SECTIONS, ...extra].map(s => ({id: s.id, title: s.title, open: !!s.open,
                                            settings: grouped(all.filter(([path]) => path[0] === s.id), rank)}))
    .filter(s => s.settings.length);
}

// What the settings are called, and for the ones that are not obvious, what they do. Every hint is the config's own comment in docs/designs/switchyard.md
// section 6.1. A path is matched segment by segment, `*` for any (a project's id, a pipeline's or a stage's name).
const KNOWN = [
  ["usage.ceiling_pct.five_hour", "Ceiling, five-hour window (%)", "No new stage starts at or above this."],
  ["usage.ceiling_pct.seven_day", "Ceiling, seven-day window (%)", "No new stage starts at or above this."],
  ["usage.max_age_s", "Oldest usage reading used (seconds)", "An older reading counts as unknown."],
  ["usage.claude_snapshot", "Claude usage snapshot file", "Optional: a file your status line writes."],
  ["limits.max_parallel", "Stages at once, all projects", "Stages running at once, all projects."],
  ["limits.max_diff_bytes", "Largest diff a review reads (bytes)", "Review stages get the diff inline; a larger diff fails the stage."],
  ["agents.*.command", "Command", "Path or name on PATH."],
  ["agents.claude.guard_plugin", "Guard plugin", "Must appear in every stage's init line, or the stage is killed."],
  ["projects.*.tracker_project", null, "Passed through to the tracker adapter."],
  ["projects.*.worktree_setup", null, "Commands (argument lists) run in a new worktree, for example an install."],
  ["projects.*.auto_dispatch", "auto dispatch", "On: the scheduler starts ready, approved tasks without a click."],
  ["projects.*.default_kind", "default kind", "The pipeline for tasks the tracker does not tag with a kind."],
  ["projects.*.worktree_dir", null, "Relative to the repository."],
  ["projects.*.branch", null, "Placeholders {key} and {run8}; it must contain {run8} so every run gets a new branch."],
  ["pipelines.*.output", null, "Must contain a write stage; Switchyard pushes and opens the pull request."],
  ["work.*.model", null, "Unset means the CLI's default."],
  ["work.*.effort", null, "Unset means the CLI's default."],
  ["ask.model", "Model", "Passed as --model."],
  ["ask.max_turns", "Turn limit", "Passed as --max-turns."],
  ["ask.seconds", "Time limit (seconds)", "Wall clock; the process is killed after it."],
];

const matches = (pattern, path) => { const p = pattern.split("."); return p.length === path.length && p.every((seg, i) => seg === "*" || seg === path[i]); };

/** The words after the section: underscores are spaces, the parts joined by " · ". @param {string[]} path */
const plainRest = path => path.slice(1).map(p => p.replaceAll("_", " ")).join(" · ");

/**
 * What a setting is called in the drawer: enough of its path to tell it from the others without its parent, and never an empty text.
 * @param {string[]} path
 */
export function settingLabel(path) {
  const known = KNOWN.find(([pattern]) => matches(pattern, path));
  if (path[0] === "projects" && path.length >= 3) return `${path[1]} · ${known && known[1] ? known[1] : plainRest(["", ...path.slice(2)])}`;   // whose setting it is, first
  return (known && known[1]) || plainRest(path) || path.join(".");
}

/** What a setting does, for the ones that are not obvious; null otherwise. @param {string[]} path */
export function settingHint(path) {
  const known = KNOWN.find(([pattern]) => matches(pattern, path));
  return known ? known[2] : null;
}

/**
 * How many settings differ between the overlay as edited and as saved: a value added, changed or taken back to the file's counts once.
 * @param {any} draft
 * @param {any} saved
 */
export function changeCount(draft, saved) {
  const isKey = p => p.length >= 3 && keyOfList(p.slice(0, -2)) === p[p.length - 1];            // the id of a project in the overlay only says which one it is
  const at = root => new Map(leaves(root).filter(([p]) => !isKey(p)).map(([p, v]) => [p.join("\u0000"), JSON.stringify(v)]));
  const a = at(draft), b = at(saved);
  let n = 0;
  for (const k of new Set([...a.keys(), ...b.keys()])) if (a.get(k) !== b.get(k)) n++;
  return n;
}

/**
 * The text of a value as the drawer shows it in a box: a missing value is an empty box, never the word null.
 * @param {any} value
 */
export const valueText = value => value == null ? "" : typeof value === "string" ? value : JSON.stringify(value);

/** The mark on a setting row that says where its value comes from: only an overlay value is marked, since every other value is the file's and the mark said nothing. */
export const sourceMark = fromOverlay => fromOverlay ? "overlay" : null;
