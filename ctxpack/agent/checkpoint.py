"""Pack-on-compact checkpoint engine.

"Compaction is a commit, not a loss event": before Claude Code's summarizer
discards history, deterministically pack the session transcript into a
.ctx ledger plus a small prose gist that gets re-injected after compaction
(SessionStart) — Constraint Pinning, done without an LLM.

Artifacts written to <out_dir> (default .claude/ctx/):

- session-<sid>.ctx        the packed session ledger (L2). Waits as
                           session-<sid>.ctx.pending until its journal
                           row is written. The gist and this
                           session's rows in events.jsonl wait too
- session-<sid>-gist.md    ≤GIST_BPE_BUDGET prose gist (in-distribution:
                           plain markdown the model reads natively)
- latest-gist.md           copy of the most recent gist (SessionStart
                           fires for a NEW session id; what it needs is
                           the last session's memory)
- checkpoints.jsonl        append-only checkpoint journal (ts, session,
                           turns, entities, sha256 of the ledger)

Zero LLM calls, zero network. Same transcript → byte-identical ledger
(pass as_of / set CTXPACK_AS_OF to pin the header date).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from functools import partial
from typing import Iterable, Optional

from ..core import factid, rank, redaction
from ..core.packer.clock import pinned_as_of
from ..core.packer.compressor import compress
from ..core.packer.conflict import detect_conflicts
from ..core.packer.entity_resolver import resolve_entities
from ..core.serializer import serialize
from ..core.supersession_dag import edges_from_events
from ..core.tokens import chars_to_budget_tokens, count_budget
from .capture_config import CaptureConfig, load_capture_config
from .fact_order import FactOrder, said_times
from .fact_rename import renamed_facts
from .filelock import ledger_lock
from .journal_integrity import (
    JOURNAL, next_journal_link, recover_pending, set_aside, settle_views,
)
from .ledger import (
    PENDING_SUFFIX,
    STAGED,
    UnsafeSessionId,
    _replace_file,
    append_text,
    atomic_write_text,
    committed_events,
    committed_paths,
    ctx_path as ledger_ctx_path,
    event_row,
    gist_path as ledger_gist_path,
    iter_checkpoint_rows,
    journal_session_order,
    live_gist_stem,
    ledger_stem,
    session_ctx_name,
    matching_stems,
    pending_gist_text,
    read_ledger_text,
    read_session_document,
    stem_on_disk,
    rewrite_text,
    sync_directory,
    write_stem,
    _kind_of,
    _kv,
    _primary_value,
    _sections,
    _turn_of,
)
from .ledger_damage import report_damage, report_replaced
from .live_set import (
    STAKES,
    UNMARKED_TITLE,
    LiveSet,
    iter_fact_ids,
    ledger_live_set,
    live_set_from_records,
    named_targets,
    numbered,
    records_from_entities,
    render_live_preamble,
    resolve_supersedes_target,
    said_at,
    unmarked_note,
)
from .transcript_adapters import iter_jsonl
from .transcript_parser import ParsedTranscript, decision_marker, parse_transcript
from .unmarked import EVENT, RedactCapture

GIST_BPE_BUDGET = 2000

# Hollow-transcript guard: below this many parseable JSONL objects a
# transcript is plausibly a genuinely empty session (historical
# behavior: an empty parse writes an empty ledger); at or above it, a
# parse that normalized to nothing is a format/extraction failure and
# the checkpoint must refuse rather than shadow a good gist.
HOLLOW_MIN_RAW_LINES = 20


class HollowTranscriptError(RuntimeError):
    """A non-trivial transcript normalized to nothing — refusing to
    write. A hollow ledger is worse than no ledger: it LOOKS like
    memory (the bracket blast-radius incident: gist looked fine,
    177/193 entities silently swallowed). CLI callers surface this as
    a hard error; the hook path's fail-open guard turns it into a
    loud skip that leaves the previous good gist untouched."""


def _hollow_reason(parsed: ParsedTranscript) -> str:
    """Empty string when the parse is trustworthy; else why it isn't."""
    if parsed.raw_lines < HOLLOW_MIN_RAW_LINES:
        return ""
    if parsed.last_turn == 0:
        return (f"transcript has {parsed.raw_lines} JSONL objects but "
                f"the {parsed.adapter or 'detected'} adapter normalized "
                f"ZERO conversation entries")
    if not parsed.corpus.entities and parsed.stats.user_turns == 0:
        return (f"transcript has {parsed.raw_lines} JSONL objects and "
                f"{parsed.last_turn} entries but extraction produced "
                f"zero entities and zero user turns")
    return ""

# Gist section order: highest-stakes first, so budget trimming (which cuts
# from the end) drops tool runs before it ever touches constraints.
_GIST_KINDS = (
    ("CONSTRAINT", "Constraints (verbatim — do not violate)", "RULE"),
    ("DECISION", "Decisions", "DECISION"),
    ("FINDING", "Subagent verdicts", "FINDING"),
    ("LITERAL", "Exact identifiers (verbatim)", "VALUE"),
    ("FAILED-APPROACH", "Failed approaches (do not retry)", "NOTE"),
    # User sentences banked on wording alone. Unmarked assistant decisions
    # are only counted, in the header.
    ("UNMARKED", UNMARKED_TITLE, "RULE"),
    # RAW = the verbatim ctx-incident line — auditable as stated; stale/
    # wrong incidents double as a warning to the next session
    ("INCIDENT", "Memory incidents (ctx telemetry)", "RAW"),
    ("USER-REQUEST", "What was asked", "REQUEST"),
    ("TASK", "Tasks", "TASK"),
    ("ERROR", "Errors seen", "MESSAGE"),
    ("FILE", "Files changed", "PATH"),
)

# Cap the gist's literal list so a session that names hundreds of ids can't
# crowd out the prose sections; the full set stays in the ledger (ctx/recall).
_GIST_LITERAL_CAP = 40

# Unresolved lint conflicts shown in the gist (rest stay in the ledger)
_GIST_CONFLICT_CAP = 8


@dataclass
class CheckpointResult:
    """Receipt for one checkpoint.

    Field-report gap (OntoWiz 2026-07-25): an agent could not verify its
    own checkpoint and had to infer capture from turn-count growth. The
    receipt states what was covered (turns, of which new since this
    session's last checkpoint), what came out (entities, hashes) and
    whether the governance lint actually ran — so "did my work get
    banked?" is answered by the tool, not by inference.
    """

    session_id: str = ""
    ctx_path: str = ""
    gist_path: str = ""
    turns: int = 0
    turns_new: int = 0
    entities: int = 0
    conflicts: int = 0
    ledger_sha256: str = ""
    gist_sha256: str = ""
    gist_bpe: int = 0
    lint_status: str = ""
    lint_comparisons: int = 0
    lint_conflicts: int = 0
    archive: bool = False
    # Ledger lines this checkpoint could not read, with what to do about them.
    # First its own session file, if it was damaged and has been replaced.
    damage: tuple[str, ...] = ()


def _count_bpe(text: str) -> int:
    """Offline token estimate for stored-gist trimming.

    One counter on every machine: ``count_budget(..., "tokens")``.
    Optional tiktoken is never imported here, and a missing extra is
    not a different budget.
    """
    return count_budget(text, "tokens")


# Trimming runs under the ledger lock, so it must not render the gist once
# per dropped fact. ``_count_bpe`` depends only on the length of the text
# after CR/LF folding, and that length adds up exactly line by line: with
# its joining newline included, no line's CR can pair with another line's
# LF. So each step below knows the count the whole text would have had.
def _line_chars(line: str) -> int:
    """What ``line`` and the newline after it add to a budget count."""
    return count_budget(line + "\n", "chars")


def _trim_tail(lines: "list[str]", budget: int) -> str:
    """Drop lines from the end until the text fits or four are left."""
    keep = len(lines)
    before = sum(_line_chars(line) for line in lines)
    while keep > 4:
        before -= _line_chars(lines[keep - 1])
        # The last line has no newline after it.
        size = before + count_budget(lines[keep - 1], "chars")
        if chars_to_budget_tokens(size) <= budget:
            break
        keep -= 1
    return "\n".join(lines[:keep])


def _section_heading(title: str, total: int, shown: int) -> str:
    """``total`` is 0 for a section that does not report what it left out."""
    note = (f" (showing {shown} highest-rank of {total} "
            f"— full set in the ledger)") if shown < total else ""
    return f"## {title}{note}"


