// The rules of taskmodel.js: approval, pieces of a design and their order, the tree of tasks. Run with `node --test tests/js/`.
import test from "node:test";
import assert from "node:assert/strict";
import {afterText, approvable, approvalText, designPrOpen, designPrText, groupOf, taskTree} from "../../switchyard/static/js/taskmodel.js";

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
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", mirror: "pending"}})), /not yet marked in the tracker$/);
  assert.match(approvalText(task("a", {approval: {state: "approved", by: "owner", mirror: "pending", tries: 8}})), /gave up copying it/);
  assert.equal(approvalText(task("a", {approval: {state: "withdrawn", by: "owner"}})), "not approved (withdrawn)");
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
