"""What the tracker adapters share (docs/designs/github-tracker.md section 5): the marker a child task carries, the
test for a criteria heading, and the scrub of marker-shaped lines. It has no `DESCRIPTION`, so the setup page does not
offer it as a tracker."""
import re

MARKER = re.compile(r"switchyard-[a-z]+ [A-Za-z0-9/_-]+")
CRITERIA_HEADING = "acceptance criteria"     # matched case-insensitively at the start of a heading


def is_criteria_heading(text):
    return text.lower().rstrip(" :").startswith(CRITERIA_HEADING)


def scrub(text):
    """Text without any line shaped like a marker, so that a brief written by a model cannot imitate one."""
    return "\n".join(line for line in text.splitlines() if not MARKER.fullmatch(line.strip()))
