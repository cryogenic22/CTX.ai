"""Transcript-format adapters: many agent CLIs, ONE canonical entry
shape, one extraction pipeline.

Every adapter normalizes its source format into Claude-Code-shaped
entry dicts (``type`` user/assistant, ``message.content`` blocks,
``timestamp``) so the whole downstream IR machinery — markers,
literals, incidents, constraints, sidechain verdicts — works
unchanged for every agent. New formats are new adapters (or a
declarative spec for the generic adapter), never new extraction code.

Built-ins (auto-detected):
- ``claude-code`` — Claude Code session JSONL, byte-identical
  passthrough of the historical filtering.
- ``codex`` — Codex CLI rollout JSONL (``session_meta`` /
  ``response_item`` / ``event_msg`` envelopes). Only the
  ``response_item`` stream is consumed: it is the model-visible
  canonical record; ``event_msg`` user/agent messages duplicate it
  and the rest is telemetry. Encrypted ``reasoning`` items are
  skipped. Disclosed v1 limits: tool errors are not banked as ERROR
  entities (Codex outputs carry no is_error flag) and role=user
  envelope blocks (``<user_instructions>`` etc.) are skipped by tag
  shape.
- ``cursor`` — Cursor transcripts in the shapes cursor.com/docs
  actually specifies. See ``CursorAdapter``. Headless files that are
  only Claude Code-compatible user/assistant objects stay on the
  claude-code adapter (same events).

Generic (explicit only, NEVER auto-detected — an unknown format must
fail loud, not be guessed at): ``GenericJSONLAdapter`` driven by a
small JSON spec mapping role/text/session-id/timestamp fields. This
is the no-hardcoding path for any other agent.

Detection is fail-loud: a transcript matching no known signature
raises TranscriptFormatError instead of silently parsing to an empty
corpus (the hollow-ledger failure class: the bracket blast-radius
bug and the Codex non-install decision are both incidents of it).

Zero runtime dependencies (stdlib only).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional, Union


class TranscriptFormatError(RuntimeError):
    """The transcript matches no known format — refuse loudly."""


@dataclass
class NormalizedTranscript:
    """Adapter output: canonical entries + identity hints."""

    entries: list = field(default_factory=list)
    sidechain_entries: list = field(default_factory=list)
    session_id: str = ""
    adapter: str = ""
    capture_inputs: list[tuple[str, str, str, str]] = field(default_factory=list)
    raw_lines: int = 0  # parseable JSONL objects seen (hollow guard)
    # SessionStart records (Claude Code only). ``None`` means
    # the adapter does not look, which is not the same as "looked and
    # found none" (absent is not zero). See _session_start_record.
    session_start_records: "Optional[list[list[str]]]" = None
    session_start_unparsed: int = 0
    last_assistant_ts: str = ""
    damaged_lines: int = 0  # lines skipped or repaired


_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_SURROGATE_ESCAPE_RE = re.compile(r"(?i)\\ud[89a-f]")


def _scrub(value: Any) -> Any:
    """``value`` with every lone surrogate replaced by U+FFFD. One left in
    a banked value cannot be written as UTF-8, so the whole checkpoint
    would fail, and fail again on every retry."""
    if isinstance(value, str):
        return _SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {_scrub(key): _scrub(item) for key, item in value.items()}
    return value


def iter_jsonl(path: str, damaged: "Optional[list[int]]" = None
               ) -> Iterator[dict]:
    """Yield each JSON object row. A line that is not one is skipped; a bad
    byte or a lone surrogate is replaced. Both append the line number to
    ``damaged``. An unparseable last line with no newline is a write in
    progress, not damage."""
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        for number, raw in enumerate(f, 1):
            line = raw.strip()
            if not line:
                continue
            clean = True
            try:
                d = json.loads(line)
            except (ValueError, RecursionError):
                d = None
                clean = not raw.endswith("\n")
            if isinstance(d, dict):
                if (_SURROGATE_RE.search(line)
                        or _SURROGATE_ESCAPE_RE.search(line)):
                    scrubbed = _scrub(d)
                    clean = scrubbed == d
                    d = scrubbed
                yield d
            elif d is not None or line == "null":
                clean = False
            if not clean and damaged is not None:
                damaged.append(number)


def read_jsonl(path: str) -> "list[dict]":
    return list(iter_jsonl(path))


def _repair_entry(entry: dict) -> bool:
    """Empty the parts of one canonical entry that have the wrong type, so
    one malformed row cannot stop the session banking. True if any did."""
    msg = entry.get("message")
    if not isinstance(msg, dict):
        if "message" in entry:
            entry["message"] = {}
        return msg is not None
    bad = False
    content = msg.get("content")
    for blk in content if isinstance(content, list) else []:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") == "text" and not isinstance(
                blk.get("text", ""), str):
            blk["text"] = ""
            bad = True
        if blk.get("type") == "tool_use":
            tool_input = blk.get("input") or {}
            if not isinstance(tool_input, dict):
                blk["input"] = {}
                bad = True
            elif isinstance(todos := tool_input.get("todos"), list):
                kept = [item for item in todos if isinstance(item, dict)]
                if len(kept) != len(todos):
                    tool_input["todos"] = kept
                    bad = True
    return bad


# ── Claude Code (passthrough — must stay byte-identical) ────────────


class ClaudeCodeAdapter:
    name = "claude-code"

    @staticmethod
    def sniff(d: dict) -> bool:
        # Real CC lines carry uuid/sessionId; minimal CC-shaped entries
        # (tests, synthetic benchmarks) carry type+message. Both count.
        if d.get("type") in ("user", "assistant") and "message" in d:
            return True
        return "sessionId" in d or "parentUuid" in d or "uuid" in d

    def normalize(self, rows: "list[dict]") -> NormalizedTranscript:
        out = NormalizedTranscript(adapter=self.name, raw_lines=len(rows))
        starts: "list[tuple[str, str, str]]" = []
        unparsed: "list[str]" = []
        for d in rows:
            if d.get("type") == "attachment" and not d.get("isSidechain"):
                found = _session_start_record(d)
                if found is not None:
                    if found[1]:
                        starts.append(found)
                    else:
                        unparsed.append(found[2])
                continue
            if d.get("type") not in ("user", "assistant"):
                continue
            if d.get("isMeta"):
                continue  # harness chatter (task-notifications) — never banked
            if d.get("isSidechain"):
                # Subagent/workflow turns are dropped from the main parse,
                # but a marker-led verdict in one is a load-bearing finding
                # the main thread never sees (feedback #5). Keep assistant
                # sidechains for the narrow verdict-only pass.
                if d.get("type") == "assistant":
                    out.sidechain_entries.append(d)
                continue
            out.entries.append(d)
            if not out.session_id:
                out.session_id = str(d.get("sessionId", ""))
            if d.get("type") == "assistant" and d.get("timestamp"):
                out.last_assistant_ts = str(d.get("timestamp"))
        # Records stamped with another session's id are not this
        # session's starts; a record with no id is kept.
        mine = ("", out.session_id)
        out.session_start_records = [
            [ts, sha] for ts, sha, sid in starts if sid in mine]
        out.session_start_unparsed = sum(1 for sid in unparsed if sid in mine)
        return out


def _session_start_record(d: dict) -> "Optional[tuple[str, str, str]]":
    """``(timestamp, sha256, session id)`` of a SessionStart ``hook_success``
    attachment, with an empty sha256 when its stdout carries no
    ``additionalContext`` string; ``None`` for any other row.

    Claude Code writes this row when a SessionStart hook's output reaches
    the session, and ``stdout`` holds the hook's JSON. The sha256 is over
    the same UTF-8 text the hook's receipt hashes, so the two can be paired
    without keeping the text. This is Claude Code's internal format and can
    change without notice: a reader may say only that the record was seen
    in the transcript, never that the model read it.
    """
    att = d.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "hook_success":
        return None
    if att.get("hookEvent") != "SessionStart":
        return None
    ts = str(d.get("timestamp") or "")
    sid = str(d.get("sessionId") or "")
    context = None
    try:
        payload = json.loads(str(att.get("stdout") or ""))
        if isinstance(payload, dict):
            spec = payload.get("hookSpecificOutput")
            if isinstance(spec, dict):
                context = spec.get("additionalContext")
    except (ValueError, RecursionError):
        context = None
    if not isinstance(context, str) or not ts:
        return ts, "", sid
    return ts, hashlib.sha256(_scrub(context).encode("utf-8")).hexdigest(), sid


# ── Codex CLI rollout ────────────────────────────────────────────────

_CODEX_TYPES = ("session_meta", "response_item", "event_msg",
                "turn_context", "world_state", "compacted")
# role=user envelope blocks Codex injects around the conversation
# (<user_instructions>, <permissions instructions>, <environment_context>)
_CODEX_ENVELOPE_RE = re.compile(r"\s*<[a-zA-Z_][a-zA-Z0-9_ -]*>")


class CodexAdapter:
    name = "codex"

    @staticmethod
    def sniff(d: dict) -> bool:
        return (d.get("type") in _CODEX_TYPES
                and isinstance(d.get("payload"), dict))

    def normalize(self, rows: "list[dict]", *, unmarked: bool = False
                  ) -> NormalizedTranscript:
        from .unmarked import is_agents_wrapper

        out = NormalizedTranscript(adapter=self.name, raw_lines=len(rows))
        cwd = ""
        for d in rows:
            ts = str(d.get("timestamp", ""))
            payload = d.get("payload")
            if not isinstance(payload, dict):
                continue
            if d.get("type") == "session_meta":
                # payload.id names THIS rollout; session_id is the parent
                # thread for subagent spawns — the file is the session.
                out.session_id = str(payload.get("id")
                                     or payload.get("session_id") or "")
                cwd = str(payload.get("cwd", ""))
                continue
            if d.get("type") != "response_item":
                continue  # event_msg duplicates/telemetry; turn_context etc.
            ptype = payload.get("type")
            if ptype == "message":
                role = payload.get("role")
                text = "\n".join(
                    str(blk.get("text", "")) for blk in
                    (payload.get("content") or [])
                    if isinstance(blk, dict)
                    and blk.get("type") in ("input_text", "output_text")
                )
                if not text.strip() or role not in ("user", "assistant"):
                    continue  # developer/system envelopes never bank
                if role == "user" and (_CODEX_ENVELOPE_RE.match(text)
                                       or (unmarked and is_agents_wrapper(text))):
                    continue  # instruction/environment wrapper, not the user
                out.entries.append({
                    "type": role, "timestamp": ts,
                    "message": {"content": [{"type": "text", "text": text.strip()}]},
                })
                if unmarked and role == "user":
                    out.entries[-1]["_raw_user_text"] = text
            elif ptype in ("function_call", "custom_tool_call"):
                raw_args = payload.get("arguments", payload.get("input", ""))
                try:
                    tool_input = _scrub(json.loads(raw_args)) if isinstance(
                        raw_args, str) else raw_args
                except (ValueError, RecursionError):
                    tool_input = None
                if not isinstance(tool_input, dict):
                    tool_input = {"input": str(raw_args)[:400]}
                out.entries.append({
                    "type": "assistant", "timestamp": ts,
                    "message": {"content": [{
                        "type": "tool_use",
                        "name": str(payload.get("name", "")),
                        "input": tool_input,
                    }]},
                })
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                raw_out = payload.get("output", "")
                if isinstance(raw_out, list):
                    raw_out = "\n".join(
                        str(blk.get("text", "")) for blk in raw_out
                        if isinstance(blk, dict))
                out.entries.append({
                    "type": "user", "timestamp": ts,
                    "message": {"content": [{
                        "type": "tool_result",
                        "content": str(raw_out)[:2000],
                    }]},
                })
            # reasoning: encrypted — nothing recoverable, skipped
        if cwd and out.entries:
            out.entries[0].setdefault("cwd", cwd)
        return out


# ── Cursor (documented shapes only) ─────────────────────────────────


def _stable_json(value: Any) -> str:
    """Deterministic JSON for a tool arg or result that is not a string."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def _cursor_tool_input(args: Any) -> dict:
    """``tool_call.args`` is documented as unknown. A dict passes through.
    Anything else is wrapped so the parser always sees an object."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        return {"input": args}
    if args is None:
        return {}
    return {"input": _stable_json(args)}


def _cursor_result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if result is None:
        return ""
    return _stable_json(result)


class CursorAdapter:
    """Normalize Cursor transcripts into Claude-Code-shaped entries.

    cursor.com/docs specifies two formats and does not publish a third
    on-disk line schema for the hook ``.jsonl`` file:

    - Headless CLI transcripts are Claude Code-compatible JSONL
      (CLI changelog, February 2026). User and assistant objects take
      the same path as ``ClaudeCodeAdapter``, including ``isMeta`` and
      ``isSidechain`` filtering.
    - SDK ``run.stream()`` events (TypeScript SDK, stream events):
      ``user`` / ``assistant`` messages, ``tool_call`` lifecycle events,
      plus telemetry the parser does not bank (``thinking``,
      ``turn-ended``, ``usage``, ``system``, ``status``, ``task``,
      ``request``). Interaction-update deltas are not assembled.

    A ``tool_call`` is documented as two emissions of one ``call_id``
    (start with ``args``, completion with ``result``). One ``tool_use``
    and at most one ``tool_result`` are emitted per ``call_id``.
    Assistant ``tool_use`` blocks are kept as well: the docs do not say
    ``ToolUseBlock.id`` equals ``tool_call.call_id``.
    """

    name = "cursor"

    @staticmethod
    def sniff(d: dict) -> bool:
        # Cursor-only signatures. User/assistant objects also match
        # ClaudeCodeAdapter, so they are not a cursor sniff: a file that
        # is only those objects stays claude-code.
        t = d.get("type")
        if t == "tool_call" and "call_id" in d and "name" in d and "status" in d:
            return True
        if t == "thinking" and "text" in d and "agent_id" in d:
            return True
        if t == "turn-ended":
            return True
        if (t == "usage" and "agent_id" in d
                and isinstance(d.get("usage"), dict)):
            return True
        return False

    def normalize(self, rows: "list[dict]") -> NormalizedTranscript:
        out = NormalizedTranscript(adapter=self.name, raw_lines=len(rows))
        emitted_use: set[str] = set()
        emitted_result: set[str] = set()
        for d in rows:
            if not out.session_id:
                sid = d.get("sessionId") or d.get("agent_id") or ""
                if sid:
                    out.session_id = str(sid)
            t = d.get("type")
            ts = str(d.get("timestamp") or d.get("at") or "")
            if t in ("user", "assistant") and "message" in d:
                if d.get("isMeta"):
                    continue
                if d.get("isSidechain"):
                    if t == "assistant":
                        out.sidechain_entries.append(d)
                    continue
                out.entries.append(d)
                continue
            if t != "tool_call":
                continue
            cid = str(d.get("call_id") or "")
            status = str(d.get("status") or "")
            if cid not in emitted_use:
                block: dict[str, Any] = {
                    "type": "tool_use",
                    "name": str(d.get("name") or ""),
                    "input": _cursor_tool_input(d.get("args")),
                }
                if cid:
                    block["id"] = cid
                    emitted_use.add(cid)
                out.entries.append({
                    "type": "assistant",
                    "timestamp": ts,
                    "message": {"content": [block]},
                })
            elif cid and d.get("args") not in (None, {}, "", []) and out.entries:
                # The start event is documented to carry args. If a later
                # row for the same call_id is the one that has them, fill
                # the empty input already emitted. Never replace a
                # non-empty input.
                filled = _cursor_tool_input(d.get("args"))
                if filled:
                    for entry in out.entries:
                        content = (entry.get("message") or {}).get("content")
                        if not isinstance(content, list):
                            continue
                        for blk in content:
                            if (isinstance(blk, dict)
                                    and blk.get("type") == "tool_use"
                                    and blk.get("id") == cid
                                    and not blk.get("input")):
                                blk["input"] = filled
            if (status in ("completed", "error") and "result" in d
                    and cid not in emitted_result):
                text = _cursor_result_text(d.get("result"))
                if not text:
                    continue
                if cid:
                    emitted_result.add(cid)
                result_block: dict[str, Any] = {
                    "type": "tool_result",
                    "content": text[:2000],
                }
                if status == "error":
                    result_block["is_error"] = True
                out.entries.append({
                    "type": "user",
                    "timestamp": ts,
                    "message": {"content": [result_block]},
                })
        return out


def _path_has_part(path: str, part: str) -> bool:
    return part in path.replace("\\", "/").split("/")


# ── Generic (spec-driven; explicit only, never sniffed) ─────────────


_GENERIC_REQUIRED = ("role_path", "user_values", "assistant_values",
                     "text_path")


def _dig(obj: Any, dotted: str) -> Any:
    """Resolve a dotted path (``payload.message.role``); list indices
    are numeric segments. Returns None on any miss."""
    cur = obj
    for seg in dotted.split("."):
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return None
    return cur


def _coerce_text(value: Any) -> str:
    """str → itself; list → joined strs / dicts' ``text`` fields."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(
                    item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


