// The rules of configmodel.js: what is guarded, how the config is walked and edited, names, sections and the count of unsaved changes.
import test from "node:test";
import assert from "node:assert/strict";
import {changeCount, deleteIn, editSetting, withEntry, withTableEntry, withoutEntry, withoutTableEntry, isGuarded, leaves, onPage, sectionsOf, setIn, settingLabel, sourceMark, unsetRetention, valueText} from "../../switchyard/static/js/configmodel.js";

const config = {usage: {ceiling_pct: {five_hour: 80, seven_day: 85}, max_age_s: 900},
                work: {design: {model: "opus", effort: null}},
                projects: [{id: "a", repo: "/a", auto_dispatch: false}, {id: "b", repo: "/b"}],
                pipelines: {deliver: {output: "pr", stages: [{name: "author", caps: {turns: 5}}]}},
                trackers: {plane: {command: ["plane"]}}};
const paths = root => leaves(root).map(([p]) => p.join("."));

test("the config is walked down tables and down the keyed lists, a list of values is one value", () => {
  assert.deepEqual(paths(config), ["usage.ceiling_pct.five_hour", "usage.ceiling_pct.seven_day", "usage.max_age_s", "work.design.model", "work.design.effort",
    "projects.a.id", "projects.a.repo", "projects.a.auto_dispatch", "projects.b.id", "projects.b.repo", "pipelines.deliver.output",
    "pipelines.deliver.stages.author.name", "pipelines.deliver.stages.author.caps.turns", "trackers.plane.command"]);
});

test("setIn makes the path and deleteIn takes it back, dropping what is left empty", () => {
  const draft = {};
  setIn(draft, ["projects", "a", "auto_dispatch"], true);
  setIn(draft, ["usage", "ceiling_pct", "five_hour"], 70);
  assert.deepEqual(draft, {projects: [{id: "a", auto_dispatch: true}], usage: {ceiling_pct: {five_hour: 70}}});
  deleteIn(draft, ["projects", "a", "auto_dispatch"]);
  deleteIn(draft, ["usage", "ceiling_pct", "five_hour"]);
  assert.deepEqual(draft, {});
});

test("typing what the file has, or clearing a value that had none, takes a setting out of the overlay", () => {
  const path = ["projects", "a", "state_done"], set = {projects: [{id: "a", state_done: "Shipped"}]};
  const edit = (value, of) => { const draft = JSON.parse(JSON.stringify(set)); editSetting(draft, path, value, of); return draft; };
  assert.deepEqual(edit("", {fileValue: null, nullable: true}), {});
  assert.deepEqual(edit("Done", {fileValue: "Done", nullable: true}), {});
  assert.deepEqual(edit("", {fileValue: "Done", nullable: true}), {projects: [{id: "a", state_done: null}]});
  assert.deepEqual(edit("Closed", {fileValue: null, nullable: true}), {projects: [{id: "a", state_done: "Closed"}]});
  assert.deepEqual(edit("", {fileValue: null, nullable: true, added: true}), {projects: [{id: "a", state_done: null}]});
  assert.deepEqual(edit("", {fileValue: "x"}), {projects: [{id: "a", state_done: ""}]});
});

test("what the server asks to confirm is marked", () => {
  for (const p of [["projects", "a", "repo"], ["agents", "claude", "command"], ["usage", "claude_snapshot"], ["work", "review", "model"], ["work", "check", "effort"],
                   ["work", "design", "plugins", "x@y"], ["pipelines", "deliver", "output"], ["trackers", "plane", "command"]]) assert.equal(isGuarded(p), true, p.join("."));
  for (const p of [["usage", "ceiling_pct", "five_hour"], ["usage", "max_age_s"], ["limits", "max_parallel"], ["assistant", "model"], ["work", "design", "model"],
                   ["projects", "a", "auto_dispatch".replace("auto_dispatch", "default_kind")], ["projects", "a", "tracker_project"]]) assert.equal(isGuarded(p), false, p.join("."));
});

test("the tracker project of a trusted tracker is marked", () => {
  const path = ["projects", "a", "tracker_project"];
  assert.equal(isGuarded(path, {projects: [{id: "a", trust_tracker: true}]}), true);
  assert.equal(isGuarded(path, {projects: [{id: "a", trust_tracker: false}, {id: "b", trust_tracker: true}]}), false);
});

test("of [server] the drawer edits the public origin and the local network switch only, guarded, in their own section", () => {
  const all = leaves({server: {port: 8790, state_dir: "/s", public_origin: "https://a.example", local_network: true}, usage: {max_age_s: 900}}).filter(([p]) => onPage(p));
  assert.deepEqual(all.map(([p]) => p.join(".")), ["server.public_origin", "server.local_network", "usage.max_age_s"]);
  assert.equal(isGuarded(["server", "public_origin"]), true);
  assert.equal(isGuarded(["server", "local_network"]), true);
  assert.equal(sectionsOf(all).find(s => s.id === "server").title, "Remote access");
});

test("a setting the schema does not know is named by its path after the section, never by an empty text", () => {
  assert.equal(settingLabel(["laws", "repo"]), "repo");
  assert.equal(settingLabel(["pipelines", "deliver", "stages", "author", "caps", "turns"]), "deliver · stages · author · caps · turns");
  assert.equal(settingLabel(["x"]), "x");
  for (const [path] of leaves(config)) assert.doesNotMatch(settingLabel(path), /null|undefined|object Object/, path.join("."));
});

