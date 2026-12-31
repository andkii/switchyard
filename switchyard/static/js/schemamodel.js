// What the server's JSON Schema (configuration/schema.py, sent as `schema` by GET /api/settings) says about a setting: how it is named, what it does,
// and what values it takes. No DOM here, so the rules are tested in node (tests/js/schemamodel.test.mjs).

/**
 * @typedef {{title?: string, description?: string, type?: string, enum?: string[], minimum?: number, maximum?: number, exclusiveMinimum?: number,
 *            exclusiveMaximum?: number, properties?: Record<string, Field>, additionalProperties?: Field | boolean, items?: Field, anyOf?: Field[],
 *            refers_to?: string, also?: string[], here?: boolean, identity?: boolean, nullable?: boolean, required?: string[], minItems?: number,
 *            propertyNames?: {enum?: string[], minLength?: number}, default?: any, const?: any}} Field
 */

/**
 * A setting that may be unset (`X | None`) is `anyOf` X and null in the schema: the field is X, with the title and the hint of the setting.
 * @param {Field | undefined} field
 * @returns {Field | undefined}
 */
const plain = field => {
  if (!field || !field.anyOf) return field;
  const [inner] = field.anyOf.filter(f => f.type !== "null");
  const {anyOf, ...own} = field;                  // what the setting says of itself (its title, its hint, its kind) wins over what its type says
  return {...inner, ...own, nullable: true};
};

/** Whether a field holds settings of its own (a group of fields, a table per name, a list of tables), as against a value or a table of scalars. @param {Field | undefined} f */
const holdsSettings = f => !!f && (!!f.properties || (typeof f.additionalProperties === "object" && !!plain(f.additionalProperties)?.properties) ||
                                    (f.type === "array" && !!plain(f.items)?.properties));

/**
 * The schema of the setting at a path, with its label and hint, and the groups it sits in. A table keyed by names (the agents of `max_parallel_per_agent`) has one
 * schema for all its entries: an entry of scalars is labelled with the table's title and its key. A table per name (an agent, a tracker) and a list of tables (the
 * projects, by the id of the entry) are groups named by the entry. `trail` is the groups below the section, outermost first: `{key, title}` where the title is the
 * name of an entry or the title of a group of fields. Null for a path the schema does not know (a table that has no model yet).
 * @param {Field | undefined} schema
 * @param {string[]} path
 * @returns {{field: Field, title: string | null, description: string | null, trail: {key: string, title: string}[]} | null}
 */
export function fieldAt(schema, path) {
  let field = plain(schema);
  let title = null, description = null;
  /** @type {{key: string, title: string}[]} */
  const trail = [];
  const last = path.length - 1;
  for (const [i, key] of path.entries()) {
    if (!field) return null;
    if (field.properties && field.properties[key]) {
      field = plain(field.properties[key]);
      title = (field && field.title) || null;
      description = (field && field.description) || null;
      if (i > 0 && i < last && holdsSettings(field)) trail.push({key, title: title || key});
    } else if (field.additionalProperties && typeof field.additionalProperties === "object") {
      const inner = plain(field.additionalProperties);
      if (inner && inner.properties) { if (i < last) trail.push({key, title: key}); }       // a table per name (an agent, a tracker)
      else { title = (field.title || "") + ": " + key; description = field.description || null; }
      field = inner;
    } else if (field.type === "array" && field.items) {
      if (i < last) trail.push({key, title: key});                                         // an entry of a list of tables, by its id
      field = plain(field.items);
    } else return null;
  }
  return field ? {field, title, description, trail} : null;
}

/**
 * The editor a setting needs beyond a box for a string, a number or a checkbox (design S10): a name that is not to be changed, a name chosen from another table, a
 * choice from a fixed set, a list of strings, a list of lists of strings, a list of tables.
 * Null when the type alone says what to draw.
 * @param {Field} field
 * @returns {{kind: "identity"} | {kind: "reference", table: string, also: string[], here: boolean} | {kind: "choice", options: string[]} | {kind: "list"} | {kind: "commands"} | {kind: "tables", fields: [string, Field][]} | null}
 */
