"""Every reader of a ledger agrees on which facts are current.

A fact id is a content hash, so stating a withdrawn fact again gives the same
id. The last word counts, by the rule in docs/verify-ci.md ("Retracted
decisions"), and the brief, the gists, resume, why, recall and verify all
follow it.

Every test here fails on the parent commit unless its docstring says otherwise.
"""

from __future__ import annotations

import datetime
import json
import os
import random
import subprocess
import tempfile

import pytest

import ctxpack.agent.checkpoint as cp
from ctxpack.agent.backfill import run_backfill
from ctxpack.agent.brief import brief
from ctxpack.agent.capture_config import CaptureConfig
from ctxpack.agent.checkpoint import build_project_gist
from ctxpack.agent.retention import apply_retention, plan_retention
from ctxpack.agent.session_reader import (
    LedgerError,
    ledger_facts,
    load_session,
    resolve_session,
    session_decisions,
    session_recall,
    session_resume,
    session_unmarked,
    session_why,
    session_why_across,
)
from ctxpack.agent.verify import VerifyError, _load_facts
from ctxpack.cli.main import main
from ctxpack.core.factid import fact_id

RULE = "Constraint: never deploy on Fridays."
PORT = "Decision: keep port 8080 for admin."
REDIS = "Decision: use Redis for the cache layer."
MEMCACHED = "Decision: use Memcached for the cache layer."
VALKEY = "Decision: use Valkey for the cache layer."
# A quote of this one is captured, as an unmarked candidate.
QUEUE = "Decision: we'll use SQLite for the job queue."
UNPROVEN = "does not prove that this came last"


def _id(line):
    return fact_id(line.split(":")[0].upper(), line)


def _retract(line, why="no longer needed"):
    return f"Retracted: {_id(line)} - {why}."


def _over(new, old, why="it fits better"):
    return f"{new}\nSupersedes: {_id(old)} - {why}."


def _bank(tmp_path, monkeypatch, history, pinned=True, timed=True):
    """Checkpoint after each message, 30 seconds after it, a minute apart.
    A session that comes back is packed again whole, as a resumed one is. A
    third item False leaves a message for that session's next checkpoint.
    ``pinned`` "unmarked" turns on ``[capture] unmarked`` instead of a pinned
    date: the ``ts`` of a row is then the time of its first message."""
    out = tmp_path / "ctx"
    held = {}
    for minute, (sid, text, *pack) in enumerate(history):
        when = f"2026-12-06T{10 + minute // 60}:{minute % 60:02d}"
        moment = datetime.datetime.fromisoformat(f"{when}:30+00:00")

        class _Clock(datetime.datetime):
            @classmethod
            def now(cls, tz=None, at=moment):
                return at

        held.setdefault(sid, []).append(json.dumps({
            "type": "assistant", "sessionId": sid, "isSidechain": False,
            "timestamp": f"{when}:00Z" if timed else "", "isMeta": False,
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": text}]}}))
        if pack == [False]:
            continue
        path = tmp_path / f"{sid}.jsonl"
        path.write_text("\n".join(held[sid]), encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(datetime, "datetime", _Clock)
            cp.run_checkpoint(str(path), str(out), **(
                {"capture": CaptureConfig(unmarked=("hook_context",))}
                if pinned == "unmarked" else
                {"as_of": "2026-12-06"} if pinned else {}))
    return out


def _parts(text):
    out, name = {"": ""}, ""
    for line in text.splitlines():
        if line.startswith("## "):
            name = line[3:].split(" (")[0]
            out[name] = ""
        else:
            out[name] += line + "\n"
    return out


def _listed(text):
    """Lines a brief or gist shows as current decisions and constraints."""
    parts = _parts(text)
    body = "".join(parts.get(name, "") for name in (
        "Open constraints", "Constraints", "Decisions"))
    return {line for line in (
        RULE, PORT, QUEUE, REDIS, MEMCACHED, VALKEY) if line in body}


def _match(out, line):
    """The ``why`` rows of the fact itself."""
    return [m for m in session_why_across(str(out), line)["matches"]
            if any(f == {"key": "FACT-ID", "value": _id(line)} for f in m["fields"])]


def _assert_current(out, current, gone):
    """The brief, verify and why give one answer."""
    text = brief(str(out))
    assert _listed(text) == set(current)
    live = {fact.fact_id for fact in _load_facts(out) if fact.live}
    for line in current:
        assert _id(line) in live
        for match in _match(out, line):
            assert "retracted" not in match
            assert match.get("supersession", {}).get("status", "current") == "current"
    for line in gone:
        assert _id(line) not in live
        for match in _match(out, line):
            assert ("retracted" in match
                    or match["supersession"]["status"] == "superseded")
    return text


# ---------------------------------------------------------- READ-1 and W6


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("line", [RULE, PORT])
@pytest.mark.parametrize("sids", [
    ("s1", "s2", "s3"), ("s1", "s2", "s2"), ("s1", "s1", "s1"),
    ("s1", "s1", "s2")])
def test_a_fact_stated_again_after_a_retraction_is_current(
        tmp_path, monkeypatch, line, sids, pinned):
    out = _bank(tmp_path, monkeypatch, zip(
        sids, (line, _retract(line), line)), pinned)
    text = _assert_current(out, [line], [])
    assert "withdrawn" not in text and UNPROVEN not in text
    # The gist of the session that said it last agrees.
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert _listed(gist) == {line} and "withdrawn" not in gist
    bucket = "constraints" if line == RULE else "decisions"
    assert [r["text"] for r in session_resume(str(out))[bucket]] == [line]


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("sids", [
    ("s1", "s2", "s3"), ("s1", "s2", "s2"), ("s1", "s1", "s1"),
    ("s1", "s1", "s2")])
def test_going_back_to_an_earlier_choice_leaves_that_choice_live(
        tmp_path, monkeypatch, sids, pinned):
    out = _bank(tmp_path, monkeypatch, zip(sids, (
        REDIS, _over(MEMCACHED, REDIS, "faster"),
        _over(REDIS, MEMCACHED, "it lost data"))), pinned)
    text = _assert_current(out, [REDIS], [MEMCACHED])
    changed = _parts(text)["Changed choices"]
    assert changed.count("→") == 1
    assert f"`{_id(MEMCACHED)}` → `{_id(REDIS)}` — it lost data" in changed
    view, = {json.dumps(m["supersession"]) for m in _match(out, REDIS)}
    assert json.loads(view)["superseded_by"] == []


def test_the_last_of_many_changes_counts_in_one_session(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s1", _over(MEMCACHED, REDIS)),
        ("s1", _over(REDIS, MEMCACHED)), ("s1", _over(MEMCACHED, REDIS))])
    _assert_current(out, [MEMCACHED], [REDIS])


@pytest.mark.parametrize("sids", [("s1", "s2", "s3", "s4"), ("s1",) * 4])
def test_a_second_retraction_counts_and_gives_its_own_reason(
        tmp_path, monkeypatch, sids):
    """In one session the first reason is kept, as before: a session holds one
    row for a retraction. That case is a regression pin."""
    out = _bank(tmp_path, monkeypatch, zip(sids, (
        PORT, _retract(PORT, "first reason"), PORT, _retract(PORT, "second reason"))))
    text = _assert_current(out, [], [PORT])
    one = sids[0] == sids[1]
    assert ("second reason" in text) is not one
    assert ("first reason" in text) is one


@pytest.mark.parametrize("line", [PORT, QUEUE])
@pytest.mark.parametrize("sids", [
    ("s1", "s2", "s3"), ("s1", "s1", "s1"), ("s1", "s2", "s1")])
def test_a_quote_does_not_bring_a_fact_back(tmp_path, monkeypatch, sids, line):
    """Fails on the parent commit only for ``why``. The brief part is a forward guard."""
    out = _bank(tmp_path, monkeypatch, zip(
        sids, (line, _retract(line), f"> {line}")))
    _assert_current(out, [], [line])


@pytest.mark.parametrize("pinned", [True, False])
def test_packing_an_older_session_again_revives_nothing(
        tmp_path, monkeypatch, pinned):
    """The older session is resumed after the withdrawal and does not mention
    the facts. The last checkpoint of a session is not its place in the order.
    Fails on the parent commit only for ``why``; the brief part is a forward guard."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{RULE}\n\n{REDIS}"),
        ("s2", f"{_over(MEMCACHED, REDIS)}\n\n{_retract(RULE)}"),
        ("s1", PORT)], pinned)
    _assert_current(out, [MEMCACHED, PORT], [RULE, REDIS])


@pytest.mark.parametrize("pinned", [True, False])
def test_a_withdrawal_in_a_resumed_older_session_needs_a_recorded_time(
        tmp_path, monkeypatch, pinned):
    """The session that withdraws was first checkpointed before the one that
    set the rule. The message times prove the withdrawal came last. In a
    ledger of an older version, with a pinned date, nothing does: the rule
    stays and every reader is told."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", RULE, False), ("s2", "Thanks."),
        ("s1", _retract(RULE))], pinned)
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    for shown in (_assert_current(out, [PORT], [RULE]), gist):
        assert "withdrawn — no longer needed" in shown and UNPROVEN not in shown
    _forget_times(out)
    text = _assert_current(out, *(
        ([PORT, RULE], []) if pinned else ([PORT], [RULE])))
    assert (UNPROVEN in text) is pinned
    doc, sid = load_session(str(out), "s2")
    recalled = session_recall(doc, sid, section=_id(RULE), ledger_dir=str(out))
    assert (UNPROVEN in recalled["text"]) is pinned
    for why in (session_why_across(str(out), RULE),
                session_why(doc, sid, RULE, ledger_dir=str(out))):
        assert why.get("note", "").count(UNPROVEN) == pinned


@pytest.mark.parametrize("pinned", [True, False])
def test_two_choices_that_replaced_each_other_never_both_vanish(
        tmp_path, monkeypatch, pinned):
    """A resumed session goes back to its own choice, which is live. In a
    ledger of an older version, with a pinned date, nothing proves that the
    other one was not chosen later, so it stays too, with a note."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS), False), ("s2", "Thanks."),
        ("s1", _over(REDIS, MEMCACHED))], pinned)
    assert UNPROVEN not in _assert_current(out, [REDIS], [MEMCACHED])
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert _listed(gist) == {REDIS} and UNPROVEN not in gist
    _forget_times(out)
    text = _assert_current(out, *(
        ([REDIS, MEMCACHED], []) if pinned else ([REDIS], [MEMCACHED])))
    assert (f"`{_id(MEMCACHED)}` stays current" in text) is pinned


# Withdrawn at the same time: a rule, a decision, and a choice replaced.
STATED = f"{RULE}\n\n{PORT}\n\n{REDIS}"
WITHDRAWN = f"{_retract(RULE)}\n\n{_retract(PORT)}\n\n{_over(MEMCACHED, REDIS)}"
NOTE = "Decision: write docs in Markdown."


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("notes", [1, 2])
def test_an_unrelated_checkpoint_does_not_undo_a_withdrawal(
        tmp_path, monkeypatch, notes, pinned):
    """Two open sessions. The one that stated the facts is packed again after
    the other withdrew them, and does not mention them. Fails on the parent commit only
    for ``why``; a forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", NOTE), ("s2", STATED), ("s1", WITHDRAWN),
        *[("s2", "Decision: write docs in English.")] * notes], pinned)
    text = _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])
    assert UNPROVEN not in text
    for sid in ("s1", "s2"):
        doc, stem = load_session(str(out), sid)
        assert ("**Retracted**" in session_recall(
            doc, stem, section=_id(PORT), ledger_dir=str(out)).get("text", "")
            ) is (sid == "s2")
    assert session_resume(str(out))["constraints"] == []


