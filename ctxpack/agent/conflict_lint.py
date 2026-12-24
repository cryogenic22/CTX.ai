"""Checkpoint-time decision-conflict lint — drift governance.

Ratified contract: precision-first — deterministic, checkpoint-time,
SILENT unless the match is exact, because a lint that cries wolf gets
ignored, and an ignored governance signal is worse than none. The goal
is "never change decisions silently", not "never change decisions":
the override path is a sentence-leading ``Supersedes: <fact_id> —
<reason>`` line directly after the Decision: line (parsed into
SUPERSEDES-FACT-ID / SUPERSEDES-REASON by the transcript parser).

Ratified scope, generic cases only — ctx stays domain-blind:

1. ``constraint_collision`` — a canonical ``Decision:`` in the current
   session shares an exact contiguous content phrase (5-word n-gram
   containing at least one content token) with a banked CONSTRAINT.
   Full-text containment was rejected: the flagship drift case
   ("Decision: run the $60 full pass now" vs "Do not run the $60 full
   pass until cost reporting is fixed") contains neither text in the
   other — the shared phrase is the exact evidence.
2. ``protected_subject`` — the decision touches a subject the REPO
   declared protected in ``.claude/ctx/protected.json`` (KP_SDLC
   declares "structural floor"; ctx only matches declared phrases).
3. same-key/different-value is ratified but has NO PRODUCER yet: fact
   keys today are only literal kinds (git_sha, path, ...), where
   same-key/different-value is normal, and unkeyed prose facts revise
   through the future supersession DAG (spec §4). The case lands with
   the first keyed producer (``tool_observed`` knobs).

Comparison base: constraints banked by sessions that first-checkpointed
EARLIER in journal order, plus the current session's own STRICTLY
EARLIER turns — so a session's conflict rows are stable no matter when
its events block is re-materialized, and no decision is ever flagged
against text from its own or a later turn (same-turn is exposition,
later-turn would be a retroactive conflict from future text).

Lifecycle: a row whose decision, or whose constraint, a later fact
superseded or retracted stays as audit trail but is resolved, with a
reason naming that later fact. A row clears only on proof; anything that
cannot be proven leaves it open:

- Reason: the parser stores a reason only beside the id it was given for.
  A ledger from an older version may pair them wrongly, so a session's
  retirements are read from its journal row (``retirements``: ids, turn
  and time, written since this rule exists), never from the ledger alone.
- Order inside one session: the retirement's turn is after the last turn
  that stated the fact.
- Order across sessions: the retirement's recorded time is after the last
  checkpoint of every other session holding the fact, wherever that
  session stands in the journal. Journal order proves nothing here, since
  sessions are resumed and run side by side. A checkpoint with a pinned
  date records no clock time, so its session proves nothing either.
- The retiring fact was not itself superseded or retracted since.

So retiring a fact, then checkpointing an older session that holds it
again, reopens the row, even if that session only mentioned it before.
The journal row commits a checkpoint. One killed before its row changes
nothing here, as if it had not run, and one killed after it counts in
full, with the time of that row. A ledger whose text is not what its
latest row records, because it was edited or an older version was killed
while writing it, proves no order.

Retirements themselves are read from this session and sessions earlier in
journal order only. Times come from the machines that wrote them and are
trusted as recorded.

Lint scope guard: only canonical ``Decision:``-marked facts are linted.
Verb-inferred decisions are the measured junk class and alias markers
(Verdict:/Conclusion:) are self-assessments — linting them would cry
wolf.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from functools import partial
from typing import Callable, Mapping, Optional, Sequence

from .live_set import ROLE_TURN_RE, numbered, resolve_supersedes_target
from .transcript_parser import decision_marker

NGRAM_WORDS = 5
MIN_PHRASE_CHARS = 18
MAX_ROWS = 24  # sanity bound; the gist renders fewer


def _lifecycle_keys(get) -> "list[tuple[str, str, str]]":
    """The (id, reason) field pairs of a row that retire an earlier fact, and
    the verb."""
    return [*((f"SUPERSEDES-FACT-ID{suffix}", f"SUPERSEDES-REASON{suffix}",
               "superseded") for suffix in numbered(get, "SUPERSEDES-FACT-ID")),
            ("RETRACTS-FACT-ID", "REASON", "retracted")]


_TOKEN_RE = re.compile(r"[a-z0-9$%.]+")

# Tokens that carry meaning on their own — a shared n-gram made only of
# glue words is not evidence
_GLUE = frozenset(
    "the a an and or of to in for on with is are was were be been being "
    "it this that these those as at by from into over under after before "
    "we i you they he she our your their its not no do does did done "
    "will would should could can may might must have has had if then "
    "than so such only also just because until unless".split())


def _tokens(text: str) -> "list[str]":
    return _TOKEN_RE.findall(str(text).lower())


def _content_token(tok: str) -> bool:
    if tok in _GLUE:
        return False
    return len(tok) >= 5 or any(c.isdigit() for c in tok) or "$" in tok


def _shared_phrase(a: "list[str]", b: "list[str]") -> str:
    """First contiguous NGRAM_WORDS-gram present in both token streams
    that carries a content token and enough characters — '' if none.
    Deterministic: b is scanned left to right."""
    n = NGRAM_WORDS
    if len(a) < n or len(b) < n:
        return ""
    grams_a = {tuple(a[i:i + n]) for i in range(len(a) - n + 1)}
    for i in range(len(b) - n + 1):
        g = tuple(b[i:i + n])
        if g not in grams_a:
            continue
        if not any(_content_token(t) for t in g):
            continue
        phrase = " ".join(g)
        if len(phrase) >= MIN_PHRASE_CHARS:
            return phrase
    return ""


def load_protected_subjects(out_dir: str) -> "list[dict]":
    """Repo-declared protected subjects (.claude/ctx/protected.json).
    Accepts {"subjects": [{"phrase": ..., "reason": ...}, ...]} or a
    bare list; unparseable file → no subjects (never crash a hook)."""
    path = os.path.join(out_dir, "protected.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    raw = data.get("subjects", []) if isinstance(data, dict) else data
    subjects: "list[dict]" = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            phrase, reason = item, ""
        elif isinstance(item, dict) and item.get("phrase"):
            phrase, reason = str(item["phrase"]), str(item.get("reason", ""))
        else:
            continue
        toks = _tokens(phrase)
        if toks and (len(toks) >= 2 or len(phrase) >= 8):
            subjects.append({"phrase": phrase, "tokens": toks,
                             "reason": reason[:200]})
    return subjects


def _field(entity, key: str) -> str:
    return next((f.value for f in entity.fields if f.key == key), "")


def _contains(haystack: "list[str]", needle: "list[str]") -> bool:
    n = len(needle)
    return any(haystack[i:i + n] == needle
               for i in range(len(haystack) - n + 1))


def _when(text: object) -> "Optional[datetime]":
    """A recorded time that can be compared, or None (no zone, no time)."""
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else None


class _Lifecycle:
    """Who stated and who retired each fact, across sessions.

    Sessions are numbered; ``ends`` holds the time by which everything in
    a session had been said, None where that is unknown (always so for
    the current session). ``stated`` maps a fact to the last turn that
    stated it in each session, -1 where the turn is unknown. The entry
    for "" stands for ledgers that cannot be read: they may hold any
    fact. A retirement's position is (session, turn, time)."""

    def __init__(self, renamed: "Callable[[str], dict[str, set[int]]]" = (
            lambda target: {})) -> None:
        # The new ids of an old one, each with the sessions that changed it
        self.renamed = renamed
        self.ends: "dict[int, Optional[datetime]]" = {}
        self.stated: "dict[str, dict[int, int]]" = {"": {}}
        self.undone: "dict[str, set[str]]" = {}
        self.retirements: "list[tuple[tuple, str, str, str]]" = []

    def note(self, get, session: int, turn: int) -> None:
        """Record one fact; ``get`` reads a field by key."""
        fid = get("FACT-ID").lower()
        if not fid:
            return
        if turn >= 0:
            turn = max([turn, *map(int, ROLE_TURN_RE.findall(
                get("SOURCE-ROLES")))])
        # Two spellings of one fact share an id; an unknown turn stays so
        last = self.stated.setdefault(fid, {})
        prior = last.get(session, turn)
        last[session] = max(prior, turn) if min(prior, turn) >= 0 else -1
        # Whatever this fact may retire, reason or not: enough to doubt a
        # retirement, never enough to make one. Widths are compared on 16
        # hex because a doubt needs no exact match.
        targets = [get(id_key) for id_key, _, _ in _lifecycle_keys(get)]
        for suffix in numbered(get, "ID-AMBIGUOUS"):
            targets += get(f"ID-AMBIGUOUS{suffix}").replace("\t", ",").split(",")
        for target in filter(None, targets):
            for name in (target.lower(), *self.renamed(target.lower())):
                self.undone.setdefault(name[:16], set()).add(fid)

    def names(self, target: str, fact_id: str) -> bool:
        """Does ``target`` name the fact: by its id, or by an older one that
        every session which states the fact had for it?"""
        return target == fact_id or bool(self.stated.get(fact_id)) and set(
            self.stated[fact_id]) <= self.renamed(target).get(fact_id, set())

    def retire(self, get, at: tuple, target: str) -> None:
        """Record that the fact ``get`` reads retired ``target``."""
        for id_key, reason_key, verb in _lifecycle_keys(get):
            reason = get(reason_key).strip()
            if (get(id_key).lower() == target and reason
                    and not get("ID-AMBIGUOUS")):
                by = get("FACT-ID").lower()
                self.retirements.append(
                    (at, target, by, f"{verb} by {by}: {reason}"))

    def _before(self, fact_id: str, at: tuple) -> bool:
        """Every known statement of the fact is proven earlier than at."""
        session, turn, when = at
        for other, last in self.stated.get(fact_id, {}).items():
            end = self.ends.get(other)
            if not (0 <= last < turn if other == session
                    else end and when and end < when):
                return False
        return True

    def retired(self, fact_id: str) -> str:
        """How a fact provably left the standing set, naming the first
        fact that retired it. '' if it stands, or may stand."""
        fid = fact_id.lower()
        proven = [
            (at[:2], how) for at, target, by, how in self.retirements
            if self.names(target, fid) and self._before(fid, at) and self._before("", at)
            and all(self._before(q, at) for q in self.undone.get(by[:16], ()))]
        if not proven or resolve_supersedes_target(
                fid, self.stated)["status"] != "matched":
            return ""
        return min(proven)[1]


