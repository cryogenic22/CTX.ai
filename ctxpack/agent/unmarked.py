"""Deterministic, verbatim capture from transcript instruction and hook events."""

from __future__ import annotations

import hashlib
import re
from typing import Callable, Iterable, Iterator

from ..core.redaction import redact
from ..core.tokens import normalize_newlines

SOURCES = ("hook_context", "instruction")
EVENT = "context_captured"
RedactCapture = Callable[[str], bool]
_PROVENANCE = ("source", "session", "event", "ts")

_LABEL = re.compile(r"([^\W]+(?:[-.][^\W]+)*(?: [^\W]+(?:[-.][^\W]+)*){0,5}): ")
_INSTRUCTION_ENVELOPE = re.compile(
    r"\s*<(user_instructions|developer_instructions)>(.*?)</\1>\s*",
    re.DOTALL,
)
_SENTENCE = re.compile(r"""(?<=[.!?])[^\S\n]+|(?<=[.!?]["'”’])[^\S\n]+""")
_INSTRUCTION = re.compile(
    r"\b(?:must|never|always|do not)\b|^\s*(?:[-*] +)?(?:keep|use)\b"
    r"|\d|\b\w+[_-]\w+\b"
    r"""|[/\\][^\s]|["`“][^"`”]+["`”]|(?<!\w)'[^']+'""",
    re.ASCII | re.IGNORECASE,
)
# Case-sensitive identifiers are checked independently of normative words.
_IDENTIFIER = re.compile(r"\b(?:[A-Z]{2,}|[a-z]+[A-Z]\w*)\b", re.ASCII)


def capture_lines(text: str, source: str, *,
                  is_marker: Callable[[str], object] | None = None
                  ) -> Iterator[tuple[int, str, str]]:
    """Yield (line index, exact span, label). A label owns the line's tail."""
    for index, line in enumerate(normalize_newlines(text).split("\n")):
        if not line.strip():
            continue
        start = 0
        for sep in (*_SENTENCE.finditer(line), None):
            label = _LABEL.match(line, start)
            if label and line[label.end():].strip():
                span = line[start:]
                if is_marker is None or not is_marker(span):
                    yield index, span, label[1]
                break
            end = sep.start() if sep else len(line)
            span = line[start:end]
            if span.strip() and (is_marker is None or not is_marker(span)) and (
                source == "hook_context" or _INSTRUCTION.search(span)
                or _IDENTIFIER.search(span)
            ):
                yield index, span, ""
            if sep:
                start = sep.end()


def event_inputs(row: dict) -> Iterator[tuple[str, str, str, str]]:
    """Read explicit hook fields and Codex instruction envelopes."""
    payload = row.get("payload")
    body = payload if isinstance(payload, dict) else row
    nested = body.get("hookSpecificOutput", row.get("hookSpecificOutput"))
    output = nested if isinstance(nested, dict) else {}
    ts = str(body.get("timestamp") or body.get("ts")
             or row.get("timestamp") or row.get("ts") or "")
    event = str(body.get("hook_event_name") or body.get("hookEventName")
                or output.get("hookEventName") or row.get("hook_event_name")
                or body.get("event") or body.get("type") or row.get("type") or "")
    context = body.get("additionalContext",
                       output.get("additionalContext", row.get("additionalContext")))
    if isinstance(context, str):
        yield "hook_context", context, event, ts
    kind = row.get("type")
    if kind in ("session_meta", "turn_context"):
        for key in ("instructions", "user_instructions", "developer_instructions",
                    "base_instructions"):
            value = body.get(key)
            if isinstance(value, dict):
                value = value.get("text")
            if isinstance(value, str):
                yield "instruction", value, kind, ts
    message = body.get("message", body)
    if not isinstance(message, dict):
        return
    role = message.get("role", body.get("type"))
    if role in ("system", "developer", "user"):
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                block["text"] for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            )
        if isinstance(content, str):
            if role == "user":
                if wrapped := _INSTRUCTION_ENVELOPE.fullmatch(content):
                    yield "instruction", wrapped[2], wrapped[1], ts
            else:
                yield "instruction", content, event, ts


def receipt(text: str, label: str, source: str, session: str, event: str, ts: str,
            callback: RedactCapture | None) -> dict:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    row = {"sha256": digest}
    if (callback is not None and callback(text)) or redact(text)[1]:
        return row
    return {**row, "source": source, "session": session, "event": event, "ts": ts,
            "label": label, "text": text}


def merge_rows(rows: Iterable[dict]) -> list[dict]:
    """Dedupe exact content. Hook evidence takes precedence across sessions."""
    rows = list(rows)
    redacted = {
        row["sha256"] for row in rows
        if set(row) == {"sha256"} and isinstance(row["sha256"], str)
    }
    groups: dict[str, dict] = {}
    for row in rows:
        text, label, digest = (row.get(key) for key in ("text", "label", "sha256"))
        if not isinstance(digest, str) or not isinstance(text, str) or not isinstance(label, str):
            continue
        if digest in redacted:
            continue
        provenance = row.get("provenance", [row])
        if not isinstance(provenance, list):
            continue
        valid_evidence = {
            tuple(item[key] for key in _PROVENANCE)
            for item in provenance
            if isinstance(item, dict) and item.get("source") in SOURCES
            and all(isinstance(item.get(key), str) for key in _PROVENANCE)
        }
        if not valid_evidence:
            continue
        group = groups.setdefault(digest, {
            "text": text, "label": label, "evidence": set(),
        })
        group["evidence"].update(valid_evidence)
    merged = []
    for digest, group in sorted(groups.items()):
        evidence = [
            dict(zip(_PROVENANCE, item))
            for item in sorted(group["evidence"], key=lambda item: (
                SOURCES.index(item[0]), item[1:]))
        ]
        merged.append({**evidence[0], "sha256": digest, "label": group["label"],
                       "text": group["text"], "provenance": evidence})
    return merged
