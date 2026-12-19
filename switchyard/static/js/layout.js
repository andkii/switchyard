// The owner's layout (SWYD-55): panels in a tree of rows and columns, moved by their headers, resized by the dividers, the whole kept by the server.
import {api} from "./api.js";
import {el} from "./dom.js";
import {droppedOn, droppedOnBoard, resized} from "./layoutmodel.js";
import {notice} from "./notice.js";

// A panel is moved by dragging its header: the panel under the pointer shows the half it would take (left, right, top or bottom of it), and the edges of
// the board offer a new full-width row or full-height column. By keyboard, Alt and an arrow key on a focused header moves the panel past its neighbour in
// that direction. A divider between two neighbours is dragged, or moved with the arrow keys when focused. The layout is kept by the server (layout.json
// in the state directory), so every browser shows the same one; below 1024 px the panels are stacked and the dragging is off.
const DRAG_PX = 5;             // how far the pointer moves before a press on a header is a drag and not a click
const EDGE_PX = 28;            // how close to the board's edge a drop is a new row or column of the whole board
const DIVIDER_PX = 6;

/** @type {import("./layoutmodel.js").LayoutNode | null} */
let boardLayout = null;
let layoutTimer = null;

const board = () => document.getElementById("board");
const panelNamed = id => /** @type {HTMLElement | null} */ (document.querySelector(`.panel[data-panel="${id}"]`));
const isWide = () => window.matchMedia("(min-width: 1024px)").matches;

function saveLayoutSoon() {
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(async () => {
    try { await api("/api/layout", "POST", {layout: boardLayout}); }
    catch (err) { notice("The layout could not be saved: " + err.message, true); }
  }, 300);
}

/** The layout as elements: a split is a flex box of its children with a divider between neighbours; a panel is the panel's own element, moved here. */
function build(node, path) {
  if ("panel" in node) return panelNamed(node.panel);
  const parts = [];
  node.children.forEach((child, i) => {
    const built = build(child, [...path, i]);
    if (!built) return;
    built.style.flex = `${node.sizes[i]} 1 0`;
    if (i > 0) parts.push(divider(node.split, path, i - 1));
    parts.push(built);
  });
  return el("div", {class: `split split-${node.split}`}, ...parts);
}

function applyLayout(layout) {
  boardLayout = layout;
  board().replaceChildren(build(layout, []));
  document.getElementById("layout-reset").hidden = false;
}

function change(next) {
  if (!next) return false;
  applyLayout(next);
  saveLayoutSoon();
  return true;
}

function divider(kind, path, i) {
  const along = kind === "row";
  const d = el("div", {class: `divider divider-${kind}`, role: "separator", tabindex: "0", "aria-orientation": along ? "vertical" : "horizontal",
                       "aria-label": "Size of the two neighbours: drag, or press the arrow keys", title: "Drag to resize"});
  const shift = fr => {
    const next = resized(boardLayout, path, i, fr);
    if (!next) return false;
    boardLayout = next;
    const split = /** @type {HTMLElement} */ (d.parentElement);       // the sizes are applied in place: the elements are not rebuilt while the pointer is down
    const sizes = splitAt(boardLayout, path).sizes;
    [...split.children].filter(c => !c.classList.contains("divider")).forEach((c, k) => { /** @type {HTMLElement} */ (c).style.flex = `${sizes[k]} 1 0`; });
    return true;
  };
  d.addEventListener("pointerdown", e => {
    e.preventDefault();
    d.setPointerCapture(e.pointerId);
    d.classList.add("active");
    const split = /** @type {HTMLElement} */ (d.parentElement);
    const total = splitAt(boardLayout, path).sizes.reduce((x, y) => x + y, 0);
    const length = (along ? split.clientWidth : split.clientHeight) - DIVIDER_PX * (splitAt(boardLayout, path).sizes.length - 1);
    let last = along ? e.clientX : e.clientY;
    const move = ev => { const now = along ? ev.clientX : ev.clientY; if (shift((now - last) * total / length)) last = now; };
    const up = () => { d.classList.remove("active"); d.removeEventListener("pointermove", move); d.removeEventListener("pointerup", up); saveLayoutSoon(); };
    d.addEventListener("pointermove", move);
    d.addEventListener("pointerup", up);
  });
  d.addEventListener("keydown", e => {
    const keys = along ? {ArrowLeft: -0.1, ArrowRight: 0.1} : {ArrowUp: -0.1, ArrowDown: 0.1};
    if (!(e.key in keys)) return;
    e.preventDefault();
    if (shift(keys[e.key])) saveLayoutSoon();
  });
  return d;
}

/** The split at `path` (child indices from the root). */
function splitAt(layout, path) {
  let node = layout;
  for (const i of path) node = node.children[i];
  return node;
}