def _trim_ranked(header: "list[str]", sections: list, budget: int) -> str:
    """Drop the lowest-keyed rows of all sections until the text fits.

    ``sections`` holds ``(heading, rows)``: ``heading(count)`` is the line
    for that many rows and a row is ``(key, line)``. A tied key drops the
    earlier row. A section with no rows left loses its heading too. Keys
    never change, so one sort gives the order that taking the minimum again
    each time would. (:func:`_trim_tail`'s floor of four lines needs no
    check here: the header has three, and a row brings three more.)
    """
    left = [len(rows) for _, rows in sections]
    size = sum(_line_chars(line) for line in header)
    for heading, rows in sections:
        if rows:
            size += _line_chars("") + _line_chars(heading(len(rows)))
            size += sum(_line_chars(line) for _, line in rows)

    def too_long() -> bool:
        # Asked only while a row is left, so the last line is a row. Rows
        # end in ")", never in a CR, so the newline it lacks counts for one.
        return chars_to_budget_tokens(size - 1) > budget

    order = [(key, s, r) for s, (_, rows) in enumerate(sections)
             for r, (key, _line) in enumerate(rows)]
    if too_long():
        order.sort(key=lambda item: item[0])
    dropped = set()
    for _key, s, r in order:
        if not too_long():
            break
        heading, rows = sections[s]
        dropped.add((s, r))
        size -= _line_chars(rows[r][1]) + _line_chars(heading(left[s]))
        left[s] -= 1
        if left[s]:
            size += _line_chars(heading(left[s]))
        else:
            size -= _line_chars("")
    lines = list(header)
    for s, (heading, rows) in enumerate(sections):
        if left[s]:
            lines += ["", heading(left[s])]
            lines += [line for r, (_key, line) in enumerate(rows)
                      if (s, r) not in dropped]
    return "\n".join(lines)


# R1 (remediation of C1 Finding 1): the injected gist renders WHOLE facts
# and lets the existing whole-line budget eviction drop entire facts under
# pressure — it never truncates a fact mid-text. A character cap could sever
# a trailing negation, exception or condition ("...we must not merge"),
# which is a compression path banned by CLAUDE.md (never strip/reorder
# negations); the invariant is not constraint-only. Every fact line that a
# reader might need to recover via `why`/supersession carries its FACT-ID.
def _entity_line(prefix: str, e, primary_key: str) -> str:
    value = next((f.value for f in e.fields if f.key == primary_key),
                 e.fields[0].value if e.fields else "")
    turn = e.sources[0].turn if e.sources else "?"
    extra = ""
    if prefix == "FILE":
        edits = next((f.value for f in e.fields if f.key == "EDITS"), "")
        extra = f" ({edits} edits)" if edits else ""
    elif prefix == "TASK":
        status = next((f.value for f in e.fields if f.key == "STATUS"), "")
        extra = f" [{status}]" if status else ""
    elif prefix == "LITERAL":
        kind = next((f.value for f in e.fields if f.key == "KIND"), "")
        extra = f" [{kind}]" if kind else ""
    fid = next((f.value for f in e.fields if f.key == "FACT-ID"), "")
    tail = f" (turn {turn}, fact {fid})" if fid else f" (turn {turn})"
    return f"- {value}{extra}{tail}"


def _entity_rank(e, ranks: "dict[str, float]") -> float:
    fid = next((f.value for f in e.fields if f.key == "FACT-ID"), "")
    if fid in ranks:
        return ranks[fid]
    return rank.prior_for(e.name.rsplit("-", 1)[0])


def _evict_key(row_rank: float, unmarked: bool, lowest_binding: float):
    """Rank for eviction. An unmarked row goes before every binding row,
    whatever rank the constraint floor gave it.

    ``lowest_binding`` is taken once, over all rows before trimming. It
    cannot change while it matters: every unmarked row sorts before the
    lowest binding row, so no binding row is dropped until none is left.
    """
    if not unmarked:
        return row_rank, 1
    return min(row_rank, lowest_binding), 0


def _lowest(ranks: "Iterable[float]") -> float:
    return min(ranks, default=float("inf"))


