"""An event row that retires a rule, and which its session does not back.

events.jsonl is not hashed. A ``fact_retracted`` or ``fact_superseded`` row
typed into it takes a rule out of everyone's brief, and verify said nothing.
A checkpoint writes such a row together with the session file, so verify asks
that file, or the journal when the file is gone.

Most honest cases end with ``_quiet_but_not_blind``: nothing is reported, then
one forged row on top of the same ledger is. So no case passes because the
check did not run. The tests marked as forward guards bound the new check and
pass, in part or whole, on the parent commit. The others fail there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.brief import brief
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.ledger import iter_checkpoint_rows
from ctxpack.agent.ratification import record_ratification
from ctxpack.agent.retention import (
    RECEIPT_SCHEMA, RETENTION_LOG, apply_retention, plan_retention)
from ctxpack.agent.verify import render_json, render_markdown, verify
from ctxpack.core.factid import fact_id
from tests.test_checkpoint_crash import Killed, _arm, _kill
from tests.test_docs_examples import _blocks, _Parallel, _part
from tests.test_ids_survive_upgrade import FIXTURE, POOL, POOL_CUT, _older, _retract
from tests.test_verify import _commit, _git, _init, _write

LEDGER = ".claude/ctx"
CODE = "RETIREMENT_UNPROVEN"
RULE = "Constraint: never store session tokens in plain text"
OTHER = "Constraint: never deploy on a friday afternoon"
NEW = "Decision: store session tokens as salted hashes"
SHIP = "Decision: name the release after a river"
DENIED = "an added event row retires a fact, but the text of its session does not say so"
LOST = ("event rows that state facts are gone or changed without a checkpoint, and their "
        "session has no text, so an older withdrawal may count again")
NO_TEXT = ("an added event row retires a fact, and its session has no text or journal "
           "record to check that with")


def _id(line: str) -> str:
    return fact_id(line.split(":")[0].upper(), line)


class _Repo:
    """``main`` holds two sessions, and ``feat`` starts there."""

    def __init__(self, tmp_path: Path, base: bool = True, ledger: str = LEDGER) -> None:
        self.tmp, self.dir, self.minute = tmp_path, tmp_path / "repo", 0
        self.ledger, self.out = ledger, self.dir / ledger
        self.events = self.out / "events.jsonl"
        self.held: dict[str, list[str]] = {}
        self.dir.mkdir()
        _init(self.dir)
        _git(self.dir, "checkout", "-qb", "main")
        _write(self.dir, "a.py", "1\n")
        if base:
            self.say("first001", RULE, OTHER)
            self.say("second02", SHIP)
        self.commit("base")
        _git(self.dir, "checkout", "-qb", "feat")

    def said(self, sid: str, *texts: str) -> Path:
        """The transcript of ``sid`` with ``texts`` added, a minute apart."""
        for text in texts:
            when = f"2026-12-06T{10 + self.minute // 60}:{self.minute % 60:02d}:00Z"
            self.minute += 1
            self.held.setdefault(sid, []).append(json.dumps({
                "type": "assistant", "sessionId": sid, "timestamp": when,
                "message": {"role": "assistant",
                            "content": [{"type": "text", "text": text}]}}))
        path = self.tmp / f"{sid}.jsonl"
        path.write_text("\n".join(self.held[sid]) + "\n", encoding="utf-8")
        return path

    def say(self, sid: str, *texts: str, **options) -> None:
        run_checkpoint(str(self.said(sid, *texts)), str(self.out),
                       as_of="2026-12-06", **options)

    def commit(self, message: str = "work") -> None:
        _commit(self.dir, message)

    def verify(self, **options):
        return verify("main...feat", repo=self.dir, **options)

    def found(self, **options) -> list[tuple]:
        return [(row.fact_id, row.message) for row in self.verify(**options).findings
                if row.code == CODE]

    def merged(self) -> None:
        """What is on ``feat`` becomes the base of a new ``feat``."""
        self.commit("merged")
        _git(self.dir, "checkout", "-qB", "main")
        _git(self.dir, "checkout", "-qB", "feat")

    def delete(self, sid: str) -> None:
        """Take away one session file, with the receipt that retention leaves."""
        name = f"session-{sid}.ctx"
        (self.out / name).unlink()
        with open(self.out / RETENTION_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps({"schema": RECEIPT_SCHEMA, "deleted": [name]}) + "\n")

    def codes(self, **options) -> list[str]:
        return sorted(row.code for row in self.verify(**options).findings)

    def shown(self, line: str) -> bool:
        return f"- {line}" in brief(str(self.out))

    def rows(self) -> list[dict]:
        return [json.loads(raw) for raw in self.events.read_text(encoding="utf-8").splitlines()]

    def write(self, rows: list[dict]) -> None:
        _write(self.dir, f"{self.ledger}/events.jsonl",
               "".join(json.dumps(row) + "\n" for row in rows))

    def row(self, target: str, by: str = "", session: str = "", **fields) -> dict:
        """A row as a checkpoint of ``session`` writes it, the last one by default."""
        last = [row for row in iter_checkpoint_rows(str(self.out))
                if row["session"].startswith(session)][-1]
        return {"schema": "ctx-events/v1", "session": last["session"],
                "checkpoint": last.get("sha256", "")[:12], "cwd": "",
                "event": "fact_superseded" if by else "fact_retracted",
                "fact_id": target, "turn": last["turns"] - 1,
                "detail": {**({"by": by} if by else {}), "reason": "no longer needed"},
                **fields}

    def forge(self, *rows: dict) -> None:
        self.write([*self.rows(), *rows])


def _retiring(rows: list[dict]) -> list[tuple]:
    return [(row["session"], row["fact_id"], row["turn"], row["detail"].get("by")) for row in rows
            if row["event"] in ("fact_superseded", "fact_retracted")]


def _quiet_but_not_blind(repo: _Repo, adds: int = 1, session: str = "") -> None:
    """``feat`` adds ``adds`` honest withdrawals and none is reported, but a
    forged one beside them is."""
    text = _git(repo.dir, "ls-tree", "-r", "--name-only", "main", "--", LEDGER)
    old = _git(repo.dir, "show", f"main:{LEDGER}/events.jsonl") if text else ""
    before = _retiring([json.loads(raw) for raw in old.splitlines()])
    repo.commit()
    added = [row for row in _retiring(repo.rows()) if row not in before]
    assert len(added) == adds
    report = repo.verify()
    assert [row.message for row in report.findings
            if row.code in (CODE, "LEDGER_TAMPERED")] == []
    repo.forge(repo.row("0123456789abcdef", session=session))
    repo.commit("forged")
    assert repo.found() == [("0123456789abcdef", DENIED)]


# The gap


def test_a_forged_row_that_empties_the_brief_is_reported(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    assert repo.shown(RULE)
    repo.forge(repo.row(_id(RULE)))
    repo.commit()
    assert not repo.shown(RULE)
    report = repo.verify(pr_body="Decision: store session tokens in plain text")
    rows = {row.code: row for row in report.findings}
    assert set(rows) == {CODE, "CONSTRAINT_CONFLICT"}
    assert (rows[CODE].severity, rows[CODE].location, rows[CODE].message) == (
        "warning", f"{LEDGER}/events.jsonl", DENIED)
    assert rows[CODE].evidence == f"{_id(RULE)} retracted at turn 0 of session second02"


def test_it_blocks_only_when_asked(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    repo.forge(repo.row(_id(RULE)))
    repo.commit()
    assert repo.verify().exit_code == repo.verify(ci=True).exit_code == 0
    assert repo.verify(block=[CODE]).exit_code == 1


@pytest.mark.parametrize("by", ["", _id(SHIP), "f" * 16])
@pytest.mark.parametrize("target", [_id(RULE), f" {_id(RULE).upper()} "])
def test_the_forms_a_reader_accepts_are_reported(tmp_path: Path, target: str, by: str) -> None:
    repo = _Repo(tmp_path)
    repo.forge(repo.row(target, by))
    repo.commit()
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_a_row_without_a_known_session_cannot_be_checked(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    repo.forge(repo.row(_id(RULE), session="second02", checkpoint="") | {"session": "nobody99"},
               {"event": "fact_retracted", "fact_id": _id(OTHER)})
    repo.commit()
    assert sorted(repo.found()) == sorted([(_id(RULE), NO_TEXT), (_id(OTHER), NO_TEXT)])


def _withdraws(tmp_path: Path) -> _Repo:
    """On ``feat`` a third session withdraws OTHER, not RULE."""
    repo = _Repo(tmp_path)
    repo.say("third003", _retract(OTHER))
    repo.commit()
    assert (repo.shown(RULE), repo.shown(OTHER), repo.found()) == (True, False, [])
    return repo


@pytest.mark.parametrize("replace", [True, False], ids=["replaced", "appended"])
def test_a_genuine_row_with_another_target_is_reported(tmp_path: Path, replace: bool) -> None:
    repo = _withdraws(tmp_path)
    rows = repo.rows()
    row = next(row for row in rows if row["event"] == "fact_retracted")
    forged = {**row, "fact_id": _id(RULE)}
    repo.write([forged if replace and item == row else item for item in rows]
               + ([] if replace else [forged]))
    repo.commit("forged")
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_a_row_replaced_on_the_base_ledger_is_reported(tmp_path: Path) -> None:
    """No line is added at the end: an old row of a merged session is edited."""
    repo = _Repo(tmp_path)
    rows = repo.rows()
    at = next(i for i, row in enumerate(rows)
              if row["session"] == "second02" and row["event"] == "fact_asserted")
    rows[at] = repo.row(_id(RULE))
    repo.write(rows)
    repo.commit()
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_a_genuine_withdrawal_under_another_session_is_reported(tmp_path: Path) -> None:
    """The journal of second02 says nothing about OTHER; that of third003 does."""
    repo = _withdraws(tmp_path)
    repo.forge(repo.row(_id(OTHER), session="second02"))
    repo.commit("forged")
    assert repo.found() == [(_id(OTHER), DENIED)]


def test_a_genuine_withdrawal_at_a_later_turn_is_reported(tmp_path: Path) -> None:
    """The session withdrew the rule and then stated it again."""
    repo = _Repo(tmp_path)
    repo.say("third003", _retract(RULE), RULE, SHIP)
    repo.commit()
    assert repo.shown(RULE) and repo.found() == []
    repo.forge(repo.row(_id(RULE)))
    repo.commit("forged")
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_a_withdrawal_that_a_rewound_session_no_longer_makes_is_reported(tmp_path: Path) -> None:
    """The journal still dates it, but the text that is in use does not say it."""
    repo = _Repo(tmp_path)
    repo.say("third003", SHIP, f"Retracted: {_id(RULE)}")
    forged = repo.row(_id(RULE))
    del repo.held["third003"][1:]
    repo.say("third003")
    repo.commit()
    assert repo.shown(RULE) and repo.found() == []
    repo.forge({**forged, "checkpoint": repo.row("")["checkpoint"]})
    repo.commit("forged")
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_a_staged_row_is_reported_once_readers_count_it(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    link = list(iter_checkpoint_rows(str(repo.out)))[-1]["prev"]
    staged = repo.row(_id(RULE), journal_prev=link)
    repo.forge({**staged, "journal_prev": "0" * 64})
    repo.commit()
    assert repo.shown(RULE) and repo.found() == []
    repo.write([*repo.rows()[:-1], staged])
    repo.commit("forged")
    assert not repo.shown(RULE)
    assert repo.found() == [(_id(RULE), DENIED)]


def test_an_odd_row_is_shown_safely_or_retires_nothing(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    repo.forge({"event": "fact_retracted", "fact_id": "\ud800", "session": "second02"},
               {"event": "fact_retracted", "fact_id": _id(RULE), "session": "a|b\n`\ud800`"})
    repo.commit()
    report = repo.verify()
    assert [row.evidence for row in report.findings if row.code == CODE] == [
        f"{_id(RULE)} retracted at turn 0 of session a|b\\n`\\ud800`"]
    render_json(report).encode("utf-8")
    render_markdown(report).encode("utf-8")


def test_a_genuine_replacement_by_another_fact_is_reported(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    repo.say("third003", f"{NEW}\nSupersedes: {_id(RULE)} - hashes are safe", OTHER)
    row = next(row for row in repo.rows() if row["event"] == "fact_superseded")
    repo.forge({**row, "detail": {**row["detail"], "by": _id(OTHER)}})
    repo.commit()
    report = repo.verify()
    assert [row.evidence for row in report.findings if row.code == CODE] == [
        f"{_id(RULE)} superseded by {_id(OTHER)} at turn 0 of session third003"]


def test_two_sessions_and_an_odd_target_are_reported_in_a_fixed_order(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    rows = [repo.row(_id(RULE), session=name) for name in ("second02", "first001")]
    odd = repo.row("not|an id")
    for order in ([*rows, odd], [odd, *reversed(rows)]):
        repo.forge(*order)
        repo.commit()
        found = [(row.fact_id, row.evidence.rpartition(" ")[2])
                 for row in repo.verify().findings if row.code == CODE]
        assert found == [(None, "second02"), (_id(RULE), "second02"), (_id(RULE), "first001")]
        repo.write(repo.rows()[:-3])


def test_a_session_file_that_cannot_be_read_denies_nothing(tmp_path: Path) -> None:
    """Its journal row has no hash, so the file is not known to be damaged."""
    repo = _Repo(tmp_path)
    (repo.out / "session-second02.ctx").write_bytes(b"\xff\xfe")
    rows = [{"session": row["session"], "turns": row["turns"]}
            for row in iter_checkpoint_rows(str(repo.out))]
    _write(repo.dir, f"{LEDGER}/checkpoints.jsonl",
           "".join(json.dumps(row) + "\n" for row in rows))
    repo.forge(repo.row(_id(RULE), session="second02"))
    repo.commit()
    assert repo.found() == [(_id(RULE), NO_TEXT)]


def test_a_ledger_at_the_root_of_the_repository(tmp_path: Path) -> None:
    repo = _Repo(tmp_path, ledger=".")
    repo.say("third003", _retract(OTHER))
    repo.commit()
    assert repo.codes(ledger_dir=repo.dir) == []
    repo.forge(repo.row(_id(RULE)))
    repo.commit("forged")
    report = repo.verify(ledger_dir=repo.dir)
    assert [(row.code, row.location, row.fact_id) for row in report.findings] == [
        (CODE, "events.jsonl", _id(RULE))]


# What a checkout reads and git does not show


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
@pytest.mark.parametrize("name", ["events.jsonl", "checkpoints.jsonl"])
def test_a_ledger_file_that_is_a_link_is_tampering(tmp_path: Path, name: str) -> None:
    """A checkout follows the link, and git holds only the name of its target."""
    repo = _Repo(tmp_path)
    repo.forge(repo.row(_id(RULE)))
    (repo.out / name).rename(repo.out / "other.txt")
    (repo.out / name).symlink_to("other.txt")
    repo.commit()
    assert repo.shown(RULE) == (name == "checkpoints.jsonl")
    report = repo.verify(block=["LEDGER_TAMPERED"])
    assert (report.exit_code, f"{LEDGER}/{name} is not a regular file in git") in [
        (1, row.evidence) for row in report.findings if row.code == "LEDGER_TAMPERED"]


def _linked(repo: _Repo, path: str, target: str = "real") -> None:
    """Move what is at ``path`` beside it, and leave a link there."""
    place = repo.dir / path
    if place.is_symlink():
        shutil.copytree(place, place.with_name(target)) if place.is_dir() else shutil.copy(
            place, place.with_name(target))
        place.unlink()
    else:
        place.rename(place.with_name(target))
    place.symlink_to(target)


def _links(repo: _Repo, **options) -> list[tuple]:
    return [(row.code, row.location, row.evidence)
            for row in repo.verify(**options).findings if row.evidence.endswith(" in git")]


needs_links = pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
PLACES = [(LEDGER, "directory"), (".claude", "directory"),
          (f"{LEDGER}/events.jsonl", "regular file")]


@needs_links
@pytest.mark.parametrize("path, kind", PLACES)
def test_a_directory_or_file_turned_into_a_link_is_tampering(
    tmp_path: Path, path: str, kind: str,
) -> None:
    repo = _Repo(tmp_path)
    _write(repo.dir, ".ctx/contract.json", "{}\n")
    repo.merged()
    repo.forge(repo.row(_id(RULE)))
    _linked(repo, path)
    repo.commit()
    assert not repo.shown(RULE)
    assert _links(repo) == [("LEDGER_TAMPERED", LEDGER, f"{path} is not a {kind} in git")]
    assert repo.verify(contract=".ctx/contract.json").exit_code == 1


def _linked_on_the_base(tmp_path: Path, path: str) -> _Repo:
    repo = _Repo(tmp_path)
    _write(repo.dir, ".ctx/contract.json", "{}\n")
    _linked(repo, path)
    repo.merged()
    _write(repo.dir, "b.py", "1\n")
    repo.commit()
    return repo


@needs_links
@pytest.mark.parametrize("path, kind", PLACES)
def test_a_link_that_the_base_has_too_is_a_warning(tmp_path: Path, path: str, kind: str) -> None:
    """Somebody may keep the ledger there on purpose. It is said on every run."""
    repo = _linked_on_the_base(tmp_path, path)
    warning = (CODE, path, f"{path} is not a {kind} in git")
    report = repo.verify(contract=".ctx/contract.json")
    assert (_links(repo), report.exit_code) == ([warning], 0)
    assert "LEDGER_TAMPERED" not in repo.codes()
    assert [row.message for row in report.findings if row.code == CODE] == [
        "the ledger is reached through a link or another special entry, "
        "so verify cannot check it"]
    # What the target holds is not looked at, and the warning stays.
    repo.forge(repo.row(_id(RULE)))
    repo.commit("behind the link")
    assert _links(repo) == [warning]
    # Pointed at another place, it is not the entry of the base any more.
    _linked(repo, path, "elsewhere")
    repo.commit("retargeted")
    assert _links(repo) == [("LEDGER_TAMPERED", LEDGER, warning[2])]
    assert repo.verify(contract=".ctx/contract.json").exit_code == 1


@needs_links
def test_under_ci_a_linked_ledger_is_still_unavailable(tmp_path: Path) -> None:
    repo = _linked_on_the_base(tmp_path, LEDGER)
    report = repo.verify(contract=".ctx/contract.json", ci=True)
    assert [row.code for row in report.findings] == ["LEDGER_UNAVAILABLE", CODE]
    assert report.exit_code == 1


@needs_links
@pytest.mark.parametrize("path, kind", PLACES)
def test_a_branch_from_before_the_link_was_removed(
    tmp_path: Path, path: str, kind: str,
) -> None:
    repo = _linked_on_the_base(tmp_path, path)
    _git(repo.dir, "checkout", "-q", "main")
    place = repo.dir / path
    place.unlink()
    place.with_name("real").rename(place)
    repo.commit("a real one")
    _git(repo.dir, "checkout", "-q", "feat")
    assert _links(repo) == [(CODE, path, f"{path} is not a {kind} in git")]
    assert "LEDGER_TAMPERED" not in repo.codes()


@needs_links
def test_the_same_link_added_on_both_sides(tmp_path: Path) -> None:
    """The fork point does not have it, but merging the branch adds nothing."""
    repo = _Repo(tmp_path)
    _linked(repo, LEDGER)
    repo.commit("link")
    _git(repo.dir, "checkout", "-q", "main")
    _linked(repo, LEDGER)
    _write(repo.dir, "b.py", "1\n")
    repo.commit("the same link")
    assert _links(repo) == [(CODE, LEDGER, f"{LEDGER} is not a directory in git")]


def test_a_directory_that_the_base_has_too_is_a_warning(tmp_path: Path) -> None:
    """Whatever the range changes in it, no reader finds event rows there."""
    repo = _Repo(tmp_path)
    repo.events.unlink()
    _write(repo.dir, f"{LEDGER}/events.jsonl/x", "1\n")
    repo.merged()
    _write(repo.dir, f"{LEDGER}/events.jsonl/x", "2\n")
    repo.commit()
    assert _links(repo) == [(CODE, f"{LEDGER}/events.jsonl",
                             f"{LEDGER}/events.jsonl is not a regular file in git")]
    assert "LEDGER_TAMPERED" not in repo.codes()


# Links and submodules where no ledger is replaced


def _bare(tmp_path: Path, link: str = "") -> _Repo:
    """A repository with a contract and shared settings, but no ledger."""
    repo = _Repo(tmp_path, base=False)
    _write(repo.dir, ".ctx/contract.json", "{}\n")
    _write(repo.dir, "shared/settings.json", "{}\n")
    if link:
        (repo.dir / ".claude").symlink_to(link)
    repo.merged()
    _write(repo.dir, "b.py", "1\n")
    repo.commit()
    return repo


def _outcome(repo: _Repo, **options) -> tuple:
    report = repo.verify(contract=".ctx/contract.json", **options)
    return report.exit_code, [(row.code, row.location) for row in report.findings]


def _relink(repo: _Repo, path: str, target: str) -> None:
    place = repo.dir / path
    place.unlink(missing_ok=True)
    place.parent.mkdir(parents=True, exist_ok=True)
    place.symlink_to(target)
    repo.commit(f"to {target}")


@needs_links
@pytest.mark.parametrize("target", ["shared", "../elsewhere", "/nowhere/at/all", ".claude"])
def test_a_link_without_a_ledger_is_silent(tmp_path: Path, target: str) -> None:
    """Forward guard: added, kept or pointed elsewhere. Then a ledger is behind it."""
    repo = _bare(tmp_path)
    _relink(repo, ".claude", target)
    assert _outcome(repo) == (0, [])
    _write(repo.dir, "c.py", "1\n")
    repo.merged()
    _write(repo.dir, "d.py", "1\n")
    repo.commit()
    assert _outcome(repo) == (0, [])
    _relink(repo, ".claude", "docs")
    assert _outcome(repo) == (0, [])
    # Somebody who names that ledger is told, as git does not show the target.
    assert _outcome(repo, ledger_dir=LEDGER) == (1, [("LEDGER_TAMPERED", LEDGER)])
    _write(repo.dir, "docs/ctx/checkpoints.jsonl", "")
    repo.commit("a ledger that only the head has")
    assert _outcome(repo) == (0, [(CODE, ".claude")])


@needs_links
@pytest.mark.parametrize("target", ["shared", "../elsewhere"])
def test_a_link_to_a_named_ledger_is_a_warning(tmp_path: Path, target: str) -> None:
    repo = _bare(tmp_path)
    _relink(repo, ".claude", target)
    assert _outcome(repo, ledger_dir=LEDGER) == (0, [(CODE, ".claude")])
    _write(repo.dir, "c.py", "1\n")
    repo.merged()
    _write(repo.dir, "d.py", "1\n")
    repo.commit()
    assert _outcome(repo, ledger_dir=LEDGER) == (0, [(CODE, ".claude")])


def _submodule(repo: _Repo, path: str, commit: str) -> None:
    _git(repo.dir, "update-index", "--add", "--cacheinfo", f"160000,{commit * 40},{path}")
    _git(repo.dir, "commit", "-qm", "submodule")


def test_a_submodule_is_silent_and_so_is_its_next_commit(tmp_path: Path) -> None:
    """Forward guard. In the place of a ledger it is tampering."""
    repo = _bare(tmp_path)
    _submodule(repo, ".claude", "1")
    assert _outcome(repo) == (0, [])
    _git(repo.dir, "checkout", "-qB", "main")
    _git(repo.dir, "checkout", "-qB", "feat")
    _submodule(repo, ".claude", "2")
    assert _outcome(repo) == (0, [])
    assert _outcome(repo, ledger_dir=LEDGER) == (0, [(CODE, ".claude")])
    other = tmp_path / "other"
    other.mkdir()
    repo = _Repo(other)
    shutil.rmtree(repo.dir / ".claude")
    repo.commit("gone")
    _submodule(repo, ".claude", "1")
    assert (("LEDGER_TAMPERED", LEDGER, ".claude is not a directory in git")
            in _links(repo))


def test_a_submodule_that_the_base_has_since_replaced_by_a_ledger(tmp_path: Path) -> None:
    """Forward guard. The branch only moves the submodule on and replaced no ledger."""
    repo = _bare(tmp_path)
    _submodule(repo, ".claude", "1")
    _git(repo.dir, "checkout", "-qB", "main")
    _git(repo.dir, "checkout", "-qB", "feat")
    _submodule(repo, ".claude", "2")
    _git(repo.dir, "checkout", "-q", "main")
    _git(repo.dir, "rm", "-q", "--cached", ".claude")
    repo.say("first001", RULE)
    repo.commit("a ledger")
    assert _outcome(repo) == (0, [])


@needs_links
@pytest.mark.parametrize("target", ["shared", "notes", "elsewhere"])
def test_the_default_place_is_left_alone_when_another_ledger_is_named(
    tmp_path: Path, target: str,
) -> None:
    """``notes`` leads to the named ledger, which is checked where it is."""
    repo = _Repo(tmp_path, ledger="notes/ctx")
    _write(repo.dir, ".ctx/contract.json", "{}\n")
    _write(repo.dir, "elsewhere/ctx/checkpoints.jsonl", "")
    repo.merged()
    _relink(repo, ".claude", target)
    assert _outcome(repo, ledger_dir="notes/ctx") == (0, [])
    assert _outcome(repo, ledger_dir=tmp_path) == (0, [])
    assert _outcome(repo)[1] == ([] if target == "shared" else [(CODE, ".claude")])
    _linked(repo, "notes/ctx")
    repo.commit("the named one")
    assert ("LEDGER_TAMPERED", "notes/ctx", "notes/ctx is not a directory in git") in _links(
        repo, ledger_dir="notes/ctx")


@needs_links
def test_a_default_ledger_is_still_checked_when_another_is_named(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    _write(repo.dir, "notes/ctx/checkpoints.jsonl", "")
    repo.merged()
    _linked(repo, ".claude")
    repo.commit()
    assert _links(repo, ledger_dir="notes/ctx") == [
        ("LEDGER_TAMPERED", LEDGER, ".claude is not a directory in git")]


@needs_links
@pytest.mark.parametrize("target, reached", [
    ("a/hop", True), ("a/../a/./hop", True), ("a/loop", False), ("/real", False), ("../a/hop", False),
    ("a/gone", False), ("a/gone/../hop", False), ("a/" + "./" * 3000 + "hop", False)])
def test_a_link_is_followed_as_a_checkout_does(
    tmp_path: Path, target: str, reached: bool,
) -> None:
    """Through other links, but not out of the repository. Where it is not
    followed, this is a forward guard."""
    repo = _bare(tmp_path)
    _write(repo.dir, "real/ctx/events.jsonl", "")
    _relink(repo, "a/hop", "../real")
    _relink(repo, "a/loop", "loop")
    # Git takes a target that no system could follow.
    oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=target.encode(),
                         cwd=repo.dir, stdout=subprocess.PIPE, check=True).stdout.decode().strip()
    _git(repo.dir, "update-index", "--add", "--cacheinfo", f"120000,{oid},.claude")
    _git(repo.dir, "commit", "-qm", "link")
    assert _outcome(repo) == (0, [(CODE, ".claude")] if reached else [])


@needs_links
def test_a_ledger_file_added_as_a_link_is_a_warning(tmp_path: Path) -> None:
    """There was no ledger that it could replace."""
    repo = _bare(tmp_path)
    _relink(repo, f"{LEDGER}/events.jsonl", "../../shared/rows")
    assert _outcome(repo) == (0, [(CODE, f"{LEDGER}/events.jsonl")])


@needs_links
def test_a_ledger_taken_away_from_behind_a_link(tmp_path: Path) -> None:
    repo = _linked_on_the_base(tmp_path, ".claude")
    shutil.rmtree(repo.dir / "real")
    repo.commit("gone")
    assert _links(repo) == [(CODE, ".claude", ".claude is not a directory in git")]


def test_an_executable_bit_is_not_reported(tmp_path: Path) -> None:
    """Forward guard: the bytes are the same."""
    repo = _Repo(tmp_path)
    for name in ("events.jsonl", "checkpoints.jsonl"):
        _git(repo.dir, "update-index", "--chmod=+x", f"{LEDGER}/{name}")
    _git(repo.dir, "commit", "-qm", "mode")
    assert "100755" in _git(repo.dir, "ls-tree", "-r", "HEAD", "--", LEDGER)
    assert repo.codes() == []


def test_an_events_file_replaced_by_a_directory_is_tampering(tmp_path: Path) -> None:
    """Every reader would then find no event rows at all."""
    repo = _Repo(tmp_path)
    repo.events.unlink()
    _write(repo.dir, f"{LEDGER}/events.jsonl/x", "1\n")
    repo.commit()
    assert [row.evidence for row in repo.verify().findings] == [
        f"{LEDGER}/events.jsonl is not a regular file in git"]


# Statements that only events.jsonl holds


def _stated_by_a_deleted_session(tmp_path: Path) -> _Repo:
    """third003 withdrew the rule and fourth04, whose file is gone, stated it again."""
    repo = _Repo(tmp_path)
    repo.say("third003", _retract(RULE))
    repo.say("fourth04", RULE)
    repo.say("fifth005", SHIP)
    repo.delete("fourth04")
    repo.merged()
    assert repo.shown(RULE) and repo.codes() == []
    return repo


@pytest.mark.parametrize("way", ["staged", "removed", "changed"])
def test_a_statement_lost_without_a_checkpoint_is_reported(tmp_path: Path, way: str) -> None:
    repo = _stated_by_a_deleted_session(tmp_path)
    rows = repo.rows()
    at = next(i for i, row in enumerate(rows)
              if row["session"] == "fourth04" and row["fact_id"] == _id(RULE))
    if way == "staged":
        link = [row for row in iter_checkpoint_rows(str(repo.out))
                if row["session"] == "fourth04"][-1]["prev"]
        rows.append(repo.row("", session="fourth04", event="note", journal_prev=link))
    elif way == "removed":
        del rows[at]
    else:
        rows[at]["detail"]["basis"] = "inferred"
    repo.write(rows)
    repo.commit()
    assert not repo.shown(RULE)
    report = repo.verify()
    assert [(row.code, row.message, row.evidence) for row in report.findings] == [
        (CODE, LOST, "1 of session fourth04")]


@pytest.mark.parametrize("field, value", [("turn", 7), ("kind", "DECISION")])
def test_another_turn_or_kind_is_a_changed_statement(
    tmp_path: Path, field: str, value: object,
) -> None:
    """A row whose detail is no object states nothing, and stops nothing."""
    repo = _stated_by_a_deleted_session(tmp_path)
    odd = {"event": "fact_asserted", "session": "fourth04", "fact_id": _id(OTHER), "detail": "x"}
    repo.forge(odd)
    repo.merged()
    rows = [row for row in repo.rows() if row != odd]
    row = next(row for row in rows if row["session"] == "fourth04" and row["fact_id"] == _id(RULE))
    (row if field in row else row["detail"])[field] = value
    repo.write(rows)
    repo.commit()
    report = repo.verify()
    assert [(row.message, row.evidence) for row in report.findings if row.code == CODE] == [
        (LOST, "1 of session fourth04")]


def test_histories_that_do_not_meet_are_compared_with_the_base(tmp_path: Path) -> None:
    repo = _stated_by_a_deleted_session(tmp_path)
    _git(repo.dir, "checkout", "-q", "--orphan", "fresh")
    repo.write([row for row in repo.rows() if row["session"] != "fourth04"])
    repo.commit("fresh")
    _git(repo.dir, "branch", "-qM", "fresh", "feat")
    assert repo.found() == [(None, LOST)]


def test_a_fork_point_that_cannot_be_read_excuses_nothing(tmp_path: Path) -> None:
    """Its event rows would be found, but not all of its files."""
    repo = _Repo(tmp_path)
    clean = repo.rows()
    _git(repo.dir, "checkout", "-q", "main")
    repo.forge(repo.row(_id(RULE)))
    repo.commit("bad row")
    _submodule(repo, f"{LEDGER}/z", "1")
    _git(repo.dir, "checkout", "-qB", "feat")
    repo.commit("without the submodule")
    _write(repo.dir, "b.py", "1\n")
    repo.commit()
    _git(repo.dir, "checkout", "-q", "main")
    repo.write(clean)
    repo.commit("drop it")
    _git(repo.dir, "checkout", "-q", "feat")
    assert repo.found(ci=True) == [(_id(RULE), DENIED)]


def test_a_removed_ledger_is_tampering_and_nothing_more(tmp_path: Path) -> None:
    """Forward guard: not one warning more for each session that had no file."""
    repo = _stated_by_a_deleted_session(tmp_path)
    shutil.rmtree(repo.out)
    repo.commit()
    assert set(repo.codes()) == {"LEDGER_TAMPERED"}


def test_a_new_checkpoint_may_take_a_statement_away(tmp_path: Path) -> None:
    """The session was rewound, saved and deleted again. Its journal row says so."""
    repo = _stated_by_a_deleted_session(tmp_path)
    repo.held["fourth04"].clear()
    repo.say("fourth04", OTHER)
    repo.delete("fourth04")
    _quiet_but_not_blind(repo, adds=0, session="fifth005")


@pytest.mark.parametrize("sid", ["second02", "third 003"])
def test_statements_of_a_session_with_a_file_are_not_missed(tmp_path: Path, sid: str) -> None:
    """Every reader takes them from the file, also when that has another name."""
    repo = _Repo(tmp_path)
    repo.say("third 003", NEW)
    repo.merged()
    assert sid in {row["session"] for row in repo.rows()}
    repo.write([row for row in repo.rows() if row["session"] != sid])
    _quiet_but_not_blind(repo, adds=0)


# Honest ledgers


@pytest.mark.parametrize("sid", ["third003", "third 003"])
def test_every_form_of_an_honest_withdrawal_is_silent(tmp_path: Path, sid: str) -> None:
    """The second name is not the one that its session file has."""
    repo = _Repo(tmp_path)
    repo.say(sid, f"{NEW}\nSupersedes: {_id(RULE)}, {_id(OTHER)} - hashes are safe",
             f"**Decision:** wait for the audit\n**Supersedes:** `{_id(SHIP)}` - names can wait",
             _retract(NEW), _retract(NEW))
    _quiet_but_not_blind(repo, adds=4)


def test_a_replacement_declared_when_a_decision_is_repeated_is_silent(tmp_path: Path) -> None:
    """The row and the text give different turns for it."""
    repo = _Repo(tmp_path)
    repo.say("third003", NEW, SHIP, f"{NEW}\nSupersedes: {_id(RULE)} - hashes are safe",
             f"{NEW}\nSupersedes: {_id(OTHER)} - deploys are safe now")
    _quiet_but_not_blind(repo, adds=2)


def test_several_checkpoints_in_one_pull_request(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    repo.say("third003", _retract(RULE))
    repo.commit("one")
    repo.say("fourth04", f"{NEW}\nSupersedes: {_id(OTHER)} - it fits better")
    repo.commit("two")
    repo.say("third003", RULE, _retract(RULE))
    repo.say("first001", _retract(SHIP), archive=True)
    _quiet_but_not_blind(repo, adds=3)


def test_the_first_ledger_of_a_repository(tmp_path: Path) -> None:
    repo = _Repo(tmp_path, base=False)
    repo.say("first001", RULE, _retract(RULE))
    repo.say("second02", OTHER)
    _quiet_but_not_blind(repo)


def test_an_old_session_whose_facts_get_new_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the target and the fact that replaces it are read anew."""
    repo = _Repo(tmp_path)
    _git(repo.dir, "checkout", "-q", "main")
    with _older(monkeypatch, {POOL: POOL_CUT, NEW: "Decision: store session tokens"}):
        repo.say("first001", POOL)
        repo.say("third003", f"{NEW}\nSupersedes: {_id(POOL_CUT)} - the pool grew")
    repo.commit("older version")
    _git(repo.dir, "checkout", "-qB", "feat")
    repo.say("first001")
    repo.say("third003")
    assert any("renamed" in row for row in iter_checkpoint_rows(str(repo.out)))
    assert not repo.shown(POOL)
    _quiet_but_not_blind(repo)


