"""Markdown heading/list → entity extraction for domain knowledge.

Conservative parser: only detects entities from explicit heading patterns
and config alias maps. Extracts rules and warnings, and reports the lines
that have no place in either.
"""

from __future__ import annotations

import re
from typing import Optional

from .ir import IREntity, IRField, IRSource, IRWarning, Severity

# ── Heading patterns ──

_H1_RE = re.compile(r"^#\s+(.+)$")
_H2_RE = re.compile(r"^##\s+(.+)$")
_H3_RE = re.compile(r"^###\s+(.+)$")
_H4_RE = re.compile(r"^####\s+(.+)$")
_ENTITY_HEADING_RE = re.compile(
    r"^(?:Entity:\s*)?([A-Z][A-Z0-9_-]+)$", re.IGNORECASE
)
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+)$")
_BLOCKQUOTE_WARNING_RE = re.compile(
    r"^>\s+\*\*(?:Warning|WARN|Caution):\*\*\s*(.+)$", re.IGNORECASE
)
_FENCE_RE = re.compile(r"^(`{3,}(?=[^`]*$)|~{3,})(.*)$")
_LIST_MARKERS_RE = re.compile(r"^(?:(?:[-*+]|\d+[.)])\s+)+")


def extract_entities_from_md(
    text: str,
    *,
    filename: str = "",
    alias_map: Optional[dict[str, list[str]]] = None,
) -> tuple[list[IREntity], list[IRField], list[IRWarning]]:
    """Extract IREntities and standalone rules from Markdown text.

    Returns (entities, standalone_rules, warnings). The lines that found no
    place in either are named by one warning with ``in_pack=False``.
    """
    entities: list[IREntity] = []
    standalone_rules: list[IRField] = []
    warnings: list[IRWarning] = []
    left_out: list[int] = []  # numbers of the lines that were not kept

    # Build reverse alias map: alias → canonical name
    reverse_aliases: dict[str, str] = {}
    if alias_map:
        for canonical, aliases in alias_map.items():
            for alias in aliases:
                reverse_aliases[alias.lower()] = canonical.upper()

    lines = text.split("\n")
    current_entity: Optional[IREntity] = None
    current_field_key: Optional[str] = None
    fence = ""  # opening marker while inside a fenced code block
    fence_line = 0
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        lineno = i + 1

        # Fenced code: every line that is not blank is kept as written, never
        # read as a heading, a bullet or prose. A fence may open on the line
        # of a list item ("- ```sh"), but it never closes on one.
        m = _FENCE_RE.match(
            stripped if fence else _LIST_MARKERS_RE.sub("", stripped))
        if fence or m:
            if stripped:
                code = IRField(
                    key=current_field_key or "NOTES",
                    value=line.rstrip(),
                    raw_value=line.rstrip(),
                    source=IRSource(file=filename, line_start=lineno),
                    is_code=True,
                )
                if current_entity:
                    current_entity.fields.append(code)
                else:
                    standalone_rules.append(code)
            if m and not fence:
                fence, fence_line = m.group(1), lineno
            elif m and m.group(1).startswith(fence) and not m.group(2).strip():
                fence = ""
            i += 1
            continue

        # H1 heading → potential entity boundary
        m = _H1_RE.match(stripped)
        if m:
            heading_text = m.group(1).strip()
            entity_name = _resolve_entity_name(heading_text, reverse_aliases)
            if entity_name:
                if current_entity:
                    entities.append(current_entity)
                current_entity = IREntity(
                    name=entity_name,
                    sources=[IRSource(file=filename, line_start=lineno)],
                )
                current_field_key = None
            else:
                # Non-entity H1 — save current entity and start standalone
                if current_entity:
                    entities.append(current_entity)
                    current_entity = None
                current_field_key = _hyphenate(heading_text).upper()
            i += 1
            continue

        # H2 heading → entity boundary or field within entity
        m = _H2_RE.match(stripped)
        if m:
            heading_text = m.group(1).strip()
            entity_name = _resolve_entity_name(heading_text, reverse_aliases)
            if entity_name:
                if current_entity:
                    entities.append(current_entity)
                current_entity = IREntity(
                    name=entity_name,
                    sources=[IRSource(file=filename, line_start=lineno)],
                )
                current_field_key = None
            else:
                current_field_key = _hyphenate(heading_text).upper()
            i += 1
            continue

        # H3+ heading → field within current entity
        m = _H3_RE.match(stripped) or _H4_RE.match(stripped)
        if m:
            current_field_key = _hyphenate(m.group(1).strip()).upper()
            i += 1
            continue

        # Blockquote warning
        m = _BLOCKQUOTE_WARNING_RE.match(stripped)
        if m:
            warning_text = m.group(1).strip()
            entity_name = current_entity.name if current_entity else ""
            warnings.append(
                IRWarning(
                    entity=entity_name,
                    message=warning_text,
                    severity=Severity.WARNING,
                    source=IRSource(file=filename, line_start=lineno),
                )
            )
            i += 1
            continue

        # Bullet list items
        m = _BULLET_RE.match(stripped)
        if m:
            bullet_text = m.group(1).strip()
            compressed = _compress_prose(bullet_text)
            if current_entity:
                current_entity.fields.append(
                    IRField(
                        key=current_field_key or "NOTES",
                        value=compressed,
                        raw_value=bullet_text,
                        source=IRSource(file=filename, line_start=lineno),
                    )
                )
            elif current_field_key:
                standalone_rules.append(
                    IRField(
                        key=current_field_key,
                        value=compressed,
                        raw_value=bullet_text,
                        source=IRSource(file=filename, line_start=lineno),
                    )
                )
            else:
                left_out.append(lineno)
            i += 1
            continue

        # Prose paragraph (non-blank, non-heading, non-bullet)
        if stripped.startswith((">", "#")) or not current_field_key:
            # A block quote, a deeper heading or prose with no field to go in
            if any(ch.isalnum() for ch in stripped):
                left_out.append(lineno)
        elif stripped:
            compressed = _compress_prose(stripped)
            if current_entity:
                current_entity.fields.append(
                    IRField(
                        key=current_field_key,
                        value=compressed,
                        raw_value=stripped,
                        source=IRSource(file=filename, line_start=lineno),
                    )
                )
            else:
                standalone_rules.append(
                    IRField(
                        key=current_field_key,
                        value=compressed,
                        raw_value=stripped,
                        source=IRSource(file=filename, line_start=lineno),
                    )
                )

        i += 1

    if fence:
        warnings.append(
            IRWarning(
                entity=current_entity.name if current_entity else "",
                message=(f"{filename}: the code fence opened on line "
                         f"{fence_line} is never closed, so the rest of the "
                         f"file was read as code"),
                source=IRSource(file=filename, line_start=fence_line),
            )
        )

    if left_out:
        warnings.append(
            IRWarning(
                entity="",
                message=f"not in the pack: {filename} {_line_list(left_out)}",
                source=IRSource(file=filename, line_start=left_out[0]),
                in_pack=False,
            )
        )

    # Don't forget the last entity
    if current_entity:
        entities.append(current_entity)

    return entities, standalone_rules, warnings