def build_gist(parsed: ParsedTranscript,
               ranks: "Optional[dict[str, float]]" = None,
               conflicts: "Optional[list[dict]]" = None,
               lint_meta: "Optional[dict]" = None,
               done_milestones=(),
               prior_records=None,
               live: "Optional[LiveSet]" = None) -> str:
    """Render the session ledger as a compact markdown gist.

    Prose-first on purpose: models read markdown natively (.ctx notation is
    the storage format, not the injection format).

    Without ``ranks`` (rank/v0-static-priors) this is the legacy render:
    chronological sections, literals capped most-recent, budget trimming
    that drops lines from the lowest-stakes section up. With ``ranks``
    (the rank/v1 event fold) selection and trimming are salience-aware —
    the literal cap keeps the highest-rank identifiers and budget
    pressure evicts the GLOBALLY lowest-rank fact across all sections
    (kind priors and the constraint floor encode the stakes order) —
    while the render order inside a section stays chronological
    (facts still read in the order they happened).

    ``live`` is the live set of the whole ledger. Without it, one is built
    from ``parsed`` and ``prior_records``.
    """
    try:
        session = ledger_stem(parsed.session_id or "")
    except UnsafeSessionId:
        session = ""
    if live is None:
        live, _ids = _live_for_entities(
            parsed.corpus.entities, session=session,
            done_milestones=done_milestones, prior_records=prior_records)
    ents = _entities_for_gist(parsed.corpus.entities, live.live_ids)
    unmarked_ids = live.unmarked_ids
    unmarked = [e for e in ents
                if _field_value(e, "FACT-ID").lower() in unmarked_ids]
    unmarked_names = {e.name for e in unmarked}

    def _of_kind(prefix: str) -> list:
        if prefix == "UNMARKED":
            return [e for e in unmarked if e.name.startswith("CONSTRAINT")]
        return [e for e in ents if e.name.startswith(prefix)
                and e.name not in unmarked_names]

    header: list[str] = [
        f"# Session memory (session {session}, "
        f"{parsed.last_turn} turns)",
        "",
        "Deterministic ledger recovered from the session transcript. "
        "Full detail: `ctxpack hydrate` on the session .ctx, or grep the "
        "raw transcript.",
    ]

    # Unresolved lint conflicts render first and are never budget-evicted:
    # the governance signal is the one thing the next context must see
    unresolved = [c for c in (conflicts or []) if not c.get("resolved")]
    if unresolved:
        shown = unresolved[:_GIST_CONFLICT_CAP]
        header.append("")
        header.append("## Decision conflicts (UNRESOLVED — comply, or "
                      "restate with `Supersedes: <fact_id> — <reason>`)")
        for c in shown:
            # R3: never inject sliced operand text — a character cut can drop
            # a tail negation (the same partial-fact compression path R1
            # closed for ordinary rows). The two conflict classes render
            # differently because their operands differ. An ordinary
            # ledger-vs-ledger conflict has a real against FACT-ID, so both
            # operands are whole in the ledger and `ctxpack session why`
            # recovers each. A protected_subject conflict has NO against fact
            # (the subject is a repo-declared policy phrase in protected.json,
            # not a ledger fact); claiming `why <fact-id>` for it would point
            # the agent at an id that does not exist, so the whole protected
            # phrase is rendered inline and only the decision is recovered via
            # `why`. (The header only ever held a truncated operand copy, so a
            # pointer — or, for the protected side, the whole phrase — is the
            # honest render.)
            d_fid = c.get("decision_fact_id") or ""
            d_ref = f", fact {d_fid}" if d_fid else ""
            a_fid = c.get("against_fact_id") or ""
            if a_fid:
                weak = (", unmarked, not binding"
                        if c.get("against_unmarked") else "")
                header.append(
                    f"- turn {c['decision_turn']} decision{d_ref} conflicts "
                    f"with {c['case']} ({c['against_src']}, fact {a_fid}{weak}); "
                    f"recover each verbatim via `ctxpack session why "
                    f"<fact-id>`")
            else:
                # No against FACT-ID (protected subject): render the WHOLE
                # protected phrase (never sliced) and recover only the
                # decision via `why`. Never emit the generic "recover each
                # via why <fact-id>" — the missing side has no fact to recover.
                phrase = c.get("against") or ""
                recover = (
                    f"recover the decision via `ctxpack session why {d_fid}`"
                    if d_fid else "recover the decision from the ledger")
                header.append(
                    f"- turn {c['decision_turn']} decision{d_ref} conflicts "
                    f"with {c['case']} ({c['against_src']}): \"{phrase}\"; "
                    f"{recover}")
        if len(unresolved) > len(shown):
            header.append(f"- ... {len(unresolved) - len(shown)} more in "
                          f"the ledger (events.jsonl)")

    dropped = parsed.stats.supersedes_dropped
    if dropped:
        ids = ", ".join(dropped[:_GIST_CONFLICT_CAP])
        more = ", ..." if len(dropped) > _GIST_CONFLICT_CAP else ""
        header += ["", f"_{len(dropped)} `Supersedes:` target(s) NOT recorded "
                       f"({ids}{more}): each "
                       "line must come after its Decision or Constraint in "
                       "the same message. Restate each one._"]

    unread = parsed.stats.withdrawals_unread
    if unread:
        said = ", ".join(f"`{line[:100]}{'...' * (len(line) > 100)}`"
                         for line in unread[:_GIST_CONFLICT_CAP])
        more = ", ..." if len(unread) > _GIST_CONFLICT_CAP else ""
        header += ["", f"_{len(unread)} `Supersedes:` or `Retracted:` line(s) had "
                       "no full fact id directly after the colon "
                       f"({said}{more}). Such a line withdraws nothing. If the "
                       "fact is still current, state the line again with the "
                       "full id first, then a dash and the same words, a "
                       "`Supersedes:` line under its Decision:._"]

    missed = parsed.stats.withdrawn_ids_missed
    if missed:
        more = ", ..." if len(missed) > _GIST_CONFLICT_CAP else ""
        header += ["", f"_{len(missed)} further id(s) on `Supersedes:` or "
                       "`Retracted:` lines not read as a target "
                       f"({', '.join(missed[:_GIST_CONFLICT_CAP])}{more}). If that "
                       "fact is withdrawn too, give it a line of its own, a "
                       "`Supersedes:` line under its Decision:. If not, the line "
                       "said again without that id removes this note._"]

    cut = parsed.stats.number_cut
    if cut:
        header += ["", f"_{len(cut)} statement(s) may have lost a number "
                       f"({', '.join(cut)}): the text stops at `max.`, `min.`, "
                       "`approx.` or `no.` and a number came next. State each "
                       "one again on one line, without the abbreviation, with "
                       "a `Supersedes:` line._"]

    # Armed-vs-silent coverage. The lint is precision-first, so its normal
    # output is silence — and silence is ambiguous: it reads as "checked,
    # clean" when it may mean "nothing was in scope" or "the lint
    # crashed". Stating the denominator is the known-unknowns principle
    # applied to governance.
    if lint_meta is not None:
        if str(lint_meta.get("status") or "ok") != "ok":
            header += ["", "_Decision lint: FAILED — no conflict check ran "
                           "for this checkpoint._"]
        else:
            # Marginals only. An earlier version rendered "N comparisons
            # (D x C)", which was arithmetically false whenever the turn
            # gate excluded a pair or a protected subject was checked.
            gated = int(lint_meta.get("constraint_pairs_turn_gated") or 0)
            note = ""
            if lint_meta.get("truncated"):
                skipped = (int(lint_meta.get("decisions_in_scope") or 0)
                           - int(lint_meta.get("decisions_linted") or 0))
                note = f"; row cap reached, {skipped} decisions not examined"
            header += [
                "",
                f"_Decision lint armed: "
                f"{int(lint_meta.get('comparisons') or 0)} comparisons over "
                f"{int(lint_meta.get('decisions_linted') or 0)} decisions — "
                f"{int(lint_meta.get('constraint_comparisons') or 0)} "
                f"constraint pairs ({gated} turn-gated), "
                f"{int(lint_meta.get('protected_comparisons') or 0)} "
                f"protected-subject checks; "
                f"{len(unresolved)} unresolved{note}._"]

    preamble = render_live_preamble(live)
    if preamble:
        header.extend(preamble)

    note = unmarked_note(
        [e.name.rsplit("-", 1)[0] for e in unmarked], "in this session")
    if note:
        header += ["", note]

    if not ranks:
        lines = list(header)
        for prefix, title, primary_key in _GIST_KINDS:
            matched = _of_kind(prefix)
            if not matched:
                continue
            # Chronological: facts read in the order they happened
            matched.sort(key=lambda e: e.sources[0].turn if e.sources else 0)
            capped_note = ""
            if prefix == "LITERAL" and len(matched) > _GIST_LITERAL_CAP:
                # Signal the bound, never truncate silently: the full set
                # stays in the ledger (ctx/recall).
                capped_note = (f" (showing {_GIST_LITERAL_CAP} most-recent of "
                               f"{len(matched)} — full set in the ledger)")
                matched = matched[-_GIST_LITERAL_CAP:]
            lines.append("")
            lines.append(f"## {title}{capped_note}")
            for e in matched:
                lines.append(_entity_line(prefix, e, primary_key))
        # Trim from the end until within budget — the section order
        # guarantees constraints/decisions are the last to go.
        return _trim_tail(lines, GIST_BPE_BUDGET)

    # rank/v1 path — sections carry their entities so trimming can evict
    # by salience instead of by file position
    sections: list = []  # (heading, rows), see _trim_ranked
    lowest_binding = _lowest(
        _entity_rank(e, ranks)
        for prefix in ("CONSTRAINT", "DECISION") for e in _of_kind(prefix))
    for prefix, title, primary_key in _GIST_KINDS:
        matched = _of_kind(prefix)
        if not matched:
            continue
        matched.sort(key=lambda e: e.sources[0].turn if e.sources else 0)
        total = len(matched)
        if prefix == "LITERAL" and total > _GIST_LITERAL_CAP:
            keep = sorted(
                matched,
                key=lambda e: (-_entity_rank(e, ranks),
                               -(e.sources[0].turn if e.sources else 0),
                               e.name))[:_GIST_LITERAL_CAP]
            keep_ids = {id(e) for e in keep}
            matched = [e for e in matched if id(e) in keep_ids]
        # Evict lowest rank; ties evict the oldest fact first
        sections.append((
            partial(_section_heading, title,
                    total if prefix == "LITERAL" else 0),
            [((_evict_key(_entity_rank(e, ranks), prefix == "UNMARKED",
                          lowest_binding),
               e.sources[0].turn if e.sources else 0, e.name),
              _entity_line(prefix, e, primary_key)) for e in matched]))

    # Global lowest-rank eviction (not section-ordered): kind priors and
    # the constraint floor already encode the stakes order, and the fold
    # ranks a junk inferred decision BELOW a git_sha — dogfood evidence
    # (KP_SDLC ca35891c) showed section-ordered trimming evicting 23 real
    # identifiers while keeping six junk decision lines.
    return _trim_ranked(header, sections, GIST_BPE_BUDGET)


