"""Read path over the checkpoint ledger (.claude/ctx/).

The checkpoint engine (checkpoint.py) is the write path: transcript →
session-<sid>.ctx + gist. This module is the read path the agent uses
mid-session, exposed via MCP tools and ``ctxpack session``:

- recall    progressive hydration over a session pack: no args → section
            index (the L3 pattern: the LLM routes), section/query → prose;
            after a miss in the latest session, the others newest first
- timeline  every fact in turn order — the ordinal recall models pay
            attention-tax for, served as a lookup
- decisions the stakes trio (decisions / constraints / failed approaches)
            in one call, with turn provenance; rows no marker line
            stated are listed apart, labelled ``unmarked``; what another
            session withdrew is left out, or marked when a session is named
- why       provenance for a key: where a value came from, and its
            supersession chain when the value was revised
- literals  every verbatim identifier banked (bulk complement to why)
- resume    one call: gist + stakes trio + literals — the first read
            after a /clear or context loss

Stdlib only, zero LLM, zero network — same ledger → same answers.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Container, Iterable, Optional

from ..core.errors import ParseError
from ..core.hydrator import hydrate_by_name, hydrate_by_query, list_sections
from ..core.model import CTXDocument, KeyValue, Section
from ..core.parser import parse
from ..core.serializer import serialize_section
from ..core.tokens import estimate_tokens, estimator_label
from .fact_recall import fact_id_names
from .journal_integrity import JOURNAL
from .ledger import (
    _kind_of,
    _kv,
    _primary_value,
    _sections,
    _turn_of,
    committed_events,
    committed_path,
    committed_paths,
    ctx_path,
    iter_journal_session_ids,
    journal_session_order,
    last_live_session_id,
    list_session_stems,
    read_ledger_text,
    read_session_document,
    read_session_gist,
    recency_session_order,
    resolve_explicit,
    stem_on_disk,
)

if TYPE_CHECKING:
    from ..core.supersession_dag import SupersessionEdge
    from .fact_order import FactOrder
    from .live_set import LiveSet, Retraction

DEFAULT_LEDGER_DIR = ".claude/ctx"

# why() returns full field lists for provenance, but one oversized value
# (a pasted command, a pre-cap ledger row) must not dump kilobytes into
# the agent's context — observed in the field: a commit-sha lookup buried
# under a serialized TOOL-BASH COMMAND blob. Truncation is explicit,
# never silent.
_WHY_FIELD_VALUE_CAP = 400


def _scoped(value: str) -> str:
    if len(value) <= _WHY_FIELD_VALUE_CAP:
        return value
    return (value[:_WHY_FIELD_VALUE_CAP]
            + f" …[truncated {len(value) - _WHY_FIELD_VALUE_CAP} chars]")


class LedgerError(Exception):
    """Raised when the ledger dir / requested session can't be resolved."""


class NoCheckpointError(LedgerError):
    """The ledger directory is absent or holds nothing a checkpoint wrote."""


class UnknownSessionError(LedgerError):
    """The requested id does not match exactly one session of the ledger."""


def _unresolved(ledger_dir: str, session: Optional[str],
                message: str) -> LedgerError:
    """The error for a read that found no session.

    A ledger that cannot be listed, or whose journal names a session that has
    no text on disk, is damage and stays a plain :class:`LedgerError`.
    """
    try:
        names = os.listdir(ledger_dir)
    except FileNotFoundError:
        names = []
    except OSError:
        return LedgerError(message)
    if not any(name in (JOURNAL, "events.jsonl") or name.startswith("session-")
               for name in names):
        return NoCheckpointError(message)
    if session and (
            any(s.startswith(session) for s in _known_sessions(ledger_dir))
            or not any(s.startswith(session)
                       for s in iter_journal_session_ids(ledger_dir))):
        return UnknownSessionError(message)
    return LedgerError(message)


# ── Session resolution ──


def _known_sessions(ledger_dir: str) -> list[str]:
    return list_session_stems(ledger_dir)


def resolve_session(ledger_dir: str = DEFAULT_LEDGER_DIR,
                    session: Optional[str] = None) -> tuple[str, str]:
    """Return (sid, path) for the requested or most recent session.

    "Most recent" is the last entry of checkpoints.jsonl — the journal is
    the source of truth for checkpoint order (file mtimes are not
    deterministic across machines/clones). The returned sid is the
    on-disk stem: the full sanitized id for a new ledger, or the legacy
    8-character stem when that is the file still on disk.

    The path is the session's committed text (see ``committed_paths``): the
    pending file when a checkpoint was killed after its journal row. Read it
    with ``read_ledger_text``; nothing here writes.
    """
    if session:
        sid, path = resolve_explicit(ledger_dir, session)
    else:
        # Last LIVE journal row wins; backfilled (archive) rows land at
        # the tail out of chronological order and must never hijack the
        # default session. All-archive journals fall back to the tail.
        full = last_live_session_id(ledger_dir)
        if full:
            sid = stem_on_disk(ledger_dir, full)
            path = committed_path(ledger_dir, sid)
        else:
            known = _known_sessions(ledger_dir)
            if len(known) == 1:
                sid = known[0]
                path = committed_path(ledger_dir, sid)
            else:
                sid, path = "", ""
    if not sid or not os.path.isfile(path):
        raise _unresolved(
            ledger_dir, session,
            f"No session ledger found in {ledger_dir!r} "
            f"(requested: {session or 'latest'}; "
            f"available: {_known_sessions(ledger_dir) or 'none'})"
        )
    return sid, path


def load_session(ledger_dir: str = DEFAULT_LEDGER_DIR,
                 session: Optional[str] = None) -> tuple[CTXDocument, str]:
    """Parse the requested (or latest) session ledger."""
    sid, path = resolve_session(ledger_dir, session)
    return parse(read_ledger_text(path), level=2), sid


def ledger_facts(doc: CTXDocument) -> list[dict[str, Any]]:
    """Return normalized fact rows for benchmarking/reporting callers."""
    rows: list[dict[str, Any]] = []
    for section in _sections(doc):
        kind = _kind_of(section).upper()
        if kind == "RETRACT":
            continue
        text = _primary_value(section)
        if not text:
            continue
        rows.append({
            "kind": _kind_of(section).upper(),
            "text": text,
            "turn": _turn_of(section),
            "fact_id": _kv(section, "FACT-ID"),
            "section": section,
        })
    rows.sort(key=lambda r: (r["turn"], r["kind"], r["text"]))
    return rows


# ── Tool implementations ──


# A counter in each session's pack, not an id of the content.
_NUMBERED_PER_SESSION = re.compile(r"(ENTITY-)?TOOL-BASH-\d+", re.IGNORECASE)


def _numbered(names: str) -> tuple[list[str], list[str]]:
    """The comma-separated ``names``: those numbered per session, and the rest."""
    wanted = [n.strip() for n in names.split(",") if n.strip()]
    numbered = [n for n in wanted if _NUMBERED_PER_SESSION.fullmatch(n)]
    return numbered, [n for n in wanted if n not in numbered]


