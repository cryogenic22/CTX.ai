"""A decision can replace several others, and each replacement counts.

The first target of a row keeps the keys that every version reads. Each further
one is stored under numbered keys (``SUPERSEDES-FACT-ID-2``) with its own reason
and turn, and the rule for the last word judges each target by itself.

Every test here fails on the parent commit unless its docstring says otherwise.
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

import pytest

from ctxpack.agent.brief import brief
from ctxpack.agent.conflict_lint import lint_decisions
from ctxpack.agent.live_set import live_set_from_records
from ctxpack.agent.session_reader import session_why_across
from ctxpack.agent.transcript_parser import parse_transcript
from ctxpack.agent.verify import verify
from tests.test_ids_survive_upgrade import POOL, POOL_CUT, _Ledger, _older
from tests.test_read_current_facts import (
    MEMCACHED, PORT, REDIS, RULE, UNPROVEN, VALKEY, _assert_current, _bank, _hurt,
    _id, _keep, _match, _parts, _reader_answers, _retract, _unreadable)
from tests.test_verify import CONSTRAINT, _ledger, _range_repo, _section

LOST = "target(s) NOT recorded"


def _over(new, *olds):
    """``new`` with one line for each old fact, or pair of a fact and a reason."""
    lines = [new]
    for old in olds:
        old, why = old if isinstance(old, tuple) else (old, "it fits better.")
        lines.append(f"Supersedes: {_id(old)} - {why}")
    return "\n".join(lines)


def _row(out, sid, line):
    """The stored fields of a fact, in order."""
    text = (out / f"session-{sid}.ctx").read_text(encoding="utf-8")
    section, = [part for part in text.split("\n\n") if f"\nFACT-ID:{_id(line)}" in part]
    return [tuple(row.split(":", 1)) for row in section.splitlines()
            if row.startswith(("SUPERSEDES", "ID-AMBIGUOUS"))]


def _superseded(out):
    """Target, turn and reason of each supersession in events.jsonl."""
    rows = map(json.loads, (out / "events.jsonl").read_text(
        encoding="utf-8").splitlines())
    return [(row["fact_id"], row["turn"], row["detail"]["reason"])
            for row in rows if row["event"] == "fact_superseded"]


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("sids", [
    ("s1", "s1", "s1", "s1"), ("s1", "s1", "s2", "s1"), ("s1", "s2", "s3", "s2")])
def test_going_back_to_a_choice_that_had_replaced_another(
        tmp_path, monkeypatch, sids, pinned):
    """A, then B over A, then C over B, then B again over C."""
    out = _bank(tmp_path, monkeypatch, list(zip(sids, [
        REDIS, _over(MEMCACHED, (REDIS, "faster")),
        _over(VALKEY, (MEMCACHED, "licence")),
        _over(MEMCACHED, (VALKEY, "back again"))])), pinned)
    text = _assert_current(out, [MEMCACHED], [REDIS, VALKEY])
    changed = _parts(text)["Changed choices"]
    assert f"- `{_id(REDIS)}` → `{_id(MEMCACHED)}` — faster" in changed
    assert f"- `{_id(VALKEY)}` → `{_id(MEMCACHED)}` — back again" in changed
    assert UNPROVEN not in text
    for said in _reader_answers(out).values():
        assert len(set(said.values())) == 1
    assert LOST not in (out / "latest-gist.md").read_text(encoding="utf-8")


def test_each_target_is_stored_with_its_reason_and_turn(tmp_path, monkeypatch):
    """The first one under the keys that 1.4.0 reads."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}\n\n{PORT}"),
        ("s1", _over(MEMCACHED, (REDIS, "faster"), (VALKEY, "licence"),
                     (REDIS, "said twice"))),
        ("s1", _over(MEMCACHED, (PORT, "")))])
    assert _row(out, "s1", MEMCACHED) == [
        ("SUPERSEDES-FACT-ID", _id(REDIS)), ("SUPERSEDES-REASON", "faster"),
        ("SUPERSEDES-FACT-ID-2", _id(VALKEY)), ("SUPERSEDES-REASON-2", "licence"),
        ("SUPERSEDES-FACT-ID-3", _id(PORT)), ("SUPERSEDES-TURN", "1"),
        ("SUPERSEDES-TURN-2", "1"), ("SUPERSEDES-TURN-3", "2")]
    assert _superseded(out) == [(_id(REDIS), 1, "faster"),
                                (_id(VALKEY), 1, "licence"), (_id(PORT), 2, "")]
    _assert_current(out, [MEMCACHED], [REDIS, VALKEY, PORT])
    match, = _match(out, MEMCACHED)
    assert {row["fact_id"] for row in match["supersession"]["supersedes"]} == {
        _id(REDIS), _id(VALKEY), _id(PORT)}
    # Found by the id of any target.
    for old in (REDIS, VALKEY, PORT):
        assert match["section"] in {
            row["section"] for row in session_why_across(str(out), _id(old))["matches"]}


