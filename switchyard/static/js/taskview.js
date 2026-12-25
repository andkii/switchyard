// The task view: one task with its children, open PRs and sessions, in the place of the panels, at an address of its own.
import {api} from "./api.js";
import {el, empty, lamp, link, replaceKeepingFocus, row} from "./dom.js";
import {closeDrawer} from "./drawer.js";
import {CHECK_LAMP, REVIEW} from "./prs.js";
import {onOpenTask, runRow} from "./runs.js";
import {sessionRow} from "./sessions.js";

// It takes the place of the panels. Its address is ?task=<project>/<ref>, a query because the fragment carries the
// token. The tracker part is cached by the server for 30 s, so asking again on every state event is cheap.

let taskView = null;               // {project, ref} while the view is open

let taskViewSeq = 0;               // only the latest request may fill the view

function taskViewFromAddress() {
  const m = /[?&]task=([^&]*)/.exec(location.search);
  const parts = m ? m[1].split("/") : [];
  if (parts.length !== 2) return null;
  try { return {project: decodeURIComponent(parts[0]), ref: decodeURIComponent(parts[1])}; } catch { return null; }
}

function showTaskView(target) {
  const changed = !target !== !taskView || (target && taskView && (target.project !== taskView.project || target.ref !== taskView.ref));
  taskView = target;
  /** @type {HTMLElement} */ (document.querySelector("main.board")).hidden = !!target;
  document.getElementById("taskview").hidden = !target;
  if (!changed) return;
  taskViewSeq++;
  if (target) {
    document.getElementById("taskview").replaceChildren(empty("Loading."));
    refreshTaskView();
  }
}

export function openTaskView(project, ref) {
  closeDrawer();
  if (taskView && taskView.project === project && taskView.ref === ref) return;   // already shown: a second entry would make Back do nothing
  history.pushState({tv: 1}, "", location.pathname + "?task=" + encodeURIComponent(project) + "/" + encodeURIComponent(ref));
  showTaskView({project, ref});
}

onOpenTask(openTaskView);

function closeTaskView() {
  if (history.state && history.state.tv) { history.back(); return; }   // opened in this page: step back (popstate follows)
  history.replaceState(null, "", location.pathname);                  // opened from an address: no entry to step back to
  showTaskView(null);
}

export function syncTaskView() { showTaskView(taskViewFromAddress()); }

export async function refreshTaskView() {
  if (!taskView) return;
  const seq = ++taskViewSeq, target = taskView;
  let nodes;
  try {
    nodes = renderTaskView(target.project, await api(
      `/api/tasks/${encodeURIComponent(target.project)}/${encodeURIComponent(target.ref)}/view`));
  } catch (err) {
    nodes = [taskViewBar(null), el("div", {class: "bad"}, err.message)];
  }
  if (seq !== taskViewSeq || taskView !== target) return;
  const box = document.getElementById("taskview"), top = box.scrollTop;
  replaceKeepingFocus(box, nodes);
  box.scrollTop = top;               // a refresh on a state event must not jump the page to the top
}

function taskViewBar(task) {
  return el("div", {class: "tv-head"}, el("button", {type: "button", onclick: closeTaskView}, "Back"),
            task ? el("h2", null, link(task.url, task.key, "key"), " ", task.title) : el("h2", null, "Task view"));
}

function renderTaskView(project, v) {
  const t = v.task;
  const list = (title, rows, none) => [el("h3", null, title, el("span", null, rows.length)), ...(rows.length ? rows : [empty(none)])];
  const children = v.children === null
    ? [el("h3", null, "Children"), el("div", {class: "bad"}, v.children_error)]
    : list("Children", v.children.map(c => row(null,
        [el("a", {href: "#", class: "key", onclick: e => { e.preventDefault(); openTaskView(project, c.ref); }}, c.key), c.title],
        [c.state, link(c.url, "tracker")])), "No child tasks.");
  const prs = v.prs.map(pr => {
    const [kind, title] = CHECK_LAMP[pr.checks] || ["", "checks unknown"];
    return row(lamp(kind, title), [link(pr.url, "#" + pr.number, "key"), pr.title],
               [pr.draft ? "draft" : "open", REVIEW[pr.review] || ""], pr.draft ? "draft" : null);
  });
  return [taskViewBar(t),
          el("div", {class: "meta"}, t.state, t.kind && "kind " + t.kind),
          el("h3", null, "Brief"), el("p", {class: "brief"}, t.brief || "No brief."),
          el("h3", null, "Acceptance criteria"),
          t.criteria.length ? el("ol", null, t.criteria.map(c => el("li", null, c))) : empty("No criteria."),
          ...children,
          ...list("Runs", (v.runs || []).map(r => runRow(r)), "No runs on this task."),
          ...(v.prs_error ? [el("h3", null, "Pull requests"), el("div", {class: "bad"}, v.prs_error)]
                          : list("Pull requests", prs, "No open PRs.")),
          ...list("Sessions", v.sessions.map(sessionRow), "No sessions.")];
}
