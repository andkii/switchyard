// The rules of runmodel.js: what waits for the owner, and which runs fold into which. Run with `node --test tests/js/`.
import test from "node:test";
import assert from "node:assert/strict";
import {needsRuns, earlierText, needsOwner, silentFor, stalled, taskKey} from "../../switchyard/static/js/runmodel.js";

let n = 0;
const run = (over = {}) => ({id: "r" + ++n, project: "p", task_ref: "t1", status: "ended", outcome: "review_ready", reviewed: false, started_at: n,
                             workflow_id: null, plan_id: null, workflow_state: null, pr_url: null, ...over});
const snap = (runs, merged = {}) => ({runs, merged});
const all = () => true;
const ids = list => list.map(r => r.id);

test("a finished run that nobody read waits for the owner; a read one does not", () => {
  const a = run(), b = run({task_ref: "t2", reviewed: true});
  assert.deepEqual(ids(needsRuns(snap([a, b]), all).finished), [a.id]);
});

test("a later run of a task supersedes the earlier one, which is counted", () => {
  const first = run(), second = run();
  const out = needsRuns(snap([first, second]), all);
  assert.deepEqual(ids(out.finished), [second.id]);
  assert.equal(earlierText(out.newest, second), "1 earlier run of it");
  assert.equal(earlierText(out.newest, run({task_ref: "other"})), null);
});

test("a run the owner stopped does not hide an earlier one that still waits to be read", () => {
  const waiting = run(), stopped = run({outcome: "stopped"});
  assert.deepEqual(ids(needsRuns(snap([waiting, stopped]), all).finished), [waiting.id]);
});

test("a run without a task is never folded into another", () => {
  const a = run({task_ref: null}), b = run({task_ref: null});
  assert.deepEqual(ids(needsRuns(snap([a, b]), all).finished), [a.id, b.id]);
});

test("pieces of one design fold per piece, not per task", () => {
  const a = run({plan_id: "S1"}), b = run({plan_id: "S2"});
  assert.equal(taskKey(a) === taskKey(b), false);
  assert.deepEqual(ids(needsRuns(snap([a, b]), all).finished), [a.id, b.id]);
});

test("a run whose pull request is merged leaves the list", () => {
  const r = run({pr_url: "https://x/pull/1"});
  assert.deepEqual(needsRuns(snap([r], {"p/t1": true}), all).finished, []);
  assert.deepEqual(ids(needsRuns(snap([r]), all).finished), [r.id]);
});

test("a design run is not a row once its design left designing and revising", () => {
  const settled = run({workflow_id: "w", workflow_state: "awaiting_owner"});
  const open = run({task_ref: "t2", workflow_id: "w2", workflow_state: "designing"});
  assert.deepEqual(ids(needsRuns(snap([settled, open]), all).finished), [open.id]);
});

test("a run that failed or waits for an answer is listed; a running one is not", () => {
  const failed = run({outcome: "failed"}), waiting = run({task_ref: "t2", status: "waiting", outcome: null}), running = run({task_ref: "t3", status: "running", outcome: null});
  assert.deepEqual(ids(needsRuns(snap([failed, waiting, running]), all).runs), [failed.id, waiting.id]);
});

test("the project filter applies", () => {
  const a = run(), b = run({project: "q"});
  assert.deepEqual(ids(needsRuns(snap([a, b]), project => project === "q").finished), [b.id]);
});

test("a design waits for the owner while awaiting_owner, failed or rework; a failed one started over does not", () => {
  const w = state => ({id: "w1", project: "p", task_ref: "t", state, ended_at: null});
  for (const state of ["awaiting_owner", "failed", "rework"]) assert.equal(needsOwner(w(state), [w(state)]), true, state);
  for (const state of ["designing", "approved", "implementing", "ready"]) assert.equal(needsOwner(w(state), [w(state)]), false, state);
  const again = {id: "w2", project: "p", task_ref: "t", state: "designing", ended_at: null};
  assert.equal(needsOwner(w("failed"), [w("failed"), again]), false);
});

test("a running stage is quiet for the time since its last output, and flagged past the server's limit", () => {
  const running = (last, extra = {}) => run({status: "running", outcome: null, stage: {last_output_at: last, stall_after: 120, ...extra}});
  assert.equal(silentFor(running(1000), 1090), 90);
  assert.equal(stalled(running(1000), 1090), false);
  assert.equal(stalled(running(1000), 1121), true);                    // past stall_after (120), not past the old fixed 300
  assert.equal(stalled(running(1000, {stall_after: undefined}), 1301), true);          // a server that sends none: the default of 300
  assert.equal(stalled(running(1000, {stall_after: undefined}), 1299), false);
  assert.equal(silentFor(run({status: "ended", stage: {last_output_at: 1000}}), 5000), null);          // an ended run is never quiet
  assert.equal(silentFor(running(null), 5000), null);                  // a stage that has written nothing yet
});
