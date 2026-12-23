"""Reading what a stage wrote: verdict lines, findings, questions for the owner (design S§6.5, S§7.3). Pure functions."""
import json
import re
from dataclasses import dataclass

QUESTIONS_HEADING = "## Questions for the owner"
FINDINGS_HEADING = "## Findings"
MARK = r"[*_`]*"        # Markdown emphasis or code around an id or a status: **AC1**: **FAIL**
CRITERION_LINE = re.compile(rf"^[ \t>*_`-]*([A-Za-z0-9][A-Za-z0-9_.\-]*){MARK}[ \t]*:[ \t]*{MARK}(PASS|FAIL|UNVERIFIABLE)\b{MARK}[ \t:-]*(.*)$", re.M)
HEADING = re.compile(r"^#{1,6}[ \t]")
FINDINGS_AT = re.compile(r"^#{1,6}[ \t]*findings[ \t]*:?[ \t]*$", re.I | re.M)      # a heading line, not a mention in a sentence
NOTHING = re.compile(r"^[\s>*_`\-\u2022]*(shared state and failure paths[*_`]*:[\s*_`]*)?"      # the review prompts' line, misplaced
                     r"\(?(none|nothing( of the kind)?|n/a|nil|no (findings|issues|defects|problems))\)?[\s.*_`]*$", re.I)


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


DESIGN_CHANGE_HEADING = "## Design change needed"
MAX_DESIGN_CHANGE = 2000          # what the page shows the owner is all that can reach the design author as a revision comment


def design_change(text):
    """What an implement stage says must change in the design (workflow.md 6.3): the lines under its heading, or "" when it has none."""
    return "\n".join(section(text, DESIGN_CHANGE_HEADING))[:MAX_DESIGN_CHANGE]


def asks_questions(text):
    """The stage wrote the questions heading with at least one line under it."""
    return bool(section(text, QUESTIONS_HEADING))


def questions(text):
    return "\n".join(section(text, QUESTIONS_HEADING))


FOLLOWUPS_HEADING = re.compile(r"^#{1,6}[ \t]*follow-?ups[ \t]*:?[ \t]*$", re.I)
FENCE = re.compile(r"^[ \t]*(`{3,}(?=[^`]*$)|~{3,})[ \t]*([^\s`]*)[^`]*$")      # an info string may be long (CommonMark); a backtick fence's has no backtick
MAX_PROPOSALS, MAX_TITLE, MAX_BRIEF, MAX_CRITERIA, MAX_CRITERION = 10, 200, 8000, 10, 500


def closes(line, fence):
    """A line that closes the code fence `fence` (Markdown: the same character, at least as long, nothing else on the line)."""
    stripped = line.strip()
    return len(stripped) >= len(fence) and set(stripped) == {fence[0]}


def check_proposal(entry, kinds):
    """(proposal, None) or (None, why not) for one entry of a Follow-ups list. A title's line breaks become spaces."""
    if not isinstance(entry, dict) or set(entry) != {"title", "kind", "brief", "criteria"}:
        return None, "an entry needs exactly title, kind, brief and criteria"
    title, kind, brief, criteria = entry["title"], entry["kind"], entry["brief"], entry["criteria"]
    if not all(isinstance(v, str) for v in (title, kind, brief)) or not isinstance(criteria, list) or not all(isinstance(c, str) for c in criteria):
        return None, "title, kind and brief are strings and criteria a list of strings"
    title = " ".join(title.split())
    if not title or len(title) > MAX_TITLE:
        return None, f"the title is 1 to {MAX_TITLE} characters"
    if kind not in kinds:
        return None, f"the kind {kind!r} is not a pipeline"
    if not brief.strip() or len(brief) > MAX_BRIEF:
        return None, f"the brief is 1 to {MAX_BRIEF} characters"
    criteria = [c.strip() for c in criteria]
    if len(criteria) > MAX_CRITERIA or any(not c or len(c) > MAX_CRITERION for c in criteria):
        return None, f"at most {MAX_CRITERIA} criteria of 1 to {MAX_CRITERION} characters"
    return {"title": title, "kind": kind, "brief": brief.strip(), "criteria": criteria}, None