test("the sections are in order of use, a key that is not listed gets its own at the end, an empty one is left out", () => {
  const all = [...leaves(config), [["zzz", "k"], 1]];
  assert.deepEqual(sectionsOf(all).map(s => s.id), ["usage", "work", "projects", "pipelines", "trackers", "zzz"]);
  assert.deepEqual(sectionsOf(all).filter(s => s.open).map(s => s.id), ["usage", "work", "projects"]);
  assert.equal(sectionsOf(all).find(s => s.id === "usage").settings.length, 3);
  assert.deepEqual(sectionsOf([]), []);
  const reversed = {usage: {max_age_s: 900, ceiling_pct: {five_hour: 80}}};
  const order = path => ({"usage.ceiling_pct.five_hour": 1, "usage.ceiling_pct.seven_day": 2, "usage.max_age_s": 3})[path.join(".")] || 0;                // schemamodel.js orderOf, as the schema declares
  assert.deepEqual(sectionsOf(leaves(reversed), order)[0].settings.map(([p]) => p.slice(1).join(".")), ["ceiling_pct.five_hour", "max_age_s"]);          // whatever order the server sent them in
  const two = {projects: [{id: "a", repo: "/a"}, {id: "b", repo: "/b", auto_dispatch: true}, {id: "c", auto_dispatch: false}]};
  assert.deepEqual(sectionsOf(leaves(two))[0].settings.map(([p]) => p.slice(1).join(".")), ["a.id", "a.repo", "b.id", "b.repo", "b.auto_dispatch", "c.id", "c.auto_dispatch"]);   // one project's settings stay together
  assert.deepEqual(sectionsOf(leaves(config), order).find(s => s.id === "usage").settings.map(([p]) => p.slice(1).join(".")), ["ceiling_pct.five_hour", "ceiling_pct.seven_day", "max_age_s"]);   // the ceilings come first
  assert.deepEqual(sectionsOf(leaves(config)).find(s => s.id === "projects").settings.map(([p]) => p.slice(2).join(".")), ["id", "repo", "auto_dispatch", "id", "repo"]);
});

test("unsaved changes are counted once per setting, a value put back is not one", () => {
  const saved = {usage: {max_age_s: 600}};
  assert.equal(changeCount(saved, saved), 0);
  assert.equal(changeCount({usage: {max_age_s: 600, ceiling_pct: {five_hour: 70}}}, saved), 1);
  assert.equal(changeCount({usage: {max_age_s: 700, ceiling_pct: {five_hour: 70}}, projects: [{id: "a", auto_dispatch: true}]}, saved), 3);
  const draft = {usage: {max_age_s: 700, ceiling_pct: {five_hour: 70}}, projects: [{id: "a", auto_dispatch: true}]};
  assert.equal(changeCount(draft, saved, ["usage"]), 2);                                // under a section, a group, an entry
  assert.equal(changeCount(draft, saved, ["usage", "ceiling_pct"]), 1);
  assert.equal(changeCount(draft, saved, ["projects", "a"]), 1);
  assert.equal(changeCount(draft, saved, ["projects", "b"]), 0);
  assert.equal(changeCount({}, saved), 1);                                       // taken back to the file's value
});

test("a missing value is an empty box, never the word null", () => {
  assert.equal(valueText(null), "");
  assert.equal(valueText(undefined), "");
  assert.equal(valueText("x"), "x");
  assert.equal(valueText(5), "5");
  assert.equal(valueText(["a"]), '["a"]');
});

test("only a value from the overlay is marked", () => {
  assert.equal(sourceMark(true), "overlay");
  assert.equal(sourceMark(false), null);
});

test("an entry is added to and taken out of a keyed list on a copy", () => {
  const before = {projects: [{id: "a"}], pipelines: {deliver: {stages: [{name: "author"}]}}};
  const added = withEntry(before, ["pipelines", "deliver", "stages"], "name", {name: "review", role: "read"});
  assert.deepEqual(added.pipelines.deliver.stages.map(s => s.name), ["author", "review"]);
  assert.deepEqual(before.pipelines.deliver.stages.map(s => s.name), ["author"]);                  // the argument is not changed
  assert.deepEqual(withEntry(before, ["projects"], "id", {id: "b"}).projects.map(p => p.id), ["a", "b"]);
  assert.deepEqual(withoutEntry(added, ["pipelines", "deliver", "stages"], "name", "author").pipelines.deliver.stages.map(s => s.name), ["review"]);
  assert.deepEqual(withoutEntry(before, ["projects"], "id", "a").projects, []);
});

test("a table entry is added and taken out of a copy, the original untouched", () => {
  const before = {agents: {claude: {command: "claude"}}};
  const added = withTableEntry(before, "agents", "codex", {command: "codex"});
  assert.deepEqual(Object.keys(added.agents), ["claude", "codex"]);
  assert.deepEqual(Object.keys(before.agents), ["claude"]);
  assert.deepEqual(withTableEntry({}, "trackers", "t", {command: ["x"]}), {trackers: {t: {command: ["x"]}}});
  assert.deepEqual(Object.keys(withoutTableEntry(added, "agents", "claude").agents), ["codex"]);
  assert.deepEqual(withoutTableEntry({}, "agents", "claude"), {});
});

test("a [retention] setting that nobody set is a row at the model's default, in its own section", () => {
  const schema = {properties: {retention: {properties: {run_files_days: {default: 30}, events_days: {default: 180}, log_max_mb: {default: 50}}}}};
  const none = unsetRetention(leaves(config), schema);
  assert.deepEqual(none, [[["retention", "run_files_days"], 30], [["retention", "events_days"], 180], [["retention", "log_max_mb"], 50]]);
  assert.equal(sectionsOf([...leaves(config), ...none]).find(s => s.id === "retention").settings.length, 3);
  assert.deepEqual(unsetRetention(leaves({retention: {events_days: 0}}), schema).map(([p]) => p[1]), ["run_files_days", "log_max_mb"]);
});
