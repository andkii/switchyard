// The owner's layout (SWYD-55): panels in columns, moved by grip or buttons, columns and panels resized, the whole kept by the server.
import {api} from "./api.js";
import {el} from "./dom.js";
import {notice} from "./notice.js";

// The panels sit in columns. A panel is moved by dragging its grip or with its arrow buttons, a column's width is changed by dragging the divider
// after it (or with the arrow keys on it), and a panel's height by dragging its bottom edge. The layout is kept by the server (layout.json in the
// state directory), so every browser shows the same one; below 1024 px the panels are stacked and the layout is not used.
const MAX_COLUMNS = 4, MIN_WIDTH = 0.3;

let boardLayout = null;                        // {columns: [[panel id]], widths: [fr], heights: {panel id: px}}

let layoutTimer = null;

let draggedPanel = null;

const panelNamed = id => document.querySelector(`.panel[data-panel="${id}"]`);

function layoutFromDom() {
  const cols = [...document.querySelectorAll("#board > [data-col]")];
  return {columns: cols.map(c => [...c.querySelectorAll(":scope > .panel")].map(p => /** @type {HTMLElement} */ (p).dataset.panel)), widths: cols.map(() => 1), heights: {}};
}

function saveLayoutSoon() {
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(async () => {
    try { await api("/api/layout", "POST", {layout: boardLayout}); }
    catch (err) { notice("The layout could not be saved: " + err.message, true); }
  }, 300);
}

function applyLayout(layout) {
  boardLayout = layout;
  const board = document.getElementById("board");
  const cols = layout.columns.map(ids => el("section", {class: "col", "data-col": ""}, ...ids.map(panelNamed).filter(Boolean)));
  const parts = [];
  cols.forEach((col, i) => {
    parts.push(col);
    if (i < cols.length - 1) parts.push(divider(i));
  });
  board.replaceChildren(...parts);
  setBoardCols();
  for (const id of ["needs", "runs", "flows", "sessions", "prs", "tasks"]) {
    const panel = /** @type {HTMLElement | null} */ (panelNamed(id));
    if (panel) panel.style.height = layout.heights[id] ? layout.heights[id] + "px" : "";
  }
  document.getElementById("layout-reset").hidden = false;
}

function setBoardCols() {
  document.getElementById("board").style.setProperty("--board-cols", boardLayout.widths.map(w => `minmax(0, ${w}fr)`).join(" 6px "));
}

function divider(i) {
  const d = el("div", {class: "divider", role: "separator", tabindex: "0", "aria-orientation": "vertical",
                       "aria-label": `Width of columns ${i + 1} and ${i + 2}: drag, or press the left and right arrow keys`, title: "Drag to resize the columns"});
  const shift = fr => {                                       // fr moves from the column after the divider to the one before it
    const w = boardLayout.widths, a = w[i] + fr, b = w[i + 1] - fr;
    if (a < MIN_WIDTH || b < MIN_WIDTH) return;
    w[i] = Math.round(a * 1000) / 1000; w[i + 1] = Math.round(b * 1000) / 1000;
    setBoardCols();
  };
  d.addEventListener("pointerdown", e => {
    e.preventDefault();
    d.setPointerCapture(e.pointerId);
    d.classList.add("active");
    const board = document.getElementById("board");
    const perFr = (board.clientWidth - 6 * (boardLayout.widths.length - 1)) / boardLayout.widths.reduce((x, y) => x + y, 0);
    let x = e.clientX;
    const move = ev => { shift((ev.clientX - x) / perFr); x = ev.clientX; };
    const up = () => { d.classList.remove("active"); d.removeEventListener("pointermove", move); d.removeEventListener("pointerup", up); saveLayoutSoon(); };
    d.addEventListener("pointermove", move);
    d.addEventListener("pointerup", up);
  });
  d.addEventListener("keydown", e => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    shift(e.key === "ArrowLeft" ? -0.1 : 0.1);
    saveLayoutSoon();
  });
  return d;
}

// Put panel `id` in column `to` at place `at` (a column past the last one is a new one, up to MAX_COLUMNS); a column left empty goes away.
function movePanel(id, to, at) {
  const pairs = boardLayout.columns.map((c, i) => ({ids: c.filter(p => p !== id), w: boardLayout.widths[i]}));
  if (to < 0 || to > pairs.length || to >= MAX_COLUMNS) return false;
  if (to === pairs.length) pairs.push({ids: [], w: 1});
  pairs[to].ids.splice(Math.max(0, Math.min(at, pairs[to].ids.length)), 0, id);
  const kept = pairs.filter(c => c.ids.length);
  const moved = JSON.stringify(kept.map(c => c.ids)) !== JSON.stringify(boardLayout.columns);
  if (!moved) return false;
  applyLayout({columns: kept.map(c => c.ids), widths: kept.map(c => c.w), heights: boardLayout.heights});
  saveLayoutSoon();
  return true;
}

