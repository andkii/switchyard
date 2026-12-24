// The events Switchyard recorded (observability.md 4.8): the unseen errors in Needs you, and the Events view in the drawer.
import {api} from "./api.js";
import {el, empty, lamp, row} from "./dom.js";
import {openDrawer} from "./drawer.js";
import {act} from "./notice.js";
import {openRun, when} from "./runs.js";
import {now} from "./state.js";

const LISTED = 200;                                    // the newest matches the view shows; `switchyard events` reads older ones
const SINCE = [["1 h", 3600], ["24 h", 86400], ["7 d", 604800], ["all", 0]];
const LEVEL_LAMP = {error: "red", warn: "amber"};
const DEFAULTS = {errors: true, kind: "", run: "", since: 0};

const filters = {...DEFAULTS};
let latest = 0;                                        // the newest list request: an older answer that comes after it is dropped

const markSeen = ids => act("/api/eventlog/seen", {ids}, "Marked as seen.");

const toView = (text, at) => el("a", {href: "#", class: "title", title: text, onclick: e => { e.preventDefault(); openEvents(at); }}, text);

/** The Needs-you lines: one for each of the newest unseen errors the state carries, and how many more there are. @param {Snapshot} st */
export function errorLines(st) {
  const {count, events} = st.events;
  const lines = events.map(e => row(lamp("red", "error"), [toView(`${e.kind}: ${e.message}`, e.id)],
    [when(e.at), el("button", {type: "button", onclick: () => markSeen([e.id])}, "Mark seen")]));
  if (count > events.length) lines.push(el("div", null, toView(`${count - events.length} more unseen errors`)));
  return lines;
}

/** Opens the view with errors only; `at`: the id of the event to show. @param {number} [at] */
export function openEvents(at) {
  Object.assign(filters, DEFAULTS);
  let pending = at;                                    // shown once: a Reload stays where the owner is
  openDrawer("Events", () => { const show = pending; pending = undefined; return eventsView(show); });
}

async function eventsView(at) {
  const list = el("div");
  let unseen = [];
  const markAll = el("button", {type: "button", title: "Mark every unseen error listed here as seen",
                                onclick: async () => { if (await markSeen(unseen)) refresh(); }}, "Mark all seen");
  const errors = el("input", {type: "checkbox", checked: filters.errors, onchange: () => { filters.errors = errors.checked; refresh(); }});
  const kind = el("select", {"aria-label": "Kind", onchange: () => { filters.kind = kind.value; refresh(); }}, el("option", {value: ""}, "every kind"));
  const run = el("input", {type: "text", size: "10", maxlength: "36", value: filters.run, placeholder: "run id", "aria-label": "Run",
                           onchange: () => { filters.run = run.value.trim(); refresh(); }});
  const since = el("select", {"aria-label": "Since", onchange: () => { filters.since = Number(since.value); refresh(); }},
                   ...SINCE.map(([label, seconds]) => el("option", {value: seconds, selected: seconds === filters.since}, label)));

  const line = e => el("div", {class: "recorded" + (e.id === at ? " at" : "")},
    lamp(LEVEL_LAMP[e.level] || "", e.level), el("span", {class: "muted", title: e.time}, when(e.at)), el("b", null, e.kind),
    el("span", {class: "message"}, e.message),
    e.run_id ? el("a", {href: "#", onclick: ev => { ev.preventDefault(); openRun(e.run_id); }}, "open the run") : null,
    e.level !== "error" ? null : e.seen ? el("span", {class: "muted"}, "seen")
      : el("button", {type: "button", onclick: async () => { if (await markSeen([e.id])) refresh(); }}, "Mark seen"));

  async function refresh() {
    const mine = ++latest;
    const query = new URLSearchParams({limit: String(LISTED)});
    if (filters.errors) query.set("errors", "1");
    if (filters.kind) query.set("kind", filters.kind);
    if (filters.run) query.set("run", filters.run);
    if (filters.since) query.set("since", String(Math.floor(now() - filters.since)));
    let out;
    try {
      out = await api("/api/eventlog?" + query);
    } catch (err) {
      if (mine !== latest) return;
      unseen = [];
      markAll.disabled = true;
      list.replaceChildren(el("div", {class: "bad"}, err.message));
      return;
    }
    if (mine !== latest) return;
    if (kind.options.length === 1) kind.append(...out.kinds.map(k => el("option", {value: k}, k)));
    kind.value = filters.kind;                          // a rebuilt view shows the filter it applies
    unseen = out.events.filter(e => e.level === "error" && !e.seen).map(e => e.id);
    markAll.disabled = !unseen.length;
    list.replaceChildren(...(out.events.length ? out.events.map(line) : [empty("No event matches.")]),
      ...(out.events.length === LISTED ? [empty(`These are the newest ${LISTED}; switchyard events reads older ones.`)] : []));
    const shown = list.querySelector(".recorded.at");
    if (shown) { at = undefined; setTimeout(() => shown.scrollIntoView({block: "center"}), 0); }     // after the drawer has taken the nodes
  }

  await refresh();
  return [el("div", {class: "event-filters"}, el("label", null, errors, " errors only"), kind, run, el("label", null, "since ", since), markAll), list];
}