@pytest.mark.parametrize("pinned", [True, False])
def test_a_copy_said_before_the_withdrawal_and_packed_after_it_revives_nothing(
        tmp_path, monkeypatch, pinned):
    """s3 was open, or forked, before the withdrawal and is first packed after
    it. Fails on the parent commit only for ``why``; a forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", STATED), ("s3", STATED, False), ("s2", WITHDRAWN), ("s3", NOTE)],
        pinned)
    text = _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])
    assert UNPROVEN not in text


@pytest.mark.parametrize("pinned", [True, False])
def test_an_older_session_can_state_a_fact_again(tmp_path, monkeypatch, pinned):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", STATED), ("s2", WITHDRAWN), ("s1", STATED)], pinned)
    text = _assert_current(out, [RULE, PORT, REDIS, MEMCACHED], [])
    assert UNPROVEN not in text


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("first", [None, "s3"])
@pytest.mark.parametrize("repeat", [False, True])
def test_a_withdrawal_packed_after_a_later_statement(
        tmp_path, monkeypatch, repeat, first, pinned):
    """s2 withdraws the rule, s3 states it again, and s2 is packed last."""
    history = [
        (first or "s1", RULE), ("s2", _retract(RULE), False), ("s3", RULE), ("s2", NOTE)]
    out = _bank(tmp_path, monkeypatch, [
        *history, *[("s3", "Thanks.")] * repeat], pinned)
    text = _assert_current(out, [RULE], [])
    assert UNPROVEN not in text


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("sids", [
    # a states the facts and b withdraws them before a is first packed.
    ("a", "b", "a", "b"), ("a", "b", "b", "a"),
    # The same with b known to the journal before either.
    ("b", "a", "b", "a", "b")])
def test_a_withdrawal_said_before_the_statement_was_packed(
        tmp_path, monkeypatch, sids, pinned):
    """Sessions side by side, each packed at its end, after more messages.
    Some cases are forward guards for the brief, and fail on the parent commit
    for ``why``."""
    said = [NOTE] * (len(sids) - 4) + [
        STATED, WITHDRAWN, "Thanks.", "Decision: write docs in English."]
    first = len(sids) - 4
    history = [(sid, text, at < first or at >= first + 2)
               for at, (sid, text) in enumerate(zip(sids, said))]
    out = _bank(tmp_path, monkeypatch, history, pinned)
    text = _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])
    assert UNPROVEN not in text
    # Said again after the withdrawal, still before the first checkpoint of a.
    (tmp_path / "b").mkdir()
    out = _bank(tmp_path / "b", monkeypatch, [
        *history[:first + 2], ("a", STATED, False), *history[first + 2:]], pinned)
    assert UNPROVEN not in _assert_current(out, [RULE, PORT, REDIS, MEMCACHED], [])


def test_backfill_keeps_what_a_later_session_withdrew(tmp_path):
    """Both sessions are first packed long after they ended. Fails on the
    parent commit only for ``why``; a forward guard for the brief."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    store = home / "projects" / cp._claude_project_dir_name(str(repo))
    repo.mkdir()
    store.mkdir(parents=True)
    for day, (sid, text) in enumerate([("first", STATED), ("second", WITHDRAWN)], 1):
        path = store / f"{sid}.jsonl"
        path.write_text(json.dumps({
            "type": "assistant", "sessionId": sid,
            "timestamp": f"2026-10-0{day}T10:00:00Z",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": text}]}}) + "\n",
            encoding="utf-8")
        os.utime(path, (1790000000 + day * 86400,) * 2)
    out = repo / ".claude" / "ctx"
    rows = run_backfill(str(repo), str(out), claude_home=str(home))
    assert [(row.session, row.outcome) for row in rows] == [
        ("first", "packed"), ("second", "packed")]
    text = _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])
    assert UNPROVEN not in text
    # In the journal of an older version, the clock of a checkpoint is not
    # taken for the time of a message and does not cancel the order.
    _forget_times(out)
    text = _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])
    assert UNPROVEN not in text


@pytest.mark.parametrize("pinned", [True, False])
def test_a_statement_without_a_time_takes_none_from_the_row(
        tmp_path, monkeypatch, pinned):
    """The last message of s1 states the rule again and has no time. The row
    of a pinned checkpoint, or an earlier statement, does not date it."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s1", NOTE)], pinned)
    path = tmp_path / "s1.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n" + json.dumps({
            "type": "assistant", "sessionId": "s1", "timestamp": "some day",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": f"{RULE}\n\n{PORT}"}]}}))
    cp.run_checkpoint(str(path), str(out), as_of="2026-12-06")
    row = json.loads((out / "checkpoints.jsonl").read_text(
        encoding="utf-8").splitlines()[-1])
    assert {"fact_id": _id(PORT), "turn": 2, "ts": ""} in row["said_times"]
    assert UNPROVEN in _assert_current(out, [RULE, PORT], [])


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("last", [QUEUE, f"> {QUEUE}"])
def test_a_repeat_in_a_pinned_older_row_is_not_dated_by_the_first_line(
        tmp_path, monkeypatch, last, told):
    """The first row of s1 dates its first line. A repeat after that is a
    statement or a quote, and only ``said_times`` tells which. The quote is a
    forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", QUEUE), ("s2", _retract(QUEUE)), ("s1", last)])
    if not told:
        _forget_times(out)
    text = _assert_current(out, *(
        ([QUEUE], []) if last == QUEUE or not told else ([], [QUEUE])))
    assert (UNPROVEN in text) is not told


def test_an_older_version_that_recorded_no_times_keeps_its_order(
        tmp_path, monkeypatch):
    """The order of first checkpoints is then all there is, and the late clock
    of a checkpoint does not cancel it. Fails on the parent commit only for
    ``why``; a forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", STATED, False), ("s2", WITHDRAWN, False), ("s1", "Thanks."),
        ("s2", "Thanks.")], pinned=False)
    _forget_times(out)
    assert UNPROVEN not in _assert_current(out, [MEMCACHED], [RULE, PORT, REDIS])


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("last", ["Thanks.", STATED])
def test_retention_does_not_undo_what_the_deleted_session_withdrew(
        tmp_path, monkeypatch, last, pinned):
    """The journal and events.jsonl outlast the session file. The session that
    withdraws was first checkpointed before the one that states the facts. The
    ``Thanks.`` cases fail on the parent commit only for ``why`` and recall."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", NOTE), ("s2", STATED), ("s1", WITHDRAWN), ("s2", last)], pinned)
    apply_retention(str(out), 1, plan_retention(str(out), 1).plan_hash)
    assert not (out / "session-s1.ctx").exists()
    again = last == STATED
    live = {fact.fact_id for fact in _load_facts(out) if fact.live}
    for line in (RULE, PORT, REDIS):
        assert (_id(line) in live) is again
        result = session_why_across(str(out), line)
        match, = _match(out, line)
        assert UNPROVEN not in result.get("note", "")
        assert ("retracted" in match) is (line != REDIS and not again)
        assert (match.get("supersession", {}).get("status") == "superseded"
                ) is (line == REDIS and not again)
    doc, sid = load_session(str(out), "s2")
    text = session_recall(doc, sid, section=_id(PORT), ledger_dir=str(out))["text"]
    assert ("**Retracted**" in text) is not again


def test_a_first_checkpoint_comes_after_the_sessions_in_the_journal(
        tmp_path, monkeypatch):
    """Without message times. The gist is written before the journal row.
    Forward guard for the first gist. Behind a damaged row, which may be an
    earlier checkpoint of the same session, that proves nothing."""
    out = _bank(tmp_path, monkeypatch, [("s1", RULE), ("s2", _retract(RULE))],
                timed=False)
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert "withdrawn" in gist and UNPROVEN not in gist
    journal = out / "checkpoints.jsonl"
    journal.write_bytes(b"\xff\n" + journal.read_bytes())
    _bank(tmp_path, monkeypatch, [("s3", _retract(RULE))], timed=False)
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert UNPROVEN in gist and UNPROVEN in _assert_current(out, [RULE], [])


@pytest.mark.parametrize("sids,current,noted", [
    (("s1", "s2"), False, False),  # regression pin for the brief
    (("s1", "s2", "s3"), True, True), (("s1", "s2", "s2"), True, False),
    (("s1", "s2", "s1"), True, True)])
def test_without_message_times_an_unknown_order_is_named(
        tmp_path, monkeypatch, sids, current, noted):
    out = _bank(tmp_path, monkeypatch, zip(
        sids, (RULE, _retract(RULE), RULE)), timed=False)
    text = _assert_current(out, *(([RULE], []) if current else ([], [RULE])))
    assert (UNPROVEN in text) is noted


def test_an_edited_ledger_proves_no_order_by_time(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", NOTE), ("s2", RULE), ("s1", _retract(RULE)), ("s2", "Thanks.")])
    assert UNPROVEN not in _assert_current(out, [], [RULE])
    path, = out.glob("session-s2*.ctx")
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_an_edited_ledger_that_only_withdraws_proves_no_order(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", "Thanks."), ("s2", RULE), ("s1", _retract(RULE)), ("s2", "Thanks.")])
    assert UNPROVEN not in _assert_current(out, [], [RULE])
    path, = out.glob("session-s1*.ctx")
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_a_deleted_session_stated_and_withdrew_the_fact_twice(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", RULE), ("s2", _retract(RULE)), ("s2", RULE),
        ("s2", _retract(RULE)), ("s1", "Thanks.")])
    _keep(out, 1)
    assert not _assert_kept_answers(out, {RULE: False})[_id(RULE)]


def test_a_deleted_session_withdrew_the_fact_twice(tmp_path, monkeypatch):
    """events.jsonl has the turn of the first time, the journal the last."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", NOTE), ("s2", RULE), ("s1", _retract(RULE)), ("s2", RULE),
        ("s1", _retract(RULE)), ("s2", "Thanks.")])
    apply_retention(str(out), 1, plan_retention(str(out), 1).plan_hash)
    fact, = (fact for fact in _load_facts(out) if fact.fact_id == _id(RULE))
    assert not fact.live and "retracted" in _match(out, RULE)[0]


def _keep(out, sessions):
    plan = plan_retention(str(out), sessions)
    assert plan.delete
    apply_retention(str(out), sessions, plan.plan_hash)


def _assert_kept_answers(out, state, *, proven=True):
    """verify and why on the facts that a kept file states. ``why`` names an
    order that is not proven."""
    facts = {fact.fact_id: fact.live for fact in _load_facts(out)}
    for line, current in state.items():
        if _id(line) not in facts:
            continue
        live = facts[_id(line)]
        result = session_why_across(str(out), line)
        noted = f"`{_id(line)}` stays current" in result.get("note", "")
        # A lost withdrawal cannot be named, but the answer says what is lost.
        noted = noted or "missing from this answer" in result.get("note", "")
        assert live is current or (live and noted and not proven)
        assert not (noted and proven)
        for match in _match(out, line):
            status = match.get("supersession", {}).get("status", "current")
            assert (status == "current" and "retracted" not in match) is live
    return facts


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("before,after,sessions", [
    ([], [], 1), ([("s0", REDIS)], [], 1), ([], [("s3", PORT)], 2)])
def test_a_deleted_session_went_back_to_an_earlier_choice(
        tmp_path, monkeypatch, capsys, before, after, sessions, pinned):
    """s2, whose file is gone, said last that Redis replaced Memcached."""
    out = _bank(tmp_path, monkeypatch, [
        *before, ("s1", _over(MEMCACHED, REDIS)), ("s2", _over(REDIS, MEMCACHED)),
        ("s1", "Thanks."), *after], pinned)
    _keep(out, sessions)
    assert not (out / "session-s2.ctx").exists()
    assert not _assert_kept_answers(out, {MEMCACHED: False})[_id(MEMCACHED)]
    match, = _match(out, MEMCACHED)
    assert match["supersession"]["status"] == "superseded"
    doc, sid = load_session(str(out), "s1")
    text = session_recall(
        doc, sid, section=_id(MEMCACHED), ledger_dir=str(out))["text"]
    assert "**Superseded by**" in text and UNPROVEN not in text
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "one"], [
            "commit", "-q", "--allow-empty", "-m",
            "We use Memcached for the cache layer."]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        *args], cwd=root, check=True)
    capsys.readouterr()
    assert main(["verify", "--range", "HEAD~1..HEAD", "--repo", str(root),
                 "--ledger-dir", str(out), "--block", "SUPERSEDED_REASSERTED"]) == 1
    assert "SUPERSEDED_REASSERTED" in capsys.readouterr().out


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("text,current", [
    (QUEUE, True), (f"> {QUEUE}", False), ("Thanks.", False)])
def test_a_deleted_session_stated_the_fact_again(
        tmp_path, monkeypatch, text, current, pinned):
    """A marker line counts after the file is gone, a quote does not. The
    quote and ``Thanks.`` cases fail on the parent commit only for ``why``."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", QUEUE), ("s2", _retract(QUEUE)), ("s3", text), ("s2", NOTE),
        ("s1", "Thanks.")], pinned)
    _keep(out, 2)
    assert not (out / "session-s3.ctx").exists()
    _assert_kept_answers(out, {QUEUE: current})
    assert (QUEUE in _listed(brief(str(out)))) is current