def _as_recorded(path: str, digest: object) -> bool:
    """The file holds the text its latest row names. A row without a
    sha256 is trusted as recorded."""
    from .ledger import text_digest

    try:
        return digest is None or digest == text_digest(path)
    except OSError:
        return False


def _journal_ends(out_dir: str) -> "tuple[dict, dict, dict]":
    """Per ledger stem: the time of its latest checkpoint (None when not
    every row has a clock time), and its last row's retirements and
    sha256."""
    from .ledger import iter_checkpoint_rows, stem_on_disk

    rows = list(iter_checkpoint_rows(out_dir))
    ends: "dict[str, Optional[datetime]]" = {}
    retirements: "dict[str, object]" = {}
    digests: "dict[str, object]" = {}
    stems: "dict[str, str]" = {}
    for row in rows:
        sid = str(row.get("session", "") or "")
        if sid not in stems:
            stems[sid] = stem_on_disk(out_dir, sid)
        stem = stems[sid]
        # latency_ms is written only beside a clock time. Otherwise ts may
        # be a pinned date or the session's first timestamp.
        when = _when(row.get("ts")) if "latency_ms" in row else None
        prior = ends.get(stem, when)
        ends[stem] = max(prior, when) if prior and when else None
        retirements[stem] = row.get("retirements")
        digests[stem] = row.get("sha256")
    try:
        with open(os.path.join(out_dir, "checkpoints.jsonl"), "rb") as handle:
            if sum(1 for line in handle if line.strip()) != len(rows):
                return {}, retirements, digests  # a damaged row may be the latest
    except OSError:
        return {}, retirements, digests
    return ends, retirements, digests


