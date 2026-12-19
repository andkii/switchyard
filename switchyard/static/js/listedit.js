// The editor of a list of strings (a tool list, a command line, the names a tracker reads) and of a list of such lists (the commands run in a new worktree):
// one box per entry, with add, remove and reorder, so no one types brackets, quotes or commas.
import {el} from "./dom.js";

/**
 * The list with the entry at `index` moved by `delta` places; the same list when it would leave the ends.
 * @template T
 * @param {T[]} list
 * @param {number} index
 * @param {number} delta
 * @returns {T[]}
 */
export function moved(list, index, delta) {
  const to = index + delta;
  if (to < 0 || to >= list.length) return list;
  const out = list.slice();
  out.splice(to, 0, ...out.splice(index, 1));
  return out;
}

/**
 * @param {string[]} initial
 * @param {(values: string[]) => void} onChange called with the new list after every edit
 * @param {string} label what the entries are, for the screen reader ("usage.x entry 2")
 * @param {string} [addText]
 * @returns {HTMLElement}
 */
export function stringList(initial, onChange, label, addText = "Add") {
  let items = initial.slice();
  const box = el("div", {class: "list-edit", role: "group", "aria-label": label});
  const commit = next => { items = next; onChange(items.slice()); };
  const draw = () => {
    box.replaceChildren(
      ...items.map((value, i) => el("div", {class: "list-row"},
        el("input", {type: "text", spellcheck: "false", value, "aria-label": `${label} entry ${i + 1}`, oninput: e => { items[i] = e.target.value; onChange(items.slice()); }}),
        el("button", {type: "button", class: "list-btn", title: "Move up", "aria-label": `Move entry ${i + 1} up`, disabled: i === 0, onclick: () => { commit(moved(items, i, -1)); draw(); }}, "↑"),
        el("button", {type: "button", class: "list-btn", title: "Move down", "aria-label": `Move entry ${i + 1} down`, disabled: i === items.length - 1, onclick: () => { commit(moved(items, i, 1)); draw(); }}, "↓"),
        el("button", {type: "button", class: "list-btn", title: "Remove", "aria-label": `Remove entry ${i + 1}`, onclick: () => { commit(items.filter((_, j) => j !== i)); draw(); }}, "×"))),
      el("button", {type: "button", class: "list-add", onclick: () => { commit([...items, ""]); draw(); box.querySelectorAll("input")[items.length - 1].focus(); }}, addText));
  };
  draw();
  return box;
}

/**
 * @param {string[][]} initial
 * @param {(values: string[][]) => void} onChange
 * @param {string} label
 * @returns {HTMLElement}
 */
export function commandList(initial, onChange, label) {
  let commands = initial.map(c => c.slice());
  const box = el("div", {class: "list-edit", role: "group", "aria-label": label});
  const commit = next => { commands = next; onChange(commands.map(c => c.slice())); };
  const draw = () => {
    box.replaceChildren(
      ...commands.map((command, i) => el("div", {class: "list-row command"},
        stringList(command, values => { commands[i] = values; onChange(commands.map(c => c.slice())); }, `${label} command ${i + 1}`, "Add argument"),
        el("button", {type: "button", class: "list-btn", title: "Remove this command", "aria-label": `Remove command ${i + 1}`, onclick: () => { commit(commands.filter((_, j) => j !== i)); draw(); }}, "×"))),
      el("button", {type: "button", class: "list-add", onclick: () => { commit([...commands, [""]]); draw(); }}, "Add command"));
  };
  draw();
  return box;
}
