// The one way a panel asks for the page to be drawn again without importing every other panel: main.js registers the function.

let renderer = null;
export const setRenderer = fn => { renderer = fn; };
export const redraw = () => { if (renderer) renderer(); };
