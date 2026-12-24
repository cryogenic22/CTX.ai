"""Conflict lint lifecycle: a later supersession or retraction clears a row.

The row itself stays (audit trail); only its resolved state changes. The
rule is forward-only and needs proof: a missing or unpaired reason, an
ambiguous id, an order that cannot be shown, or a retirement that was
itself withdrawn clears nothing.
"""

import json

import pytest

import ctxpack.agent.conflict_lint as cl
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.transcript_parser import parse_transcript
from ctxpack.core import factid

RULE = "Do not run the $60 full pass until cost reporting is fixed."
C = factid.fact_id("CONSTRAINT", RULE)
RUN = "Decision: run the $60 full pass tonight to get the six-arm numbers."
D = factid.fact_id("DECISION", RUN)
WAIT = "Decision: wait for the smaller smoke pass before spending more."
D2 = factid.fact_id("DECISION", WAIT)
# Restates the rule with its negation, so it still shares the phrase
NEGATED = ("Decision: never run the $60 full pass until cost reporting "
           "has shipped.")
NEGATED_ID = factid.fact_id("DECISION", NEGATED)


@pytest.fixture(autouse=True)
def _no_pinned_date(monkeypatch):
    monkeypatch.delenv("CTXPACK_AS_OF", raising=False)


def _write(tmp_path, sid, *turns, hour=9):
    """One transcript. A plain string is a user turn, a 1-tuple a reply."""
    rows = []
    for turn in turns:
        said = isinstance(turn, tuple)
        rows.append({
            "type": "assistant" if said else "user", "sessionId": sid,
            "timestamp": f"2026-07-06T{hour:02}:00:00Z",
            "isSidechain": False, "isMeta": False,
            "message": {
                "role": "assistant" if said else "user",
                "content": ([{"type": "text", "text": turn[0]}]
                            if said else turn)}})
    path = tmp_path / f"{sid}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return str(path)