def parse_followups(text, kinds):
    """Proposals from a stage's final text (workflow.md 5F.2): ([proposal, ...], [problem, ...]). The json block under the last
    `## Follow-ups` heading that is outside code fences; a heading inside a fence (a quoted file) never counts. Never raises:
    what cannot be read is a problem, and the text is the report either way."""
    lines, fence, heading = text.splitlines(), None, None
    for i, line in enumerate(lines):                         # the last heading outside fences
        if fence is not None:
            if closes(line, fence):
                fence = None
        elif opening := FENCE.match(line):
            fence = opening.group(1)
        elif FOLLOWUPS_HEADING.match(line.strip()):
            heading = i
    if heading is None:
        return [], []
    block, fence, lang, done = [], None, None, False
    for line in lines[heading + 1:]:                         # the first fenced json block before the next heading
        m = FENCE.match(line)
        if fence is None:
            if m:
                fence, lang, block = m.group(1), m.group(2).lower(), []
            elif HEADING.match(line):
                break
        elif closes(line, fence):
            if lang == "json":
                done = True
                break
            fence = None
        else:
            block.append(line)
    if not done:
        return [], ["no json block under the Follow-ups heading"]
    try:
        entries = json.loads("\n".join(block))
    except (ValueError, RecursionError) as err:
        return [], [f"the block is not JSON: {err}"]
    if not isinstance(entries, list):
        return [], ["the block is not a list"]
    good, problems = [], []
    for n, entry in enumerate(entries, 1):
        proposal, why = check_proposal(entry, kinds)
        if proposal is None:
            problems.append(f"entry {n}: {why}")
        elif len(good) >= MAX_PROPOSALS:
            problems.append(f"entry {n}: more than {MAX_PROPOSALS} proposals")
        else:
            good.append(proposal)
    return good, problems


SCORES_HEADING = "## Scores"
SCORE_LINE = re.compile(rf"^[ \t>*_`-]*([a-z][a-z0-9_]*){MARK}[ \t]*:[ \t]*{MARK}(\d{{1,2}})(?![\d.]){MARK}(?:[ \t]*/[ \t]*10)?[ \t]*[:-]?[ \t]*(.*)$")


class ScoreError(ValueError):
    pass


def scores(text, dimensions):
    """The `## Scores` section of a review (workflow.md 6.4): one line `<id>: <1-10> <reason>` per dimension of the rubric, in any
    order. ScoreError when the section is missing, a dimension is missing, repeated or unknown, or a value is outside 1 to 10.
    Returns [(dimension id, value, reason)] in the rubric's order."""
    body = section(text, SCORES_HEADING)
    if not body:
        raise ScoreError("the review has no ## Scores section")
    found = {}
    for line in body:
        m = SCORE_LINE.match(line)
        if not m:
            raise ScoreError(f"cannot read the score line {line[:80]!r}: write <id>: <1-10> <reason>")
        dim, value, reason = m.group(1), int(m.group(2)), m.group(3).strip()
        if dim not in dimensions:
            raise ScoreError(f"{dim!r} is not a dimension of the rubric ({', '.join(dimensions)})")
        if dim in found:
            raise ScoreError(f"{dim} is scored twice")
        if not 1 <= value <= 10:
            raise ScoreError(f"{dim}: {value} is outside 1 to 10")
        if not reason:
            raise ScoreError(f"{dim}: a score needs a reason")
        found[dim] = (value, reason)
    missing = [d for d in dimensions if d not in found]
    if missing:
        raise ScoreError(f"no score for {', '.join(missing)}")
    return [(d, *found[d]) for d in dimensions]
