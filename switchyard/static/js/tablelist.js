// The editor of a list of tables that the overlay replaces whole (a workflow's phases, a rubric's dimensions): one card per entry with its fields as the
// editors the schema calls for, a remove button, and an add button. A name that other settings refer to (the identity) is typed when the card is new and
// shown read-only once it has been saved.
import {el} from "./dom.js";

/**
 * @param {[string, import("./schemamodel.js").Field][]} fields the settings of one entry, in the order the model declares them
 * @param {any[]} initial the entries now
 * @param {(entries: any[]) => void} onChange called with the new list after every edit
 * @param {string} label for the screen reader
 * @param {(path: string[], field: import("./schemamodel.js").Field, value: any, onChange: (value: any) => void, fresh: boolean) => HTMLElement} input the editor of one setting
 * @returns {HTMLElement}
 */
export function tableList(fields, initial, onChange, label, input) {
  let entries = initial.map(e => ({...e}));
  const fresh = new Set();                    // entries added in this edit: their identity is still typed
  const box = el("div", {class: "list-edit tables", role: "group", "aria-label": label});
  const commit = () => onChange(entries.map(e => ({...e})));
  const identity = fields.find(([, f]) => f.identity);
  const draw = () => {
    box.replaceChildren(
      ...entries.map((entry, i) => el("div", {class: "card"},
        el("div", {class: "card-head"}, el("strong", null, identity && entry[identity[0]] ? entry[identity[0]] : "(new)"),
           el("button", {type: "button", class: "list-btn", title: "Remove this entry", "aria-label": `Remove entry ${i + 1}`, onclick: () => { entries = entries.filter((_, j) => j !== i); fresh.delete(entry); commit(); draw(); }}, "×")),
        ...fields.map(([key, field]) => el("div", {class: "setting"},
          el("label", {class: "setting-name", title: field.description || key}, field.title || key),
          el("div", {class: "setting-edit"}, input([...label.split("."), String(i), key], field, entry[key] ?? (field.type === "array" ? [] : undefined), value => {          // a list not set yet is an empty list, so it gets the list editor
            if (value === "" || value == null) delete entry[key]; else entry[key] = value;          // an empty value is not set, not an empty string
            commit();
          }, fresh.has(entry))))))),
      el("button", {type: "button", class: "list-add", onclick: () => {
        const added = {};
        entries = [...entries, added];
        fresh.add(added);
        commit();
        draw();
      }}, "Add"));
  };
  draw();
  return box;
}