def _bank(tmp_path, sid, *turns, hour=None, until=None, pin=None):
    """Checkpoint one session; its conflict events and its journal row.

    Everything is said at ``hour`` and the checkpoint runs at half past
    ``until``. Each call is an hour later than the one before unless it
    says otherwise. The journal's clock time is rewritten to match, since
    the real one is the time of the test run."""
    out = tmp_path / "ctx"
    path = out / "checkpoints.jsonl"
    done = (path.read_text(encoding="utf-8").splitlines()
            if path.exists() else [])
    hour = 1 + len(done) if hour is None else hour
    run_checkpoint(_write(tmp_path, sid, *turns, hour=hour), str(out),
                   as_of=pin)
    events = [json.loads(line) for line in
              (out / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    journal = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    if pin is None:
        assert "latency_ms" in journal
        journal["ts"] = f"2026-07-06T{until or hour:02}:30:00+00:00"
        path.write_text("\n".join([*done, json.dumps(journal)]) + "\n",
                        encoding="utf-8")
    rows = [e for e in events
            if e["event"] == "conflict" and e["session"] == sid]
    return rows, journal


def _resolved(banked):
    return [r["detail"]["resolved"] for r in banked[0]]


def _lint(tmp_path, *turns, edit=None):
    """Lint one session directly: the full rows, reasons included."""
    out = tmp_path / "empty-ctx"
    out.mkdir(exist_ok=True)
    parsed = parse_transcript(_write(tmp_path, "solo1111-session", *turns))
    if edit:
        edit(parsed.corpus.entities)
    meta: dict = {}
    rows = cl.lint_decisions(parsed.corpus.entities, str(out),
                             parsed.session_id, meta=meta)
    return rows, meta


def _state(rows):
    return {r["decision_fact_id"]: r["resolved"] for r in rows}


# ------------------------------------------------- the decision retires


@pytest.mark.parametrize("later, how", [
    (f"{WAIT}\nSupersedes: {D} - the budget was cut",
     f"decision superseded by {D2}: the budget was cut"),
    (f"Retracted: {D} - the budget was cut", "decision retracted by "
     f"{factid.fact_id('RETRACT', D)}: the budget was cut"),
])
def test_later_fact_clears_the_flagged_decision(tmp_path, later, how):
    """Red on parent: the row stayed unresolved for good."""
    rows, meta = _lint(tmp_path, RULE, (RUN,), (later,))
    assert len(rows) == 1                       # kept as audit trail
    assert rows[0]["decision_fact_id"] == D
    assert rows[0]["against_fact_id"] == C
    assert rows[0]["resolved"] is True
    assert rows[0]["reason"] == how
    assert meta["resolved_by_lifecycle"] == 1


def test_checkpoint_records_what_cleared_the_row(tmp_path):
    """Red on parent. The gist stops listing the row, the journal counts
    it, and the event names the later fact."""
    rows, journal = _bank(tmp_path, "aaaa1111-session", RULE, (RUN,),
                          (f"{WAIT}\nSupersedes: {D} - the budget was cut",))
    assert len(rows) == 1
    assert rows[0]["detail"]["resolved"] is True
    assert D2 in rows[0]["detail"]["lifecycle"]
    assert journal["lint_conflicts"] == 0
    assert journal["lint_resolved"] == 1
    assert journal["lint_resolved_by_lifecycle"] == 1
    gist = (tmp_path / "ctx" / "latest-gist.md").read_text(encoding="utf-8")
    assert "UNRESOLVED" not in gist


def test_later_fact_clears_a_protected_subject_row(tmp_path):
    """Red on parent."""
    out = tmp_path / "ctx"
    out.mkdir()
    (out / "protected.json").write_text(
        json.dumps(["$60 full pass"]), encoding="utf-8")
    rows, journal = _bank(tmp_path, "aaaa1111-session", (RUN,),
                          (f"Retracted: {D} - the budget was cut",))
    assert [r["detail"]["case"] for r in rows] == ["protected_subject"]
    assert rows[0]["detail"]["resolved"] is True
    assert journal["lint_resolved_by_lifecycle"] == 1


@pytest.mark.parametrize("turns", [
    # no reason given
    (RULE, (RUN,), (f"{WAIT}\nSupersedes: {D}",)),
    (RULE, (RUN,), (f"Retracted: {D}",)),
    # not a fact id
    (RULE, (RUN,), (f"Retracted: {D[:12]} - the budget was cut",)),
    # same turn, then an earlier turn
    (RULE, (f"{RUN}\n{WAIT}\nSupersedes: {D} - the budget was cut",)),
    (RULE, (f"Retracted: {D} - the budget was cut",), (RUN,)),
    # stated again after it was retracted
    (RULE, (RUN,), (f"Retracted: {D} - the budget was cut",), (RUN,)),
])
def test_malformed_or_not_later_clears_nothing(tmp_path, turns):
    """Forward guard: the conflict stays visible."""
    rows, meta = _lint(tmp_path, *turns)
    assert _state(rows) == {D: False}
    assert rows[0]["reason"] == ""
    assert meta.get("resolved_by_lifecycle", 0) == 0


def test_ambiguous_id_clears_nothing(tmp_path):
    """Forward guard: both the stamped marker and a mixed-width sibling id
    that nothing has stamped yet leave the row unresolved."""
    turns = (RULE, (RUN,), (f"Retracted: {D} - the budget was cut",))

    def stamp(entities):
        e = next(e for e in entities if e.name.startswith("RETRACT-"))
        field = next(f for f in e.fields if f.key == "STATUS")
        field.key, field.value = "ID-AMBIGUOUS", f"{D}\t{D},{D}{'0' * 48}"

    def sibling(entities):
        e = next(e for e in entities if e.name.startswith("USER-REQUEST-"))
        next(f for f in e.fields if f.key == "FACT-ID").value = D + "0" * 48

    for edit in (stamp, sibling):
        rows, _ = _lint(tmp_path, *turns, edit=edit)
        assert _state(rows) == {D: False}


def test_colliding_replacement_gets_its_own_row(tmp_path):
    """Red on parent for the old decision. The replacement restates the
    rule as a negation; it shares the phrase, so it is flagged itself and
    clearing the old row does not clear it."""
    rows, meta = _lint(tmp_path, RULE, (RUN,), (
        f"{NEGATED}\nSupersedes: {D} - the budget was cut",))
    assert _state(rows) == {D: True, NEGATED_ID: False}
    assert meta["resolved_by_lifecycle"] == 1


def test_supersedes_added_when_a_decision_is_stated_again(tmp_path):
    """Red on parent. Going back to an earlier decision: the Supersedes
    line dates from the turn that added it, not from the first statement."""
    rows, meta = _lint(tmp_path, RULE, (WAIT,), (RUN,), (
        f"{WAIT}\nSupersedes: {D} - the budget was cut",))
    assert _state(rows) == {D: True}
    assert rows[0]["reason"] == f"decision superseded by {D2}: " \
                                "the budget was cut"
    assert meta["resolved_by_lifecycle"] == 1


def test_reason_from_another_supersedes_line_clears_nothing(tmp_path):
    """Forward guard: each target keeps its own reason, so here the reason was
    given for a different fact."""
    rows, _ = _lint(tmp_path, RULE, (RUN,), (f"{WAIT}\nSupersedes: {D}",), (
        f"{WAIT}\nSupersedes: {'ab' * 8} - cost reporting shipped",))
    assert _state(rows) == {D: False}


def test_second_supersedes_line_clears_the_constraint_it_names(tmp_path):
    """Red on parent, which dropped the second line. The reason counts for the
    constraint, and the row does not say that the decision left."""
    rows, _ = _lint(tmp_path, RULE, (RUN,), (f"{WAIT}\nSupersedes: {D}",), (
        f"{WAIT}\nSupersedes: {C} - cost reporting shipped",))
    assert _state(rows) == {D: True}
    assert rows[0]["reason"] == (
        f"constraint superseded by {D2}: cost reporting shipped")


def test_first_of_two_later_facts_is_named(tmp_path):
    """Red on parent."""
    rows, _ = _lint(tmp_path, RULE, (RUN,),
                    (f"{WAIT}\nSupersedes: {D} - the budget was cut",),
                    (f"Retracted: {D} - said twice",))
    assert [r["reason"] for r in rows] == [
        f"decision superseded by {D2}: the budget was cut"]


def test_decision_without_a_turn_is_not_cleared_in_its_session(tmp_path):
    """Forward guard: with no turn, nothing in the session is later."""
    out = tmp_path / "empty-ctx"
    out.mkdir()
    (out / "protected.json").write_text(
        json.dumps(["$60 full pass"]), encoding="utf-8")

    def drop_turn(entities):
        next(e for e in entities if e.name.startswith("DECISION-")).sources = []

    rows, _ = _lint(tmp_path, (RUN,),
                    (f"Retracted: {D} - the budget was cut",), edit=drop_turn)
    assert _state(rows) == {D: False}


def test_own_override_is_not_counted_as_lifecycle(tmp_path):
    """Regression pin: a decision that names the constraint resolves as
    before, with its own reason and no new journal or event key."""
    turns = (RULE, (f"{RUN}\nSupersedes: {C} - cost reporting shipped",))
    rows, meta = _lint(tmp_path, *turns)
    assert _state(rows) == {D: True}
    assert rows[0]["reason"] == "cost reporting shipped"
    assert meta.get("resolved_by_lifecycle", 0) == 0
    events, journal = _bank(tmp_path, "aaaa1111-session", *turns)
    assert "lint_resolved_by_lifecycle" not in journal
    assert "lifecycle" not in events[0]["detail"]


def test_same_input_gives_the_same_rows(tmp_path):
    """Regression pin: deterministic rows and meta."""
    turns = (RULE, (RUN,), (f"{WAIT}\nSupersedes: {D} - the budget was cut",),
             (f"Retracted: {D} - said twice",))
    first, second = _lint(tmp_path, *turns), _lint(tmp_path, *turns)
    assert json.dumps(first) == json.dumps(second)


def test_cleared_rows_do_not_use_up_the_cap(tmp_path, monkeypatch):
    """Red on parent: with the cap at one row, the cleared decision hid
    the live conflict behind it."""
    monkeypatch.setattr(cl, "MAX_ROWS", 1)
    rows, meta = _lint(tmp_path, RULE, (RUN,), (
        f"{NEGATED}\nSupersedes: {D} - the budget was cut",))
    assert _state(rows) == {D: True, NEGATED_ID: False}
    assert meta["decisions_linted"] == 2


def test_one_decision_over_the_cap_keeps_the_cleared_rows(
        tmp_path, monkeypatch):
    """Red on parent (no lifecycle). One decision meets three live rules
    and then a retracted one: the cap cuts live rows only, and the counter
    matches the rows returned."""
    monkeypatch.setattr(cl, "MAX_ROWS", 2)
    rules = [f"Do not run the $60 full pass until {what} is fixed."
             for what in ("reporting", "billing", "logging", "caching")]
    last = factid.fact_id("CONSTRAINT", rules[-1])
    rows, meta = _lint(tmp_path, *rules,
                       (f"Retracted: {last} - caching shipped",), (RUN,))
    assert [r["against_fact_id"] for r in rows] == [
        *(factid.fact_id("CONSTRAINT", rule) for rule in rules[:2]), last]
    assert [r["resolved"] for r in rows] == [False, False, True]
    assert meta["resolved_by_lifecycle"] == 1
    assert meta["truncated"] is True


# ------------------------------------------------- the constraint retires


OPEN = "Decision: spend is open again because cost reporting shipped."


@pytest.mark.parametrize("retire, verb", [
    (f"Retracted: {C} - cost reporting shipped", "retracted"),
    (f"{OPEN}\nSupersedes: {C} - cost reporting shipped", "superseded"),
])
def test_retired_banked_constraint_is_not_standing(tmp_path, retire, verb):
    """Red on parent: a constraint an earlier session had retired still
    flagged every later session's decisions as unresolved."""
    _bank(tmp_path, "aaaa1111-session", RULE)
    _bank(tmp_path, "bbbb2222-session", (retire,))
    rows, journal = _bank(tmp_path, "cccc3333-session", (RUN,))
    assert len(rows) == 1
    assert rows[0]["detail"]["resolved"] is True
    assert rows[0]["detail"]["lifecycle"].startswith(f"constraint {verb} by ")
    assert journal["lint_conflicts"] == 0
    assert journal["lint_resolved_by_lifecycle"] == 1


def test_current_session_retires_a_banked_constraint(tmp_path):
    """Red on parent."""
    _bank(tmp_path, "aaaa1111-session", RULE)
    rows, _ = _bank(tmp_path, "bbbb2222-session",
                    (f"Retracted: {C} - cost reporting shipped",), (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [True]


def test_constraint_retired_in_the_same_session(tmp_path):
    """Red on parent: rule, retraction and decision in one session."""
    rows, meta = _lint(tmp_path, RULE, (
        f"Retracted: {C} - cost reporting shipped",), (RUN,))
    assert _state(rows) == {D: True}
    assert rows[0]["reason"].startswith("constraint retracted by ")
    assert meta["resolved_by_lifecycle"] == 1


def test_banked_constraint_without_a_turn_is_not_cleared(tmp_path):
    """Forward guard: a retraction from the same ledger cannot be shown to
    be later than a constraint with no turn. With the turn, it clears."""
    _bank(tmp_path, "aaaa1111-session", RULE,
          (f"Retracted: {C} - cost reporting shipped",))
    rows, _ = _bank(tmp_path, "bbbb2222-session", (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [True]

    ledger = next((tmp_path / "ctx").glob("session-aaaa1111*.ctx"))
    head, mark, rest = ledger.read_text(encoding="utf-8").partition(
        "±ENTITY-CONSTRAINT-")
    section, gap, tail = rest.partition("±")
    lines = section.split("\n")
    kept = [line for line in lines
            if not line.startswith(("STATED-TURN:", "SRC:"))]
    assert len(kept) == len(lines) - 2
    ledger.write_text(head + mark + "\n".join(kept) + gap + tail,
                      encoding="utf-8")
    rows, _ = _bank(tmp_path, "cccc3333-session", (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]


def test_earlier_session_supersedes_line_added_late(tmp_path):
    """Red on parent. The journal row keeps the turn of the Supersedes
    line, so the next session sees that it came after the rule."""
    _bank(tmp_path, "aaaa1111-session", (OPEN,), RULE, (
        f"{OPEN}\nSupersedes: {C} - cost reporting shipped",))
    assert _resolved(_bank(tmp_path, "bbbb2222-session", (RUN,))) == [True]


def test_constraint_retired_without_a_reason_still_stands(tmp_path):
    """Forward guard."""
    _bank(tmp_path, "aaaa1111-session", RULE)
    _bank(tmp_path, "bbbb2222-session", (f"Retracted: {C}",))
    rows, _ = _bank(tmp_path, "cccc3333-session", (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]


def test_constraint_stated_again_stands_again(tmp_path):
    """Forward guard: restated in a later session, or later in the
    session that retired it, the rule is live again."""
    _bank(tmp_path, "aaaa1111-session", RULE)
    _bank(tmp_path, "bbbb2222-session",
          (f"Retracted: {C} - cost reporting shipped",))
    _bank(tmp_path, "cccc3333-session", RULE)
    rows, _ = _bank(tmp_path, "dddd4444-session", (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]

    other = tmp_path / "other"
    other.mkdir()
    _bank(other, "aaaa1111-session", RULE,
          (f"Retracted: {C} - cost reporting shipped",), RULE)
    rows, _ = _bank(other, "bbbb2222-session", (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]


def test_later_session_does_not_change_an_earlier_row(tmp_path):
    """Forward guard: rows depend only on sessions earlier in journal
    order, so a checkpoint repeated later gives the same rows."""
    _bank(tmp_path, "aaaa1111-session", RULE)
    before, _ = _bank(tmp_path, "bbbb2222-session", (RUN,))
    _bank(tmp_path, "cccc3333-session",
          (f"Retracted: {C} - cost reporting shipped",))
    after, _ = _bank(tmp_path, "bbbb2222-session", (RUN,))
    assert after == before
    assert after[0]["detail"]["resolved"] is False


# ------------------------------------------------- nothing without proof

A, B, X, Y = (f"{c * 4}{n * 4}-session" for c, n in
              (("a", "1"), ("b", "2"), ("c", "3"), ("d", "4")))
RETRACT = f"Retracted: {C} - cost reporting shipped"
OTHER = factid.fact_id("CONSTRAINT", "Never ship on a Friday afternoon.")


def test_rule_stated_again_in_a_resumed_session_stands(tmp_path):
    """Red on the first version of this rule: A came first in the journal,
    so its last word on the rule was taken as older than B's retraction."""
    _bank(tmp_path, A, RULE)
    _bank(tmp_path, B, (RETRACT,))
    _bank(tmp_path, A, RULE, ("Noted.",), RULE)
    rows, journal = _bank(tmp_path, X, (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]
    assert journal["lint_conflicts"] == 1


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("committed", [True, False])
def test_killed_checkpoint_counts_only_with_its_journal_row(
        tmp_path, monkeypatch, committed):
    """A's checkpoint restates the rule and is killed. With its row it holds
    the newest statement and the time of that row, so B's retraction no longer
    clears X's decision. Without it nothing was restated. Forward guard: on
    the parent the first case cannot run and the second already passes."""
    import ctxpack.agent.checkpoint as cp

    def kill(*args, **kwargs):
        raise _Killed

    _bank(tmp_path, A, RULE)
    _bank(tmp_path, B, (RETRACT,))
    path = tmp_path / "ctx" / "checkpoints.jsonl"
    with monkeypatch.context() as patch:
        patch.setattr(cp, "_replace_file" if committed else "append_text", kill)
        with pytest.raises(_Killed):
            run_checkpoint(_write(tmp_path, A, RULE, ("Noted.",), RULE, hour=3),
                           str(tmp_path / "ctx"))
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 + committed
    if committed:
        rows[-1]["ts"] = "2026-07-06T03:30:00+00:00"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert _resolved(_bank(tmp_path, X, (RUN,), hour=5)) == [not committed]


def test_ledger_the_journal_does_not_record_proves_no_order(tmp_path):
    """An older version put the text in the .ctx before its journal row. After
    a kill there the row's time is older than the text beside it."""
    _bank(tmp_path, A, RULE)
    ctx = tmp_path / "ctx" / f"session-{A}.ctx"
    journal = tmp_path / "ctx" / "checkpoints.jsonl"
    _bank(tmp_path, B, (RETRACT,))
    recorded, text = journal.read_bytes(), ctx.read_bytes()
    _bank(tmp_path, A, RULE, ("Noted.",), RULE, hour=3)
    journal.write_bytes(recorded)
    assert ctx.read_bytes() != text
    assert _resolved(_bank(tmp_path, X, (RUN,), hour=5)) == [False]
    ctx.write_bytes(text.replace(b"\n", b"\r\n"))  # the recorded text again
    assert _resolved(_bank(tmp_path, Y, (RUN,), hour=6)) == [True]


def test_sessions_side_by_side_prove_no_order(tmp_path):
    """Red on the first version of this rule. B retracts at 3, A states
    the rule at 5 and is checkpointed before B's first checkpoint at 8, so
    the journal alone would call B later."""
    _bank(tmp_path, A, RULE, hour=5)
    _bank(tmp_path, B, (RETRACT,), hour=3, until=8)
    assert _resolved(_bank(tmp_path, X, (RUN,), hour=9)) == [False]


def test_overlap_does_not_matter_when_the_times_prove_the_order(tmp_path):
    """Red on parent (no lifecycle), and a forward guard against asking
    for more proof than needed. A is checkpointed again after B's
    first checkpoint, but before B's retraction."""
    _bank(tmp_path, A, RULE)
    _bank(tmp_path, B, ("Carry on with the plan.",))
    _bank(tmp_path, A, RULE, ("Noted.",))
    _bank(tmp_path, B, ("Carry on with the plan.",), (RETRACT,))
    assert _resolved(_bank(tmp_path, X, (RUN,))) == [True]


def test_rule_stated_again_by_a_later_session_stands(tmp_path):
    """Red on the first version of this rule: X is checkpointed again
    after Y stated the rule again, and Y was not read at all."""
    _bank(tmp_path, A, RULE)
    _bank(tmp_path, B, (RETRACT,))
    assert _resolved(_bank(tmp_path, X, (RUN,))) == [True]
    _bank(tmp_path, Y, RULE)
    assert _resolved(_bank(tmp_path, X, ("Go on.",), (RUN,))) == [False]


def test_current_session_retraction_must_be_later(tmp_path):
    """Red on the first version of this rule: this session retracted the
    rule before A stated it."""
    _bank(tmp_path, A, RULE, hour=5)
    assert _resolved(_bank(tmp_path, B, (RETRACT,), (RUN,),
                           hour=3, until=8)) == [False]


def _damage(ctx, how):
    journal = ctx / "checkpoints.jsonl"
    rows = [json.loads(line) for line in
            journal.read_text(encoding="utf-8").splitlines()]
    if how == "no zone":
        rows[0]["ts"] = rows[0]["ts"][:19]
    elif how == "no clock time":
        del rows[0]["latency_ms"]
    elif how == "no retirement record":
        del rows[1]["retirements"]
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if how == "damaged row":
        text += '{"session": \n'
    journal.write_text(text, encoding="utf-8")
    if how == "unreadable ledger":
        next(ctx.glob("session-dddd4444*.ctx")).write_bytes(b"\xff\xfe")
    elif how == "ledger with no journal row":
        ledger = next(ctx.glob("session-aaaa1111*.ctx"))
        (ctx / "session-stray.ctx").write_bytes(ledger.read_bytes())


@pytest.mark.parametrize("how", [
    "nothing", "no zone", "no clock time", "no retirement record",
    "damaged row", "unreadable ledger", "ledger with no journal row"])
def test_missing_evidence_leaves_the_row_open(tmp_path, how):
    """Red on parent for "nothing", a forward guard that clears; the rest are red on the
    first version of this rule, which cleared them all."""
    _bank(tmp_path, A, RULE)
    _bank(tmp_path, B, (RETRACT,))
    _bank(tmp_path, Y, ("Carry on with the plan.",))
    _damage(tmp_path / "ctx", how)
    assert _resolved(_bank(tmp_path, X, (RUN,))) == [how == "nothing"]


def test_pinned_checkpoint_proves_no_order(tmp_path):
    """Red on the first version of this rule. A pinned checkpoint records
    no clock time, so its session cannot be shown to end before B."""
    _bank(tmp_path, A, RULE, pin="2026-07-01")
    _bank(tmp_path, B, (RETRACT,))
    assert _resolved(_bank(tmp_path, X, (RUN,))) == [False]


UNPAIRED = [
    # the same decision in two turns
    ((f"{OPEN}\nSupersedes: {C}",),
     (f"{OPEN}\nSupersedes: {OTHER} - dublin closing",)),
    # one turn
    ((f"{OPEN}\nSupersedes: {C}\nSupersedes: {OTHER} - dublin closing",),),
]


@pytest.mark.parametrize("turns", UNPAIRED)
def test_reason_given_for_another_id_clears_nothing_later(tmp_path, turns):
    """Red on the first version of this rule: the next session read the
    stored pair and took the reason as given for the rule. Each target now has
    its own reason, so the pairs are right and the rule has none."""
    _bank(tmp_path, A, RULE)
    _, journal = _bank(tmp_path, B, *turns)
    assert [item["target"] for item in journal["retirements"]] == [OTHER]
    ledger = next((tmp_path / "ctx").glob("session-bbbb2222*.ctx"))
    text = ledger.read_text(encoding="utf-8")
    assert "SUPERSEDES-REASON:" not in text
    assert "SUPERSEDES-REASON-2:dublin closing" in text
    rows, _ = _bank(tmp_path, X, (RUN,))
    assert [r["detail"]["resolved"] for r in rows] == [False]


def test_reason_given_for_another_id_in_the_same_turn(tmp_path):
    """Red on the first version of this rule for the later fact, and on
    parent for the decision's own override."""
    rows, _ = _lint(tmp_path, RULE, (RUN,), (
        f"{WAIT}\nSupersedes: {D}\nSupersedes: {OTHER} - dublin closing",))
    assert _state(rows) == {D: False}
    rows, _ = _lint(tmp_path, RULE, (
        f"{RUN}\nSupersedes: {C}\nSupersedes: {OTHER} - dublin closing",))
    assert _state(rows) == {D: False}


def test_reason_added_later_for_the_same_id(tmp_path):
    """Red on parent (no lifecycle). The retirement dates from the turn
    that gave the reason, in this session and in the next one."""
    turns = ((f"{WAIT}\nSupersedes: {C}",),
             (f"{WAIT}\nSupersedes: {C} - cost reporting shipped",))
    rows, _ = _lint(tmp_path, RULE, *turns, (RUN,))
    assert _state(rows) == {D: True}
    _, journal = _bank(tmp_path, A, RULE, *turns)
    assert journal["retirements"] == [{
        "by": D2, "target": C, "turn": 2, "ts": "2026-07-06T01:00:00Z"}]
    assert _resolved(_bank(tmp_path, X, (RUN,))) == [True]


UNDO = f"Retracted: {factid.fact_id('DECISION', OPEN)} - reporting broke again"


@pytest.mark.parametrize("undo", [
    UNDO, UNDO.split(" - ")[0],  # a doubt needs no reason
    f"{WAIT}\nSupersedes: {factid.fact_id('DECISION', OPEN)} - broke again"])
def test_withdrawn_retirement_clears_nothing(tmp_path, undo):
    """Red on the first version of this rule: the decision that superseded
    the rule was itself withdrawn, in the same session, in a later one, or
    in one that came after this session."""
    supersede = f"{OPEN}\nSupersedes: {C} - cost reporting shipped"
    for name, sessions in {
            "same": [(A, RULE, (supersede,), (undo,))],
            "later": [(A, RULE), (B, (supersede,)), (Y, (undo,))],
            "after": [(A, RULE), (B, (supersede,)), (X, (RUN,)),
                      (Y, (undo,))]}.items():
        root = tmp_path / name
        root.mkdir()
        for sid, *turns in sessions:
            _bank(root, sid, *turns)
        assert _resolved(_bank(root, X, (RUN,))) == [False], name


def test_retirement_made_after_a_withdrawal_counts(tmp_path):
    """Red on parent (no lifecycle), and a forward guard against doubting
    too much. WAIT was superseded first, then
    stated again with its own Supersedes line: that one is the later."""
    rows, _ = _lint(
        tmp_path, RULE, (WAIT,),
        (f"{RUN}\nSupersedes: {D2} - numbers are due",),
        (f"{WAIT}\nSupersedes: {D} - the budget was cut",))
    assert _state(rows) == {D: True}


def test_journal_without_retirements_keeps_its_keys(tmp_path):
    """Regression pin: the new key appears only when a fact was retired."""
    _, journal = _bank(tmp_path, A, RULE, (RUN,))
    assert "retirements" not in journal


def test_two_spellings_of_one_rule_share_their_last_turn(tmp_path):
    """Regression pin: both spellings have one fact id, and the first was
    stated again after the retraction."""
    other = RULE.rstrip(".") + "!"
    assert factid.fact_id("CONSTRAINT", other) == C
    turns = (RULE, other, (RETRACT,), RULE)
    rows, _ = _lint(tmp_path, *turns, (RUN,))
    assert not any(r["resolved"] for r in rows)
    _bank(tmp_path, A, *turns)
    assert not any(_resolved(_bank(tmp_path, X, (RUN,))))