def _absent_in_session(sid: str, names: str = "") -> str:
    """The note on a miss that searched one session's document.

    ``names`` are the section names or the key that was asked for. A name
    that is numbered per session means nothing in a wider search, so the note
    does not send anyone there for it.
    """
    numbered, rest = _numbered(names)
    own = (f"{_named(numbered)}: numbered per session, so the same number in "
           "another session is another command." if numbered else "")
    if numbered and not rest:
        return (f"No such section in session {sid}: asserted absence for that "
                f"session only, not for the full ledger. {own} `ctxpack "
                f"session recall --session {sid}` (MCP: `ctx/session_recall` "
                "without `section`) lists the names this session has.")
    return (f"No banked fact matches in session {sid}: asserted absence for "
            "that session only, not for the full ledger. Another session may "
            "hold it. Before answering 'not in memory', run `ctxpack session "
            "why <key>` (MCP: `ctx/why`) or leave out --session (MCP: "
            "`session`), which search the other sessions too."
            + (f" {own}" if own else ""))


def session_recall(
    doc: CTXDocument,
    sid: str,
    *,
    section: str = "",
    query: str = "",
    max_sections: int = 5,
    telemetry: Any = None,
    ledger_dir: Optional[str] = None,
) -> dict[str, Any]:
    """Progressive hydration over a session ledger.

    No section/query → the index (section names + kinds + turns): the LLM
    reads it and calls again with the names it wants — the L3 routing
    pattern applied to session memory. This searches ONE session's doc;
    ``session_recall_across`` goes on to the others after a miss.

    With ``ledger_dir``, a section whose fact is no longer current ends with
    a line that says so, and ``note`` names what could not be read.
    """
    order = _names_of(ledger_dir)
    id_names = fact_id_names(
        doc, section, query, lambda fid: sorted(order.renamed(fid)[0]))
    if id_names is not None:
        if not id_names:
            return {
                "session": sid,
                "found": False,
                "sections_matched": 0,
                "sections_available": len(_sections(doc)),
                "searched_entities": len(_sections(doc)),
                "as_of_turn": _max_turn(doc),
                "text": "",
                "note": _absent_in_session(sid),
            }
        section = ",".join(id_names)
        query = ""
    if section:
        names = [n.strip() for n in section.split(",") if n.strip()]
        # Accept both DECISION-XXXX and ENTITY-DECISION-XXXX spellings
        expanded: list[str] = []
        for n in names:
            expanded.append(n)
            if not n.upper().startswith("ENTITY-"):
                expanded.append(f"ENTITY-{n}")
        result = hydrate_by_name(
            doc, expanded, include_header=False, telemetry=telemetry,
            question=query or section, session_id=sid,
        )
    elif query:
        result = hydrate_by_query(doc, query, max_sections=max_sections,
                                  include_header=False)
    else:
        rows = [{
            "name": s.name,
            "kind": _kind_of(s),
            "turn": _turn_of(s),
            "tokens": entry["tokens"],
        } for s, entry in zip(_sections(doc), list_sections(doc))]
        return {
            "session": sid,
            "sections_available": len(rows),
            "index": rows,
            "hint": ("Call again with section=<name>[,<name>] to hydrate; "
                     "kinds: " + ", ".join(sorted({r['kind'] for r in rows}))),
        }

    if not result.sections:
        # Spec v1.1 §7: a miss is an asserted absence, not an empty
        # string — auditable ("searched N as of turn T") so the agent
        # can say "not in memory" instead of guessing.
        return {
            "session": sid,
            "found": False,
            "sections_matched": 0,
            "sections_available": result.sections_available,
            "searched_entities": len(_sections(doc)),
            "as_of_turn": _max_turn(doc),
            "text": "",
            "note": _absent_in_session(sid, section),
        }
    prose: list[str] = []
    live, caveat = None, ""
    if ledger_dir:
        live, broken = _ledger_live(ledger_dir)
        caveat = _unread_note(ledger_dir, broken)
    for s in result.sections:
        prose.extend(serialize_section(s, natural_language=True))
        if live is not None:
            prose.extend(_retired_lines(live, _kv(s, "FACT-ID").lower()))
        prose.append("")
    text = "\n".join(prose).strip()
    # Q2-1: the estimate must describe the text actually RETURNED (the
    # prose render), not the raw .ctx the hydrator counted internally
    return {
        "session": sid,
        "found": True,
        "sections_matched": len(result.sections),
        "sections_available": result.sections_available,
        "tokens_injected": estimate_tokens(text, kind="prose"),
        "token_estimator": estimator_label("prose"),
        "text": text,
        **({"note": caveat} if caveat else {}),
    }


def _newest_first(ledger_dir: str, paths: dict[str, str]) -> list[str]:
    """Every session of the ledger, in the brief's order, newest first.

    Files that no journal row names have no known age and come last.
    """
    order = recency_session_order(ledger_dir)
    return list(dict.fromkeys([*reversed(order), *sorted(paths)]))


def _not_current(ledger_dir: str, text: str) -> tuple[str, set[str]]:
    """Names the facts in ``text`` that are not current, or ``""``.

    Also the names of the session files that could not be read, whose
    withdrawals are not known.
    """
    live, broken = _ledger_live(ledger_dir)
    gone = {**dict.fromkeys(live.superseded, "superseded"),
            **{item.fact_id: "retracted" for item in live.retractions}}
    named = [f"{fid} was {what}" for fid, what in sorted(gone.items())
             if fid in text]
    note = f" No longer current: {', '.join(named)}." if named else ""
    note += "".join(f" {line[2:]}" for line in _unmatched_ids(live, text))
    return note, broken


