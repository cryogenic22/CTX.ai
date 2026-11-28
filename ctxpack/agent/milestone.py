"""Milestone commits that change code must carry a capture marker.

The contract turns the check on. The default marker is a line
``Milestone:`` with a non-empty value. A contract may set
``milestone_pattern`` instead. A capture line is ``Decision:``,
``Rejected:``, or ``Supersedes:`` with a non-empty value. Fenced
regions are ignored on both sides.
"""

from __future__ import annotations

import re
from typing import Sequence

_MILESTONE = (
    r"(?im)^[ \t>*-]*(?:\*{1,2}|_{1,2})?milestone"
    r"(?:\*{1,2}|_{1,2})?[ \t]*:[ \t]*\S")
_CAPTURE = re.compile(
    r"(?im)^[ \t>*-]*(?:\*{1,2}|_{1,2})?"
    r"(?:decision|rejected|supersedes)"
    r"(?:\*{1,2}|_{1,2})?[ \t]*:[ \t]*\S")
_DOC_EXT = frozenset({".md", ".rst", ".txt", ".adoc", ".asciidoc"})
_DOC_ROOT = frozenset({"docs", "doc", "documentation"})
_DOC_STEM = frozenset({
    "readme", "changelog", "license", "licence", "copying",
    "authors", "contributing",
})


def compile_milestone(pattern: str) -> re.Pattern[str]:
    """Compile a contract pattern, or the built-in line when empty."""
    raw = pattern.strip()
    if not raw:
        return re.compile(_MILESTONE)
    return re.compile(raw)


def is_doc_path(path: str) -> bool:
    """True for docs trees, doc extensions, and readme-style names."""
    text = path.replace("\\", "/").strip()
    if text.startswith("./"):
        text = text[2:]
    parts = [part for part in text.split("/") if part]
    if not parts:
        return False
    if parts[0].casefold() in _DOC_ROOT:
        return True
    name = parts[-1].casefold()
    stem, dot, ext = name.rpartition(".")
    if dot and f".{ext}" in _DOC_EXT:
        return True
    bare = stem if dot else name
    return bare in _DOC_STEM


def unfenced(text: str) -> str:
    """Drop fenced blocks. A fence toggles on a line that starts with ```."""
    kept: list[str] = []
    fenced = False
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw.strip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            kept.append(raw)
    return "\n".join(kept)


def milestone_shas(
    rows: Sequence[tuple[str, str, tuple[str, ...]]],
    pattern: str,
) -> tuple[str, ...]:
    """Commit ids that are milestones, touch non-doc files, and lack a marker.

    ``rows`` are ``(sha, message, paths)``.
    """
    compiled = compile_milestone(pattern)
    found: list[str] = []
    for sha, message, paths in rows:
        if _needs_marker(compiled, message, paths):
            found.append(sha)
    return tuple(found)


def _needs_marker(
    compiled: re.Pattern[str],
    message: str,
    paths: Sequence[str],
) -> bool:
    visible = unfenced(message)
    if compiled.search(visible) is None:
        return False
    if not any(not is_doc_path(path) for path in paths):
        return False
    return _CAPTURE.search(visible) is None
