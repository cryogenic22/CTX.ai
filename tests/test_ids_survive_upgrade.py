"""A withdrawal still applies when a newer version gives its target a new id.

A fact id is a hash of kind and text. When a newer parser reads a transcript to
another text or kind, the old ``Supersedes:`` and ``Retracted:`` lines name an
id that no row has any more. The checkpoint records old id and new id in its
journal row (``renamed``), and every reader follows them.

``tests/fixtures/ledger_v140`` was written by the released 1.4.0. The other
tests play an older version with ``_older``, which gives chosen statements
another text or kind, so that several upgrades in a row can be tested too.

Every test here fails on the parent commit unless its docstring says otherwise.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
from pathlib import Path

import pytest

import ctxpack.agent.checkpoint as cp
from ctxpack.agent.brief import brief
from ctxpack.agent.conflict_lint import lint_decisions
from ctxpack.agent.fact_order import FactOrder
from ctxpack.agent.fact_rename import fold_renames, renamed_facts
from ctxpack.agent.journal_integrity import verify_journal_integrity
from ctxpack.agent.ledger import iter_checkpoint_rows
from ctxpack.agent.ratification import record_ratification
from ctxpack.agent.retention import apply_retention, plan_retention
from ctxpack.agent.session_reader import (
    load_session, session_decisions, session_recall, session_resume, session_why,
    session_why_across)
from ctxpack.agent.verify import _load_facts
from ctxpack.cli.main import main
from ctxpack.core.factid import fact_id
from ctxpack.integrations.mcp_server import handle_session_recall, handle_session_why

FIXTURE = Path(__file__).parent / "fixtures" / "ledger_v140"

POOL = "Constraint: never exceed max. 5 workers in the pool"
POOL_CUT = "Constraint: never exceed max."
FILES = "Constraint: never exceed max. 9 files in one commit"
REDIS = "Decision: use Redis for the cache layer"
REDIS_HEAD = "### Decision: use Redis for the cache layer"
REDIS_BOLD = "**Decision:** use Redis for the cache layer"
MEMCACHED = "Decision: use Memcached for the cache layer"
JSON_LOGS = "Decision: log in plain JSON lines"
MASKED = "Decision: connect with PGPASSWORD=[REDACTED:secret-assignment] each night"
SECRET = "Decision: connect with PGPASSWORD=quartz-heron-5 each night"
UNSURE = "it is not certain which fact it is now"


def _id(line, kind=""):
    return fact_id(kind or line.lstrip("#* ").split(":")[0].upper(), line)


def _retract(line, why="no longer needed"):
    return f"Retracted: {_id(line)} - {why}"


def _over(new, old, why="it fits better"):
    return f"{new}\nSupersedes: {_id(old)} - {why}"


@contextlib.contextmanager
def _older(monkeypatch, reads):
    """Read as another version does: ``reads`` maps a text that this version
    stores to what that one stores, or to None where it stores nothing. A pair
    is a text and a kind."""
    parse = cp.parse_transcript

    def older(*args, **kwargs):
        parsed = parse(*args, **kwargs)
        ids, kept = {}, {}
        for entity in parsed.corpus.entities:
            fields = {f.key: f for f in entity.fields}
            shown = next((f for f in entity.fields
                          if f.key in ("RULE", "DECISION", "NOTE")), None)
            read = reads.get(shown.value, shown.value) if shown else ""
            if read is None:
                continue
            kind = entity.name.rsplit("-", 1)[0]
            text, kind = read if isinstance(read, tuple) else (read, kind)
            if shown and text != shown.value or kind != entity.name.rsplit("-", 1)[0]:
                fid = fact_id(kind, text)
                ids[fields["FACT-ID"].value] = fid
                fields["FACT-ID"].value = fields["FACT-ID"].raw_value = fid
                shown.value = shown.raw_value = text
                shown.key = {"CONSTRAINT": "RULE", "DECISION": "DECISION",
                             "FAILED-APPROACH": "NOTE"}[kind]
                entity.name = f"{kind}-{fid[:8].upper()}"
            kept.setdefault(entity.name, entity)
        parsed.corpus.entities[:] = kept.values()
        return dataclasses.replace(
            parsed,
            said={ids.get(fid, fid): at for fid, at in parsed.said.items()},
            withdrew={(target, ids.get(by, by)): at
                      for (target, by), at in parsed.withdrew.items()})

    with monkeypatch.context() as patch:
        patch.setattr(cp, "parse_transcript", older)
        yield


class _Ledger:
    """Sessions whose messages are a minute apart, whichever session has them."""

    def __init__(self, tmp_path):
        self.dir, self.out, self.minute = tmp_path, tmp_path / "ctx", 0
        self.held = {}

    def say(self, sid, *texts):
        for text in texts:
            when = f"2026-12-06T{10 + self.minute // 60}:{self.minute % 60:02d}:00Z"
            self.minute += 1
            self.held.setdefault(sid, []).append(json.dumps({
                "type": "assistant", "sessionId": sid, "timestamp": when,
                "message": {"role": "assistant",
                            "content": [{"type": "text", "text": text}]}}))

    def pack(self, *sids, **options):
        for sid in sids:
            path = self.dir / f"{sid}.jsonl"
            path.write_text("\n".join(self.held[sid]) + "\n", encoding="utf-8")
            cp.run_checkpoint(str(path), str(self.out), as_of="2026-12-06",
                              **options)

    def rows(self):
        return list(iter_checkpoint_rows(str(self.out)))

    def live(self):
        return _live(self.out)


def _live(out):
    """What verify holds live, which must be what the brief shows."""
    live = {fact.texts[0] for fact in _load_facts(Path(out)) if fact.live}
    text = brief(str(out))
    shown = text.split("## Open constraints")[-1] if "## Open constraints" in text \
        else text.split("## Decisions")[-1]
    for line in live:
        assert line in shown
    return live


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # The MCP tools log their use there.
    return _Ledger(tmp_path)


# ── The released version ──


@pytest.mark.parametrize("order", ["a", "ab", "ba", "aab", "bba"])
def test_a_ledger_of_1_4_0_keeps_its_withdrawals(tmp_path, order, capsys):
    """Through the CLI, with one or both sessions checkpointed again. ``cut``,
    ``kind`` and ``heading`` changes, inside a session and across two."""
    out = tmp_path / "ctx"
    shutil.copytree(FIXTURE / "ctx", out)
    old_reads = _live(out)
    for name in order:
        assert main(["checkpoint", "--transcript", str(FIXTURE / f"{name}.jsonl"),
                     "--out", str(out), "--as-of", "2026-10-02"]) == 0
    capsys.readouterr()
    assert old_reads == {
        "Decision: keep approx.", "Decision: allow 80 requests a minute",
        "Decision: use memcached for the cache layer"}
    assert _live(out) == {
        "Decision: keep approx. 7 days of logs on disk",
        "Decision: allow 80 requests a minute",
        "Decision: use memcached for the cache layer"}
    text = brief(str(out))
    assert "was: rate is approx. 40 requests, i.e. small" in text
    assert "was: going with redis for the cache layer" in text
    assert "not in ledger" not in text
    assert text.count("withdrawn") == 3
    assert verify_journal_integrity(out).ok


def test_the_live_set_equals_a_ledger_built_from_scratch(tmp_path):
    """The scratch ledger reads the same messages, whose lines name the new
    ids, since nothing there knows the old ones."""
    out = tmp_path / "ctx"
    shutil.copytree(FIXTURE / "ctx", out)
    for name in "ab":
        cp.run_checkpoint(str(FIXTURE / f"{name}.jsonl"), str(out), as_of="2026-10-02")
    now = {item["fact_id"]: item["now"]
           for row in iter_checkpoint_rows(str(out)) for item in row.get("renamed", ())}
    assert len(now) == 5
    scratch = tmp_path / "scratch"
    for name in "ab":
        text = (FIXTURE / f"{name}.jsonl").read_text(encoding="utf-8")
        for old, new in now.items():
            text = text.replace(old, new)
        path = tmp_path / f"{name}.jsonl"
        path.write_text(text, encoding="utf-8")
        cp.run_checkpoint(str(path), str(scratch), as_of="2026-10-02")
    assert _live(out) == _live(scratch)


# ── Several upgrades, several sessions ──


@pytest.mark.parametrize("withdrawn_as", [REDIS_BOLD, REDIS_HEAD, REDIS])
def test_a_chain_of_upgrades(ledger, monkeypatch, withdrawn_as):
    """Forward guard for the last form, whose id is the current one."""
    ledger.say("first001", REDIS)
    ledger.say("second02", _retract(withdrawn_as))
    for text in (REDIS_BOLD, REDIS_HEAD, REDIS):
        with _older(monkeypatch, {REDIS: text}):
            ledger.pack("first001")
            if text == withdrawn_as:
                ledger.pack("second02")
    assert ledger.live() == set()
    # The checkpoint itself follows the renames of its session's earlier rows.
    # Nobody had withdrawn the last form yet when it was packed.
    gist = (ledger.out / "session-first001-gist.md").read_text(encoding="utf-8")
    assert ("use Redis" in gist) is (withdrawn_as == REDIS)


def test_a_text_that_goes_back_to_its_first_form(ledger, monkeypatch):
    """Forward guard: two versions that take turns leave no loop behind."""
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _retract(REDIS), _retract(REDIS_BOLD))
    for text in (REDIS, REDIS_BOLD, REDIS, REDIS_BOLD):
        with _older(monkeypatch, {REDIS: text}):
            ledger.pack("first001", "second02")
        assert ledger.live() == {JSON_LOGS}


@pytest.mark.parametrize("again", [("first001",), ("third003",),
                                   ("first001", "third003"),
                                   ("third003", "first001")])
def test_an_id_that_another_session_still_has_means_both(ledger, monkeypatch, again):
    """The statement that kept the id and the one that lost it stay withdrawn,
    also where the shared id stood for two different texts."""
    ledger.say("first001", POOL)
    ledger.say("third003", FILES)
    ledger.say("second02", _retract(POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT, FILES: POOL_CUT}):
        ledger.pack("first001", "third003", "second02")
        assert ledger.live() == set()
    ledger.pack(*again)
    assert ledger.live() == set()


def test_a_session_that_never_had_the_old_id_is_not_withdrawn(ledger, monkeypatch):
    """The line named the text of one session only. Another one stated the new
    text itself, and nothing withdrew that."""
    ledger.say("first001", POOL)
    ledger.say("third003", "Decision: list the limits\n" + POOL)
    ledger.say("second02", _retract(POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT}):
        ledger.pack("first001", "second02")
    ledger.pack("third003", "first001")
    assert POOL in ledger.live()
    assert f"`{_id(POOL)}` stays current" in brief(str(ledger.out))


@pytest.mark.parametrize("again", [False, True])
def test_a_fact_stated_again_after_the_line_that_names_its_old_id(
        ledger, monkeypatch, again):
    """The last word counts, inside one session and by the new id. The case
    that states it again is a forward guard."""
    ledger.say("first001", REDIS, _retract(REDIS_BOLD), *([REDIS] if again else []))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001")
    ledger.pack("first001")
    assert ledger.live() == ({REDIS} if again else set())


def test_an_archive_checkpoint_records_it_too(ledger, monkeypatch):
    """``ctxpack backfill`` packs old sessions this way."""
    ledger.say("first001", POOL)
    ledger.say("second02", _retract(POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT}):
        ledger.pack("first001", "second02")
    ledger.pack("first001", archive=True)
    assert ledger.rows()[-1]["archive"] is True
    assert ledger.live() == set()


def test_a_session_file_that_retention_deleted(ledger, monkeypatch):
    """The journal outlasts the file, so its new ids do too."""
    ledger.say("first001", POOL)
    ledger.say("second02", _over(MEMCACHED, POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT}):
        ledger.pack("first001", "second02")
    ledger.pack("first001", "second02")
    before = brief(str(ledger.out))
    out = str(ledger.out)
    apply_retention(out, 1, plan_retention(out, 1).plan_hash)
    assert not (ledger.out / "session-first001.ctx").exists()
    assert _id(POOL) in before and _id(POOL) in brief(str(ledger.out))
    assert ledger.live() == {MEMCACHED}


# ── Never a guess ──


def _two_in_one(ledger, monkeypatch):
    ledger.say("first001", f"{POOL}\n{FILES}", JSON_LOGS)
    ledger.say("second02", _retract(POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT, FILES: POOL_CUT}):
        ledger.pack("first001", "second02")
        assert ledger.live() == {JSON_LOGS}
    ledger.pack("first001", "second02")


def test_two_statements_that_shared_an_id_are_not_guessed_at(ledger, monkeypatch):
    _two_in_one(ledger, monkeypatch)
    assert ledger.live() == {POOL, FILES, JSON_LOGS}
    now = sorted([_id(POOL), _id(FILES)])
    assert [row["renamed"] for row in ledger.rows() if "renamed" in row] == [
        [{"fact_id": _id(POOL_CUT), "maybe": now}]]
    gist = (ledger.out / "session-second02-gist.md").read_text(encoding="utf-8")
    why = json.dumps(session_why_across(str(ledger.out), _id(POOL_CUT)))
    for text in (brief(str(ledger.out)), gist, why):
        assert UNSURE in text
        assert all(fid in text for fid in now)


@pytest.mark.parametrize("named", [SECRET, SECRET.replace("quartz-heron", "amber-otter")])
def test_two_ids_that_become_one_are_not_matched(ledger, monkeypatch, named):
    """Only one of the two was withdrawn, and the new row stands for both."""
    other = SECRET.replace("quartz-heron", "amber-otter")
    ledger.say("first001", MASKED, JSON_LOGS)
    ledger.say("second02", _retract(named))
    with _older(monkeypatch, {MASKED: SECRET, JSON_LOGS: other}):
        ledger.pack("first001", "second02")
    ledger.held["first001"] = [ledger.held["first001"][0]] * 2
    ledger.pack("first001")
    assert MASKED in ledger.live()
    assert UNSURE in brief(str(ledger.out))


def test_a_statement_that_is_gone_is_said_to_be_gone(ledger, monkeypatch):
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _over(MEMCACHED, REDIS))
    ledger.pack("first001", "second02")
    with _older(monkeypatch, {REDIS: None}):
        ledger.pack("first001")
    assert {"fact_id": _id(REDIS), "maybe": []} in ledger.rows()[-1]["renamed"]
    assert f"{UNSURE}: (none)" in brief(str(ledger.out))


def test_a_rewound_transcript_is_not_a_new_reading(ledger):
    """Regression pin: a message that is no longer there changed no id, so
    nothing is recorded."""
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _retract(JSON_LOGS))
    ledger.pack("first001", "second02")
    ledger.held["first001"].pop()
    ledger.pack("first001")
    assert "renamed" not in ledger.rows()[-1]


def _rec(text, turn=0, kind="DECISION", mentions=()):
    return {"fact_id": fact_id(kind, text), "kind": kind, "text": text,
            "turn": turn, "mentions": list(mentions)}


@pytest.mark.parametrize("old,new,same", [
    (_rec("**Decision:** use `x`"), _rec("Decision: use x"), True),
    (_rec("1) Decision: use x now"), _rec("Decision: use x now"), True),
    (_rec("Decision: use x"), _rec("Decision: use x", kind="CONSTRAINT"), True),
    (_rec("Decision: go to max."), _rec("Decision: go to max. 5 at once"), True),
    (_rec("Decision: x", 7, mentions=[3, 7]), _rec("### Decision: x", 3), True),
    (_rec("Decision: PIN=[REDACTED:a] is used"), _rec("Decision: PIN=1234 is used"), True),
    (_rec("Decision: PIN=[REDACTED:a] or max."),
     _rec("### Decision: PIN=[REDACTED:b] or max. 5"), True),
    # another turn, other words, and texts that only start alike
    (_rec("**Decision:** use x"), _rec("Decision: use x", 1), False),
    (_rec("Decision: use x"), _rec("Decision: do not use x"), False),
    (_rec("Decision: use redis"), _rec("Decision: use redis cluster"), False),
    (_rec("Decision: use redis."), _rec("Decision: use redis.conf"), False),
    (_rec("Decision: go to max. 5 at once"), _rec("Decision: go to max."), False),
    (_rec("Decision: PIN=[REDACTED:a] is used"),
     _rec("Decision: PIN=1 and more is used"), False),
    (_rec("Decision: PIN=[REDACTED:a] is used"), _rec("Decision: PIN= is used"), False),
    (_rec("Decision: PIN=[REDACTED:a] is used"), _rec("Decision: PIN=12 was used"), False),
    (_rec("Decision: PIN=[REDACTED:a]"), _rec("Decision: PIN=12. Then go"), False),
    (_rec("Use [REDACTED:a] here"), _rec("Drop abc here"), False),
])
def test_what_counts_as_the_same_statement(old, new, same):
    kinds = {"DECISION", "CONSTRAINT"}
    items = renamed_facts([old], [new], kinds, {old["fact_id"]})
    if same:
        assert items == [{"fact_id": old["fact_id"], "now": new["fact_id"]}]
        assert renamed_facts([old], [new], kinds, set()) == items
    else:
        assert items == [{"fact_id": old["fact_id"], "maybe": []}]
        assert renamed_facts([old], [new], kinds, set()) == []


def test_a_row_that_was_there_before_is_nobodys_new_id():
    """Both ids stood side by side, so they were two facts to the old version."""
    head, plain = _rec("### Decision: use x now"), _rec("Decision: use x now")
    assert renamed_facts([head, plain], [plain], {"DECISION"},
                         {head["fact_id"]}) == [
        {"fact_id": head["fact_id"], "maybe": []}]


def test_odd_items_of_a_journal_row_name_nothing():
    a, b, c = "a" * 16, "b" * 16, "c" * 16
    assert fold_renames([
        {"fact_id": a, "now": b}, {"fact_id": a, "now": "../x"},
        {"fact_id": 7, "now": b}, {"fact_id": c, "maybe": "b"}, {"fact_id": c},
        {"fact_id": c, "now": None}, {"fact_id": c, "maybe": [a, 1]},
    ]) == {a: (True, (b,))}
    assert fold_renames([{"fact_id": a, "maybe": [b, c]}, {"fact_id": b, "now": "d" * 16}]
                        )[a] == (False, (c, "d" * 16))
    assert fold_renames([{"fact_id": a, "now": b}, {"fact_id": b, "now": a}]) == {
        b: (True, (a,))}


# ── The old text is gone, or is no text ──


def _retain(out, capsys):
    assert main(["retention", "--keep", "1", "--out", str(out)]) == 0
    plan = re.search(r"plan sha256: ([0-9a-f]{64})", capsys.readouterr().out)[1]
    assert main(["retention", "--keep", "1", "--out", str(out),
                 "--apply", "--plan-hash", plan]) == 0
    assert not (out / "session-first001.ctx").exists()


_LOSSES = {
    "retention": _retain,
    "deleted": lambda out, _: os.remove(out / "session-first001.ctx"),
    "not UTF-8": lambda out, _: (out / "session-first001.ctx").write_bytes(b"\xff\xfe"),
    "empty": lambda out, _: (out / "session-first001.ctx").write_bytes(b""),
}


@pytest.mark.parametrize("way", ["backfill", "checkpoint"])
@pytest.mark.parametrize("loss", _LOSSES)
def test_a_lost_session_file_is_said_where_its_ids_are_named(
        tmp_path, monkeypatch, capsys, loss, way):
    """The event rows still hold the old ids of 1.4.0. No text proves what they
    are now, so nothing is applied, and every reader says which fact it may be."""
    repo, out = tmp_path / "repo", tmp_path / "ctx"
    repo.mkdir()
    held = tmp_path / "home" / "projects" / cp._claude_project_dir_name(str(repo))
    held.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    transcript = held / "first001.jsonl"
    shutil.copy(FIXTURE / "a.jsonl", transcript)
    os.utime(transcript, (1, 1))
    shutil.copytree(FIXTURE / "ctx", out)
    _LOSSES[loss](out, capsys)

    if way == "backfill" and loss in ("retention", "deleted"):
        again = ["backfill", "--project-dir", str(repo)]
    else:  # A backfill leaves a session that has a file alone.
        again = ["checkpoint", "--transcript", str(transcript)]
    for _ in range(2):
        assert main([*again, "--out", str(out), "--as-of", "2026-10-02"]) == 0
    # A file that was deleted is not a damaged one.
    assert ("corrupt" in capsys.readouterr().err) is (
        loss in ("not UTF-8", "empty"))

    rows = [row["renamed"] for row in iter_checkpoint_rows(str(out)) if "renamed" in row]
    assert len(rows) == 1  # The second run finds the new file.
    assert {"fact_id": _id(POOL_CUT), "maybe": [_id(POOL)]} in rows[0]
    # Four of the five lines name an id that changed.
    assert len(rows[0]) == 4 and not any("now" in item for item in rows[0])
    assert POOL in _live(out)
    text = brief(str(out))
    assert "## Supersession unresolved" in text
    for item in rows[0]:
        assert f"`{item['fact_id']}` is an old id" in text
    assert f"{UNSURE}: `{_id(POOL)}`" in text
    assert UNSURE in json.dumps(session_why_across(str(out), _id(POOL_CUT)))
    assert verify_journal_integrity(out).ok


@pytest.mark.parametrize("events", [True, False])
def test_the_journal_names_the_old_ids_where_the_event_rows_do_not(
        ledger, monkeypatch, events):
    """Either record is enough. With no fact at that turn, none is named."""
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _retract(REDIS))
    ledger.pack("first001", "second02")
    os.remove(ledger.out / "session-first001.ctx")
    if not events:
        os.remove(ledger.out / "events.jsonl")
    with _older(monkeypatch, {REDIS: None}):
        ledger.pack("first001")
    assert ledger.rows()[-1]["renamed"] == [{"fact_id": _id(REDIS), "maybe": []}]
    assert f"{UNSURE}: (none)" in brief(str(ledger.out))


def test_a_lost_file_after_an_earlier_new_reading(ledger, monkeypatch):
    """The line names the first id, the event rows hold the second one. The
    match that the journal has already is kept while the second one stands."""
    ledger.say("first001", REDIS)
    ledger.say("second02", _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    with _older(monkeypatch, {REDIS: REDIS_HEAD}):
        for _ in range(2):
            ledger.pack("first001")
            assert ledger.live() == set()
            os.remove(ledger.out / "session-first001.ctx")
    assert "renamed" not in ledger.rows()[-1]
    ledger.pack("first001")
    assert ledger.rows()[-1]["renamed"] == [
        {"fact_id": _id(REDIS_HEAD), "maybe": [_id(REDIS)]}]
    assert ledger.live() == {REDIS}
    assert f"`{_id(REDIS_BOLD)}` is an old id" in brief(str(ledger.out))


def test_a_statement_that_is_gone_after_an_earlier_new_reading(ledger, monkeypatch):
    """The same with the file in place: the line names only the first id."""
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    ledger.pack("first001")
    with _older(monkeypatch, {REDIS: None}):
        ledger.pack("first001")
    assert f"`{_id(REDIS_BOLD)}` is an old id" in brief(str(ledger.out))


def test_a_lost_file_and_a_rewound_transcript(ledger, monkeypatch):
    """Of the two statements only one was read again. The other is gone with its
    message, and a fact that stood beside them is not a new one."""
    ledger.say("first001", f"{REDIS}\n{FILES}", JSON_LOGS)
    ledger.say("second02", _retract(REDIS_BOLD), _retract(JSON_LOGS))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    os.remove(ledger.out / "session-first001.ctx")
    ledger.held["first001"].pop()
    ledger.pack("first001")
    assert ledger.rows()[-1]["renamed"] == [
        {"fact_id": _id(REDIS_BOLD), "maybe": [_id(REDIS)]}]


def test_what_outlasts_a_file_is_asked_by_kind():
    """A withdrawal is about a decision, a constraint or a failed approach."""
    order = FactOrder(str(FIXTURE / "ctx"))
    assert order.outlasting("first001", {"CONSTRAINT"}) == {_id(POOL_CUT): 0}
    assert len(order.outlasting("first001", {"CONSTRAINT", "DECISION"})) == 6


def test_a_lost_file_whose_ids_nobody_names_leaves_no_record(ledger, monkeypatch):
    """Forward guard: the lost text may have shown a secret, so its id is
    recorded only when a line gives it. An id that stays needs no record."""
    ledger.say("first001", MASKED, REDIS)
    ledger.say("second02", _retract(REDIS))
    with _older(monkeypatch, {MASKED: SECRET}):
        ledger.pack("first001", "second02")
    os.remove(ledger.out / "session-first001.ctx")
    ledger.pack("first001")
    assert "renamed" not in ledger.rows()[-1]
    assert ledger.live() == {MASKED}


# ── Secrets ──


@pytest.mark.parametrize("named", [False, True])
def test_a_text_that_held_a_secret(ledger, monkeypatch, named):
    """Its text is never recorded. Its id, a hash that a guess can be tested
    against, only when a line of the ledger gives it already."""
    ledger.say("first001", MASKED, REDIS)
    ledger.say("second02", _retract(SECRET if named else JSON_LOGS))
    with _older(monkeypatch, {MASKED: SECRET, REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    ledger.pack("first001")
    row = ledger.rows()[-1]
    assert {"fact_id": _id(REDIS_BOLD), "now": _id(REDIS)} in row["renamed"]
    assert ({"fact_id": _id(SECRET), "now": _id(MASKED)} in row["renamed"]) is named
    assert (_id(SECRET) in json.dumps(row)) is named
    assert (MASKED in ledger.live()) is not named
    for path in ledger.out.iterdir():
        assert "quartz-heron-5" not in path.read_text(encoding="utf-8")
    assert all(set(item) <= {"fact_id", "now", "maybe"}
               and re.fullmatch("[0-9a-f]{16}", item["now"]) for item in row["renamed"])


def test_a_lost_statement_that_only_a_deleted_session_withdrew(ledger, monkeypatch):
    """What retention leaves of the withdrawal is enough to say so."""
    ledger.say("second02", _retract(REDIS))
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.pack("second02", "first001")
    out = str(ledger.out)
    apply_retention(out, 1, plan_retention(out, 1).plan_hash)
    assert not (ledger.out / "session-second02.ctx").exists()
    with _older(monkeypatch, {REDIS: None}):
        ledger.pack("first001")
    assert ledger.rows()[-1]["renamed"] == [{"fact_id": _id(REDIS), "maybe": []}]


# ── The record ──


def test_the_same_checkpoint_again_adds_nothing(ledger, monkeypatch):
    ledger.say("first001", REDIS, _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001")
    ledger.pack("first001")
    files = {p.name: p.read_bytes() for p in ledger.out.iterdir()
             if p.name != "checkpoints.jsonl"}
    ledger.pack("first001")
    first, second, third = ledger.rows()
    assert "renamed" not in first and "renamed" not in third
    assert second["renamed"] == [{"fact_id": _id(REDIS_BOLD), "now": _id(REDIS)}]
    assert second["sha256"] == third["sha256"]
    assert files == {p.name: p.read_bytes() for p in ledger.out.iterdir()
                     if p.name != "checkpoints.jsonl"}


def test_a_ledger_whose_ids_stay_has_no_such_record(ledger):
    """Forward guard: a growing session writes the row it always wrote."""
    ledger.say("first001", REDIS)
    ledger.pack("first001")
    ledger.say("first001", JSON_LOGS, _retract(REDIS))
    ledger.pack("first001", "first001")
    assert not any("renamed" in row for row in ledger.rows())


def test_a_checkpoint_killed_before_its_journal_row(ledger, monkeypatch):
    """Nothing is recorded, and the next one finds the old text and records."""
    ledger.say("first001", REDIS)
    ledger.say("second02", _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")

    def killed(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(cp, "append_text", killed)
        with pytest.raises(KeyboardInterrupt):
            ledger.pack("first001")
    assert ledger.live() == set()
    ledger.pack("first001")
    assert ledger.live() == set()
    assert verify_journal_integrity(ledger.out).ok


def test_a_checkpoint_killed_after_its_journal_row(ledger, monkeypatch):
    ledger.say("first001", REDIS)
    ledger.say("second02", _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")

    def killed(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(cp, "_replace_file", killed)
        with pytest.raises(KeyboardInterrupt):
            ledger.pack("first001")
    assert ledger.live() == set()


def test_an_edited_session_file_proves_no_new_id(ledger, monkeypatch):
    """Neither when it is what the new text is compared with, nor later. The
    rule stays current and the brief says why."""
    ledger.say("first001", POOL)
    ledger.say("second02", _retract(POOL_CUT))
    with _older(monkeypatch, {POOL: POOL_CUT}):
        ledger.pack("first001", "second02")
    path = ledger.out / "session-first001.ctx"
    good = path.read_bytes()
    path.write_bytes(good + b"\n")
    copy = shutil.copytree(ledger.out, ledger.dir / "copy")
    ledger.pack("first001")
    assert ledger.live() == {POOL}
    assert UNSURE in brief(str(ledger.out))

    path = copy / "session-first001.ctx"
    path.write_bytes(good)
    ledger.out = copy
    ledger.pack("first001")
    assert ledger.live() == set()
    path.write_bytes(path.read_bytes() + b"\n")
    assert ledger.live() == {POOL}
    assert UNSURE in brief(str(copy))


# ── The other readers ──


def test_why_and_recall_find_a_fact_by_its_old_id(ledger, monkeypatch):
    ledger.say("first001", REDIS)
    ledger.say("second02", _over(MEMCACHED, REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    ledger.pack("first001")
    out, old, new = str(ledger.out), _id(REDIS_BOLD), _id(REDIS)
    doc, sid = load_session(out, "first001")
    for found in (session_why_across(out, old), session_why(doc, sid, old, out),
                  json.loads(handle_session_why({"key": old, "ledger_dir": out}))):
        row = next(m for m in found["matches"]
                   if {"key": "FACT-ID", "value": new} in m["fields"])
        assert row["supersession"]["status"] == "superseded"
        assert f"`{old}` is an old id" in found["note"]
        assert f"`{new}`" in found["note"]
    for text in (session_recall(doc, sid, section=old, ledger_dir=out)["text"],
                 handle_session_recall({"section": old, "ledger_dir": out})):
        assert "Redis" in text and f"**Superseded by**: {_id(MEMCACHED)}" in text


def _tellers(out, sid, word, new):
    """What each reader of the new fact says of it, by name."""
    doc, _sid = load_session(out, sid)
    latest = {"ledger_dir": out}
    return {
        "why, a word": session_why_across(out, word).get("note", ""),
        "why, the new id": session_why_across(out, new).get("note", ""),
        "why, one session": session_why(doc, sid, word, out).get("note", ""),
        "why, MCP": json.loads(handle_session_why(
            {"key": new, **latest})).get("note", ""),
        "recall, a word": session_recall(doc, sid, query=word, ledger_dir=out)["text"],
        "recall, the new id": session_recall(
            doc, sid, section=new, ledger_dir=out)["text"],
        "recall, MCP": handle_session_recall({"query": word, **latest}),
        "decisions": session_decisions(doc, sid, ledger_dir=out).get("note", ""),
        "resume": session_resume(out, sid).get("note", ""),
    }


@pytest.mark.parametrize("last", ["first001", "third003"])
def test_a_fact_that_an_old_id_may_mean_says_so(ledger, monkeypatch, capsys, last):
    """The text of the old id is gone, so nothing proves what it is now. The
    fact stays current, and every reader that shows it names the old id. With
    another latest session, recall finds it in an older one."""
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _retract(REDIS_BOLD))
    ledger.say("third003", FILES)
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    _retain(ledger.out, capsys)
    ledger.pack(*dict.fromkeys(["first001", last]))
    out, old, new = str(ledger.out), _id(REDIS_BOLD), _id(REDIS)
    assert REDIS in ledger.live()  # Named, not applied.
    line = f"`{old}` is an old id. Its statement was read again and {UNSURE}: `{new}`."
    for name, text in _tellers(out, "first001", "Redis", new).items():
        assert text.count(line) == 1, name
    for match in session_why_across(out, new)["matches"]:
        assert "retracted" not in match and "supersession" not in match
    doc, sid = load_session(out, "first001")
    row, _logs = session_decisions(doc, sid, ledger_dir=out)["decisions"]
    assert row["text"] == REDIS and "retracted" not in row
    # A fact that the old id cannot mean is left alone.
    for name, text in _tellers(out, "first001", "JSON", _id(JSON_LOGS)).items():
        assert (UNSURE in text) is (name in ("decisions", "resume")), name
    # Asked for the old id itself, `why` says it once.
    assert session_why_across(out, old)["note"].count(UNSURE) == 1

    # Withdrawn by its new id, the question is settled.
    ledger.say("fourth04", _retract(REDIS))
    ledger.pack("fourth04")
    assert REDIS not in ledger.live()
    for name, text in _tellers(out, "first001", "Redis", new).items():
        assert UNSURE not in text, name


def test_an_old_id_sure_in_one_session_and_not_in_another_is_said_once(
        ledger, monkeypatch, capsys):
    """Forward guard: `why` by the old id finds the new fact, whose own note
    would repeat what the note on the id says."""
    ledger.say("first001", REDIS)
    ledger.say("third003", REDIS)
    ledger.say("second02", _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "third003", "second02")
    os.remove(ledger.out / "session-first001.ctx")
    ledger.pack("first001", "third003")
    found = session_why_across(str(ledger.out), _id(REDIS_BOLD))
    assert len(found["matches"]) > 1
    assert found["note"].count(UNSURE) == 1


def test_a_ratification_follows_its_fact(ledger, monkeypatch):
    ledger.say("first001", REDIS)
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001")
    record_ratification(str(ledger.out), _id(REDIS_BOLD))
    ledger.pack("first001")

    def state():
        return session_why_across(
            str(ledger.out), _id(REDIS))["matches"][0].get("local_ratification")

    assert state() == "ratified"
    record_ratification(str(ledger.out), _id(REDIS), action="reject")
    assert state() == "rejected"


BAN = "Constraint: we never deploy max. 5 services on a Friday evening"
BAN_CUT = "Constraint: we never deploy max."
PLAN = "Decision: we never deploy max. 5 services on a Friday evening again"


def test_the_lint_clears_a_row_by_the_old_id(ledger, monkeypatch):
    """The override in the decision itself is enough. The row opens again
    where another session states the rule and never had the old id."""
    ledger.say("first001", BAN)
    with _older(monkeypatch, {BAN: BAN_CUT}):
        ledger.pack("first001")
    ledger.pack("first001")

    def rows(sid):
        parsed = cp.parse_transcript(str(ledger.dir / f"{sid}.jsonl"))
        return lint_decisions(parsed.corpus.entities, str(ledger.out), sid)

    ledger.say("second02", _over(PLAN, BAN_CUT))
    ledger.pack("second02")
    assert [row["resolved"] for row in rows("second02")] == [True]
    ledger.say("third003", BAN)
    ledger.pack("third003")
    assert [row["resolved"] for row in rows("second02")] == [False]


def test_the_lint_clears_a_row_when_the_rule_was_retired_by_its_old_id(
        ledger, monkeypatch):
    """Inside one session, where turns prove the order."""
    ledger.say("first001", BAN, PLAN, _retract(BAN_CUT))
    with _older(monkeypatch, {BAN: BAN_CUT}):
        ledger.pack("first001")
    ledger.pack("first001")
    row = ledger.rows()[-1]
    assert (row["lint_conflicts"], row["lint_resolved_by_lifecycle"]) == (0, 1)


def test_the_lint_sees_that_the_retiring_decision_was_withdrawn(
        ledger, monkeypatch):
    """What replaced the rule was itself withdrawn, by its old id, so the row
    stays open."""
    ledger.say("first001", BAN, PLAN, _over(REDIS, BAN), _retract(REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001")
    ledger.pack("first001")
    row = ledger.rows()[-1]
    assert row["lint_conflicts"] == 1
    assert "lint_resolved_by_lifecycle" not in row


def test_a_replaced_fact_ranks_below_the_others(ledger, monkeypatch):
    """The demotion reaches the fact that the old id became."""
    seen = {}
    fold = cp.rank.fold_events

    def spy(rows, **kwargs):
        seen.update(ranks := fold(rows, **kwargs))
        return ranks

    monkeypatch.setattr(cp.rank, "fold_events", spy)
    ledger.say("first001", REDIS, JSON_LOGS)
    ledger.say("second02", _over(MEMCACHED, REDIS_BOLD))
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    ledger.pack("first001", "second02")
    assert seen[_id(REDIS)] < seen[_id(JSON_LOGS)] - 0.5


def test_a_damaged_row_elsewhere_does_not_undo_a_match(ledger, monkeypatch):
    ledger.say("first001", REDIS)
    ledger.say("second02", _retract(REDIS_BOLD))
    ledger.say("third003", JSON_LOGS)
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001", "second02")
    ledger.pack("first001", "second02", "third003")
    journal = ledger.out / "checkpoints.jsonl"
    lines = journal.read_bytes().splitlines(keepends=True)
    journal.write_bytes(b"".join([*lines[:-1], b'{"torn\n']))
    assert ledger.live() == {JSON_LOGS}


def test_a_lost_file_and_a_damaged_row_prove_no_new_id(ledger, monkeypatch):
    """The damaged row may be the last one of the session without a file."""
    ledger.say("first001", REDIS)
    with _older(monkeypatch, {REDIS: REDIS_BOLD}):
        ledger.pack("first001")
    ledger.pack("first001")
    os.remove(ledger.out / "session-first001.ctx")
    order = FactOrder(str(ledger.out))
    assert order.renamed(_id(REDIS_BOLD)) == ({_id(REDIS): {"first001"}}, None)
    with open(ledger.out / "checkpoints.jsonl", "ab") as handle:
        handle.write(b'{"torn\n')
    assert FactOrder(str(ledger.out)).renamed(_id(REDIS_BOLD)) == ({}, (_id(REDIS),))