def session_recall_across(ledger_dir: str, doc: CTXDocument, sid: str,
                          **kwargs: Any) -> dict[str, Any]:
    """``session_recall`` on the latest session, then on the others.

    ``doc`` and ``sid`` are the latest session. When it answers, its result
    is returned as it is. After a miss the other sessions are searched
    newest first, and the first one that matches is returned under its own
    ``session``. The ``note`` says what was searched and what was not, and
    names every session, journal row and event row that could not be read.
    A TOOL-BASH-NNNN name is not looked up in the others, where the same
    number is another command.
    """
    result = session_recall(doc, sid, ledger_dir=ledger_dir, **kwargs)
    if result.get("found") is not False:
        return result
    numbered, names = _numbered(kwargs.get("section") or "")
    damage = _damaged_rows(ledger_dir)
    caveat = ""
    if numbered:
        caveat = (f" {_named(numbered)}: numbered per session, so looked up "
                  f"in the latest session ({sid}) only. Use --session (MCP: "
                  "`session`) to read it from another one.")
        if not names:
            return {**result, "note": "No such section: asserted absence for "
                                      "one session, not for the full ledger."
                                      + damage + caveat}
        kwargs["section"] = ",".join(names)
    paths = committed_paths(ledger_dir)
    others = [s for s in _newest_first(ledger_dir, paths) if s != sid]
    misses = [result]
    unread: list[str] = []
    gone: list[str] = []
    for index, other in enumerate(others):
        if other not in paths:
            gone.append(other)
            continue
        other_doc, _diagnostic = read_session_document(paths[other])
        if other_doc is None:
            unread.append(other)
            continue
        hit = session_recall(other_doc, other, **kwargs)
        if hit["found"]:
            withdrawn, broken = _not_current(ledger_dir, hit["text"])
            rest = [s for s in others[index + 1:] if s in paths]
            gone += [s for s in others[index + 1:] if s not in paths]
            unread += [s for s in rest if os.path.basename(paths[s]) in broken]
            left = len(set(rest) - set(unread))
            note = (f"Not in the latest session ({sid}). Found in session "
                    f"{other}, searching newest first; other sessions not "
                    f"searched: {left}."
                    + (" `ctxpack session why <key>` (MCP: `ctx/why`) reads "
                       "every session." if left else "")
                    + _not_searched(unread, gone) + withdrawn + damage
                    + caveat)
            return {**hit, "sessions_searched": len(misses) + 1, "note": note}
        misses.append(hit)
    if unread or gone or damage:
        note = ("No banked fact matches in any session that could be read: "
                "asserted absence for those only, not for the full ledger."
                + _not_searched(unread, gone) + damage
                + " Say so rather than answering 'not in memory'.")
    else:
        note = ("No banked fact matches in any session: asserted absence "
                "after searching the full ledger, not an error. Answer "
                "'not in memory' rather than inferring a value.")
    return {
        "found": False,
        "sections_matched": 0,
        "sections_available": sum(m["sections_available"] for m in misses),
        "sessions_searched": len(misses),
        "searched_entities": sum(m["searched_entities"] for m in misses),
        "as_of_turn": max(m["as_of_turn"] for m in misses),
        "text": "",
        "note": note + caveat,
    }


def _not_searched(unread: list[str], gone: list[str]) -> str:
    """The sessions that could not be looked into, reached or not."""
    note = f" Could not be read: {_named(unread)}." if unread else ""
    if gone:                      # deleted, by `ctxpack retention` or by hand
        note += f" No longer in the ledger: {_named(gone)}."
    return note


def _damaged_rows(ledger_dir: str) -> str:
    """The journal and event rows that every reader passes over, or ``""``."""
    from .ledger_damage import EVENTS, damaged_lines, ledger_damage

    rows = [damaged_lines(item) for item in ledger_damage(ledger_dir)
            if item["file"] in (JOURNAL, EVENTS)]
    return (f" DAMAGED and not used: {'; '.join(rows)}. A session, a "
            "retraction or a supersession recorded there may be missing from "
            "this answer. `ctxpack status` says what to do." if rows else "")


def _unread_note(ledger_dir: str, broken: set[str]) -> str:
    """Why an answer may miss a withdrawal, or ``""``. ``broken`` are the
    session files that could not be read."""
    note = (f"Could not be read: {_named(sorted(broken))}. A retraction or a "
            "supersession there may be missing from this answer." if broken else "")
    return (note + _damaged_rows(ledger_dir)).strip()


def _named(sids: list[str]) -> str:
    """Names for a note, at most five of them."""
    more = f" and {len(sids) - 5} more" if len(sids) > 5 else ""
    return ", ".join(sids[:5]) + more


def session_timeline(
    doc: CTXDocument,
    sid: str,
    *,
    kinds: Optional[list[str]] = None,
    limit: int = 0,
) -> dict[str, Any]:
    """Turn-ordered ledger rows — ordinal recall as a lookup, not an
    attention problem."""
    wanted = {k.upper() for k in kinds} if kinds else None
    rows = []
    for s in _sections(doc):
        kind = _kind_of(s)
        if wanted is not None and kind not in wanted:
            continue
        rows.append({"turn": _turn_of(s), "kind": kind,
                     "entry": _primary_value(s), "section": s.name})
    rows.sort(key=lambda r: (r["turn"], r["section"]))
    total = len(rows)
    if limit and limit > 0:
        rows = rows[-limit:]  # the most recent events are the useful tail
    return {"session": sid, "events": total, "timeline": rows}


def session_decisions(doc: CTXDocument, sid: str, *,
                      done_milestones=(),
                      ledger_dir: Optional[str] = None,
                      current_only: bool = False) -> dict[str, Any]:
    """The stakes trio that is still live: not superseded, retracted, or stale.

    Same selector as the session gist and the project gist
    (``live_set_from_records``). Turn order of the surviving rows is
    preserved. History remains in the ledger. ``unmarked`` holds the
    decisions and constraints that no marker line stated: candidates to
    read, not rules to follow. With ``ledger_dir``, a row that another
    session there states with a marker is binding here too.

    With ``ledger_dir`` the whole ledger decides what is current. A row that
    another session withdrew stays, since this session holds it, but with
    ``superseded_by`` or ``retracted``. ``current_only`` leaves it out: that
    is the answer when nobody asked for one session by name. What another
    session withdrew and is left out is in ``changed_choices``, ``retracted``
    or the ``facts`` of a conflict, and ``note`` names what is not certain.
    ``changed_choices`` follows a choice through later sessions, and marks an
    entry whose new choice is no longer current like a row.
    """
    from ..core.supersession_dag import build_graph
    from .fact_order import FactOrder
    from .live_set import (
        choice_was, live_set_from_records, named_targets, open_forks, said_at)

    out: dict[str, list[dict[str, Any]]] = {
        "decisions": [], "constraints": [], "failed_approaches": [],
        "unmarked": [],
    }
    kind_to_bucket = {"DECISION": "decisions", "CONSTRAINT": "constraints",
                      "FAILED-APPROACH": "failed_approaches"}
    records: list[dict[str, Any]] = []
    rows: list[tuple[int, str, dict[str, Any]]] = []
    for index, s in enumerate(_sections(doc)):
        kind = _kind_of(s)
        fid = (_kv(s, "FACT-ID") or "").lower()
        text = _primary_value(s)
        turn = _turn_of(s)
        records.append({
            "fact_id": fid,
            "kind": kind,
            "text": text,
            "turn": turn,
            "session": sid,
            "basis": _kv(s, "BASIS"),
            "supersedes": (_kv(s, "SUPERSEDES-FACT-ID") or "").lower(),
            "supersedes_reason": _kv(s, "SUPERSEDES-REASON"),
            "retracts": (_kv(s, "RETRACTS-FACT-ID") or "").lower(),
            "retract_reason": _kv(s, "REASON") if kind == "RETRACT" else "",
            "ambiguous": _kv(s, "ID-AMBIGUOUS"),
            "scope": _kv(s, "SCOPE"),
            "linked": (_kv(s, "LINKED-FACT-ID") or "").lower(),
            **said_at(partial(_kv, s)),
        })
        bucket = kind_to_bucket.get(kind)
        if bucket is None or not text:
            continue
        rows.append((index, bucket, {
            "turn": turn,
            "text": text,
            "section": s.name,
            "fact_id": fid,
        }))
    own = live = live_set_from_records(
        records, done_milestones=done_milestones,
        order=FactOrder(ledger_dir or "", read={sid}))
    note = ""
    if ledger_dir:
        live, broken = _ledger_live(ledger_dir, done_milestones)
        note = _unread_note(ledger_dir, broken)
    shown = {fact.fact_id: fact
             for fact in (*(() if current_only else own.facts), *live.facts)}
    held = {fid for row in records
            for fid in (row["fact_id"], *named_targets(row)) if fid}
    note = " ".join(filter(None, [
        *(line[2:] for line in _unmatched_ids(live, held)), note]))
    withdrawn = {item.fact_id: item for item in live.retractions}
    after, withdrawn_by = _chains(live)
    retracted: list[dict[str, Any]] = []
    unmarked = {fid: fact for fid, fact in shown.items() if fact.unmarked}
    if unmarked and ledger_dir:
        for fid in _marked_ids(ledger_dir):
            unmarked.pop(fid, None)
    kept: list[tuple[int, str, dict[str, Any]]] = []
    for index, bucket, row in rows:
        fid = row.get("fact_id") or ""
        if fid and fid not in shown:
            if fid in withdrawn:
                retracted.append({"fact_id": fid, "text": row["text"],
                                  **_retraction(withdrawn[fid])})
            continue
        if fid not in live.live_ids:
            row = {**row, **withdrawn_by(fid)}
        if fid in unmarked:
            bucket = "unmarked"
            row = {**row, **_unmarked_label(unmarked[fid])}
        kept.append((index, bucket, row))
    kept.sort(key=lambda item: (item[2]["turn"], item[0]))
    for _index, bucket, row in kept:
        out[bucket].append(row)
    followed = after(held)
    changed = [{
        "old_id": repl.old_id,
        "new_id": repl.new_id,
        "was": choice_was(repl.old_text) if repl.old_text else "",
        "now": repl.new_text,
        "reason": repl.reason,
        **withdrawn_by(repl.new_id),
    } for repl in live.replacements
        if repl.old_id in followed or repl.new_id in held]
    texts = {fact.fact_id: fact.text for fact in (*live.facts, *live.stale)}
    return {"session": sid, **out,
            "counts": {k: len(v) for k, v in out.items()},
            "changed_choices": changed,
            "conflicts": [
                {"roots": fork.roots,
                 "heads": [{"fact_id": hid, "text": texts.get(hid, "")}
                           for hid in fork.heads],
                 "facts": fork.facts}
                for fork in open_forks(build_graph(live.edges), withdrawn)
                if held.intersection(fork.facts)
            ],
            **({"retracted": retracted} if retracted else {}),
            **({"note": note} if note else {})}


