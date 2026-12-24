"""Recall must not deny a fact that an earlier session holds.

``session recall`` searched the latest session only, but its note claimed a
search of the full ledger and told the agent to answer 'not in memory'.
Now a miss in the latest session goes on to the others, newest first, and
every note says what was searched.

Every test here fails on the parent commit unless its docstring says
otherwise.
"""

from __future__ import annotations

import json

import pytest

from ctxpack.agent import ledger
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.retention import apply_retention, plan_retention
from ctxpack.agent.session_reader import (
    load_session,
    session_recall,
    session_why,
    session_why_across,
)
from ctxpack.cli.main import main
from ctxpack.integrations import mcp_server

RULE = "Constraint: MAX_RETRY_COUNT must stay 7."
OTHER = "Decision: rename the quokka module."
FULL = "after searching the full ledger"
NO_ID = "0123456789abcdef"


def _bank(root, sid, *lines, archive=False, bash=""):
    blocks = [{"type": "text", "text": "\n".join(lines)}]
    if bash:
        blocks.append({"type": "tool_use", "id": "t1", "name": "Bash",
                       "input": {"description": bash, "command": "ls"}})
    entry = {"type": "assistant", "sessionId": sid, "isSidechain": False,
             "timestamp": "2026-12-06T10:00:00Z", "isMeta": False,
             "message": {"role": "assistant", "content": blocks}}
    path = root / f"{sid}.jsonl"
    path.write_text(json.dumps(entry), encoding="utf-8")
    out = root / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-12-06", archive=archive)
    return str(out)


def _cli(capsys, out, *args):
    capsys.readouterr()
    assert main(["session", "recall", *args, "--ledger", out]) == 0
    return capsys.readouterr().out


def _mcp(out, **args):
    return json.loads(mcp_server._HANDLERS["ctx/session_recall"](
        {"ledger_dir": out, **args}))


def _break(out, sid):
    path = next(p for p in ledger.committed_paths(out).values() if sid in p)
    with open(path, "wb") as handle:
        handle.write(b"\xff\xfe not text")


@pytest.fixture(autouse=True)
def _no_telemetry_file(monkeypatch):
    """The server's own log goes to the working directory."""
    monkeypatch.setattr(mcp_server, "_telemetry", None)


@pytest.fixture
def two(tmp_path):
    _bank(tmp_path, "aaaaaaaa-1", RULE)
    return _bank(tmp_path, "bbbbbbbb-1", OTHER)


def test_a_fact_in_an_earlier_session_is_found_and_named(two, capsys):
    text = _cli(capsys, two, "MAX_RETRY_COUNT")
    assert text.startswith("[session=aaaaaaaa-1, found=True")
    assert RULE in text and "Not in the latest session (bbbbbbbb-1)" in text
    got = _mcp(two, query="MAX_RETRY_COUNT")
    assert (got["session"], got["found"]) == ("aaaaaaaa-1", True)
    assert RULE in got["text"] and got["sessions_searched"] == 2
    assert "Found in session aaaaaaaa-1" in got["note"]


def test_fact_ids_and_section_names_are_found_in_an_earlier_session(two, capsys):
    match = session_why_across(two, "MAX_RETRY_COUNT")["matches"][0]
    fid = next(f["value"] for f in match["fields"] if f["key"] == "FACT-ID")
    for key in (fid, match["section"]):
        assert RULE in _cli(capsys, two, "--section", key)
        assert _mcp(two, section=key)["session"] == "aaaaaaaa-1"


def test_the_newest_other_session_answers(tmp_path):
    _bank(tmp_path, "aaaaaaaa-1", RULE)
    _bank(tmp_path, "bbbbbbbb-1", "Constraint: MAX_RETRY_COUNT must stay 9.")
    out = _bank(tmp_path, "cccccccc-1", OTHER)
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["session"] == "bbbbbbbb-1" and "stay 9" in got["text"]
    assert "other sessions not searched: 1." in got["note"]
    assert "`ctxpack session why <key>`" in got["note"]


