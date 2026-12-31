// The rules of schemamodel.js: what the server's schema says of a setting.
import test from "node:test";
import assert from "node:assert/strict";
import {entryHolding, entryOf, entryReady, fieldAt, fileValueOf, newEntryFields, orderOf, referrers, unsetProjectValues, violation, widgetFor} from "../../switchyard/static/js/schemamodel.js";

const schema = {properties: {
  usage: {title: "Usage", properties: {
    ceiling_pct: {title: "Usage ceilings", properties: {five_hour: {title: "Ceiling, five-hour window (%)", description: "No new stage starts at or above this.", type: "number", exclusiveMinimum: 0, maximum: 100}}},
    max_age_s: {title: "Oldest reading", type: "integer", exclusiveMinimum: 0}}},
  limits: {title: "Limits", properties: {
    max_parallel_per_agent: {title: "Stages at once, per agent", description: "The most stages one agent runs at once.", type: "object", additionalProperties: {type: "integer", exclusiveMinimum: 0}}}}}};

test("a setting is found by its path, with its label and hint", () => {
  const found = fieldAt(schema, ["usage", "ceiling_pct", "five_hour"]);
  assert.equal(found.title, "Ceiling, five-hour window (%)");
  assert.equal(found.description, "No new stage starts at or above this.");
  assert.equal(found.field.maximum, 100);
});

test("an entry of a table of names is labelled with the table's title and its key", () => {
  const found = fieldAt(schema, ["limits", "max_parallel_per_agent", "claude"]);
  assert.equal(found.title, "Stages at once, per agent: claude");
  assert.equal(found.description, "The most stages one agent runs at once.");
  assert.equal(found.field.type, "integer");
});

const tables = {properties: {
  projects: {title: "Projects", type: "array", items: {properties: {
    id: {title: "Id", type: "string"}, repo: {title: "Repository", type: "string"},
    author: {title: "Author agent", type: "string", enum: ["claude", "codex"]},
    state_done: {title: "State after a merge", description: "What Mark done sets.", anyOf: [{type: "string"}, {type: "null"}]},
    worktree_setup: {title: "Worktree setup", type: "array", items: {type: "array", items: {type: "string"}}}}}},
  agents: {title: "Agents", type: "object", additionalProperties: {properties: {command: {title: "Command", type: "string"},
    roles: {title: "Tool lists per role", properties: {write: {title: "Write role", anyOf: [{properties: {allow: {title: "Allowed tools", type: "array", items: {type: "string"}}}}, {type: "null"}]}}}}}}}};

test("a list of tables is addressed by the id of its entry, which is a group above the setting", () => {
  const found = fieldAt(tables, ["projects", "ex", "repo"]);
  assert.equal(found.title, "Repository");
  assert.deepEqual(found.trail, [{key: "ex", title: "ex"}]);
  assert.equal(found.field.type, "string");
});

test("a table per name and a group of fields are groups above the setting, outermost first", () => {
  const found = fieldAt(tables, ["agents", "claude", "roles", "write", "allow"]);
  assert.deepEqual(found.trail, [{key: "claude", title: "claude"}, {key: "roles", title: "Tool lists per role"}, {key: "write", title: "Write role"}]);
  assert.deepEqual(fieldAt(tables, ["agents", "claude", "command"]).trail, [{key: "claude", title: "claude"}]);
  assert.deepEqual(fieldAt(schema, ["usage", "max_age_s"]).trail, []);                               // directly in its section
  assert.deepEqual(fieldAt(schema, ["limits", "max_parallel_per_agent", "claude"]).trail, []);       // an entry of scalars is a setting, not a group
});

test("a setting that may be unset is read as its type, with the setting's own label and hint", () => {
  const found = fieldAt(tables, ["projects", "ex", "state_done"]);
  assert.equal(found.field.type, "string");
  assert.equal(found.title, "State after a merge");
  assert.equal(found.description, "What Mark done sets.");
  assert.equal(fieldAt(tables, ["agents", "claude", "roles", "write", "allow"]).title, "Allowed tools");           // through a role that may be unset
});