def test_a_deleted_session_withdrew_a_fact_and_stated_it_again(
        tmp_path, monkeypatch):
    """The last message of a pinned row holds the second statement, so its
    journal row must name it: the event row has the first turn."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", PORT), ("s2", _retract(PORT)), ("s2", PORT),
        ("s1", "Thanks.")])
    _keep(out, 1)
    assert _assert_kept_answers(out, {PORT: True})[_id(PORT)]


def test_a_deleted_session_of_an_older_version_may_have_stated_it_last(
        tmp_path, monkeypatch):
    """The event rows of s2 have the first turn of each line, and its journal
    rows do not date the second statement."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", PORT), ("s2", _retract(PORT)), ("s2", PORT),
        ("s1", "Thanks.")], pinned=False)
    _keep(out, 1)
    _assert_current(out, [PORT], [])
    _forget_times(out)
    assert UNPROVEN in _assert_current(out, [PORT], [])


@pytest.mark.parametrize("seed", range(24))
def test_random_open_sessions_keep_their_answer_after_retention(
        tmp_path, monkeypatch, seed):
    """Every message has a time, so deleting a file changes no
    answer. Seeds 3, 6, 8 to 10, 13 and 20 pass on the parent commit: those are
    forward guards."""
    state, history = _open_history(random.Random(seed))
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    _keep(out, 1 + seed % 4 // 2)
    _assert_kept_answers(out, state)


def _forget_times(out):
    """The journal as an older version wrote it."""
    for at in range(len((out / "checkpoints.jsonl").read_bytes().splitlines())):
        _edit_journal(out, at, lambda row: row.pop("said_times", None))


def _edit_journal(out, at, change):
    path = out / "checkpoints.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    change(rows[at])
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _by_older_version(out, sids, dated):
    """The rows of ``sids`` as an older version wrote them: no turn beside a
    repeat, and no times in the journal. ``dated`` leaves ``retirements``, which
    came before ``said_times`` and dates a withdrawal that has a reason."""
    from ctxpack.agent.ledger import text_digest

    drop = ("said_times",) if dated else ("said_times", "retirements")
    changed = {}
    for sid in sids:
        path = out / f"session-{sid}.ctx"
        old = text_digest(str(path))
        path.write_text("".join(
            line for line in path.read_text(encoding="utf-8").splitlines(True)
            if not line.startswith(("RESTATED-TURN:", "SUPERSEDES-TURN:"))),
            encoding="utf-8", newline="\n")
        changed[old] = text_digest(str(path))
    for at in range(len((out / "checkpoints.jsonl").read_bytes().splitlines())):
        _edit_journal(out, at, lambda row: row["session"] in sids and (
            [row.pop(key, None) for key in drop],
            row.update(sha256=changed.get(row["sha256"], row["sha256"]))))
    events = out / "events.jsonl"
    text = events.read_text(encoding="utf-8")
    for old, new in changed.items():
        text = text.replace(old[:12], new[:12])
    events.write_text(text, encoding="utf-8", newline="\n")


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("dated", [True, False])
@pytest.mark.parametrize("once", [True, False])
@pytest.mark.parametrize("said,current,gone", [
    ((REDIS, PORT, _over(REDIS, PORT)), REDIS, PORT),
    ((REDIS, _over(MEMCACHED, REDIS), _over(REDIS, MEMCACHED)), REDIS, MEMCACHED),
    # The first line of s1 is a candidate that a marked line replaced.
    ((f"> {QUEUE}", PORT, QUEUE, _over(QUEUE, PORT)), QUEUE, PORT)])
def test_an_older_row_may_have_replaced_a_fact_when_it_was_said_again(
        tmp_path, monkeypatch, said, current, gone, once, dated, pinned):
    """That row has only the first turn of its fact. The id that it replaces
    was first held later, so the line came with the repeat. In the first and
    last histories the brief part is a regression pin: the parent commit fails
    there only because it has no such recall."""
    out = _bank(tmp_path, monkeypatch, [
        *[("s1", text, not once) for text in said], ("s1", "Thanks."),
        ("s2", NOTE)], pinned)
    _by_older_version(out, ["s1"], dated)
    assert UNPROVEN not in _assert_current(out, [current], [gone])
    for told in _reader_answers(out).values():
        assert len(set(told.values())) == 1
    rows = session_resume(str(out), session="s1")["decisions"]
    assert [row["text"] for row in rows] == [current]


@pytest.mark.parametrize("dated", [None, True, False])
@pytest.mark.parametrize("last", [REDIS, _over(REDIS, PORT)])
def test_an_older_row_does_not_say_which_statement_replaced_a_fact(
        tmp_path, monkeypatch, last, dated):
    """Another session held the id before, so the line may have come with either
    statement. In rows of this version (None) the turn is known; the case that
    says it twice there is a regression pin."""
    out = _bank(tmp_path, monkeypatch, [
        ("s0", PORT), ("s1", _over(REDIS, PORT)), ("s1", PORT), ("s1", last)])
    if dated is None:
        assert UNPROVEN not in _assert_current(out, *(
            ([REDIS, PORT], []) if last == REDIS else ([REDIS], [PORT])))
        return
    _by_older_version(out, ["s1"], dated)
    assert UNPROVEN in _assert_current(out, [REDIS, PORT], [])


def test_an_older_row_may_have_replaced_the_fact_of_another_session_again(
        tmp_path, monkeypatch):
    """The journal dates the first line of s1 only, and s2 stated the fact
    after it."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", _over(REDIS, PORT)), ("s2", PORT), ("s1", _over(REDIS, PORT))])
    assert UNPROVEN not in _assert_current(out, [REDIS], [PORT])
    _by_older_version(out, ["s1"], True)
    _edit_journal(out, 2, lambda row: row["retirements"][0].update(
        turn=0, ts="2026-12-06T10:00:00Z"))
    assert UNPROVEN in _assert_current(out, [REDIS, PORT], [])


@pytest.mark.parametrize("last", [MEMCACHED, _over(MEMCACHED, REDIS)])
def test_an_older_row_of_a_choice_made_twice_leaves_both_open(
        tmp_path, monkeypatch, last):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s1", _over(MEMCACHED, REDIS)),
        ("s1", _over(REDIS, MEMCACHED)), ("s1", last)])
    _by_older_version(out, ["s1"], False)
    text = _assert_current(out, [REDIS, MEMCACHED], [])
    for line in (REDIS, MEMCACHED):
        assert f"`{_id(line)}` stays current" in text


def test_what_an_older_row_and_its_journal_do_say_is_used(tmp_path, monkeypatch):
    """In the first ledger the replacing fact was marked after PORT was stated.
    In the second the journal has the turn of the line, which followed a
    statement of its own fact."""
    out = _bank(tmp_path, monkeypatch, [
        ("s0", PORT), ("s1", f"> {QUEUE}"), ("s1", PORT), ("s1", _over(QUEUE, PORT)),
        ("s1", f"> {QUEUE}")])
    _by_older_version(out, ["s1"], False)
    assert UNPROVEN not in _assert_current(out, [QUEUE], [PORT])
    (tmp_path / "b").mkdir()
    out = _bank(tmp_path / "b", monkeypatch, [
        ("s0", MEMCACHED), ("s1", REDIS), ("s1", _over(MEMCACHED, REDIS)),
        ("s1", _over(REDIS, MEMCACHED))])
    _by_older_version(out, ["s1"], True)
    assert UNPROVEN not in _assert_current(out, [REDIS], [MEMCACHED])


def test_the_turn_in_a_row_counts_without_the_journal(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s0", PORT), ("s1", REDIS), ("s1", PORT), ("s1", _over(REDIS, PORT))])
    assert "SUPERSEDES-TURN:2" in (out / "session-s1.ctx").read_text(encoding="utf-8")
    _forget_times(out)
    for at in range(4):
        _edit_journal(out, at, lambda row: row.pop("retirements", None))
    assert UNPROVEN not in _assert_current(out, [REDIS], [PORT])


def test_a_quote_gives_the_id_before_the_marked_line(tmp_path, monkeypatch):
    """So an older row may have replaced the fact before its marked line."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"> {QUEUE}"), ("s1", _over(REDIS, QUEUE)), ("s1", QUEUE),
        ("s1", REDIS)])
    _by_older_version(out, ["s1"], False)
    assert UNPROVEN in _assert_current(out, [REDIS, QUEUE], [])