def _emit_events(out_dir: str, parsed: ParsedTranscript, corpus,
                 sha: str, previous: str, lint_rows=None) -> int:
    """Stage this session's event rows in events.jsonl.

    The rows wait beside the session's older block, marked with the link of
    the journal row that will commit them. ``settle_views`` then gives the
    view described here.

    Spec v1.1 §5: the transcript is the single event source and
    events.jsonl is a materialized view of it — so the session's block
    is REGENERATED from the current parse and replaces its previous
    block in place (a session's first checkpoint appends its block at
    the end). The final file is cadence-independent: ten debounced
    stop-hook checkpoints and one single-shot checkpoint materialize
    byte-identical views, and deleting the file and re-running one
    checkpoint per transcript (journal order) reproduces it exactly.
    Rows carry the checkpoint sha they were last materialized at —
    turn provenance, not the checkpoint field, is the stable anchor.
    """
    events_path = os.path.join(out_dir, "events.jsonl")
    sid = parsed.session_id

    def _field(entity, key: str) -> str:
        return next((f.value for f in entity.fields if f.key == key), "")

    rows: list = []
    # cwd is transcript-derived (never env), so rank folds can exclude
    # eval-harness workspaces while events.jsonl stays rebuildable.
    cwd = parsed.stats.cwd

    def ev(event_type: str, fact_id=None, turn=None, **detail) -> None:
        rows.append({"schema": factid.EVENTS_SCHEMA, "session": sid,
                     "checkpoint": sha[:12], "cwd": cwd, "event": event_type,
                     "fact_id": fact_id, "turn": turn, "detail": detail})

    seen: set = set()  # one fact_asserted per fact_id within the block
    for entity in corpus.entities:
        fid = _field(entity, "FACT-ID")
        if not fid:
            continue
        turn = entity.sources[0].turn if entity.sources else None
        marker_provenance = parsed.marker_provenance.get(entity.name, {})
        if entity.name.startswith("RETRACT-"):
            retracted_id = _field(entity, "RETRACTS-FACT-ID")
            if retracted_id:
                ev("fact_retracted", fact_id=retracted_id, turn=turn,
                   reason=_field(entity, "REASON")[:200],
                   **({"provenance": marker_provenance} if marker_provenance else {}))
            amb = _field(entity, "ID-AMBIGUOUS")
            if amb:
                token, _, rest = amb.partition("\t")
                ev("fact_supersede_ambiguous", fact_id=token or None,
                   turn=turn, matches=rest)
            continue
        if entity.name.startswith("INCIDENT-"):
            linked = _field(entity, "LINKED-FACT-ID") or None
            ev("incident", fact_id=linked, turn=turn,
               incident_id=fid, type=_field(entity, "TYPE"),
               parse_ok=_field(entity, "PARSE-OK"),
               **({"provenance": marker_provenance} if marker_provenance else {}))
            continue
        if fid in seen:
            continue
        seen.add(fid)
        # rsplit: keep the full kind ("FAILED-APPROACH", "USER-REQUEST") —
        # rows from before 2026-07-05 carry the first-segment truncation,
        # which rank folds normalize on read
        kind = entity.name.rsplit("-", 1)[0]
        detail = {"kind": kind, "basis": _field(entity, "BASIS")}
        if marker_provenance:
            detail["provenance"] = marker_provenance
        if kind == "DECISION":
            # which marker word fired — the canonical "Decision:" is a
            # stronger commitment than verdict/conclusion/confirmed, and
            # rank folds weigh them differently (ctxpack.core.rank)
            marker = decision_marker(_field(entity, "DECISION"))
            if marker:
                detail["marker"] = marker
        elif kind == "LITERAL":
            literal_kind = _field(entity, "KIND")
            if literal_kind:
                detail["literal_kind"] = literal_kind
        ev("fact_asserted", fact_id=fid, turn=turn, **detail)
        for f in entity.fields:
            if f.key.startswith("SUPERSEDED-"):
                ev("supersession", fact_id=fid, turn=turn,
                   key=f.key[len("SUPERSEDED-"):], chain=str(f.value)[:300])
        # Declared decision override (Supersedes: <fact_id> — reason):
        # a fact-level supersession event — rank folds demote the target
        get = partial(_field, entity)
        suffixes = numbered(get, "SUPERSEDES-FACT-ID")
        for suffix in suffixes:
            ev("fact_superseded", fact_id=get(f"SUPERSEDES-FACT-ID{suffix}"),
               turn=(int(get(f"SUPERSEDES-TURN{suffix}"))
                     if len(suffixes) > 1 else turn),
               by=fid, reason=get(f"SUPERSEDES-REASON{suffix}")[:200])
        for suffix in numbered(get, "ID-AMBIGUOUS"):
            token, _, rest = get(f"ID-AMBIGUOUS{suffix}").partition("\t")
            ev("fact_supersede_ambiguous", fact_id=token or None,
               turn=turn, matches=rest)

    for row in (lint_rows or []):
        ev("conflict", fact_id=row["decision_fact_id"],
           turn=row["decision_turn"], case=row["case"],
           against_fact_id=row["against_fact_id"],
           against_src=row["against_src"], phrase=row["phrase"],
           resolved=row["resolved"],
           # which later fact cleared the row; absent on every other row
           **({"lifecycle": row["lifecycle"][:200]}
              if row.get("lifecycle") else {}))

    for context in parsed.captured_context:
        ev(EVENT, **context)

    ev("retrieval", ledger_reads=parsed.stats.ledger_reads,
       transcript_greps=parsed.stats.transcript_greps)

    def _merge(current: str) -> str:
        lines = [raw for raw in current.split("\n") if raw.strip()]
        at = next((i for i, raw in enumerate(lines)
                   if event_row(raw).get("session") == sid), len(lines))
        lines[at:at] = [json.dumps({**row, STAGED: previous}) for row in rows]
        return "".join(raw + "\n" for raw in lines)

    rewrite_text(events_path, _merge)
    return len(rows)


def _literal_fidelity(corpus, ledger_text: str) -> "tuple[float, int, int]":
    """(fidelity, extracted, recovered) — the fraction of parser-extracted
    literal VALUES recoverable verbatim by RE-PARSING the serialized
    ledger (feedback #7, the identifier-fidelity-across-fold signal).

    1.0 = the compress→serialize→parse fold is lossless for ids. Unlike
    raw_fallback_rate (recall), this catches the read path silently
    corrupting/dropping an id — e.g. the bracket blast-radius class, where
    the gist looked fine but 177/193 entities vanished on parse-back.
    Fail-safe: any error scores 0.0 (a visible dip, never a hidden pass)."""
    extracted = {
        next((f.value for f in e.fields if f.key == "VALUE"), "")
        for e in corpus.entities if e.name.startswith("LITERAL")}
    extracted.discard("")
    if not extracted:
        return 1.0, 0, 0
    try:
        from ..core.parser import parse
        reparsed = parse(ledger_text, level=2)
        recovered = {_kv(s, "VALUE") for s in _sections(reparsed)
                     if _kind_of(s) == "LITERAL"}
        recovered.discard("")
    except Exception:  # noqa: BLE001 — a fidelity probe must never break a checkpoint
        return 0.0, len(extracted), 0
    hit = len(extracted & recovered)
    return round(hit / len(extracted), 4), len(extracted), len(recovered)


def _prior_fact_ids(out_dir: str) -> list[str]:
    """Fact ids already on disk, sorted by filename then appearance."""
    found: list[str] = []
    paths = committed_paths(out_dir)
    for stem in sorted(paths, key=session_ctx_name):
        try:
            found.extend(iter_fact_ids(read_ledger_text(paths[stem])))
        except (OSError, UnicodeError):
            continue
    return found


def _field_value(entity, key: str) -> str:
    want = key.upper()
    for field in entity.fields:
        if str(field.key).upper() == want:
            return str(field.value or "")
    return ""


def _set_field(entity, key: str, value: str) -> None:
    from ..core.packer.ir import IRField
    want = key.upper()
    for field in entity.fields:
        if str(field.key).upper() == want:
            field.value = value
            field.raw_value = value
            return
    source = entity.sources[0] if entity.sources else None
    entity.fields.append(IRField(
        key=want, value=value, raw_value=value, source=source, salience=2.0))


def _drop_field(entity, key: str) -> None:
    want = key.upper()
    entity.fields = [f for f in entity.fields if str(f.key).upper() != want]


def _renumber(entity, keys, number: int) -> None:
    """Give the fields of one Supersedes target its number."""
    for field in entity.fields:
        if field.key in keys:
            stem = re.sub(r"-\d+$", "", field.key)
            field.key = stem if number == 1 else f"{stem}-{number}"


def _apply_id_resolution(entities, extra_ids) -> None:
    """Exact-literal Supersedes/Retracted resolution against known ids.

    An ambiguous mixed-ledger match clears the edge and stamps
    ``ID-AMBIGUOUS`` so the gist can flag it. A well-formed unmatched
    id is kept: the target may live in a ledger this pass did not see. The
    targets that stay are numbered without a gap.
    """
    known: set[str] = set()
    for item in extra_ids:
        text = str(item or "").strip().lower()
        if text:
            known.add(text)
    for entity in entities:
        fid = _field_value(entity, "FACT-ID").lower()
        if fid:
            known.add(fid)
    for entity in entities:
        get = partial(_field_value, entity)
        suffixes = numbered(get, "SUPERSEDES-FACT-ID")
        kept = 0
        for src_key, companions in (
            *((f"SUPERSEDES-FACT-ID{suffix}",
               [f"SUPERSEDES-REASON{suffix}",
                *([f"SUPERSEDES-TURN{suffix}"] if len(suffixes) > 1 else [])])
              for suffix in suffixes),
            ("RETRACTS-FACT-ID", []),
        ):
            raw = get(src_key)
            if not raw:
                continue
            result = resolve_supersedes_target(raw, known)
            status = result["status"]
            if status in ("ambiguous", "invalid"):
                for key in (src_key, *companions):
                    _drop_field(entity, key)
                if status == "ambiguous":
                    matches = ",".join(result["matches"])
                    held = len(numbered(get, "ID-AMBIGUOUS"))
                    _set_field(entity, "ID-AMBIGUOUS" + (
                        f"-{held + 1}" if held else ""),
                        f"{result['token']}\t{matches}")
                continue
            if raw != result["token"]:
                _set_field(entity, src_key, result["token"])
            if companions:
                kept += 1
                _renumber(entity, (src_key, *companions), kept)