/** Where a drop at (x, y) would go: {panel, edge} on a panel, {edge} on the board, or null. */
function dropAt(x, y, dragged) {
  const rect = board().getBoundingClientRect();
  /** @type {[import("./layoutmodel.js").Edge, number][]} */
  const edges = [["left", x - rect.left], ["right", rect.right - x], ["top", y - rect.top], ["bottom", rect.bottom - y]];
  const [edge, distance] = edges.reduce((a, b) => b[1] < a[1] ? b : a);
  if (distance < EDGE_PX && distance >= 0) return {edge};
  const under = /** @type {HTMLElement | undefined} */ (document.elementsFromPoint(x, y).map(n => n.closest(".panel")).find(p => p && /** @type {HTMLElement} */ (p).dataset.panel !== dragged));
  if (!under) return null;
  const r = under.getBoundingClientRect();
  const dx = (x - (r.left + r.width / 2)) / r.width, dy = (y - (r.top + r.height / 2)) / r.height;
  return {panel: under.dataset.panel, edge: Math.abs(dx) > Math.abs(dy) ? (dx < 0 ? "left" : "right") : (dy < 0 ? "top" : "bottom"), rect: r};
}

/** The rectangle that a drop would fill: half of the panel on that side, or a strip along the board's edge. */
function hintRect(drop) {
  const r = drop.panel ? drop.rect : board().getBoundingClientRect();
  const w = drop.panel ? r.width / 2 : Math.min(r.width / 3, 160), h = drop.panel ? r.height / 2 : Math.min(r.height / 3, 120);
  const box = {left: r.left, top: r.top, width: r.width, height: r.height};
  if (drop.edge === "left") box.width = w;
  if (drop.edge === "right") { box.left = r.right - w; box.width = w; }
  if (drop.edge === "top") box.height = h;
  if (drop.edge === "bottom") { box.top = r.bottom - h; box.height = h; }
  return box;
}

function startDrag(head, e) {
  const panel = /** @type {HTMLElement} */ (head.closest(".panel")), id = panel.dataset.panel;
  head.setPointerCapture(e.pointerId);
  const hint = el("div", {class: "drop-hint"});
  let drop = null, dragging = false;
  const x0 = e.clientX, y0 = e.clientY;
  const move = ev => {
    if (!dragging && Math.hypot(ev.clientX - x0, ev.clientY - y0) < DRAG_PX) return;
    if (!dragging) { dragging = true; panel.classList.add("dragging"); document.body.classList.add("moving"); document.body.append(hint); }
    drop = dropAt(ev.clientX, ev.clientY, id);
    hint.hidden = !drop;
    if (drop) Object.assign(hint.style, Object.fromEntries(Object.entries(hintRect(drop)).map(([k, v]) => [k, v + "px"])));
  };
  const up = () => {
    head.removeEventListener("pointermove", move);
    head.removeEventListener("pointerup", up);
    head.removeEventListener("pointercancel", up);
    hint.remove();
    panel.classList.remove("dragging");
    document.body.classList.remove("moving");
    if (dragging && drop) change(drop.panel ? droppedOn(boardLayout, id, drop.panel, drop.edge) : droppedOnBoard(boardLayout, id, drop.edge));
  };
  head.addEventListener("pointermove", move);
  head.addEventListener("pointerup", up);
  head.addEventListener("pointercancel", up);
}

const ARROWS = {ArrowLeft: "left", ArrowRight: "right", ArrowUp: "top", ArrowDown: "bottom"};

/** The panel nearest to `panel` in direction `edge` that overlaps it across that direction, or null. */
function neighbour(panel, edge) {
  const me = panel.getBoundingClientRect();
  let best = null, gap = Infinity;
  for (const other of document.querySelectorAll(".panel")) {
    if (other === panel) continue;
    const r = other.getBoundingClientRect();
    const across = edge === "left" || edge === "right" ? Math.min(me.bottom, r.bottom) - Math.max(me.top, r.top) : Math.min(me.right, r.right) - Math.max(me.left, r.left);
    const away = edge === "left" ? me.left - r.right : edge === "right" ? r.left - me.right : edge === "top" ? me.top - r.bottom : r.top - me.bottom;
    if (across > 0 && away >= -1 && away < gap) { best = other; gap = away; }
  }
  return best;
}

export function initLayout() {
  for (const panel of board().querySelectorAll(".panel")) {
    const head = /** @type {HTMLElement} */ (panel.querySelector(":scope > h2"));
    const name = /** @type {HTMLElement} */ (panel).dataset.title;
    head.classList.add("handle");
    head.tabIndex = 0;
    head.title = `Drag ${name} to move it`;
    head.setAttribute("aria-label", `${name}. Drag to move; or hold Alt and press an arrow key.`);
    head.addEventListener("pointerdown", e => { if (e.button === 0 && isWide() && !(/** @type {Element} */ (e.target).closest("button, a, input"))) startDrag(head, e); });
    head.addEventListener("keydown", e => {
      if (!e.altKey || !(e.key in ARROWS) || !boardLayout) return;
      e.preventDefault();
      const edge = ARROWS[e.key], id = /** @type {HTMLElement} */ (panel).dataset.panel, other = neighbour(/** @type {HTMLElement} */ (panel), edge);
      if (change(other ? droppedOn(boardLayout, id, /** @type {HTMLElement} */ (other).dataset.panel, edge) : droppedOnBoard(boardLayout, id, edge))) head.focus();
    });
  }
  document.getElementById("layout-reset").addEventListener("click", async () => {
    try { applyLayout((await api("/api/layout/reset", "POST", {})).layout); notice("The layout is back to the default."); }
    catch (err) { notice("The layout could not be reset: " + err.message, true); }
  });
  api("/api/layout").then(out => applyLayout(out.layout)).catch(() => {});      // the page is usable in its first arrangement meanwhile
}

