// The rules of configmodel.js: what is guarded, how the config is walked and edited, names, sections and the count of unsaved changes.
import test from "node:test";
import assert from "node:assert/strict";
import {changeCount, deleteIn, isGuarded, leaves, sectionsOf, setIn, settingHint, settingLabel, sourceMark, valueText} from "../../switchyard/static/js/configmodel.js";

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

test("what the server asks to confirm is marked", () => {
  for (const p of [["projects", "a", "repo"], ["agents", "claude", "command"], ["usage", "claude_snapshot"], ["work", "review", "model"], ["work", "check", "effort"],
                   ["work", "design", "plugins", "x@y"], ["pipelines", "deliver", "output"], ["trackers", "plane", "command"]]) assert.equal(isGuarded(p), true, p.join("."));
  for (const p of [["usage", "ceiling_pct", "five_hour"], ["usage", "max_age_s"], ["limits", "max_parallel"], ["ask", "model"], ["work", "design", "model"],
                   ["projects", "a", "auto_dispatch".replace("auto_dispatch", "default_kind")], ["projects", "a", "tracker_project"]]) assert.equal(isGuarded(p), false, p.join("."));
});

test("a setting is named so it can be told from the others", () => {
  assert.equal(settingLabel(["usage", "ceiling_pct", "five_hour"]), "ceiling pct · five hour");          // a modelled table is named by the schema's title instead
  assert.equal(settingLabel(["work", "design", "model"]), "design · model");
  assert.equal(settingLabel(["pipelines", "deliver", "stages", "author", "caps", "turns"]), "deliver · stages · author · caps · turns");
  assert.equal(settingLabel(["agents", "claude", "guard_plugin"]), "claude · guard plugin");        // a modelled table is named by the schema's title instead
  assert.equal(settingLabel(["x"]), "x");
  for (const [path] of leaves(config)) assert.doesNotMatch(settingLabel(path), /null|undefined|object Object/, path.join("."));
});

test("only the settings that need it carry a hint", () => {
  assert.equal(settingHint(["usage", "max_age_s"]), null);                                               // a modelled table's hint is the schema's
  assert.match(settingHint(["pipelines", "deliver", "output"]), /write stage/);
  assert.equal(settingHint(["projects", "a", "id"]), null);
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