def _banked_constraints(
        out_dir: str,
        current_session_id: str,
        life: _Lifecycle,
        meta: "Optional[dict]" = None,
        places: "Optional[dict[str, int]]" = None,
) -> "tuple[list[tuple[str, str, str, None, bool]], int]":
    """(fact_id, src, text, turn=None, unmarked) for constraints of sessions
    that first-checkpointed earlier than the current one (journal order), and
    the current session's number in ``life``, which is filled from every
    other ledger here: a later session cannot clear a row, but a fact it
    states again stands again.
    turn is None because cross-session constraints are durable memory —
    they apply to every turn of the current session. An unreadable
    ledger is skipped fail-open and counted in meta['ledgers_skipped']
    so a silent coverage gap is visible in the journal. ``places`` is filled
    with the number of each session."""
    from .live_set import is_unmarked
    from .ledger import (
        _kind_of,
        _kv,
        _primary_value,
        _sections,
        _turn_of,
        committed_paths,
        ctx_path,
        journal_session_order,
        ledger_stem,
        legacy_stem,
        list_session_stems,
        read_session_document,
        stem_on_disk,
    )

    order = journal_session_order(out_dir)
    try:
        current_stem = ledger_stem(current_session_id) if current_session_id else ""
    except Exception:  # noqa: BLE001 — an unsafe id simply is not in the journal
        current_stem = ""
    legacy = legacy_stem(current_session_id) if current_session_id else ""
    cut = None
    if current_stem and current_stem in order:
        cut = order.index(current_stem)
    elif legacy and legacy in order:
        cut = order.index(legacy)
    elif current_session_id and current_session_id in order:
        cut = order.index(current_session_id)
    if cut is None:
        cut = len(order)
    # Any other ledger may state a fact again. The current session's own
    # file is out of date and its entities are read instead.
    own = stem_on_disk(out_dir, current_session_id)
    order += [stem for stem in list_session_stems(out_dir)
              if stem not in order]
    if places is not None:
        places.update({stem: index for index, stem in enumerate(order)})
        places[own] = len(order)
    ends, journalled, digests = _journal_ends(out_dir)
    rows: "list[tuple[str, str, str, None, bool]]" = []
    paths = committed_paths(out_dir)
    for index, sid in enumerate(order):
        if index >= cut and sid == own:
            continue
        path = paths.get(sid) or ctx_path(out_dir, sid)
        if _as_recorded(path, digests.get(sid)):
            life.ends[index] = ends.get(sid)
        doc, diag = read_session_document(path)
        if diag is not None or doc is None:
            life.stated[""][index] = -1
            if meta is not None and index < cut:
                meta["ledgers_skipped"] = meta.get("ledgers_skipped", 0) + 1
            continue
        facts: "dict[str, list]" = {}
        for section in _sections(doc):
            get = partial(_kv, section)
            life.note(get, index, _turn_of(section))
            if index >= cut:
                continue
            facts.setdefault(get("FACT-ID").lower(), []).append(get)
            if _kind_of(section) != "CONSTRAINT":
                continue
            text = _primary_value(section)
            if not text:
                continue
            rows.append((_kv(section, "FACT-ID"),
                         f"s:{sid}#turn{_turn_of(section)}", text, None,
                         is_unmarked("CONSTRAINT", _kv(section, "BASIS"), text)))
        noted = journalled.get(sid)
        for item in noted if index < cut and isinstance(noted, list) else ():
            if isinstance(item, dict) and isinstance(item.get("turn"), int):
                for get in facts.get(str(item.get("by")), ()):
                    life.retire(
                        get, (index, item["turn"], _when(item.get("ts"))),
                        str(item.get("target")))
    return rows, len(order)


