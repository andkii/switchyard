// The moves of layoutmodel.js. Run with `node --test tests/js/`.
import test from "node:test";
import assert from "node:assert/strict";
import {MAX_COLUMNS, movedLayout} from "../../switchyard/static/js/layoutmodel.js";

const layout = (columns, widths = columns.map(() => 1)) => ({columns, widths, heights: {a: 120}});

test("a panel moves up and down within its column", () => {
  const l = layout([["a", "b", "c"]]);
  assert.deepEqual(movedLayout(l, "c", 0, 0).columns, [["c", "a", "b"]]);
  assert.deepEqual(movedLayout(l, "a", 0, 2).columns, [["b", "c", "a"]]);
});

test("a move that changes nothing is refused", () => {
  const l = layout([["a", "b"], ["c"]]);
  assert.equal(movedLayout(l, "a", 0, 0), null);
  assert.equal(movedLayout(l, "b", 0, 5), null);          // past the end is the end
});

test("a panel moves to another column and an emptied column goes, the others keep their widths", () => {
  const l = layout([["a"], ["b", "c"]], [2, 1]);
  const m = movedLayout(l, "a", 1, 1);
  assert.deepEqual(m.columns, [["b", "a", "c"]]);
  assert.deepEqual(m.widths, [1]);
});

test("a column past the last one is new, up to the most there can be", () => {
  const l = layout([["a", "b"]]);
  assert.deepEqual(movedLayout(l, "b", 1, 0).columns, [["a"], ["b"]]);
  assert.equal(movedLayout(l, "b", 2, 0), null);
  const full = layout([["a", "b"], ["c"], ["d"], ["e"]]);
  assert.equal(full.columns.length, MAX_COLUMNS);
  assert.equal(movedLayout(full, "a", MAX_COLUMNS, 0), null);
  assert.equal(movedLayout(layout([["a"]]), "a", -1, 0), null);
});

test("heights are kept and the layout given is not changed", () => {
  const l = layout([["a", "b"]]);
  const m = movedLayout(l, "b", 0, 0);
  assert.deepEqual(m.heights, {a: 120});
  assert.deepEqual(l.columns, [["a", "b"]]);
});
