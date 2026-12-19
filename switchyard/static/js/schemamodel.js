// What the server's JSON Schema (configuration/schema.py, sent as `schema` by GET /api/settings) says about a setting: how it is named, what it does,
// and what values it takes. No DOM here, so the rules are tested in node (tests/js/schemamodel.test.mjs).

/**
 * @typedef {{title?: string, description?: string, type?: string, minimum?: number, maximum?: number, exclusiveMinimum?: number,
 *            exclusiveMaximum?: number, properties?: Record<string, Field>, additionalProperties?: Field | boolean}} Field
 */

/**
 * The schema of the setting at a path, with its label and hint. A table keyed by names (the agents of `max_parallel_per_agent`) has one schema for all its
 * entries: an entry is labelled with the table's title and its key. Null for a path the schema does not know (a table that has no model yet).
 * @param {Field | undefined} schema
 * @param {string[]} path
 * @returns {{field: Field, title: string | null, description: string | null} | null}
 */
export function fieldAt(schema, path) {
  let field = schema;
  let title = null, description = null;
  for (const key of path) {
    if (!field) return null;
    if (field.properties && field.properties[key]) {
      field = field.properties[key];
      title = field.title || null;
      description = field.description || null;
    } else if (field.additionalProperties && typeof field.additionalProperties === "object") {
      title = (field.title || "") + ": " + key;
      description = field.description || null;
      field = field.additionalProperties;
    } else return null;
  }
  return field ? {field, title, description} : null;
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
  let field = schema, order = 0;
  for (const key of path) {
    if (!field || !field.properties || !(key in field.properties)) return 0;
    order = order * 100 + Object.keys(field.properties).indexOf(key) + 1;
    field = field.properties[key];
  }
  return order * 100 ** Math.max(0, 5 - path.length);
}
