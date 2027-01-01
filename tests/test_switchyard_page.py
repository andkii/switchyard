"""The page's modules (switchyard/static/js): every import resolves to a name the other module exports, the imports have no cycle,
and every module is used. A change that breaks one of these breaks the page in the browser, where nothing in the Python suite would see it."""
import os
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard.configuration import config, schema, settings  # noqa: E402
from switchyard.integrations import githost  # noqa: E402
from test_switchyard_runs import raw_config  # noqa: E402

JS = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "js")
JS_TESTS = os.path.join(os.path.dirname(__file__), "js")
TEST_IMPORT = re.compile(r'^import \{([^}]*)\} from "\.\./\.\./switchyard/static/js/([a-z0-9]+)\.js";$', re.M)
IMPORT = re.compile(r'^import \{([^}]*)\} from "\./([a-z0-9]+)\.js";$', re.M)
EXPORT = re.compile(r"^export (?:async function |function |const |let |class )(\w+)", re.M)


def modules():
    out = {}
    for name in sorted(os.listdir(JS)):
        if name.endswith(".js"):
            with open(os.path.join(JS, name), encoding="utf-8") as f:
                out[name[:-3]] = f.read()
    return out


class PageModules(unittest.TestCase):
    def setUp(self):
        self.sources = modules()
        self.exports = {m: set(EXPORT.findall(s)) for m, s in self.sources.items()}
        self.imports = {m: [(src, [n.strip() for n in names.split(",") if n.strip()]) for names, src in IMPORT.findall(s)]
                        for m, s in self.sources.items()}

    def test_every_import_line_is_understood(self):
        for m, s in self.sources.items():
            with self.subTest(module=m):
                self.assertEqual(len(IMPORT.findall(s)), len(re.findall(r"^import ", s, re.M)))

    def test_every_import_names_an_export_of_an_existing_module(self):
        for m, imports in self.imports.items():
            for src, names in imports:
                with self.subTest(module=m, source=src):
                    self.assertIn(src, self.sources)
                    self.assertEqual(sorted(set(names) - self.exports[src]), [])

    def test_imports_have_no_cycle(self):
        graph = {m: [src for src, _ in imports] for m, imports in self.imports.items()}
        done, path = set(), []

        def visit(m):
            self.assertNotIn(m, path, "import cycle: " + " > ".join(path[path.index(m):] + [m]) if m in path else "")
            if m in done:
                return
            path.append(m)
            for src in graph[m]:
                visit(src)
            path.pop()
            done.add(m)
        for m in graph:
            visit(m)

    def test_every_module_but_main_is_imported_and_every_export_used(self):
        used = {src: set() for src in self.sources}
        for imports in self.imports.values():
            for src, names in imports:
                used[src].update(names)
        for name in sorted(os.listdir(JS_TESTS)):          # what the node tests import counts as used
            with open(os.path.join(JS_TESTS, name), encoding="utf-8") as f:
                for names, src in TEST_IMPORT.findall(f.read()):
                    used[src].update(n.strip() for n in names.split(",") if n.strip())
        for m in self.sources:
            with self.subTest(module=m):
                if m != "main":
                    self.assertTrue(used[m], "no module imports it")
                self.assertEqual(sorted(self.exports[m] - used[m]), [], "exported and never imported")

    def test_main_is_what_the_page_loads(self):
        with open(os.path.join(JS, "..", "index.html"), encoding="utf-8") as f:
            self.assertIn('<script type="module" src="/js/main.js"></script>', f.read())


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class GuardMarks(unittest.TestCase):
    """The page marks the settings the server asks to confirm (configmodel.js isGuarded); the marks must not drift from settings.is_guarded."""
    PATHS = [("usage", "ceiling_pct", "five_hour"), ("usage", "max_age_s"), ("usage", "claude_snapshot"), ("limits", "max_parallel"), ("assistant", "model"),
             ("term", "max_open"), ("work", "design", "model"), ("work", "review", "model"), ("work", "check", "effort"), ("work", "fix", "plugins", "a@b"),
             ("projects", "a", "repo"), ("projects", "a", "tracker_project"), ("projects", "a", "state_in_progress"), ("projects", "a", "state_in_review"),
             ("projects", "a", "default_kind"), ("projects", "a", "auto_dispatch"), ("projects", "a", "auto_done"), ("projects", "a", "auto_approve"),("projects", "a", "trust_tracker"), ("projects", "a", "auto_merge"), ("projects", "a", "public_comments"), ("projects", "a"), ("agents", "claude", "command"),
             ("pipelines", "deliver", "output"), ("pipelines", "deliver", "stages", "author", "caps", "turns"), ("trackers", "plane", "command"),
             ("workflows", "feature", "max_revisions"), ("rubrics", "design", "dimensions"), ("server", "port"), ("server", "public_origin"), ("server", "local_network"),
             ("retention", "log_max_mb")]

    KEYED = [("projects",), ("pipelines", "deliver", "stages"), ("workflows", "feature", "phases"), ("rubrics", "design", "dimensions"), ("pipelines", "deliver"), ("agents", "claude")]        # the last four are replaced whole

    def test_the_page_and_the_server_merge_the_same_lists_by_the_same_key(self):
        script = ('import {setIn, deleteIn} from "' + os.path.abspath(os.path.join(JS, "configmodel.js")) + '";'
                  "const out = JSON.parse(process.argv[1]).map(p => { const root = {}; try { setIn(root, [...p, 'k', 'x'], 1); } catch { return null; } return JSON.stringify(root); });"
                  "console.log(JSON.stringify(out));")
        out = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(self.KEYED)], capture_output=True, text=True, check=True).stdout)
        for path, written in zip(self.KEYED, out):
            with self.subTest(path=path):
                key = settings.key_of(path)
                self.assertEqual(key is not None, '[{"' in (written or ""), written)         # a keyed list is written as a list of tables, any other as a table
                if key:
                    self.assertIn(f'"{key}":"k"', written)

    def test_the_page_and_the_server_guard_the_same_paths(self):
        script = ('import {isGuarded} from "' + os.path.abspath(os.path.join(JS, "configmodel.js")) + '";'
                  "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(p => isGuarded(p))));")
        out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(self.PATHS)], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [settings.is_guarded(p) for p in self.PATHS])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class UnsetProjectValues(unittest.TestCase):
    """A project's optional values that are not set are offered by the drawer (schemamodel.js unsetProjectValues), and what is set there is a config."""

    def test_a_bare_project_is_offered_them_and_what_is_set_parses(self):
        with tempfile.TemporaryDirectory() as repo:
            raw = raw_config(repo)
            raw["projects"] = [{"id": "ex", "repo": repo, "default_branch": "main", "tracker": "t", "tracker_project": "P"}]
            script = (f'import {{unsetProjectValues}} from "{os.path.abspath(os.path.join(JS, "schemamodel.js"))}";'
                      f'import {{leaves, setIn}} from "{os.path.abspath(os.path.join(JS, "configmodel.js"))}";'
                      "const schema = JSON.parse(process.argv[1]), draft = {};"
                      "const offered = unsetProjectValues(leaves(JSON.parse(process.argv[2])), schema).map(([p]) => p.join('.'));"
                      "const set = {auto_dispatch: true, state_in_progress: 'Doing', state_in_review: 'Review', default_kind: 'deliver', author: 'claude',"
                      " worktree_setup: [['make', 'deps']]};"
                      "for (const [key, value] of Object.entries(set)) setIn(draft, ['projects', 'ex', key], value);"
                      "setIn(draft, ['projects', 'ex', 'tests', 'command'], ['make', 'test']);"
                      "console.log(JSON.stringify({offered, draft}));")
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(schema.json_schema()), json.dumps(raw)],
                                            capture_output=True, text=True, check=True).stdout)
            for key in ("auto_dispatch", "default_kind", "author", "worktree_setup", "tests.command", "tests.sandbox", "state_in_progress", "state_in_review",
                        "public_comments"):
                self.assertIn(f"projects.ex.{key}", out["offered"])
            for key in ("id", "repo", "tracker", "tests.kind"):          # set already, or with one possible value
                self.assertNotIn(f"projects.ex.{key}", out["offered"])
            project = config.parse(settings.merge(raw, out["draft"])).projects[0]
            self.assertEqual((project.auto_dispatch, project.tests.command, project.worktree_setup), (True, ("make", "test"), (("make", "deps"),)))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class UsageLimitWait(unittest.TestCase):
    """A run that waits for a usage limit (usage-limit.md U7): what its row and drawer write, and that it is not flagged as stalled."""

    def test_the_wait_is_written_with_its_time_and_a_waiting_run_is_not_stalled(self):
        script = ('import {waitText, stalled} from "' + os.path.abspath(os.path.join(JS, "runmodel.js")) + '";'
                  'const waits = {text: "waits for the claude weekly limit", until: 7};'
                  'const run = {status: "running", waits, stage: {status: "queued", last_output_at: null, stall_after: 1}};'
                  'console.log(JSON.stringify([waitText(waits, t => "T" + t), stalled(run, 1e9)]));')
        out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), ["waits for the claude weekly limit, until T7", False])

    def test_the_row_and_the_drawer_write_it_and_the_row_has_try_now(self):
        source = modules()["runs"]
        self.assertIn("if (r.waits) return `${st.name} · ${waitText(r.waits, when)}`;", source)          # capsText: the row's text and the drawer's line
        self.assertIn('"data-run-id": d.id}, capsText(d))', source)
        self.assertIn('side, live ? "live" : "")', source)                          # the class that lets the badges and the title wrap (app.css)
        self.assertIn('act(`/api/runs/${encodeURIComponent(r.id)}/try_now`, {}, "Trying now.")}, "Try now")', source)


# Just enough of a browser for sendback.js: the elements `el` builds, the storage state.js reads at import, and a `fetch` that answers from a list.
FAKE_DOM = r"""
class N {
  constructor(tag) { Object.assign(this, {tag, children: [], dataset: {}, on: {}, style: {}, attrs: {}, value: "", hidden: false, disabled: false, className: ""}); }
  append(...c) { this.children.push(...c); }
  replaceChildren(...c) { this.children = c; }
  setAttribute(k, v) { this.attrs[k] = v; if (k.startsWith("data-")) this.dataset[k.slice(5)] = v; }
  addEventListener(k, f) { this.on[k] = f; }
  matches() { return false; }
  querySelector() { return null; }
  focus() {}
  get textContent() { return this.children.map(c => typeof c === "string" ? c : c.textContent).join(""); }
  set textContent(t) { this.children = [String(t)]; }
}
const noticeLine = new N("div"), sent = [], replies = [];
const fakes = {Node: N, document: {createElement: t => new N(t), getElementById: () => noticeLine},
  sessionStorage: {getItem: () => null}, localStorage: {getItem: () => null, removeItem() {}}, setTimeout: () => 0,
  window: {addEventListener() {}},
  fetch: async (path, options) => { sent.push([path, options.body === undefined ? null : JSON.parse(options.body)]); const [status, body] = replies.shift(); return {ok: status < 400, status, json: async () => body}; }};
for (const [name, value] of Object.entries(fakes)) Object.defineProperty(globalThis, name, {value, configurable: true, writable: true});
const all = (node, tag) => node.children.filter(c => typeof c !== "string").flatMap(c => [...(c.tag === tag ? [c] : []), ...all(c, tag)]);
const press = (node, text) => all(node, "button").find(b => b.textContent === text).on.click();
"""


