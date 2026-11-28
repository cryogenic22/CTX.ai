"""Bind rationale, rejected lines, and scope to one anchor.

The scan is one forward pass over one turn. It does not cross turns
and it does not look ahead.

- A marker-led Decision or Constraint becomes the anchor.
- A later Decision or Constraint replaces the anchor.
- ``Rationale:``, ``Rejected:``, and ``Dead end:`` link to that anchor.
- ``Scope:`` writes the anchor's scope and does not become the anchor.
- No earlier anchor in the turn means the link is empty.

Children of one anchor render rationale first, then rejected lines,
each sorted by fact id.
"""

from __future__ import annotations

import re

from .live_set import normalize_milestone

# Optional "(M3 only)" / "(milestone 3 only)" / "(step 4 only)" between
# the marker word and the colon. A bare mention is not this form.
SCOPE_PAREN = (
    r"(?:\s*\(\s*(?:"
    r"(?:milestone|step)\s+[A-Za-z0-9][A-Za-z0-9._-]*"
    r"|m\d+[A-Za-z0-9._-]*"
    r")\s+only\s*\))?"
)

RATIONALE_RE = re.compile(
    r"(?i)^(?:[-*•]\s*)*(?:\*{1,2}|_{1,2})?"
    r"rationale(?:\*{1,2}|_{1,2})?\s*:"
)
SCOPE_LINE_RE = re.compile(
    r"(?i)^(?:[-*•]\s*)*(?:\*{1,2}|_{1,2})?"
    r"scope(?:\*{1,2}|_{1,2})?\s*:"
)
_SCOPE_VALUE_RE = re.compile(
    r"(?i)^(?:(?:milestone|step)\s+)?(?:m(?=\d))?"
    r"([A-Za-z0-9][A-Za-z0-9._-]*)"
)
_ONLY_RE = re.compile(r"(?i)\s+only$")


def scope_token(payload: str) -> str:
    """Normalized milestone id from a ``Scope:`` payload, or ``''``."""
    text = " ".join((payload or "").split())
    text = _ONLY_RE.sub("", text).strip(" .:\"'`")
    match = _SCOPE_VALUE_RE.match(text)
    if not match:
        return ""
    return normalize_milestone(match.group(1) or "")
