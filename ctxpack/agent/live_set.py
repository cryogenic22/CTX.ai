"""The live set: facts that are current.

One function, :func:`live_set_from_records`, decides what the project
gist, the session gist, and the brief render. A fact leaves the live
set when it is superseded, retracted, or stale. History stays in the
ledger; ``ctxpack session why`` still walks the chain.

A fact id is a content hash, so stating a withdrawn fact again gives the
same id. The last word counts: a supersession or a retraction applies only
when it came after every marked statement of its target
(:class:`~ctxpack.agent.fact_order.FactOrder`). Where the ledger does not
prove an order the fact stays live and ``unproven`` names the row.

Supersession ids are exact literals: a ``Supersedes:`` token must be
16 hex or 64 hex, and it matches a fact id only when the strings are
equal. In a mixed ledger a 16-hex token that is also a prefix of a
64-hex id (or the reverse) is ambiguous — it is flagged and not
applied. A unique prefix is not treated as a match.

Staleness (until plan milestone tracking lands) is an input, not a
clock. ``done_milestones`` names milestones or steps that are done.
A fact is stale only when it is explicitly scoped and every such
scope is in that set. A mention of a milestone is not a scope.
Explicit scope is one of:

- ``Constraint (M3 only):`` / ``Decision (milestone 3 only):`` /
  ``(step 4 only)`` before the colon
- a ``Scope:`` field on the fact (a ``Scope:`` line binds to the
  nearest preceding Decision or Constraint in the same turn)
- ``until|during|scoped to <milestone|step> <id>``
- ``<milestone|step> <id> will``

``in``, ``for``, and ``within`` do not scope a fact. Ids are compared
case-insensitively. A leading ``milestone`` / ``step`` word is
stripped, and ``m`` plus digits (``m4``) collapses to the digits. A
fact with no explicit scope is never stale. An empty
``done_milestones`` drops nothing, so ledgers that never declared a
supersession or a done milestone render as they do today.

A live DECISION or CONSTRAINT is *unmarked* when the parser took it from
ordinary prose and not from a marker line (see :func:`is_unmarked`). It
stays live and recallable, but callers must not render it as binding.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from ..core.factid import FactBasis
from ..core.supersession_dag import (
    Conflict,
    SupersessionEdge,
    SupersessionGraph,
    build_graph,
)
from .fact_order import Copy, FactOrder, Said

STAKES = frozenset({"DECISION", "CONSTRAINT", "FAILED-APPROACH"})
_ID_RE = re.compile(r"^[0-9a-f]{16}$|^[0-9a-f]{64}$")
_FACT_ID_RE = re.compile(
    r"(?im)^[ \t]*FACT-ID:[ \t]*([0-9a-fA-F]{64}|[0-9a-fA-F]{16})[ \t]*$")
_LEADING_MARKER_RE = re.compile(
    r"(?i)^(?:decision|conclusion|verdict|confirmed|constraint|invariant|"
    r"rejected|dead end)\s*:\s*")
_SCOPE_RE = re.compile(
    r"(?i)\b(?:until|during|scoped\s+to)\s+"
    r"(?:milestone|step)\s+([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"|\b(?:milestone|step)\s+([A-Za-z0-9][A-Za-z0-9._-]*)\s+will\b")
_PAREN_SCOPE_RE = re.compile(
    r"(?i)\(\s*(?:"
    r"(?:milestone|step)\s+([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"|m(\d+[A-Za-z0-9._-]*)"
    r")\s+only\s*\)")
ROLE_TURN_RE = re.compile(r"@(\d+)")  # SOURCE-ROLES: role@turn,role@turn
_MILESTONE_PREFIX_RE = re.compile(r"^(?:milestone|step)\s+")

_PRIMARY = {
    "DECISION": "DECISION",
    "CONSTRAINT": "RULE",
    "FAILED-APPROACH": "NOTE",
    "USER-REQUEST": "REQUEST",
    "FINDING": "FINDING",
    "RETRACT": "RETRACTS-FACT-ID",
}


@dataclass(frozen=True)
class FactView:
    fact_id: str
    kind: str
    text: str
    turn: int
    session: str = ""
    basis: str = ""
    scope: str = ""
    linked_fact_id: str = ""
    paths: str = ""
    unmarked: bool = False


@dataclass(frozen=True)
class Replacement:
    old_id: str
    new_id: str
    old_text: str
    new_text: str
    reason: str
    turn: int
    session: str = ""


@dataclass(frozen=True)
class AmbiguousRef:
    token: str
    matches: tuple[str, ...]
    renamed: bool = False  # a statement with this id was read to another one


@dataclass(frozen=True)
class ForkView:
    roots: tuple[str, ...]
    heads: tuple[tuple[str, str], ...]  # (fact_id, text)


@dataclass(frozen=True)
class Retraction:
    fact_id: str
    reason: str = ""
    session: str = ""
    turn: int = 0
    named: str = ""  # the older id of the fact that the line gives, if it does


@dataclass(frozen=True)
class LiveSet:
    facts: tuple[FactView, ...]
    replacements: tuple[Replacement, ...]
    conflicts: tuple[ForkView, ...]
    ambiguous: tuple[AmbiguousRef, ...]
    retractions: tuple[Retraction, ...]
    stale: tuple[FactView, ...]
    edges: tuple[SupersessionEdge, ...] = ()  # the supersessions that apply
    # (fact id, id that superseded it or "") of rows whose order is not proven
    unproven: tuple[tuple[str, str], ...] = ()
    unnamed: frozenset[str] = frozenset()  # retracted, and in no session file

    @property
    def retracted(self) -> tuple[tuple[str, str], ...]:
        """(fact_id, reason) pairs of the retractions to show."""
        return tuple((row.fact_id, row.reason) for row in self.retractions
                     if row.fact_id not in self.unnamed)

    @property
    def superseded(self) -> frozenset[str]:
        return frozenset(edge.base for edge in self.edges)

    @property
    def live_ids(self) -> frozenset[str]:
        return frozenset(f.fact_id for f in self.facts)

    @property
    def unmarked_ids(self) -> frozenset[str]:
        return frozenset(f.fact_id for f in self.facts if f.unmarked)


def is_unmarked(kind: str, basis: str, text: str) -> bool:
    """True for a DECISION or CONSTRAINT that no marker line stated.

    ``inferred`` rows are verb patterns. ``user_imperative`` rows are user
    sentences matched on wording, and the parser stamps a user's own
    ``Constraint:`` line with that basis too, so there the text decides. A
    row with no basis predates the field: unknown is not unmarked.
    """
    if kind not in ("DECISION", "CONSTRAINT"):
        return False
    if basis == FactBasis.INFERRED.value:
        return True
    if basis != FactBasis.USER_IMPERATIVE.value:
        return False
    from .transcript_parser import leads_with_marker
    return not leads_with_marker(text)


UNMARKED_TITLE = "Unmarked, not binding"


def unmarked_note(kinds: Sequence[str], scope: str) -> str:
    """One line counting unmarked candidates by kind and saying how to list
    them. Empty when there are none."""
    total = len(kinds)
    if not total:
        return ""
    user = sum(1 for kind in kinds if kind == "CONSTRAINT")
    return (
        f"_{UNMARKED_TITLE}: {total} candidate{'' if total == 1 else 's'} "
        f"{scope} without a `Decision:` or `Constraint:` marker "
        f"({user} from user turns, {total - user} from assistant turns). "
        f"List: `ctxpack session decisions --unmarked`._")


def unmarked_note_short(total: int) -> str:
    """The count and the command only, for a budget the full line strains."""
    return (f"_{UNMARKED_TITLE}: {total}. "
            f"List: `ctxpack session decisions --unmarked`._")


def normalize_milestone(token: str) -> str:
    """Canonical milestone/step id. ``Milestone 4``, ``m4``, and ``4`` agree."""
    text = " ".join(str(token or "").strip().lower().split())
    text = _MILESTONE_PREFIX_RE.sub("", text)
    if len(text) >= 2 and text[0] == "m" and text[1:].isdigit():
        text = text[1:]
    return text


def _add_scope(found: list[str], seen: set[str], raw: str) -> None:
    norm = normalize_milestone(raw)
    if norm and norm not in seen:
        seen.add(norm)
        found.append(norm)


def scope_ids(text: str, scope: str = "") -> tuple[str, ...]:
    """Explicit milestone/step ids, field first, then left to right."""
    found: list[str] = []
    seen: set[str] = set()
    for item in scope.split(","):
        _add_scope(found, seen, item)
    hits: list[tuple[int, str]] = []
    for match in _SCOPE_RE.finditer(text or ""):
        hits.append((match.start(), match.group(1) or match.group(2) or ""))
    for match in _PAREN_SCOPE_RE.finditer(text or ""):
        hits.append((match.start(), match.group(1) or match.group(2) or ""))
    hits.sort(key=lambda item: (item[0], item[1]))
    for _, raw in hits:
        _add_scope(found, seen, raw)
    return tuple(found)


def is_milestone_stale(
    text: str, done_milestones: Iterable[str], scope: str = "",
) -> bool:
    """True when every explicit scope is a done milestone or step."""
    done = {normalize_milestone(item) for item in done_milestones}
    done.discard("")
    if not done:
        return False
    scopes = scope_ids(text, scope=scope)
    if not scopes:
        return False
    return all(item in done for item in scopes)


def choice_was(text: str) -> str:
    """Old-choice rendering.

    A leading ``Decision:`` / ``Constraint:`` / ``Rejected:`` marker is
    removed so the banked line (marker included) is not repeated as a
    live bullet. The words of the choice stay. Negations are not
    touched: only that one leading marker is removed.
    """
    stripped = _LEADING_MARKER_RE.sub("", text or "", count=1).strip()
    return stripped or (text or "")


def resolve_supersedes_target(token: str, known_ids: Iterable[str]) -> dict[str, Any]:
    """Exact-literal resolution of a 16-hex or 64-hex fact id.

    Status is one of ``matched``, ``unmatched``, ``ambiguous``, ``invalid``.

    ``matched`` requires the token equal one known id and no id of the
    other width sharing that prefix. ``ambiguous`` is the mixed-ledger
    case (exact hit plus a longer/shorter sibling, several exact hits,
    or a prefix that would have to be guessed). A unique prefix of a
    longer id is ``ambiguous``, not ``matched``: exact-literal matching
    does not promote a prefix. ``unmatched`` is a well-formed id with
    no sibling and no exact hit — callers may still record it.
    """
    raw = str(token or "").strip().lower()
    if not _ID_RE.fullmatch(raw):
        return {"status": "invalid", "token": raw, "fact_id": "", "matches": ()}
    ids = sorted({str(item).strip().lower() for item in known_ids if str(item).strip()})
    exact = [item for item in ids if item == raw]
    if len(raw) == 16:
        related = [item for item in ids if len(item) == 64 and item.startswith(raw)]
    else:
        related = [item for item in ids if len(item) == 16 and raw.startswith(item)]
    if related or len(exact) > 1:
        matches = tuple(sorted(set(exact) | set(related)))
        return {"status": "ambiguous", "token": raw, "fact_id": "", "matches": matches}
    if len(exact) == 1:
        return {"status": "matched", "token": raw, "fact_id": exact[0], "matches": ()}
    return {"status": "unmatched", "token": raw, "fact_id": "", "matches": ()}


def iter_fact_ids(text: str) -> list[str]:
    """FACT-ID values in a ledger file, file order, lowercased."""
    return [match.group(1).lower() for match in _FACT_ID_RE.finditer(text or "")]


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clean(value: Any) -> str:
    return str(value or "").strip()


def numbered(get: Callable[[str], str], key: str) -> list[str]:
    """Key suffixes of the values that a row holds for ``key``: "" for the
    first one, then "-2", "-3". A reader that knows only ``key`` sees the
    first."""
    found: list[str] = []
    while get(key + (suffix := f"-{len(found) + 1}" if found else "")):
        found.append(suffix)
    return found


def named_targets(row: Mapping[str, Any]) -> list[str]:
    """The ids that the withdrawals of a record name."""
    return [_clean(target).lower() for target in (
        row.get("supersedes"), row.get("retracts"),
        *(more[0] for more in row.get("more") or ())) if target]


def said_at(get: Callable[[str], str]) -> dict[str, Any]:
    """The turns that a record needs beside ``turn``. ``get`` reads a field.

    ``restated`` is the last marked copy that followed a withdrawal in the
    same session. ``retired_at`` is the turn of the row's Supersedes line, or
    of its last Retracted line, where that is not the row's own turn.
    ``mentions`` are the turns that repeat the fact, a quote included.
    ``undated`` when the row does not give the turn of its Supersedes line.
    ``more`` are the targets after the first: id, reason, and turn or "".
    """
    mentions = [int(turn) for turn in ROLE_TURN_RE.findall(get("SOURCE-ROLES"))]
    turns = list(mentions) if get("RETRACTS-FACT-ID") else []
    if declared := get("SUPERSEDES-TURN"):
        turns.append(_as_int(declared))
    return {"restated": _as_int(get("RESTATED-TURN")),
            "retired_at": max(turns) if turns else None,
            "mentions": mentions,
            "undated": bool(get("SUPERSEDES-FACT-ID")) and not declared,
            "more": tuple(
                (get(f"SUPERSEDES-FACT-ID{suffix}").lower(),
                 get(f"SUPERSEDES-REASON{suffix}"),
                 get(f"SUPERSEDES-TURN{suffix}"))
                for suffix in numbered(get, "SUPERSEDES-FACT-ID")[1:]),
            "more_ambiguous": tuple(
                get(f"ID-AMBIGUOUS{suffix}")
                for suffix in numbered(get, "ID-AMBIGUOUS")[1:])}


def _cyclic(edges: Iterable[tuple[str, str]]) -> set[str]:
    """Ids on a cycle, or between two. Ids with no way in or out go first."""
    left = set(edges)
    while True:
        both = {base for base, _ in left} & {head for _, head in left}
        kept = {edge for edge in left if both.issuperset(edge)}
        if kept == left:
            return both
        left = kept


_Row = tuple[str, str]  # fact id, and the id that superseded it or ""
_Line = tuple[str, str]  # session, and the older id its line gives or ""


def _settle(
    retired: Mapping[_Row, Mapping[_Line, tuple[int, int]]],
    copies: Mapping[str, Sequence[Copy]],
    order: FactOrder,
) -> tuple[set[_Row], set[_Row], set[tuple[_Row, _Line]]]:
    """``(outlived, unproven, overtaken)``.

    The first two are the withdrawals that do not apply. ``retired`` gives the
    turn at which each session withdrew a fact, by its id or by an older one,
    with the last turn it may have been, and ``copies`` where it was stated. A
    copy stands unless some withdrawal came after it. A session's withdrawal
    that some copy came after is overtaken.
    """
    followed: set[tuple[str, Copy]] = set()
    overtaken: set[tuple[_Row, _Line]] = set()
    for row, turns in retired.items():
        for (session, named), at in turns.items():
            for copy in copies.get(row[0], ()):
                last = order.last(*row, (session, *at), copy, named)
                if last:
                    followed.add((row[0], copy))
                elif last is False:
                    overtaken.add((row, (session, named)))
    standing = {row[0] for row in retired if any(
        (row[0], copy) not in followed for copy in copies.get(row[0], ()))}
    outlived = {row for row, turns in retired.items()
                if all((row, line) in overtaken for line in turns)}
    unproven = {row for row in retired if row[0] in standing} - outlived
    # Facts that replaced each other in a ring: without a proof of which came
    # last, all stay.
    applied = {row for row in retired if row[1]} - outlived - unproven
    core = _cyclic(applied)
    unproven |= {row for row in applied if core.issuperset(row)}
    return outlived, unproven, overtaken


def open_forks(graph: SupersessionGraph, retracted: Iterable[str]) -> list[Conflict]:
    """Forks that two or more heads still contest once retracted ones left."""
    gone = set(retracted)
    left = [replace(conflict, heads=[h for h in conflict.heads if h not in gone])
            for conflict in graph.conflicts]
    return [conflict for conflict in left if len(conflict.heads) >= 2]


def select_live_set(
    facts: Sequence[FactView],
    edges: Sequence[SupersessionEdge],
    *,
    done_milestones: Iterable[str] = (),
    retractions: Sequence[Retraction] = (),
    ambiguous: Sequence[AmbiguousRef] = (),
    copies: Mapping[str, Sequence[Copy]] | None = None,
    order: Optional[FactOrder] = None,
    until: Mapping[tuple[_Row, _Line], int] | None = None,
) -> LiveSet:
    """Facts that are current: not superseded, not retracted, not stale.

    Linear replacements are returned once each under ``replacements``.
    An unresolved fork (two or more live heads) is returned under
    ``conflicts`` and is not collapsed into a single replacement.
    ``ambiguous`` refs are echoed for the caller to flag; they are not
    edges and drop nothing.

    ``copies`` says where each fact was stated and ``order`` which was said
    last. Without ``copies`` every row applies. ``until`` is the last turn at
    which a session may have withdrawn a fact, where its row does not say.
    """
    order = order or FactOrder()
    # One session's rows for a withdrawal count as its last one.
    retired: dict[_Row, dict[_Line, tuple[int, int]]] = {}
    for row, line, turn in [
            *(((edge.base, edge.head), (edge.session, edge.named), edge.turn)
              for edge in edges),
            *(((item.fact_id, ""), (item.session, item.named), item.turn)
              for item in retractions)]:
        turns = retired.setdefault(row, {})
        turn = max(turn, turns.get(line, (turn,))[0])
        turns[line] = turn, max(turn, (until or {}).get((row, line), turn))
    outlived, unproven, overtaken = _settle(retired, copies or {}, order)

    def _applies(row: _Row, line: _Line) -> bool:
        """Not dropped, and not a withdrawal that a later one repeats after
        the fact was stated again."""
        return row not in outlived and row not in unproven and (
            (row, line) not in overtaken
            or all((row, other) in overtaken for other in retired[row]))

    by_id: dict[str, FactView] = {}
    # A fact stated again after its withdrawal is dated by its last statement.
    again = {target for target, _by in outlived}
    for fact in sorted(facts, key=lambda f: (
            (not f.text, -order.place.get(f.session, -1), -f.turn)
            if f.fact_id in again else (False, 0, 0))):
        fid = _clean(fact.fact_id).lower()
        if not fid:
            continue
        # First writer wins so a repeated id keeps the earliest text. A copy
        # stated with a marker replaces an unmarked one whole, so where the
        # unmarked copy stands cannot change the order of the marked rows.
        held = by_id.get(fid)
        if held is None or (held.unmarked and fact.basis
                            and not fact.unmarked):
            by_id[fid] = FactView(
                fact_id=fid,
                kind=_clean(fact.kind).upper(),
                text=fact.text or "",
                turn=_as_int(fact.turn),
                session=_clean(fact.session),
                basis=_clean(fact.basis),
                scope=_clean(fact.scope),
                paths=_clean(fact.paths),
                linked_fact_id=_clean(fact.linked_fact_id).lower(),
                unmarked=fact.unmarked,
            )

    norm_edges: list[SupersessionEdge] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for edge in edges:
        base = _clean(edge.base).lower()
        head = _clean(edge.head).lower()
        if (not base or not head or base == head
                or not _applies(
                    (base, head), (edge.session, edge.named))):
            continue
        key = (base, head, edge.reason or "")
        if key in seen_edges:
            continue
        seen_edges.add(key)
        norm_edges.append(SupersessionEdge(
            base=base,
            head=head,
            turn=_as_int(edge.turn),
            reason=edge.reason or "",
            session=_clean(edge.session),
            named=edge.named,
        ))
    norm_edges.sort(key=lambda e: (e.turn, e.base, e.head, e.session, e.reason))

    withdrawn: dict[str, Retraction] = {}
    for item in retractions:
        if _applies((item.fact_id, ""), (item.session, item.named)):
            withdrawn.setdefault(item.fact_id, item)

    graph = build_graph(norm_edges)
    conflict_ids: set[str] = set()
    forks: list[ForkView] = []
    for conflict in open_forks(graph, withdrawn):
        conflict_ids.update(conflict.facts)
        heads = tuple(
            (hid, by_id[hid].text if hid in by_id else "")
            for hid in conflict.heads)
        forks.append(ForkView(roots=tuple(conflict.roots), heads=heads))

    dropped = set(graph.superseded) | withdrawn.keys()

    stale: list[FactView] = []
    live: list[FactView] = []
    for fid in sorted(by_id):
        fact = by_id[fid]
        if fact.kind not in STAKES:
            continue
        if fid in dropped:
            continue
        if is_milestone_stale(fact.text, done_milestones, scope=fact.scope):
            stale.append(fact)
            continue
        live.append(fact)
    live.sort(key=lambda f: (f.session, f.turn, f.kind, f.fact_id))
    stale.sort(key=lambda f: (f.session, f.turn, f.kind, f.fact_id))

    # Bases that a fact still standing replaced: only that one is the choice.
    replaced = {edge.base for edge in norm_edges if edge.head not in withdrawn}
    replacements: list[Replacement] = []
    for edge in norm_edges:
        if edge.base in conflict_ids or edge.head in conflict_ids:
            continue
        if edge.head in withdrawn and edge.base in replaced:
            continue
        old = by_id.get(edge.base)
        new = by_id.get(edge.head)
        replacements.append(Replacement(
            old_id=edge.base,
            new_id=edge.head,
            old_text=old.text if old else "",
            new_text=new.text if new else "",
            reason=edge.reason,
            turn=edge.turn,
            session=edge.session or (new.session if new else ""),
        ))

    amb = tuple(sorted(
        (replace(a, token=a.token.lower(), matches=tuple(sorted(a.matches)))
         for a in ambiguous),
        key=lambda a: (a.token, a.matches),
    ))
    # Dedup identical ambiguous refs.
    dedup_amb: list[AmbiguousRef] = []
    seen_amb: set[tuple[str, tuple[str, ...]]] = set()
    for ref in amb:
        ref_key = (ref.token, ref.matches)
        if ref_key in seen_amb:
            continue
        seen_amb.add(ref_key)
        dedup_amb.append(ref)

    return LiveSet(
        facts=tuple(live),
        replacements=tuple(replacements),
        conflicts=tuple(forks),
        ambiguous=tuple(dedup_amb),
        retractions=tuple(withdrawn[fid] for fid in sorted(withdrawn)),
        stale=tuple(stale),
        edges=tuple(norm_edges),
        unproven=tuple(sorted(row for row in unproven if row[0] not in dropped)),
    )


def live_set_from_records(
    records: Sequence[dict[str, Any]],
    *,
    done_milestones: Iterable[str] = (),
    order: Optional[FactOrder] = None,
) -> LiveSet:
    """Build the live set from flat section/entity records.

    This is the function the project gist, the session gist, and the
    brief call. Each record may carry ``fact_id``, ``kind``, ``text``,
    ``turn``, ``session``, ``basis``, ``supersedes``,
    ``supersedes_reason``, ``retracts``, ``retract_reason``, and
    ``ambiguous`` (``token\\tmatch,match``), and the turns of
    :func:`said_at`. A row with ``copy`` states a fact whose text is gone.
    Callers that read a ledger use :func:`ledger_live_set`, which adds such
    rows and fills ``order``.
    """
    facts: list[FactView] = []
    edges: list[SupersessionEdge] = []
    retractions: list[Retraction] = []
    ambiguous: list[AmbiguousRef] = []
    # Where each fact was stated: marked copies, else the unmarked ones. A
    # row without text says who superseded a fact, and states nothing.
    copies: dict[bool, dict[str, list[Copy]]] = {False: {}, True: {}}
    texts: dict[str, str] = {}
    until: dict[tuple[_Row, _Line], int] = {}
    order = order or FactOrder()
    first = _first_turns(records)

    def _meant(target: str) -> list[tuple[str, str]]:
        """The facts that a line which names ``target`` withdraws, each with
        ``target`` where that is an older id of it. An id that some session
        still states keeps meaning that statement too."""
        now, unsure = order.renamed(target)
        if unsure is not None:
            ambiguous.append(AmbiguousRef(target, unsure, renamed=True))
        found = [(fid, target) for fid in sorted(now) if fid in first]
        return ([(target, "")] if target in first or not found else []) + found
    for row in records:
        kind = _clean(row.get("kind")).upper()
        fid = _clean(row.get("fact_id")).lower()
        turn = _as_int(row.get("turn"))
        session = _clean(row.get("session"))
        said = max(turn, _as_int(row.get("restated")))
        at = row.get("retired_at")
        retired_at = turn if at is None else _as_int(at)
        text = str(row.get("text") or "")
        base = _clean(row.get("supersedes")).lower()
        mentions = row.get("mentions") or ()
        may_be = 0
        for target, reason, dated in [
                *([(base, row.get("supersedes_reason"),
                    None if row.get("undated") else retired_at)] if base else ()),
                *((target, reason, _as_int(at) if at else None)
                  for target, reason, at in row.get("more") or ())]:
            meant = _meant(target)
            if dated is None:
                holders = {stem: at for name, _ in meant
                           for stem, at in first.get(name, {}).items()}
                dated, last = order.overrides(
                    session, target, fid, turn, mentions,
                    holders[session] if [*holders] == [session] else 0)
                until.update((((name, fid), (session, named)), last)
                             for name, named in meant)
                # The line follows a statement of its own fact.
                said, may_be = max(said, dated), max(may_be, last)
            edges.extend(SupersessionEdge(
                base=name, head=fid, turn=dated, reason=_clean(reason),
                session=session, named=named,
            ) for name, named in meant if fid and name != fid)
        copy = row.get("copy") or (
            Copy(session, said, max(mentions, default=0), may_be) if text else None)
        if fid and kind != "RETRACT" and copy:
            texts.setdefault(fid, text)
            copies[is_unmarked(kind, _clean(row.get("basis")), texts[fid])
                   ].setdefault(fid, []).append(copy)
        if fid and kind in STAKES and not row.get("copy"):
            facts.append(FactView(
                fact_id=fid,
                kind=kind,
                text=text,
                turn=said,
                session=session,
                basis=_clean(row.get("basis")),
                scope=_clean(row.get("scope")),
                paths=_clean(row.get("paths")),
                linked_fact_id=_clean(row.get("linked")).lower(),
                unmarked=is_unmarked(kind, _clean(row.get("basis")), text),
            ))
        target = _clean(row.get("retracts")).lower()
        for name, named in _meant(target) if target else ():
            retractions.append(Retraction(
                name, _clean(row.get("retract_reason")), session, retired_at,
                named))
        for amb in (row.get("ambiguous"), *(row.get("more_ambiguous") or ())):
            token, _, rest = _clean(amb).partition("\t")
            matches = tuple(part for part in rest.split(",") if part)
            if token:
                ambiguous.append(AmbiguousRef(token.lower(), matches))
    return select_live_set(
        facts,
        edges,
        done_milestones=done_milestones,
        retractions=retractions,
        ambiguous=ambiguous,
        copies={**copies[True], **copies[False]},
        order=order,
        until=until,
    )


def _first_turns(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Fact id to each session that holds the fact, with the first turn there."""
    first: dict[str, dict[str, int]] = {}
    for row in records:
        if row.get("text") or row.get("copy"):
            session = _clean(row.get("session"))
            turns = first.setdefault(_clean(row.get("fact_id")).lower(), {})
            turns[session] = min(_as_int(row.get("turn")), *(row.get("mentions") or ()),
                                 turns.get(session, _as_int(row.get("turn"))))
    return first