class GenericJSONLAdapter:
    """Field-map adapter for any role/text JSONL format. Built from a
    spec dict; used ONLY when the caller supplies the spec — unknown
    formats fail loud rather than being guessed at."""

    def __init__(self, spec: dict):
        missing = [k for k in _GENERIC_REQUIRED if not spec.get(k)]
        if missing:
            raise TranscriptFormatError(
                f"generic transcript spec is missing required keys: "
                f"{missing} (required: {list(_GENERIC_REQUIRED)})")
        self.spec = spec
        self.name = str(spec.get("name", "generic"))

    def normalize(self, rows: "list[dict]") -> NormalizedTranscript:
        out = NormalizedTranscript(adapter=self.name, raw_lines=len(rows))
        s = self.spec
        for d in rows:
            role = _dig(d, s["role_path"])
            if role in s["user_values"]:
                etype = "user"
            elif role in s["assistant_values"]:
                etype = "assistant"
            else:
                continue
            text = _coerce_text(_dig(d, s["text_path"])).strip()
            if not text:
                continue
            entry = {
                "type": etype,
                "timestamp": str(_dig(d, s["timestamp_path"]) or "")
                if s.get("timestamp_path") else "",
                "message": {"content": [{"type": "text", "text": text}]},
            }
            if not out.session_id and s.get("session_id_path"):
                out.session_id = str(_dig(d, s["session_id_path"]) or "")
            if not out.entries and s.get("cwd_path"):
                cwd = _dig(d, s["cwd_path"])
                if cwd:
                    entry["cwd"] = str(cwd)
            out.entries.append(entry)
        return out


