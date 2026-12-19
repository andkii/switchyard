// The rules of schemamodel.js: what the server's schema says of a setting.
import test from "node:test";
import assert from "node:assert/strict";
import {fieldAt, orderOf, violation} from "../../switchyard/static/js/schemamodel.js";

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
});
