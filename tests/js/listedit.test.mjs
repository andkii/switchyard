// The rules of listedit.js: moving an entry of a list.
import test from "node:test";
import assert from "node:assert/strict";
import {moved} from "../../switchyard/static/js/listedit.js";

test("an entry moves one place up or down and stops at the ends", () => {
  assert.deepEqual(moved(["a", "b", "c"], 1, -1), ["b", "a", "c"]);
  assert.deepEqual(moved(["a", "b", "c"], 1, 1), ["a", "c", "b"]);
  assert.deepEqual(moved(["a", "b", "c"], 0, -1), ["a", "b", "c"]);
  assert.deepEqual(moved(["a", "b", "c"], 2, 1), ["a", "b", "c"]);
});

test("moving does not change the list it is given", () => {
  const list = ["a", "b"];
  moved(list, 0, 1);
  assert.deepEqual(list, ["a", "b"]);
});
