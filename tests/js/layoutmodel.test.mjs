import test from "node:test";
import assert from "node:assert/strict";
import {droppedOn, droppedOnBoard, leaves, normalized, resized} from "../../switchyard/static/js/layoutmodel.js";

const p = panel => ({panel});
const row = (sizes, ...children) => ({split: "row", children, sizes});
const column = (sizes, ...children) => ({split: "column", children, sizes});
const three = row([1, 1, 1], p("work"), p("prs"), p("tasks"));

test("a split of one child is that child, and a split inside one of its own kind is flattened", () => {
  assert.deepEqual(normalized(row([1], p("work"))), p("work"));
  assert.deepEqual(normalized(row([2, 1], row([1, 3], p("work"), p("prs")), p("tasks"))), row([0.5, 1.5, 1], p("work"), p("prs"), p("tasks")));
  assert.deepEqual(normalized(row([1, 1], column([1, 1], p("work"), p("prs")), p("tasks"))), row([1, 1], column([1, 1], p("work"), p("prs")), p("tasks")));
});

test("a panel dropped on the bottom of another makes a column in its place, and the row keeps the rest", () => {
  const got = droppedOn(three, "tasks", "work", "bottom");
  assert.deepEqual(got, row([1, 1], column([1, 1], p("work"), p("tasks")), p("prs")));
});

test("a top row of one panel above a row of two: the arrangement columns could not make", () => {
  const got = droppedOnBoard(three, "work", "top");
  assert.deepEqual(got, column([1, 2], p("work"), row([1, 1], p("prs"), p("tasks"))));
  assert.deepEqual(leaves(got).sort(), ["prs", "tasks", "work"]);
});

test("a panel dropped on an edge of the board becomes a full-height column or a full-width row", () => {
  assert.deepEqual(droppedOnBoard(three, "prs", "left"), row([1, 1, 1], p("prs"), p("work"), p("tasks")));
  assert.deepEqual(droppedOnBoard(column([1, 1], p("work"), row([1, 1], p("prs"), p("tasks"))), "prs", "left"),
                   row([1, 2], p("prs"), column([1, 1], p("work"), p("tasks"))));
  assert.deepEqual(droppedOnBoard(three, "prs", "bottom"), column([2, 1], row([1, 1], p("work"), p("tasks")), p("prs")));
});

test("dropping beside a neighbour in the same row puts the panel on that side, and flattens", () => {
  assert.deepEqual(droppedOn(three, "work", "tasks", "right"), row([1, 0.5, 0.5], p("prs"), p("tasks"), p("work")));
  assert.deepEqual(droppedOn(three, "tasks", "work", "left"), row([0.5, 0.5, 1], p("tasks"), p("work"), p("prs")));
});

test("a drop that changes nothing is null", () => {
  assert.equal(droppedOn(three, "work", "work", "left"), null);
  assert.equal(droppedOn(three, "work", "prs", "left"), null);
  assert.equal(droppedOnBoard(row([1, 1], p("work"), column([1, 1], p("prs"), p("tasks"))), "work", "left"), null);
  assert.equal(droppedOn(three, "work", "nobody", "left"), null);
});

test("a panel is in the tree once whatever is done to it", () => {
  let layout = three;
  const steps = [["tasks", "work", "bottom"], ["prs", "tasks", "right"], ["work", "prs", "top"], ["tasks", "work", "left"]];
  for (const [id, target, edge] of steps) {
    layout = droppedOn(layout, id, target, edge) || layout;
    assert.deepEqual(leaves(layout).sort(), ["prs", "tasks", "work"]);
  }
  layout = droppedOnBoard(layout, "prs", "bottom") || layout;
  assert.deepEqual(leaves(layout).sort(), ["prs", "tasks", "work"]);
});

test("a divider moves size from one neighbour to the other and stops at the minimum", () => {
  assert.deepEqual(resized(three, [], 0, 0.5), row([1.5, 0.5, 1], p("work"), p("prs"), p("tasks")));
  assert.equal(resized(three, [], 0, 0.95), null);
  assert.equal(resized(three, [], 0, 0), null);
  const nested = row([1, 1], p("work"), column([1, 1], p("prs"), p("tasks")));
  assert.deepEqual(resized(nested, [1], 0, 0.25), row([1, 1], p("work"), column([1.25, 0.75], p("prs"), p("tasks"))));
});
