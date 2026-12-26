// Send back (docs/designs/send-back.md section 5): the field that sends an ended run back with findings, and what the drawer of a sent-back run says.
import {api} from "./api.js";
import {el} from "./dom.js";
import {notice} from "./notice.js";

// What the owner has typed and what the server answered, per run: kept here and not in the DOM, so that a redraw of the panel loses nothing.
const drafts = new Map();

/** @param {string} id */
function draftOf(id) {
  if (!drafts.has(id)) {
    // Needs you and the drawer can each have a form of one run: `views` holds the newest of each place, and `paint` draws them all
    const views = new Map();
    drafts.set(id, {open: false, text: "", filled: "", refusal: "", changes: [], busy: false, views, paint: () => views.forEach(view => view())});
  }
  return drafts.get(id);
}

// A check's name is set by whatever reports the check, and the field's text becomes a prompt: a character that would not show is written as <U+XXXX>,
// as on the card of a proposal (web/routes/runs.py `unhidden`), a line break too, and a long name is cut.
const HIDDEN = /(?! )[\p{C}\p{Z}\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\u{e0100}-\u{e01ef}]/gu;
const MAX_NAME = 200;          // characters of a check's name
const MAX_FILLED = 10000;          // characters of the filled-in names: half of the field's limit, so that the owner has room to add to them
/** A check's name as the page shows it and fills it in. @param {string} name */
export const shownName = name => {
  const chars = [...name];
  return chars.slice(0, MAX_NAME).join("").replace(HIDDEN, c => `<U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}>`) + (chars.length > MAX_NAME ? "…" : "");
};

/** What the field holds before the owner writes in it: the failing checks of the pull request, by name; empty when none fails. @param {string[]} [failing] */
const suggested = failing => {
  if (!failing || !failing.length) return "";
  let text = "CI fails on the pull request. Fix these failing checks:";
  for (const [i, name] of failing.entries()) {
    const line = "\n- " + shownName(name);
    if (text.length + line.length > MAX_FILLED) return `${text}\n- and ${failing.length - i} more, not named here`;
    text += line;
  }
  return text;
};

/**
 * A proposed send-back that was refused at its confirmation: its text goes into the run's field, after what the owner has typed there, with the refusal.
 * @param {string} id the run
 * @param {string} text the proposed findings
 * @param {string} refusal
 * @param {string[]} [changes] the uncommitted paths, when those are what refused it
 */
export function keepProposal(id, text, refusal, changes) {
  const draft = draftOf(id);
  const kept = draft.text.trim() && draft.text !== text && draft.text !== draft.filled ? `${draft.text}\n\n${text}` : text;      // the filled-in text is not the owner's
  Object.assign(draft, {open: true, text: kept, refusal, changes: changes || []});
  draft.paint();
}

/**
 * The parts of an ended run's row: `button` goes beside Reviewed, `form` under the row. A pipeline that cannot run a send-back has the reason in place
 * of the button and no form; a run that is not one to send back has neither. `open` is whether the field is shown.
 * @param {Run} run
 * @param {"needs" | "drawer"} [place] where the parts go
 */
export function sendBack(run, place = "needs") {
  if (!run.send_back) return {button: null, form: null};
  if (run.send_back.why_not) return {button: el("span", {class: "muted"}, `cannot be sent back: ${run.send_back.why_not}`), form: null};
  const draft = draftOf(run.id);
  // the names follow the checks as long as the owner has not changed the text: what they wrote, or emptied, stays
  if (draft.text === draft.filled) draft.text = draft.filled = suggested(run.failing_checks);
  const submit = async keep => {
    if (draft.busy) return;
    if (!draft.text.trim()) {
      Object.assign(draft, {refusal: "Write the findings first: the new run is told this text.", changes: []});
      draft.paint();
      return;
    }
    // text the owner pressed Send with is theirs, the filled-in one too: a change of the checks does not replace it, and a proposal goes after it
    Object.assign(draft, {busy: true, filled: null, refusal: "", changes: []});
    draft.paint();
    const said = draft.text;
    try {
      await api(`/api/runs/${encodeURIComponent(run.id)}/send_back`, "POST", {text: said, keep_changes: keep});
      // a refused proposal may have added its text while the request was out: that was not sent, and stays
      const unsent = draft.text.slice(said.length).replace(/^\n+/, "");
      Object.assign(draft, {open: !!unsent, text: unsent, refusal: unsent ? "This proposed text was not sent." : "", changes: []});
      notice("Sent back: a new run started.");
    } catch (err) {                  // the text stays: the owner corrects what was refused and sends it again
      Object.assign(draft, {refusal: err.message, changes: (err.body && err.body.changes) || []});
    }
    draft.busy = false;
    draft.paint();                   // the newest forms of this run: the panel or the drawer may have been drawn again meanwhile
  };
  const area = el("textarea", {rows: "4", maxlength: "20000", "aria-label": "Findings", placeholder: "What is wrong: the findings for the new run", "data-run": run.id,
                               "data-draft": "",          // `paint` gives it its text: a redraw of Needs you does not put the old field's back
                               oninput: () => {          // the other place's field shows it too: its button sends the draft
                                 draft.text = area.value;
                                 draft.views.forEach((view, at) => { if (at !== place) view(); });
                               }});
  const send = el("button", {type: "button", onclick: () => submit(false)}, "Send back");
  const said = el("div");
  const form = el("div", {class: "answer"}, area, send, said);
  draft.views.set(place, () => {
    form.hidden = !draft.open;
    area.value = draft.text;
    area.readOnly = draft.busy;      // what is typed while the request is out would be lost when it succeeds
    send.disabled = draft.busy;
    said.replaceChildren(...(draft.refusal ? [el("div", {class: "bad"}, draft.refusal)] : []),
      ...(draft.changes.length ? [el("ul", null, ...draft.changes.map(path => el("li", null, path))),
                                  el("button", {type: "button", title: "The new run is told these paths and commits or undoes each", onclick: () => submit(true)},
                                     "Send back and hand these changes to the agent")] : []));
  });
  draft.paint();
  const button = el("button", {type: "button", title: "Start a new run on the same branch with your findings",
                               onclick: () => { draft.open = !draft.open; draft.paint(); if (draft.open) area.focus(); }}, "Send back");
  return {button, form, open: draft.open};
}

/**
 * The drawer lines of a sent-back run: the run it was sent back from, as a link, and the findings. Empty for an ordinary run.
 * @param {{sent_back_from: string | null, sent_back_text?: string | null}} d
 * @param {(id: string) => void} open opens a run in the drawer
 */
export function sentBackNodes(d, open) {
  const from = d.sent_back_from;
  if (!from) return [];
  return [el("p", {class: "muted"}, "sent back from run ", el("a", {href: "#", onclick: e => { e.preventDefault(); open(from); }}, from.slice(0, 8))),
          ...(d.sent_back_text ? [el("div", {class: "pending-text"}, d.sent_back_text)] : [])];
}