def test_a_resumed_session_ranks_by_its_last_checkpoint(tmp_path):
    """It started first, but it holds the value that was banked last."""
    _bank(tmp_path, "aaaaaaaa-1", OTHER)
    _bank(tmp_path, "bbbbbbbb-1", RULE)
    newer = "Constraint: MAX_RETRY_COUNT must stay 9."
    _bank(tmp_path, "aaaaaaaa-1", OTHER, newer)
    out = _bank(tmp_path, "cccccccc-1", OTHER)
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["session"] == "aaaaaaaa-1" and newer in got["text"]
    # A later backfill of the older session does not make it newer.
    _bank(tmp_path, "bbbbbbbb-1", RULE, archive=True)
    assert _mcp(out, query="MAX_RETRY_COUNT")["session"] == "aaaaaaaa-1"


def test_sessions_deleted_by_retention_are_not_called_corrupt(tmp_path, capsys):
    for sid in ("aaaaaaaa-1", "bbbbbbbb-1", "cccccccc-1", "dddddddd-1"):
        out = _bank(tmp_path, sid, RULE if sid[0] in "ac" else OTHER)
    apply_retention(out, 2, plan_retention(out, 2).plan_hash)
    capsys.readouterr()
    miss = _mcp(out, query="ZEBRA")
    assert "No longer in the ledger: bbbbbbbb-1, aaaaaaaa-1." in miss["note"]
    assert miss["sessions_searched"] == 2 and FULL not in miss["note"]
    hit = _mcp(out, query="MAX_RETRY_COUNT")
    assert hit["session"] == "cccccccc-1"
    assert "other sessions not searched: 0." in hit["note"]
    assert "session why" not in hit["note"]
    assert capsys.readouterr().err == ""


def test_a_per_session_number_is_not_looked_up_in_other_sessions(
        tmp_path, capsys):
    _bank(tmp_path, "aaaaaaaa-1", RULE, bash="count the wombats")
    out = _bank(tmp_path, "bbbbbbbb-1", OTHER)
    for name in ("TOOL-BASH-0001", "entity-tool-bash-0001"):
        got = _mcp(out, section=name)
        assert (got["session"], got["found"]) == ("bbbbbbbb-1", False)
        assert f"{name}: numbered per session" in got["note"]
        assert "asserted absence for one session" in got["note"]
        assert "wombats" in _mcp(out, section=name, session="aaaaaaaa-1")["text"]
        assert "wombats" not in _cli(capsys, out, "--section", name)
    # The other names of the same call are still looked up.
    rule = session_why_across(out, "MAX_RETRY_COUNT")["matches"][0]["section"]
    got = _mcp(out, section=f"TOOL-BASH-0001,{rule}")
    assert got["session"] == "aaaaaaaa-1" and RULE in got["text"]
    assert "wombats" not in got["text"]
    assert "TOOL-BASH-0001: numbered per session" in got["note"]
    note = _mcp(out, section="TOOL-BASH-0001,DECISION-ZEBRA")["note"]
    assert FULL in note and "TOOL-BASH-0001: numbered per session" in note


def test_a_backfilled_session_does_not_count_as_newer(tmp_path):
    """Its journal row is the last one, but the session itself is old."""
    _bank(tmp_path, "aaaaaaaa-1", "Constraint: MAX_RETRY_COUNT must stay 9.")
    _bank(tmp_path, "bbbbbbbb-1", OTHER)
    out = _bank(tmp_path, "cccccccc-1", RULE, archive=True)
    assert _mcp(out, query="MAX_RETRY_COUNT")["session"] == "aaaaaaaa-1"


