// What a row of "Ready to run" says after a check's name (doctor's rows, GET /api/setup/checks). No DOM, tested in node (tests/js/checkmodel.test.mjs).

/**
 * The problem of a check, with its fix when it failed or warned, or what an ok one reports (`detail`); empty when it says nothing.
 * @param {{status: string, fix: string, problem?: string | null, detail?: string}} check
 */
export function checkText(check) {
  const text = check.problem || check.detail;
  if (!text) return "";
  return text + (check.status === "fail" || check.status === "warn" ? ` (fix: ${check.fix})` : "");
}