test("the editor a setting needs follows its schema", () => {
  assert.deepEqual(widgetFor(fieldAt(tables, ["projects", "ex", "author"]).field), {kind: "choice", options: ["claude", "codex"]});
  assert.deepEqual(widgetFor(fieldAt(tables, ["agents", "claude", "roles", "write", "allow"]).field), {kind: "list"});
  assert.deepEqual(widgetFor(fieldAt(tables, ["projects", "ex", "worktree_setup"]).field), {kind: "commands"});
  assert.equal(widgetFor(fieldAt(tables, ["projects", "ex", "repo"]).field), null);
  const cards = widgetFor({type: "array", items: {properties: {name: {title: "Phase", type: "string", identity: true}, rubric: {title: "Rubric", anyOf: [{type: "string"}, {type: "null"}]}}}});
  assert.equal(cards.kind, "tables");
  assert.deepEqual(cards.fields.map(([key, f]) => [key, f.title, !!f.nullable]), [["name", "Phase", false], ["rubric", "Rubric", true]]);         // each field as the card shows it
  assert.deepEqual(widgetFor({title: "Id", type: "string", identity: true}), {kind: "identity"});
  assert.deepEqual(widgetFor({title: "Tracker", type: "string", refers_to: "trackers"}), {kind: "reference", table: "trackers", also: [], here: false});
  assert.deepEqual(widgetFor({title: "Agent", anyOf: [{type: "string", enum: ["a"]}, {type: "null"}], refers_to: "agents", also: ["author"]}), {kind: "reference", table: "agents", also: ["author"], here: false});          // a reference wins over its enum
  assert.equal(widgetFor(fieldAt(schema, ["usage", "max_age_s"]).field), null);
});

test("a setting that may be unset says so, and a table inside the same entry is a reference of its own kind", () => {
  assert.equal(fieldAt(tables, ["projects", "ex", "state_done"]).field.nullable, true);
  assert.equal(fieldAt(tables, ["projects", "ex", "repo"]).field.nullable, undefined);
  assert.equal(widgetFor({type: "string", refers_to: "stages", here: true}).here, true);
});

test("a path the schema does not know is null, as is a missing schema", () => {
  assert.equal(fieldAt(schema, ["agents", "claude", "command"]), null);
  assert.equal(fieldAt(schema, ["usage", "nope"]), null);
  assert.equal(fieldAt(undefined, ["usage"]), null);
});

test("a number outside what the schema allows is refused with the reason", () => {
  const ceiling = fieldAt(schema, ["usage", "ceiling_pct", "five_hour"]).field;
  assert.equal(violation(ceiling, 80), null);
  assert.equal(violation(ceiling, 100), null);
  assert.match(violation(ceiling, 0), /above 0/);
  assert.match(violation(ceiling, 101), /at most 100/);
  const age = fieldAt(schema, ["usage", "max_age_s"]).field;
  assert.match(violation(age, 1.5), /whole number/);
  assert.equal(violation(age, 900), null);
});

test("the settings of a table sort in the order its model declares them, whatever order they arrive in", () => {
  const order = path => orderOf(schema, path);
  assert.ok(order(["usage", "ceiling_pct", "five_hour"]) < order(["usage", "max_age_s"]));
  assert.ok(order(["usage"]) < order(["limits"]));
  assert.equal(order(["agents", "claude", "command"]), 0);                         // not in the schema: it keeps the order it came in
  const inTables = path => orderOf(tables, path);
  assert.ok(inTables(["projects", "ex", "id"]) < inTables(["projects", "ex", "repo"]));          // through the id of a project
  assert.ok(inTables(["agents", "claude", "command"]) < inTables(["agents", "claude", "roles", "write", "allow"]));          // through the name of an agent
});

