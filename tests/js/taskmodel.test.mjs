// The rules of taskmodel.js: approval, pieces of a design and their order, the tree of tasks. Run with `node --test tests/js/`.
import test from "node:test";
import assert from "node:assert/strict";
import {piecesByDependency, afterText, approvable, approvalText, designPrOpen, designPrText, designFinished, groupOf, parentNote, taskTree, withdrawable} from "../../switchyard/static/js/taskmodel.js";

const task = (ref, over = {}) => ({ref, key: "K-" + ref, title: ref, state: "Todo", category: "unstarted", ready: false, parent_ref: null, plan_approved: false, approval: null, ...over});
const child = (plan_id, ref, depends_on = [], dropped = false) => ({plan_id, task_ref: ref, task_key: "K-" + ref, depends_on, dropped});
const design = (children, state = "implementing") => ({id: "w", project: "p", task_ref: "d", state, children});

test("a task that is not ready and not started can be approved", () => {
  assert.equal(approvable(null, "p", task("a")), true);
  assert.equal(approvable(null, "p", task("a", {ready: true})), false);
  assert.equal(approvable(null, "p", task("a", {category: "started"})), false);
  assert.equal(approvable(null, "p", null), false);
});

test("a child of an approved design needs no approval, a child of one still in review does", () => {
  const t = task("c1", {parent_ref: "d"});
  for (const state of ["approved", "implementing", "rework", "ready"]) assert.equal(approvable({workflows: [design([], state)]}, "p", t), false, state);
  for (const state of ["designing", "awaiting_owner", "revising"]) assert.equal(approvable({workflows: [design([], state)]}, "p", t), true, state);
  assert.equal(approvable({workflows: [{...design([]), project: "other"}]}, "p", t), true);
});

test("approval says where it was recorded", () => {
  assert.equal(approvalText(task("a")), "not approved");
  assert.equal(approvalText(task("a", {plan_approved: true})), "approved in the tracker");
  assert.equal(approvalText(task("a", {approval: {state: "approved", by: "owner"}})), "approved");
  assert.equal(approvalText(task("a", {approval: {state: "approved", by: "policy"}})), "approved by policy");
  assert.equal(approvalText(task("a", {approval: {state: "approved", by: "assistant"}})), "approved by the assistant");
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", mirror: "pending"}})), /not yet marked in the tracker$/);
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", mirror: "pending", tries: 8}})), /gave up copying it/);
  assert.equal(approvalText(task("a", {approval: {state: "withdrawn", by: "owner"}})), "not approved (withdrawn)");
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", lapsed: true}})), /^not approved \(the title, brief or criteria changed/);
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", lapsed: true, mirror: "pending"}})), /^not approved \(the title.*, not yet marked in the tracker$/);
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", lapsed: true, mirror: "pending", tries: 8}})), /^not approved \(the title.*gave up copying it/);
});

test("a ready task and one whose approval lapsed can be withdrawn while not started", () => {
  const lapsed = {approval: {state: "approved", by: "owner", lapsed: true}};
  assert.equal(withdrawable(task("a", {ready: true})), true);
  assert.equal(withdrawable(task("a", lapsed)), true);
  assert.equal(withdrawable(task("a")), false);
  assert.equal(withdrawable(task("a", {approval: {state: "withdrawn", by: "owner", lapsed: false}})), false);
  assert.equal(withdrawable(task("a", {...lapsed, category: "started"})), false);
});

test("a piece says what it waits for", () => {
  const snap = merged => ({merged, workflows: [design([child("S1", "c1"), child("S2", "c2", ["S1"]), child("S3", "c3", ["S1", "S2"]), child("S4", "c4", ["S1"], true)])]});
  const text = (merged, ref) => afterText(snap(merged), "p", task(ref));
  assert.equal(text({}, "c1"), "ready: first piece");
  assert.equal(text({}, "c2"), "waits for K-c1");
  assert.equal(text({"p/c1": true}, "c2"), "ready: K-c1 merged");
  assert.equal(text({"p/c1": true}, "c3"), "waits for K-c2");
  assert.equal(text({"p/c1": true, "p/c2": true}, "c3"), "ready: K-c1, K-c2 merged");
  assert.equal(text({"p/c2": true}, "c2"), "merged");
  assert.equal(text({}, "plain"), null);
});