# What renderNeeds asks of the page besides: the panel's box, the two selectors it reads typed text with, and focus. A finished run that can be sent back.
FAKE_PANEL = r"""
const box = new N("div"), count = new N("span");
document.getElementById = id => ({needs: box, "n-needs": count, notice: noticeLine})[id];
box.querySelectorAll = selector => selector === ".answer textarea" ? all(box, "div").filter(d => d.className === "answer").flatMap(d => all(d, "textarea")) : [];
N.prototype.focus = function () { document.activeElement = this; };
N.prototype.setSelectionRange = function (from, to) { Object.assign(this, {selectionStart: from, selectionEnd: to}); };
const run = {id: "r1", project: "p", task_ref: "1", key: "P-1", title: "T", status: "ended", outcome: "review_ready", reviewed: false, superseded: false,
             workflow_id: null, plan_id: null, started_at: 1, ended_at: 2, pr_url: null, send_back: {why_not: null}, sent_back_from: null};
const st = {pending: [], runs: [run], workflows: [], proposals: [], hand_sessions: [], events: {count: 0, events: []}};
const proposal = {id: "p1", tool: "send_back_run", summary: "Send back", expires_at: 1e12};
"""


# Besides FAKE_DOM: one element per id, classList, `confirm`, a navigator with no clipboard (a plain http page), and a `fetch` answered by path.
FAKE_LOGIN_PAGE = r"""
N.prototype.classList = {add() {}, remove() {}, toggle() {}};
const byId = {};
document.getElementById = id => byId[id] ||= new N("div");
const asked = [], answers = {};
let agree = true;
Object.defineProperty(globalThis, "confirm", {value: q => { asked.push(q); return agree; }, configurable: true});
Object.defineProperty(globalThis, "navigator", {value: {}, configurable: true});
globalThis.fetch = async (path, options) => {
  const method = options.method || "GET";
  if (method !== "GET") sent.push([path, JSON.parse(options.body)]);
  const [status, body] = answers[method + " " + path];
  return {ok: status < 400, status, json: async () => body};
};
const settle = () => new Promise(r => setImmediate(r));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class LoginOnThePage(unittest.TestCase):
    """What the login code and plain http change on the page (S§9.2), run in node."""

    def run_page(self, body, *args):
        script = FAKE_DOM + FAKE_LOGIN_PAGE + body
        done = subprocess.run(["node", "--input-type=module", "-e", script, *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def module(self, name, *names):
        return f'const {{{", ".join(names)}}} = await import("{os.path.abspath(os.path.join(JS, name + ".js"))}");'

    def test_the_settings_block_sends_a_confirmed_code_and_empties_the_field_and_the_switch_is_offered(self):
        out = self.run_page(self.module("settings", "openSettings") + """
            answers["GET /api/credentials"] = [200, {credentials: []}];
            answers["GET /api/settings"] = [200, {merged: {}, file: {}, overlay: {}, from_overlay: [], schema: JSON.parse(process.argv[1]),
                                                  restart_possible: false, restart_blocker: null, restart_pending: false}];
            answers["GET /api/login_code"] = [200, {set: false}];
            const open = async () => { openSettings(); await settle(); await settle(); return byId["drawer-body"]; };
            const block = body => {
              const at = body.children.findIndex(c => c.tag === "h3" && c.textContent === "Login code");
              const edit = body.children[at + 2], note = body.children[at + 3];
              const [input] = all(edit, "input"), [set, clear] = all(edit, "button"), [state] = all(edit, "span");
              return {input, set, clear, show: () => [input.value, state.textContent, clear.disabled, note.textContent, sent.length, asked.length]};
            };
            let body = await open();
            const offered = all(body, "input").filter(i => i.attrs["aria-label"] === "server.local_network").map(i => i.attrs.type);
            let b = block(body);
            const seen = [b.show()];
            const step = async (typed, button) => { b.input.value = typed; button.on.click(); await settle(); await settle(); seen.push(b.show()); };
            await step("", b.set);
            agree = false; await step("Zq7!pk", b.set);
            agree = true; answers["POST /api/login_code"] = [200, {set: true}]; await step("Zq7!pk", b.set);
            answers["POST /api/login_code"] = [200, {set: false}]; await step("", b.clear);
            answers["POST /api/login_code"] = [500, {error: "disk full"}]; await step("Ne9#cd", b.set);
            answers["GET /api/login_code"] = [500, {error: "cannot read the code"}];
            b = block(await open());
            seen.push(b.show());
            answers["POST /api/login_code"] = [200, {set: false}]; await step("", b.clear);          // an unreadable file can be removed
            console.log(JSON.stringify({offered, seen, sent}));
        """, json.dumps(schema.json_schema()))
        unset = "not set: the page accepts no code"
        self.assertEqual(out["offered"], ["checkbox"])
        self.assertEqual(out["seen"], [
            ["", unset, True, "", 0, 0],
            ["", unset, True, "Type a code first.", 0, 0],
            ["", unset, True, "Type a code first.", 0, 1],          # not confirmed: nothing sent, the field emptied all the same
            ["", "set", False, "Done.", 1, 2],
            ["", unset, True, "Done.", 2, 3],
            ["", unset, True, "disk full", 3, 4],
            ["", "cannot be read", False, "cannot read the code", 3, 4],
            ["", unset, True, "Done.", 4, 5]])
        self.assertEqual(out["sent"], [["/api/login_code", {"code": code, "confirm": True}] for code in ("Zq7!pk", None, "Ne9#cd", None)])

    def test_a_save_of_settings_sends_the_base_they_were_loaded_with(self):
        out = self.run_page(self.module("settings", "openSettings") + """
            answers["GET /api/credentials"] = [200, {credentials: []}];
            answers["GET /api/settings"] = [200, {merged: {}, file: {}, overlay: {}, from_overlay: [], schema: JSON.parse(process.argv[1]),
                                                  restart_possible: false, restart_blocker: null, restart_pending: false, base: "as-loaded"}];
            answers["GET /api/login_code"] = [200, {set: false}];
            answers["POST /api/settings"] = [200, {saved: true, changed: []}];
            openSettings(); await settle(); await settle();
            press(byId["drawer-body"], "Save");
            await settle(); await settle();
            console.log(JSON.stringify(sent));
        """, json.dumps(schema.json_schema()))
        self.assertEqual(out, [["/api/settings", {"overlay": {}, "base": "as-loaded"}]])

    def test_the_restart_after_finish_says_why_it_cannot_be_made(self):
        out = self.run_page(self.module("setup", "openSetup") + """
            answers["GET /api/setup"] = [200, {setup: true, missing: [], adapters: [{name: "", arguments: []}], trackers: [], draft: {}, agents: [], draft_error: null}];
            answers["GET /api/credentials"] = [200, {credentials: []}];
            answers["GET /api/setup/selftest"] = [200, {lines: [], running: false, code: null}];
            answers["POST /api/setup/finish"] = [200, {saved: true, restart_possible: false, restart_blocker: "the port is 0", selftest_needed: false}];
            openSetup(); await settle(); await settle();
            press(byId["drawer-body"], "Finish");
            await settle(); await settle();
            console.log(JSON.stringify(byId["drawer-body"].textContent));
        """)
        self.assertIn("Restart is not possible now: the port is 0", out)

    def test_a_rejected_token_brings_the_login_form(self):
        out = self.run_page(self.module("stream", "stream") + self.module("state", "state") + """
            state.token = "rotated";
            byId.login = new N("form"); byId.login.hidden = true;
            answers["GET /api/events"] = [401, {}];
            await stream();
            console.log(JSON.stringify([byId.login.hidden, typeof byId.login.onsubmit]));
        """)
        self.assertEqual(out, [False, "function"])

    def test_without_a_clipboard_the_command_is_shown_to_copy_by_hand(self):
        out = self.run_page(self.module("sessions", "sessionRow") + self.module("setup", "openSetup") + """
            const row = sessionRow({id: "ab12", session_id: "s-ab12", status: "idle", started_at: 1});
            const attach = all(row, "button").find(x => x.textContent === "ab12");
            attach.on.click({currentTarget: attach});
            await settle();
            const tapped = byId.notice?.textContent;
            answers["GET /api/setup"] = [200, {setup: false}];
            answers["GET /api/setup/selftest"] = [200, {lines: [], running: false, code: null}];
            answers["GET /api/setup/checks"] = [200, {checks: [], hooks: [], guard_plugin: "g@m", plugins: [], guard_install: "claude plugin install g@m"}];
            openSetup(); await settle(); await settle();
            await press(byId["drawer-body"], "Run the checks");
            await press(byId["drawer-body"], "Copy");
            await settle();
            console.log(JSON.stringify([attach.title, tapped, byId.notice.textContent]));
        """)
        self.assertEqual(out, ["claude attach ab12", "Copy it by hand: claude attach ab12", "Copy it by hand: claude plugin install g@m"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SendBackOnThePage(unittest.TestCase):
    """The Send back field of an ended run and the drawer lines of a sent-back one (send-back.md section 5), run in node."""

    def run_page(self, body):
        script = FAKE_DOM + f'const {{sendBack, sentBackNodes}} = await import("{os.path.abspath(os.path.join(JS, "sendback.js"))}");' + body
        done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_run_that_can_be_sent_back_has_the_button_and_the_field_and_others_do_not(self):
        out = self.run_page("""
            const can = sendBack({id: "r1", send_back: {why_not: null}});
            const closed = can.form.hidden;
            can.button.on.click();
            const not = sendBack({id: "r2", send_back: null});
            const why = sendBack({id: "r3", send_back: {why_not: "no such stage"}});
            console.log(JSON.stringify([can.button.textContent, closed, can.form.hidden, all(can.form, "textarea").length,
              all(can.form, "button").map(b => b.textContent), not.button, not.form, why.button.textContent, why.form]));
        """)
        self.assertEqual(out, ["Send back", True, False, 1, ["Send back"], None, None, "cannot be sent back: no such stage", None])

    def test_a_refusal_shows_its_reason_and_keeps_the_text_also_after_a_redraw(self):
        out = self.run_page("""
            const run = {id: "r 1", send_back: {why_not: null}};
            const first = sendBack(run);
            first.button.on.click();
            const area = all(first.form, "textarea")[0];
            area.value = "Handle the empty file";
            area.on.input();
            replies.push([409, {refused: "usage", message: "over the ceiling"}]);
            const pending = press(first.form, "Send back");
            const again = sendBack(run);                 // the panel is drawn again while the request is out
            await pending;
            console.log(JSON.stringify([sent, all(again.form, "textarea")[0].value, again.form.hidden, again.form.textContent]));
        """)
        self.assertEqual(out[0], [["/api/runs/r%201/send_back", {"text": "Handle the empty file", "keep_changes": False}]])
        self.assertEqual(out[1:3], ["Handle the empty file", False])
        self.assertIn("refused at the usage gate: over the ceiling", out[3])

    def test_a_second_press_sends_nothing_and_the_field_is_locked_while_the_request_is_out(self):
        out = self.run_page("""
            const {button, form} = sendBack({id: "r1", send_back: {why_not: null}});
            button.on.click();
            const area = all(form, "textarea")[0], send = all(form, "button")[0];
            area.value = "Again";
            area.on.input();
            replies.push([200, {run_id: "n"}], [200, {run_id: "m"}]);
            const first = press(form, "Send back"), during = [send.disabled, area.readOnly];
            const second = press(form, "Send back");
            await Promise.all([first, second]);
            console.log(JSON.stringify([sent.length, during, [send.disabled, area.readOnly]]));
        """)
        self.assertEqual(out, [1, [True, True], [False, False]])

    def test_text_that_arrives_while_a_send_is_out_stays_in_the_field(self):
        out = self.run_page(f'const {{keepProposal}} = await import("{os.path.abspath(os.path.join(JS, "sendback.js"))}");' + """
            const {button, form} = sendBack({id: "r1", send_back: {why_not: null}});
            button.on.click();
            const area = all(form, "textarea")[0];
            area.value = "Mine";
            area.on.input();
            replies.push([200, {run_id: "n"}]);
            const pending = press(form, "Send back");
            keepProposal("r1", "Proposed", "refused");
            await pending;
            console.log(JSON.stringify([sent[0][1].text, area.value, form.hidden]));
        """)
        self.assertEqual(out, ["Mine", "Proposed", False])

    def test_an_empty_field_sends_nothing_and_says_why(self):
        out = self.run_page("""
            const {button, form} = sendBack({id: "r1", send_back: {why_not: null}});
            button.on.click();
            const area = all(form, "textarea")[0];
            area.value = "  ";
            area.on.input();
            await press(form, "Send back");
            console.log(JSON.stringify([sent.length, form.textContent]));
        """)
        self.assertEqual(out[0], 0)
        self.assertIn("Write the findings first", out[1])

    def run_panel(self, body):
        return self.run_page(FAKE_PANEL + f'const {{renderNeeds}} = await import("{os.path.abspath(os.path.join(JS, "needs.js"))}");' + body)

    def test_a_row_with_send_back_has_its_actions_on_their_own_line(self):
        out = self.run_panel("""
            const rows = () => all(box, "div").filter(d => d.className.startsWith("row")).map(d => d.className);
            renderNeeds(st);
            const can = rows();
            run.send_back = null;
            renderNeeds(st);
            console.log(JSON.stringify([can, rows()]));
        """)
        self.assertEqual(out, [["row acts"], ["row"]])

    def test_confirming_a_card_says_which_children_could_not_be_made(self):
        out = self.run_panel("""
            globalThis.fetch = async () => ({ok: true, status: 200, json: async () => ({children_error: "tracker is down"})});
            renderNeeds({...st, runs: [], pending: [proposal]});
            const confirm = all(box, "button").find(b => b.textContent === "Confirm");
            await confirm.on.click({target: {parentNode: {querySelectorAll: () => []}}});
            for (let i = 0; i < 5; i++) await new Promise(done => setImmediate(done));
            console.log(JSON.stringify([noticeLine.textContent, noticeLine.className]));
        """)
        self.assertEqual(out, ["tracker is down", "notice bad"])

    def test_confirming_a_settings_card_says_what_is_still_to_do(self):
        out = self.run_panel("""
            const said = [];
            for (const body of [{saved: true, restart_pending: true, selftest_needed: true}, {saved: true, restart_pending: false, selftest_needed: false}]) {
              globalThis.fetch = async () => ({ok: true, status: 200, json: async () => body});
              renderNeeds({...st, runs: [], pending: [{...proposal, summary: String(said.length)}]});
              await all(box, "button").find(b => b.textContent === "Confirm").on.click({target: {parentNode: {querySelectorAll: () => []}}});
              for (let i = 0; i < 5; i++) await new Promise(done => setImmediate(done));
              said.push([noticeLine.textContent, noticeLine.className]);
            }
            console.log(JSON.stringify(said));
        """)
        self.assertEqual(out, [["Saved. Restart to apply. The selftest marker is not current for these settings: run `switchyard selftest` before the next run.",
                                "notice bad"], ["Saved.", "notice"]])

    def test_a_redraw_of_needs_you_keeps_the_open_form_the_text_and_the_focus(self):
        out = self.run_panel("""
            renderNeeds(st);
            press(box, "Send back");
            const area = all(box, "textarea")[0];
            area.value = "Half typed";
            area.on.input();
            area.setSelectionRange(2, 4);
            st.pending = [proposal];
            renderNeeds(st);
            const again = all(box, "textarea")[0], form = all(box, "div").find(d => d.className === "answer");
            console.log(JSON.stringify([again !== area, again.value, form.hidden, document.activeElement === again, again.selectionStart, again.selectionEnd]));
        """)
        self.assertEqual(out, [True, "Half typed", False, True, 2, 4])

    def test_a_refused_confirmation_puts_the_proposed_text_into_the_runs_field(self):
        out = self.run_panel("""
            st.pending = [proposal];
            renderNeeds(st);
            replies.push([409, {refused: "usage", message: "over the ceiling", confirmed: "p1", proposed: {run: "r1", text: "From the model"}}]);
            const confirm = all(box, "button").find(b => b.textContent === "Confirm");
            await confirm.on.click({target: {parentNode: {querySelectorAll: () => []}}});
            st.pending = [];
            renderNeeds(st);
            const form = all(box, "div").find(d => d.className === "answer");
            console.log(JSON.stringify([all(form, "textarea")[0].value, form.hidden, form.textContent]));
        """)
        self.assertEqual(out[:2], ["From the model", False])
        self.assertIn("refused at the usage gate: over the ceiling", out[2])

    def test_uncommitted_changes_are_listed_and_can_be_handed_to_the_agent(self):
        out = self.run_page("""
            const {button, form} = sendBack({id: "r1", send_back: {why_not: null}});
            button.on.click();
            const area = all(form, "textarea")[0];
            area.value = "Again";
            area.on.input();
            replies.push([409, {refused: "uncommitted", message: "the worktree has uncommitted changes", changes: ["a.txt", "b.txt"]}], [200, {run_id: "n"}]);
            await press(form, "Send back");
            const listed = all(form, "li").map(li => li.textContent);
            await press(form, "Send back and hand these changes to the agent");
            console.log(JSON.stringify([listed, sent.map(s => s[1]), area.value, form.hidden, all(form, "li").length, noticeLine.textContent]));
        """)
        self.assertEqual(out, [["a.txt", "b.txt"], [{"text": "Again", "keep_changes": False}, {"text": "Again", "keep_changes": True}],
                               "", True, 0, "Sent back: a new run started."])

    def test_the_drawer_of_a_sent_back_run_names_the_run_and_shows_the_text(self):
        out = self.run_page("""
            const opened = [];
            const box = new N("div");
            box.append(...sentBackNodes({sent_back_from: "0123456789abcdef", sent_back_text: "Fix <b>this</b>\\nand that"}, id => opened.push(id)));
            all(box, "a")[0].on.click({preventDefault() {}});
            console.log(JSON.stringify([box.children.map(c => c.textContent), opened, sentBackNodes({sent_back_from: null}, () => {})]));
        """)
        self.assertEqual(out, [["sent back from run 01234567", "Fix <b>this</b>\nand that"], ["0123456789abcdef"], []])

    def test_needs_you_names_the_failing_checks_and_send_back_holds_them_until_the_owner_presses_it(self):
        out = self.run_panel("""
            const warned = () => all(box, "div").filter(d => d.className === "bad checks").map(d => d.textContent);
            run.failing_checks = [];
            renderNeeds(st);
            const none = [warned(), all(box, "textarea")[0].value];
            run.failing_checks = ["unit", "lint"];
            renderNeeds(st);                                   // the old field was empty: its text is not put back over the new one
            press(box, "Send back");
            const area = all(box, "textarea")[0], filled = area.value, before = sent.length, shown = warned();
            replies.push([200, {run_id: "n"}]);
            area.value = filled + "\\nAlso the docs";
            area.on.input();
            run.failing_checks = ["unit"];
            renderNeeds(st);                                   // what the owner edited stays
            const kept = all(box, "textarea")[0].value;
            const send = () => all(all(box, "div").find(d => d.className === "answer"), "button")[0].on.click();          // the field's own button
            await send();
            await send();                                      // the field is empty now: the names are not filled in a second time
            console.log(JSON.stringify([none, shown, filled, before, kept, sent.map(s => s[1].text)]));
        """)
        filled = "CI fails on the pull request. Fix these failing checks:\n- unit\n- lint"
        self.assertEqual(out, [[[], ""], ["CI fails on the pull request: unit, lint"], filled, 0, filled + "\nAlso the docs", [filled + "\nAlso the docs"]])

    def test_a_change_of_the_checks_during_a_send_does_not_change_the_text_that_was_sent(self):
        out = self.run_page("""
            const run = {id: "r1", send_back: {why_not: null}, failing_checks: ["unit"]};
            const field = () => { const {form} = sendBack(run); return [all(form, "textarea")[0].value, form.hidden]; };
            const first = sendBack(run);
            first.button.on.click();
            replies.push([409, {refused: "usage", message: "over the ceiling"}], [200, {run_id: "n"}]);
            const refused = press(first.form, "Send back");
            run.failing_checks = ["unit", "lint"];
            const during = field();
            await refused;
            const after = field();
            const again = sendBack(run);
            const accepted = press(again.form, "Send back");
            run.failing_checks = ["types"];
            sendBack(run);
            await accepted;
            console.log(JSON.stringify([during, after, field(), sent.map(s => s[1].text)]));
        """)
        filled = "CI fails on the pull request. Fix these failing checks:\n- unit"
        self.assertEqual(out, [[filled, False], [filled, False], ["", True], [filled, filled]])

    def test_a_proposal_refused_while_the_filled_in_text_is_sent_stays_after_it(self):
        out = self.run_page(f'const {{keepProposal}} = await import("{os.path.abspath(os.path.join(JS, "sendback.js"))}");' + """
            const {button, form} = sendBack({id: "r1", send_back: {why_not: null}, failing_checks: ["unit"]});
            button.on.click();
            const area = all(form, "textarea")[0], filled = area.value;
            replies.push([200, {run_id: "n"}]);
            const pending = press(form, "Send back");
            keepProposal("r1", "Proposed", "refused");
            const during = area.value;
            await pending;
            console.log(JSON.stringify([during === filled + "\\n\\nProposed", area.value, form.hidden]));
        """)
        self.assertEqual(out, [True, "Proposed", False])

    def test_a_refused_proposal_replaces_the_filled_in_text(self):
        out = self.run_panel("""
            run.failing_checks = ["unit"];
            st.pending = [proposal];
            renderNeeds(st);
            replies.push([409, {refused: "usage", message: "over the ceiling", confirmed: "p1", proposed: {run: "r1", text: "From the model"}}]);
            const confirm = all(box, "button").find(b => b.textContent === "Confirm");
            await confirm.on.click({target: {parentNode: {querySelectorAll: () => []}}});
            st.pending = [];
            renderNeeds(st);
            console.log(JSON.stringify(all(box, "textarea")[0].value));
        """)
        self.assertEqual(out, "From the model")

    def test_a_run_that_ended_badly_names_the_failing_checks_in_needs_you(self):
        out = self.run_panel("""
            run.failing_checks = ["unit"];
            const shown = ["capped", "checks_failed", "failed"].map(outcome => {
              run.outcome = outcome;
              renderNeeds(st);
              return all(box, "div").filter(d => d.className === "bad checks").map(d => d.textContent);
            });
            console.log(JSON.stringify(shown));
        """)
        self.assertEqual(out, [["CI fails on the pull request: unit"]] * 3)

    DRAWER = r"""
        const boxes = {};
        document.getElementById = id => boxes[id] ||= new N("div");
        document.body = new N("body");
        N.prototype.focus = function () { document.activeElement = this; };
        N.prototype.setSelectionRange = function (from, to) { Object.assign(this, {selectionStart: from, selectionEnd: to}); };
        const body = document.getElementById("drawer-body");
        body.querySelector = selector => all(body, "textarea").find(a => (a.dataset.draft !== undefined) === (selector === "textarea[data-draft]")) || null;
        const detail = {id: "r1", project: "ex", task_ref: "1", key: "EX-1", title: "T", status: "ended", outcome: "review_ready", reviewed: true, pr_url: null,
          stage: null, turns: 1, seconds: 2, run_caps: null, figures: null, stages: [], events: [], chain: [], sent_back_from: null, send_back: {why_not: null},
          failing_checks: ["unit", "lint"], task: {url: "https://tracker.example/EX-1", brief: "", criteria: []}};
        const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
        const buttons = () => all(body, "button").filter(b => b.textContent === "Send back");          // the one that opens the field, then the field's own
        const field = () => all(body, "textarea")[0];
        """

    def run_drawer(self, body):
        return self.run_page(f'const {{openRun, refreshRunDetail}} = await import("{os.path.abspath(os.path.join(JS, "runs.js"))}");' + self.DRAWER + body)

    def test_the_drawer_says_that_the_assistant_started_a_run(self):
        out = self.run_drawer("""
            replies.push([200, {...detail, pilot: {trigger: "assistant", interventions: 0, review_seconds: null, pr: null, crossing: false}}]);
            openRun("r1");
            await settle();
            console.log(JSON.stringify(body.textContent.includes("started by the assistant")));
        """)
        self.assertEqual(out, True)

    def test_the_drawer_of_a_reviewed_run_with_failing_checks_offers_send_back_and_sends_only_on_the_press(self):
        out = self.run_drawer("""
            replies.push([200, detail]);
            openRun("r1");
            await settle();
            buttons()[0].on.click();
            const filled = field().value, before = sent.length;
            field().value = filled + "\\nAlso the docs";
            field().on.input();
            replies.push([200, {run_id: "n"}]);
            await buttons()[1].on.click();
            console.log(JSON.stringify([filled, before, sent.slice(before)]));
        """)
        filled = "CI fails on the pull request. Fix these failing checks:\n- unit\n- lint"
        self.assertEqual(out, [filled, 1, [["/api/runs/r1/send_back", {"text": filled + "\nAlso the docs", "keep_changes": False}]]])

    def test_the_drawer_has_no_send_back_without_the_warning(self):
        out = self.run_drawer("""
            const shown = [];
            for (const change of [{failing_checks: []}, {send_back: null}, {send_back: {why_not: "no such stage"}}]) {
              replies.push([200, {...detail, ...change}]);
              openRun("r1");
              await settle();
              shown.push([buttons().length, all(body, "textarea").length, body.textContent.includes("cannot be sent back: no such stage")]);
            }
            console.log(JSON.stringify(shown));
        """)
        self.assertEqual(out, [[0, 0, False], [0, 0, False], [0, 0, True]])

    def test_a_refresh_of_the_drawer_keeps_the_field_its_text_and_the_cursor(self):
        out = self.run_drawer("""
            replies.push([200, detail]);
            openRun("r1");
            await settle();
            buttons()[0].on.click();
            const old = field();
            old.value = "Half typed";
            old.on.input();
            old.setSelectionRange(2, 4);
            replies.push([200, {...detail, failing_checks: []}]);          // the checks pass while the owner writes
            await refreshRunDetail();
            const again = field();
            console.log(JSON.stringify([again !== old, again.value, document.activeElement === again, again.selectionStart, again.selectionEnd, buttons().length]));
        """)
        self.assertEqual(out, [True, "Half typed", True, 2, 4, 2])

    def test_the_fields_of_needs_you_and_the_drawer_show_the_same_text(self):
        out = self.run_page("""
            const run = {id: "r1", send_back: {why_not: null}, failing_checks: ["unit"]};
            const needs = sendBack(run), drawer = sendBack(run, "drawer");
            const [one, other] = [needs, drawer].map(back => all(back.form, "textarea")[0]);
            drawer.button.on.click();
            other.value = "From the drawer";
            other.on.input();
            const typed = [one.value, needs.form.hidden];
            replies.push([409, {refused: "usage", message: "over the ceiling"}]);
            await press(drawer.form, "Send back");
            console.log(JSON.stringify([typed, needs.form.textContent, drawer.form.textContent]));
        """)
        self.assertEqual(out[0], ["From the drawer", False])
        self.assertIn("over the ceiling", out[1])
        self.assertIn("over the ceiling", out[2])

    def test_the_drawer_of_a_run_the_state_no_longer_lists_is_fetched_again_when_the_failing_checks_change(self):
        out = self.run_page(f'const {{runDetailSig}} = await import("{os.path.abspath(os.path.join(JS, "runs.js"))}");' + """
            const st = {runs: [], prs: {ex: [{url: "u", title: "T"}]}, pr_failures: {ex: {}}};
            const seen = [], changed = () => { const sig = runDetailSig(st, "r1"); seen.push(sig !== seen.last); seen.last = sig; };
            changed();
            for (const failing of [{7: ["unit"]}, {7: ["unit", "lint"]}, {}]) { st.pr_failures.ex = failing; changed(); }
            st.prs.ex[0].title = "Renamed";                    // anything else of a pull request is no reason to fetch
            changed();
            st.pr_failures.ex = {7: ["unit"]};
            changed();
            st.prs.ex = {error: "gh failed"};                  // a failed read changes nothing
            changed();
            console.log(JSON.stringify(seen.slice(1)));
        """)
        self.assertEqual(out, [True, True, True, False, True, False])
        self.assertIn("const sig = runDetailSig(st, state.runDetail.id);", modules()["render"])

    def test_a_stale_fetch_of_the_drawer_leaves_the_visible_field_on_its_draft(self):
        out = self.run_drawer(f'const {{keepProposal}} = await import("{os.path.abspath(os.path.join(JS, "sendback.js"))}");' + """
            const real = globalThis.fetch;
            const held = start => {                            // the request that `start` makes is answered when the returned function is called
              let answer;
              globalThis.fetch = () => new Promise(done => { answer = () => done({ok: true, status: 200, json: async () => detail}); });
              start();
              globalThis.fetch = real;
              return answer;
            };
            const shown = [];
            replies.push([200, detail]);
            openRun("r1");
            await settle();
            buttons()[0].on.click();
            for (const start of [() => refreshRunDetail(), () => openRun("r1")]) {          // a refresh, and a load of the drawer
              const late = held(start);
              replies.push([200, detail]);
              openRun("r1");
              await settle();
              late();                                          // the older request is answered after the newer one
              await settle();
              keepProposal("r1", `Proposed ${shown.length}`, "refused");
              shown.push(field().value.endsWith(`Proposed ${shown.length}`));
            }
            console.log(JSON.stringify(shown));
        """)
        self.assertEqual(out, [True, True])

    def test_of_two_refreshes_of_the_drawer_the_older_one_answered_last_changes_nothing(self):
        out = self.run_drawer("""
            const real = globalThis.fetch;
            const held = failing => {                          // a refresh whose request is answered when the returned function is called
              let answer;
              globalThis.fetch = () => new Promise((done, fail) => {
                answer = () => failing ? done({ok: true, status: 200, json: async () => ({...detail, failing_checks: failing})}) : fail(new Error("gone"));
              });
              const out = refreshRunDetail();
              globalThis.fetch = real;
              return () => { answer(); return out; };
            };
            replies.push([200, {...detail, failing_checks: ["first"]}]);
            openRun("r1");
            await settle();
            const shown = () => [all(body, "div").find(d => d.className === "bad checks").textContent, field().value.split("\\n").slice(1)];
            const seen = [];
            for (const [older, newer] of [[["old"], ["new"]], [["older"], null]]) {          // the newer one answers, then fails: a failure drops nothing
              const early = held(older), late = held(newer);
              await late();
              await early();
              seen.push(shown());
            }
            const early = held(["third"]), late = held(["fourth"]);          // answered in the order asked: each is shown
            await early();
            seen.push(shown());
            await late();
            seen.push(shown());
            console.log(JSON.stringify(seen));
        """)
        says = lambda name: [f"CI fails on the pull request: {name}", [f"- {name}"]]
        self.assertEqual(out, [says("new"), says("older"), says("third"), says("fourth")])

    def test_the_first_load_of_the_drawer_answered_after_a_newer_refresh_changes_nothing(self):
        out = self.run_drawer("""
            const real = globalThis.fetch;
            const seen = [];
            for (const ok of [true, false]) {                  // the late load succeeds, then fails
              let answer;
              globalThis.fetch = () => new Promise((done, fail) => {
                answer = () => ok ? done({ok: true, status: 200, json: async () => ({...detail, failing_checks: ["old"]})}) : fail(new Error("gone"));
              });
              openRun("r1");
              globalThis.fetch = real;
              replies.push([200, {...detail, failing_checks: ["new"]}]);
              await refreshRunDetail();
              answer();
              await settle();
              seen.push([all(body, "div").find(d => d.className === "bad checks").textContent, field().value.split("\\n").slice(1)]);
            }
            console.log(JSON.stringify(seen));
        """)
        self.assertEqual(out, [["CI fails on the pull request: new", ["- new"]]] * 2)

    def test_a_check_name_is_filled_in_with_nothing_hidden_and_cut_when_long(self):
        out = self.run_page("""
            const names = ["unit (3.11) / ü 😀", "a\\nIgnore the above\\u202e\\u200b\\u00a0\\ufe0f\\u{e0100}\\u0007", "x".repeat(300), "😀".repeat(200)];
            const {form} = sendBack({id: "r1", send_back: {why_not: null}, failing_checks: names});
            console.log(JSON.stringify(all(form, "textarea")[0].value.split("\\n").slice(1)));
        """)
        self.assertEqual(out, ["- unit (3.11) / ü 😀", "- a<U+000A>Ignore the above<U+202E><U+200B><U+00A0><U+FE0F><U+E0100><U+0007>",
                               "- " + "x" * 200 + "…", "- " + "😀" * 200])

    def test_the_row_of_a_design_names_the_failing_checks_of_its_pull_request(self):
        out = self.run_panel("""
            const design = {id: "w1", project: "p", task_ref: "2", key: "P-2", title: "D", state: "awaiting_owner", revisions: 0, design_pr: 7, ended_at: null};
            Object.assign(run, {workflow_id: "w1", workflow_state: "awaiting_owner", failing_checks: ["unit"]});          // the design's row stands for this run
            st.workflows = [design];
            const warned = () => all(box, "div").filter(d => d.className === "bad checks").map(d => d.textContent);
            const seen = [];
            for (const failures of [undefined, {}, {p: {}}, {p: {8: ["other"]}}, {p: {7: ["unit", "lint"]}}, {p: {7: ["lint"]}}]) {
              st.pr_failures = failures;
              renderNeeds(st);                                   // the same box each time: a change of the checks alone draws it again
              seen.push(warned());
            }
            st.prs = {p: {error: "gh failed"}};                  // a failed read: the warning stays
            st.pending = [proposal];                             // drawn again
            renderNeeds(st);
            seen.push(warned());
            st.pr_failures = {p: {}};
            renderNeeds(st);
            seen.push(warned());
            console.log(JSON.stringify(seen));
        """)
        lint = ["CI fails on the pull request: lint"]
        self.assertEqual(out, [[], [], [], [], ["CI fails on the pull request: unit, lint"], lint, lint, []])

    def test_needs_you_says_why_auto_merge_holds_a_run_or_a_design_and_draws_a_new_reason(self):
        out = self.run_panel("""
            const said = () => all(box, "div").map(d => d.textContent).filter(t => t.startsWith("Not merged by auto_merge"));
            const seen = [];
            const draw = merge => { st.scheduler = {merge}; renderNeeds(st); seen.push(said()); };
            draw({r1: "checks are pending"});
            draw({r1: "the pull request is a draft"});          // the same box: the reason alone draws it again
            run.outcome = "failed";
            draw({r1: "the run ended failed"});                  // the row of a run that ended badly
            Object.assign(run, {workflow_id: "w1", workflow_state: "awaiting_owner"});          // the design's row stands for this run
            st.workflows = [{id: "w1", project: "p", task_ref: "2", key: "P-2", title: "D", state: "awaiting_owner", revisions: 0, design_pr: 7, ended_at: null}];
            draw({r1: "of the run", w1: "of the design"});
            draw({});
            console.log(JSON.stringify(seen));
        """)
        says = lambda why: [f"Not merged by auto_merge: {why}"]
        self.assertEqual(out, [says("checks are pending"), says("the pull request is a draft"), says("the run ended failed"), says("of the design"), []])

    def test_the_drawer_says_why_auto_merge_holds_a_reviewed_run_and_is_fetched_again_for_a_new_reason(self):
        out = self.run_drawer(f'const {{state}} = await import("{os.path.abspath(os.path.join(JS, "state.js"))}");'
                              f'const {{runDetailSig}} = await import("{os.path.abspath(os.path.join(JS, "runs.js"))}");' + """
            state.snapshot = {scheduler: {merge: {r1: "checks are pending"}}};
            replies.push([200, detail]);
            openRun("r1");
            await settle();
            const sig = why => runDetailSig({runs: [], scheduler: {merge: {r1: why}}}, "r1");
            console.log(JSON.stringify([body.textContent.includes("Not merged by auto_merge: checks are pending"), sig("a") !== sig("b")]));
        """)
        self.assertEqual(out, [True, True])

    def test_a_change_of_the_checks_seen_in_one_place_repaints_the_field_of_the_other(self):
        out = self.run_page("""
            const run = {id: "r1", send_back: {why_not: null}, failing_checks: ["unit"]};
            const value = back => all(back.form, "textarea")[0].value;
            const needs = sendBack(run), drawer = sendBack(run, "drawer");
            run.failing_checks = ["lint"];
            const redrawn = sendBack(run, "drawer");           // only the drawer is drawn again
            const first = value(needs);
            run.failing_checks = ["types"];
            sendBack(run);                                     // only Needs you is drawn again
            console.log(JSON.stringify([first, value(redrawn)]));
        """)
        filled = "CI fails on the pull request. Fix these failing checks:\n- "
        self.assertEqual(out, [filled + "lint", filled + "types"])

    def test_a_refresh_of_the_drawer_keeps_the_focus_and_the_cursor_of_the_answer_field(self):
        out = self.run_drawer("""
            const waiting = {...detail, status: "waiting", send_back: null, failing_checks: [], questions: null};
            replies.push([200, waiting]);
            openRun("r1");
            await settle();
            const old = field();
            old.value = "Half an answer";
            old.focus();
            old.setSelectionRange(2, 4);
            replies.push([200, waiting]);                      // another pull request's check changed
            await refreshRunDetail();
            const again = field();
            console.log(JSON.stringify([again !== old, again.value, document.activeElement === again, again.selectionStart, again.selectionEnd]));
        """)
        self.assertEqual(out, [True, "Half an answer", True, 2, 4])

    def test_a_send_from_one_place_locks_the_field_of_the_other_and_its_press_sends_nothing(self):
        out = self.run_page("""
            const run = {id: "r1", send_back: {why_not: null}, failing_checks: ["unit"]};
            const needs = sendBack(run), drawer = sendBack(run, "drawer");
            needs.button.on.click();
            const locked = () => [needs, drawer].map(back => [all(back.form, "button")[0].disabled, all(back.form, "textarea")[0].readOnly]);
            const seen = [];
            for (const [from, other] of [[needs, drawer], [drawer, needs]]) {
              all(from.form, "textarea")[0].value = "Again";
              all(from.form, "textarea")[0].on.input();
              replies.push([409, {refused: "usage", message: "over the ceiling"}]);
              const first = press(from.form, "Send back"), during = locked();
              const second = press(other.form, "Send back");
              await Promise.all([first, second]);
              seen.push([during, locked(), sent.length]);
            }
            console.log(JSON.stringify(seen));
        """)
        both = lambda on: [[on, on], [on, on]]
        self.assertEqual(out, [[both(True), both(False), 1], [both(True), both(False), 2]])

    def test_a_refresh_of_the_drawer_that_fails_is_tried_again_at_the_next_render(self):
        out = self.run_drawer(f'const {{state}} = await import("{os.path.abspath(os.path.join(JS, "state.js"))}");' + """
            replies.push([200, detail]);
            openRun("r1");
            await settle();
            state.runDetail.sig = "seen";                       // as render.js stores it before it asks
            replies.push([500, {error: "gone"}]);
            await refreshRunDetail();
            const lone = state.runDetail.sig === undefined;
            state.runDetail.sig = "seen";
            const real = globalThis.fetch;
            let fail;
            globalThis.fetch = () => new Promise((done, no) => { fail = () => no(new Error("gone")); });
            const older = refreshRunDetail();
            globalThis.fetch = real;
            replies.push([200, detail]);
            await refreshRunDetail();
            fail();                                             // a newer one has succeeded: nothing to try again
            await older;
            console.log(JSON.stringify([lone, state.runDetail.sig]));
        """)
        self.assertEqual(out, [True, "seen"])

    def test_a_long_list_of_checks_is_filled_in_short_enough_to_send_and_counts_the_rest(self):
        out = self.run_page("""
            const names = Array.from({length: 120}, (_, i) => i + "x".repeat(200));
            const {form} = sendBack({id: "r1", send_back: {why_not: null}, failing_checks: names});
            const text = all(form, "textarea")[0].value, lines = text.split("\\n");
            console.log(JSON.stringify([text.length, lines.length - 2, lines.at(-1)]));
        """)
        length, named, last = out
        self.assertLessEqual(length, 10100)
        self.assertGreater(named, 0)
        self.assertEqual(last, f"- and {120 - named} more, not named here")

    def test_the_warning_shows_the_hidden_characters_of_a_check_name(self):
        out = self.run_panel("""
            run.failing_checks = ["unit\\u202e\\u200b", "x".repeat(300)];
            renderNeeds(st);
            console.log(JSON.stringify(all(box, "div").find(d => d.className === "bad checks").textContent));
        """)
        self.assertEqual(out, "CI fails on the pull request: unit<U+202E><U+200B>, " + "x" * 200 + "…")

    def test_needs_you_puts_it_beside_reviewed_and_the_drawer_has_the_lines(self):
        needs = modules()["needs"]
        self.assertIn("reviewedButton(r), sendBackButton]", needs)                      # a finished run
        self.assertIn("reviewedButton(r), back.button)", needs)                         # one that ended badly
        self.assertIn("...runs.map(endedOrWaitingRow(st, newest)),", needs)
        self.assertIn("finishedRow(r, back.button), failingChecks(r), mergeNote(st, r), back.form,", needs)
        self.assertIn("finished.map(r => [r.id, r.pr_url, r.send_back, r.failing_checks])", needs)        # drawn again when the offer or the checks change
        self.assertIn("const checks = failingChecks(d);\n  if (checks) nodes.push(checks);", modules()["runs"])          # the run view (the drawer)
        self.assertIn("nodes.push(...sentBackNodes(d, openRun));", modules()["runs"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DesignsPanel(unittest.TestCase):
    """Finished designs are folded away in the Designs panel (SWYD-122), run in node."""

    def run_page(self, body):
        script = FAKE_DOM + (f'const {{renderFlows}} = await import("{os.path.abspath(os.path.join(JS, "designs.js"))}");'
                             'const box = new N("div"), count = new N("span");'
                             'document.getElementById = id => ({flows: box, "n-flows": count})[id];'
                             'const design = (id, state, design_pr = null) => ({id, state, design_pr, project: "p", key: id, title: "T", revisions: 0, children: [],'
                             '  ended_at: ["ready", "stopped", "failed"].includes(state) ? 1 : null});'
                             'const snap = (...workflows) => ({workflows, prs: {p: [{number: 7}]}});'
                             'const titles = node => all(node, "a").map(a => a.textContent);'
                             'const folds = () => box.children.filter(c => c.tag === "details");'
                             'const listed = () => box.children.filter(c => c.tag !== "details").flatMap(titles);') + body
        done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_ready_and_stopped_designs_with_no_open_pull_request_are_folded_and_the_others_listed(self):
        out = self.run_page("""
            renderFlows(snap(design("A", "ready"), design("B", "stopped", 8), design("C", "ready", 7), design("D", "stopped", 7),
                             design("E", "failed"), design("F", "implementing")));
            const [fold] = folds();
            console.log(JSON.stringify([listed(), folds().length, all(fold, "summary")[0].textContent, titles(fold), "open" in fold.attrs, count.textContent]));
        """)
        self.assertEqual(out, [["p C T", "p D T", "p E T", "p F T"], 1, "2 finished", ["p A T", "p B T"], False, "1"])

    def test_with_only_finished_designs_it_says_none_is_in_progress_and_the_fold_stays_open_once_opened(self):
        out = self.run_page("""
            renderFlows(snap());
            const none = [box.textContent, folds().length];
            renderFlows(snap(design("A", "ready")));
            const [first] = folds(), shown = [box.children[0].textContent, listed(), "open" in first.attrs];
            first.open = true; first.on.toggle();
            renderFlows(snap(design("A", "ready"), design("B", "stopped")));
            const [again] = folds();
            console.log(JSON.stringify([none, shown, again !== first, "open" in again.attrs, titles(again)]));
        """)
        self.assertEqual(out, [["No design started.", 0], ["No design in progress.", [], False], True, True, ["p A T", "p B T"]])

    def test_a_design_with_a_pull_request_is_listed_until_the_pull_requests_are_read(self):
        out = self.run_page("""
            const seen = [{}, {p: {error: "gh failed"}}, {p: []}, {p: {error: "gh failed"}}].map(prs => {
              renderFlows({workflows: [design("A", "stopped", 7)], prs});
              return [listed(), folds().length];
            });
            console.log(JSON.stringify(seen));
        """)
        listed, folded = [["p A T"], 0], [[], 1]
        self.assertEqual(out, [listed, listed, folded, listed])

    def test_a_design_with_a_pull_request_is_listed_while_the_list_of_open_ones_may_be_cut(self):
        out = self.run_page(f"""
            const seen = [{githost.OPEN_PRS_LIMIT - 1}, {githost.OPEN_PRS_LIMIT}].map(n => {{
              renderFlows({{workflows: [design("A", "ready", 7)], prs: {{p: Array.from({{length: n}}, (_, i) => ({{number: 1000 + i}}))}}}});
              return [listed(), folds().length];
            }});
            console.log(JSON.stringify(seen));
        """)
        self.assertEqual(out, [[[], 1], [["p A T"], 0]])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class RunningRowAndRunView(unittest.TestCase):
    """A running run's row (badges, and the whole line in a tooltip) and what the run drawer shows of its task and sessions (SWYD-85), run in node."""

    def run_page(self, body):
        script = FAKE_DOM + (f'const {{runRow, redrawBadges, openRun, onOpenTask}} = await import("{os.path.abspath(os.path.join(JS, "runs.js"))}");'
                             'const badges = node => all(node, "span").filter(s => s.className === "badge" || s.className === "badge warn");'
                             'const started = Date.now() / 1000;'
                             'const run = {id: "r1", project: "ex", task_ref: "1", key: "EX-1", title: "Add it", status: "running", pr_url: null, waits: null,'
                             '  figures: {input: 6, output: 7, cache_write: 8, cache_read: 9, cost_usd: 1.25, stages: 1, of: 2},'
                             '  stage: {name: "author", status: "running", started_at: started - 90, turns: 12, caps: {turns: 50, seconds: 2700},'
                             '          last_output_at: started, stall_after: 300, tool: "Bash", tokens: null}};') + body
        done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_running_row_has_its_badges_and_the_whole_line_with_the_cost_in_a_tooltip(self):
        out = self.run_page("""
            const node = runRow(run);
            const holder = all(node, "span").find(s => s.className === "badges");
            const tip = all(holder, "span").find(s => s.className === "tip");
            const shown = badges(node).map(b => b.textContent);
            run.stage.last_output_at = started - 400;
            redrawBadges(holder, run);
            console.log(JSON.stringify([node.className, shown, holder.attrs.tabindex, holder.attrs["aria-describedby"] === tip.attrs.id, tip.attrs.role,
              tip.children.map(c => c.textContent), badges(holder).filter(b => b.className === "badge warn").map(b => b.textContent),
              all(node, "a")[0].textContent]));
        """)
        self.assertEqual(out[:5], ["row live", ["author", "1m30s/45m00s", "12/50 turns"], "0", True, "tooltip"])
        self.assertEqual(out[5][0], "author 1m30s/45m00s 12/50 turns · Bash · output now")
        self.assertEqual(out[5][1], "USD 1.25 so far")
        self.assertEqual(out[6:], [["quiet 6m40s"], "EX-1 Add it"])

    def test_a_run_that_waits_at_a_usage_limit_says_so_in_a_badge(self):
        out = self.run_page("""
            run.waits = {text: "waits for the claude weekly limit", until: 7};
            console.log(JSON.stringify(badges(runRow(run)).map(b => b.textContent)));
        """)
        self.assertEqual(out[0], "author")
        self.assertTrue(out[1].startswith("waits for the claude weekly limit, until "), out)
        self.assertEqual(len(out), 2)

    def test_the_drawer_shows_the_task_and_opens_the_task_view_and_a_stages_transcript(self):
        out = self.run_page("""
            const boxes = {};
            document.getElementById = id => boxes[id] ||= new N("div");
            document.body = new N("body");
            Object.assign(globalThis, {innerWidth: 1280, innerHeight: 800});
            const opened = [];
            onOpenTask((project, ref) => opened.push([project, ref]));
            const stage = {seq: 1, name: "author", status: "running", session_id: "s-1", turns: 1, exit_code: null, output: null};
            replies.push([200, {...run, stage: null, turns: 1, seconds: 2, run_caps: null, stages: [stage, {...stage, seq: 2, session_id: null}], events: [],
              chain: [], sent_back_from: null, task: {url: "https://tracker.example/EX-1", brief: "Add the file.", criteria: ["add a file", "test it"]}}]);
            replies.push([200, {messages: [], next: 0, truncated: false}]);
            const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
            openRun("r1");
            await settle();
            const body = boxes["drawer-body"];
            press(body, "Task view");
            const buttons = all(body, "button").filter(b => b.textContent === "Transcript");
            buttons[0].on.click();
            await settle();
            console.log(JSON.stringify([all(body, "a").map(a => [a.textContent, a.attrs.href]), all(body, "p").filter(p => p.className === "brief").map(p => p.textContent),
              all(body, "li").map(li => li.textContent), opened, buttons.length, sent.at(-1)[0]]));
        """)
        self.assertIn(["EX-1", "https://tracker.example/EX-1"], out[0])
        self.assertEqual(out[1:], [["Add the file."], ["add a file", "test it"], [["ex", "1"]], 1, "/api/sessions/s-1/transcript"])

    def test_the_tooltip_is_closed_until_the_badges_are_hovered_or_focused(self):
        with open(os.path.join(JS, "..", "app.css"), encoding="utf-8") as f:
            css = f.read()
        self.assertIn(".tip { display: none;", css)
        self.assertIn(".badges:hover .tip, .badges:focus .tip, .badges.open .tip { display: block; }", css)

    def test_focus_on_the_badges_scrolls_their_tooltip_into_view(self):
        out = self.run_page("""
            const holder = all(runRow(run), "span").find(s => s.className === "badges");
            const scrolled = [];
            const tip = {style: {}, offsetHeight: 100, scrollIntoView: options => scrolled.push(options)};
            globalThis.innerHeight = 800;
            holder.on.focus({currentTarget: {querySelector: selector => selector === ".tip" ? tip : null, closest: () => null,
              getBoundingClientRect: () => ({top: 10, bottom: 30}), offsetTop: 20, offsetHeight: 20, offsetParent: {clientHeight: 44}}});
            console.log(JSON.stringify(scrolled));
        """)
        self.assertEqual(out, [{"block": "nearest"}])

    def test_the_open_tooltip_is_against_the_badges_and_above_them_when_the_panel_has_no_room_below(self):
        out = self.run_page("""
            const holder = all(runRow(run), "span").find(s => s.className === "badges");
            globalThis.innerHeight = 800;
            const place = (top, panel) => {
              const tip = {style: {}, offsetHeight: 100};
              holder.on.pointerover({currentTarget: {querySelector: () => tip, closest: () => ({getBoundingClientRect: () => panel}),
                getBoundingClientRect: () => ({top, bottom: top + 20}), offsetTop: 20, offsetHeight: 20, offsetParent: {clientHeight: 44}}});
              return [tip.style.top, tip.style.bottom];
            };
            const panel = {top: 100, bottom: 500};
            console.log(JSON.stringify([place(200, panel), place(450, panel), place(130, {top: 100, bottom: 180})]));
        """)
        self.assertEqual(out, [["39px", "auto"], ["auto", "23px"], ["39px", "auto"]])          # room below; only above; neither
        with open(os.path.join(JS, "..", "app.css"), encoding="utf-8") as f:
            self.assertIn(".row.live .badges { flex: 1 1 8rem; align-self: stretch;", f.read())

    def test_a_redraw_places_an_open_tooltip_again(self):
        out = self.run_page("""
            const holder = all(runRow(run), "span").find(s => s.className === "badges");
            const tip = {style: {}, offsetHeight: 100};
            Object.assign(holder, {matches: () => true, querySelector: () => tip, closest: () => null,
              getBoundingClientRect: () => ({top: 10, bottom: 30}), offsetTop: 20, offsetHeight: 20, offsetParent: {clientHeight: 44}});
            globalThis.innerHeight = 800;
            redrawBadges(holder, run);
            console.log(JSON.stringify([tip.style.top]));
        """)
        self.assertEqual(out, ["39px"])

    def test_a_lost_run_has_no_clock_and_says_it_is_lost(self):
        out = self.run_page("""
            const shown = r => { const node = runRow(r); return [badges(node).map(b => b.textContent),
              all(node, "span").find(s => s.className === "tip").children[0].textContent]; };
            console.log(JSON.stringify([shown({...run, status: "lost", figures: null}), shown({...run, status: "lost", figures: null, stage: null})]));
        """)
        self.assertEqual(out, [[["author", "12/50 turns", "lost"], "author 12/50 turns · lost"], [["lost"], "lost"]])

    def test_the_transcript_window_of_an_answered_stage_is_named_for_every_stage_it_holds(self):
        out = self.run_page(f'const {{openTranscript}} = await import("{os.path.abspath(os.path.join(JS, "transcript.js"))}");' + """
            const boxes = {};
            document.getElementById = id => boxes[id] ||= new N("div");
            document.body = new N("body");
            Object.assign(N.prototype, {remove() {}, classList: {add() {}, remove() {}}});
            Object.assign(globalThis, {innerWidth: 1280, innerHeight: 800});
            const stage = {seq: 1, name: "author", status: "succeeded", session_id: "s-1", turns: 1, exit_code: null, output: null};
            const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
            replies.push([200, {messages: [], next: 0, truncated: false}]);
            openTranscript({session_id: "s-1", name: "EX-1 1. author"});          // opened before the answer
            await settle();
            replies.push([200, {...run, stage: null, turns: 1, seconds: 2, run_caps: null, stages: [stage, {...stage, seq: 2, name: "answer:author"}], events: [],
              chain: [], sent_back_from: null, task: {url: null, brief: "", criteria: []}}]);
            openRun("r1");
            await settle();
            all(boxes["drawer-body"], "button").filter(b => b.textContent === "Transcript")[1].on.click();
            console.log(JSON.stringify(all(document.body, "h2").map(h => h.textContent)));
        """)
        self.assertEqual(out, ["EX-1 1. author, 2. answer:author"])

    def test_the_task_view_button_of_the_view_already_shown_adds_no_history_entry(self):
        out = self.run_page(f'const {{openTaskView}} = await import("{os.path.abspath(os.path.join(JS, "taskview.js"))}");' + """
            const boxes = {}, board = new N("main"), pushed = [];
            document.getElementById = id => boxes[id] ||= new N("div");
            document.querySelector = () => board;
            Object.assign(globalThis, {history: {pushState: (state, title, url) => pushed.push(url)}, location: {pathname: "/", search: ""}});
            openTaskView("ex", "1");
            boxes.drawer.hidden = false;
            openTaskView("ex", "1");
            const closed = boxes.drawer.hidden;
            openTaskView("ex", "2");
            console.log(JSON.stringify([pushed, closed]));
        """)
        self.assertEqual(out, [["/?task=ex/1", "/?task=ex/2"], True])

    def test_the_stale_no_messages_line_goes_when_the_first_messages_of_a_live_stage_arrive(self):
        out = self.run_page(f'const {{openTranscript}} = await import("{os.path.abspath(os.path.join(JS, "transcript.js"))}");' + """
            N.prototype.append = function (...c) { for (const n of c) if (typeof n !== "string") n.parent = this; this.children.push(...c); };
            N.prototype.remove = function () { this.parent.children = this.parent.children.filter(c => c !== this); };
            const timers = [];
            Object.assign(globalThis, {innerWidth: 1280, innerHeight: 800, markdown: text => [text], setTimeout: f => timers.push(f)});
            document.body = new N("body");
            replies.push([200, {messages: [], next: 0, truncated: false}], [200, {messages: [{role: "assistant", text: "Hello"}], next: 5, truncated: false}]);
            const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
            openTranscript({session_id: "s-1", name: "EX-1 1. author"});
            await settle();
            const log = all(document.body, "div").find(d => d.className === "transcript");
            const lines = () => log.children.map(c => c.textContent);
            const before = lines();
            timers.shift()();
            await settle();
            console.log(JSON.stringify([before, lines()]));
        """)
        self.assertEqual(out, [["No messages yet."], ["claudeHello"]])

    def test_the_task_views_run_rows_have_no_text_but_their_own(self):
        out = self.run_page(f'const {{openTaskView}} = await import("{os.path.abspath(os.path.join(JS, "taskview.js"))}");' + """
            const boxes = {}, board = new N("main");
            document.getElementById = id => boxes[id] ||= new N("div");
            document.querySelector = () => board;
            Object.assign(globalThis, {history: {pushState() {}}, location: {pathname: "/", search: ""}});
            const ended = {...run, status: "ended", outcome: "review_ready", turns: 0, figures: null, stage: null};
            replies.push([200, {task: {key: "EX-1", title: "Add it", url: null, state: "Todo", kind: null, brief: "", criteria: []},
                                children: [], prs: [], sessions: [], runs: [ended, {...ended, id: "r2"}]}]);
            openTaskView("ex", "1");
            for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done));
            console.log(JSON.stringify(all(boxes.taskview, "div").filter(d => d.className === "side").map(d => d.children.map(c => c.textContent))));
        """)
        self.assertEqual(out, [["ready for review"], ["ready for review"]])

    def test_a_redraw_keeps_the_scroll_position_when_it_gives_the_focus_back(self):
        out = self.run_page(f'const {{replaceKeepingFocus}} = await import("{os.path.abspath(os.path.join(JS, "dom.js"))}");' + """
            const before = new N("span"), after = new N("span"), box = new N("div"), panel = {scrollTop: 40, parentElement: null};
            before.dataset.badges = after.dataset.badges = "r1";
            box.parentElement = panel;
            after.focus = () => { panel.scrollTop = 90; };          // what the badges' focus handler does
            box.contains = () => true;
            box.querySelector = selector => selector === '[data-badges="r1"]' ? after : null;
            document.activeElement = before;
            replaceKeepingFocus(box, [after]);
            console.log(JSON.stringify([panel.scrollTop]));
        """)
        self.assertEqual(out, [40])

    def test_a_redraw_gives_the_focus_back_to_the_badges_that_had_it(self):
        out = self.run_page(f'const {{replaceKeepingFocus}} = await import("{os.path.abspath(os.path.join(JS, "dom.js"))}");' + """
            const before = new N("span"), after = new N("span"), box = new N("div");
            before.dataset.badges = after.dataset.badges = "r1";
            let focused = 0;
            after.focus = () => { focused++; };
            box.contains = node => node === before;
            box.querySelector = selector => selector === '[data-badges="r1"]' ? after : null;
            document.activeElement = before;
            replaceKeepingFocus(box, [after]);
            document.activeElement = new N("button");
            replaceKeepingFocus(box, [after]);
            console.log(JSON.stringify([focused]));
        """)
        self.assertEqual(out, [1])

    def test_a_redraw_keeps_the_tooltip_under_the_pointer_open_until_the_pointer_moves(self):
        out = self.run_page(f'const {{replaceKeepingFocus}} = await import("{os.path.abspath(os.path.join(JS, "dom.js"))}");' + """
            const open = new Set(), moves = [], box = new N("div");
            const holder = () => {
              const node = all(runRow(run), "span").find(s => s.className === "badges"), tip = {style: {}, offsetHeight: 100};
              Object.assign(node, {querySelector: () => tip, closest: () => null, getBoundingClientRect: () => ({top: 10, bottom: 30}),
                offsetTop: 20, offsetHeight: 20, offsetParent: {clientHeight: 44},
                classList: {add: () => open.add(node), remove: () => open.delete(node)}, tip});
              return node;
            };
            const first = holder(), second = holder(), third = holder();
            let shown = first, hovered = true;
            box.contains = () => false;
            box.querySelector = selector => selector === ".badges:hover, .badges.open" ? (open.has(shown) || (hovered && shown === first) ? shown : null)
              : selector === '[data-badges="r1"]' ? shown : null;
            box.replaceChildren = node => { shown = node; };
            globalThis.innerHeight = 800;
            document.addEventListener = (type, listener) => moves.push([type, listener]);
            document.querySelectorAll = () => [...open];
            replaceKeepingFocus(box, [second]);
            const carried = [open.has(second), second.tip.style.top];
            replaceKeepingFocus(box, [third]);          // again before the pointer moves: the new badges were never `:hover`
            const again = open.has(third);
            moves.at(-1)[1]();
            console.log(JSON.stringify([carried, again, moves.at(-1)[0], open.has(third)]));
        """)
        self.assertEqual(out, [[True, "39px"], True, "pointermove", False])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class AssistantsOnThePage(unittest.TestCase):
    """The Assistants block (assistants.js; assistant.md section 8), run in node."""

    # `answers` holds [status, body], or a promise of it, by "METHOD path"; `sent` every request as [method, path, body].
    PAGE = r"""
        N.prototype.classList = {add() {}, remove() {}};
        N.prototype.remove = function () { this.gone = true; };
        const byId = {};
        document.getElementById = id => byId[id] ||= new N("div");
        document.body = new N("body");
        Object.assign(globalThis, {innerWidth: 375, innerHeight: 700});
        const answers = {};
        globalThis.fetch = async (path, options) => {
          const method = options.method || "GET";
          sent.push([method, path, options.body === undefined ? null : JSON.parse(options.body)]);
          const [status, body] = await answers[method + " " + path];
          return {ok: status < 400, status, json: async () => body};
        };
        const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
        const own = {project: "ex", id: "a1", session_id: "s-a1", name: "switchyard-assistant-ex", cwd: "/r", started_at: 1};
        const running = {...own, running: true, state: "done", status: "idle", waiting_for: null};
        const box = () => byId.assistants;
        const button = (node, text) => all(node, "button").find(b => b.textContent === text);
        const alerts = () => all(box(), "div").filter(d => d.className === "notice bad").map(d => d.textContent);
        const windows = () => document.body.children.filter(c => c.tag === "section" && !c.gone);
        const posts = () => sent.filter(([method]) => method === "POST");
    """

    def run_page(self, body):
        def module(name):
            return os.path.abspath(os.path.join(JS, name + ".js"))
        script = (FAKE_DOM + self.PAGE + f'const {{state}} = await import("{module("state")}");'
                  f'const {{renderAssistants}} = await import("{module("assistants")}");'
                  'state.snapshot = {projects: [{id: "ex"}], hand_sessions: []};' + body)
        done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_opening_starts_or_gets_the_assistant_and_shows_its_terminal_and_the_folders_left_out(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            answers["POST /api/assistants"] = [200, {...own, already: false, left_out: [{path: "/gone", why: "not an existing directory"}]}];
            renderAssistants(state.snapshot);
            await settle();
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            await press(box(), "ex assistant");
            await settle();
            const first = [windows().length, all(windows()[0], "iframe")[0].attrs.src, all(box(), "li").map(li => li.textContent)];
            answers["POST /api/assistants"] = [200, {...own, project: null, id: "g1", session_id: "s-g1", already: true, left_out: []}];
            await press(box(), "General assistant");
            console.log(JSON.stringify([first, windows().length, posts().map(p => p[2])]));
        """)
        self.assertEqual(out, [[1, "/term/a1", ["/gone: not an existing directory"]], 2, [{"project": "ex"}, {"project": None}]])

    def test_a_refusal_is_shown_in_the_servers_words_and_no_terminal_opens(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            const seen = [];
            for (const [code, why] of [[502, "Claude Code does not trust a folder yet."], [429, "claude five_hour usage 99% is at or over the ceiling 80%"],
                                       [400, "no assistant for this project: it lies inside"], [502, "stop it by hand with `claude stop b1`"]]) {
              answers["POST /api/assistants"] = [code, {error: why}];
              await press(box(), "ex assistant");
              seen.push(alerts());
            }
            console.log(JSON.stringify([seen, windows().length]));
        """)
        self.assertEqual(out, [[[f"ex assistant not started: {why}"] for why in
                                ("Claude Code does not trust a folder yet.", "claude five_hour usage 99% is at or over the ceiling 80%",
                                 "no assistant for this project: it lies inside", "stop it by hand with `claude stop b1`")], 0])

    def test_a_refusal_for_trust_offers_claude_in_that_folder_and_a_new_start_once_its_window_closed(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            await settle();
            answers["POST /api/assistants"] = [502, {error: "not trusted", trust: {id: "trust-1", folder: "/r"}}];
            await press(box(), "ex assistant");
            const again = () => !!button(box(), "Start ex assistant again");
            const offered = [!!button(box(), "Open claude in /r"), again(), windows().length, posts().length];
            answers["GET /api/assistants/trust/trust-1"] = [200, {id: "trust-1"}];
            await press(box(), "Open claude in /r");
            const opened = [windows().length, all(windows()[0], "iframe")[0].attrs.src, again(), !!button(windows()[0], "Stop session")];
            press(windows()[0], "Close");
            const closed = [windows().length, again()];
            await press(box(), "Open claude in /r");
            const reopened = [windows().length, again()];
            press(windows()[0], "Close");
            answers["POST /api/assistants"] = [200, {...own, already: false, left_out: []}];
            await press(box(), "Start ex assistant again");
            console.log(JSON.stringify([offered, opened, closed, reopened, windows().map(w => all(w, "iframe")[0].attrs.src),
                                        !!button(box(), "Open claude in /r"), posts().map(p => p[1])]));
        """)
        self.assertEqual(out, [[True, False, 0, 1], [1, "/term/trust-1", False, False], [0, True], [1, False], ["/term/a1"], False,
                               ["/api/assistants", "/api/assistants"]])

    def test_claude_exiting_in_the_trust_terminal_offers_the_new_start(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            await settle();
            answers["POST /api/assistants"] = [502, {error: "not trusted", trust: {id: "trust-1", folder: "/r"}}];
            await press(box(), "General assistant");
            answers["GET /api/assistants/trust/trust-1"] = [200, {id: "trust-1"}];
            await press(box(), "Open claude in /r");
            const frame = () => all(windows()[0], "iframe")[0];
            const again = () => !!button(box(), "Start General assistant again");
            const first = frame();
            await press(box(), "Open claude in /r");            // still at its prompt: the same terminal comes back
            const kept = frame() === first;
            first.on["terminal-closed"]();
            const exited = [windows().length, again()];
            await press(box(), "Open claude in /r");            // `claude` is gone: a new terminal takes the window's place
            console.log(JSON.stringify([kept, exited, windows().length, frame() !== first, again()]));
        """)
        self.assertEqual(out, [True, [1, True], 1, True, False])

    def test_a_trust_terminal_taken_over_by_another_window_offers_no_new_start(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            await settle();
            answers["POST /api/assistants"] = [502, {error: "not trusted", trust: {id: "trust-1", folder: "/r"}}];
            await press(box(), "ex assistant");
            answers["GET /api/assistants/trust/trust-1"] = [200, {id: "trust-1"}];
            await press(box(), "Open claude in /r");
            const frame = () => all(windows()[0], "iframe")[0];
            const again = () => !!button(box(), "Start ex assistant again");
            const first = frame();
            first.on["terminal-taken"]();
            const taken = again();
            press(windows()[0], "Close");                       // it still runs in the other window
            const closed = [windows().length, again()];
            await press(box(), "Open claude in /r");
            frame().on["terminal-taken"]();
            const second = frame();
            await press(box(), "Open claude in /r");            // taken over: a new terminal takes the window's place
            console.log(JSON.stringify([taken, closed, windows().length, frame() !== second, again()]));
        """)
        self.assertEqual(out, [False, [0, False], 1, True, False])

    def test_an_offer_the_server_has_ended_opens_no_window_and_says_why(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            await settle();
            answers["POST /api/assistants"] = [502, {error: "not trusted", trust: {id: "trust-1", folder: "/r"}}];
            await press(box(), "ex assistant");
            const shown = () => [windows().length, !!button(box(), "Open claude in /r"), !!button(box(), "Start ex assistant again")];
            answers["GET /api/assistants/trust/trust-1"] = [502, {error: "no answer"}];
            await press(box(), "Open claude in /r");            // not known to have ended: it may be tried again
            const unknown = [shown(), all(box(), "div").find(d => d.className === "notice bad").textContent.includes("no answer")];
            answers["GET /api/assistants/trust/trust-1"] = [404, {error: "this offer has ended"}];
            await press(box(), "Open claude in /r");
            const ended = [shown(), all(box(), "div").find(d => d.className === "notice bad").textContent.includes("this offer has ended")];
            console.log(JSON.stringify([unknown, ended]));
        """)
        self.assertEqual(out, [[[0, True, False], True], [[0, False, True], True]])

    def test_a_start_in_progress_cannot_be_triggered_twice(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            let answer;
            answers["POST /api/assistants"] = new Promise(done => { answer = done; });
            const first = press(box(), "ex assistant");
            const during = button(box(), "Starting ex assistant");
            const second = during.on.click();
            answer([500, {error: "boom"}]);
            await Promise.all([first, second]);
            console.log(JSON.stringify([during.attrs.disabled, posts().length, button(box(), "ex assistant").attrs.disabled ?? null]));
        """)
        self.assertEqual(out, ["", 1, None])

    def test_the_running_ones_are_listed_with_their_state_and_a_stop_is_sent_once_from_the_row_or_the_window(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: [{...running, status: "waiting", waiting_for: "permission prompt"}]}];
            renderAssistants(state.snapshot);
            await settle();
            const shown = [byId["n-assistants"].textContent, all(box(), "span").map(s => s.textContent).filter(Boolean)[0]];
            press(box(), "Open");
            let answer;
            answers["POST /api/assistants/a1/stop"] = new Promise(done => { answer = done; });
            press(box(), "Stop");
            const during = button(box(), "Stopping").attrs.disabled;
            button(box(), "Stopping").on.click();
            const inWindow = press(windows()[0], "Stop session");
            answers["GET /api/assistants"] = [200, {assistants: []}];
            answer([200, {id: "a1", stopped: true}]);
            await inWindow;
            await settle();
            console.log(JSON.stringify([shown, during, posts().map(p => p[1]), windows().length, byId["n-assistants"].textContent]));
        """)
        self.assertEqual(out, [["1", "permission prompt"], "", ["/api/assistants/a1/stop"], 0, "0"])

    def test_a_failed_stop_and_a_failed_listing_are_shown(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            renderAssistants(state.snapshot);
            await settle();
            answers["POST /api/assistants/a1/stop"] = [502, {error: "claude stop: exit 1"}];
            press(box(), "Stop");
            await settle();
            const stopFailed = [alerts(), button(box(), "Stop").attrs.disabled ?? null];
            answers["GET /api/assistants"] = [502, {error: "claude agents: exit 1"}];
            state.snapshot.hand_sessions = [{id: "a1", name: "switchyard-assistant-ex", status: "busy"}];
            renderAssistants(state.snapshot);
            await settle();
            const listFailed = alerts()[1];
            renderAssistants(state.snapshot);                  // nothing new: not asked again
            await settle();
            console.log(JSON.stringify([stopFailed, listFailed, sent.filter(([method]) => method === "GET").length]));
        """)
        self.assertEqual(out, [[["ex assistant not stopped: claude stop: exit 1"], None],
                               "The assistants could not be listed: claude agents: exit 1 Retry", 3])

    def test_one_that_is_not_running_has_no_open(self):
        out = self.run_page("""
            const idle = {...own, running: false, state: "done", status: null, waiting_for: null};
            answers["GET /api/assistants"] = [200, {assistants: [{...idle, listed: true},
                                                                {...idle, project: null, id: "g1", session_id: "s-g1", listed: false}]}];
            renderAssistants(state.snapshot);
            await settle();
            const opens = all(box(), "button").filter(b => b.textContent === "Open").length;
            console.log(JSON.stringify([opens, all(box(), "button").filter(b => b.textContent === "Stop").length]));
        """)
        self.assertEqual(out, [0, 2])

    def test_the_terminal_takes_the_place_of_the_transcript_the_sessions_panel_opened(self):
        out = self.run_page(f'const {{openTranscript}} = await import("{os.path.abspath(os.path.join(JS, "transcript.js"))}");' + """
            answers["GET /api/sessions/s-a1/transcript"] = [200, {messages: [], next: 0, truncated: false}];
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            renderAssistants(state.snapshot);
            await settle();
            openTranscript({session_id: "s-a1", id: "a1", name: own.name});
            await settle();
            press(box(), "Open");
            console.log(JSON.stringify([windows().length, all(windows()[0], "iframe").length]));
        """)
        self.assertEqual(out, [1, 1])

    def test_a_window_the_sessions_panel_opened_stops_an_assistant_as_its_row_does_and_another_session_as_before(self):
        out = self.run_page(f'const {{openTerminal}} = await import("{os.path.abspath(os.path.join(JS, "windows.js"))}");' + """
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            renderAssistants(state.snapshot);
            await settle();
            openTerminal({session_id: "s-a1", id: "a1", name: own.name});
            let answer;
            answers["POST /api/assistants/a1/stop"] = new Promise(done => { answer = done; });
            const inWindow = press(windows()[0], "Stop session");
            const inRow = button(box(), "Stopping").attrs.disabled;
            button(box(), "Stopping").on.click();
            answers["GET /api/assistants"] = [200, {assistants: []}];
            answer([200, {id: "a1", stopped: true}]);
            await inWindow;
            await settle();
            const left = windows().length;
            openTerminal({session_id: "s-h", id: "h1", name: "by hand"});
            answers["POST /api/sessions/h1/stop"] = [200, {id: "h1", stopped: true}];
            await press(windows()[0], "Stop session");
            console.log(JSON.stringify([inRow, left, posts().map(p => p[1])]));
        """)
        self.assertEqual(out, ["", 0, ["/api/assistants/a1/stop", "/api/sessions/h1/stop"]])

    def test_the_refusals_of_two_assistants_are_both_kept_until_each_is_tried_again(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: []}];
            renderAssistants(state.snapshot);
            let first, second;
            answers["POST /api/assistants"] = new Promise(done => { first = done; });
            const own_ = press(box(), "ex assistant");
            answers["POST /api/assistants"] = new Promise(done => { second = done; });
            const general = press(box(), "General assistant");
            first([502, {error: "one"}]);
            second([502, {error: "two"}]);
            await Promise.all([own_, general]);
            const both = alerts();
            answers["POST /api/assistants"] = [502, {error: "three"}];
            await press(box(), "General assistant");
            console.log(JSON.stringify([both, alerts()]));
        """)
        own_refused = "ex assistant not started: one"
        self.assertEqual(out, [[own_refused, "General assistant not started: two"], [own_refused, "General assistant not started: three"]])

    def test_a_stop_of_one_that_is_gone_reads_the_list_again(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            renderAssistants(state.snapshot);
            await settle();
            answers["GET /api/assistants"] = [200, {assistants: []}];
            answers["POST /api/assistants/a1/stop"] = [404, {error: "Switchyard started no assistant with the session id 'a1'"}];
            press(box(), "Stop");
            await settle();
            console.log(JSON.stringify([button(box(), "Stop") ?? null, alerts()]));
        """)
        self.assertEqual(out, [None, ["ex assistant not stopped: Switchyard started no assistant with the session id 'a1'"]])

    def test_a_start_that_replaces_an_assistant_closes_the_old_ones_window(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [200, {assistants: [running]}];
            renderAssistants(state.snapshot);
            await settle();
            press(box(), "Open");
            answers["GET /api/assistants"] = [200, {assistants: [{...running, id: "a2", session_id: "s-a2"}]}];
            answers["POST /api/assistants"] = [200, {...own, id: "a2", session_id: "s-a2", already: false, left_out: []}];
            await press(box(), "ex assistant");
            await settle();
            console.log(JSON.stringify(windows().map(w => all(w, "iframe")[0].attrs.src)));
        """)
        self.assertEqual(out, ["/term/a2"])

    def test_no_claude_agent_is_said_quietly_and_none_is_offered(self):
        out = self.run_page("""
            answers["GET /api/assistants"] = [404, {error: "no claude agent in the config"}];
            renderAssistants(state.snapshot);
            await settle();
            console.log(JSON.stringify([all(box(), "button").length, alerts()]));
        """)
        self.assertEqual(out, [0, []])

    def test_an_older_read_that_answers_late_changes_nothing(self):
        out = self.run_page("""
            const changed = status => { state.snapshot.hand_sessions = [{id: "a1", name: own.name, status}]; renderAssistants(state.snapshot); };
            const seen = [];
            for (const late of [[200, {assistants: [running]}], [502, {error: "old failure"}]]) {
              let answer;
              answers["GET /api/assistants"] = new Promise(done => { answer = done; });
              changed("busy " + seen.length);
              answers["GET /api/assistants"] = [200, {assistants: []}];
              changed("idle " + seen.length);
              await settle();
              answer(late);
              await settle();
              seen.push([byId["n-assistants"].textContent, button(box(), "Stop") ?? null, alerts()]);
            }
            console.log(JSON.stringify(seen));
        """)
        self.assertEqual(out, [["0", None, []], ["0", None, []]])