def _line_list(numbers: list[int]) -> str:
    """``line 5`` or ``lines 5, 9-11`` for ascending line numbers."""
    runs: list[list[int]] = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    text = ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
    return f"{'line' if len(numbers) == 1 else 'lines'} {text}"


def _resolve_entity_name(
    heading: str, reverse_aliases: dict[str, str]
) -> Optional[str]:
    """Try to resolve a heading to a canonical entity name."""
    # Explicit "Entity: NAME" pattern
    m = re.match(r"^Entity:\s*(.+)$", heading, re.IGNORECASE)
    if m:
        return _canonicalize_name(m.group(1).strip())

    # All-caps or mostly-caps name
    clean = heading.strip()
    if re.match(r"^[A-Z][A-Z0-9_\s-]+$", clean):
        return _canonicalize_name(clean)

    # Check alias map
    if clean.lower() in reverse_aliases:
        return reverse_aliases[clean.lower()]

    return None


def _canonicalize_name(name: str) -> str:
    name = name.upper().replace("_", "-").replace(" ", "-")
    for prefix in ("ENTITY-", "ENTITY_"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def _hyphenate(text: str) -> str:
    return text.replace(" ", "-").replace("_", "-")


# ── Prose Compression ──

_FILLER_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been",
    "being", "have", "has", "had", "do", "does", "did", "will", "would",
    "this", "that", "these", "those", "it", "its",
    "for", "of", "in", "at", "on", "as", "through", "during",
    "very", "just", "also", "then", "so",
}
# Negation words ("no", "not", and contractions like "don't") must NEVER be
# stripped: removing them inverts rule semantics — "do not force-push" would
# compress to "force-push". The same holds for words that carry logic or
# exception ("but", "or", "and"), direction ("to", "from", "into", "by",
# "with"), quantity ("all", "any", "each", "every", "some") or modality
# ("may", "might", "should", "shall", "can", "could"): "everyone but
# contractors may deploy" must not become "everyone contractors deploy".
# Guarded by tests/test_negation_preservation.py.

# A word, where an inline code span counts as part of the word it touches.
_WORD_RE = re.compile(r"(?:(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)|\S)+")


def _compress_prose(text: str) -> str:
    """Strip filler words, preserving spaces for BPE efficiency.

    Keeps spaces between words instead of hyphenating — hyphens cause
    BPE tokenizers to fragment words, inflating token count by ~40%.

    Inline code spans are kept verbatim, and so is a word in capitals such
    as "IT", which may be a name. A capital "A" is the article when it
    starts a sentence, and a name anywhere else.
    """
    words = [m.group(0) for m in _WORD_RE.finditer(text)]
    kept = []
    for i, w in enumerate(words):
        bare = w.rstrip(".,;:!?")
        if bare.lower() not in _FILLER_WORDS or (bare.isupper() and (
            len(bare) > 1
            or (i > 0 and not words[i - 1].endswith((".", "!", "?")))
        )):
            kept.append(w)
    if not kept:
        return text
    return " ".join(kept)