def test_newest_means_what_the_brief_means(tmp_path):
    """One order for both, so recall and the brief cannot disagree."""
    for sid, archive in (("aaaaaaaa-1", False), ("bbbbbbbb-1", False),
                         ("dddddddd-1", True), ("eeeeeeee-1", True),
                         ("aaaaaaaa-1", False), ("dddddddd-1", True),
                         ("cccccccc-1", False)):
        out = _bank(tmp_path, sid, OTHER if sid[0] == "c" else RULE,
                    archive=archive)
    left = ledger.recency_session_order(out)
    assert left == ["dddddddd-1", "eeeeeeee-1", "bbbbbbbb-1", "aaaaaaaa-1",
                    "cccccccc-1"]
    left.pop()                                     # the latest has no match
    while left:
        assert _mcp(out, query="MAX_RETRY_COUNT")["session"] == left[-1]
        (tmp_path / "ctx" / f"session-{left.pop()}.ctx").unlink()


def test_a_session_file_without_a_journal_row_is_searched(two, tmp_path):
    journal = tmp_path / "ctx" / "checkpoints.jsonl"
    rows = journal.read_text(encoding="utf-8").splitlines(keepends=True)
    journal.write_text(rows[-1], encoding="utf-8")
    assert _mcp(two, query="MAX_RETRY_COUNT")["session"] == "aaaaaaaa-1"


@pytest.mark.parametrize("key", ["ZEBRA", NO_ID])
def test_a_full_search_without_a_match_says_so(two, capsys, key):
    got = _mcp(two, query=key)
    assert got["found"] is False and got["sessions_searched"] == 2
    assert "asserted absence" in got["note"] and FULL in got["note"]
    assert "Answer 'not in memory'" in got["note"]
    assert "session" not in got          # no one session stands for the search
    alone = [session_recall(*load_session(two, sid), query=key)
             for sid in ("aaaaaaaa-1", "bbbbbbbb-1")]
    assert got["searched_entities"] == sum(r["searched_entities"] for r in alone)
    assert got["note"] in _cli(capsys, two, key)


@pytest.mark.parametrize("deleted,what", [
    (False, "Could not be read"), (True, "No longer in the ledger")],
    ids=["damaged", "deleted"])
def test_a_session_that_cannot_be_searched_is_named_and_the_claim_withheld(
        two, tmp_path, capsys, deleted, what):
    out = _bank(tmp_path, "cccccccc-1", "Decision: keep the wombat table.")
    if deleted:
        (tmp_path / "ctx" / "session-aaaaaaaa-1.ctx").unlink()
    else:
        _break(out, "aaaaaaaa-1")
    capsys.readouterr()
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["found"] is False and got["sessions_searched"] == 2
    assert ("corrupt" in capsys.readouterr().err) is not deleted
    assert f"{what}: aaaaaaaa-1." in got["note"]
    assert ("Could not be read" in got["note"]) is not deleted
    assert "asserted absence for those only, not for the full ledger" in got["note"]
    assert FULL not in got["note"]
    assert "Answer 'not in memory'" not in got["note"]
    assert got["note"] in _cli(capsys, out, "MAX_RETRY_COUNT")


def test_a_match_past_an_unreadable_newer_session_says_so(two, tmp_path):
    out = _bank(tmp_path, "cccccccc-1", "Decision: keep the wombat table.")
    _break(out, "bbbbbbbb-1")
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["session"] == "aaaaaaaa-1"
    assert "Could not be read: bbbbbbbb-1." in got["note"]


def test_a_match_names_a_deleted_session_that_was_not_reached(tmp_path):
    """A withdrawal of the match was in it. The resumed session answers."""
    out = _bank(tmp_path, "aaaaaaaa-1", RULE)
    match = session_why_across(out, "MAX_RETRY_COUNT")["matches"][0]
    fact = next(f["value"] for f in match["fields"] if f["key"] == "FACT-ID")
    _bank(tmp_path, "bbbbbbbb-1", f"Retracted: {fact} - the limit is gone.")
    _bank(tmp_path, "aaaaaaaa-1", RULE)
    _bank(tmp_path, "cccccccc-1", OTHER)
    assert "was retracted" in _mcp(out, query="MAX_RETRY_COUNT")["note"]
    apply_retention(out, 2, plan_retention(out, 2).plan_hash)
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["session"] == "aaaaaaaa-1"
    assert "No longer in the ledger: bbbbbbbb-1." in got["note"]