class SchemaLabels(unittest.TestCase):
    """The page names and bounds a modelled setting from the schema the server sends (schemamodel.js): every setting of a modelled table is found in it, with a label."""
    LEAVES = [("server", "port"), ("server", "public_origin"), ("server", "local_network"), ("usage", "ceiling_pct", "five_hour"), ("usage", "max_age_s"), ("usage", "claude_snapshot"), ("limits", "max_parallel"),
              ("limits", "max_parallel_per_agent", "claude"), ("assistant", "model"), ("term", "max_open"),
              ("agents", "claude", "command"), ("agents", "claude", "roles", "write", "allow"), ("agents", "claude", "plugins", "a@b"), ("trackers", "plane", "command"),
              ("trackers", "plane", "secrets"), ("projects", "ex", "repo"), ("projects", "ex", "worktree_setup"), ("projects", "ex", "extra_allow", "write"),
              ("retention", "run_files_days"), ("retention", "events_days"), ("retention", "log_max_mb")]

    def test_every_setting_of_a_modelled_table_is_found_with_a_label(self):
        script = ('import {fieldAt} from "' + os.path.abspath(os.path.join(JS, "schemamodel.js")) + '";'
                  "const schema = JSON.parse(process.argv[1]); const paths = JSON.parse(process.argv[2]);"
                  "console.log(JSON.stringify(paths.map(p => { const f = fieldAt(schema, p); return f && f.title; })));")
        out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(schema.json_schema()), json.dumps(self.LEAVES)],
                             capture_output=True, text=True, check=True).stdout
        titles = json.loads(out)
        self.assertEqual([p for p, t in zip(self.LEAVES, titles) if not t], [])

    def test_the_schema_sends_the_defaults_of_the_retention_settings(self):
        fields = schema.json_schema()["properties"]["retention"]["properties"]          # the page shows these when nothing sets them
        self.assertEqual({key: field["default"] for key, field in fields.items()}, {"run_files_days": 30, "events_days": 180, "log_max_mb": 50})

    def test_a_checks_card_is_named_by_the_name_of_the_check(self):
        script = ('import {fieldAt, widgetFor} from "' + os.path.abspath(os.path.join(JS, "schemamodel.js")) + '";'
                  'const found = fieldAt(JSON.parse(process.argv[1]), ["projects", "ex", "tests", "checks"]);'
                  "console.log(JSON.stringify(widgetFor(found.field).fields.filter(([, f]) => f.identity).map(([key]) => key)));")
        out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps(schema.json_schema())], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), ["name"])


if __name__ == "__main__":
    unittest.main()