def event_records(events: Iterable[Mapping[str, Any]],
                  order: Optional[FactOrder] = None) -> list[dict[str, Any]]:
    """Records of the withdrawals in event rows, which outlast a session file,
    and with ``order`` of the statements whose session has no text in use. A
    row with an odd value is left out."""
    records: list[dict[str, Any]] = []
    for row in events:
        detail = row.get("detail")
        detail = detail if isinstance(detail, dict) else {}
        target = _clean(row.get("fact_id")).lower()
        by = _clean(detail.get("by")).lower()
        turn = row["turn"] if isinstance(row.get("turn"), int) else 0
        session = str(row.get("session") or "")
        record = {"turn": turn, "session": session}
        reason = str(detail.get("reason") or "")
        event = row.get("event")
        if event == "fact_superseded" and target and by and target != by:
            records.append({**record, "fact_id": by,
                            "supersedes": target, "supersedes_reason": reason,
                            "undated": bool(order and order.lost_text(session))})
        elif event == "fact_retracted" and target:
            records.append({**record, "retracts": target, "retract_reason": reason})
        elif event == "fact_asserted" and target and order and (
                copy := order.copy(session, target, turn)):
            records.append({
                **record, "fact_id": target, "kind": str(detail.get("kind")),
                "basis": str(detail.get("basis")), "copy": copy})
    return records


