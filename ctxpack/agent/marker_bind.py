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
from dataclasses import dataclass, field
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

# Inline code is quoted material, not a statement. Blank it before a marker
# match, so that "state `Decision: ...` lines" is only a mention.
INLINE_CODE_RE = re.compile(r"`[^`]*`")

# ``Supersedes:`` and ``Retracted:``, in every form that a ``Decision:`` line
# may take. The transcript parser and verify both read them from here, so they
# accept the same lines. What follows the colon, a closing bold included, is
# the payload for withdrawal_targets.
_MARKS = r"(?:\*{1,3}|_{1,3})"
WITHDRAWAL_RE = re.compile(
    r"(?i)^" + MARKER_PREFIX + _MARKS + r"?(supersedes|retracted)"
    + _MARKS + r"?" + SCOPE_PAREN + r"\s*:"
)
# A target is a legacy 16-hex id OR an exact 64-hex id. 64 is tried first so a
# full exact id is captured whole; a 40-hex git sha or any other length stays
# unmatched (fail-closed: the conflict stays visible). Resolution against a
# mixed ledger is exact-literal, see ctxpack.agent.live_set. The id may stand
# in backticks, bold or italics.
_TARGET_RE = re.compile(
    r"\s*(?:" + _MARKS + r"\s+)?(?P<em>" + _MARKS + r")?[`']?"
    r"(?P<id>[0-9a-fA-F]{64}|[0-9a-fA-F]{16})"
    r"(?:\b[`']?(?:(?P=em))?|_{1,3}(?!\w))")
# Each id may have a short label: ``id1 (Redis), id2 (Memcached) - reason``. In
# "id1, id2 (still current), id3 - reason" the brackets are no label.
_JOIN = r"(?:and\s+also|and|plus|as\s+well\s+as)\s+"
_NEXT_TARGET_RE = re.compile(
    r"(?P<label>\s*\([^()]*\))?\s*(?:[,;&+/|]\s*)?(?:" + _JOIN + ")?"
    + _TARGET_RE.pattern)
# Only a dash, a colon, a full stop or the end of the line closes a list of ids.
# In "id1, id2 (still current) - reason" the second one may not be withdrawn.
_TARGETS_END_RE = re.compile(r"\s*" + _MARKS + r"?\s*(?=[—–:]|[-.](?!\w)|$)")
_LABELLED_END_RE = re.compile(
    r"\s*" + _MARKS + r"?\s*\([^()]*\)\s*(?=(?:[—–:]|-(?!\w))\W*\w)")
# An id further on that a list separator introduces, and a shortened id
# directly after the ones that were read.
_LATER_TARGET_RE = re.compile(
    r"(?:[,;|]|\s[&+/]\s|\b" + _JOIN + ")" + _TARGET_RE.pattern)
_SHOWN_ID = r"(?<![0-9A-Za-z])(?=[a-fA-F]*\d)[0-9a-fA-F]{7,}(?![0-9A-Za-z])"
# With a letter: "<id>, 1000000 rows were too many" shows a number.
_NEXT_SHORT_RE = re.compile(
    r"(?:\s*\([^()]*\))?\s*(?:[,;&+/|]\s*(?:" + _JOIN + ")?|" + _JOIN + ")[*_`']*"
    r"(?P<id>(?=\d*[a-fA-F])" + _SHOWN_ID + ")")
_OPENS_WITH_ID_RE = re.compile(r"[\s*_`'\"<]*" + _SHOWN_ID)
# The reason of a line whose id cannot be read, and an id after its start that
# is a further target, not part of the reason: "a1b2c3d4 - Redis, b2c3d4e5 - Memcached".
_REASON_START_RE = re.compile(r"\s[—–-]+\s|—|:\s")
_LISTED_ID_RE = re.compile(
    r"(?:[,;|]\s*(?:" + _JOIN + ")?|" + _JOIN + ")[*_`'\"<]*(" + _SHOWN_ID
    + r")[*_`'\">]*\s*(?:\([^()]*\)\s*)?[—–-]")
_BEFORE_REASON_RE = re.compile(r"^\s*(?:[—–\-:,]\s*)?")
# A payload that says there is nothing to withdraw, or that explains the marker.
_NO_TARGET_MEANT_RE = re.compile(r"""(?ix)
    $ | < | … | \.\.\.
    # "none - this is a new choice", but not "None-handling" or "none.py"
    | [\[{(]? (?:none|nothing|no|n/?a|tbd) [*_]*
      (?: \W*$ | \s+yet\b | \s*[—–:,;(] | \s*[-.](?!\w) )
    | none\s+of\b | not\s+(?:applicable|needed)\b
    | no\s+(?:(?:earlier|previous|prior|banked|old)\s+)+(?:decision|constraint|fact|choice)s?\b
    | nothing\s+(?:earlier|banked|recorded|in\s+the\s+ledger)\b
    # a placeholder: "[id]", "old_fact_id - reason"
    | [\[{(]? (?:(?:old|earlier)[ _-])? (?:fact[ _-]?)? ids?\d? \s* (?:[\]}),:—–-]|$)
    # "Supersedes: and Retracted: lines ...", "Supersedes: accepts ..."
    | (?:/|and\b|or\b) [\s*_`]* (?:supersedes|retracted)\b
    | (?:lines?|markers?)(?:,|\s+(?:is|are|go(?:es)?|must|may|can|should|needs?)\b)
    | (?:now\s+)? (?:accepts|takes|works|means|is)\b
    """)


