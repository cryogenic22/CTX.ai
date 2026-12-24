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
from functools import lru_cache

from .live_set import normalize_milestone

# Optional "(M3 only)" / "(milestone 3 only)" / "(step 4 only)" between
# the marker word and the colon. A bare mention is not this form.
SCOPE_PAREN = (
    r"(?:\s*\(\s*(?:"
    r"(?:milestone|step)\s+[A-Za-z0-9][A-Za-z0-9._-]*"
    r"|m\d+[A-Za-z0-9._-]*"
    r")\s+only\s*\))?"
)

# What may stand before a marker word: bullets, list numbers ("1)") and
# headings ("###"). Never ``>``: a blockquote is quoted material. The number
# and heading forms need the space that also makes them a block start, so
# how the parser joins wrapped lines does not depend on them. The two parts
# share no text: the second starts at the first bullet with no space after
# it. If both could take "- ", a long "- - - ..." line would be quadratic.
MARKER_PREFIX = (r"(?:(?:[-*•]|\d{1,3}[.)]|\#{1,6})\s+)*"
                 r"(?:[-*•](?!\s)[-*•\s]*)?")

RATIONALE_RE = re.compile(
    r"(?i)^" + MARKER_PREFIX + r"(?:\*{1,2}|_{1,2})?"
    r"rationale(?:\*{1,2}|_{1,2})?\s*:"
)
# Bullets only: "## Scope: M3" or "1. Scope: M3" is a section of a document,
# and must not limit a decision stated above it.
SCOPE_LINE_RE = re.compile(
    r"(?i)^(?:[-*•]\s*)*(?:\*{1,2}|_{1,2})?"
    r"scope(?:\*{1,2}|_{1,2})?\s*:"
)
PATHS_LINE_RE = re.compile(SCOPE_LINE_RE.pattern.replace("scope", "paths"))
_SCOPE_VALUE_RE = re.compile(
    r"(?i)^(?:(?:milestone|step)\s+)?(?:m(?=\d))?"
    r"([A-Za-z0-9][A-Za-z0-9._-]*)"
)
_ONLY_RE = re.compile(r"(?i)\s+only$")


def _scope_id(payload: str) -> str:
    """Normalized milestone id from a ``Scope:`` payload, or ``''``."""
    text = " ".join((payload or "").split())
    text = _ONLY_RE.sub("", text).strip(" .:\"'`")
    match = _SCOPE_VALUE_RE.match(text)
    if not match:
        return ""
    return normalize_milestone(match.group(1) or "")


def scope_token(payload: str) -> str:
    """Normalize and sort a comma-separated scope marker."""
    return ",".join(sorted({token for part in payload.split(",")
                            if (token := _scope_id(part))}))


def normalize_path(raw: str) -> str:
    """Normalize one repository-relative path or glob."""
    path = raw.strip().replace("\\", "/").removeprefix("./")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path) or ".." in path:
        return ""
    return path


def paths_tokens(payload: str) -> str:
    """Normalize and sort valid comma-separated globs."""
    without_braces = re.sub(r"[^,]*\{[^}]*\}[^,]*", "", payload)
    return ",".join(sorted({path for part in without_braces.split(",")
                            if (path := normalize_path(part))
                            and not any(c in path for c in "{}")}))


@lru_cache(maxsize=512)
def _glob_regex(glob: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob)
    operators = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    return re.compile("".join(operators.get(part, re.escape(part)) for part in parts),
                      re.DOTALL)


def paths_match(patterns: str, paths: tuple[str, ...]) -> bool:
    return any(_glob_regex(glob).fullmatch(path)
               for glob in paths_tokens(patterns).split(",") if glob
               for path in paths)