def _retraction(item: "Retraction") -> dict[str, Any]:
    return {"reason": item.reason, "session": item.session, "turn": item.turn}


def _chains(live: "LiveSet") -> tuple[
        Callable[[Iterable[str]], set[str]], Callable[[str], dict[str, Any]]]:
    """Two functions over the withdrawals that apply. The first gives some
    facts and all that replaced them, step by step. The second gives the marks
    of one fact, none when it is current: ``superseded_by`` and ``retracted``
    as ``why`` shows them, and ``leads_to``, the facts where the chain ends,
    when what replaced it directly is not current either."""
    heads: dict[str, list[SupersessionEdge]] = {}
    for edge in live.edges:
        heads.setdefault(edge.base, []).append(edge)
    gone = {item.fact_id: {"retracted": _retraction(item)}
            for item in live.retractions}
    texts = {fact.fact_id: fact.text for fact in live.facts}

    def after(fact_ids: Iterable[str]) -> set[str]:
        found: set[str] = set()
        todo = list(fact_ids)
        while todo:
            if (fid := todo.pop()) not in found:
                found.add(fid)
                todo.extend(edge.head for edge in heads.get(fid, ()))
        return found

    def withdrawn_by(fact_id: str) -> dict[str, Any]:
        marks: dict[str, Any] = dict(gone.get(fact_id, {}))
        if fact_id in heads:
            direct = {edge.head for edge in heads[fact_id]}
            ends = after(direct) - heads.keys()
            marks["superseded_by"] = [
                {"fact_id": edge.head, "turn": edge.turn, "reason": edge.reason,
                 "session": edge.session} for edge in heads[fact_id]]
            if ends != direct or ends & gone.keys():
                marks["leads_to"] = [
                    {"fact_id": fid, "text": texts.get(fid, ""), **gone.get(fid, {})}
                    for fid in sorted(ends)]
        return marks

    return after, withdrawn_by


def _ledger_live(ledger_dir: str, done_milestones: Iterable[str] = (),
                 ) -> "tuple[LiveSet, set[str]]":
    """The live set over every session, the one the brief shows, and the names
    of the session files that could not be read."""
    from .brief import _load_ledger
    from .live_set import ledger_live_set

    records, _files, diagnostics = _load_ledger(ledger_dir)
    return (ledger_live_set(ledger_dir, records,
                            done_milestones=done_milestones),
            {row["path"] for row in diagnostics})


def _names_of(ledger_dir: Optional[str]) -> "FactOrder":
    """What an old fact id is called now, by the journal."""
    from .fact_order import FactOrder

    return FactOrder(ledger_dir or "", read=committed_paths(ledger_dir or ""))


def _now_ids(order: "FactOrder", key: str) -> tuple[list[str], str]:
    """The ids that took the place of the id ``key``, and a note on them."""
    from .live_set import AmbiguousRef, ambiguous_line

    old = key.strip().lower()
    now, unsure = order.renamed(old)
    note = (f"`{old}` is an old id. Read again, its statement is "
            f"{', '.join(f'`{fid}`' for fid in sorted(now))}." if now else "")
    if unsure is not None:
        note = " ".join(filter(None, [
            note, ambiguous_line(AmbiguousRef(old, unsure, renamed=True))[2:]]))
    return sorted(now), note


def _retired_lines(live: "LiveSet", fact_id: str) -> list[str]:
    """What withdrew a fact, or may have, for a reader of its section."""
    lines = [f"- **Superseded by**: {edge.head}"
             f"{f' ({edge.reason})' if edge.reason else ''}"
             for edge in live.edges if edge.base == fact_id]
    return lines + [
        f"- **Retracted**: session {item.session}, turn {item.turn}"
        f"{f' ({item.reason})' if item.reason else ''}"
        for item in live.retractions if item.fact_id == fact_id] + _unmatched_ids(
            live, [fact_id])


def _unmatched_ids(live: "LiveSet", shown: Container[str]) -> list[str]:
    """The brief's lines on withdrawals that were not applied to a fact in
    ``shown``: they may not have come last, or name an id that may not mean
    it. ``shown`` is fact ids, or a text that holds them."""
    from .live_set import ambiguous_line, unproven_line

    return [unproven_line(*row) for row in live.unproven if row[0] in shown] + [
        ambiguous_line(ref) for ref in live.ambiguous
        if any(fid in shown and fid in live.live_ids for fid in ref.matches)]


def _marked_ids(ledger_dir: str) -> set[str]:
    """Ids that a marker line states in at least one session."""
    from .brief import _load_ledger
    from .live_set import is_unmarked

    records, _files, _diagnostics = _load_ledger(ledger_dir)
    return {row["fact_id"] for row in records
            if row["basis"] and not is_unmarked(
                row["kind"], row["basis"], row["text"])}


