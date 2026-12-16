"""Reading what a stage wrote: verdict lines, findings, questions for the owner (design S§6.5, S§7.3). Pure functions."""
import re
from dataclasses import dataclass

QUESTIONS_HEADING = "## Questions for the owner"
FINDINGS_HEADING = "## Findings"
MARK = r"[*_`]*"        # Markdown emphasis or code around an id or a status: **AC1**: **FAIL**
CRITERION_LINE = re.compile(rf"^[ \t>*_`-]*([A-Za-z0-9][A-Za-z0-9_.\-]*){MARK}[ \t]*:[ \t]*{MARK}(PASS|FAIL|UNVERIFIABLE)\b{MARK}[ \t:-]*(.*)$", re.M)
HEADING = re.compile(r"^#{1,6}[ \t]")
FINDINGS_AT = re.compile(r"^#{1,6}[ \t]*findings[ \t]*:?[ \t]*$", re.I | re.M)      # a heading line, not a mention in a sentence
NOTHING = re.compile(r"^[\s>*_`\-\u2022]*\(?(none|nothing|n/a|nil|no (findings|issues|defects|problems))\)?[\s.*_`]*$", re.I)


@dataclass(frozen=True)
class Verdict:
    lines: tuple         # ((criterion id, "PASS"|"FAIL"|"UNVERIFIABLE", evidence), ...) in the order written
    findings: tuple      # the non-empty lines under `## Findings`

    @property
    def has_findings(self):
        """S§6.5: a FAIL line, or at least one line under `## Findings`."""
        return any(status == "FAIL" for _, status, _ in self.lines) or bool(self.findings)

    @property
    def has_criteria(self):
        return bool(self.lines)

    def with_status(self, status):
        return [(cid, s, evidence) for cid, s, evidence in self.lines if s == status]


def section(text, heading):
    """The non-empty lines under `heading` up to the next heading; () when the heading is absent. A line that only says
    there is nothing (`none`, `(none)`, `n/a`) is not an item: prompts ask for `none` when there is none."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower() == heading.lower() or (heading == FINDINGS_HEADING and FINDINGS_AT.match(line.strip())):
            body = []
            for later in lines[i + 1:]:
                if HEADING.match(later):
                    break
                if later.strip() and not NOTHING.match(later.strip()):
                    body.append(later.strip())
            return tuple(body)
    return ()


def parse(text):
    cut = FINDINGS_AT.search(text)
    head = text if cut is None else text[:cut.start()]      # criterion lines inside the findings are findings, not verdicts
    lines = tuple((m.group(1), m.group(2), m.group(3).strip()) for m in CRITERION_LINE.finditer(head))
    return Verdict(lines, section(text, FINDINGS_HEADING))


def asks_questions(text):
    """The stage wrote the questions heading with at least one line under it."""
    return bool(section(text, QUESTIONS_HEADING))


def questions(text):
    return "\n".join(section(text, QUESTIONS_HEADING))
