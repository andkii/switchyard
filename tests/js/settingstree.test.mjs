// The rules of settingstree.js: the settings of a section under the groups they belong to.
import test from "node:test";
import assert from "node:assert/strict";
import {sizeOf, treeOf} from "../../switchyard/static/js/settingstree.js";

const schema = {properties: {
  projects: {title: "Projects", type: "array", items: {properties: {id: {title: "Id", type: "string"}, repo: {title: "Repository", type: "string"}}}},
  agents: {title: "Agents", type: "object", additionalProperties: {properties: {command: {title: "Command", type: "string"},
    roles: {title: "Tool lists per role", properties: {write: {title: "Write role", properties: {allow: {title: "Allowed tools", type: "array", items: {type: "string"}}}}}}}}}}};

test("the settings of a list of tables are grouped by entry, in the order they came", () => {
  const rows = [[["projects", "a", "id"], "a"], [["projects", "a", "repo"], "/a"], [["projects", "b", "id"], "b"], [["projects", "b", "repo"], "/b"]];
  const root = treeOf(rows, schema);
  assert.equal(root.rows.length, 0);
  assert.deepEqual(root.groups.map(g => [g.title, g.rows.length]), [["a", 2], ["b", 2]]);
});

test("a group of fields inside an entry is a group inside that entry's group", () => {
  const rows = [[["agents", "claude", "command"], "claude"], [["agents", "claude", "roles", "write", "allow"], ["Read"]], [["agents", "codex", "command"], "codex"]];
  const root = treeOf(rows, schema);
  const claude = root.groups[0];
  assert.deepEqual(claude.rows.map(([p]) => p.join(".")), ["agents.claude.command"]);
  assert.deepEqual(claude.groups.map(g => g.title), ["Tool lists per role"]);
  assert.deepEqual(claude.groups[0].groups.map(g => g.title), ["Write role"]);
  assert.equal(sizeOf(claude), 2);          // its own setting and the one group, not the settings inside that group
  assert.equal(sizeOf(root), 2);            // the two agents, not their settings
});

test("a setting the schema does not know stays flat in the section", () => {
  const root = treeOf([[["pipelines", "deliver", "output"], "pr"]], schema);
  assert.equal(root.rows.length, 1);
  assert.equal(root.groups.length, 0);
  assert.equal(treeOf([[["projects", "a", "id"], "a"]], undefined).rows.length, 1);
});