def test_a_match_names_an_unreadable_session_that_was_not_reached(
        two, tmp_path):
    """A withdrawal of the match could be in it."""
    _bank(tmp_path, "cccccccc-1", RULE)
    out = _bank(tmp_path, "dddddddd-1", OTHER)
    _break(out, "aaaaaaaa-1")
    note = _mcp(out, query="MAX_RETRY_COUNT")["note"]
    assert "Found in session cccccccc-1" in note
    assert "Could not be read: aaaaaaaa-1." in note
    assert "other sessions not searched: 1." in note       # bbbbbbbb-1


@pytest.mark.parametrize("name", ["events.jsonl", "checkpoints.jsonl"])
@pytest.mark.parametrize("line,reason", [
    (b"\xff\xfe", "not valid UTF-8"), (b'{"torn', "not a JSON object")],
    ids=["bytes", "torn"])
def test_a_damaged_row_is_named_and_the_full_claim_withheld(
        two, tmp_path, capsys, name, line, reason):
    """The row may be a retraction of the match, or a session that recall
    never came to."""
    path = tmp_path / "ctx" / name
    rows = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(rows[0] + line + b"\n" + b"".join(rows[1:]))
    named = f"DAMAGED and not used: {name} line 2 ({reason})."
    hit, miss = (_mcp(two, query=q) for q in ("MAX_RETRY_COUNT", "ZEBRA"))
    assert hit["session"] == "aaaaaaaa-1" and RULE in hit["text"]
    for note in (hit["note"], miss["note"],
                 _mcp(two, section="TOOL-BASH-0001")["note"]):
        assert named in note and "`ctxpack status` says what to do" in note
    assert "not for the full ledger" in miss["note"]
    assert FULL not in miss["note"]
    assert "Answer 'not in memory'" not in miss["note"]
    # Status reports the same place in the same words.
    capsys.readouterr()
    main(["status", "--ledger", two])
    assert f"DAMAGED {name} line 2 ({reason})." in capsys.readouterr().out


def test_damage_that_recall_does_not_read_is_not_named(two, tmp_path):
    """Forward guard for the claim: protected.json holds no banked fact."""
    (tmp_path / "ctx" / "protected.json").write_bytes(b"\xff")
    note = _mcp(two, query="ZEBRA")["note"]
    assert FULL in note and "DAMAGED" not in note


def test_a_long_list_of_unreadable_sessions_is_cut(tmp_path):
    for n in range(7):
        _bank(tmp_path, f"old{n}0000-1", OTHER)
        out = str(tmp_path / "ctx")
        _break(out, f"old{n}0000-1")
    _bank(tmp_path, "zzzzzzzz-1", OTHER)
    note = _mcp(out, query="ZEBRA")["note"]
    assert "old60000-1" in note and "old20000-1 and 2 more." in note
    assert "old10000-1" not in note


@pytest.mark.parametrize("key", ["MAX_RETRY_COUNT", NO_ID])
def test_an_explicit_session_claims_that_session_only(two, capsys, key):
    doc, sid = load_session(two, "bbbbbbbb-1")
    notes = [session_recall(doc, sid, query=key)["note"],
             _mcp(two, query=key, session="bbbbbbbb-1")["note"]]
    if key == "MAX_RETRY_COUNT":
        notes.append(session_why(doc, sid, key)["note"])
    for note in notes:
        assert note == notes[0]
        assert "in session bbbbbbbb-1: asserted absence" in note
        assert FULL not in note and "Answer 'not in memory'" not in note
        assert "ctxpack session why" in note and "leave out --session" in note
    text = _cli(capsys, two, key, "--session", "bbbbbbbb-1")
    assert text.startswith("[session=bbbbbbbb-1, found=False")
    assert notes[0] in text