def test_a_session_read_without_its_ledger_is_taken_at_its_word(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{_over(REDIS, PORT)}"), ("s1", PORT), ("s1", REDIS)])
    rows = session_decisions(*load_session(str(out), "s1"))["decisions"]
    assert {row["text"] for row in rows} == {REDIS, PORT}


def test_a_damaged_row_may_have_named_a_session_that_held_the_id(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s1", PORT), ("s1", _over(REDIS, PORT)), ("s2", NOTE)])
    _by_older_version(out, ["s1"], False)
    _hurt(out / "checkpoints.jsonl", 3)
    assert UNPROVEN in _assert_current(out, [REDIS, PORT], [])


def test_an_older_row_of_a_deleted_session_gives_no_turn_either(
        tmp_path, monkeypatch):
    """The event row of s1 has the first turn, and its text is gone."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s1", PORT), ("s1", _over(REDIS, PORT)), ("s1", "Thanks."),
        ("s2", PORT, False), ("s2", NOTE)])
    _by_older_version(out, ["s1"], False)
    _keep(out, 1)
    assert UNPROVEN in _assert_current(out, [PORT], [])


@pytest.mark.parametrize("seed", range(40))
def test_random_histories_of_an_older_version_show_no_withdrawn_fact_unnoted(
        tmp_path, monkeypatch, seed):
    """Repeats, and choices that go back and forth. A withdrawn fact is hidden
    or noted. Forward guard for the brief."""
    state, history = _open_history(random.Random(seed))
    history = [(sid if seed % 4 == 3 else "s1", text) for sid, text, _pack in history]
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    _by_older_version(out, sorted({sid for sid, _text in history}), seed % 3 == 1)
    text = brief(str(out))
    noted = _parts(text).get("Supersession unresolved", "")
    for line, current in state.items():
        assert current or line not in _listed(text) or (
            f"`{_id(line)}` stays current" in noted)
    for told in _reader_answers(out).values():
        assert len(set(told.values())) == 1


def test_two_lines_said_at_the_same_time_in_two_sessions_have_no_order(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s1", RULE)])
    assert UNPROVEN not in brief(str(out))
    _edit_journal(out, 2, lambda row: row["said_times"][0].update(
        ts="2026-12-06T10:01:00Z"))
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_a_withdrawal_that_an_older_version_banked(tmp_path, monkeypatch):
    """That version did not record the time of one without a reason, or of
    one that was made again."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", f"Retracted: {_id(PORT)}"), ("s1", PORT)], pinned=False)
    _edit_journal(out, 1, lambda row: row.pop("said_times"))
    assert UNPROVEN not in _assert_current(out, [PORT], [])
    (tmp_path / "b").mkdir()
    out = _bank(tmp_path / "b", monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s3", RULE), ("s2", _retract(RULE)),
        ("s3", "Thanks.")])
    _assert_current(out, [], [RULE])
    _edit_journal(out, 3, lambda row: row.pop("said_times"))
    assert UNPROVEN in _assert_current(out, [RULE], [])


@pytest.mark.parametrize("pinned", [True, False])
def test_the_journal_records_each_time_once(tmp_path, monkeypatch, pinned):
    """Also with a pinned date: no reader has to guess what ``ts`` dates."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", STATED), ("s2", _retract(RULE)), ("s1", NOTE), ("s1", RULE),
        ("s1", "Thanks."), ("s2", f"Retracted: {_id(PORT)}")], pinned)
    rows = [json.loads(line) for line in (
        out / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()]

    def said(line, turn, minute):
        return {"fact_id": _id(line), "turn": turn,
                "ts": f"2026-12-06T10:0{minute}:00Z"}

    assert [row.get("said_times") for row in rows] == [
        sorted((said(line, 0, 0) for line in (RULE, PORT, REDIS)),
               key=lambda item: item["fact_id"]),
        None,  # its retraction is in ``retirements``
        [said(NOTE, 1, 2)], [said(RULE, 2, 3)], None,
        # A retraction without a reason is not in ``retirements``.
        [{"by": fact_id("RETRACT", _id(PORT)), **said(PORT, 1, 5)}]]


@pytest.mark.parametrize("pinned", [True, False])
def test_a_time_lost_with_a_damaged_row_is_written_again(
        tmp_path, monkeypatch, pinned):
    """s1 states the rule again after the withdrawal. The row that dates this
    is damaged, so the first time does not count as the last one."""
    out = _bank(tmp_path, monkeypatch, [
        ("s0", NOTE), ("s1", RULE), ("s2", _retract(RULE)), ("s1", RULE),
        ("s1", "Thanks.")], pinned)
    _hurt(out / "checkpoints.jsonl", 3)
    assert UNPROVEN in _assert_current(out, [RULE], [])
    path = tmp_path / "s1.jsonl"
    cp.run_checkpoint(str(path), str(out), as_of="2026-12-06")
    assert UNPROVEN not in _assert_current(out, [RULE], [])


def test_an_earlier_time_does_not_date_a_later_statement(tmp_path, monkeypatch):
    """An older version packed s1 last and left out the time."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s1", _retract(RULE)), ("s2", RULE), ("s2", _retract(RULE)),
        ("s1", RULE)], pinned=False)
    assert UNPROVEN not in _assert_current(out, [RULE], [])
    _edit_journal(out, 4, lambda row: row.pop("said_times"))
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_a_supersession_is_named_once(tmp_path, monkeypatch):
    """The session file and events.jsonl both hold it."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS, "it is fast " * 30))])
    doc, sid = load_session(str(out), "s1")
    text = session_recall(doc, sid, section=_id(REDIS), ledger_dir=str(out))["text"]
    assert text.count("**Superseded by**") == 1


def _open_history(rng):
    """Three sessions side by side, packed at random, and what the last word
    on each line was."""
    lines = [RULE, PORT, REDIS, MEMCACHED]
    state, history = {}, []
    for step in range(14):
        line = rng.choice(lines)
        known = [other for other in state if other != line]
        move = rng.choice(["state", "state", "retract", "retract", "replace", "note"])
        said = f"Decision: note {step} goes in file {step}."
        if move == "retract" and line in state:
            said, state[line] = _retract(line), False
        elif move == "replace" and known and not any(
                text.startswith(f"{line}\nSupersedes") for _, text, _ in history):
            old = rng.choice(known)
            said, state[line], state[old] = _over(line, old), True, False
        elif move == "state":
            said, state[line] = line, True
        history.append((f"s{rng.randint(1, 3)}", said, rng.random() < 0.65))
    last = {sid: at for at, (sid, _, _) in enumerate(history)}
    return state, [(sid, text, pack or last[sid] == at)
                   for at, (sid, text, pack) in enumerate(history)]


def _assert_not_misled(out, state):
    """A fact whose last word is a statement is always shown. One whose last
    word is a withdrawal is hidden, or shown with a note that its order is not
    proven."""
    text = brief(str(out))
    noted = _parts(text).get("Supersession unresolved", "")
    live = {fact.fact_id for fact in _load_facts(out) if fact.live}
    for line, current in state.items():
        shown = line in _listed(text)
        assert shown is (_id(line) in live)
        assert shown is current or (shown and _id(line) in noted)


@pytest.mark.parametrize("seed", range(20))
def test_random_open_sessions_never_mislead(tmp_path, monkeypatch, seed):
    """Sessions side by side: every message has a time, so every order is
    known. Seeds 2 to 10 and 13 pass on the parent commit: those are forward
    guards."""
    state, history = _open_history(random.Random(seed))
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    _assert_not_misled(out, state)
    assert UNPROVEN not in brief(str(out))


# ------------------------------------------------- damaged and unreadable rows


def _hurt(path, at):
    rows = path.read_bytes().splitlines(keepends=True)
    rows[at] = b"\xff\xfe" + rows[at]
    path.write_bytes(b"".join(rows))


@pytest.mark.parametrize("timed", [True, False])
@pytest.mark.parametrize("seed", range(16))
def test_a_damaged_journal_row_never_misleads(tmp_path, monkeypatch, seed, timed):
    """Any one row of the same random histories. Without message times, each
    message is packed at once: nothing dates one that waited. Seeds
    2 to 10 and 13 pass on the parent commit: those are forward guards."""
    rng = random.Random(seed)
    state, history = _open_history(rng)
    history = [(sid, text, pack or not timed) for sid, text, pack in history]
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0, timed=timed)
    journal = out / "checkpoints.jsonl"
    _hurt(journal, rng.randrange(len(journal.read_bytes().splitlines())))
    _assert_not_misled(out, state)


def test_a_damaged_row_may_be_the_first_checkpoint_of_the_withdrawing_session(
        tmp_path, monkeypatch):
    """The readable rows say that s2 came after s3. It did not."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s3", RULE), ("s2", NOTE)],
        timed=False)
    _hurt(out / "checkpoints.jsonl", 1)
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_a_damaged_row_may_have_packed_the_last_statement(tmp_path, monkeypatch):
    """No readable row held the turn at which s1 stated the rule again."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s1", RULE)])
    _hurt(out / "checkpoints.jsonl", 2)
    assert UNPROVEN in _assert_current(out, [RULE], [])


def test_why_reads_a_supersession_whose_event_row_lost_its_journal_row(
        tmp_path, monkeypatch):
    """The session file still holds the line. Fails on the parent commit only
    for ``why``; a forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)), ("s2", NOTE)])
    _hurt(out / "checkpoints.jsonl", 2)
    _assert_current(out, [MEMCACHED], [REDIS])