@pytest.mark.parametrize("point", ["before_append", "before_replace"])
def test_a_killed_checkpoint(tmp_path: Path, point: str) -> None:
    repo = _Repo(tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        _arm(point, _kill, patch.setattr)
        with pytest.raises(Killed):
            repo.say("third003", _retract(RULE))
    assert (repo.out / "session-third003.ctx.pending").exists()
    assert repo.shown(RULE) == (point == "before_append")
    # No reader counts another row of the waiting session, so none is reported.
    _quiet_but_not_blind(repo, session="first001")


@pytest.mark.parametrize("already", [True, False], ids=["on-the-base", "in-this-range"])
def test_a_session_file_that_retention_deleted(tmp_path: Path, already: bool) -> None:
    repo = _Repo(tmp_path)
    if already:
        _git(repo.dir, "checkout", "-q", "main")
    repo.say("third003", _retract(RULE), f"{NEW}\nSupersedes: {_id(OTHER)} - it fits better")
    repo.say("fourth04", "Decision: ship the parser rewrite first")
    if already:
        repo.commit("withdrawn")
        _git(repo.dir, "checkout", "-qB", "feat")
    out = str(repo.out)
    apply_retention(out, 1, plan_retention(out, 1).plan_hash)
    assert not (repo.out / "session-third003.ctx").exists()
    assert not repo.shown(RULE)
    _quiet_but_not_blind(repo, adds=0 if already else 2)


def test_a_forged_row_for_a_deleted_session_cannot_be_checked(tmp_path: Path) -> None:
    """The journal says what the session withdrew, and this is not in it."""
    repo = _Repo(tmp_path)
    repo.say("third003", SHIP, _retract(OTHER))
    out = str(repo.out)
    apply_retention(out, 1, plan_retention(out, 1).plan_hash)
    repo.forge(repo.row(_id(RULE), session="second02"))
    repo.commit()
    assert repo.found() == [(_id(RULE), NO_TEXT)]


def _from_140(repo: _Repo) -> None:
    shutil.rmtree(repo.out, ignore_errors=True)
    shutil.copytree(FIXTURE / "ctx", repo.out)


@pytest.mark.parametrize("again", [False, True], ids=["as-written", "saved-again"])
def test_a_ledger_from_1_4_0(tmp_path: Path, again: bool) -> None:
    repo = _Repo(tmp_path, base=False)
    _from_140(repo)
    if again:
        for name in "ab":
            run_checkpoint(str(FIXTURE / f"{name}.jsonl"), str(repo.out), as_of="2026-12-25")
    _quiet_but_not_blind(repo, adds=5)


def test_a_1_4_0_session_deleted_in_the_same_range_is_not_accused(tmp_path: Path) -> None:
    """Nothing left of it says what it withdrew. On the base its rows are old."""
    repo = _Repo(tmp_path, base=False)
    _from_140(repo)
    out = str(repo.out)
    apply_retention(out, 1, plan_retention(out, 1).plan_hash)
    repo.commit()
    assert repo.found() == [("3e0d734a8c54e44c", NO_TEXT)]
    _git(repo.dir, "checkout", "-qB", "main")
    _git(repo.dir, "checkout", "-qB", "feat")
    repo.say("third003", SHIP)
    repo.commit()
    assert repo.found() == []


@pytest.mark.parametrize("already", [True, False], ids=["on-the-base", "in-this-range"])
def test_journal_rows_from_before_they_held_a_hash(tmp_path: Path, already: bool) -> None:
    repo = _Repo(tmp_path, base=False)
    if already:
        _git(repo.dir, "checkout", "-q", "main")
    repo.say("first001", RULE, SHIP)
    repo.say("second02", _retract(RULE))
    rows = [{key: row[key] for key in ("ts", "session", "turns", "entities")}
            for row in iter_checkpoint_rows(str(repo.out))]
    _write(repo.dir, f"{LEDGER}/checkpoints.jsonl",
           "".join(json.dumps(row) + "\n" for row in rows))
    if already:
        repo.commit("legacy")
        _git(repo.dir, "checkout", "-qB", "feat")
        repo.say("third003", OTHER)
        _quiet_but_not_blind(repo, adds=0)
        return
    # New rows without a hash are tampering, but not for what the event rows say.
    repo.commit()
    assert repo.found() == []
    repo.forge(repo.row(_id(SHIP)))
    repo.commit("forged")
    assert repo.found() == [(_id(SHIP), DENIED)]


def test_ratification_writes_no_event_row(tmp_path: Path) -> None:
    """The only other command that says something about a fact."""
    repo = _Repo(tmp_path)
    before = repo.events.read_bytes()
    record_ratification(str(repo.out), _id(RULE))
    assert repo.events.read_bytes() == before
    _quiet_but_not_blind(repo, adds=0)


@pytest.mark.parametrize("way", ["behind", "saved again"])
def test_an_unproven_row_from_a_fork_point_is_not_of_this_range(tmp_path: Path, way: str) -> None:
    """``main`` once took a bad row and has since dropped it. The branch did not
    add it, whether or not it saved a session."""
    repo = _Repo(tmp_path)
    clean = repo.rows()
    _git(repo.dir, "checkout", "-q", "main")
    repo.forge(repo.row(_id(RULE)))
    repo.commit("bad row")
    _git(repo.dir, "checkout", "-qB", "feat")
    if way == "behind":
        _write(repo.dir, "b.py", "1\n")
    else:
        repo.say("third003", OTHER)
    repo.commit()
    _git(repo.dir, "checkout", "-q", "main")
    repo.write(clean)
    repo.commit("drop it")
    _git(repo.dir, "checkout", "-q", "feat")
    assert repo.found() == []
    repo.forge(repo.row(_id(OTHER), session="second02"))
    repo.commit("forged")
    assert repo.found() == [(_id(OTHER), DENIED)]


def test_a_branch_behind_new_statements_of_a_deleted_session(tmp_path: Path) -> None:
    repo = _Repo(tmp_path)
    _git(repo.dir, "checkout", "-q", "main")
    repo.say("third003", OTHER)
    repo.say("fourth04", SHIP)
    repo.delete("third003")
    repo.commit("later")
    _git(repo.dir, "checkout", "-q", "feat")
    _write(repo.dir, "b.py", "1\n")
    _quiet_but_not_blind(repo, adds=0)


def test_branches_merged_both_ways(tmp_path: Path) -> None:
    """There are two fork points, and only one of them has the row."""
    repo = _Repo(tmp_path)
    clean = repo.rows()
    _write(repo.dir, "b.py", "1\n")
    repo.commit("feat")
    ours = _git(repo.dir, "rev-parse", "HEAD")
    _git(repo.dir, "checkout", "-q", "main")
    repo.forge(repo.row(_id(RULE)))
    repo.commit("bad row")
    theirs = _git(repo.dir, "rev-parse", "HEAD")
    _git(repo.dir, "merge", "-q", "--no-edit", ours)
    repo.write(clean)
    repo.commit("drop it")
    _git(repo.dir, "checkout", "-q", "feat")
    _git(repo.dir, "merge", "-q", "--no-edit", theirs)
    assert len(_git(repo.dir, "merge-base", "--all", "main", "feat").split()) == 2
    assert repo.found() == []
    repo.forge(repo.row(_id(OTHER)))
    repo.commit("forged")
    assert repo.found() == [(_id(OTHER), DENIED)]


def test_an_edited_session_file_is_tampering_and_nothing_more(tmp_path: Path) -> None:
    """It no longer says what its rows say. The journal still does."""
    repo = _withdraws(tmp_path)
    path = repo.out / "session-third003.ctx"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("RETRACTS-FACT-ID", "NOTES"), encoding="utf-8", newline="\n")
    repo.commit("edited")
    codes = [row.code for row in repo.verify().findings]
    assert "LEDGER_TAMPERED" in codes and CODE not in codes
    repo.forge(repo.row(_id(RULE)))
    repo.commit("forged")
    assert repo.found() == [(_id(RULE), NO_TEXT)]