def test_a_per_session_number_gets_advice_that_works(tmp_path, capsys):
    """No wider search looks such a number up, so none is offered."""
    _bank(tmp_path, "aaaaaaaa-1", RULE, bash="count the wombats")
    out = _bank(tmp_path, "bbbbbbbb-1", OTHER)
    doc, sid = load_session(out, "bbbbbbbb-1")
    note = _mcp(out, section="TOOL-BASH-0001", session=sid)["note"]
    for text in (note, session_why(doc, sid, "TOOL-BASH-0001")["note"],
                 _cli(capsys, out, "--section", "tool-bash-0001",
                      "--session", sid)):
        assert "-0001: numbered per session" in text
        assert "asserted absence for that session only" in text
        assert "leave out --session" not in text
        assert "ctxpack session why" not in text
    # What it does advise lists the names.
    assert f"`ctxpack session recall --session {sid}`" in note
    assert "DECISION-" in _cli(capsys, out, "--session", sid)
    mixed = _mcp(out, section="TOOL-BASH-0001,DECISION-ZEBRA",
                 session=sid)["note"]
    assert "leave out --session" in mixed
    assert "TOOL-BASH-0001: numbered per session" in mixed


@pytest.mark.parametrize("line,what", [
    ("Retracted: {fid} - the vendor lifted the limit.", "retracted"),
    ("Constraint: no limit applies to the vendor client.\n"
     "Supersedes: {fid} - the vendor lifted the limit.", "superseded")])
def test_a_withdrawn_fact_from_another_session_is_not_shown_as_current(
        tmp_path, line, what):
    out = _bank(tmp_path, "aaaaaaaa-1", RULE, "Constraint: the wombat stays.")
    match = session_why_across(out, "MAX_RETRY_COUNT")["matches"][0]
    fid = next(f["value"] for f in match["fields"] if f["key"] == "FACT-ID")
    _bank(tmp_path, "bbbbbbbb-1", *line.format(fid=fid).split("\n"))
    _bank(tmp_path, "cccccccc-1", OTHER)
    got = _mcp(out, query="MAX_RETRY_COUNT")
    assert got["session"] == "aaaaaaaa-1" and RULE in got["text"]
    assert f"No longer current: {fid} was {what}." in got["note"]
    assert "No longer current" not in _mcp(out, query="wombat")["note"]


def test_a_match_in_the_latest_session_is_unchanged(two, capsys):
    """Regression pin: byte for byte the single-session answer, and the
    index still lists the latest session only."""
    doc, sid = load_session(two)
    handler = mcp_server._HANDLERS["ctx/session_recall"]
    for query in ("quokka", ""):
        want = session_recall(doc, sid, query=query)
        assert "sessions_searched" not in want
        assert handler({"ledger_dir": two, "query": query}) == json.dumps(
            want, indent=2)
        assert _cli(capsys, two, query) == _cli(
            capsys, two, query, "--session", sid)


def test_an_uncommitted_session_text_is_not_searched(two, tmp_path):
    """Forward guard: other sessions are read through ``committed_paths``.
    A pending file counts when the journal names it, and not otherwise."""
    path = tmp_path / "ctx" / "session-aaaaaaaa-1.ctx"
    pending = path.with_name(path.name + ledger.PENDING_SUFFIX)
    pending.write_text(path.read_text(encoding="utf-8").replace(
        "MAX_RETRY_COUNT", "ZEBRA"), encoding="utf-8")
    assert _mcp(two, query="ZEBRA")["found"] is False


def test_a_pending_text_that_the_journal_committed_is_searched(two, tmp_path):
    path = tmp_path / "ctx" / "session-aaaaaaaa-1.ctx"
    path.rename(path.with_name(path.name + ledger.PENDING_SUFFIX))
    assert _mcp(two, query="MAX_RETRY_COUNT")["session"] == "aaaaaaaa-1"