@pytest.mark.parametrize("pinned", [True, False])
def test_a_damaged_row_after_the_withdrawal_changes_nothing(
        tmp_path, monkeypatch, pinned):
    """Nor does a checkpoint of s1 that adds something else. Fails on the
    parent commit only for ``why``; a forward guard for the brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), ("s1", NOTE), ("s3", PORT),
        ("s1", "Thanks.")], pinned, timed=False)
    _hurt(out / "checkpoints.jsonl", 3)
    assert UNPROVEN not in _assert_current(out, [PORT], [RULE])


@pytest.mark.parametrize("pinned", [True, False])
def test_a_damaged_row_after_the_statement_may_hold_a_later_one(
        tmp_path, monkeypatch, pinned):
    """The file of s1 is not the one that its last readable row names, so
    its times do not count, and the order of checkpoints says less. The next
    checkpoint of s1 heals that."""
    out = _bank(tmp_path, monkeypatch, [
        ("s2", _retract(PORT), False), ("s1", PORT), ("s2", "Thanks."),
        ("s1", NOTE)], pinned)
    assert UNPROVEN not in _assert_current(out, [PORT], [])
    journal = out / "checkpoints.jsonl"
    data = journal.read_bytes()
    journal.write_bytes(data[:-len(data.splitlines()[-1]) // 2] + b"\n")
    assert UNPROVEN in _assert_current(out, [PORT], [])
    cp.run_checkpoint(str(tmp_path / "s1.jsonl"), str(out), as_of="2026-12-06")
    assert UNPROVEN not in _assert_current(out, [PORT], [])


@pytest.mark.parametrize("seed", range(24))
def test_a_damaged_row_after_retention_never_misleads(tmp_path, monkeypatch, seed):
    """A deleted session cannot show that the damaged row was not its own.
    Seeds 3, 6, 8 to 10, 13 and 20 pass on the parent commit: those are forward
    guards."""
    rng = random.Random(seed)
    state, history = _open_history(rng)
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    _keep(out, 1 + seed % 4 // 2)
    journal = out / "checkpoints.jsonl"
    _hurt(journal, rng.randrange(len(journal.read_bytes().splitlines())))
    _assert_kept_answers(out, state, proven=False)


def _reader_answers(out):
    """What each reader says of each fact: whether it is current, and whether
    the order is named as not proven. Only of facts whose text a readable
    session file holds, and only where the reader shows the fact at all."""
    lines = (RULE, PORT, REDIS, MEMCACHED)
    answers = {}
    text = brief(str(out))
    facts = {fact.fact_id: fact.live for fact in _load_facts_readable(out)}
    project = build_project_gist(str(out)) or ""
    docs = {}
    for path in out.glob("session-*.ctx"):
        sid = path.name[len("session-"):-len(".ctx")]
        try:
            docs[sid] = load_session(str(out), sid)[0]
        except (LedgerError, UnicodeDecodeError):
            continue
    try:
        newest = resolve_session(str(out))[0]
    except LedgerError:  # The last readable row is of a deleted session.
        newest = ""
    resumed = session_resume(str(out)) if newest in docs else {}
    kept = {row["text"] for key in ("decisions", "constraints")
            for row in resumed.get(key, ())}
    for line in lines:
        fid = _id(line)
        holders = [sid for sid, doc in docs.items()
                   if any(row["fact_id"] == fid for row in ledger_facts(doc))]
        if not holders:
            assert line not in _listed(text) | _listed(project)
            continue
        note = f"`{fid}` stays current"
        said = answers[line] = {
            "brief": (line in _listed(text), note in text),
            "project gist": (line in _listed(project), note in project),
            "verify": (facts[fid], note in text)}  # verify has no notes
        if newest in holders:
            said["resume"] = (line in kept, note in resumed["gist"])
        for match in _match(out, line):
            status = match.get("supersession", {}).get("status", "current")
            said["why " + match["session"]] = (
                status == "current" and "retracted" not in match,
                note in session_why_across(str(out), line).get("note", ""))
        for sid in holders:
            shown = session_recall(docs[sid], sid, section=fid,
                                   ledger_dir=str(out))["text"]
            said["recall " + sid] = (
                "**Retracted**" not in shown and "**Superseded by**" not in shown,
                note in shown)
    return answers


def _load_facts_readable(out):
    """verify refuses a ledger with a session file it cannot parse. Without
    that file it judges the session as every other reader does."""
    try:
        return _load_facts(out)
    except VerifyError:
        with tempfile.TemporaryDirectory() as held:
            hidden = [path for path in out.glob("session-*.ctx")
                      if path.read_bytes().startswith(b"\xff\xfe")]
            assert hidden
            for path in hidden:
                os.replace(path, os.path.join(held, path.name))
            try:
                return _load_facts(out)
            finally:
                for path in hidden:
                    os.replace(os.path.join(held, path.name), path)


def _unreadable(out, sid):
    path, = out.glob(f"session-{sid}*.ctx")
    path.write_bytes(b"\xff\xfe" + path.read_bytes())


@pytest.mark.parametrize("pinned", [True, False, "unmarked"])
@pytest.mark.parametrize("harm", [
    "none", "retention", "unreadable", "row", "retention and row",
    "unreadable and row"])
@pytest.mark.parametrize("seed", range(10))
def test_no_two_readers_disagree(tmp_path, monkeypatch, seed, harm, pinned):
    """Every reader gets the same evidence, so all give one answer for each
    fact, whatever is lost. Where no journal row is damaged, that answer is
    the last word. Where one is, a fact is shown as current without need only
    with a note, and never hidden without need."""
    rng = random.Random(seed)
    state, history = _open_history(rng)
    out = _bank(tmp_path, monkeypatch, history, pinned=pinned)
    if harm.startswith("retention"):
        _keep(out, 1 + seed % 2)
    if harm.startswith("unreadable"):
        _unreadable(out, history[seed % 14][0])
    if harm.endswith("row"):
        journal = out / "checkpoints.jsonl"
        _hurt(journal, rng.randrange(len(journal.read_bytes().splitlines())))
    answers = _reader_answers(out)
    assert answers
    for line, said in answers.items():
        assert len(set(said.values())) == 1, (line, said)
        current, noted = said["brief"]
        assert (current, noted) == (state[line], False) or (
            harm.endswith("row") and current and (noted or state[line])), (line, said)


HARMS = ("none", "retention", "unreadable", "row")


@pytest.mark.parametrize("lack", ["message times", "recorded times"])
@pytest.mark.parametrize("pinned", [True, False, "unmarked"])
@pytest.mark.parametrize("seed", range(16))
def test_missing_times_never_hide_a_current_fact(
        tmp_path, monkeypatch, seed, pinned, lack):
    """The transcript has no times, or an older version did not record them.
    Each message is packed at once. A withdrawn fact may then be shown, with
    the note, but a current one is never hidden. Seed 13 passes on the parent
    commit: a forward guard."""
    state, history = _open_history(random.Random(seed))
    history = [(sid, text) for sid, text, _pack in history]
    out = _bank(tmp_path, monkeypatch, history, pinned, lack != "message times")
    if lack == "recorded times":
        _forget_times(out)
    harm = HARMS[seed % 4]
    if harm == "retention":
        _keep(out, 1 + seed // 4 % 2)
    elif harm == "unreadable":
        _unreadable(out, history[seed % 14][0])
    elif harm == "row":
        _hurt(out / "checkpoints.jsonl", seed % 14)
    for line, said in _reader_answers(out).items():
        (current, noted), = set(said.values())
        assert current is state[line] or (current and noted), (line, said)


@pytest.mark.parametrize("damaged", [False, True])
def test_the_time_of_the_first_message_never_dates_the_last_one(
        tmp_path, monkeypatch, damaged):
    """With ``[capture] unmarked`` on, the ``ts`` of a row is the time of the
    first message. s1 said the port after s2 withdrew it. An older version
    recorded no other time, or a damaged row held it."""
    out = _bank(tmp_path, monkeypatch, [
        ("s0", PORT), ("s1", NOTE, False), ("s2", _retract(PORT)), ("s1", PORT)],
        "unmarked")
    if damaged:
        cp.run_checkpoint(str(tmp_path / "s1.jsonl"), str(out),
                          capture=CaptureConfig(unmarked=("hook_context",)))
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}
    if damaged:
        _hurt(out / "checkpoints.jsonl", 2)
    else:
        _forget_times(out)
    assert set(_reader_answers(out)[PORT].values()) == {(True, True)}


def test_a_statement_is_not_older_than_the_time_of_its_pinned_row(
        tmp_path, monkeypatch):
    """An older version recorded no other time. The order of checkpoints must
    not hide the fact: s2 withdrew it first and was packed later. Fails on the
    parent commit for every reader but ``why``."""
    out = _bank(tmp_path, monkeypatch, [
        ("s2", _retract(PORT), False), ("s1", PORT), ("s2", NOTE)])
    _forget_times(out)
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("lost", ["deleted", "unreadable"])
@pytest.mark.parametrize("pinned", [True, False, "unmarked"])
def test_a_lost_session_without_message_times_stated_the_fact_last(
        tmp_path, monkeypatch, pinned, lost, told):
    """The journal has the turn of the second statement, which settles it. A
    row of an older version does not, so the order is named as not proven.
    Fails on the parent commit for verify; ``why`` and the brief were right."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", PORT), ("s2", _retract(PORT)), ("s2", PORT),
        ("s1", "Thanks.")], pinned, timed=False)
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}
    if not told:
        _forget_times(out)
    if lost == "deleted":
        _keep(out, 1)
    else:
        _unreadable(out, "s2")
    assert set(_reader_answers(out)[PORT].values()) == {(True, not told)}


HISTORY_A = [("s1", PORT), ("s2", _retract(PORT)),
             ("s3", PORT), ("s3", _retract(PORT)), ("s1", "Thanks."), ("s2", "Thanks.")]
HISTORY_D = [("s1", PORT), ("s2", _over(REDIS, PORT)), ("s3", _over(PORT, REDIS)),
             ("s3", _over(MEMCACHED, PORT)), ("s1", "Thanks."), ("s2", "Thanks.")]


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("lost", ["deleted", "unreadable"])
@pytest.mark.parametrize("history,gone", [
    (HISTORY_A, [PORT]), (HISTORY_D, [PORT, REDIS])])
def test_a_lost_session_stated_the_fact_and_withdrew_it_again(
        tmp_path, monkeypatch, history, gone, lost, pinned):
    """A kept file withdraws the fact too, before s3 states it again. Half of
    what s3 said would make the fact current. Fails on the parent commit for
    ``why``, and in the second history for the brief."""
    out = _bank(tmp_path, monkeypatch, history, pinned)
    if lost == "deleted":
        _keep(out, 2)
        assert not (out / "session-s3.ctx").exists()
    else:
        _unreadable(out, "s3")
    text = brief(str(out))
    assert not _listed(text) & set(gone) and UNPROVEN not in text
    resumed = session_resume(str(out))
    assert resumed["decisions"] == []
    for line, said in _reader_answers(out).items():
        assert set(said.values()) == {(False, False)}, (line, said)


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("lost", ["deleted", "unreadable"])
def test_a_damaged_row_does_not_turn_the_order_of_a_lost_session_round(
        tmp_path, monkeypatch, lost, pinned):
    """s2 withdrew the port before s1 stated it, and was packed after. The
    damaged row is not one of s2, but nothing shows that. The order of
    checkpoints must not then hide a fact that the readable times leave
    current."""
    out = _bank(tmp_path, monkeypatch, [
        ("s2", _retract(PORT), False), ("s1", PORT), ("s2", "Thanks."), ("s1", "Ok.")],
        pinned)
    if lost == "deleted":
        _keep(out, 1)
    else:
        _unreadable(out, "s2")
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}
    _hurt(out / "checkpoints.jsonl", 2)
    assert set(_reader_answers(out)[PORT].values()) == {(True, True)}


@pytest.mark.parametrize("lost", ["withdrawing", "stating"])
def test_a_deleted_session_behind_a_damaged_row_proves_no_order(
        tmp_path, monkeypatch, lost):
    """The documented price: the fact was withdrawn last, and is current with a
    note, since the damaged row may have held a later statement. Without the
    damage it is withdrawn."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", PORT if lost == "stating" else _retract(PORT)),
        ("s3", _retract(PORT)) if lost == "stating" else ("s1", NOTE),
        ("s1", "Thanks.")])
    (out / "session-s2.ctx").unlink()
    assert set(_reader_answers(out)[PORT].values()) == {(False, False)}
    _hurt(out / "checkpoints.jsonl", 3)
    assert set(_reader_answers(out)[PORT].values()) == {(True, True)}


def test_the_order_of_checkpoints_never_overrules_a_recorded_time(
        tmp_path, monkeypatch):
    """The file of s2 was edited, so the journal does not date its text. s2 was
    first checkpointed after s1, but its recorded times contradict that order."""
    out = _bank(tmp_path, monkeypatch, [
        ("s2", _retract(PORT), False), ("s1", PORT), ("s2", "Thanks.")])
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}
    path = out / "session-s2.ctx"
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert set(_reader_answers(out)[PORT].values()) == {(True, True)}


def test_a_damaged_row_may_have_held_the_time_of_a_withdrawal(
        tmp_path, monkeypatch):
    """No file is lost. A retraction without a reason is dated once, in the
    first row of s2, which is damaged."""
    out = _bank(tmp_path, monkeypatch, [
        ("s2", f"Retracted: {_id(PORT)}", False), ("s1", PORT), ("s2", "Thanks."),
        ("s2", "Ok.")])
    assert set(_reader_answers(out)[PORT].values()) == {(True, False)}
    _hurt(out / "checkpoints.jsonl", 1)
    assert set(_reader_answers(out)[PORT].values()) == {(True, True)}


def test_the_gist_of_a_checkpoint_counts_a_lost_session_too(
        tmp_path, monkeypatch):
    """Forward guard: the session gist is written while the checkpoint is not
    in the journal yet."""
    out = _bank(tmp_path, monkeypatch, HISTORY_A)
    _keep(out, 2)
    cp.run_checkpoint(str(tmp_path / "s1.jsonl"), str(out), as_of="2026-12-06")
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert PORT not in _listed(gist) and UNPROVEN not in gist
    assert f"`{_id(PORT)}` withdrawn" in gist


def test_facts_that_only_a_deleted_session_names_leave_no_line(
        tmp_path, monkeypatch):
    """Forward guard: their withdrawals count, but the brief and the gists
    have nothing to say about them."""
    one, two = "Decision: write the logs to one file.", "Decision: write two log files."
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{RULE}\n\n{REDIS}\n\n{QUEUE}"),
        ("s1", f"{_retract(RULE)}\n\n{_over(MEMCACHED, REDIS)}\n\n{_over(VALKEY, REDIS)}"),
        ("s2", _over("Decision: use no job queue.", QUEUE)),
        ("s2", f"{_over(one, two)}\n\n{_over(two, one)}"), ("s3", PORT)])
    for shown in (brief(str(out)), build_project_gist(str(out))):
        assert all(name in _parts(shown) for name in (
            "Supersession unresolved", "Changed choices", "Retracted"))
    _keep(out, 1)
    for shown in (brief(str(out)), build_project_gist(str(out))):
        assert _listed(shown) == {PORT}
        assert not any(name in shown for name in (
            "unresolved", "Changed choices", "Retracted"))


def test_an_uncommitted_withdrawal_does_not_count_beside_a_damaged_row(
        tmp_path, monkeypatch):
    """Forward guard: the checkpoint that packed the retraction was killed.
    The text of s2 is readable, so its uncommitted event rows are not needed."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", NOTE), ("s3", "Thanks.")])
    _hurt(out / "checkpoints.jsonl", 2)

    def die(*_args, **_kwargs):
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(cp, "append_text", die)
        with pytest.raises(_Killed):
            _bank(tmp_path, monkeypatch, [
                ("s2", NOTE, False), ("s2", _retract(PORT))])
    assert _retract(PORT)[11:27] in (out / "events.jsonl").read_text(encoding="utf-8")
    assert UNPROVEN not in _assert_current(out, [PORT], [])


