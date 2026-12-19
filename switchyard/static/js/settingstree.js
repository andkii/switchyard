// The settings of one section as the groups they belong to (design S11): a project, an agent, a tracker, and the groups of fields inside one, so a setting is
// shown under its parent instead of with the whole path in its label. No DOM here, so the rules are tested in node (tests/js/settingstree.test.mjs).
import {fieldAt} from "./schemamodel.js";

/**
 * @typedef {{id: string[], title: string, rows: [string[], any][], groups: Group[]}} Group
 *   `id` is the keys from the section down to this group; `rows` are the settings that sit directly in it, `groups` the groups inside it
 */

/**
 * @param {[string[], any][]} rows the settings of a section, in the order to show them
 * @param {import("./schemamodel.js").Field | undefined} schema
 * @returns {Group} the root: its rows are the ones the schema puts in no group (and all of them for a table that has no model yet)
 */
export function treeOf(rows, schema) {
  /** @type {Group} */
  const root = {id: [], title: "", rows: [], groups: []};
  for (const row of rows) {
    const found = fieldAt(schema, row[0]);
    let node = root;
    for (const step of found ? found.trail : []) {
      const id = [...node.id, step.key];
      let child = node.groups.find(g => g.id.join("\u0000") === id.join("\u0000"));
      if (!child) { child = {id, title: step.title, rows: [], groups: []}; node.groups.push(child); }
      node = child;
    }
    node.rows.push(row);
  }
  return root;
}

/** How many children a group has directly: the settings that sit in it and the groups inside it, not what is inside those. @param {Group} group @returns {number} */
export const sizeOf = group => group.rows.length + group.groups.length;
