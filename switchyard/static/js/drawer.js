// The side drawer that task, run, design, log and settings views are shown in.
import {el, empty} from "./dom.js";
import {state} from "./state.js";

let drawerLoad = null;             // reloads what the drawer shows

// What else fills the drawer (Ask) says here what to stop when the drawer is shown again or closed; the drawer does not know those panels.
const releasers = [];
export const onDrawerReplaced = fn => { releasers.push(fn); };
const releaseDrawer = () => { for (const fn of releasers) fn(); };

// Shows the drawer with a title and stops whatever filled it before.
export function showDrawer(title, reloadable) {
  state.runDetail = null;
  state.flowOpen = null;
  releaseDrawer();
  state.drawerSeq++;
  drawerLoad = null;
  document.getElementById("drawer-title").replaceChildren(title);
  document.getElementById("drawer-reload").hidden = !reloadable;
  document.getElementById("drawer").style.zIndex = String(++state.topZ);   // in front of every session window
  document.getElementById("drawer").hidden = false;
}

export function openDrawer(title, load) {
  showDrawer(title, true);
  drawerLoad = load;
  document.getElementById("drawer-close").focus();
  reloadDrawer();
}

export async function reloadDrawer(fresh) {
  const seq = ++state.drawerSeq;
  const body = document.getElementById("drawer-body");
  body.replaceChildren(empty("Loading."));
  let nodes;
  try {
    nodes = [await drawerLoad(fresh === true)].flat();
  } catch (err) {
    nodes = [el("div", {class: "bad"}, err.message)];
  }
  if (seq === state.drawerSeq) body.replaceChildren(...nodes.filter(n => n != null && n !== false));   // a null in the list would be shown as the text "null"   // a newer load or a close makes this one stale
}

export function closeDrawer() {
  state.runDetail = null;
  state.flowOpen = null;
  document.getElementById("drawer").hidden = true;
  document.getElementById("drawer-body").replaceChildren();        // nothing typed into a field stays in a hidden page
  drawerLoad = null;
  state.drawerSeq++;
  releaseDrawer();
}