_LIVE_KINDS = frozenset({"DECISION", "CONSTRAINT", "FAILED-APPROACH"})


def _live_for_entities(entities, *, session: str = "",
                       done_milestones=(),
                       prior_records=None) -> "tuple[LiveSet, frozenset[str]]":
    records = list(prior_records or [])
    records.extend(records_from_entities(entities, session=session))
    live = live_set_from_records(records, done_milestones=done_milestones)
    return live, frozenset(fact.fact_id for fact in live.facts)


def _ledger_records(out_dir: str, skip_sid: str = "") -> list:
    """Section records from on-disk session ledgers, journal order.

    ``skip_sid`` is the session whose in-memory entities are authoritative
    (its .ctx was just rewritten and must not be counted twice). A ledger
    that does not parse is reported and skipped; the rest stay readable.
    """
    skip = skip_sid or ""
    # Journal order, then any file the journal does not mention.
    ordered = [s for s in journal_session_order(out_dir) if s != skip]
    paths = committed_paths(out_dir)
    for sid in paths:
        if sid != skip and sid not in ordered:
            ordered.append(sid)
    records: list[dict] = []
    for sid in ordered:
        records.extend(_file_records(
            paths.get(sid) or ledger_ctx_path(out_dir, sid), sid))
    return records


def _file_records(path: str, sid: str) -> list:
    """Section records of one session file. One that does not parse has none."""
    doc, diag = read_session_document(path)
    if diag is not None or doc is None:
        return []
    records: list[dict] = []
    for section in _sections(doc):
        kind = _kind_of(section)
        records.append({
            "fact_id": (_kv(section, "FACT-ID") or "").lower(),
            "kind": kind,
            "text": _primary_value(section),
            "turn": _turn_of(section),
            "session": sid,
            "basis": _kv(section, "BASIS"),
            "supersedes": (_kv(section, "SUPERSEDES-FACT-ID") or "").lower(),
            "supersedes_reason": _kv(section, "SUPERSEDES-REASON"),
            "retracts": (_kv(section, "RETRACTS-FACT-ID") or "").lower(),
            "retract_reason": _kv(section, "REASON") if kind == "RETRACT" else "",
            "ambiguous": _kv(section, "ID-AMBIGUOUS"),
            "scope": _kv(section, "SCOPE"),
            "linked": (_kv(section, "LINKED-FACT-ID") or "").lower(),
            **said_at(partial(_kv, section)),
        })
    return records


def _renamed(out_dir: str, sid: str, parsed: ParsedTranscript) -> list:
    """What this checkpoint calls by another id than the text it replaces (see
    ``fact_rename``). Empty when every old id is still there."""
    from .conflict_lint import _as_recorded

    path = committed_paths(out_dir).get(sid, "")
    own = records_from_entities(parsed.corpus.entities, session=sid)
    kept = {"", *(row["fact_id"] for row in own)}
    row = next((row for row in reversed(list(iter_checkpoint_rows(out_dir)))
                if row.get("session") == parsed.session_id), None)
    held = _file_records(path, sid) if path else []
    sure = bool(held) and row is not None and _as_recorded(path, row.get("sha256"))
    stated = {old["fact_id"] for old in held}
    if sure and stated <= kept:
        return []
    order = FactOrder(out_dir)
    # Without the text that the last checkpoint wrote, what outlasts it names
    # the old ids. This checkpoint is about to replace those event rows.
    lost = {} if sure else order.outlasting(sid, STAKES)
    if stated.union(lost) <= kept:
        return []
    # A statement after the last turn is not read differently. It is gone.
    before = [old for old in held if old["turn"] < parsed.last_turn]
    lost = {fid: turn for fid, turn in lost.items() if turn < parsed.last_turn}
    named = {target for old in [*_ledger_records(out_dir, skip_sid=sid), *held, *own]
             for target in named_targets(old)}
    named |= {str(row.get("fact_id")) for row in order.events()
              if row.get("event") in ("fact_superseded", "fact_retracted")}
    # A line that names an older id names what that is now, too.
    named |= {fid for old, (_sure, ids) in order.names(sid).items()
              if old in named for fid in ids}
    return renamed_facts(before, own, STAKES, named, sure=sure, lost=lost)


def _date_restated(parsed: ParsedTranscript, order: FactOrder, sid: str) -> None:
    """RESTATED-TURN for a fact that this session withdrew by an older id and
    then stated again. The parser knows only the ids of its own version."""
    by_id = {_field_value(entity, "FACT-ID"): entity
             for entity in parsed.corpus.entities}
    for (target, _by), (withdrawn, _ts) in sorted(parsed.withdrew.items()):
        for fid, sessions in order.renamed(target)[0].items():
            turn = parsed.said.get(fid, (0, ""))[0]
            if sid in sessions and fid in by_id and turn > withdrawn:
                _set_field(by_id[fid], "RESTATED-TURN", str(turn))


def _entities_for_gist(entities, live_ids: frozenset) -> list:
    """Drop superseded, retracted, and stale stakes facts. Other kinds stay."""
    kept = []
    for entity in entities:
        kind = entity.name.rsplit("-", 1)[0]
        if kind not in _LIVE_KINDS:
            kept.append(entity)
            continue
        fid = _field_value(entity, "FACT-ID").lower()
        if not fid or fid in live_ids:
            kept.append(entity)
    return kept


def run_checkpoint(
    transcript_path: str,
    out_dir: str = ".claude/ctx",
    *,
    as_of: Optional[str] = None,
    format_spec: Optional[str] = None,
    archive: bool = False,
    capture: Optional[CaptureConfig] = None,
    hook_events: Iterable[dict] = (),
    redact_capture: RedactCapture | None = None,
) -> CheckpointResult:
    """Pack a session transcript into the ledger + gist artifacts.

    Pass the session's full hook event history in ``hook_events`` when the
    transcript omits it. ``redact_capture(text)`` can return true to retain
    only a SHA-256 receipt for an opted-in span.

    Idempotent: re-parses the full transcript every time (the transcript is
    L0 and never deleted; a full deterministic re-pack is cheaper than
    incremental-merge correctness risk at session scale).

    ``archive=True`` (backfill of a PAST session): the session's own
    artifacts (.ctx, gist, events block, journal row) are written as
    usual, but the session must not masquerade as the live one —
    latest-gist.md is left untouched, the journal row is flagged
    ``archive``, and the project rollup keeps excluding the CURRENT
    latest live session rather than the backfilled one.

    Raises TranscriptFormatError (unrecognized format) or
    HollowTranscriptError (non-trivial transcript normalized to
    nothing) BEFORE any artifact is written — a failing parse never
    overwrites a good ledger. The hook path's fail-open guard converts
    both into a loud no-op.
    """
    import time
    t0 = time.perf_counter()

    if capture is None:
        capture = load_capture_config(os.getcwd())
    parse = partial(_parse_for_checkpoint, transcript_path,
                    format_spec=format_spec, capture=capture,
                    # Kept, because a second parse must see them again
                    hook_events=tuple(hook_events),
                    redact_capture=redact_capture)
    parsed = parse()
    os.makedirs(out_dir, exist_ok=True)
    with ledger_lock(out_dir):
        # The parse above ran without the lock. If another checkpoint of
        # this session has banked more turns since, the transcript has
        # probably grown, so read it again. One that really was rewound
        # still has fewer turns and is written as it stands.
        if _last_checkpoint_turns(
                out_dir, parsed.session_id) > parsed.last_turn:
            parsed = parse()
        return _write_checkpoint(parsed, out_dir, capture, as_of, archive, t0)