def _unmarked_label(fact) -> dict[str, str]:
    return {"kind": fact.kind, "basis": fact.basis, "label": "unmarked"}


def session_unmarked(ledger_dir: str = DEFAULT_LEDGER_DIR,
                     session: Optional[str] = None) -> dict[str, Any]:
    """Every live unmarked decision and constraint, in all sessions or one.

    The rows the brief counts, oldest session first. Retractions and
    supersessions declared in any session apply.
    """
    from .brief import _load_ledger
    from .live_set import ledger_live_set

    only, _path = resolve_session(ledger_dir, session)
    records, _files, diagnostics = _load_ledger(ledger_dir)
    order = {sid: i for i, sid in enumerate(journal_session_order(ledger_dir))}
    facts = [fact for fact in ledger_live_set(ledger_dir, records).facts
             if fact.unmarked and (not session or fact.session == only)]
    facts.sort(key=lambda f: (order.get(f.session, len(order)), f.session,
                              f.turn, f.fact_id))
    return {
        "scope": only if session else "all sessions",
        "count": len(facts),
        "unmarked": [{"session": f.session, "turn": f.turn, "text": f.text,
                      "fact_id": f.fact_id, **_unmarked_label(f)}
                     for f in facts],
        **({"unreadable_ledgers": len(diagnostics)} if diagnostics else {}),
    }


def _max_turn(doc: CTXDocument) -> int:
    """Latest turn any section carries — the honest 'as of' for an
    absence assertion (facts after this turn are not yet packed)."""
    turns = [_turn_of(s) for s in _sections(doc)]
    return max((t for t in turns if isinstance(t, int)), default=0)


def load_supersession(ledger_dir: str):
    """(edges, graph) folded from the ledger's events.jsonl — the
    read-path twin of the checkpoint's fact_superseded emission. Missing
    or unreadable events → ([], empty graph), so callers stay boring on a
    ledger with no declared supersessions (the common case today)."""
    from ..core.supersession_dag import (
        build_graph,
        edges_from_events,
    )

    edges = edges_from_events(committed_events(ledger_dir))
    return edges, build_graph(edges)


_MATCH_TIER = {"section_name": 0, "field_key": 1,
               "value_exact": 2, "value_substring": 3}
_WHY_MAX_MATCHES = 25

_CHAIN_NOTE = ("A SUPERSEDED-<KEY> chain reads oldest -> newest; the "
               "section's current field value is the latest and wins.")
_FORK_NOTE = ("An unresolved supersession fork touches this key — two or "
              "more current values compete. Surface both; do not silently "
              "pick one.")


def _why_matches(doc: CTXDocument, key: str, now: Iterable[str] = (),
                 ) -> "tuple[list[dict[str, Any]], int, int]":
    """The single-doc match cascade behind ``why``: exact section name →
    field key (incl. SUPERSEDED-<KEY>) → exact field value → substring.
    Returns (matches, entities_searched, max_turn). No DAG annotation and
    no absence shaping — the callers add those, so single- and
    cross-session ``why`` share one match semantics. ``now`` are the ids that
    took the place of ``key``: the rows that hold them match too."""
    needle = key.strip().upper()
    needle_bare = needle[len("ENTITY-"):] if needle.startswith("ENTITY-") else needle
    needle_lower = key.strip().lower()
    matches: list[dict[str, Any]] = []

    def _fields_of(s: Section) -> list[dict[str, str]]:
        return [{"key": c.key, "value": _scoped(c.value)}
                for c in s.children if isinstance(c, KeyValue)]

    def _chains_of(s: Section) -> list[dict[str, str]]:
        return [{"key": c.key, "chain": _scoped(c.value)}
                for c in s.children
                if isinstance(c, KeyValue)
                and c.key.upper().startswith("SUPERSEDED-")]

    def _hit(s: Section, matched_on: str, field: Optional[dict] = None) -> None:
        matches.append({
            "section": s.name,
            "kind": _kind_of(s),
            "turn": _turn_of(s),
            "matched_on": matched_on,
            "field": field,
            "fields": _fields_of(s),
            "superseded_chains": _chains_of(s),
        })

    for s in _sections(doc):
        s_name = s.name.upper()
        s_bare = s_name[len("ENTITY-"):] if s_name.startswith("ENTITY-") else s_name
        if s_bare == needle_bare or s_name == needle:
            _hit(s, "section_name")

    if not matches:
        for s in _sections(doc):
            for c in s.children:
                if not isinstance(c, KeyValue):
                    continue
                c_key = c.key.upper()
                if c_key == needle or c_key == f"SUPERSEDED-{needle}":
                    _hit(s, "field_key", {"key": c.key, "value": _scoped(c.value)})
                    break

    if not matches:
        for s in _sections(doc):
            for c in s.children:
                if (isinstance(c, KeyValue)
                        and c.value.strip().lower() == needle_lower):
                    _hit(s, "value_exact",
                         {"key": c.key, "value": _scoped(c.value)})
                    break

    for s in _sections(doc):
        fid = _kv(s, "FACT-ID")
        if fid and fid.lower() in now:
            _hit(s, "value_exact", {"key": "FACT-ID", "value": fid})

    if not matches:
        for s in _sections(doc):
            for c in s.children:
                if isinstance(c, KeyValue) and needle_lower in c.value.lower():
                    _hit(s, "value_substring",
                         {"key": c.key, "value": _scoped(c.value)})
                    break

    return matches, len(_sections(doc)), _max_turn(doc)


def _annotate_lifecycle(matches: "list[dict[str, Any]]",
                        ledger_dir: Optional[str],
                        said: str = "") -> tuple[bool, str]:
    """Attach a ``supersession`` view to each matched fact that
    participates in a supersession edge, and ``retracted`` to one that was
    withdrawn. Returns whether any match sits in an unresolved fork, and a
    note, less what ``said`` has already, on withdrawals that were not
    applied and on what could not be read.
    ``ledger_dir`` None, or a ledger with neither, leaves every match
    untouched: the read path stays boring. Edges that do not apply, since
    the fact was stated again later, are left out as in the brief."""
    if ledger_dir is None:
        return False, ""
    from ..core.supersession_dag import build_graph, fact_view
    from .live_set import open_forks

    live, broken = _ledger_live(ledger_dir)
    caveat = _unread_note(ledger_dir, broken)
    edges = live.edges
    withdrawn = {item.fact_id: item for item in live.retractions}
    ids = [next((f["value"] for f in m["fields"]
                 if f["key"].upper() == "FACT-ID"), "") for m in matches]
    # An order that is not proven is said, not answered as "current".
    caveat = " ".join(filter(None, [
        *(line[2:] for line in _unmatched_ids(live, ids) if line[2:] not in said),
        caveat]))
    if not edges and not withdrawn:
        return False, caveat
    graph = build_graph(edges)
    graph = replace(graph, conflicts=open_forks(graph, withdrawn))
    forked = False
    for m, fid in zip(matches, ids):
        view = fact_view(fid, edges, graph) if fid else None
        if view is not None:
            m["supersession"] = view
            if view["conflict"] is not None:
                forked = True
        gone = withdrawn.get(fid)
        if gone is not None:
            m["retracted"] = _retraction(gone)
            if view is not None:
                view["status"] = "retracted"
    return forked, caveat


