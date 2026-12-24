// The rules of tablelist.js: what a card's editors are given. The DOM is a stand-in with only what `el` and the list use.
import test from "node:test";
import assert from "node:assert/strict";
import {tableList} from "../../switchyard/static/js/tablelist.js";

class Node {
  constructor() { this.children = []; this.listeners = {}; }
  setAttribute() {}
  addEventListener(name, listener) { this.listeners[name] = listener; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
}
globalThis.Node = Node;
globalThis.document = {createElement: () => new Node()};

const FIELDS = [["name", {type: "string", identity: true}], ["command", {type: "array", items: {type: "string"}}]];

test("an added card gives its list setting an empty list, and what is typed is stored as a list", () => {
  const given = {}, typed = {};
  let entries = null;
  const box = tableList(FIELDS, [], next => { entries = next; }, "checks", (path, _field, value, change) => {
    const key = path[path.length - 1];
    given[key] = value;
    typed[key] = change;
    return new Node();
  });
  box.children.at(-1).listeners.click();                 // Add
  assert.deepEqual(given.command, []);
  assert.equal(given.name, undefined);
  typed.name("types");
  typed.command(["pyrefly", "check"]);
  assert.deepEqual(entries, [{name: "types", command: ["pyrefly", "check"]}]);
});

test("a saved card is headed by its identity", () => {
  const box = tableList(FIELDS, [{name: "types", command: ["x"]}], () => {}, "checks", () => new Node());
  const [card] = box.children;
  const [head] = card.children;
  assert.deepEqual(head.children[0].children, ["types"]);
});