def test_a_session_packed_anew_drops_its_older_event_rows(tmp_path, monkeypatch):
    """Forward guard: the new transcript of s1 has no retraction, so its gist
    does not take one from the rows it is about to replace."""
    out = _bank(tmp_path, monkeypatch, [("s1", PORT), ("s1", _retract(PORT))])
    assert "withdrawn" in (out / "latest-gist.md").read_text(encoding="utf-8")
    _bank(tmp_path, monkeypatch, [("s1", PORT)])
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert _listed(gist) == {PORT} and "withdrawn" not in gist


def test_a_rule_that_the_user_stated_in_a_deleted_session_counts(
        tmp_path, monkeypatch):
    """The event row does not say that a marker line stated it. The text, which
    s1 holds, does."""
    out = _bank(tmp_path, monkeypatch, [("s1", RULE), ("s2", _retract(RULE))])
    path = tmp_path / "s3.jsonl"
    path.write_text(json.dumps({
        "type": "user", "sessionId": "s3", "timestamp": "2026-12-06T10:05:00Z",
        "message": {"role": "user",
                    "content": [{"type": "text", "text": RULE}]}}), encoding="utf-8")
    cp.run_checkpoint(str(path), str(out), as_of="2026-12-06")
    _assert_current(out, [RULE], [])
    (out / "session-s3.ctx").unlink()
    assert UNPROVEN not in _assert_current(out, [RULE], [])


def test_a_deleted_session_does_not_take_the_text_of_a_candidate(
        tmp_path, monkeypatch):
    """Regression pin: s1 only quoted the line, so it stays a candidate."""
    out = _bank(tmp_path, monkeypatch, [("s2", QUEUE), ("s1", f"> {QUEUE}")])
    (out / "session-s2.ctx").unlink()
    row, = session_unmarked(str(out))["unmarked"]
    assert row["fact_id"] == _id(QUEUE) and QUEUE in row["text"]


def test_a_withdrawal_that_only_event_rows_hold_settles_a_fork(
        tmp_path, monkeypatch):
    """s2 and s4 are gone. Redis is replaced by Valkey alone."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)), ("s4", _retract(MEMCACHED)),
        ("s3", _over(VALKEY, REDIS))])
    for sid in ("s2", "s4"):
        (out / f"session-{sid}.ctx").unlink()
    text = _assert_current(out, [VALKEY], [REDIS])
    assert "unresolved fork" not in text and _id(MEMCACHED) not in _parts(text).get(
        "Retracted", "")
    assert "has_conflict" not in session_why_across(str(out), VALKEY)


def test_a_blank_journal_line_is_not_damage(tmp_path, monkeypatch):
    """Fails on the parent commit only for ``why``; a forward guard for the
    brief."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE))], timed=False)
    journal = out / "checkpoints.jsonl"
    journal.write_bytes(b"\n" + journal.read_bytes())
    assert UNPROVEN not in _assert_current(out, [], [RULE])


@pytest.mark.parametrize("again", [None, "s1", "s3"])
def test_why_judges_an_event_row_whose_session_file_cannot_be_read(
        tmp_path, monkeypatch, again):
    """events.jsonl still says that s2 replaced the choice, but not that it
    did so last. Without a later statement this is a forward guard, but for
    the note."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)),
        *([(again, REDIS)] if again else [])])
    (out / "session-s2.ctx").write_bytes(b"\xff\xfe")
    result = session_why_across(str(out), REDIS)
    assert "Could not be read: session-s2.ctx." in result["note"]
    for match in result["matches"]:
        status = match.get("supersession", {}).get("status", "current")
        assert status == ("current" if again else "superseded")


def test_the_journal_dates_a_withdrawal_whose_session_file_cannot_be_read(
        tmp_path, monkeypatch):
    """s2 was packed after s3 but had withdrawn the fact before s3 stated it.
    A forward guard: the parent commit never marked a retracted fact here."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", _retract(PORT), False), ("s3", PORT), ("s2", NOTE)])
    (out / "session-s2.ctx").write_bytes(b"\xff\xfe")
    assert _match(out, PORT) and not any("retracted" in m for m in _match(out, PORT))


@pytest.mark.parametrize("history,at", [
    # The row that s3 needs for its events, and one after all of them.
    ([("s1", PORT), ("s2", _retract(PORT)), ("s3", PORT), ("s2", NOTE)], 2),
    ([("s1", PORT), ("s3", PORT), ("s3", _retract(PORT)), ("s3", PORT),
      ("s2", NOTE)], 4)])
def test_a_damaged_row_leaves_the_last_word_of_a_deleted_session_open(
        tmp_path, monkeypatch, history, at):
    out = _bank(tmp_path, monkeypatch, [*history, ("s1", "Thanks.")])
    (out / "session-s3.ctx").unlink()
    _assert_kept_answers(out, {PORT: True})
    _hurt(out / "checkpoints.jsonl", at)
    result = session_why_across(str(out), PORT)
    assert UNPROVEN in result["note"]
    assert not any("retracted" in match for match in result["matches"])


@pytest.mark.parametrize("sid", ["s1", ""])
@pytest.mark.parametrize("name", ["session-s2.ctx", "events.jsonl"])
def test_an_answer_that_may_miss_a_withdrawal_says_so(
        tmp_path, monkeypatch, capsys, name, sid):
    """A retraction that cannot be read leaves the fact as it was, and the
    answer names the place."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", _retract(PORT)), ("s1", "Thanks.")])
    asked = ["session", "recall", _id(PORT), "--ledger", str(out),
             *(["--session", sid] if sid else [])]
    why = session_why_across(str(out), PORT)
    assert "note" not in why and "retracted" in why["matches"][0]
    if name == "events.jsonl":
        _hurt(out / name, 0)
    else:
        (out / name).write_bytes(b"\xff\xfe")
    capsys.readouterr()
    assert main(asked) == 0
    for note in (capsys.readouterr().out, session_why_across(str(out), PORT)["note"]):
        assert note.count(name) == 1 and "missing from this answer" in note


def test_an_event_row_with_an_odd_detail_costs_that_row(tmp_path, monkeypatch):
    """``why`` crashed on it. The checkpoint is a forward guard: it reads the
    same rows now."""
    out = _bank(tmp_path, monkeypatch, [("s1", REDIS)])
    with open(out / "events.jsonl", "ab") as handle:
        handle.write(json.dumps({"event": "fact_superseded", "fact_id": _id(REDIS),
                                 "detail": "lost"}).encode() + b"\n")
    _bank(tmp_path, monkeypatch, [("s2", _over(MEMCACHED, REDIS))])
    _assert_current(out, [MEMCACHED], [REDIS])


def test_one_message_that_swaps_two_choices_keeps_both(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{_over(REDIS, MEMCACHED)}\n\n{_over(MEMCACHED, REDIS)}")])
    text = _assert_current(out, [REDIS, MEMCACHED], [])
    assert text.count(UNPROVEN) == 2


def test_a_fact_that_another_row_withdrew_is_not_said_to_stay(
        tmp_path, monkeypatch):
    """The swap proves no order, but the later retraction does."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{_over(REDIS, MEMCACHED)}\n\n{_over(MEMCACHED, REDIS)}"),
        ("s2", _retract(REDIS))])
    text = _assert_current(out, [MEMCACHED], [REDIS])
    assert f"`{_id(REDIS)}` stays current" not in text
    assert text.count(UNPROVEN) == 1


@pytest.mark.parametrize("missing", ["s1", "s2"])
def test_a_session_missing_from_the_journal_proves_no_order(
        tmp_path, monkeypatch, missing):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{RULE}\n\n{REDIS}"),
        ("s2", f"{_retract(RULE)}\n\n{_over(MEMCACHED, REDIS)}")])
    journal = out / "checkpoints.jsonl"
    rows = journal.read_text(encoding="utf-8").splitlines(True)
    journal.write_text("".join(
        row for row in rows if json.loads(row)["session"] != missing),
        encoding="utf-8")
    text = brief(str(out))
    assert _listed(text) == {RULE, REDIS, MEMCACHED}
    assert text.count(UNPROVEN) == 2
    assert _id(RULE) in _parts(text)["Supersession unresolved"]
    live = {fact.fact_id for fact in _load_facts(out) if fact.live}
    assert {_id(RULE), _id(REDIS)} <= live


@pytest.mark.parametrize("damaged", [False, True])
def test_verify_places_an_event_row_by_the_file_of_its_session(
        tmp_path, monkeypatch, damaged):
    """Regression pin: an event row holds the session id itself, and the file
    has a safe name made from it. Here only the event row records the retraction."""
    out = _bank(tmp_path, monkeypatch, [
        ("session one", PORT), ("session two", _retract(PORT)),
        ("session three", "Thanks.")])
    if damaged:
        _hurt(out / "checkpoints.jsonl", 2)
    path, = out.glob("session-session-two*.ctx")
    text = path.read_text(encoding="utf-8")
    cut = text.replace("RETRACTS-FACT-ID", "RETRACTS-NOTHING")
    assert cut != text
    path.write_text(cut, encoding="utf-8")
    fact, = _load_facts(out)
    assert fact.withdrawn and not fact.live


def test_a_rule_stated_again_ranks_as_new(tmp_path, monkeypatch):
    """It is dated by its last statement, and the replacement it outlived does
    not demote it."""
    seen = []
    real = cp.rank.fold_events
    monkeypatch.setattr(cp.rank, "fold_events", lambda rows, **kw: (
        seen.append(list(rows)) or real(seen[-1], **kw)))
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)), ("s3", PORT),
        ("s4", _over(REDIS, MEMCACHED))])
    body = _parts(brief(str(out)))["Decisions"]
    assert body.index(REDIS) < body.index(PORT)
    down = [row["fact_id"] for row in seen[-1] if row["event"] == "fact_superseded"]
    assert down == [_id(MEMCACHED)]


