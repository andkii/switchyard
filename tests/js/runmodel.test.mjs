// The rules of runmodel.js: what waits for the owner, and which runs fold into which. Run with `node --test tests/js/`.
import test from "node:test";
import assert from "node:assert/strict";
import {needsRuns, chainNote, positionText, needsOwner, silentFor, stalled, taskKey, costText, runOfSession, liveTokensText, figureText, tokenText, totalText, waitText} from "../../switchyard/static/js/runmodel.js";

let n = 0;
const run = (over = {}) => ({id: "r" + ++n, project: "p", task_ref: "t1", status: "ended", outcome: "review_ready", reviewed: false, started_at: n,
                             workflow_id: null, plan_id: null, workflow_state: null, pr_url: null, ...over});
const snap = (runs, merged = {}) => ({runs, merged});          // `merged`: tasks with a merged pull request; which runs it covers is `r.merged`
const all = () => true;
const ids = list => list.map(r => r.id);

test("a finished run that nobody read waits for the owner; a read one does not", () => {
  const a = run(), b = run({task_ref: "t2", reviewed: true});
  assert.deepEqual(ids(needsRuns(snap([a, b]), all).finished), [a.id]);
});

test("a run that ended badly leaves the list once it is read or a merge covers it", () => {
  const open = run({outcome: "capped"}), read = run({task_ref: "t2", outcome: "capped", reviewed: true}), merged = run({task_ref: "t3", outcome: "checks_failed", merged: true});
  assert.deepEqual(ids(needsRuns(snap([open, read, merged], {"p/t3": true}), all).runs), [open.id]);
});

test("a later run that ended ready for review supersedes the earlier ones, which the row lists", () => {
  const failed = run({outcome: "failed"}), first = run(), second = run();
  const out = needsRuns(snap([failed, first, second]), all);
  assert.deepEqual(ids(out.finished), [second.id]);
  assert.deepEqual(ids(out.runs), []);                                              // the failed run before it is no longer a row of its own
  assert.deepEqual(ids(out.newest.earlier(second)), [first.id, failed.id]);          // newest first, so nothing is hidden without being listed
  assert.deepEqual(out.newest.earlier(run({task_ref: "other"})), []);
});

test("a later run that failed, was stopped or is still going does not hide an earlier one that waits to be read", () => {
  for (const later of [{outcome: "failed"}, {outcome: "stopped"}, {status: "running", outcome: null}, {outcome: "capped"}]) {
    const waiting = run(), after = run(later);
    const out = needsRuns(snap([waiting, after]), all);
    assert.deepEqual(ids(out.finished), [waiting.id], JSON.stringify(later));
    assert.deepEqual(out.newest.earlier(waiting), [], JSON.stringify(later));        // it stands for nothing: the later run did not replace it
  }
});

test("marking the latest ready run reviewed takes the runs it superseded off the list too", () => {
  const first = run(), second = run({reviewed: true});
  assert.deepEqual(needsRuns(snap([first, second]), all).finished, []);
});

test("a chain says who started each run and what came before it", () => {
  const chain = [{id: "a", outcome: "failed", status: "ended", trigger: "owner"}, {id: "b", outcome: "review_ready", status: "ended", trigger: "auto"}, {id: "c", outcome: null, status: "running", trigger: null}];
  assert.equal(chainNote(chain, 0), "started by you");
  assert.equal(chainNote([{id: "a", outcome: null, status: "running", trigger: "assistant"}], 0), "started by the assistant");
  assert.equal(chainNote(chain, 1), "started by the scheduler after a run that failed");
  assert.equal(chainNote(chain, 2), "started after a run that was ready for review");
  assert.equal(chainNote([{id: "a", outcome: null, status: "running", trigger: "owner"}, {id: "b", outcome: null, status: "running", trigger: "owner"}], 1), "started by you while the run before was still running");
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
  const r = run({pr_url: "https://x/pull/1", merged: true});
  assert.deepEqual(needsRuns(snap([r], {"p/t1": true}), all).finished, []);
  const open = run({pr_url: "https://x/pull/1"});
  assert.deepEqual(ids(needsRuns(snap([open]), all).finished), [open.id]);
});

test("a task with a merged pull request does not hide a run the merge does not cover", () => {
  const older = run({outcome: "capped", merged: true}), failed = run({outcome: "failed"}), ready = run({pr_url: "https://x/pull/2"});
  const tasks = {"p/t1": true};
  assert.deepEqual(ids(needsRuns(snap([older, failed], tasks), all).runs), [failed.id]);
  assert.deepEqual(ids(needsRuns(snap([older, ready], tasks), all).finished), [ready.id]);
});

test("a design run is not a row once its design left designing and revising", () => {
  const settled = run({workflow_id: "w", workflow_state: "awaiting_owner"});
  const open = run({task_ref: "t2", workflow_id: "w2", workflow_state: "designing"});
  assert.deepEqual(ids(needsRuns(snap([settled, open]), all).finished), [open.id]);
});