test("a dropped piece is not waited for", () => {
  const snap = {merged: {}, workflows: [design([child("S1", "c1", [], true), child("S2", "c2", ["S1"])])]};
  assert.equal(afterText(snap, "p", task("c2")), "ready: first piece");
});

test("a piece of another project's design is not found", () => {
  assert.equal(afterText({merged: {}, workflows: [design([child("S1", "c1")])]}, "q", task("c1")), null);
  assert.equal(afterText(null, "p", task("c1")), null);
});

const refs = list => list.map(t => t.ref);

test("children nest under a parent that is shown, the others are listed flat", () => {
  const tasks = [task("a"), task("b", {parent_ref: "a"}), task("c", {parent_ref: "gone"}), task("d", {parent_ref: "a", state: "Doing"})];
  const tree = taskTree(tasks, ["Todo", "Doing"]);
  assert.deepEqual(refs(tree.kids.get("a")), ["b", "d"]);
  assert.deepEqual(tasks.map(tree.nested), [false, true, false, true]);
  assert.equal(taskTree(tasks, ["Doing"]).nested(tasks[1]), false);          // a parent in a state that is not shown: no nesting under it
});

test("a loop of parents is listed flat, a task that is its own parent too", () => {
  const tasks = [task("a", {parent_ref: "b"}), task("b", {parent_ref: "a"}), task("c", {parent_ref: "c"})];
  const tree = taskTree(tasks, ["Todo"]);
  assert.deepEqual(tasks.map(tree.nested), [false, false, false]);
  assert.deepEqual([...tree.kids.values()].flat(), []);          // nothing hangs under anything
});

test("deep nesting is followed and each task is counted once", () => {
  const tasks = [task("a"), task("b", {parent_ref: "a"}), task("c", {parent_ref: "b"}), task("d", {parent_ref: "a", state: "Doing"})];
  const tree = taskTree(tasks, ["Todo", "Doing"]);
  assert.deepEqual({...groupOf(tasks, "Todo", tree), here: refs(groupOf(tasks, "Todo", tree).here)}, {here: ["a"], under: 3});
  assert.deepEqual(refs(groupOf(tasks, "Doing", tree).here), []);
});

test("while the design pull request is open no piece can run, and the text says so", () => {
  const w = {...design([child("S1", "c1"), child("S2", "c2", ["S1"])]), design_pr: 7};
  const snap = (open, merged = {}) => ({merged, workflows: [w], prs: {p: open.map(number => ({number}))}});
  assert.equal(designPrOpen(snap([7]), w), true);
  assert.equal(designPrOpen(snap([8]), w), false);
  assert.equal(designPrOpen({workflows: [w]}, w), false);                      // no list of pull requests yet: not claimed open
  assert.equal(designPrOpen(snap([7]), {...w, design_pr: null}), false);
  assert.equal(designPrOpen({workflows: [w], prs: {p: {error: "gh failed"}}}, w), false);          // a project whose pull requests could not be read
  assert.equal(designPrText(snap([7]), w), "PR #7 open");
  assert.equal(designPrText(snap([]), w), "PR #7");
  assert.equal(designPrText(snap([]), {...w, design_pr: null}), null);
  assert.equal(afterText(snap([7]), "p", task("c1")), "waits for design PR #7 to merge");
  assert.equal(afterText(snap([7]), "p", task("c2")), "waits for design PR #7 to merge");
  assert.equal(afterText(snap([]), "p", task("c1")), "ready: first piece");
  assert.equal(afterText(snap([7], {"p/c1": true}), "p", task("c1")), "merged");
});

test("a ready or stopped design with no open design pull request is finished, and no other", () => {
  const snap = {prs: {p: [{number: 7}]}};
  const finished = (state, design_pr = null) => designFinished(snap, {...design([]), state, design_pr});
  for (const state of ["ready", "stopped"]) assert.deepEqual([finished(state), finished(state, 8), finished(state, 7)], [true, true, false], state);
  for (const state of ["designing", "awaiting_owner", "revising", "approved", "implementing", "rework", "failed"]) assert.equal(finished(state), false, state);
});