const stageSchema = {properties: {pipelines: {additionalProperties: {title: "Pipeline", properties: {
  proposals_from: {title: "Follow-ups read from", anyOf: [{type: "string", refers_to: "stages", here: true}, {type: "null"}]},
  stages: {title: "Stages", type: "array", items: {title: "Stage", type: "object", required: ["name", "role", "caps"], properties: {
    name: {title: "Name", type: "string", identity: true},
    role: {title: "Role", enum: ["write", "read"]},
    caps: {title: "Caps", type: "object", required: ["turns", "seconds"], properties: {
      turns: {title: "Turns", type: "integer", exclusiveMinimum: 0}, seconds: {title: "Seconds", type: "integer", exclusiveMinimum: 0}}},
    when: {title: "Runs", enum: ["always"]}}}}}}}}};

test("a new entry is asked for the fields its model requires, a nested group flattened", () => {
  const item = stageSchema.properties.pipelines.additionalProperties.properties.stages.items;
  const fields = newEntryFields(item);
  assert.deepEqual(fields.map(f => [f.path.join("."), f.initial]), [["name", ""], ["role", "write"], ["caps.turns", ""], ["caps.seconds", ""]]);     // a choice starts at its first value; the optional `when` is not asked
  const values = {name: "review", role: "read", "caps.turns": "30", "caps.seconds": "600"};
  assert.equal(entryReady(fields, values), true);
  assert.equal(entryReady(fields, {...values, "caps.turns": "0"}), false);          // the schema's bound
  assert.equal(entryReady(fields, {...values, name: ""}), false);
  assert.deepEqual(entryOf(fields, values), {name: "review", role: "read", caps: {turns: 30, seconds: 600}});
});

test("the settings that name an entry are found, a reference to the stages of the same pipeline only inside it", () => {
  const rows = [[["pipelines", "a", "proposals_from"], "fix"], [["pipelines", "b", "proposals_from"], "fix"], [["pipelines", "a", "stages", "fix", "role"], "fix"]];
  assert.deepEqual(referrers(stageSchema, rows, "stages", "fix", ["pipelines", "a"]), [["pipelines", "a", "proposals_from"]]);
  assert.deepEqual(referrers(stageSchema, rows, "stages", "other", ["pipelines", "a"]), []);
});

test("a reference to the stages of the same pipeline is offered from that pipeline, on the pipeline and on one of its stages", () => {
  assert.deepEqual(entryHolding(["pipelines", "a", "proposals_from"], "stages"), ["pipelines", "a"]);
  assert.deepEqual(entryHolding(["pipelines", "a", "stages", "fix", "continues"], "stages"), ["pipelines", "a"]);
  assert.deepEqual(entryHolding(["pipelines", "stages", "proposals_from"], "stages"), ["pipelines", "stages"]);          // a pipeline of that name
});

test("a tracker's command is a list that needs at least one non-empty word, and starts empty", () => {
  const item = {required: ["command"], properties: {command: {title: "Command", type: "array", minItems: 1, items: {type: "string", minLength: 1}}, env: {type: "array", items: {type: "string"}}}};
  const fields = newEntryFields(item);
  assert.deepEqual(fields.map(f => [f.path, f.initial]), [[["command"], []]]);
  assert.equal(entryReady(fields, {command: []}), false);
  assert.equal(entryReady(fields, {command: [""]}), false);
  assert.equal(entryReady(fields, {command: ["adapter", "--x"]}), true);
  assert.deepEqual(entryOf(fields, {command: ["adapter"]}), {command: ["adapter"]});
});

test("a pipeline's form asks for its caps and its first stage, and builds the stage as the first of a list", () => {
  const caps = {type: "object", required: ["turns", "seconds"], properties: {turns: {type: "integer", minimum: 1}, seconds: {type: "integer", minimum: 1}}};
  const item = {required: ["output", "run_caps", "stages"], properties: {
    output: {type: "string", enum: ["pr", "report", "design"]},
    run_caps: caps,
    stages: {type: "array", minItems: 1, items: {type: "object", required: ["name", "role", "caps"], properties: {name: {type: "string"}, role: {type: "string", enum: ["write", "read"]}, caps}}},
  }};
  const fields = newEntryFields(item);
  assert.deepEqual(fields.map(f => f.path.join(".")), ["output", "run_caps.turns", "run_caps.seconds", "stages.0.name", "stages.0.role", "stages.0.caps.turns", "stages.0.caps.seconds"]);
  const values = {"output": "pr", "run_caps.turns": "30", "run_caps.seconds": "300", "stages.0.name": "write", "stages.0.role": "write", "stages.0.caps.turns": "10", "stages.0.caps.seconds": "100"};
  assert.equal(entryReady(fields, values), true);
  assert.equal(entryReady(fields, {...values, "stages.0.name": ""}), false);
  assert.deepEqual(entryOf(fields, values), {output: "pr", run_caps: {turns: 30, seconds: 300}, stages: [{name: "write", role: "write", caps: {turns: 10, seconds: 100}}]});
});

