// Building blocks for the DOM: `el`, rows, lamps, folds and the way times are shown. Nothing here knows what a run or a task is.

export const openFolds = new Set();       // folds the owner opened, kept open across re-renders

/**
 * @template {keyof HTMLElementTagNameMap} K
 * @param {K} tag
 * @param {Record<string, any> | null} [attrs] attributes; `class`, `on<event>` handlers, true for a bare attribute, null or false to leave out
 * @param {...any} children nodes, text, numbers or arrays of them; null and false are skipped
 * @returns {HTMLElementTagNameMap[K]}
 */
export function el(tag, attrs, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) e.append(c instanceof Node ? c : String(c));
  return e;
}

export function link(url, text, cls) {
  return /^https?:\/\//.test(url || "") ? el("a", {href: url, target: "_blank", rel: "noopener", class: cls}, text)
                                       : el("span", {class: cls}, text);
}

export const lamp = (kind, title) => el("span", {class: "lamp " + kind, title, "aria-label": title});

export function ago(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return s + "s";
  if (s < 5400) return Math.round(s / 60) + "m";
  if (s < 172800) return Math.round(s / 3600) + "h";
  return Math.round(s / 86400) + "d";
}

export function row(lampNode, main, side, cls) {
  const items = [side].flat().filter(x => x != null && x !== "").map(x => x instanceof Node ? x : el("span", null, x));
  return el("div", {class: "row" + (cls ? " " + cls : "")}, lampNode || el("span"), el("div", {class: "main"}, main),
            el("div", {class: "side"}, items));
}

export const empty = text => el("div", {class: "empty"}, text);

// Replaces what a box shows and gives the focus back to the run's badges that had it (`data-badges`), so that a tooltip open by keyboard survives a redraw.
export function replaceKeepingFocus(box, nodes) {
  const focused = /** @type {HTMLElement | null} */ (document.activeElement);
  const held = focused && focused.dataset && focused.dataset.badges && box.contains(focused) ? focused.dataset.badges : null;
  // Focusing the badges scrolls to their tooltip (runs.js), but a redraw is not the owner focusing them: every scroll position above the box stays.
  const scrolled = [];
  for (let n = held ? box : null; n; n = n.parentElement) scrolled.push([n, n.scrollTop]);
  box.replaceChildren(...nodes);
  if (held) /** @type {HTMLElement | null} */ (box.querySelector(`[data-badges="${held}"]`))?.focus({preventScroll: true});
  for (const [n, top] of scrolled) n.scrollTop = top;
}

// A folded list that always shows its count. `key` names it across re-renders.
export function fold(key, summary, rows) {
  const d = el("details", {open: openFolds.has(key)}, el("summary", null, summary), rows);
  d.addEventListener("toggle", () => { if (d.open) openFolds.add(key); else openFolds.delete(key); });
  return d;
}

export const mmss = s => { s = Math.max(0, Math.round(s)); return s >= 3600 ? `${Math.floor(s / 3600)}h${String(Math.floor(s % 3600 / 60)).padStart(2, "0")}m` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`; };