def test_the_new_fields_are_written_only_when_they_say_something(
        tmp_path, monkeypatch):
    """The first ledger is a forward guard: repeats alone change no bytes."""
    plain = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s1", _over(MEMCACHED, REDIS)), ("s1", MEMCACHED),
        ("s1", PORT), ("s1", PORT), ("s1", _retract(PORT)), ("s1", f"> {PORT}")])
    text = (plain / "session-s1.ctx").read_text(encoding="utf-8")
    assert "RESTATED-TURN" not in text and "SUPERSEDES-TURN" not in text
    (tmp_path / "b").mkdir()
    out = _bank(tmp_path / "b", monkeypatch, [
        ("s1", REDIS), ("s1", _over(MEMCACHED, REDIS)),
        ("s1", _over(REDIS, MEMCACHED))])
    text = (out / "session-s1.ctx").read_text(encoding="utf-8")
    assert text.count("RESTATED-TURN:2") == 1
    assert text.count("SUPERSEDES-TURN:2") == 1


@pytest.mark.parametrize("seed", range(24))
def test_random_histories_end_with_the_last_word(tmp_path, monkeypatch, seed):
    """Sessions in turn, so every order is known. The oracle replays the
    messages; no reader may differ from it. Seeds 3, 6, 9, 10, 15, 19,
    20 and 23 pass on the parent commit: those are forward guards."""
    rng = random.Random(seed)
    lines = [RULE, PORT, REDIS, MEMCACHED]
    state, history, sid = {}, [], 1
    for _ in range(7):
        line = rng.choice(lines)
        known = [other for other in state if other != line]
        move = rng.choice(["state", "retract", "replace", "quote"])
        if move == "retract" and line in state:
            history.append((f"s{sid}", _retract(line)))
            state[line] = False
        elif move == "quote" and line in state:
            history.append((f"s{sid}", f"> {line}"))
        elif move == "replace" and known:
            old = rng.choice(known)
            # Several targets are in test_several_supersedes_targets.py.
            if any(text.startswith(f"{line}\nSupersedes") for _, text in history):
                continue
            history.append((f"s{sid}", _over(line, old)))
            state[line], state[old] = True, False
        else:
            history.append((f"s{sid}", line))
            state[line] = True
        sid += rng.random() < 0.5
    out = _bank(tmp_path, monkeypatch, history, pinned=seed % 2 == 0)
    _assert_current(out, [k for k, v in state.items() if v],
                    [k for k, v in state.items() if not v])
    assert UNPROVEN not in brief(str(out))


# ---------------------------------------------------------- READ-5


def _withdrawn_ledger(tmp_path, monkeypatch):
    return _bank(tmp_path, monkeypatch, [
        ("s1", f"{PORT}\n\n{REDIS}\n\n{RULE}"),
        ("s2", f"{_retract(PORT, 'wrong port')}\n\n{_over(MEMCACHED, REDIS, 'faster')}")])


def test_why_marks_a_retracted_fact(tmp_path, monkeypatch):
    out = _withdrawn_ledger(tmp_path, monkeypatch)
    mark = {"reason": "wrong port", "session": "s2", "turn": 0}
    doc, sid = load_session(str(out), "s1")
    for result in (session_why_across(str(out), PORT),
                   session_why(doc, sid, PORT, ledger_dir=str(out))):
        match, = result["matches"]
        assert match["retracted"] == mark
        # The stored field is history and does not change.
        assert {"key": "STATUS", "value": "current"} in match["fields"]
        assert "has_conflict" not in result
    # No other match gains the key.
    match, = session_why_across(str(out), RULE)["matches"]
    assert "retracted" not in match and "supersession" not in match


def test_why_calls_a_retracted_replacement_retracted(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)), ("s3", _retract(MEMCACHED))])
    match, = _match(out, MEMCACHED)
    assert match["supersession"]["status"] == "retracted"
    text = brief(str(out))
    # Neither choice is lost without a word: both are named.
    assert f"`{_id(REDIS)}` → `{_id(MEMCACHED)}`" in text
    assert f"`{_id(MEMCACHED)}` withdrawn" in text


def test_recall_says_when_a_section_is_not_current(
        tmp_path, monkeypatch, capsys):
    out = _withdrawn_ledger(tmp_path, monkeypatch)
    doc, sid = load_session(str(out), "s1")
    gone = "- **Retracted**: session s2, turn 0 (wrong port)"
    over = f"- **Superseded by**: {_id(MEMCACHED)} (faster)"
    text = session_recall(doc, sid, query="port 8080 admin",
                          ledger_dir=str(out))["text"]
    assert text.splitlines()[-1] == gone
    assert over in session_recall(doc, sid, section=_id(REDIS),
                                  ledger_dir=str(out))["text"]
    assert session_recall(doc, sid, section=_id(RULE), ledger_dir=str(out)
                          ) == session_recall(doc, sid, section=_id(RULE))
    assert main(["session", "recall", _id(PORT), "--session", "s1",
                 "--ledger", str(out)]) == 0
    assert gone in capsys.readouterr().out


def test_mcp_recall_says_when_a_section_is_not_current(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from ctxpack.integrations.mcp_server import handle_session_recall
    monkeypatch.chdir(tmp_path)  # the tool logs its reads there
    out = _withdrawn_ledger(tmp_path, monkeypatch)
    text = json.loads(handle_session_recall({
        "ledger_dir": str(out), "session": "s1", "section": _id(PORT)}))["text"]
    assert "**Retracted**: session s2" in text


def test_recall_in_another_session_says_when_the_order_is_not_proven(
        tmp_path, monkeypatch, capsys):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", NOTE), ("s2", RULE), ("s1", _retract(RULE)), ("s3", NOTE)], timed=False)
    assert main(["session", "recall", "never deploy Fridays", "--ledger", str(out)]) == 0
    assert capsys.readouterr().out.count(UNPROVEN) == 1


@pytest.mark.parametrize("again", [False, True])
def test_recall_in_another_session_follows_the_same_rule_and_says_it_once(
        tmp_path, monkeypatch, capsys, again):
    """The first case is a regression pin: the note names the withdrawal."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s2", _retract(RULE)), *([("s1", RULE)] if again else []),
        ("s3", NOTE)])
    assert main(["session", "recall", "never deploy Fridays", "--ledger", str(out)]) == 0
    text = capsys.readouterr().out
    assert "Found in session s1" in text and RULE in text
    assert text.count(f"{_id(RULE)} was retracted") == (not again)
    assert "**Retracted**" not in text


class _Killed(BaseException):
    """Not an Exception, so no handler in the writer can swallow it."""


@pytest.mark.parametrize("call,committed", [
    ("append_text", False), ("_replace_file", True)])
def test_why_marks_a_retraction_only_once_it_is_committed(
        tmp_path, monkeypatch, call, committed):
    """``append_text`` writes the journal row that commits a checkpoint. The
    first case is a forward guard."""
    def die(*_args, **_kwargs):
        raise _Killed

    out = _bank(tmp_path, monkeypatch, [("s1", PORT)])
    with monkeypatch.context() as patch:
        patch.setattr(cp, call, die)
        with pytest.raises(_Killed):
            _bank(tmp_path, monkeypatch, [("s2", _retract(PORT))])
    match, = _match(out, PORT)
    assert ("retracted" in match) is committed
    assert (PORT in _listed(brief(str(out)))) is not committed


# ---------------------------------------------------------- READ-9


FORK = [("s1", REDIS), ("s2", _over(MEMCACHED, REDIS)), ("s3", _over(VALKEY, REDIS))]


def test_retracting_one_side_settles_a_fork(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [*FORK, ("s4", _retract(MEMCACHED))])
    text = _assert_current(out, [VALKEY], [REDIS, MEMCACHED])
    assert "unresolved fork" not in text
    changed = _parts(text)["Changed choices"]
    assert changed.count("→") == 1 and f"→ `{_id(VALKEY)}`" in changed
    for line in (VALKEY, REDIS):
        result = session_why_across(str(out), line)
        assert "has_conflict" not in result and "note" not in result
        assert all(m["supersession"]["conflict"] is None for m in result["matches"])


def test_a_fork_with_two_sides_left_stays_open(tmp_path, monkeypatch):
    third = PORT
    out = _bank(tmp_path, monkeypatch, [
        *FORK, ("s4", _over(third, REDIS)), ("s5", _retract(MEMCACHED))])
    section = _parts(brief(str(out)))["Conflicts"]
    assert _id(VALKEY) in section and _id(third) in section
    assert _id(MEMCACHED) not in section
    result = session_why_across(str(out), VALKEY)
    assert result["has_conflict"] is True
    head, = result["matches"]
    assert head["supersession"]["conflict"]["heads"] == sorted([_id(VALKEY), _id(third)])


def test_a_fork_with_every_side_withdrawn_names_them_all(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        *FORK, ("s4", f"{_retract(MEMCACHED)}\n\n{_retract(VALKEY)}")])
    text = _assert_current(out, [], [REDIS, MEMCACHED, VALKEY])
    assert "unresolved fork" not in text
    assert _parts(text)["Changed choices"].count("→") == 2
    assert _parts(text)["Retracted"].count("withdrawn") == 2


# ---------------------------------------------------------- READ-3


def test_default_resume_leaves_out_what_another_session_withdrew(
        tmp_path, monkeypatch, capsys):
    kept = "Decision: write the changelog by hand."
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{RULE}\n\n{REDIS}\n\n{PORT}\n\n{kept}"),
        ("s2", f"{_over(MEMCACHED, REDIS)}\n\n{_retract(PORT)}\n\n{_retract(RULE)}"),
        ("s1", "Thanks, carrying on with the next item.")])
    result = session_resume(str(out))
    assert result["session"] == "s1"
    assert [row["text"] for row in result["decisions"]] == [kept]
    assert result["constraints"] == []
    assert (result["counts"]["decisions"], result["counts"]["constraints"]) == (1, 0)
    # A session that is asked for by name still shows what it holds.
    everything = {RULE, REDIS, PORT, kept}
    for held in (session_resume(str(out), "s1"),
                 session_decisions(*load_session(str(out), "s1")),
                 session_decisions(*load_session(str(out), "s1"),
                                   ledger_dir=str(out))):
        assert {row["text"] for key in ("decisions", "constraints")
                for row in held[key]} == everything


def test_default_resume_lists_a_fact_that_another_session_restated(
        tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s1", _retract(RULE)), ("s2", RULE),
        ("s1", "Thanks, carrying on with the next item.")])
    result = session_resume(str(out))
    assert result["session"] == "s1"
    assert [row["text"] for row in result["constraints"]] == [RULE]


# ---------------------------------- a decision that another session withdrew


def _decisions(out, capsys, *session):
    """What ``session decisions`` gives, by the CLI and by MCP alike."""
    from ctxpack.integrations.mcp_server import handle_session_decisions

    assert main(["session", "decisions", "--ledger", str(out),
                 *(("--session", *session) if session else ())]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown == json.loads(handle_session_decisions(
        {"ledger_dir": str(out), **({"session": session[0]} if session else {})}))
    assert {"session", "decisions", "constraints", "failed_approaches", "unmarked",
            "counts", "changed_choices", "conflicts"} <= set(shown)
    return shown


def _withdrawn_elsewhere(tmp_path, monkeypatch, *after):
    monkeypatch.chdir(tmp_path)  # The MCP tools log their use there.
    return _bank(tmp_path, monkeypatch, [
        ("s1", f"{RULE}\n\n{REDIS}\n\n{PORT}"),
        ("s2", f"{_over(MEMCACHED, REDIS, 'faster')}\n\n{_retract(RULE, 'team grew')}"),
        *after])


BACK = ("s1", "Thanks, carrying on with the next item.")


def test_session_decisions_agrees_with_resume_on_what_is_current(
        tmp_path, monkeypatch, capsys):
    """The older session was packed last, so both answer from it."""
    out = _withdrawn_elsewhere(tmp_path, monkeypatch, BACK)
    shown, resumed = _decisions(out, capsys), session_resume(str(out))
    assert shown["session"] == resumed["session"] == "s1"
    for key in ("decisions", "constraints"):
        assert shown[key] == resumed[key]
        assert shown["counts"][key] == resumed["counts"][key]
    assert [row["text"] for row in shown["decisions"]] == [PORT]
    assert shown["constraints"] == []
    # What was left out is named, with the reason.
    assert shown["changed_choices"] == [{
        "old_id": _id(REDIS), "new_id": _id(MEMCACHED),
        "was": REDIS.split(": ")[1], "now": MEMCACHED, "reason": "faster"}]
    gone, = shown["retracted"]
    assert (gone["fact_id"], gone["text"], gone["session"]) == (_id(RULE), RULE, "s2")
    assert gone["reason"] == "team grew"


@pytest.mark.parametrize("after", [(), (BACK,)])
def test_a_named_session_marks_what_another_one_withdrew(
        tmp_path, monkeypatch, capsys, after):
    out = _withdrawn_elsewhere(tmp_path, monkeypatch, *after)
    shown, resumed = _decisions(out, capsys, "s1"), session_resume(str(out), "s1")
    for rows in (shown, resumed):
        redis, port = rows["decisions"]
        rule, = rows["constraints"]
        assert (redis["text"], port["text"], rule["text"]) == (REDIS, PORT, RULE)
        by, = redis["superseded_by"]
        assert (by["fact_id"], by["reason"], by["session"]) == (
            _id(MEMCACHED), "faster", "s2")
        assert (rule["retracted"]["reason"], rule["retracted"]["session"]) == (
            "team grew", "s2")
        assert set(port) == {"turn", "text", "section", "fact_id"}
    assert "retracted" not in shown  # Nothing was left out.
    # The stored gist is older than the withdrawal, so the answer opens with it.
    first = resumed["gist"].split("# Session memory")[0]
    assert first.startswith("## No longer current")
    assert f"- {REDIS} [superseded by `{_id(MEMCACHED)}` (faster)]" in first
    assert f"- {RULE} [retracted (team grew)]" in first and PORT not in first


def test_a_session_that_nobody_overruled_reads_as_before(
        tmp_path, monkeypatch, capsys):
    """Regression pin: no new key, no mark, and the stored gist as it is. The
    changes of other sessions are not reported here."""
    out = _withdrawn_elsewhere(tmp_path, monkeypatch, ("s3", QUEUE))
    for shown in (_decisions(out, capsys), _decisions(out, capsys, "s3")):
        assert [row["text"] for row in shown["decisions"]] == [QUEUE]
        assert shown["changed_choices"] == [] == shown["conflicts"]
        assert not {"retracted", "note"} & set(shown)
    resumed = session_resume(str(out), "s3")
    assert "note" not in resumed
    assert resumed["gist"] == (out / "session-s3-gist.md").read_text(
        encoding="utf-8").strip()


def test_session_decisions_shows_a_fork_only_where_the_session_is_part_of_it(
        tmp_path, monkeypatch, capsys):
    """Two other sessions each replaced a choice of the first one."""
    out = _bank(tmp_path, monkeypatch, [*FORK, ("s4", PORT), BACK])
    for shown in (_decisions(out, capsys), _decisions(out, capsys, "s1")):
        fork, = shown["conflicts"]
        assert fork["roots"] == [_id(REDIS)]
        assert {head["text"] for head in fork["heads"]} == {MEMCACHED, VALKEY}
    assert _decisions(out, capsys, "s4")["conflicts"] == []


def test_session_decisions_says_what_a_retraction_in_the_session_took(
        tmp_path, monkeypatch, capsys):
    out = _bank(tmp_path, monkeypatch, [("s1", PORT), ("s1", _retract(PORT))])
    for shown in (_decisions(out, capsys), _decisions(out, capsys, "s1")):
        assert shown["decisions"] == []
        assert [row["fact_id"] for row in shown["retracted"]] == [_id(PORT)]


def test_a_named_session_lists_a_fact_that_another_one_restated(
        tmp_path, monkeypatch, capsys):
    """This session withdrew it, but a later one brought it back."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", RULE), ("s1", _retract(RULE)), ("s2", RULE)])
    shown = _decisions(out, capsys, "s1")
    assert [row["text"] for row in shown["constraints"]] == [RULE]
    assert "retracted" not in shown and "retracted" not in shown["constraints"][0]