def load_format_spec(path: str) -> GenericJSONLAdapter:
    try:
        with open(path, encoding="utf-8") as f:
            spec = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptFormatError(
            f"cannot load transcript format spec {path!r}: {exc}") from exc
    if not isinstance(spec, dict):
        raise TranscriptFormatError(
            f"transcript format spec {path!r} must be a JSON object")
    return GenericJSONLAdapter(spec)


# ── Detection + entry point ─────────────────────────────────────────

_BUILTIN_ADAPTERS: tuple[
    Union[ClaudeCodeAdapter, CodexAdapter, CursorAdapter], ...] = (
    ClaudeCodeAdapter(), CodexAdapter(), CursorAdapter())
_DETECT_SAMPLE = 100


def detect_adapter(rows: "list[dict]", *, path: str = ""):
    """Pick the built-in adapter whose signature dominates the sample.

    Fail-loud: no match raises TranscriptFormatError naming the file,
    the known formats, and the generic-spec escape hatch — a foreign
    transcript must never silently parse to an empty corpus."""
    sample = rows[:_DETECT_SAMPLE]
    if not sample:
        # empty file: historical behavior (empty CC parse) — the hollow
        # guard upstream decides whether that is acceptable
        return _BUILTIN_ADAPTERS[0]
    # Any documented cursor-only event selects the cursor adapter for
    # the whole file. User/assistant lines also sniff as claude-code, and
    # a count vote would drop a late tool_call when user lines dominate.
    if any(CursorAdapter.sniff(d) for d in rows):
        return CursorAdapter()
    # Headless transcripts are Claude Code-compatible JSONL. When the
    # path is the documented agent-transcripts tree, label them cursor.
    # The normalized events match ClaudeCodeAdapter.
    if (_path_has_part(path, "agent-transcripts")
            and any(ClaudeCodeAdapter.sniff(d) for d in sample)):
        return CursorAdapter()
    hits = {a.name: sum(1 for d in sample if a.sniff(d))
            for a in _BUILTIN_ADAPTERS}
    best = max(_BUILTIN_ADAPTERS, key=lambda a: hits[a.name])
    if hits[best.name] == 0:
        known = ", ".join(a.name for a in _BUILTIN_ADAPTERS)
        raise TranscriptFormatError(
            f"unrecognized transcript format{f' in {path}' if path else ''}: "
            f"none of the first {len(sample)} JSONL objects match a known "
            f"agent signature (known: {known}). For another agent's "
            f"format, supply a field-map spec via --format-spec (see "
            f"GenericJSONLAdapter in ctxpack/agent/transcript_adapters.py). "
            f"Refusing to parse — a wrong-format parse would bank an "
            f"empty, misleading ledger.")
    return best


def load_transcript(path: str, *,
                    format_spec: Optional[str] = None,
                    unmarked: bool = False,
                    ) -> NormalizedTranscript:
    """Read + normalize a transcript of ANY supported format into
    canonical Claude-Code-shaped entries (the single parser input)."""
    damaged: list[int] = []
    rows = list(iter_jsonl(path, damaged))
    if format_spec:
        adapter = load_format_spec(format_spec)
    else:
        adapter = detect_adapter(rows, path=path)
    out = (adapter.normalize(rows, unmarked=unmarked)
           if isinstance(adapter, CodexAdapter) else adapter.normalize(rows))
    out.damaged_lines = len(damaged) + sum(
        _repair_entry(entry) for entry in out.entries + out.sidechain_entries)
    if unmarked:
        from .unmarked import event_inputs
        out.capture_inputs = [item for row in rows for item in event_inputs(row)]
    return out