test("a branch is listed once, for the newest run with its pull request, however a sent-back run ended", () => {
  for (const outcome of ["review_ready", "checks_failed", "capped", "failed", "stopped", "design_change"]) {
    const first = run({superseded: true, branch: "b"}), second = run({superseded: true, branch: "b", outcome: "checks_failed", sent_back_from: first.id});
    const third = run({branch: "b", outcome, sent_back_from: second.id});
    const out = needsRuns(snap([first, second, third]), all);
    assert.deepEqual([...ids(out.runs), ...ids(out.finished)], [third.id], outcome);
    assert.deepEqual(ids(out.newest.earlier(third)), [second.id, first.id], outcome);      // the runs it took the place of are still listed
  }
});

test("a run that was sent back is not listed while the new run works, and a stopped ordinary run is not listed either", () => {
  const first = run({superseded: true}), second = run({status: "running", outcome: null, sent_back_from: first.id}), stopped = run({task_ref: "t2", outcome: "stopped"});
  const out = needsRuns(snap([first, second, stopped]), all);
  assert.deepEqual([...out.runs, ...out.finished], []);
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

test("a run that waits for a usage limit says for what and until when, and is not flagged as quiet", () => {
  const waits = {agent: "claude", window: "seven_day", until: 2000, text: "waits for the claude weekly limit"};
  assert.equal(waitText(waits, t => "t" + t), "waits for the claude weekly limit, until t2000");
  const waiting = run({status: "running", outcome: null, waits, stage: {status: "queued", last_output_at: null, stall_after: 120}});
  assert.equal(stalled(waiting, 10 ** 9), false);
});

test("a run's stored position is said in words, and a resume is said once it happened", () => {
  assert.equal(positionText({phase: "setup", next_stage: null}), "starting: the worktree and the tracker are being set up");
  assert.equal(positionText({phase: "stages", next_stage: "review"}), "next stage: review");
  assert.equal(positionText({phase: "stages", next_stage: null}), "all stages done");
  assert.equal(positionText({phase: "waiting", next_stage: null}), "waiting for your answer");
  assert.equal(positionText({phase: "finishing", next_stage: null}, 1), "ending: push, pull request, summary; resumed after a restart");
  assert.equal(positionText({phase: "done", next_stage: null}), null);                                   // an ended run has no position to show
  assert.equal(positionText({phase: "done", next_stage: null}, 2), "resumed after a restart (2 times)");
  assert.equal(positionText({phase: null, next_stage: null}), null);                                     // a run made before the position was stored
  assert.equal(positionText(undefined), null);
});


test("what a stage and a run cost is written from the figures of the result line", () => {
  assert.equal(tokenText(842), "842");
  assert.equal(tokenText(12345), "12.3k");
  assert.equal(tokenText(1234567), "1.2M");
  assert.equal(figureText({input_tokens: 6, output_tokens: 2574, cache_write_tokens: 43477, cache_read_tokens: 122565, cost_usd: 0.2119165}), "6 in, 2.6k out, cache 43.5k written, 122.6k read, USD 0.21");
  assert.equal(figureText({}), "");                                   // a stage with nothing recorded says nothing
  assert.equal(figureText({cost_usd: 0.5}), "USD 0.50");
  assert.match(totalText({input: 10, output: 20, cache_write: 0, cache_read: 5, cost_usd: 1.5, stages: 2, of: 3}), /\(from 2 of 3 stages\)$/);     // not all stages have figures
  assert.equal(totalText(null), "");
});

test("a run row says what the run has cost so far, nothing when no cost was recorded", () => {
  assert.equal(costText({cost_usd: 0.2119}, "running"), "USD 0.21 so far");
  assert.equal(costText({cost_usd: 0.2119}, "ended"), "USD 0.21");
  assert.equal(costText({cost_usd: 0}, "ended"), "");
});

test("a running stage says the tokens it has used so far", () => {
  assert.equal(liveTokensText({input: 5, cache_write: 1234, cache_read: 210000}), "5 in, cache 1.2k written, 210.0k read so far");
  assert.equal(liveTokensText(null), "");
});

test("a session belongs to the run whose worktree it works in, and one elsewhere is not Switchyard's", () => {
  const runs = [{id: "r1", worktree: "/w/r1"}, {id: "r2", worktree: "/w/r2"}, {id: "r3", worktree: null}];
  assert.equal(runOfSession(runs, {cwd: "/w/r2"}).id, "r2");
  assert.equal(runOfSession(runs, {cwd: "/home/owner/project"}), undefined);        // the owner's own session
  assert.equal(runOfSession(runs, {cwd: "/w/r2/sub"}), undefined);                    // a subdirectory is not the worktree: only the run's own session starts there
  assert.equal(runOfSession(runs, {cwd: null}), undefined);                           // a run with no worktree never matches a session with no cwd
  assert.equal(runOfSession(runs, {}), undefined);
});