def ledger_live_set(
    ledger_dir: str,
    records: Sequence[dict[str, Any]],
    *,
    done_milestones: Iterable[str] = (),
    session: str = "",
    said: Optional[Said] = None,
    withdrew: Optional[Said] = None,
    renamed: Sequence[Mapping[str, Any]] = (),
) -> LiveSet:
    """:func:`live_set_from_records` with the order the ledger records, and
    with what events.jsonl adds to ``records``, those of the session files.

    Every reader of a whole ledger calls this, so they agree on what is
    current: a session whose file is gone or cannot be read counts with its
    statements and its withdrawals for all of them. ``session`` is a checkpoint
    that is not in the journal yet, ``said`` and ``withdrew`` are its times
    from the parser, and ``renamed`` the ids that it changes.
    """
    order = FactOrder(
        ledger_dir, session=session, said=said, withdrew=withdrew,
        renamed=renamed,
        read={_clean(row.get("session")) for row in records
              if row.get("text") or row.get("kind") == "RETRACT"})
    live = live_set_from_records(
        [*records, *event_records(order.events(), order)],
        done_milestones=done_milestones, order=order)
    # Facts that only events.jsonl names decide what is current, but there is
    # nothing to say about them.
    named = {fid for row in records
             for fid in (row.get("fact_id"), *named_targets(row))}
    named |= {fid for target in named if target for fid in order.renamed(target)[0]}
    return replace(
        live,
        replacements=tuple(row for row in live.replacements if row.old_id in named),
        conflicts=tuple(fork for fork in live.conflicts
                        if any(head in named for head, _text in fork.heads)),
        unproven=tuple(row for row in live.unproven if row[0] in named),
        unnamed=frozenset(item.fact_id for item in live.retractions) - named)


