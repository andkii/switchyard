// One pass over every panel, and the drawers that follow the state. Panels ask for it through `redraw` (redraw.js) so that none of them imports this file.
import {renderAssistants} from "./assistants.js";
import {refreshWorkflow, renderFlows} from "./designs.js";
import {el} from "./dom.js";
import {renderAuto, renderEventCount, renderFilter, renderTrack, renderUsage} from "./header.js";
import {renderNeeds} from "./needs.js";
import {renderPrs} from "./prs.js";
import {refreshRunDetail, renderRuns, runDetailSig} from "./runs.js";
import {renderSessions} from "./sessions.js";
import {openSetup} from "./setup.js";
import {state} from "./state.js";
import {renderTasks} from "./tasks.js";

export function render() {
  if (!state.snapshot) return;
  const st = state.snapshot;
  document.getElementById("errors").replaceChildren(
    ...Object.entries(st.errors).map(([source, msg]) => el("div", null, source + ": " + msg)));
  renderFilter(st); renderUsage(st); renderTrack(st); renderEventCount(st);
  renderAuto(st); renderNeeds(st); renderRuns(st); renderFlows(st); renderSessions(st); renderAssistants(st); renderPrs(st); renderTasks(st);
  document.getElementById("setup-open").textContent = st.setup ? "Set up" : "Checks";   // the way back into the setup, and later the checks
  if (st.setup && !state.setupShown) { state.setupShown = true; openSetup(); }          // a server with no complete config opens the setup once
  if (state.flowOpen && !document.getElementById("drawer").hidden) {
    const sig = JSON.stringify((st.workflows || []).find(w => w.id === state.flowOpen.id) || null);
    if (sig !== state.flowOpen.sig) { state.flowOpen.sig = sig; refreshWorkflow(); }
  }
  if (state.runDetail && !document.getElementById("drawer").hidden) {
    const sig = runDetailSig(st, state.runDetail.id);
    if (sig !== state.runDetail.sig) { state.runDetail.sig = sig; refreshRunDetail(); }       // only when this run or the failing checks changed, not on every tick of the state
  }
}
