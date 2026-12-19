// The owner's layout as data (SWYD-55): a tree whose leaves are panels, and the moves that can be made on it. No DOM and no page state, so a test can try
// every move. The server checks the same shape (web/layout.py).

const MIN_SIZE = 0.15;
const MAX_SIZE = 20;

/**
 * A node is a panel or a split: a row puts its children side by side, a column stacks them; `sizes` is one relative size (fr) per child.
 * @typedef {{panel: string}} Leaf
 * @typedef {{split: "row" | "column", children: LayoutNode[], sizes: number[]}} Split
 * @typedef {Leaf | Split} LayoutNode
 * @typedef {"left" | "right" | "top" | "bottom"} Edge
 */

const round = n => Math.round(n * 1000) / 1000;

/** The panel names of a layout, in reading order. @param {LayoutNode} node @returns {string[]} */
export function leaves(node) {
  return "panel" in node ? [node.panel] : node.children.flatMap(leaves);
}

/**
 * The layout in its one form: a split of one child is that child, and a split inside a split of the same kind is flattened into it (its children share
 * the size the inner split had). A split with no child is nothing (null).
 * @param {LayoutNode | null} node
 * @returns {LayoutNode | null}
 */
export function normalized(node) {
  if (!node || "panel" in node) return node;
  const children = [], sizes = [];
  node.children.forEach((child, i) => {
    const inner = normalized(child);
    if (!inner) return;
    if ("split" in inner && inner.split === node.split) {
      const total = inner.sizes.reduce((a, b) => a + b, 0);
      inner.children.forEach((c, j) => { children.push(c); sizes.push(node.sizes[i] * inner.sizes[j] / total); });
    } else {
      children.push(inner); sizes.push(node.sizes[i]);
    }
  });
  if (children.length === 0) return null;
  if (children.length === 1) return children[0];
  return {split: node.split, children, sizes: sizes.map(round)};
}

/** The layout without panel `id`. @param {LayoutNode} node @param {string} id @returns {LayoutNode | null} */
function without(node, id) {
  if ("panel" in node) return node.panel === id ? null : node;
  const keep = node.children.map((c, i) => ({c: without(c, id), s: node.sizes[i]})).filter(x => x.c);
  return normalized({split: node.split, children: keep.map(x => x.c), sizes: keep.map(x => x.s)});
}

/** Panel `id` and panel `target` replaced by a split of the two, `id` on `edge` of `target`. */
function beside(node, id, target, edge) {
  if ("panel" in node) {
    if (node.panel !== target) return node;
    const pair = edge === "left" || edge === "top" ? [{panel: id}, node] : [node, {panel: id}];
    return {split: edge === "left" || edge === "right" ? "row" : "column", children: pair, sizes: [1, 1]};
  }
  return {...node, children: node.children.map(c => beside(c, id, target, edge))};
}

/**
 * The layout with panel `id` dropped on the `edge` side of panel `target`: that place is split in two. Null when nothing changes (a panel dropped on
 * itself, or where it already is).
 * @param {LayoutNode} layout @param {string} id @param {string} target @param {Edge} edge
 * @returns {LayoutNode | null}
 */
export function droppedOn(layout, id, target, edge) {
  if (id === target) return null;
  const rest = without(layout, id);
  if (!rest || !leaves(rest).includes(target)) return null;
  return changed(layout, normalized(beside(rest, id, target, edge)));
}

/**
 * The layout with panel `id` dropped on an edge of the whole board: a new full-width row (top, bottom) or full-height column (left, right) beside everything else.
 * @param {LayoutNode} layout @param {string} id @param {Edge} edge
 * @returns {LayoutNode | null}
 */
export function droppedOnBoard(layout, id, edge) {
  const rest = without(layout, id);
  if (!rest) return null;
  const first = edge === "left" || edge === "top";
  const pair = first ? [{panel: id}, rest] : [rest, {panel: id}];
  return changed(layout, normalized({split: edge === "left" || edge === "right" ? "row" : "column", children: pair, sizes: first ? [1, 2] : [2, 1]}));
}

// The arrangement without its sizes: a move that leaves the arrangement as it was is not a move, and keeps the sizes the owner set.
const shape = node => "panel" in node ? node.panel : `${node.split}(${node.children.map(shape).join(",")})`;
const changed = (before, after) => after && shape(after) !== shape(normalized(before)) ? after : null;

/**
 * The layout with the divider after child `i` of the split at `path` (child indices from the root) moved by `delta` fr: the child before grows by it and the
 * child after shrinks by it, neither below MIN_SIZE. Null when it does not move.
 * @param {LayoutNode} layout @param {number[]} path @param {number} i @param {number} delta
 * @returns {LayoutNode | null}
 */
export function resized(layout, path, i, delta) {
  const edit = (node, rest) => {
    if (!("split" in node)) return null;
    if (rest.length) {
      const child = edit(node.children[rest[0]], rest.slice(1));
      return child && {...node, children: node.children.map((c, k) => k === rest[0] ? child : c)};
    }
    const a = node.sizes[i] + delta, b = node.sizes[i + 1] - delta;
    if (a < MIN_SIZE || b < MIN_SIZE || a > MAX_SIZE || b > MAX_SIZE || delta === 0) return null;
    return {...node, sizes: node.sizes.map((s, k) => k === i ? round(a) : k === i + 1 ? round(b) : s)};
  };
  return edit(layout, path);
}