@pytest.mark.parametrize("way", ["merge", "rebase"])
def test_parallel_ledgers_settled_as_documented(tmp_path: Path, way: str) -> None:
    """Both sides withdrew something, and the steps in the guide were followed."""
    work = _Parallel(tmp_path)
    base = "Constraint: never store customer emails in the log files."
    work.git("switch", "-q", "main")
    work.save("one", f"Retracted: {_id(base)} - the logs are encrypted", code="")
    work.origin()
    work.git("switch", "-q", "two")
    work.save("two", f"Decision: mask emails in the logs\nSupersedes: {_id(base)} - safer", code="")

    def codes() -> set[str]:
        proc = work.run("ctxpack verify --range origin/main..HEAD --format json")
        return {row["code"] for row in json.loads(proc.stdout)["findings"]}

    assert "LEDGER_TAMPERED" in codes() and CODE not in codes()
    if way == "merge":
        work.follow(_blocks(_part("### Merge"), "bash")[0], conflicts="git merge")
    else:
        start, stop, last = _blocks(_part("### Rebase"), "bash")
        work.follow(start, conflicts="git rebase")
        for _ in range(9):
            if not (work.repo / ".git" / "rebase-merge").exists():
                break
            for command in stop.splitlines():
                work.run(command)
        work.follow(last)
    assert not codes() & {"LEDGER_TAMPERED", CODE}
    events = work.repo / LEDGER / "events.jsonl"
    text = events.read_text(encoding="utf-8")
    assert text.count(f'"fact_id": "{_id(base)}"') >= 3
    row = next(json.loads(raw) for raw in text.splitlines() if '"by"' in raw)
    events.write_text(text + json.dumps({**row, "fact_id": _id(SHIP)}) + "\n", encoding="utf-8")
    work.git("commit", "-qam", "forged")
    assert CODE in codes()
