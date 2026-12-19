// What the server's JSON Schema (configuration/schema.py, sent as `schema` by GET /api/settings) says about a setting: how it is named, what it does,
// and what values it takes. No DOM here, so the rules are tested in node (tests/js/schemamodel.test.mjs).

/**
 * @typedef {{title?: string, description?: string, type?: string, enum?: string[], minimum?: number, maximum?: number, exclusiveMinimum?: number,
 *            exclusiveMaximum?: number, properties?: Record<string, Field>, additionalProperties?: Field | boolean, items?: Field, anyOf?: Field[]}} Field
 */

/**
 * A setting that may be unset (`X | None`) is `anyOf` X and null in the schema: the field is X, with the title and the hint of the setting.
 * @param {Field | undefined} field
 * @returns {Field | undefined}
 */
const plain = field => {
  if (!field || !field.anyOf) return field;
  const [inner] = field.anyOf.filter(f => f.type !== "null");
  return {...inner, ...(field.title ? {title: field.title} : {}), ...(field.description ? {description: field.description} : {})};
};

/**
 * The schema of the setting at a path, with its label and hint. A table keyed by names (the agents of `max_parallel_per_agent`) has one schema for all its
 * entries: an entry is labelled with the table's title and its key. A table per name (an agent, a tracker) and a list of tables (the projects, by the id of the entry) put the name before
 * the label, so one project's setting is told from another's. Null for a path the schema does not know (a table that has no model yet).
 * @param {Field | undefined} schema
 * @param {string[]} path
 * @returns {{field: Field, title: string | null, description: string | null} | null}
 */
export function fieldAt(schema, path) {
  let field = plain(schema);
  let title = null, description = null, entry = null;
  for (const key of path) {
    if (!field) return null;
    if (field.properties && field.properties[key]) {
      field = plain(field.properties[key]);
      title = (field && field.title) || null;
      description = (field && field.description) || null;
    } else if (field.additionalProperties && typeof field.additionalProperties === "object") {
      const inner = plain(field.additionalProperties);
      if (inner && inner.properties) entry = key;                       // a table per name (an agent, a tracker): its settings are labelled with the name
      else { title = (field.title || "") + ": " + key; description = field.description || null; }
      field = inner;
    } else if (field.type === "array" && field.items) {
      entry = key;
      field = plain(field.items);
    } else return null;
  }
  return field ? {field, title: entry && title ? `${entry} · ${title}` : title, description} : null;
}

/**
 * The editor a setting needs beyond a box for a string, a number or a checkbox: a choice from a fixed set, a list of strings, a list of lists of strings.
 * Null when the type alone says what to draw.
 * @param {Field} field
 * @returns {{kind: "choice", options: string[]} | {kind: "list"} | {kind: "commands"} | null}
 */
export function widgetFor(field) {
  const f = plain(field);
  if (!f) return null;
  if (f.enum) return {kind: "choice", options: f.enum};
  if (f.type === "array" && f.items && f.items.type === "string") return {kind: "list"};
  if (f.type === "array" && f.items && f.items.type === "array" && f.items.items && f.items.items.type === "string") return {kind: "commands"};
  return null;
}

/**
 * Why a number is not allowed for this setting, or null when it is.
 * @param {Field} field
 * @param {number} value
 */
export function violation(field, value) {
  if (field.type === "integer" && !Number.isInteger(value)) return "Must be a whole number.";
  if (field.minimum !== undefined && value < field.minimum) return `Must be at least ${field.minimum}.`;
  if (field.exclusiveMinimum !== undefined && value <= field.exclusiveMinimum) return `Must be above ${field.exclusiveMinimum}.`;
  if (field.maximum !== undefined && value > field.maximum) return `Must be at most ${field.maximum}.`;
  if (field.exclusiveMaximum !== undefined && value >= field.exclusiveMaximum) return `Must be below ${field.exclusiveMaximum}.`;
  return null;
}

/**
 * Where a setting stands among its siblings in the schema, as one number to sort by (the order the models declare their fields in: the setting the owner
 * changes most comes first). 0 for a path the schema does not know, so those keep the order they came in.
 * @param {Field | undefined} schema
 * @param {string[]} path
 */
export function orderOf(schema, path) {
  let field = plain(schema), order = 0;
  path.forEach((key, depth) => {
    if (order < 0) return;
    let digit = 0;
    if (field && field.properties && key in field.properties) {
      digit = Object.keys(field.properties).indexOf(key) + 1;
      field = plain(field.properties[key]);
    } else if (field && field.additionalProperties && typeof field.additionalProperties === "object") field = plain(field.additionalProperties);
    else if (field && field.type === "array" && field.items) field = plain(field.items);
    else { order = -1; return; }
    order += digit * 64 ** (8 - depth);
  });
  return Math.max(order, 0);
}