@pytest.mark.parametrize("turns", [1, 2])
def test_a_row_with_one_target_keeps_its_bytes(tmp_path, monkeypatch, turns):
    """Regression pin: no new key, also when the line is said twice."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), *[("s1", _over(MEMCACHED, (REDIS, "faster")))] * turns])
    assert _row(out, "s1", MEMCACHED) == [
        ("SUPERSEDES-FACT-ID", _id(REDIS)), ("SUPERSEDES-REASON", "faster"),
        *([("SUPERSEDES-TURN", "2")] if turns == 2 else [])]
    assert _superseded(out) == [(_id(REDIS), 1, "faster")]


@pytest.mark.parametrize("sid", ["s1", "s2"])
def test_a_target_stated_again_stays_while_the_others_go(tmp_path, monkeypatch, sid):
    """Each target has its own turn: the line on Valkey says nothing new of
    Redis, which was stated again after it was replaced."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}"), ("s1", _over(MEMCACHED, REDIS)), (sid, REDIS),
        ("s1", _over(MEMCACHED, VALKEY))])
    text = _assert_current(out, [REDIS, MEMCACHED], [VALKEY])
    assert UNPROVEN not in text


@pytest.mark.parametrize("order", [(REDIS, VALKEY), (VALKEY, REDIS)])
def test_a_ring_in_one_message_is_noted_and_the_rest_applies(
        tmp_path, monkeypatch, order):
    """Two facts that replace each other in one message have no last word."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", VALKEY),
        ("s1", f"{_over(MEMCACHED, *order)}\n\n{_over(REDIS, MEMCACHED)}")])
    text = _assert_current(out, [REDIS, MEMCACHED], [VALKEY])
    noted = _parts(text)["Supersession unresolved"]
    assert noted.count(UNPROVEN) == 2
    assert _id(REDIS) in noted and _id(MEMCACHED) in noted and _id(VALKEY) not in noted


def test_one_decision_settles_a_fork(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", _over(REDIS, PORT)), ("s3", _over(MEMCACHED, PORT))])
    assert "unresolved fork" in brief(str(out))
    out = _bank(tmp_path / "ctx", monkeypatch, [
        ("s1", PORT), ("s2", _over(REDIS, PORT)), ("s3", _over(MEMCACHED, PORT)),
        ("s4", _over(VALKEY, REDIS, MEMCACHED))])
    text = _assert_current(out, [VALKEY], [PORT, REDIS, MEMCACHED])
    assert "unresolved fork" not in text


def test_a_line_that_binds_as_a_second_one_is_no_longer_lost(tmp_path, monkeypatch):
    """Said first with nothing before it, then again under a decision."""
    line = f"Supersedes: {_id(VALKEY)} - licence"
    out = _bank(tmp_path, monkeypatch, [("s1", VALKEY), ("s1", line)])
    assert f"({_id(VALKEY)})" in (out / "latest-gist.md").read_text(encoding="utf-8")
    out = _bank(tmp_path / "ctx", monkeypatch, [
        ("s1", VALKEY), ("s1", line), ("s1", _over(MEMCACHED, REDIS, VALKEY))])
    assert LOST not in (out / "latest-gist.md").read_text(encoding="utf-8")


def test_a_second_target_whose_text_is_gone_is_still_listed(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}"), ("s2", _over(MEMCACHED, REDIS, VALKEY))])
    _keep(out, 1)
    changed = _parts(brief(str(out)))["Changed choices"]
    assert _id(REDIS) in changed and _id(VALKEY) in changed


def _history(rng):
    """Three sessions side by side, packed at random. A line may replace one
    or more others, and any line may come back."""
    lines = [RULE, PORT, REDIS, MEMCACHED]
    state, history = {}, []
    for _ in range(14):
        line = rng.choice(lines)
        known = [other for other in state if other != line]
        move = rng.choice(["state", "retract", "replace", "replace", "replace"])
        said = "Thanks."
        if move == "retract" and line in state:
            said, state[line] = _retract(line), False
        elif move == "replace" and known:
            olds = rng.sample(known, rng.randint(1, len(known)))
            said = _over(line, *olds)
            state.update({line: True, **dict.fromkeys(olds, False)})
        elif move == "state":
            said, state[line] = line, True
        history.append((f"s{rng.randint(1, 3)}", said, rng.random() < 0.65))
    last = {sid: at for at, (sid, _, _) in enumerate(history)}
    return state, [(sid, text, pack or last[sid] == at)
                   for at, (sid, text, pack) in enumerate(history)]


@pytest.mark.parametrize("harm", ["none", "retention", "unreadable", "row"])
@pytest.mark.parametrize("seed", [1, 12, 15, 19, 21, 26, 36, 44, 50, 51])
def test_random_histories_end_with_the_last_word(tmp_path, monkeypatch, seed, harm):
    """The oracle replays the messages. No reader differs from it or from
    another one, whatever is lost. With a damaged journal row a fact may stay
    current, but only with a note."""
    rng = random.Random(seed)
    state, history = _history(rng)
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    if harm == "retention":
        _keep(out, 1 + seed % 2)
    if harm == "unreadable":
        _unreadable(out, history[seed % 14][0])
    if harm == "row":
        journal = out / "checkpoints.jsonl"
        _hurt(journal, rng.randrange(len(journal.read_bytes().splitlines())))
    for line, said in _reader_answers(out).items():
        assert len(set(said.values())) == 1, (line, said)
        current, noted = said["brief"]
        assert (current, noted) == (state[line], False) or (
            harm == "row" and current and (noted or state[line])), (line, said)


def test_a_target_whose_id_is_ambiguous_leaves_no_gap(tmp_path, monkeypatch):
    """The others move up, so the first key always holds a target, and the
    brief names each id that was not applied."""
    wide = "0" * 48
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}\n\n{PORT}"),
        ("s1", f"{MEMCACHED}\nSupersedes: {_id(REDIS)}{wide} - one\n"
               f"Supersedes: {_id(PORT)} - two\n"
               f"Supersedes: {_id(VALKEY)}{wide} - three\n"
               f"Supersedes: {_id(RULE)} - four")])
    row = dict(_row(out, "s1", MEMCACHED))
    assert set(row) == {
        *(f"SUPERSEDES-{key}{at}" for key in ("FACT-ID", "REASON", "TURN")
          for at in ("", "-2")), "ID-AMBIGUOUS", "ID-AMBIGUOUS-2"}
    assert [row[f"SUPERSEDES-{key}{at}"] for at in ("", "-2")
            for key in ("FACT-ID", "REASON")] == [_id(PORT), "two", _id(RULE), "four"]
    text = _assert_current(out, [MEMCACHED, REDIS, VALKEY], [PORT])
    noted = _parts(text)["Supersession unresolved"]
    assert f"`{_id(REDIS)}{wide}`" in noted and f"`{_id(VALKEY)}{wide}`" in noted
    events = (out / "events.jsonl").read_text(encoding="utf-8")
    assert events.count("fact_supersede_ambiguous") == 2


def test_a_later_target_may_name_an_old_id(tmp_path, monkeypatch):
    """The checkpoint that gives a fact a new id records it for each target."""
    ledger = _Ledger(tmp_path)
    ledger.say("s1", POOL)
    with _older(monkeypatch, {POOL: POOL_CUT}):
        ledger.pack("s1")
    ledger.say("s2", PORT, _over(REDIS, PORT, POOL_CUT))
    ledger.pack("s2", "s1")
    assert ledger.live() == {REDIS}
    assert _parts(brief(str(ledger.out)))["Changed choices"].count(_id(REDIS)) == 2


@pytest.mark.parametrize("at", ["", "3"])
def test_a_later_target_without_a_turn_is_judged_like_a_first_one(at):
    """A row edited by hand may lack the turn. The row's own one then counts."""
    records = [
        {"fact_id": fid, "kind": "DECISION", "text": fid, "turn": turn, "session": "s"}
        for fid, turn in (("a" * 16, 1), ("b" * 16, 1), ("c" * 16, 2))]
    records[-1].update(supersedes="a" * 16, more=(("b" * 16, "why", at),))
    live = live_set_from_records(records)
    assert [fact.fact_id for fact in live.facts] == ["c" * 16]
    assert [(edge.base[0], edge.turn, edge.reason) for edge in live.edges] == [
        ("a", 2, ""), ("b", int(at or 2), "why")]


