// The owner's layout as data: where a panel can be moved to. No DOM and no page state, so a test can try every move.

export const MAX_COLUMNS = 4;

/**
 * @typedef {{columns: string[][], widths: number[], heights: Record<string, number>}} BoardLayout
 * The layout with panel `id` put in column `to` at place `at` (a column past the last one is a new one, up to MAX_COLUMNS); a column left empty goes,
 * and the others keep their widths. Null when the move is not possible or changes nothing.
 * @param {BoardLayout} layout
 * @param {string} id
 * @param {number} to
 * @param {number} at
 * @returns {BoardLayout | null}
 */
export function movedLayout(layout, id, to, at) {
  const pairs = layout.columns.map((c, i) => ({ids: c.filter(p => p !== id), w: layout.widths[i]}));
  if (to < 0 || to > pairs.length || to >= MAX_COLUMNS) return null;
  if (to === pairs.length) pairs.push({ids: [], w: 1});
  pairs[to].ids.splice(Math.max(0, Math.min(at, pairs[to].ids.length)), 0, id);
  const kept = pairs.filter(c => c.ids.length);
  const moved = JSON.stringify(kept.map(c => c.ids)) !== JSON.stringify(layout.columns);
  if (!moved) return null;
  return {columns: kept.map(c => c.ids), widths: kept.map(c => c.w), heights: layout.heights};
}