def unproven_line(target: str, by: str) -> str:
    """Says that a withdrawal was not applied, and why."""
    what = f"`{by}` replaced it" if by else "it was withdrawn"
    return (f"- `{target}` stays current: a row says {what}, but the ledger "
            f"does not prove that this came last.")


def ambiguous_line(ref: AmbiguousRef) -> str:
    """Says that a withdrawal was not applied to every fact it may mean."""
    joined = ", ".join(f"`{match}`" for match in ref.matches) or "(none)"
    if ref.renamed:
        return (f"- `{ref.token}` is an old id. Its statement was read again "
                f"and it is not certain which fact it is now: {joined}. A line "
                f"that names the old id is not applied there.")
    return f"- `{ref.token}` matches {joined}; not applied."


def render_live_preamble(live: LiveSet) -> list[str]:
    """Markdown lines for conflicts, changed choices, and flags.

    Empty when the live set has nothing to surface, so a ledger with no
    supersession renders exactly as before. The previous choice is shown
    without its leading marker (see :func:`choice_was`); the new choice
    is the full banked sentence.
    """
    lines: list[str] = []
    if live.ambiguous or live.unproven:
        lines.append("")
        lines.append("## Supersession unresolved")
        lines.extend(map(ambiguous_line, live.ambiguous))
        lines.extend(unproven_line(*row) for row in live.unproven)
    if live.conflicts:
        lines.append("")
        lines.append("## Conflicts (unresolved fork)")
        for fork in live.conflicts:
            roots = ", ".join(f"`{root}`" for root in fork.roots) or "(none)"
            lines.append(
                f"- unresolved fork of {roots}; neither head supersedes the other.")
            for hid, text in fork.heads:
                shown = text if text else "(text not in this ledger)"
                lines.append(f"  - `{hid}`: {shown}")
    if live.replacements:
        lines.append("")
        lines.append("## Changed choices")
        for repl in live.replacements:
            reason = f" — {repl.reason}" if repl.reason else ""
            lines.append(f"- `{repl.old_id}` → `{repl.new_id}`{reason}")
            was = choice_was(repl.old_text) if repl.old_text else "(not in ledger)"
            now = repl.new_text if repl.new_text else "(not in ledger)"
            lines.append(f"  - was: {was}")
            lines.append(f"  - now: {now}")
    if live.retracted:
        lines.append("")
        lines.append("## Retracted")
        for fid, reason in live.retracted:
            suffix = f" — {reason}" if reason else ""
            lines.append(f"- `{fid}` withdrawn{suffix}.")
    if live.stale:
        lines.append("")
        n = len(live.stale)
        noun = "item" if n == 1 else "items"
        lines.append(
            f"_Dropped {n} stale {noun} scoped to a done milestone._")
    return lines