def lint_decisions(corpus_entities, out_dir: str,
                   current_session_id: str,
                   protected: "Optional[list[dict]]" = None,
                   meta: "Optional[dict]" = None,
                   ignore: "Optional[Callable[[str, str], bool]]" = None, *,
                   marked_only: bool = False,
                   renamed: "Sequence[Mapping]" = ()) -> "list[dict]":
    """Lint the current session's canonical decisions against durable
    memory. Returns conflict rows (resolved ones included, flagged) —
    deterministic for a given (corpus, other ledgers, protected.json).
    ``meta`` (if given) is filled with coverage telemetry:
    ``ledgers_skipped`` (earlier-session ledgers that failed to parse and
    were skipped fail-open) plus the armed-vs-silent counters
    ``decisions_linted`` / ``constraints_in_scope`` /
    ``protected_subjects`` / ``comparisons``,
    ``resolved_by_lifecycle`` (rows a later fact cleared) and
    ``retirements`` (this session's, for its journal row). A precision-first lint
    reports zero collisions both when it ran clean and when it had
    nothing to compare; without the comparison count those two are
    indistinguishable, and "0 conflicts" gets read as proof the lint
    works when it may only be proof that nothing was in scope.
    ``ignore(decision, constraint)`` lets a caller leave a colliding
    constraint pair out before it takes one of the ``MAX_ROWS`` places or
    hides another pair with the same ids.

    A constraint taken from unmarked user wording is still compared, since
    a decision against it is worth showing, and its row says
    ``against_unmarked``. A fact with several copies counts as unmarked only
    when every copy the decision is compared with is, so the order of the
    copies cannot soften a marked rule. ``marked_only`` leaves those
    constraints out: ``ctxpack verify`` can block a merge, so it compares
    against marker-stated constraints only. ``renamed`` is what the journal
    row of this checkpoint will say under that name."""
    from .fact_order import FactOrder
    from .ledger import committed_paths, ledger_stem, stem_on_disk
    from .live_set import is_unmarked
    try:
        sid_label = ledger_stem(current_session_id or "")
    except Exception:  # noqa: BLE001
        sid_label = (current_session_id or "")[:8]
    if protected is None:
        protected = load_protected_subjects(out_dir)

    decisions = []
    for e in corpus_entities:
        if not e.name.startswith("DECISION-"):
            continue
        value = _field(e, "DECISION")
        if _field(e, "BASIS") != "marker_stated" \
                or decision_marker(value) != "decision":
            continue
        decisions.append(e)

    order = FactOrder(
        out_dir, read=committed_paths(out_dir), renamed=renamed,
        session=stem_on_disk(out_dir, current_session_id or ""))
    places: "dict[str, int]" = {}
    life = _Lifecycle(lambda target: {
        fid: {places[stem] for stem in stems if stem in places}
        for fid, stems in order.renamed(target)[0].items()})
    constraints, current = _banked_constraints(
        out_dir, current_session_id or "", life, meta, places)
    retirements: "list[dict]" = []
    for e in corpus_entities:
        get = partial(_field, e)
        life.note(get, current, e.sources[0].turn if e.sources else -1)
        for id_key, reason_key, _ in _lifecycle_keys(get):
            # The reason's source dates the retirement: a Supersedes line
            # can follow a decision that is stated again.
            source = next((f.source for f in e.fields if f.key == reason_key
                           and getattr(f, "source", None)), None)
            if get(id_key) and get(reason_key).strip() and source:
                item = {"by": get("FACT-ID").lower(),
                        "target": get(id_key).lower(),
                        "turn": source.turn, "ts": source.timestamp}
                retirements.append(item)
                life.retire(get, (current, source.turn, _when(source.timestamp)),
                            item["target"])
    # ... plus the current session's own constraints (drift across an
    # in-session compaction is the CompactBench axis); their integer
    # turn gates comparison to STRICTLY EARLIER turns below. A
    # constraint without a source turn can't be ordered against the
    # decision, so it is not comparable — precision-first.
    for e in corpus_entities:
        if e.name.startswith("CONSTRAINT-") and e.sources:
            turn = e.sources[0].turn
            constraints.append((_field(e, "FACT-ID"),
                                f"s:{sid_label}#turn{turn}",
                                _field(e, "RULE"), turn,
                                is_unmarked("CONSTRAINT", _field(e, "BASIS"),
                                            _field(e, "RULE"))))
    if marked_only:
        constraints = [row for row in constraints if not row[4]]

    rows: "list[dict]" = []
    seen: set = set()
    # Marginals, never a product. The two comparison populations are
    # counted apart because they are not interchangeable, and the
    # turn-gated pairs are counted because they are the reason
    # comparisons != decisions x constraints.
    decisions_examined = 0
    constraint_comparisons = 0
    constraint_pairs_turn_gated = 0
    protected_comparisons = 0
    resolved_by_lifecycle = 0
    truncated = False
    for e in decisions:
        decisions_examined += 1
        value = _field(e, "DECISION")
        d_fid = _field(e, "FACT-ID")
        d_turn = e.sources[0].turn if e.sources else -1
        d_tokens = _tokens(value)
        overrides = [(_field(e, id_key), reason)
                     for id_key, reason_key, verb in _lifecycle_keys(partial(_field, e))
                     if verb == "superseded" and (reason := _field(e, reason_key))]
        d_retired = life.retired(d_fid) if d_fid else ""
        marked_ids = {row[0] for row in constraints if row[0] and not row[4]
                      and (row[3] is None or row[3] < d_turn)}

        for c_fid, c_src, c_text, c_turn, c_unmarked in constraints:
            # current-session constraints (int turn) count only when
            # STRICTLY EARLIER than the decision: same-turn is
            # exposition, later-turn would be a retroactive conflict
            # from future text. Cross-session constraints (turn None)
            # are durable memory and always apply.
            if c_turn is not None and c_turn >= d_turn:
                constraint_pairs_turn_gated += 1
                continue
            constraint_comparisons += 1
            phrase = _shared_phrase(_tokens(c_text), d_tokens)
            if not phrase:
                continue
            key = (d_fid, "constraint_collision", c_fid)
            if key in seen:
                continue
            if ignore is not None and ignore(value, c_text):
                continue
            seen.add(key)
            sup_reason = next((reason for target, reason in overrides
                               if life.names(target, c_fid)), "")
            resolved = bool(sup_reason)
            c_retired = life.retired(c_fid) if c_fid else ""
            lifecycle = "" if resolved else (
                f"decision {d_retired}" if d_retired
                else f"constraint {c_retired}" if c_retired else "")
            resolved_by_lifecycle += bool(lifecycle)
            rows.append({
                "case": "constraint_collision",
                "decision_fact_id": d_fid, "decision_turn": d_turn,
                "decision": value[:160],
                "against_fact_id": c_fid, "against_src": c_src,
                "against": c_text[:160], "phrase": phrase[:120],
                "against_unmarked": c_unmarked and c_fid not in marked_ids,
                "resolved": resolved or bool(lifecycle),
                "reason": sup_reason if resolved else lifecycle,
                "lifecycle": lifecycle,
            })

        for subject in protected:
            protected_comparisons += 1
            if not _contains(d_tokens, subject["tokens"]):
                continue
            key = (d_fid, "protected_subject", subject["phrase"])
            if key in seen:
                continue
            seen.add(key)
            # protected subjects need not map to a fact — any explicit
            # Supersedes override WITH a reason resolves the row
            resolved = bool(overrides)
            sup_reason = overrides[0][1] if overrides else ""
            lifecycle = (f"decision {d_retired}"
                         if d_retired and not resolved else "")
            resolved_by_lifecycle += bool(lifecycle)
            rows.append({
                "case": "protected_subject",
                "decision_fact_id": d_fid, "decision_turn": d_turn,
                "decision": value[:160],
                "against_fact_id": "", "against_src": "protected.json",
                "against": subject["phrase"],
                "phrase": subject["phrase"][:120],
                "resolved": resolved or bool(lifecycle),
                "reason": sup_reason if resolved else lifecycle,
                "lifecycle": lifecycle,
            })

        # Rows a later fact cleared do not use up the cap: history must
        # not push a live conflict out of view.
        if len(rows) - resolved_by_lifecycle >= MAX_ROWS:
            # Decisions after this point are never examined. Reporting
            # len(decisions) as "linted" here would be the same class of
            # error as the product identity: a coverage claim wider than
            # the work actually done.
            truncated = True
            break

    # Only live rows are capped, so every row counted as cleared is also
    # returned, even when one decision overflows the cap on its own.
    live = 0
    kept: "list[dict]" = []
    for row in rows:
        if not row["lifecycle"]:
            live += 1
            if live > MAX_ROWS:
                continue
        kept.append(row)

    if meta is not None:
        meta.update({
            "decisions_in_scope": len(decisions),
            "decisions_linted": decisions_examined,
            "constraints_in_scope": len(constraints),
            "protected_subjects": len(protected),
            "constraint_comparisons": constraint_comparisons,
            "constraint_pairs_turn_gated": constraint_pairs_turn_gated,
            "protected_comparisons": protected_comparisons,
            "comparisons": constraint_comparisons + protected_comparisons,
            "resolved_by_lifecycle": resolved_by_lifecycle,
            "retirements": retirements,
            "truncated": truncated,
        })
    return kept