test("a name another setting holds inside a list of tables, such as a workflow's phase, is found as a referrer", () => {
  const schema = {properties: {
    pipelines: {additionalProperties: {type: "object", properties: {output: {type: "string"}}}},
    workflows: {additionalProperties: {type: "object", properties: {phases: {type: "array", items: {type: "object", properties: {name: {type: "string"}, pipeline: {type: "string", refers_to: "pipelines"}}}}}}},
  }};
  const rows = [[["pipelines", "docs", "output"], "design"], [["workflows", "flow", "phases"], [{name: "design", pipeline: "docs"}, {name: "implement", pipeline: "deliver"}]]];
  assert.deepEqual(referrers(schema, rows, "pipelines", "docs", []), [["workflows", "flow", "phases", "0", "pipeline"]]);
  assert.deepEqual(referrers(schema, rows, "pipelines", "nope", []), []);
});

test("a project or retention value the file does not set is the model's default without the overlay", () => {
  const file = new Map([["projects\u0000a\u0000auto_dispatch", true]]);
  const flag = {type: "boolean", default: false};
  assert.equal(fileValueOf(["projects", "a", "auto_dispatch"], false, flag, file), true);
  assert.equal(fileValueOf(["projects", "b", "auto_dispatch"], true, flag, file), false);
  assert.equal(fileValueOf(["retention", "events_days"], 5, {type: "integer", default: 30}, file), 30);
  assert.equal(fileValueOf(["usage", "max_age_s"], 5, {type: "integer", default: 30}, file), 5);
  assert.equal(fileValueOf(["assistant", "model"], "opus", {type: "string", default: "sonnet"}, file), "sonnet");
  assert.equal(fileValueOf(["projects", "b", "x"], "shown", undefined, file), "shown");
});

test("a public origin the file does not set is unset without the overlay, so that emptying its box takes it out", () => {
  const path = ["server", "public_origin"], field = {anyOf: [{type: "string"}, {type: "null"}], default: null};
  assert.equal(fileValueOf(path, "https://overlay.example", field, new Map()), null);
  assert.equal(fileValueOf(path, "https://overlay.example", field, new Map([["server\u0000public_origin", "https://file.example"]])), "https://file.example");
});

test("the values of a project that nothing sets are offered at any depth, with the model's default", () => {
  const schema = {properties: {projects: {type: "array", items: {properties: {
    id: {type: "string"},
    auto_dispatch: {type: "boolean", default: false},
    state_done: {anyOf: [{type: "string"}, {type: "null"}], default: null},
    worktree_setup: {type: "array", items: {type: "array", items: {type: "string"}}, default: []},
    tests: {anyOf: [{properties: {kind: {type: "string", const: "process", default: "process"}, command: {type: "array", items: {type: "string"}},
                                  timeout_s: {type: "integer", default: 600}}}, {type: "null"}], default: null}}}}}};
  const rows = [[["projects", "a", "id"], "a"], [["projects", "b", "id"], "b"], [["projects", "b", "auto_dispatch"], true], [["projects", "b", "tests", "command"], ["t"]]];
  assert.deepEqual(unsetProjectValues(rows, schema).map(([p, v]) => [p.join("."), v]), [
    ["projects.a.auto_dispatch", false], ["projects.a.state_done", null], ["projects.a.worktree_setup", []], ["projects.a.tests.command", []], ["projects.a.tests.timeout_s", 600],
    ["projects.b.state_done", null], ["projects.b.worktree_setup", []], ["projects.b.tests.timeout_s", 600]]);
});