def _efield(entity: Any, key: str) -> str:
    want = key.upper()
    for field in getattr(entity, "fields", ()) or ():
        if str(getattr(field, "key", "")).upper() == want:
            return str(getattr(field, "value", "") or "")
    return ""


def records_from_entities(entities: Iterable[Any], *, session: str = "") -> list[dict[str, Any]]:
    """Flat records for :func:`live_set_from_records` from IR entities."""
    out: list[dict[str, Any]] = []
    for entity in entities:
        name = str(getattr(entity, "name", "") or "")
        kind = name.rsplit("-", 1)[0] if name else ""
        sources = getattr(entity, "sources", None) or []
        turn = sources[0].turn if sources else 0
        primary = _PRIMARY.get(kind, "")
        text = _efield(entity, primary) if primary else ""
        if not text:
            for field in getattr(entity, "fields", ()) or ():
                fkey = str(getattr(field, "key", "")).upper()
                if fkey in {"TURN", "SRC", "FACT-ID", "BASIS", "STATUS",
                            "EXTRACTOR", "SOURCE-ROLE", "SOURCE-ROLES"}:
                    continue
                text = str(getattr(field, "value", "") or "")
                if text:
                    break
        out.append({
            "fact_id": _efield(entity, "FACT-ID").lower(),
            "kind": kind,
            "text": text,
            "turn": turn,
            "session": session,
            "basis": _efield(entity, "BASIS"),
            "supersedes": _efield(entity, "SUPERSEDES-FACT-ID").lower(),
            "supersedes_reason": _efield(entity, "SUPERSEDES-REASON"),
            "retracts": _efield(entity, "RETRACTS-FACT-ID").lower(),
            "retract_reason": _efield(entity, "REASON") if kind == "RETRACT" else "",
            "ambiguous": _efield(entity, "ID-AMBIGUOUS"),
            "scope": _efield(entity, "SCOPE"),
            "paths": _efield(entity, "PATHS"),
            "linked": _efield(entity, "LINKED-FACT-ID").lower(),
            **said_at(partial(_efield, entity)),
        })
    return out


def stakes_ids(live: LiveSet) -> frozenset[str]:
    return frozenset(fact.fact_id for fact in live.facts)


# Re-export for callers that already imported Conflict.
__all__ = [
    "STAKES",
    "AmbiguousRef",
    "Conflict",
    "FactView",
    "ForkView",
    "LiveSet",
    "Replacement",
    "Retraction",
    "UNMARKED_TITLE",
    "ambiguous_line",
    "choice_was",
    "event_records",
    "is_milestone_stale",
    "is_unmarked",
    "iter_fact_ids",
    "ledger_live_set",
    "live_set_from_records",
    "named_targets",
    "normalize_milestone",
    "numbered",
    "open_forks",
    "records_from_entities",
    "render_live_preamble",
    "resolve_supersedes_target",
    "said_at",
    "scope_ids",
    "select_live_set",
    "stakes_ids",
    "unmarked_note",
    "unmarked_note_short",
    "unproven_line",
]
