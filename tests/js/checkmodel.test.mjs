// The rule of checkmodel.js: what a row of "Ready to run" says.
import test from "node:test";
import assert from "node:assert/strict";
import {checkText} from "../../switchyard/static/js/checkmodel.js";

test("an ok check with a report shows it, with no fix", () => {
  assert.equal(checkText({status: "ok", fix: "f", problem: null, detail: "log: journal"}), "log: journal");
});

test("a failed or warned check shows its problem and fix, a skipped one its reason, a quiet one nothing", () => {
  assert.equal(checkText({status: "warn", fix: "f", problem: "p"}), "p (fix: f)");
  assert.equal(checkText({status: "fail", fix: "f", problem: "p"}), "p (fix: f)");
  assert.equal(checkText({status: "skip", fix: "f", problem: "no config"}), "no config");
  assert.equal(checkText({status: "ok", fix: "f", problem: null}), "");
});
