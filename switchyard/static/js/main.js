// Switchyard's page: starts it. The panels each live in their own module under /js; this file wires the token, the clock, the stream and the layout together.
import {ask} from "./ask.js";
import {TOKEN_KEY} from "./constants.js";
import {closeDrawer, reloadDrawer} from "./drawer.js";
import {openEvents} from "./events.js";
import {initLayout} from "./layout.js";
import {showLogin} from "./login.js";
import {expiry, renderNeeds} from "./needs.js";
import {setRenderer} from "./redraw.js";
import {render} from "./render.js";
import {capsText, redrawBadges} from "./runs.js";
import {openSettings} from "./settings.js";
import {openSetup} from "./setup.js";
import {now, state} from "./state.js";
import {setStatus, stream} from "./stream.js";
import {syncTaskView} from "./taskview.js";

// Once a second only the clocks change: elapsed time and expiry are rewritten in place, nothing is rebuilt.
function tick() {
  if (!state.snapshot) return;
  for (const n of /** @type {NodeListOf<HTMLElement>} */ (document.querySelectorAll("[data-run-id]"))) {
    const r = (state.snapshot.runs || []).find(x => x.id === n.dataset.runId);
    if (r && r.status === "running") n.textContent = capsText(r);
  }
  for (const n of /** @type {NodeListOf<HTMLElement>} */ (document.querySelectorAll("[data-badges]"))) {
    const r = (state.snapshot.runs || []).find(x => x.id === n.dataset.badges);
    if (r && r.status === "running") redrawBadges(n, r);
  }
  for (const n of /** @type {NodeListOf<HTMLElement>} */ (document.querySelectorAll("[data-pending-id]"))) {
    const p = (state.snapshot.pending || []).find(x => x.id === n.dataset.pendingId);
    if (p) n.textContent = expiry(p);
  }
  if ((state.snapshot.pending || []).some(p => p.expires_at <= now())) renderNeeds(state.snapshot);
}

function start() {
  const fromHash = location.hash.slice(1);
  if (fromHash) {
    localStorage.setItem(TOKEN_KEY, fromHash);
    history.replaceState(null, "", location.pathname + location.search);   // keep ?task=
  }
  state.token = localStorage.getItem(TOKEN_KEY);
  document.getElementById("drawer-close").addEventListener("click", closeDrawer);
  document.getElementById("drawer-reload").addEventListener("click", () => reloadDrawer(true));   // Reload skips caches
  document.getElementById("events-open").addEventListener("click", () => openEvents());
  document.getElementById("settings-open").addEventListener("click", openSettings);
  document.getElementById("setup-open").addEventListener("click", openSetup);
  setInterval(tick, 1000);
  document.getElementById("ask-form").addEventListener("submit", e => {
    e.preventDefault();
    const input = /** @type {HTMLInputElement} */ (document.getElementById("ask-input"));
    if (input.value.trim()) { ask(input.value.trim(), false); input.value = ""; }
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
  // A rotated token: opening the new URL in the same tab changes only the hash.
  window.addEventListener("hashchange", () => {
    if (location.hash.length > 1) { localStorage.setItem(TOKEN_KEY, location.hash.slice(1)); location.replace(location.pathname + location.search); }
  });
  if (!state.token) {
    setStatus("no token: open the URL that switchyard serve printed, or log in with the code", "down");
    showLogin();
    return;
  }
  window.addEventListener("popstate", syncTaskView);
  syncTaskView();
  initLayout();
  setInterval(render, 15000);      // keep ages current between events
  stream();
}

setRenderer(render);
start();