test("a design with a pull request is not finished while its project's pull requests are not read", () => {
  for (const snap of [null, {}, {prs: {}}, {prs: {p: {error: "gh failed"}}}]) {
    const finished = design_pr => designFinished(snap, {...design([]), state: "stopped", design_pr});
    assert.deepEqual([finished(7), finished(null)], [false, true], JSON.stringify(snap));
  }
});

test("a design of a project no longer in the config is finished, with a pull request too", () => {
  const snap = {projects: [{id: "other"}], prs: {}};
  assert.equal(designFinished(snap, {...design([]), state: "stopped", design_pr: 7}), true);
  assert.equal(designFinished(snap, {...design([]), state: "failed", design_pr: 7}), false);
});

test("a design with a pull request is not finished while the list of open ones is as long as it can be", () => {
  const listed = n => ({prs: {p: Array.from({length: n}, (_, i) => ({number: 1000 + i}))}});
  const finished = (n, design_pr) => designFinished(listed(n), {...design([]), state: "ready", design_pr});
  assert.deepEqual([finished(99, 7), finished(100, 7), finished(100, null)], [true, false, true]);
});

test("a design's pieces are listed by what they depend on, each with what blocks it", () => {
  const w = design([child("S3", "c3", ["S1", "S2"]), child("S2", "c2", ["S1"]), child("S1", "c1"), child("S4", "c4", ["S1"], true)]);
  const rows = merged => piecesByDependency({merged, workflows: [w]}, w).map(r => [r.child.plan_id, r.depth, r.text, r.ready]);
  assert.deepEqual(rows({}), [["S1", 1, "ready: first piece", true], ["S2", 2, "waits for K-c1", false], ["S3", 3, "waits for K-c1, K-c2", false],
                              ["S4", Infinity, "dropped: nothing waits for it", false]]);
  assert.deepEqual(rows({"p/c1": true}).map(r => r[2]), ["merged", "ready: K-c1 merged", "waits for K-c2", "dropped: nothing waits for it"]);
});

test("a piece waits for the design's own pull request while it is open, and for its task to be startable", () => {
  const w = design([child("S1", "c1"), child("S2", "c2", ["S1"])]);
  Object.assign(w, {design_pr: 7});
  const text = snap => piecesByDependency(snap, w).map(r => r.text);
  assert.deepEqual(text({merged: {}, prs: {p: [{number: 7}]}, workflows: [w]}), ["waits for design PR #7 to merge", "waits for design PR #7 to merge"]);
  const tasks = {p: [{ref: "c1", state: "Doing", category: "started"}, {ref: "c2", state: "Todo", category: "unstarted"}]};
  assert.deepEqual(text({merged: {"p/c1": true}, prs: {p: []}, tasks, workflows: [w]}), ["merged", "ready: K-c1 merged"]);
  assert.deepEqual(text({merged: {}, prs: {p: []}, tasks, workflows: [w]}), ["its task is Doing: no run can start it", "waits for K-c1"]);
});

test("a loop in the dependencies does not hang the order", () => {
  const w = design([child("S1", "c1", ["S2"]), child("S2", "c2", ["S1"])]);
  assert.equal(piecesByDependency({merged: {}, workflows: [w]}, w).length, 2);
});


test("a task whose parent is not above it names its parent", () => {
  const tasks = [{ref: "p1", key: "SWYD-33", state: "Done"}, {ref: "c1", key: "SWYD-40", state: "Todo", parent_ref: "p1"}, {ref: "c2", key: "SWYD-41", state: "Todo", parent_ref: "0123456789abcdef"}, {ref: "x", key: "SWYD-1", state: "Todo"}];
  assert.equal(parentNote(tasks, tasks[1]), "under SWYD-33 (Done)");          // the parent is in the list, in a state that is not shown
  assert.equal(parentNote(tasks, tasks[2]), "under a task not in this list (01234567)");
  assert.equal(parentNote(tasks, tasks[3]), "");
});