export function widgetFor(field) {
  const f = plain(field);
  if (!f) return null;
  if (f.identity) return {kind: "identity"};
  if (f.refers_to) return {kind: "reference", table: f.refers_to, also: f.also || [], here: !!f.here};           // the entries that exist, not a name typed
  if (f.enum) return {kind: "choice", options: f.enum};
  if (f.type === "array" && f.items && f.items.type === "string") return {kind: "list"};
  if (f.type === "array" && f.items && f.items.type === "array" && f.items.items && f.items.items.type === "string") return {kind: "commands"};
  if (f.type === "array" && f.items && f.items.properties)           // a list of tables the overlay replaces whole (a workflow's phases): one card each
    return {kind: "tables", fields: Object.entries(f.items.properties).map(([key, field]) => /** @type {[string, Field]} */ ([key, plain(field)]))};
  return null;
}

/**
 * What the drawer shows for a setting nothing sets: the model's default (copied), else the empty value of its type.
 * @param {Field} field
 * @returns {any}
 */
function unsetValue(field) {
  if (field.default !== undefined) return JSON.parse(JSON.stringify(field.default));
  return field.type === "array" ? [] : field.type === "boolean" ? false : null;
}

/**
 * What a setting is without the overlay: the file's value. One of [retention], [assistant] or of a project that the file does not set is the model's
 * default, so that typing the default takes it out of the overlay; the same for [server] public_origin, so that emptying its box takes an
 * unset one out again. Any other is what the drawer shows.
 * @param {string[]} path
 * @param {any} shown the value the drawer shows
 * @param {Field | undefined} field
 * @param {Map<string, any>} fileLeaves the file's values, by path joined with NUL
 */
export function fileValueOf(path, shown, field, fileLeaves) {
  const key = path.join("\u0000");
  if (fileLeaves.has(key)) return fileLeaves.get(key);
  return ["retention", "projects", "server", "assistant"].includes(path[0]) && field ? unsetValue(field) : shown;
}

/**
 * The values of each project that neither the file nor the overlay sets, at any depth (`tests.command`, `extra_allow.write`), so that the page offers
 * them to be set. A setting with only one possible value is not offered.
 * @param {[string[], any][]} all the settings there are
 * @param {Field | undefined} schema the schema the server sends
 * @returns {[string[], any][]}
 */
