// The Pull requests panel.
import {ago, el, empty, lamp, link, row} from "./dom.js";
import {now, show} from "./state.js";

export const CHECK_LAMP = {passing: ["green", "checks passing"], failing: ["red", "checks failing"],
                    pending: ["amber", "checks running"], none: ["", "no checks"]};

export const REVIEW = {APPROVED: "approved", CHANGES_REQUESTED: "changes", REVIEW_REQUIRED: "review"};

export function renderPrs(st) {
  const out = [];
  let total = 0;
  for (const p of st.projects.filter(p => show(p.id))) {
    const prs = st.prs[p.id];
    if (prs === undefined) { out.push(el("h3", null, p.id, el("span", {class: "err"}, "loading"))); continue; }
    if (prs.error) { out.push(el("h3", null, p.id, el("span", {class: "err"}, prs.error))); continue; }
    total += prs.length;
    out.push(el("h3", null, p.id, el("span", null, prs.length)));
    for (const pr of prs) {
      const [kind, title] = CHECK_LAMP[pr.checks];
      out.push(row(lamp(kind, title), [link(pr.url, "#" + pr.number, "key"), pr.title],
                   [REVIEW[pr.review] || "", ago(now() - Date.parse(pr.updated_at) / 1000)], pr.draft ? "draft" : null));
    }
  }
  document.getElementById("n-prs").textContent = String(total);
  document.getElementById("prs").replaceChildren(...(out.length ? out : [empty("No projects.")]));
}