def _parse_for_checkpoint(transcript_path: str, **options) -> ParsedTranscript:
    """Parse, and refuse what must never replace a ledger."""
    parsed = parse_transcript(transcript_path, **options)
    hollow = _hollow_reason(parsed)
    if hollow and not parsed.captured_context:
        raise HollowTranscriptError(
            f"refusing to checkpoint {transcript_path}: {hollow}. "
            f"Nothing was written; any previous ledger is untouched. "
            f"If this transcript is from another agent, pass a "
            f"--format-spec field map (adapter detected: "
            f"{parsed.adapter or 'none'}).")
    try:
        ledger_stem(parsed.session_id or "")
    except UnsafeSessionId as exc:
        raise UnsafeSessionId(
            f"refusing to checkpoint {transcript_path}: {exc}") from exc
    return parsed


def _write_checkpoint(
    parsed: ParsedTranscript, out_dir: str, capture: CaptureConfig,
    as_of: str | None, archive: bool, t0: float,
) -> CheckpointResult:
    import time

    recover_pending(out_dir)
    separator, previous = next_journal_link(out_dir)
    settle_views(out_dir)
    corpus = parsed.corpus

    # A pinned date (--as-of or CTXPACK_AS_OF) makes the journal row
    # reproducible too: ts from the transcript, no latency. Read before
    # the unmarked branch below fills as_of in on its own.
    pin = pinned_as_of(as_of)
    pinned = pin is not None
    resolve_entities(corpus, supersede_by_recency=True)
    _apply_id_resolution(corpus.entities, _prior_fact_ids(out_dir))
    sid = write_stem(out_dir, parsed.session_id or "")
    renamed = _renamed(out_dir, sid, parsed)
    order = FactOrder(out_dir, read=committed_paths(out_dir), session=sid,
                      renamed=renamed)
    _date_restated(parsed, order, sid)
    conflicts = detect_conflicts(corpus)
    corpus.warnings.extend(conflicts)
    if capture.unmarked and as_of is None:
        from datetime import date
        try:
            as_of = date.fromisoformat(parsed.context_timestamp[:10]).isoformat()
        except ValueError:
            as_of = "1970-01-01"
    doc = compress(corpus, as_of=as_of)
    ledger_text = serialize(doc)

    # Read BEFORE this run's journal row is appended: turns already
    # covered by an earlier checkpoint of this same session.
    prev_turns = _last_checkpoint_turns(out_dir, parsed.session_id)

    ctx_path = ledger_ctx_path(out_dir, sid)
    # The journal row below is the commit point. Until it is written the
    # .ctx keeps the text its last row names, so a crash at any line here
    # leaves a ledger that still verifies; recover_pending finishes or sets
    # aside the pending file. The event rows and the gist wait the same way
    # and settle_views finishes or drops them.
    pending_path = ctx_path + PENDING_SUFFIX
    # Damage in this .ctx goes with the text it is in, so name it first.
    replaced = report_replaced(out_dir, ctx_path, parsed.session_id or "")
    # Only committed text beside an edited .ctx can still be here. Keep it.
    set_aside(pending_path)
    atomic_write_text(pending_path, ledger_text)

    sha = hashlib.sha256(ledger_text.encode("utf-8")).hexdigest()

    # Decision-conflict lint (drift governance): deterministic, precision-
    # first, and fail-open — a lint crash must never break a checkpoint
    # hook. lint_status distinguishes "clean" from "crashed": without it,
    # a swallowed exception journals the same zeros as a genuinely clean
    # run and the governance signal can die silently.
    lint_meta: dict = {}
    lint_status, lint_error = "ok", ""
    try:
        from .conflict_lint import lint_decisions
        lint_rows = lint_decisions(corpus.entities, out_dir,
                                   parsed.session_id, meta=lint_meta,
                                   renamed=renamed)
    except Exception as exc:  # noqa: BLE001
        lint_rows = []
        lint_status = "error"
        # TM-14 (Finding 1, 2026-08-23): checkpoints.jsonl is a journal
        # no scanner reads — a lint crash persists the stable status
        # plus the shared bounded category ONLY, never message text or
        # a class name a caller can mint. The gist renders "Decision
        # lint: FAILED"; fail-open stands.
        from ..core.errors import classify_exception
        lint_error = classify_exception(exc)

    _emit_events(out_dir, parsed, corpus, sha, previous, lint_rows=lint_rows)

    # rank = fold(events, policy), spec v1.1 §6 — folded AFTER this
    # checkpoint's events land so the gist sees its own session's facts.
    # project_root is the transcript's cwd (never env): rows from other
    # workspaces (benchmark harnesses) are excluded from the fold.
    policy = rank.resolve_policy()
    own = records_from_entities(corpus.entities, session=sid)
    live = ledger_live_set(
        out_dir, [*_ledger_records(out_dir, skip_sid=sid), *own],
        session=sid, said=parsed.said, withdrew=parsed.withdrew,
        renamed=renamed)
    applied = {(edge.base, edge.head) for edge in live.edges}
    ranks = rank.fold_events(
        # A replacement that does not apply must not demote the fact, and one
        # that names an older id demotes what has the new one.
        [{**row, "fact_id": name} if name else row
         for row in committed_events(out_dir, own={
             "session": parsed.session_id, "sha256": sha, "prev": previous})
         for name in next((
             [base for base in (edge.base, *sorted(order.renamed(edge.base)[0]))
              if (base, edge.head) in applied]
             for edge in edges_from_events([row])), [""])],
        policy=policy,
        project_root=parsed.stats.cwd or "")

    lint_meta["status"] = lint_status
    gist_text = build_gist(
        parsed, ranks=ranks, conflicts=lint_rows, lint_meta=lint_meta,
        live=live)
    gist_path = ledger_gist_path(out_dir, sid)
    atomic_write_text(gist_path + PENDING_SUFFIX, gist_text)

    gist_bpe = _count_bpe(gist_text)
    gist_sha = hashlib.sha256(gist_text.encode("utf-8")).hexdigest()
    lit_fidelity, lit_extracted, lit_recovered = _literal_fidelity(
        corpus, ledger_text)
    import datetime
    if capture.unmarked:
        journal_ts = parsed.context_timestamp
    elif pinned:
        journal_ts = parsed.last_timestamp or str(pin)
    else:
        journal_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    times = said_times(
        parsed.said, parsed.withdrew,
        stated={row["fact_id"] for row in own if row["kind"] in STAKES},
        retirements=lint_meta.get("retirements") or (),
        rows=[row for row in iter_checkpoint_rows(out_dir)
              if row.get("session") == parsed.session_id])
    journal_entry = {
        "ts": journal_ts,
        "session": parsed.session_id,
        "turns": parsed.last_turn,
        # turns this checkpoint added over this session's previous one —
        # the honest answer to "did my recent work get banked?"
        "turns_new": max(0, parsed.last_turn - prev_turns),
        "entities": len(corpus.entities),
        "conflicts": len(conflicts),
        "sha256": sha,
        "prev": previous,
        "ledger_file": session_ctx_name(sid),
        "gist_sha256": gist_sha,
        "gist_bpe": gist_bpe,
        # Provenance receipts (re-review 2026-08-09): which extractor
        # and which secret scanner produced this artifact — policy
        # built over receipts must be able to tell versions apart.
        "extractor": factid.EXTRACTOR_VERSION,
        "redaction": redaction.REDACTION_VERSION,
        **({} if capture.unmarked or pinned else {
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}),
        # identifier fidelity across the fold (feedback #7): 1.0 = the
        # ledger is lossless for ids; a dip means the read path dropped one
        "literal_fidelity": lit_fidelity,
        "literals_extracted": lit_extracted,
        "literals_recovered": lit_recovered,
        # the policy actually used, so folds stay A/B-testable offline
        # against the same event log (spec v1.1 §6)
        "rank_policy": policy,
        "lint_conflicts": sum(1 for r in lint_rows if not r["resolved"]),
        "lint_resolved": sum(1 for r in lint_rows if r["resolved"]),
        "lint_status": lint_status,
        # Armed-vs-silent coverage: "0 conflicts" from 400 comparisons and
        # "0 conflicts" from 0 comparisons are the same number and very
        # different facts. Journalling the denominator makes the
        # precision-first lint's silence auditable.
        "lint_comparisons": lint_meta.get("comparisons", 0),
        "lint_decisions_linted": lint_meta.get("decisions_linted", 0),
        "lint_decisions_in_scope": lint_meta.get("decisions_in_scope", 0),
        "lint_constraints_in_scope": lint_meta.get("constraints_in_scope", 0),
        # Marginals, so the total can be audited rather than trusted
        "lint_constraint_comparisons": lint_meta.get(
            "constraint_comparisons", 0),
        "lint_constraint_pairs_turn_gated": lint_meta.get(
            "constraint_pairs_turn_gated", 0),
        "lint_protected_comparisons": lint_meta.get(
            "protected_comparisons", 0),
        # Rows cleared because a later fact superseded or retracted the
        # decision or the constraint (a subset of lint_resolved)
        **({"lint_resolved_by_lifecycle": lint_meta["resolved_by_lifecycle"]}
           if lint_meta.get("resolved_by_lifecycle") else {}),
        # Facts this session retired with a reason: ids, turn and time.
        # Later lints clear a row only on this record (see conflict_lint).
        **({"retirements": lint_meta["retirements"]}
           if lint_meta.get("retirements") else {}),
        # Turn and time of statements and withdrawals, which decide the facts
        # that are current (see fact_order). Only what is new since the
        # session's earlier rows.
        **({"said_times": times} if times else {}),
        # Facts whose id is not the one of the last checkpoint (fact_rename).
        **({"renamed": renamed} if renamed else {}),
        **({"lint_truncated": True} if lint_meta.get("truncated") else {}),
        **({"lint_error": lint_error} if lint_error else {}),
        **({"lint_ledgers_skipped": lint_meta["ledgers_skipped"]}
           if lint_meta.get("ledgers_skipped") else {}),
        **({"archive": True} if archive else {}),
        # SessionStart evidence, copied from the transcript only (timestamp
        # and sha256 of each recorded context, never the text), so a pinned
        # row still reproduces. `ctxpack session stats` pairs these with the
        # hook's receipts. Written only when the transcript holds at least
        # one SessionStart record, so a transcript with none packs to the
        # same bytes as before these fields existed (the committed seed
        # depends on that). A row without them reads "cannot tell", never
        # "not seen".
        **({} if not (parsed.session_start_records
                      or parsed.session_start_unparsed) else {
            "session_start_records": parsed.session_start_records or [],
            **({"session_start_unparsed": parsed.session_start_unparsed}
               if parsed.session_start_unparsed else {}),
            **({"last_assistant_ts": parsed.last_assistant_ts}
               if parsed.last_assistant_ts else {}),
        }),
        "stats": parsed.stats.to_dict(),
    }
    sync_directory(out_dir)
    append_text(
        os.path.join(out_dir, JOURNAL),
        separator + json.dumps(journal_entry) + "\n", preserve_lf=True)
    _replace_file(pending_path, ctx_path)
    settle_views(out_dir)

    # Regenerate the cross-session rollup (excludes the session whose
    # gist is latest-gist.md, injected alongside — in archive mode that
    # is the current latest LIVE session, never the backfilled one)
    rollup_exclude = latest_live_sid(out_dir) if archive else sid
    project_text = build_project_gist(out_dir, exclude_session=rollup_exclude,
                                      ranks=ranks)
    project_path = os.path.join(out_dir, "project-gist.md")
    if project_text:
        atomic_write_text(project_path, project_text)
    elif os.path.exists(project_path):
        os.remove(project_path)  # stale rollup is worse than none

    return CheckpointResult(
        session_id=parsed.session_id,
        ctx_path=ctx_path,
        gist_path=gist_path,
        turns=parsed.last_turn,
        turns_new=max(0, parsed.last_turn - prev_turns),
        entities=len(corpus.entities),
        conflicts=len(conflicts),
        ledger_sha256=sha,
        gist_sha256=gist_sha,
        gist_bpe=gist_bpe,
        lint_status=lint_status,
        lint_comparisons=int(lint_meta.get("comparisons") or 0),
        lint_conflicts=sum(1 for r in lint_rows if not r["resolved"]),
        archive=archive,
        # Last, so that the line numbers are those of the finished files
        damage=(*replaced, *report_damage(out_dir, parsed.session_id or "")),
    )


