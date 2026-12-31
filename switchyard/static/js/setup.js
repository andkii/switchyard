// Setup from the page: adapters, projects, agents, and the checks that say whether Switchyard is ready.
import {api} from "./api.js";
import {checkText} from "./checkmodel.js";
import {el, empty} from "./dom.js";
import {openDrawer, reloadDrawer} from "./drawer.js";
import {notice} from "./notice.js";
import {credentialRow} from "./settings.js";

function adapterForm(s, reload) {
  const pick = el("select", {"aria-label": "Tracker"}, ...s.adapters.map(a => el("option", {value: a.name}, a.name)));
  const args = el("span");
  const note = el("span", {class: "note"});
  const inputs = new Map();
  const draw = () => {
    inputs.clear();
    const adapter = s.adapters.find(a => a.name === pick.value);
    args.replaceChildren(...adapter.arguments.map(a => {
      const input = el("input", {type: "text", spellcheck: "false", placeholder: a.label, "aria-label": a.label, size: "40"});
      inputs.set(a.name, input);
      return input;
    }));
  };
  pick.addEventListener("change", draw);
  draw();
  const add = el("button", {type: "button", onclick: async () => {
    try {
      await api("/api/setup/tracker", "POST", {adapter: pick.value, arguments: Object.fromEntries([...inputs].map(([k, v]) => [k, v.value]))});
      await reload();
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "Add tracker");
  return el("div", {class: "cred-check"}, pick, args, add, note);
}

function projectsButton(tracker) {
  const out = el("div", {class: "note"});
  const btn = el("button", {type: "button", onclick: async () => {
    out.textContent = "Checking.";
    try {
      const r = await api("/api/setup/projects", "POST", {tracker});
      out.className = "note " + (r.ok ? "good" : "bad");
      out.textContent = r.ok ? (r.projects.length ? "Connected. Projects: " + r.projects.map(p => `${p.name} (${p.id})`).join(", ") : "Connected, and the tracker shows no project.")
                             : "Failed: " + r.error;
    } catch (err) { out.textContent = err.message; out.className = "note bad"; }
  }}, "Check connection and list projects");
  return el("div", {class: "cred-check"}, btn, out);
}

function agentRows(s, refresh) {
  return s.agents.map(a => {
    const note = el("span", {class: "note"});
    const use = el("button", {type: "button", disabled: !a.command, onclick: async () => {
      try { await api("/api/setup/agent", "POST", {name: a.name}); await refresh(); } catch (err) { note.textContent = err.message; note.className = "note bad"; }
    }}, (s.draft.agents || {})[a.name] ? "Use again" : "Use");
    return el("div", {class: "cred-check"}, el("span", null, a.name), el("span", {class: "muted"}, a.command ? `${a.command}${a.version ? " (" + a.version + ")" : ""}` : "not found on PATH"),
              use, (s.draft.agents || {})[a.name] ? el("span", {class: "src stored"}, "added") : null, note);
  });
}

function projectForm(s, refresh) {
  const field = (label, attrs) => el("input", Object.assign({type: "text", spellcheck: "false", placeholder: label, "aria-label": label, size: "30"}, attrs));
  const id = field("Project id (a short name)"), repo = field("Repository path (the main checkout)", {size: "50"});
  const branch = field("Default branch (empty: read from origin/HEAD)", {size: "36"});
  const tracker = el("select", {"aria-label": "Tracker"}, ...s.trackers.map(t => el("option", {value: t}, t)));
  const project = field("Tracker project"), progress = el("select", {"aria-label": "State when work starts"}), review = el("select", {"aria-label": "State when a PR is open"});
  const note = el("span", {class: "note"}), listing = el("div", {class: "muted"});
  const none = el("option", {value: ""}, "(none)");
  const fillStates = states => { for (const sel of [progress, review]) sel.replaceChildren(none.cloneNode(true), ...states.filter(x => !["completed", "cancelled"].includes(x.category)).map(x => el("option", {value: x.name}, x.name))); };
  fillStates([]);
  const find = el("button", {type: "button", onclick: async () => {
    note.textContent = "Asking the tracker."; note.className = "note";
    try {
      const r = await api("/api/setup/projects", "POST", {tracker: tracker.value});
      if (!r.ok) { note.textContent = r.error; note.className = "note bad"; return; }
      note.textContent = "";
      listing.replaceChildren("Projects: ", ...r.projects.map(p => el("button", {type: "button", onclick: async () => {
        project.value = p.id;
        const st = await api("/api/setup/states", "POST", {tracker: tracker.value, project: p.id});
        if (st.ok) fillStates(st.states); else { note.textContent = st.error; note.className = "note bad"; }
      }}, p.name)));
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "List the tracker's projects");
  const add = el("button", {type: "button", onclick: async () => {
    try {
      await api("/api/setup/project", "POST", {id: id.value, repo: repo.value, tracker: tracker.value, tracker_project: project.value,
                                               state_in_progress: progress.value, state_in_review: review.value,
                                               default_branch: branch.value});
      await refresh();
    } catch (err) { note.textContent = err.message; note.className = "note bad"; }
  }}, "Add project");
  const added = (s.draft.projects || []).map(p => el("div", {class: "muted"}, `Added: ${p.id} (${p.repo}, branch ${p.default_branch})`));
  return [...added, el("div", {class: "cred-check"}, id, repo, branch), el("div", {class: "cred-check"}, tracker, find, project), listing,
          el("div", {class: "cred-check"}, el("span", {class: "muted"}, "Work started:"), progress, el("span", {class: "muted"}, "PR open:"), review, add, note)];
}

// Finish: the first answer lists every guarded value (commands, paths, the standard pipelines) grouped by table; Confirm sends the digest.
function finishBlock(refresh) {
  const out = el("div");
  const say = (text, bad) => out.replaceChildren(el("div", {class: "note" + (bad ? " bad" : "")}, text));
  async function restart() {
    try {
      const {started} = await api("/api/restart", "POST");
      say("Restarting. This page reconnects when the server is back.");
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 1000));
        try { if ((await api("/api/state")).started !== started) { location.reload(); return; } } catch { /* not back yet */ }
      }
      say("The server did not come back within a minute: check its log.", true);
    } catch (err) { say(err.message, true); }
  }
  async function finish(confirm) {
    try {
      const r = await api("/api/setup/finish", "POST", confirm ? {confirm} : {});
      out.replaceChildren(el("div", {class: "note good"}, "Saved." + (r.selftest_needed ? " Run `switchyard selftest` before the first run." : "")),
                          el("button", {type: "button", disabled: !r.restart_possible, title: r.restart_blocker || "", onclick: restart}, "Restart now"),
                          ...(r.restart_blocker ? [el("div", {class: "note bad"}, "Restart is not possible now: " + r.restart_blocker)] : []));
    } catch (err) {
      if (err.body && err.body.guarded) {
        const groups = new Map();
        for (const c of err.body.guarded) { const key = c.path.slice(0, 2).join("."); groups.set(key, [...(groups.get(key) || []), c]); }
        out.replaceChildren(el("div", {class: "muted"}, "These settings can change what an agent may do or run. Check them, then confirm."),
          ...[...groups].map(([key, list]) => el("details", null, el("summary", null, `${key} (${list.length})`),
              ...list.map(c => el("div", {class: "muted"}, c.path.join(".") + " = " + JSON.stringify(c.new))))),
          el("button", {type: "button", onclick: () => finish(err.body.digest)}, "Confirm and save"));
      } else say(err.message, true);
    }
  }
  return el("div", null, el("button", {type: "button", onclick: () => finish()}, "Finish"), out);
}

// "Ready to run": the checks of `doctor` (one function on the server) with the action each failing one has. Every action shows the
// exact command first and runs only on the click that confirms it; the plugin is shown to copy, never installed from here.
function readyBlock() {
  const out = el("div"), job = el("div", {class: "muted"});
  let timer = null;
  const pollSelftest = async () => {
    let j;
    try { j = await api("/api/setup/selftest"); } catch { timer = null; return; }
    job.replaceChildren(...j.lines.map(l => el("div", null, l)), j.running ? el("div", {class: "note"}, "Running.") : j.code === null ? "" : el("div", {class: "note " + (j.code === 0 ? "good" : "bad")}, j.code === 0 ? "Passed." : "Failed."));
    if (j.running) timer = setTimeout(pollSelftest, 1500); else timer = null;
  };
  const hooksAction = plan => {
    const note = el("span", {class: "note"});
    if (plan.refused) return el("div", {class: "muted"}, `${plan.project}: ${plan.refused}`);
    const box = el("div", {class: "muted"}, `${plan.project}: `);
    const show = el("button", {type: "button", onclick: async () => {
      try {
        const r = await api("/api/setup/hooks", "POST", {project: plan.project});
        box.replaceChildren(`${plan.project}: this runs `, el("code", null, r.plan.command.join(" ")), " and writes the two hooks into ", el("code", null, r.plan.directory), r.plan.replaces ? " (the hooks already there are replaced). " : ". ", note,
          el("button", {type: "button", onclick: async () => {
            try { await api("/api/setup/hooks", "POST", {project: plan.project, confirm: r.plan.directory}); box.replaceChildren(`${plan.project}: hooks set.`); }
            catch (err) { note.textContent = err.message; note.className = "note bad"; }
          }}, "Confirm"));
      } catch (err) { note.textContent = err.message; note.className = "note bad"; }
    }}, "Set the hooks");
    box.append(show, note);
    return box;
  };
  const runChecks = async withHooks => {
    out.replaceChildren(empty(withHooks ? "Running the checks and the hooks in a scratch repository." : "Running the checks."));
    try {
      const r = await api("/api/setup/checks" + (withHooks ? "?hooks=1" : ""));
      const rows = r.checks.map(c => { const text = checkText(c); return el("div", {class: "cred-check"}, el("span", {class: "src " + (c.status === "ok" ? "stored" : "unset")}, c.status),
        el("span", null, c.name), text ? el("span", {class: "muted"}, text) : null); });
      const extra = [];
      const hooksRow = r.checks.find(c => c.name === "git hooks");
      if (hooksRow && hooksRow.status !== "ok") extra.push(...r.hooks.filter(h => !h.current || (hooksRow.problem || "").includes(h.project + ":")).map(hooksAction));
      if (hooksRow && !withHooks) extra.push(el("div", {class: "muted"}, "The hooks are not run until you ask: ", el("button", {type: "button", onclick: () => runChecks(true)}, "Test the hooks in a scratch repository")));
      if (r.guard_plugin) {
        const installed = r.plugins.includes(r.guard_plugin);
        extra.push(el("div", {class: "muted"}, installed ? `The guard plugin ${r.guard_plugin} is installed.` : "The guard plugin is not installed. Switchyard installs no plugin: run this yourself, then run the checks again: ",
          installed ? null : el("code", null, r.guard_install), installed ? null : el("button", {type: "button", onclick: () => (navigator.clipboard ? navigator.clipboard.writeText(r.guard_install) : Promise.reject(new Error("no clipboard on plain http"))).catch(() => notice("Copy it by hand: " + r.guard_install, true))}, "Copy")),
          el("div", {class: "muted"}, "Plugins you can use in settings (installed): " + (r.plugins.join(", ") || "none")));
      }
      const selftest = el("button", {type: "button", onclick: async () => {
        if (!confirm("The selftest starts real agent sessions and uses a few turns of your plan. Run it?")) return;
        try { await api("/api/setup/selftest", "POST", {}); if (!timer) pollSelftest(); } catch (err) { notice(err.message, true); }
      }}, "Run the selftest");
      out.replaceChildren(...rows, ...extra, selftest);
    } catch (err) { out.replaceChildren(el("div", {class: "bad"}, err.message)); }
  };
  const run = el("button", {type: "button", onclick: () => runChecks(false)}, "Run the checks");
  pollSelftest();                                       // a selftest started before this drawer was opened still shows
  return el("div", null, run, out, job);
}

export function openSetup() {
  openDrawer("Set up Switchyard", async () => {
    const s = await api("/api/setup");
    if (!s.setup) return [el("div", {class: "muted"}, "Switchyard is set up. Change its settings under Settings."), el("h3", null, "Ready to run"), readyBlock()];
    const creds = (await api("/api/credentials")).credentials;
    const refresh = async () => reloadDrawer();
    const broken = s.draft_error ? el("div", {class: "bad"}, "The saved steps cannot be used and are ignored: " + s.draft_error + " ",
      el("button", {type: "button", onclick: async () => { await api("/api/setup/discard", "POST", {}); await refresh(); }}, "Discard them and start again")) : null;
    const defaults = el("button", {type: "button", onclick: async () => {
      try { await api("/api/setup/defaults", "POST", {}); await refresh(); } catch (err) { notice(err.message, true); }
    }}, "Add the standard pipelines");
    return [broken,
            el("div", {class: "muted"}, `Not set yet: ${s.missing.join(", ") || "nothing: press Finish"}. Each step is saved as you go; nothing here edits a file.`),
            el("h3", null, "1. Tracker"),
            ...s.trackers.map(t => el("div", null, el("div", {class: "cred-name"}, t, el("span", {class: "src stored"}, "added")),
                ...creds.filter(c => c.trackers.includes(t)).map(c => credentialRow(c, refresh)), projectsButton(t))),
            adapterForm(s, refresh),
            el("h3", null, "2. Agent"), ...agentRows(s, refresh),
            el("h3", null, "3. Project"), ...(s.trackers.length ? projectForm(s, refresh) : [empty("Add a tracker first.")]),
            el("h3", null, "4. Standard pipelines"),
            el("div", {class: "muted"}, "The deliver and investigate pipelines and the tool lists of the agent's roles. Needs the Claude agent."), defaults,
            el("h3", null, "5. Finish"), finishBlock(refresh),
            el("h3", null, "6. Ready to run (after Finish and the restart)"), readyBlock()];
  });
}