const placeOf = id => { const c = boardLayout.columns.findIndex(ids => ids.includes(id)); return {col: c, at: boardLayout.columns[c].indexOf(id)}; };

function panelTools(panel) {
  const id = panel.dataset.panel, name = panel.dataset.title;
  const go = (label, title, fn) => el("button", {type: "button", title, "aria-label": `${title}: ${name}`, onclick: e => { fn(); const b = /** @type {HTMLElement | null} */ (panelNamed(id) && panelNamed(id).querySelector(`[data-go="${label}"]`)); if (b) b.focus(); }, "data-go": label}, label);
  const grip = el("button", {type: "button", class: "grip", draggable: "true", title: `Drag ${name} to another place`, "aria-label": `Drag ${name}; or use its arrow buttons`, tabindex: "-1"}, "⠿");
  grip.addEventListener("dragstart", e => { draggedPanel = id; e.dataTransfer.setData("text/plain", id); e.dataTransfer.effectAllowed = "move"; panel.classList.add("dragging"); });
  grip.addEventListener("dragend", () => { draggedPanel = null; panel.classList.remove("dragging"); clearDrop(); });
  return el("div", {class: "panel-tools"}, grip,
    go("▲", "Move up", () => { const p = placeOf(id); movePanel(id, p.col, p.at - 1); }),
    go("▼", "Move down", () => { const p = placeOf(id); movePanel(id, p.col, p.at + 1); }),
    go("◀", "Move to the column on the left", () => { const p = placeOf(id); movePanel(id, p.col - 1, p.at); }),
    go("▶", "Move to the column on the right", () => { const p = placeOf(id); if (p.col + 1 < boardLayout.columns.length || boardLayout.columns[p.col].length > 1) movePanel(id, p.col + 1, p.at); }));
}

function clearDrop() {
  for (const n of document.querySelectorAll(".drop-line")) n.remove();
  for (const n of document.querySelectorAll(".col.drop-target")) n.classList.remove("drop-target");
}

function dropPlace(col, y) {
  const panels = [...col.querySelectorAll(":scope > .panel")].filter(p => p.dataset.panel !== draggedPanel);
  const at = panels.findIndex(p => { const r = p.getBoundingClientRect(); return y < r.top + r.height / 2; });
  return {at: at < 0 ? panels.length : at, before: at < 0 ? null : panels[at]};
}

export function initLayout() {
  const board = document.getElementById("board");
  for (const panel of board.querySelectorAll(".panel")) {
    const h2 = panel.querySelector(":scope > h2");
    if (h2 && !h2.querySelector(".panel-tools")) h2.append(panelTools(panel));
  }
  board.addEventListener("dragover", e => {
    const target = /** @type {Element} */ (e.target);
    const col = target.closest && target.closest("[data-col]");
    if (!draggedPanel || !col) return;
    e.preventDefault();
    clearDrop();
    col.classList.add("drop-target");
    const {before} = dropPlace(col, e.clientY);
    const line = el("div", {class: "drop-line"});
    if (before) col.insertBefore(line, before); else col.append(line);
  });
  board.addEventListener("drop", e => {
    const target = /** @type {Element} */ (e.target);
    const col = target.closest && target.closest("[data-col]");
    if (!draggedPanel || !col) return;
    e.preventDefault();
    const at = dropPlace(col, e.clientY).at, to = [...board.querySelectorAll(":scope > [data-col]")].indexOf(col), id = draggedPanel;
    clearDrop();
    movePanel(id, to, at);
  });
  const observer = new ResizeObserver(entries => {
    if (!boardLayout) return;
    let changed = false;
    for (const entry of entries) {
      const panel = /** @type {HTMLElement} */ (entry.target), id = panel.dataset.panel;
      if (!panel.style.height) continue;
      const px = Math.round(panel.getBoundingClientRect().height);
      if (Math.abs((boardLayout.heights[id] || 0) - px) > 1) { boardLayout.heights[id] = px; changed = true; }
    }
    if (changed) saveLayoutSoon();
  });
  for (const panel of board.querySelectorAll(".panel")) observer.observe(panel);
  document.getElementById("layout-reset").addEventListener("click", async () => {
    try { applyLayout((await api("/api/layout/reset", "POST", {})).layout); notice("The layout is back to the default."); }
    catch (err) { notice("The layout could not be reset: " + err.message, true); }
  });
  boardLayout = layoutFromDom();
  api("/api/layout").then(out => applyLayout(out.layout)).catch(() => {});      // the page is usable in its first layout meanwhile
}