# ── Live-transcript resolution ──
#
# Hooks receive transcript_path on stdin, but an agent checkpointing
# mid-session (MCP ctx/checkpoint, or bare `ctxpack checkpoint`) has to
# find it. Claude Code writes transcripts to
# ~/.claude/projects/<munged-project-path>/<session-uuid>.jsonl, munging
# every non-alphanumeric path char to '-'. Picking the newest-mtime file
# selects the INPUT only — the pack of that transcript stays
# byte-deterministic; the determinism ground rule governs pack output,
# not which live session is being packed.


def _claude_project_dir_name(project_dir: str) -> str:
    """Munge an absolute path the way Claude Code names per-project
    transcript directories (every non-alphanumeric char → '-')."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(project_dir))


def latest_live_sid(out_dir: str) -> str:
    """On-disk stem of the last NON-archive journal row — the session
    whose gist latest-gist.md actually holds. Backfill (archive) rows
    never shift what counts as latest."""
    full = ""
    for row in iter_checkpoint_rows(out_dir):
        if not row.get("archive"):
            full = str(row.get("session", "") or "")
    if not full:
        return ""
    return stem_on_disk(out_dir, full)


def find_live_transcript(project_dir: str = ".",
                         session: Optional[str] = None,
                         claude_home: Optional[str] = None) -> str:
    """Path of the project's live (most recently written) transcript.

    ``session`` narrows to files whose name starts with that id prefix.
    Raises FileNotFoundError with guidance when nothing matches — the
    caller should then ask for an explicit --transcript path.
    """
    home = (claude_home
            or os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.join(os.path.expanduser("~"), ".claude"))
    tdir = os.path.join(home, "projects",
                        _claude_project_dir_name(project_dir))
    try:
        names = [n for n in os.listdir(tdir) if n.endswith(".jsonl")]
    except OSError:
        names = []
    if session:
        names = [n for n in names if n.startswith(session[:8])]
    if not names:
        raise FileNotFoundError(
            f"No Claude Code transcript found under {tdir!r}"
            + (f" for session {session!r}" if session else "")
            + " — pass an explicit transcript path."
        )
    names.sort(key=lambda n: (os.path.getmtime(os.path.join(tdir, n)), n))
    return os.path.join(tdir, names[-1])


def read_latest_gist(out_dir: str = ".claude/ctx") -> str:
    """Return the most recent gist text, or empty string if none exists."""
    waiting = pending_gist_text(out_dir, live_gist_stem(out_dir))
    if waiting:
        return waiting
    path = os.path.join(out_dir, "latest-gist.md")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# ── Cross-session project gist ──
#
# latest-gist.md answers "what happened last session"; the project gist
# answers "what has this repo decided across ALL sessions" — the fast
# onboarding context for a new agent (or a new machine) picking up
# multi-day work. Only the stakes trio crosses sessions: constraints,
# decisions, failed approaches. Everything else stays per-session.

PROJECT_GIST_BPE_BUDGET = 1500

_PROJECT_KINDS = (
    ("CONSTRAINT", "Constraints (verbatim — do not violate)"),
    ("DECISION", "Decisions"),
    ("FAILED-APPROACH", "Failed approaches (do not retry)"),
    ("UNMARKED", UNMARKED_TITLE),
)


def _journal_session_order(out_dir: str) -> list[str]:
    """On-disk stems in first-checkpoint order — the deterministic
    chronology source (file mtimes are not portable)."""
    return journal_session_order(out_dir)


def build_project_gist(out_dir: str = ".claude/ctx",
                       exclude_session: str = "",
                       ranks: "Optional[dict[str, float]]" = None,
                       done_milestones=(),
                       budget: Optional[int] = None) -> str:
    """Merge the stakes trio across all session ledgers, oldest first.

    ``exclude_session`` is the session whose own gist is injected
    alongside (latest-gist.md) — leaving it out avoids double-injection.
    Returns "" when no OTHER session exists (nothing to roll up).
    Deterministic: chronology from the journal, dedup by normalized text.
    With ``ranks`` (rank/v1 fold), budget pressure evicts the lowest-rank
    row of the lowest-stakes kind instead of whatever sits at the end of
    the file — render order stays chronological.

    Supersession edges are read from every session, including the
    excluded one, so a choice replaced in the current session leaves
    the earlier copy out of the rollup. ``done_milestones`` drops items
    scoped only to those milestones (see ``live_set_from_records``).
    ``budget`` replaces PROJECT_GIST_BPE_BUDGET.

    Unmarked rows leave the binding sections, except in ledgers written
    before SOURCE-ROLE (tp/1.2): this file is a stored artifact, and the
    committed one must rebuild byte for byte. The brief has no such
    exception, and it is what a new session reads.
    """
    if budget is None:
        budget = PROJECT_GIST_BPE_BUDGET
    paths = committed_paths(out_dir)
    on_disk_list = list(paths)
    on_disk = set(on_disk_list)
    if not on_disk and not os.path.isdir(out_dir):
        return ""
    matched = (matching_stems(on_disk_list, exclude_session)
               if exclude_session else [])
    exclude = matched[0] if matched else ""
    ordered = [s for s in _journal_session_order(out_dir) if s in on_disk]
    ordered += sorted(on_disk - set(ordered))  # journal-less stragglers
    sids = [s for s in ordered if s != exclude]
    if not sids:
        return ""

    # kind → list of (sid, turn, text, score, fid); dedup across sessions.
    # Edges are collected from every session, including the excluded one.
    records: list[dict] = []
    candidates: list[tuple] = []
    for sid in ordered:
        doc, diag = read_session_document(paths[sid])
        if diag is not None or doc is None:
            continue
        for section in _sections(doc):
            kind = _kind_of(section)
            fid = (_kv(section, "FACT-ID") or "").lower()
            text = _primary_value(section)
            turn = _turn_of(section)
            records.append({
                "fact_id": fid,
                "kind": kind,
                "text": text,
                "turn": turn,
                "session": sid,
                "basis": _kv(section, "BASIS"),
                "supersedes": (_kv(section, "SUPERSEDES-FACT-ID") or "").lower(),
                "supersedes_reason": _kv(section, "SUPERSEDES-REASON"),
                "retracts": (_kv(section, "RETRACTS-FACT-ID") or "").lower(),
                "retract_reason": _kv(section, "REASON") if kind == "RETRACT" else "",
                "ambiguous": _kv(section, "ID-AMBIGUOUS"),
                "scope": _kv(section, "SCOPE"),
                "linked": (_kv(section, "LINKED-FACT-ID") or "").lower(),
                **said_at(partial(_kv, section)),
            })
            if sid == exclude or kind not in {k for k, _ in _PROJECT_KINDS}:
                continue
            if not text:
                continue
            score = 0.0
            if ranks:
                if fid and fid in ranks:
                    score = ranks[fid]
                else:  # pre-event-log ledgers: score from static priors
                    score = rank.prior_for(
                        kind, basis=_kv(section, "BASIS"),
                        marker=decision_marker(text))
            candidates.append((sid, turn, text, score, fid, kind,
                               bool(_kv(section, "SOURCE-ROLE"))))

    live = ledger_live_set(out_dir, records, done_milestones=done_milestones)
    live_ids = {fact.fact_id for fact in live.facts}
    unmarked_ids = live.unmarked_ids
    rows: dict[str, list] = {kind: [] for kind, _ in _PROJECT_KINDS}
    seen_hashes: set[str] = set()
    unmarked_kinds: list[str] = []
    for sid, turn, text, score, fid, kind, has_role in candidates:
        if fid and fid not in live_ids:
            continue
        fingerprint = " ".join(text.lower().split())
        if fingerprint in seen_hashes:
            continue
        seen_hashes.add(fingerprint)
        if has_role and fid in unmarked_ids:
            unmarked_kinds.append(kind)
            if kind == "DECISION":
                continue
            kind = "UNMARKED"
        rows[kind].append((sid, turn, text, score, fid))

    preamble = render_live_preamble(live)
    note = unmarked_note(unmarked_kinds, "in these sessions")
    if not any(rows.values()) and not preamble and not note:
        return ""

    header = [
        f"# Project memory ({len(sids)} earlier session"
        f"{'s' if len(sids) != 1 else ''}, oldest first)",
        "",
        "Cross-session ledger rollup. Detail per session: "
        "`ctxpack session decisions --session <id>`.",
    ]
    if preamble:
        header.extend(preamble)
    if note:
        header += ["", note]

    sections: list = []  # (heading, rows), see _trim_ranked
    lowest_binding = _lowest(
        row[3] for kind in ("CONSTRAINT", "DECISION") for row in rows[kind])
    for kind, title in _PROJECT_KINDS:
        shown = []
        for sid, turn, text, score, fid in rows[kind]:
            # R1: whole fact, never a mid-text cut; FACT-ID for recovery.
            # Budget pressure evicts whole facts, not fragments: lowest
            # rank first, ties evict the oldest row first.
            tail = (f" (s:{sid}#turn{turn}, fact {fid})" if fid
                    else f" (s:{sid}#turn{turn})")
            key = _evict_key(score, kind == "UNMARKED", lowest_binding)
            shown.append(((key, turn, sid, text), f"- {text}{tail}"))
        sections.append((partial(_section_heading, title, 0), shown))

    if not ranks:
        # Stakes-ordered trim, same policy as the legacy session gist
        lines = list(header)
        for heading, shown in sections:
            if shown:
                lines += ["", heading(len(shown))]
                lines += [line for _key, line in shown]
        return _trim_tail(lines, budget)

    # Global lowest-rank eviction — same rationale as the session gist:
    # the fold's priors and the constraint floor encode the stakes order
    return _trim_ranked(header, sections, budget)


def build_brief(out_dir: str = ".claude/ctx", *, done_milestones=(),
                budget: "Optional[int]" = None,
                unit: "Optional[str]" = None) -> str:
    """The brief handed to a new session. Same composer as the hook."""
    return read_startup_context(
        out_dir, done_milestones=done_milestones, budget=budget, unit=unit)


def read_startup_context(out_dir: str = ".claude/ctx", *,
                         done_milestones=(),
                         budget: "Optional[int]" = None,
                         unit: "Optional[str]" = None) -> str:
    """What SessionStart injects: the budgeted brief for this ledger.

    One composer (:func:`ctxpack.agent.brief.brief`) serves the hook,
    ``ctxpack brief``, the Python API, and the MCP tool. Stored gist
    files remain the checkpoint artifacts; they are not a second
    briefing path. ``done_milestones`` drops facts scoped only to those
    milestones. Empty ledger → ''.
    """
    from .brief import brief
    return brief(
        out_dir, budget=budget, unit=unit, done_milestones=done_milestones)


# ── Stop-hook debounce ──
#
# The Stop hook fires after every completed turn; re-packing each time is
# wasteful and adds latency to every exchange. Checkpoint only when the
# transcript has grown by DEBOUNCE turns since this session's last
# checkpoint (env CTXPACK_STOP_DEBOUNCE_TURNS; 0 = every turn). Between
# Stop checkpoints the raw transcript still protects everything — this
# just shrinks the catch-up window after a hard kill to ~a few turns.

STOP_DEBOUNCE_TURNS_DEFAULT = 10


def _count_transcript_turns(transcript_path: str) -> int:
    """Cheap turn count matching parse_transcript's entry filter."""
    count = 0
    try:
        for d in iter_jsonl(transcript_path):
            if d.get("type") not in ("user", "assistant"):
                continue
            if d.get("isSidechain") or d.get("isMeta"):
                continue
            count += 1
    except OSError:
        return 0
    return count


def _last_checkpoint_turns(out_dir: str, session_id: str) -> int:
    """Turns recorded at this session's most recent checkpoint (0 if none)."""
    last = 0
    for row in iter_checkpoint_rows(out_dir):
        if session_id and row.get("session") == session_id:
            try:
                last = int(row.get("turns", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
    return last


def should_checkpoint_on_stop(
    transcript_path: str,
    out_dir: str,
    session_id: str = "",
    debounce_turns: Optional[int] = None,
) -> bool:
    """Debounce gate for the Stop hook. True when the session has grown
    enough since its last checkpoint to be worth a re-pack."""
    if debounce_turns is None:
        try:
            debounce_turns = int(os.environ.get(
                "CTXPACK_STOP_DEBOUNCE_TURNS", STOP_DEBOUNCE_TURNS_DEFAULT))
        except ValueError:
            debounce_turns = STOP_DEBOUNCE_TURNS_DEFAULT
    now = _count_transcript_turns(transcript_path)
    if now == 0:
        return False
    last = _last_checkpoint_turns(out_dir, session_id)
    if now <= last:
        return False  # nothing new since the last checkpoint
    if last == 0:
        return True   # first checkpoint of the session
    return (now - last) >= max(debounce_turns, 1)