def test_session_decisions_says_when_an_order_is_not_proven(
        tmp_path, monkeypatch, capsys):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", PORT), ("s2", RULE, False), ("s2", "Thanks."),
        ("s1", _retract(RULE))])
    _forget_times(out)
    shown = _decisions(out, capsys, "s2")
    assert [row["text"] for row in shown["constraints"]] == [RULE]
    assert shown["note"].count(UNPROVEN) == 1
    assert session_resume(str(out), "s2")["note"] == shown["note"]


def test_session_decisions_names_a_file_that_it_could_not_read(
        tmp_path, monkeypatch, capsys):
    out = _withdrawn_elsewhere(tmp_path, monkeypatch, BACK)
    (out / "session-s2.ctx").write_bytes(b"\xff\xfe")
    assert "session-s2.ctx" in _decisions(out, capsys)["note"]


def test_a_milestone_that_is_done_stays_out_with_the_ledger_given(
        tmp_path, monkeypatch):
    """Forward guard: the rule of the whole ledger must not bring it back."""
    only = "Decision: pin the parser (milestone 4 only)."
    out = _bank(tmp_path, monkeypatch, [("s1", f"{only}\n\n{PORT}")])
    rows = session_decisions(*load_session(str(out)), ledger_dir=str(out),
                             done_milestones=("m4",))["decisions"]
    assert [row["text"] for row in rows] == [PORT]


DRAGONFLY = "Decision: use Dragonfly for the cache layer."
KEYDB = "Decision: use KeyDB for the cache layer."
CHAIN = [("s1", REDIS), ("s2", _over(MEMCACHED, REDIS, "faster"))]


def test_changed_choices_follow_a_chain_through_other_sessions(
        tmp_path, monkeypatch, capsys):
    out = _bank(tmp_path, monkeypatch, [
        *CHAIN, ("s3", _over(VALKEY, MEMCACHED, "licence")),
        ("s4", _over(KEYDB, VALKEY, "threads")), BACK])
    for shown in (_decisions(out, capsys), _decisions(out, capsys, "s1")):
        first, second, third = sorted(
            shown["changed_choices"],
            key=lambda row: [MEMCACHED, VALKEY, KEYDB].index(row["now"]))
        by, = first["superseded_by"]
        assert (by["fact_id"], by["reason"], by["session"]) == (
            _id(VALKEY), "licence", "s3")
        assert second["old_id"] == _id(MEMCACHED)
        assert second["superseded_by"][0]["fact_id"] == _id(KEYDB)
        assert third["old_id"] == _id(VALKEY)
        assert set(third) == {"old_id", "new_id", "was", "now", "reason"}
    # The named session keeps the row, which says where the chain ends.
    row, = shown["decisions"]
    assert row["superseded_by"][0]["fact_id"] == _id(MEMCACHED)
    assert row["leads_to"] == [{"fact_id": _id(KEYDB), "text": KEYDB}]
    resumed = session_resume(str(out), "s1")
    assert resumed["decisions"] == shown["decisions"]
    assert (f"- {REDIS} [superseded by `{_id(MEMCACHED)}` (faster); "
            f"now `{_id(KEYDB)}` ({KEYDB})]") in resumed["gist"]


def test_changed_choices_say_that_the_new_choice_was_retracted_elsewhere(
        tmp_path, monkeypatch, capsys):
    out = _bank(tmp_path, monkeypatch, [
        *CHAIN, ("s3", _retract(MEMCACHED, "no cache at all")), BACK])
    for shown in (_decisions(out, capsys), _decisions(out, capsys, "s1")):
        change, = shown["changed_choices"]
        assert change["now"] == MEMCACHED
        assert (change["retracted"]["reason"], change["retracted"]["session"]) == (
            "no cache at all", "s3")
    end, = shown["decisions"][0]["leads_to"]
    assert end["fact_id"] == _id(MEMCACHED) and "retracted" in end
    assert (f"then `{_id(MEMCACHED)}` retracted (no cache at all)]"
            in session_resume(str(out), "s1")["gist"])


def test_a_chain_goes_on_past_sessions_whose_files_are_gone(
        tmp_path, monkeypatch, capsys):
    """Only the journal still names the later choices."""
    out = _bank(tmp_path, monkeypatch, [
        *CHAIN, ("s3", _over(VALKEY, MEMCACHED, "licence")), BACK])
    for sid in ("s2", "s3"):
        (out / f"session-{sid}.ctx").unlink()
    change, = _decisions(out, capsys)["changed_choices"]
    assert change["new_id"] == _id(MEMCACHED)
    assert change["superseded_by"][0]["fact_id"] == _id(VALKEY)


DEEP = [*CHAIN, ("s3", _over(VALKEY, MEMCACHED)), ("s4", _over(DRAGONFLY, VALKEY)),
        ("s5", _over(KEYDB, VALKEY))]


@pytest.mark.parametrize("history,held,lost", [
    (CHAIN, REDIS, ()),
    ([*CHAIN, ("s3", _retract(REDIS))], REDIS, ()),
    ([*CHAIN, ("s3", _over(VALKEY, REDIS))], REDIS, ()),
    ([*CHAIN, ("s3", _over(VALKEY, REDIS))], REDIS, ("s2", "s3")),
    ([*CHAIN, ("s3", _over(VALKEY, REDIS)), ("s4", _retract(VALKEY))], REDIS, ()),
    (DEEP, REDIS, ()), (DEEP, MEMCACHED, ()), (DEEP, VALKEY, ()),
    (DEEP, VALKEY, ("s4", "s5")),
])
def test_every_row_that_session_decisions_leaves_out_is_named(
        tmp_path, monkeypatch, capsys, history, held, lost):
    """``lost`` are sessions whose file is gone: the journal has their ids."""
    holder = next(sid for sid, said in history if said.startswith(held))
    out = _bank(tmp_path, monkeypatch, [*history, (holder, BACK[1])])
    for sid in lost:
        (out / f"session-{sid}.ctx").unlink()
    shown = _decisions(out, capsys)
    assert shown["session"] == holder and shown["decisions"] == []
    named = {row["old_id"] for row in shown["changed_choices"]}
    named |= {row["fact_id"] for row in shown.get("retracted", ())}
    named |= {fid for fork in shown["conflicts"] for fid in fork["facts"]}
    assert _id(held) in named
    if history is DEEP:
        fork, = shown["conflicts"]
        assert fork["roots"] == [_id(REDIS)] and shown["changed_choices"] == []
        assert {row["fact_id"] for row in fork["heads"]} == {
            _id(DRAGONFLY), _id(KEYDB)}