def session_why(doc: CTXDocument, sid: str, key: str,
                ledger_dir: Optional[str] = None) -> dict[str, Any]:
    """Provenance for a key: which sections/fields carry it, set at which
    turn, and the supersession chain when the value was revised.

    Match order: exact section name → exact field key (including
    SUPERSEDED-<KEY> chains) → exact field VALUE (a LITERAL whose VALUE
    equals the needle beats every substring hit — the literals-ledger
    recovery path) → substring in values.

    ``ledger_dir`` (optional) folds the supersession DAG from
    events.jsonl and annotates any matched fact that participates in a
    supersession with its ``supersession`` view (current/superseded
    status, supersedes/superseded_by edges with provenance, and its
    unresolved fork if the fold found one). A retracted fact gets
    ``retracted`` (reason, session, turn); its stored STATUS field does not
    change. Facts with neither are left untouched: a ledger with no declared
    supersessions reads exactly as before. Gist rendering and candidate emission are deliberately NOT
    done here (they wait for real ledgers to produce edges). This searches
    ONE session's doc; ``session_why_across`` searches the whole ledger.
    """
    if not key or not key.strip():
        return {"session": sid, "key": key, "matches": [],
                "error": "key is required"}
    now, renamed = _now_ids(_names_of(ledger_dir), key)
    matches, searched, max_turn = _why_matches(doc, key, now)
    if not matches:
        # Spec v1.1 §7: asserted, auditable absence
        return {"session": sid, "key": key, "matches": [], "count": 0,
                "found": False, "searched_entities": searched,
                "as_of_turn": max_turn,
                "note": " ".join(filter(None, (
                    renamed, _absent_in_session(sid, key))))}
    note = _CHAIN_NOTE if any(m["superseded_chains"] for m in matches) else ""
    forked, caveat = _annotate_lifecycle(matches, ledger_dir, renamed)
    if forked and not note:
        note = _FORK_NOTE
    note = " ".join(filter(None, (renamed, note, caveat)))
    # TM-6: ONE annotation path for every `why` variant — single-session
    # scope must report the same trust surface as the cross-session
    # default (authority axes, ratification, journal degradation).
    journal = _annotate_authority(matches, ledger_dir)
    return {"session": sid, "key": key, "matches": matches, "found": True,
            **_ratification_journal_block(journal),
            "count": len(matches),
            **({"has_conflict": True} if forked else {}),
            **({"note": note} if note else {})}


def session_why_across(ledger_dir: str = DEFAULT_LEDGER_DIR, key: str = "",
                       session: Optional[str] = None,
                       max_matches: int = _WHY_MAX_MATCHES) -> dict[str, Any]:
    """Cross-session ``why``: search every banked session (journal order),
    so a value banked in an earlier session is recoverable while resuming
    on a later one — the single-session ``session_why`` only sees the doc
    it is handed (memory feedback #6). Each match carries its source
    ``session``; the supersession DAG is folded once across all events, so
    a fork spanning sessions surfaces here too. ``session`` scopes back to
    one session (prefix match). Matches rank by tier (exact > substring)
    then most-recent session, capped at ``max_matches``.

    Stdlib only, deterministic: same ledger → same answer."""
    if not key or not key.strip():
        return {"key": key, "matches": [], "error": "key is required"}
    order = journal_session_order(ledger_dir)
    if session:
        query = session.strip()
        order = [s for s in order if s == query or s.startswith(query)
                 or query.startswith(s)]

    # No sessions at all is a ledger/config problem, NOT asserted absence:
    # reporting "not in memory" for a wrong --ledger would hide the mistake.
    if not order:
        raise _unresolved(
            ledger_dir, session,
            f"no checkpointed sessions in {ledger_dir}"
            + (f" matching session {session!r}" if session else ""))

    now, renamed = _now_ids(_names_of(ledger_dir), key)
    collected: list[dict[str, Any]] = []
    searched = 0
    max_turn = 0
    paths = committed_paths(ledger_dir)
    for idx, sid in enumerate(order):
        try:
            doc = parse(read_ledger_text(
                paths.get(sid) or ctx_path(ledger_dir, sid)), level=2)
        except (ParseError, UnicodeDecodeError, OSError):
            # one unreadable/malformed session must not blind the search:
            # missing (OSError), bad bytes (UnicodeDecodeError),
            # or structurally invalid (ParseError)
            continue
        found, n, mt = _why_matches(doc, key, now)
        for m in found:
            m["session"] = sid
            m["_recency"] = idx
            collected.append(m)
        searched += n
        max_turn = max(max_turn, mt)

    if not collected:
        return {"key": key, "matches": [], "count": 0, "found": False,
                "sessions_searched": len(order),
                "searched_entities": searched, "as_of_turn": max_turn,
                "note": renamed or (
                    "No banked fact matches this key in ANY session — "
                    "asserted absence after searching the whole "
                    "ledger, not an error. Answer 'not in memory'.")}

    collected.sort(key=lambda m: (_MATCH_TIER.get(m["matched_on"], 9),
                                  -m["_recency"], m.get("turn", 0)))
    truncated = len(collected) > max_matches
    matches = collected[:max_matches]
    for m in matches:
        m.pop("_recency", None)

    note = _CHAIN_NOTE if any(m["superseded_chains"] for m in matches) else ""
    forked, caveat = _annotate_lifecycle(matches, ledger_dir, renamed)
    if forked and not note:
        note = _FORK_NOTE
    note = " ".join(filter(None, (renamed, note, caveat)))
    journal = _annotate_authority(matches, ledger_dir)
    return {"key": key, "matches": matches, "found": True,
            **_ratification_journal_block(journal),
            "count": len(matches), "sessions_searched": len(order),
            **({"truncated": True, "total_matches": len(collected)}
               if truncated else {}),
            **({"has_conflict": True} if forked else {}),
            **({"note": note} if note else {})}


def _ratification_journal_block(journal) -> "dict[str, Any]":
    """The top-level ``ratification_journal`` surfacing block, shared
    by every ``why`` variant (TM-6) so degradation reads identically
    at any scope. Empty when the journal is healthy."""
    if not journal or not journal.get("degraded"):
        return {}
    return {"ratification_journal": {
        "degraded": True,
        "malformed_rows": journal["malformed_rows"],
        **({"error": journal["error"]} if journal.get("error") else {}),
        "quarantined": journal["quarantined"]}}