export function unsetProjectValues(all, schema) {
  const item = plain(plain(schema?.properties?.projects)?.items);
  /** @type {[string[], any][]} */
  const out = [];
  const walk = (/** @type {Field} */ group, /** @type {string[]} */ path) => {
    for (const [key, raw] of Object.entries(group.properties || {})) {
      const field = /** @type {Field} */ (plain(raw)), here = [...path, key];
      if (field.properties) walk(field, here);
      else if (field.const === undefined && !all.some(([p]) => here.every((k, i) => p[i] === k))) out.push([here, unsetValue(field)]);
    }
  };
  if (item) for (const id of new Set(all.filter(([p]) => p[0] === "projects").map(([p]) => p[1]))) walk(item, ["projects", id]);
  return out;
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

/**
 * What a new entry of a list of tables must be given (design S12): the fields its model requires, one level of nested groups (a stage's caps) flattened to
 * a path, each with the first of its choices as the start and nothing for a name, a path or a number, which the owner types.
 * @param {Field} item the schema of one entry
 * @returns {{path: string[], field: Field, initial: any}[]}
 */
export function newEntryFields(item) {
  const entry = plain(item);
  /** @type {{path: string[], field: Field, initial: any}[]} */
  const out = [];
  const leaf = (path, field) => out.push({path, field, initial: field.enum && !field.identity ? field.enum[0] : field.type === "boolean" ? false : field.type === "array" ? [] : ""});
  for (const key of (entry && entry.required) || []) {
    const field = plain(entry.properties && entry.properties[key]);
    if (!field) continue;
    const element = field.type === "array" && field.items ? plain(field.items) : null;
    if (element && element.properties && (field.minItems || 0) >= 1) {          // a list that must hold an entry (a pipeline's stages, a rubric's dimensions): its first one is asked for here, as `[key, "0", ...]`
      for (const sub of element.required || []) {
        const inner = plain(element.properties[sub]);
        if (!inner) continue;
        if (inner.properties) for (const deep of inner.required || []) { const last = plain(inner.properties[deep]); if (last) leaf([key, "0", sub, deep], last); }
        else leaf([key, "0", sub], inner);
      }
    }
    else if (field.properties) for (const sub of field.required || []) { const inner = plain(field.properties[sub]); if (inner) leaf([key, sub], inner); }
    else leaf([key], field);
  }
  return out;
}

/** The entry a form has filled in: nested groups rebuilt from the paths, a number as a number. @param {{path: string[], field: Field}[]} fields @param {Record<string, any>} values by path joined with a dot */
export function entryOf(fields, values) {
  /** @type {Record<string, any>} */
  const out = {};
  for (const {path, field} of fields) {
    const raw = values[path.join(".")];
    let node = out;
    for (const [i, step] of path.slice(0, -1).entries()) node = node[step] = node[step] || (path[i + 1] === "0" ? [{}] : {});          // a step "0" is the first entry of a list
    node[path[path.length - 1]] = field.type === "integer" || field.type === "number" ? Number(raw) : raw;
  }
  return out;
}

/** Whether every field the form asks for has a value that its schema allows. @param {{path: string[], field: Field}[]} fields @param {Record<string, any>} values */
export function entryReady(fields, values) {
  return fields.every(({path, field}) => {
    const raw = values[path.join(".")];
    if (field.type === "boolean") return true;
    if (field.type === "array") return Array.isArray(raw) && raw.length >= (field.minItems || 0) && raw.every(/** @param {any} x */ x => x !== "");          // a list of strings: as many as it needs, none empty
    if (raw === undefined || raw === "" || raw === null) return false;
    return field.type === "integer" || field.type === "number" ? Number.isFinite(Number(raw)) && !violation(field, Number(raw)) : true;
  });
}

/**
 * The path of the entry whose own `table` the setting at `path` refers to (`here`): its pipeline, for `proposals_from` and for a stage's `continues` alike.
 * The first two keys are the table and the entry's name, which may be the name of `table`.
 * @param {string[]} path
 * @param {string} table
 * @returns {string[]}
 */
export function entryHolding(path, table) {
  const at = path.indexOf(table, 2);
  return path.slice(0, at < 0 ? -1 : at);
}

/**
 * The settings that name an entry of a table (design S12), for refusing to remove one that is in use: every value equal to `name` whose schema says it refers
 * to `table`, inside `scope` when the reference is to a table of the same entry (`here`: a stage named by `proposals_from` of its own pipeline).
 * @param {Field | undefined} schema
 * @param {[string[], any][]} rows the settings, as `leaves` makes them
 * @param {string} table
 * @param {string} name
 * @param {string[]} scope
 * @returns {string[][]} the paths
 */
export function referrers(schema, rows, table, name, scope) {
  const inLists = (/** @type {[string[], any][]} */ list) => list.flatMap(/** @returns {[string[], any][]} */ ([path, value]) =>          // a list of tables (a workflow's phases) is one value: its entries' fields are looked at too
    Array.isArray(value) && value.every(e => e && typeof e === "object" && !Array.isArray(e))
      ? inLists(value.flatMap((e, i) => Object.entries(e).map(/** @returns {[string[], any]} */ ([k, v]) => [[...path, String(i), k], v]))) : [[path, value]]);
  return inLists(rows).filter(([path, value]) => {
    if (value !== name) return false;
    const found = fieldAt(schema, path);
    if (!found || found.field.refers_to !== table) return false;
    return !found.field.here || scope.every((k, i) => path[i] === k);
  }).map(([path]) => path);
}
