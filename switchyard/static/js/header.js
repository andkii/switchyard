// The header: project filter, plan usage, the track of counts, the scheduler button.
import {api} from "./api.js";
import {FILTER_KEY, OTHER, WINDOW_LABEL} from "./constants.js";
import {ago, el, lamp} from "./dom.js";
import {notice} from "./notice.js";
import {redraw} from "./redraw.js";
import {needsYou, notRunning, sessionsShown} from "./sessions.js";
import {now, show, state} from "./state.js";

export function renderFilter(st) {
  const ids = st.projects.map(p => p.id);
  if (st.hand_sessions.some(s => !s.project)) ids.push(OTHER);
  if (state.filter && !ids.includes(state.filter)) state.filter = "";
  const chip = (id, text) => el("button", {type: "button", "aria-pressed": String(state.filter === id),
    onclick: () => { state.filter = id; sessionStorage.setItem(FILTER_KEY, id); redraw(); }}, text);
  document.getElementById("filter").replaceChildren(chip("", "All"), ...ids.map(id => chip(id, id)));
}

export function renderUsage(st) {
  const lim = st.usage_limits;
  document.getElementById("usage").replaceChildren(...st.usage.map(u => {
    const ceiling = lim.ceiling_pct[u.window];
    const stale = now() - u.observed_at > lim.max_age_s;
    const fill = el("span", {class: "fill"});
    const tick = el("span", {class: "tick"});
    fill.style.width = Math.min(100, u.used_pct) + "%";
    tick.style.left = ceiling + "%";
    const title = `${u.agent} ${WINDOW_LABEL[u.window]}: ${u.used_pct}% used, ceiling ${ceiling}%, resets in ` +
                  `${ago(u.resets_at - now())}, ${u.source} ${ago(now() - u.observed_at)} ago` + (stale ? " (stale)" : "");
    return el("div", {class: "meter" + (u.used_pct >= ceiling ? " over" : "") + (stale ? " stale" : ""), title},
              el("span", null, u.agent + " " + WINDOW_LABEL[u.window]), el("span", {class: "gauge"}, fill, tick),
              el("span", {class: "val"}, Math.round(u.used_pct) + "%"), el("span", {class: "sub"}, ago(u.resets_at - now())));
  }));
}

export function renderTrack(st) {
  const count = {ready: 0, in_progress: 0, in_review: 0};
  let prs = 0, failing = 0, reviewSet = false;
  for (const p of st.projects.filter(p => show(p.id))) {
    const tasks = st.tasks[p.id];
    if (Array.isArray(tasks)) {
      for (const t of tasks) {
        if (t.ready) count.ready++;
        if (t.state === p.state_in_review) count.in_review++;
        else if (p.state_in_progress ? t.state === p.state_in_progress : t.category === "started") count.in_progress++;
      }
    }
    if (p.state_in_review) reviewSet = true;
    const list = st.prs[p.id];
    if (Array.isArray(list)) { prs += list.length; failing += list.filter(pr => pr.checks === "failing").length; }
  }
  const station = (n, label, extra) => el("li", null, el("span", {class: "count"}, n), el("span", {class: "label"}, label), extra);
  document.getElementById("track").replaceChildren(
    station(count.ready, "Ready"), station(count.in_progress, "In progress"),
    reviewSet ? station(count.in_review, "In review") : station("–", "In review", el("span", {class: "sub"}, "not set")),
    station(prs, "Open PRs", failing ? el("span", {class: "bad"}, failing + " failing") : null));
  const sessions = sessionsShown(st);
  const signal = (kind, n, label) => el("span", null, lamp(kind, label), el("b", null, n), label);
  document.getElementById("signals").replaceChildren(
    signal(sessions.some(needsYou) ? "red" : "", sessions.filter(needsYou).length, "needs you"),
    signal("green", sessions.filter(s => s.status === "busy").length, "busy"),
    signal("stale", sessions.filter(notRunning).length, "not running"));
}

// The number of unseen errors on the Events button; nothing when there are none.
export function renderEventCount(st) {
  document.getElementById("n-events").textContent = st.events.count ? String(st.events.count) : "";
}

export function renderAuto(st) {
  // The Auto lamp (workflow.md 5D.3): shown only when a project has auto_dispatch, auto_done, auto_approve or auto_merge; the button pauses or resumes, and says why it is paused.
  const button = document.getElementById("auto"), auto = st.scheduler;
  button.hidden = !auto || !auto.enabled.length;
  if (button.hidden) return;
  button.textContent = auto.paused ? "Auto: paused" : "Auto: on";
  button.className = "gear " + (auto.paused ? "bad" : "ok");
  const waiting = Object.entries(auto.waiting || {}).map(([k, w]) => `${k || "all"}: ${w.message}`);
  button.title = [auto.paused ? "Unattended runs are paused" + (auto.reason ? ": " + auto.reason : "") + ". Click to resume." : "Unattended runs are on. Click to pause.",
                  auto.last_error ? "scheduler error: " + auto.last_error : "", auto.observer_error ? "PR check: " + auto.observer_error : "", ...waiting]
    .filter(Boolean).join("\n");
  button.onclick = async () => {
    try { await api("/api/scheduler", "POST", {paused: !auto.paused}); }
    catch (err) { notice(err.message, true); }
  };
}