def _annotate_authority(matches: "list[dict[str, Any]]",
                        ledger_dir: Optional[str]) -> "dict[str, Any]":
    """Stamp each match with its authority AXES (PF-11 v2.1).

    Extraction basis is not authority (an assistant emits ``Decision:``
    markers routinely). The axes are reported SEPARATELY and never
    folded into one ordering:

    - ``authority`` — the source-provenance axis from the stamped
      SOURCE-ROLE. Facts predating tp/1.2 report ``legacy_unknown``;
      never owner-approved by age.
    - ``local_ratification`` — the local intent marker
      (``ratified``/``rejected``), present only when an event exists.
      Bookkeeping, not security evidence: the local CLI is not a
      human. ``degraded`` when the journal's integrity is uncertain.
    - ``owner_approval`` — always ``unavailable`` in v1: no trusted
      human channel exists, and no other axis substitutes for it.
    """
    from ..core.factid import OWNER_APPROVAL_UNAVAILABLE, derive_authority
    from .ratification import RATIFY, read_ratifications

    # No ledger_dir (doc-only callers): the authority axis still stamps
    # from the matches' own SOURCE-ROLE fields; the ratification axis
    # reads as an absent journal — a real zero, not degradation.
    if ledger_dir:
        journal = read_ratifications(ledger_dir)
        raw_state = journal.get("state", {})
    else:
        journal = {"state": {}, "malformed_rows": 0, "degraded": False,
                   "quarantined": 0}
        raw_state = {}
    state: dict[str, str] = raw_state if isinstance(raw_state, dict) else {}
    if state:  # an event may name the fact by an older id
        order = _names_of(ledger_dir)
        state = {**{fid: action for old, action in state.items()
                    for fid in order.renamed(old)[0]}, **state}
    for m in matches:
        fields = {str(f.get("key", "")).upper(): str(f.get("value", ""))
                  for f in m.get("fields") or []}
        fid = fields.get("FACT-ID", "").lower()
        role = fields.get("SOURCE-ROLE", "")
        roles_raw = fields.get("SOURCE-ROLES", "")
        if roles_raw:
            # TM-4: the evidence set is reported whole; multiple
            # distinct roles are NEVER collapsed to one
            occurrences = [x for x in roles_raw.split(",") if x]
            m["source_roles"] = occurrences
            distinct = {x.split("@")[0] for x in occurrences}
            m["authority"] = (derive_authority(next(iter(distinct))).value
                              if len(distinct) == 1 else "multiple")
        else:
            m["authority"] = derive_authority(role).value
        m["owner_approval"] = OWNER_APPROVAL_UNAVAILABLE
        if journal["degraded"]:
            # fail-closed: an uncertain journal confers nothing and
            # says so, per fact, so the degradation cannot hide
            m["local_ratification"] = "degraded"
            continue
        action = state.get(fid) if fid else None
        if action:
            m["local_ratification"] = ("ratified" if action == RATIFY
                                       else "rejected")
    return journal


def session_literals(doc: CTXDocument, sid: str) -> dict[str, Any]:
    """Every verbatim identifier banked in the ledger, turn-ordered.

    The bulk complement to per-id ``why``: on resume the natural question
    is "give me every exact id" (commit shas, PRs, versions, paths,
    domain ids) so the agent writes correct identifiers from the ledger
    instead of reconstructing them from a paraphrase.
    """
    rows = []
    for s in _sections(doc):
        if _kind_of(s) != "LITERAL":
            continue
        rows.append({
            "turn": _turn_of(s),
            "value": _kv(s, "VALUE"),
            "kind": _kv(s, "KIND"),
            "section": s.name,
        })
    rows.sort(key=lambda r: (r["turn"], r["section"]))
    return {"session": sid, "count": len(rows), "literals": rows}


def session_resume(ledger_dir: str = DEFAULT_LEDGER_DIR,
                   session: Optional[str] = None) -> dict[str, Any]:
    """One-call resume: gist + stakes trio + literals.

    The pull twin of the SessionStart injection — after a /clear where
    injection didn't land, or mid-session, this single read restores
    working state instead of chaining recall → decisions → why.
    Explicit ``session`` returns THAT session's gist and rows, with those
    that another session withdrew marked in both; the default returns the
    startup context (project rollup + latest gist), and leaves such rows out.
    """
    from .brief import brief as compose_brief
    from .live_set import unmarked_note

    doc, sid = load_session(ledger_dir, session)
    trio = session_decisions(
        doc, sid, ledger_dir=ledger_dir, current_only=not session)
    if session:
        gist = _since_gist(trio) + read_session_gist(ledger_dir, sid)
    else:
        gist = compose_brief(ledger_dir)
    lits = session_literals(doc, sid)
    # Rendered output: machine paths and session references from older
    # ledger rows are dropped here; the rows themselves never change.
    return _redact_rendered({
        "session": sid,
        "gist": gist.strip(),
        "decisions": trio["decisions"],
        "constraints": trio["constraints"],
        "failed_approaches": trio["failed_approaches"],
        "unmarked": unmarked_note(
            [row["kind"] for row in trio["unmarked"]], "in this session"),
        "literals": lits["literals"],
        "counts": {**trio["counts"], "literals": lits["count"]},
        # The brief of the default says this itself.
        **({"note": trio["note"]} if session and "note" in trio else {}),
    })


def _since_gist(trio: dict[str, Any]) -> str:
    """What to know before a stored gist: it was written at a checkpoint, and
    may list as current what another session withdrew since."""
    lines = []
    for key in ("decisions", "constraints", "failed_approaches", "unmarked"):
        for row in trio[key]:
            by = [(f"superseded by `{edge['fact_id']}`", edge["reason"])
                  for edge in row.get("superseded_by", ())]
            if "retracted" in row:
                by.append(("retracted", row["retracted"]["reason"]))
            for end in row.get("leads_to", ()):
                by.append((f"now `{end['fact_id']}`", end["text"])
                          if "retracted" not in end else
                          (f"then `{end['fact_id']}` retracted",
                           end["retracted"]["reason"]))
            if by:
                what = "; ".join(f"{how} ({why})" if why else how
                                 for how, why in by)
                lines.append(f"- {row['text']} [{what}]")
    if not lines:
        return ""
    return "\n".join([
        "## No longer current", "",
        "_This session holds these, and another one withdrew them. The gist "
        "below may still list them._", *lines, "", ""])