# ------------------------------------------------- the conflict lint and verify

COST = "Constraint: never run the $60 full pass until cost reporting has shipped."
RUN = "Decision: run the $60 full pass tonight to get the six-arm numbers."
WAIT = "Decision: wait for the smaller smoke pass before spending more."


def _lint(tmp_path, *texts, protected=None):
    path = tmp_path / "s1.jsonl"
    path.write_text("\n".join(json.dumps({
        "type": "assistant", "sessionId": "s1", "timestamp": "2026-12-06T10:00:00Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        for text in texts), encoding="utf-8")
    out = tmp_path / "empty"
    out.mkdir()
    meta = {}
    rows = lint_decisions(parse_transcript(str(path)).corpus.entities, str(out), "s1",
                          protected=protected or [], meta=meta)
    return rows, meta


@pytest.mark.parametrize("olds,reason", [
    (((PORT, "moved"), (COST, "shipped")), "shipped"),
    (((COST, "shipped"), (PORT, "moved")), "shipped"),
    (((PORT, "moved"), (COST, "")), ""),
])
def test_the_lint_reads_every_target_with_its_own_reason(tmp_path, olds, reason):
    """Regression pin where the constraint is the first target, or has no
    reason: a reason for one target does not excuse another."""
    (row,), _meta = _lint(tmp_path, f"{PORT}\n\n{COST}", _over(RUN, *olds))
    assert (row["resolved"], row["reason"]) == (bool(reason), reason)


def test_a_later_target_clears_a_conflict_that_a_later_fact_retired(tmp_path):
    (row,), meta = _lint(tmp_path, f"{PORT}\n\n{COST}", RUN,
                         _over(WAIT, (PORT, "moved"), (RUN, "the budget was cut")))
    assert row["lifecycle"] == (
        f"decision superseded by {_id(WAIT)}: the budget was cut")
    assert [(item["target"], item["turn"]) for item in meta["retirements"]] == [
        (_id(PORT), 2), (_id(RUN), 2)]


def test_a_reason_for_any_target_answers_for_a_protected_subject(tmp_path):
    subject = {"phrase": "full pass", "tokens": ["full", "pass"], "reason": ""}
    (row,), _meta = _lint(tmp_path, f"{PORT}\n\n{REDIS}",
                          _over(RUN, (PORT, ""), (REDIS, "agreed")), protected=[subject])
    assert (row["resolved"], row["reason"]) == (True, "agreed")


def test_verify_reads_every_override_of_a_change(tmp_path):
    """The second line under a decision in a commit message."""
    decision = "Decision: zero beta tenants get the legacy billing bypass"
    fact = _section("ENTITY-CONSTRAINT-C0FFEE00", [
        ("CONSTRAINT", CONSTRAINT), ("FACT-ID", "c0ffee0000000001"),
        ("BASIS", "marker_stated"), ("STATUS", "current"), ("TURN", "1")])
    phrase = " ".join(CONSTRAINT.split()[1:7])
    codes = {}
    for name, lines in (("one", 1), ("two", 2)):
        root = tmp_path / name
        root.mkdir()
        message = "\n".join([f"{decision}. {phrase}", *[
            f"Supersedes: {'d1' * 8} - the old flow is gone",
            "Supersedes: c0ffee0000000001 - agreed with billing"][:lines]])
        repo, spec = _range_repo(root, message)
        _ledger(root / "ledger", [fact])
        codes[name] = {row.code for row in verify(
            spec, repo=repo, ledger_dir=root / "ledger").findings}
    assert "CONSTRAINT_CONFLICT" in codes["one"]
    assert "CONSTRAINT_CONFLICT" not in codes["two"]


def test_verify_finds_a_later_target_recorded(tmp_path):
    """In the session file, also when events.jsonl is not there."""
    repo, spec = _range_repo(
        tmp_path, "Supersedes: d2d2d2d2d2d2d2d2 - the licence changed again")
    ledger = tmp_path / "ledger"
    _ledger(ledger, [_section("ENTITY-DECISION-C0FFEE00", [
        ("DECISION", MEMCACHED), ("FACT-ID", _id(MEMCACHED)),
        ("SUPERSEDES-FACT-ID", "d1" * 8), ("SUPERSEDES-FACT-ID-2", "d2" * 8),
        ("BASIS", "marker_stated"), ("STATUS", "current"), ("TURN", "1")])])
    assert "UNRECORDED_MARKER" not in {
        row.code for row in verify(spec, repo=repo, ledger_dir=ledger).findings}


def test_the_guide_no_longer_names_a_way_round():
    """The two sentences on a single target."""
    guide = re.sub(r"\s+", " ", (Path(__file__).parents[1] / "docs"
                   / "session-memory-onboarding.md").read_text(encoding="utf-8"))
    assert "target only" not in guide and "one superseded target per" not in guide