def withdrawal_targets(payload: str) -> "tuple[list[str], str, list[str]]":
    """(ids, reason, ids that were named but not read) of a withdrawal line.

    ``id1, id2 - reason`` names two targets, and each gets the reason. With
    anything else after the last id, or with brackets after the second or a
    later id when not every id has them, only the first one counts, and the
    others are handed back. So is an id that follows a list separator later in
    the line."""
    match = _TARGET_RE.match(payload)
    if not match:
        return [], "", []
    ids, missed = [match["id"].lower()], []
    labels = []     # whether brackets follow each id but the last
    end = last = match.end()
    while more := _NEXT_TARGET_RE.match(payload, last):
        ids.append(more["id"].lower())
        last = more.end()
        labels.append(bool(more["label"]))
    if len(ids) > 1:
        if closed := (all(labels) and _LABELLED_END_RE.match(payload, last)
                      or not any(labels[1:]) and _TARGETS_END_RE.match(payload, last)):
            end = closed.end()
        else:
            ids, missed = ids[:1], ids[1:]
    if short := _NEXT_SHORT_RE.match(payload, last):
        missed.append(short["id"].lower())
    missed += [later["id"].lower() for later in
               _LATER_TARGET_RE.finditer(payload, match.end())]
    return (ids, _BEFORE_REASON_RE.sub("", payload[end:]),
            [token for token in dict.fromkeys(missed) if token not in ids])


def shown_ids(text: str) -> "list[str]":
    """Every full, shortened or overlong id in a text."""
    return [token.lower() for token in re.findall(_SHOWN_ID, text)]


def same_id(shown: str, token: str) -> bool:
    """Whether a shown id, shortened or overlong, can stand for ``token``."""
    return token.startswith(shown) or shown.startswith(token)


def words_of(text: str) -> "tuple[str, ...]":
    return tuple(re.findall(r"[^\W_]+", text.lower()))


def opens_with_id(text: str) -> bool:
    return bool(_OPENS_WITH_ID_RE.match(text))


@dataclass
class UnreadWithdrawals:
    """The withdrawal lines, and the further ids on them, that withdrew nothing.

    ``kind`` is the marker word. The decision above a line plays no part,
    because it may be said again in other words."""

    withdrawn: "set[str]" = field(default_factory=set)
    # (kind, the words after the ids) of each line that was read.
    _said: "set[tuple]" = field(default_factory=set)
    # (kind, line): what it names. A bare marker has the items of its list.
    _lines: "dict[tuple, list[str]]" = field(default_factory=dict)
    # (kind, the id that was read, another id that was not).
    _missed: "dict[tuple, None]" = field(default_factory=dict)

    def read(self, kind: str, payload: str, targets: "list[str]",
             reason: str, missed: "list[str]") -> None:
        """A line with a readable id. If it no longer shows an id that an
        earlier one missed, that id was only a mention."""
        self.withdrawn.update(targets)
        self._said.add((kind, words_of(reason)))
        shown = shown_ids(payload)
        for key in list(self._missed):
            if (key[0] == kind and key[1] in targets
                    and not any(same_id(key[2], i) for i in shown)):
                del self._missed[key]
        for token in missed:
            self._missed[kind, targets[0], token] = None

    def lost(self, kind: str, line: str, named: "list[str]") -> None:
        self._lines.setdefault((kind, line), []).extend(named)

    def _was_withdrawn(self, shown: str) -> bool:
        return any(same_id(shown, token) for token in self.withdrawn)

    def _settled(self, kind: str, text: str) -> bool:
        """Whether its ids were all withdrawn, or a line that was read gives
        the same words, before or after it. An id in its reason does not
        count, unless it is a further target."""
        start = _REASON_START_RE.search(text)
        ids = shown_ids(text[:start.start()] if start else text) or shown_ids(text)
        ids += [i.lower() for i in _LISTED_ID_RE.findall(text)]
        return (bool(ids) and all(map(self._was_withdrawn, ids))
                or (kind, words_of(text)) in self._said)

    def lines(self) -> "list[str]":
        return [line for (kind, line), named in self._lines.items()
                if not all(self._settled(kind, text) for text in named)]

    def ids(self) -> "list[str]":
        return list(dict.fromkeys(
            f"{token} on the line for {first}" for _kind, first, token in self._missed
            if not self._was_withdrawn(token)))


def names_a_target(payload: str) -> bool:
    """Whether a payload without a readable id still means a certain fact:
    a shortened id, or words. Documentation of the marker does not."""
    return bool(shown_ids(payload)) or not _NO_TARGET_MEANT_RE.match(
        payload.strip(" *_`'\""))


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