def _redact_rendered(value: Any) -> Any:
    """Every string in ``value`` through ``redact_public_text``."""
    from ..core.artifact_privacy import redact_public_text

    if isinstance(value, str):
        return redact_public_text(value)
    if isinstance(value, list):
        return [_redact_rendered(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_rendered(item) for key, item in value.items()}
    return value


def classify_read_path(rows, emission=None) -> dict[str, Any]:
    """Session-level read-path adoption from checkpoint journal rows.

    The event counters alone cannot answer the question two field
    reports raised — "did the agent ever query the ledger?" A session
    that never queried and a session packed before this telemetry
    existed BOTH produce ``raw_fallback_rate = None``, so "the read path
    is dead" is precisely the claim the rate hides.

    ``explicit_recall`` means a deliberate query (an MCP ``ctx/session_*``
    call or a ``ctxpack session`` command). SessionStart injection is
    the PUSH path and is deliberately not counted here: conflating the
    two would make the pull path look adopted in every session that
    merely started.

    ``emission`` — the per-session receipt fold from
    ``injection_log.fold_emission_receipts``. It splits the zero-recall
    bucket, which is otherwise very different sessions wearing one
    label. The split reports what the receipts PROVE, and only that:

    - ``with_emission`` — a receipt says a non-empty gist reached the
      hook's stdout.
    - ``emission_empty`` — a receipt says the hook ran and emitted
      nothing. This is the ONLY evidence of "no gist": it is proven by
      a receipt, never inferred.
    - ``emission_failed`` — a receipt says the emission attempt broke.
    - ``emission_unmeasured`` — no receipt exists (the fold is ``None``
      because the log is absent, or the session has no row — it may
      simply predate the log). Absence of a receipt never proves "no
      emission", and no timestamp is consulted: checkpoint timestamps
      can be backfilled and prove nothing about session start. There is
      deliberately no "no_emission" bucket.

    Receipt joining: v2 receipts carry the full session id and join
    exactly. Legacy v1 receipts carry only an 8-char prefix, which can
    collide; such a receipt joins ONLY when its prefix maps to exactly
    one session among the rows being classified — an ambiguous prefix
    leaves every colliding session unmeasured rather than attributing
    one session's receipt to another.

    Emission is not use. A session in ``with_emission`` was handed
    bytes; nothing here shows the model read or benefited from them
    (see ``ctxpack.core.states.Delivery``).

    The first three buckets partition the sessions; transcript_fallback
    overlaps them (a session may query the ledger AND still grep raw).
    """
    rows = list(rows)
    explicit = zero = untracked = fallback = 0
    with_emission = emission_empty = emission_failed = unmeasured = 0
    by_full = emission.get("by_full", {}) if emission is not None else {}
    by_prefix = (emission.get("by_prefix", {})
                 if emission is not None else {})
    # ambiguity map for legacy prefix receipts: how many DISTINCT full
    # sessions being classified share each 8-char prefix
    prefix_owners: dict = {}
    for row in rows:
        sid = str(row.get("session", ""))
        if sid:
            prefix_owners.setdefault(sid[:8], set()).add(sid)
    for row in rows:
        stats = row.get("stats") or {}
        if "ledger_reads" not in stats:
            untracked += 1          # packed before this counter existed
            continue
        if int(stats.get("ledger_reads") or 0) > 0:
            explicit += 1
        else:
            zero += 1
            sid = str(row.get("session", ""))
            outcome = None
            if emission is not None:
                outcome = by_full.get(sid)
                if outcome is None and sid:
                    prefix = sid[:8]
                    if (prefix in by_prefix
                            and len(prefix_owners.get(prefix, ())) == 1):
                        outcome = by_prefix[prefix]
            if outcome == "injected":
                with_emission += 1
            elif outcome == "failed":
                emission_failed += 1
            elif outcome == "empty":
                emission_empty += 1
            else:
                unmeasured += 1     # no receipt is not "no emission"
        if int(stats.get("transcript_greps") or 0) > 0:
            fallback += 1
    measured = explicit + zero
    return {
        "sessions_explicit_recall": explicit,
        "sessions_zero_recall": zero,
        "sessions_no_telemetry": untracked,
        "sessions_transcript_fallback": fallback,
        "sessions_zero_recall_with_emission": with_emission,
        "sessions_zero_recall_emission_empty": emission_empty,
        "sessions_zero_recall_emission_failed": emission_failed,
        "sessions_zero_recall_emission_unmeasured": unmeasured,
        "explicit_recall_rate": (round(explicit / measured, 3)
                                 if measured else None),
    }


def session_stats(ledger_dir: str = DEFAULT_LEDGER_DIR) -> dict[str, Any]:
    """Aggregate the checkpoint journal into the benefits report.

    Checkpoints are full re-packs, so the LAST journal row per session
    supersedes earlier ones; totals sum those. The headline is
    raw_fallback_rate: transcript greps / all past-session reads — the
    read path earning its keep means this trends toward 0.
    """
    journal = os.path.join(ledger_dir, "checkpoints.jsonl")
    rows: list[dict] = []
    try:
        with open(journal, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        raise _unresolved(
            ledger_dir, None, f"No checkpoint journal at {journal!r}")

    last_per_session: dict[str, dict] = {}
    for row in rows:
        last_per_session[str(row.get("session", ""))] = row

    totals: dict[str, Any] = {}
    for row in last_per_session.values():
        for key, value in (row.get("stats") or {}).items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
            elif isinstance(value, dict):
                # by-type counters (e.g. incident_types) merge key-wise
                bucket = totals.setdefault(key, {})
                for sub, count in value.items():
                    if isinstance(count, int):
                        bucket[sub] = bucket.get(sub, 0) + count

    ledger_reads = totals.get("ledger_reads", 0)
    greps = totals.get("transcript_greps", 0)
    fallback_rate = (round(greps / (ledger_reads + greps), 3)
                     if (ledger_reads + greps) else None)
    # Push-path emission record — {} means "not measured" (ledger predates
    # the injection log), never "never injected". The per-session receipt
    # fold joins zero-recall sessions to what their receipts prove
    # (injected / empty / failed); a session without a receipt stays
    # unmeasured — never "never given anything".
    from .injection_log import (
        check_session_starts,
        fold_emission_receipts,
        injection_stats,
    )
    startup_injection = injection_stats(ledger_dir)
    if startup_injection:
        # Best effort: whether each emitted start shows up in Claude Code's
        # transcript (seen / not seen / cannot tell), never whether the
        # model read it.
        startup_injection["transcript_check"] = check_session_starts(
            ledger_dir, rows)
    sessions_read_path = classify_read_path(
        last_per_session.values(), fold_emission_receipts(ledger_dir))

    latencies = [row["latency_ms"] for row in rows
                 if isinstance(row.get("latency_ms"), (int, float))]
    gists = [row["gist_bpe"] for row in last_per_session.values()
             if isinstance(row.get("gist_bpe"), int)]
    # identifier fidelity across the fold (feedback #7) — complements
    # raw_fallback_rate: recall says the id was found, fidelity says it was
    # found VERBATIM. `min` is the honest headline (the worst any checkpoint
    # ever did); rows before this feature carry no value and are skipped.
    fidelities = [row["literal_fidelity"] for row in rows
                  if isinstance(row.get("literal_fidelity"), (int, float))]

    return {
        "ledger_dir": ledger_dir,
        "sessions": len(last_per_session),
        "checkpoints": len(rows),
        "captured": {k: totals.get(k, 0) for k in (
            "decisions", "findings", "constraints", "failed_approaches",
            "errors", "files_changed", "tasks", "requests", "literals",
            "incidents")},
        "incident_types": totals.get("incident_types", {}),
        "read_path": {
            "ledger_reads": ledger_reads,
            "transcript_greps": greps,
            "raw_fallback_rate": fallback_rate,
            **sessions_read_path,
        },
        "startup_injection": startup_injection,
        "gist_bpe": {"latest_per_session": sorted(gists)} if gists else {},
        "identifier_fidelity": {
            "min": min(fidelities),
            "latest": fidelities[-1],
            "checkpoints_measured": len(fidelities),
        } if fidelities else {},
        "checkpoint_latency_ms": {
            "max": max(latencies), "mean": round(
                sum(latencies) / len(latencies), 1),
        } if latencies else {},
        "turns_packed": sum(
            row.get("turns", 0) for row in last_per_session.values()),
    }
