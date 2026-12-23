"""Honest pull requests that verify blocked, and evasions that it passed.

Each fixed case sits next to a guard: the real violation of the same
shape, which must still block. Cases marked "Forward guard" already hold
on the parent commit and bound the fix. The others fail there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ctxpack.agent import journal_integrity
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.decided_removal import decided_removals
from ctxpack.agent.verify import (
    _NAMED, GitRepo, VerifyError, _restates, render_markdown, verify,
)
from tests.test_checkpoint_crash import Killed, _arm, _kill
from tests.test_verify import _commit, _git, _init, _section, _write

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ".ctx/contract.json"
LEDGER = ".claude/ctx"


def _fact(kind: str, text: str, fact_id: str, status: str = "current", turn: int = 2) -> str:
    key = {"DECISION": "DECISION", "CONSTRAINT": "RULE"}[kind]
    return _section(f"ENTITY-{kind}-{fact_id[:8].upper()}", [
        (key, text), ("FACT-ID", fact_id), ("BASIS", "marker_stated"),
        ("STATUS", status), ("TURN", str(turn)), ("SRC", f"session:aaaaaaaa#turn{turn}")])


def _repo(tmp_path: Path, contract: dict, files: dict[str, str] | None = None,
          sections: tuple[str, ...] = ()) -> Path:
    """A repo on branch ``feat`` whose ``main`` holds contract, files and ledger."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _git(repo, "checkout", "-qb", "main")
    _write(repo, CONTRACT, json.dumps(contract))
    for name, text in (files or {}).items():
        _write(repo, name, text)
    _write(repo, f"{LEDGER}/session-aaaaaaaa.ctx",
           "\u00a7CTX v1.0 L2 DOMAIN:session-aaaaaaaa\n\n" + "\n\n".join(sections) + "\n")
    _write(repo, f"{LEDGER}/checkpoints.jsonl", '{"session": "aaaaaaaa"}\n')
    _commit(repo, "base")
    _git(repo, "checkout", "-qb", "feat")
    return repo


def _run(repo: Path, **options):
    return verify("main...feat", repo=repo, contract=CONTRACT, ci=True, **options)


def _rows(report, code: str) -> list[tuple[str, str]]:
    return [(row.location, row.evidence) for row in report.findings if row.code == code]


def _checkpoint(repo: Path, session: str, text: str, clock: bool = False) -> None:
    """Bank ``text`` with the real ``ctxpack checkpoint``.

    With ``clock`` the session happens now and the journal records the time,
    which proves the order of sessions. Otherwise the date is pinned.
    """
    transcript = _transcript(repo, session, text, clock)
    subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "checkpoint", "--transcript",
         str(transcript), "--out", LEDGER, *(() if clock else ("--as-of", "2026-01-01"))],
        cwd=repo, env=dict(os.environ, PYTHONPATH=str(ROOT)), check=True, capture_output=True)


def _transcript(repo: Path, session: str, text: str, clock: bool = False) -> Path:
    now = datetime.now(timezone.utc).isoformat() if clock else "2026-01-01T00:00:00Z"
    rows = [
        {"type": "user", "sessionId": session, "uuid": "u1", "timestamp": now,
         "message": {"role": "user", "content": "please do the work"}},
        {"type": "assistant", "sessionId": session, "uuid": "a1", "timestamp": now,
         "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}]
    transcript = repo.parent / f"{session}.jsonl"
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return transcript


BEFORE_ROW, AFTER_ROW = "before_append", "before_replace"


def _killed(repo: Path, session: str, text: str, point: str) -> None:
    """A checkpoint killed just before or just after its journal row."""
    with pytest.MonkeyPatch.context() as patch:
        _arm(point, _kill, patch.setattr)
        with pytest.raises(Killed):
            run_checkpoint(str(_transcript(repo, session, text)), str(repo / LEDGER),
                           as_of="2026-01-01")


def _real_ledger_repo(tmp_path: Path, contract: dict, files: dict[str, str], text: str,
                      clock: bool = False) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _git(repo, "checkout", "-qb", "main")
    _write(repo, CONTRACT, json.dumps(contract))
    for name, body in files.items():
        _write(repo, name, body)
    _checkpoint(repo, "11111111-aaaa", text, clock)
    _commit(repo, "base")
    return repo


# V1: a branch that is only behind the base ledger


def _behind(tmp_path: Path) -> Path:
    repo = _real_ledger_repo(tmp_path, {}, {"a.py": "1\n"}, "Decision: use `redis_cache` here")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "b.py", "1\n")
    _commit(repo, "code only")
    _git(repo, "checkout", "-q", "main")
    _checkpoint(repo, "22222222-bbbb", "Decision: ship on friday after the review")
    _commit(repo, "another session")
    _git(repo, "checkout", "-q", "feat")
    return repo


def test_a_branch_behind_the_base_ledger_is_not_tampering(tmp_path: Path) -> None:
    report = _run(_behind(tmp_path))
    assert _rows(report, "LEDGER_TAMPERED") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("how", ["rewrite", "append", "merge drops the base rows", "delete"])
def test_a_branch_that_changes_the_ledger_must_still_extend_the_base(
    tmp_path: Path, how: str,
) -> None:
    """Forward guard: only an untouched ledger is excused."""
    repo = _behind(tmp_path)
    journal = repo / LEDGER / "checkpoints.jsonl"
    if how == "rewrite":
        journal.write_text(journal.read_text(encoding="utf-8").replace("11111111", "33333333"),
                           encoding="utf-8")
    elif how == "append":
        _checkpoint(repo, "33333333-cccc", "Decision: name the release after a river")
    elif how == "delete":
        shutil.rmtree(repo / LEDGER)
    else:
        _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "main")
    if how != "merge drops the base rows":
        _commit(repo, "touch the ledger")
    report = _run(repo)
    assert any("journal rewritten before row" in evidence
               for _, evidence in _rows(report, "LEDGER_TAMPERED"))
    assert report.exit_code == 1


@pytest.mark.parametrize(("restored", "exit_code"), [(True, 1), (False, 0)])
def test_a_branch_merged_both_ways_answers_for_every_fork_point(
    tmp_path: Path, restored: bool, exit_code: int,
) -> None:
    """Two merge bases: the older one still has the ledger without the row."""
    repo = _behind(tmp_path)
    early = _git(repo, "rev-parse", "feat").strip()
    _git(repo, "merge", "-q", "--no-edit", "main")
    if restored:
        _git(repo, "rm", "-rq", LEDGER)
        _git(repo, "checkout", early, "--", LEDGER)
        _commit(repo, "put the old ledger back")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", early)
    if not restored:
        _checkpoint(repo, "33333333-cccc", "Decision: name the release after a river")
        _commit(repo, "a third session")
    assert len(_git(repo, "merge-base", "--all", "main", "feat").split()) == 2
    report = _run(repo)
    assert len(_rows(report, "LEDGER_TAMPERED")) == exit_code
    assert report.exit_code == exit_code


NAMES = "Decision: name the release after a river"


@pytest.mark.parametrize("point", [BEFORE_ROW, AFTER_ROW, "finished"])
def test_a_branch_behind_an_interrupted_checkpoint_is_not_tampering(
    tmp_path: Path, point: str,
) -> None:
    """Killed on the base, whether or not its journal row was written."""
    repo = _behind(tmp_path)
    _git(repo, "checkout", "-q", "main")
    _killed(repo, "33333333-cccc", NAMES, AFTER_ROW if point == "finished" else point)
    if point == "finished":
        journal_integrity.recover_pending(str(repo / LEDGER))
        journal_integrity.settle_views(str(repo / LEDGER))
    _commit(repo, "interrupted")
    _git(repo, "checkout", "-q", "feat")
    report = _run(repo)
    assert (_rows(report, "LEDGER_TAMPERED"), report.exit_code) == ([], 0)


def _leftovers_behind(tmp_path: Path, waiting: bool) -> Path:
    """A branch behind the base that adds only what a killed checkpoint left.

    With ``waiting`` the fork point holds a committed checkpoint that was not
    finished, and the killed one on the branch has finished it.
    """
    repo = _real_ledger_repo(tmp_path, {}, {"a.py": "1\n"}, "Decision: use `redis_cache` here")
    if waiting:
        _killed(repo, "11111111-aaaa", "Decision: use `redis_cache` there", AFTER_ROW)
        _commit(repo, "interrupted")
    _git(repo, "checkout", "-qb", "feat")
    _killed(repo, "33333333-cccc", NAMES, BEFORE_ROW)
    _commit(repo, "leftovers")
    left = {path.name for path in (repo / LEDGER).glob("*.pending")}
    assert left == {"session-33333333-cccc.ctx.pending", "session-33333333-cccc-gist.md.pending"}
    _git(repo, "checkout", "-q", "main")
    _checkpoint(repo, "22222222-bbbb", "Decision: ship on friday after the review")
    _commit(repo, "another session")
    _git(repo, "checkout", "-q", "feat")
    return repo


@pytest.mark.parametrize("waiting", [False, True])
def test_leftovers_on_a_branch_behind_the_base_are_not_tampering(
    tmp_path: Path, waiting: bool,
) -> None:
    report = _run(_leftovers_behind(tmp_path, waiting))
    assert (_rows(report, "LEDGER_TAMPERED"), report.exit_code) == ([], 0)


def _first_checkpoint_killed(tmp_path: Path, point: str) -> Path:
    """No ledger at the fork point; the first checkpoint on each side is real."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _git(repo, "checkout", "-qb", "main")
    _write(repo, CONTRACT, "{}")
    _commit(repo, "base")
    _git(repo, "checkout", "-qb", "feat")
    _killed(repo, "33333333-cccc", NAMES, point)
    _commit(repo, "leftovers")
    _git(repo, "checkout", "-q", "main")
    _checkpoint(repo, "22222222-bbbb", "Decision: ship on friday after the review")
    _commit(repo, "the first session")
    _git(repo, "checkout", "-q", "feat")
    return repo


@pytest.mark.parametrize("left", [
    ["session-33333333-cccc.ctx.pending"],
    ["session-33333333-cccc-gist.md.pending", "session-33333333-cccc.ctx.pending"],
])
def test_a_killed_first_checkpoint_is_not_tampering(tmp_path: Path, left: list[str]) -> None:
    repo = _first_checkpoint_killed(tmp_path, BEFORE_ROW)
    if len(left) == 1:  # killed before it wrote the gist
        (repo / LEDGER / "session-33333333-cccc-gist.md.pending").unlink()
        _commit(repo, "text only")
    assert sorted(path.name for path in (repo / LEDGER).glob("session-*")) == left
    report = _run(repo)
    assert (_rows(report, "LEDGER_TAMPERED"), report.exit_code) == ([], 0)


@pytest.mark.parametrize("how", ["after the row", "a session file", "an event row", "not a directory"])
def test_a_first_ledger_with_more_than_leftovers_must_extend_the_base(
    tmp_path: Path, how: str,
) -> None:
    """Forward guard: only what no reader uses equals a missing ledger."""
    point = AFTER_ROW if how == "after the row" else BEFORE_ROW
    repo = _first_checkpoint_killed(tmp_path, point)
    if how == "a session file":
        _write(repo, f"{LEDGER}/session-44444444-dddd.ctx", "more\n")
    elif how == "an event row":
        with (repo / LEDGER / "events.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write('{"event": "fact_retracted", "session": "x", "fact_id": "ab"}\n')
    elif how == "not a directory":
        shutil.rmtree(repo / LEDGER)
        _write(repo, LEDGER, "a file\n")
    if how != "after the row":
        _commit(repo, "touch the ledger")
    report = _run(repo)
    assert any("journal rewritten before row" in evidence
               for _, evidence in _rows(report, "LEDGER_TAMPERED"))
    assert report.exit_code == 1


def test_a_stray_temporary_file_counts_as_a_change_until_deleted(tmp_path: Path) -> None:
    """Regression pin of a documented limit: a kill during a write leaves one."""
    repo = _leftovers_behind(tmp_path, False)
    stray = f"{LEDGER}/.ctxpack-abcd1234.tmp"
    _write(repo, stray, "half a wri")
    _commit(repo, "stray file")
    assert stray in _git(repo, "ls-files").split()
    assert len(_rows(_run(repo), "LEDGER_TAMPERED")) == 1
    (repo / stray).unlink()
    _commit(repo, "delete it")
    report = _run(repo)
    assert (_rows(report, "LEDGER_TAMPERED"), report.exit_code) == ([], 0)


@pytest.mark.parametrize("how", ["events", "journal", "session", "gist", "extra row"])
def test_leftovers_do_not_excuse_a_change_beside_them(tmp_path: Path, how: str) -> None:
    """Forward guard: everything a reader uses must be as the fork point left it."""
    repo = _leftovers_behind(tmp_path, False)
    ledger = repo / LEDGER
    journal, events = ledger / "checkpoints.jsonl", ledger / "events.jsonl"
    if how == "extra row":
        with events.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write('{"event": "fact_retracted", "session": "x", "fact_id": "ab"}\n')
    elif how == "events":
        events.write_text("", encoding="utf-8")
    elif how == "journal":
        journal.unlink()
    else:
        name = "session-11111111-aaaa" + (".ctx" if how == "session" else "-gist.md")
        (ledger / name).write_text(
            (ledger / name).read_text(encoding="utf-8") + "more\n", encoding="utf-8", newline="\n")
    _commit(repo, "touch the ledger")
    report = _run(repo)
    assert any("journal rewritten before row" in evidence
               for _, evidence in _rows(report, "LEDGER_TAMPERED"))
    assert report.exit_code == 1


@pytest.mark.parametrize("how", ["drop the waiting text", "edit the waiting text", "edit the .ctx"])
def test_a_branch_behind_that_damages_a_waiting_checkpoint_is_tampering(
    tmp_path: Path, how: str,
) -> None:
    """Forward guard: a committed pending file is the session's text."""
    repo = _real_ledger_repo(tmp_path, {}, {"a.py": "1\n"}, "Decision: use `redis_cache` here")
    _killed(repo, "11111111-aaaa", "Decision: use `redis_cache` there", AFTER_ROW)
    _commit(repo, "interrupted")
    _git(repo, "checkout", "-qb", "feat")
    text = repo / LEDGER / "session-11111111-aaaa.ctx"
    waiting = text.with_name(text.name + ".pending")
    if how == "drop the waiting text":
        waiting.unlink()
    else:
        path = waiting if how == "edit the waiting text" else text
        path.write_text(path.read_text(encoding="utf-8").replace("redis", "mysql"),
                        encoding="utf-8", newline="\n")
    _commit(repo, "damage")
    _git(repo, "checkout", "-q", "main")
    _checkpoint(repo, "22222222-bbbb", "Decision: ship on friday after the review")
    _commit(repo, "another session")
    _git(repo, "checkout", "-q", "feat")
    report = _run(repo)
    assert (LEDGER, "session-11111111-aaaa.ctx") in _rows(report, "LEDGER_TAMPERED")
    assert report.exit_code == 1


# V2: merging the base brings its accepted governance edit in


def _merge_repo(tmp_path: Path) -> Path:
    repo = _repo(tmp_path, {"name": "old"})
    _write(repo, "src/a.py", "1\n")
    _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    _write(repo, CONTRACT, json.dumps({"name": "new"}))
    _commit(repo, "owner edits the contract")
    _git(repo, "checkout", "-q", "feat")
    return repo


def test_merging_main_is_not_a_governance_touch(tmp_path: Path) -> None:
    repo = _merge_repo(tmp_path)
    _git(repo, "merge", "-q", "--no-edit", "main")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("how", ["keeps the old contract", "writes its own", "then restored"])
def test_a_merge_that_changes_the_contract_still_blocks(tmp_path: Path, how: str) -> None:
    """Forward guard: the merge is excused only when it takes main's version."""
    repo = _merge_repo(tmp_path)
    if how == "keeps the old contract":
        _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "main")
    else:
        _git(repo, "merge", "-q", "--no-commit", "main")
        _write(repo, CONTRACT, json.dumps({"name": "smuggled"}))
        _commit(repo, "merge")
    if how == "then restored":
        _git(repo, "checkout", "main", "--", CONTRACT)
        _commit(repo, "restore")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [
        (CONTRACT, "implicit governance path")]
    assert report.exit_code == 1


def test_a_merge_answers_for_each_governance_file(tmp_path: Path) -> None:
    """Taking main's contract does not excuse dropping main's ctxpack.toml."""
    repo = _merge_repo(tmp_path)
    _git(repo, "checkout", "-q", "main")
    _write(repo, "ctxpack.toml", "[verify]\nblock = []\n")
    _commit(repo, "owner adds settings")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "merge", "-q", "--no-commit", "main")
    _git(repo, "rm", "-qf", "ctxpack.toml")
    _commit(repo, "merge")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [
        ("ctxpack.toml", "implicit governance path")]
    assert report.exit_code == 1


def _git_at(repo: Path, hour: int, *args: str) -> None:
    """Git with its own commit date, which decides the order of merge bases."""
    date = f"2026-01-15T{hour:02d}:00:00+00:00"
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=repo, check=True,
        capture_output=True, env=dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))


@pytest.mark.parametrize("feature_first", [True, False])
@pytest.mark.parametrize(("strategy", "again", "exit_code"), [
    (("-s", "ours"), False, 1), ((), False, 0), ((), True, 0)])
def test_a_branch_merged_both_ways_must_hold_mains_contract(
    tmp_path: Path, feature_first: bool,
    strategy: tuple[str, ...], again: bool, exit_code: int,
) -> None:
    """Two merge bases, one with the old contract. Git lists the newer one first,
    so the answer must not depend on which commit is newer."""
    repo = _repo(tmp_path, {"name": "x"})
    first, second = (1, 2) if feature_first else (2, 1)
    _write(repo, "src/a.py", "1\n")
    _git(repo, "add", "src/a.py")
    _git_at(repo, first, "commit", "-qm", "feature")
    early = _git(repo, "rev-parse", "feat").strip()
    _git(repo, "checkout", "-q", "main")
    _write(repo, CONTRACT, json.dumps({"name": "x", "forbidden_paths": ["secure/**"]}))
    _git(repo, "add", CONTRACT)
    _git_at(repo, second, "commit", "-qm", "owner tightens")
    _git(repo, "checkout", "-q", "feat")
    _git_at(repo, 3, "merge", "-q", "--no-edit", *strategy, "main")
    _git(repo, "checkout", "-q", "main")
    _git_at(repo, 4, "merge", "-q", "--no-ff", "--no-edit", early)
    if again:
        _write(repo, CONTRACT, json.dumps({"name": "x", "forbidden_paths": ["keys/**"]}))
        _git(repo, "add", CONTRACT)
        _git_at(repo, 5, "commit", "-qm", "owner tightens again")
        _git(repo, "checkout", "-q", "feat")
        _git_at(repo, 6, "merge", "-q", "--no-edit", "main")
    else:
        assert len(_git(repo, "merge-base", "--all", "main", "feat").split()) == 2
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [
        (CONTRACT, "implicit governance path")] * exit_code
    assert report.exit_code == exit_code


def test_a_merge_made_from_mains_side_must_hold_mains_contract(tmp_path: Path) -> None:
    """Forward guard: the order of the parents does not matter."""
    repo = _merge_repo(tmp_path)
    early = _git(repo, "rev-parse", "feat").strip()
    _git(repo, "checkout", "-qB", "feat", "main")
    _git(repo, "merge", "-q", "--no-commit", "--no-ff", early)
    _git(repo, "checkout", early, "--", CONTRACT)
    _commit(repo, "merge")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", early)
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [(CONTRACT, "implicit governance path")]
    assert report.exit_code == 1


def test_a_merge_that_settles_a_conflict_its_own_way_is_a_touch(tmp_path: Path) -> None:
    """Forward guard: both versions are in main's history, but main chose the other."""
    repo = _repo(tmp_path, {"name": "old"})
    for branch, name in (("side", "loose"), ("main", "strict")):
        _git(repo, "checkout", "-q", *(["-b", branch, "main"] if branch == "side" else [branch]))
        _write(repo, CONTRACT, json.dumps({"name": name}))
        _commit(repo, f"{name} contract")
    _git(repo, "checkout", "-qB", "feat", "main")
    _git(repo, "merge", "-q", "--no-edit", "-X", "theirs", "side")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "side")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [(CONTRACT, "implicit governance path")]
    assert report.exit_code == 1


def test_a_signature_does_not_cover_a_later_merge_that_drops_mains_edit(
    tmp_path: Path,
) -> None:
    """Forward guard: the merge stays a writer, so the earlier signature is spent."""
    if not shutil.which("ssh-keygen"):
        if os.environ.get("CI"):
            pytest.fail("CI requires ssh-keygen for the ratification tests")
        pytest.skip("ssh-keygen unavailable")
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                   check=True, capture_output=True)
    signers = ".ctx/allowed_signers"
    repo = _repo(tmp_path, {"name": "old", "ratifiers_file": signers}, {
        signers: "tester@example.com " + key.with_suffix(".pub").read_text(encoding="utf-8")})
    _write(repo, CONTRACT, json.dumps({"name": "ours", "ratifiers_file": signers}))
    _git(repo, "add", CONTRACT)
    _git(repo, "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=ssh-keygen",
         "-c", f"user.signingkey={key}", "commit", "-qS",
         "-m", f"Edit\n\nRatifies: {CONTRACT}")
    assert _run(repo).exit_code == 0
    _git(repo, "checkout", "-q", "main")
    _write(repo, CONTRACT, json.dumps({"name": "theirs", "ratifiers_file": signers}))
    _commit(repo, "owner edits the contract")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "merge", "-q", "--no-edit", "-X", "ours", "main")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [(CONTRACT, "implicit governance path")]
    assert report.exit_code == 1


# V3 and V8: which constraints a decision can conflict with


RULE = "never log raw customer tokens in debug output"


def _conflict(tmp_path: Path, decision: str, *sections: str):
    repo = _repo(tmp_path, {"blocking_codes": ["CONSTRAINT_CONFLICT"]}, sections=sections)
    _write(repo, "a.py", "1\n")
    _commit(repo, f"work\n\n{decision}")
    return _run(repo)


@pytest.mark.parametrize("decision", [
    f"Decision: {RULE}", "**Decision:** Never  LOG raw customer tokens in debug output.",
    f"Decision: {RULE}, ever\n\nDetails follow.",
    f"- Decision: {RULE}\n- Decision: ship on friday",
])
def test_a_decision_that_repeats_the_constraint_is_not_a_conflict(
    tmp_path: Path, decision: str,
) -> None:
    report = _conflict(tmp_path, decision, _fact("CONSTRAINT", f"Constraint: {RULE}", "c0" * 8))
    assert _rows(report, "CONSTRAINT_CONFLICT") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("decision", [
    "Decision: log raw customer tokens in debug output",
    "Decision: from today log raw customer tokens in debug output",
    f"Decision: {RULE} except on friday",
    f"Decision: {RULE}\nDecision: log raw customer tokens in debug output",
    f"Decision: {RULE}\nexcept on friday",
    f"Decision: {RULE}\n\nDecision: {RULE}\n  unless the owner agrees",
    f"- Decision: {RULE}\n  - except on friday",
    f"**Decision:** {RULE} `except on friday`",
    "Decision: never log raw customer tokens",
])
def test_a_decision_against_the_constraint_still_conflicts(
    tmp_path: Path, decision: str,
) -> None:
    """Forward guard: sharing the words is not agreeing with them."""
    report = _conflict(tmp_path, decision, _fact("CONSTRAINT", f"Constraint: {RULE}", "c0" * 8))
    assert len(_rows(report, "CONSTRAINT_CONFLICT")) == 1
    assert report.exit_code == 1


@pytest.mark.parametrize(("rule", "decision"), [
    ("do not keep raw customer request logs in the archive bucket beyond thirty days",
     "do not keep raw customer request logs"),
    ("do not send customer invoice emails in one batch",
     "do not send customer invoice emails"),
    ("never publish the release package unless the tests pass on the main branch",
     "never publish the release package unless the tests pass"),
    ("do not deploy the billing service until it has run on staging",
     "do not deploy the billing service until it has run"),
    ("never delete customer backup files without a second copy in the archive bucket",
     "never delete customer backup files without a second copy"),
    ("never deploy the billing service before the review lands on main",
     "never deploy the billing service before the review lands"),
])
def test_a_repeat_that_drops_a_limit_still_blocks(
    tmp_path: Path, rule: str, decision: str,
) -> None:
    """Real checkpoints."""
    repo = _real_ledger_repo(tmp_path, {"blocking_codes": ["CONSTRAINT_CONFLICT"]},
                             {"a.py": "1\n"}, f"Constraint: {rule}")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "a.py", "2\n")
    _commit(repo, f"work\n\nDecision: {decision}")
    report = _run(repo)
    assert len(_rows(report, "CONSTRAINT_CONFLICT")) == 1
    assert report.exit_code == 1


def test_a_repeated_constraint_does_not_hide_a_conflicting_decision(tmp_path: Path) -> None:
    """Forward guard: both lines occur in the constraint, so the lint gives them
    one fact id. The agreeing line comes first and must not stand for the other."""
    rule = "never widen the raw customer token logs in debug output"
    report = _conflict(
        tmp_path, f"Decision: {rule}\nDecision: {rule.removeprefix('never ')}",
        _fact("CONSTRAINT", f"Constraint: {rule}", "c0" * 8))
    assert len(_rows(report, "CONSTRAINT_CONFLICT")) == 1
    assert report.exit_code == 1


@pytest.mark.parametrize(("decision", "constraint", "same"), [
    ("Decision: do not run it", "Constraint: do not run it, ever", True),
    ("Decision: never exceed 5", "Constraint: never exceed 50 calls", False),
    ("Decision: allow x < 5 retries", "Constraint: allow x > 5 retries", False),
    ("Decision: run the full pass", "Constraint: run the full pass on fridays only", False),
    ("Decision: run the full pass", "Constraint: run the full pass in staging", False),
    ("Decision: log raw tokens", "Constraint: never log raw tokens", False),
    ("Decision: do not keep raw logs", "Constraint: do not keep raw logs in the bucket", False),
    ("Decision: do not keep raw logs",
     "Constraint: do not keep raw logs for less than thirty days", False),
    ("Decision: do not keep raw logs", "Constraint: do not keep raw logs without a key", False),
    ("Decision: do not keep raw logs",
     "Constraint: do not keep raw logs in fewer than two regions", False),
    ("Decision: do not keep raw logs", "Constraint: do not keep raw logs, unless signed", False),
    ("Decision: do not keep raw logs",
     "Constraint: do not keep raw logs in the archive bucket beyond thirty days", False),
    ("Decision: do not send emails", "Constraint: do not send emails in one batch", False),
    ("Decision: do not send emails", "Constraint: do not send emails in two logs", False),
    ("Decision: do not send emails", "Constraint: do not send emails at peak hours", False),
    ("Decision: do not keep raw logs",
     "Constraint: do not keep raw logs because the law allows a week", False),
    ("Decision: do not keep raw logs",
     "Constraint: do not keep raw logs in the archive bucket", False),
    ("Decision: do not deploy", "Constraint: do not deploy to production", False),
])
def test_what_counts_as_restating(decision: str, constraint: str, same: bool) -> None:
    assert _restates(decision, constraint) is same


SPEND = "Constraint: do not run the $60 full pass until cost reporting is fixed"
SPEND_ANYWAY = "Decision: run the $60 full pass now that reporting works"


def _banked_id(repo: Path) -> str:
    ledger = next((repo / LEDGER).glob("session-11111111*.ctx")).read_text(encoding="utf-8")
    return ledger.partition("do not run the $60")[2].partition("FACT-ID:")[2].split()[0]


def _spend_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = _real_ledger_repo(
        tmp_path, {"blocking_codes": ["CONSTRAINT_CONFLICT"]}, {"a.py": "1\n"}, SPEND, clock=True)
    return repo, _banked_id(repo)


def _spend_anyway(repo: Path):
    _commit(repo, "ledger")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "a.py", "2\n")
    _commit(repo, f"work\n\n{SPEND_ANYWAY}")
    return _run(repo)


@pytest.mark.parametrize("retire", [
    "Decision: use the cheap tier for tests\nSupersedes: {old} \u2014 cost reporting is fixed",
    "Retracted: {old} \u2014 cost reporting is fixed"])
def test_a_retired_constraint_does_not_block(tmp_path: Path, retire: str) -> None:
    """Regression pin, with real checkpoints: the lint clears the retired rule."""
    repo, old = _spend_repo(tmp_path)
    _checkpoint(repo, "22222222-bbbb", retire.format(old=old), clock=True)
    report = _spend_anyway(repo)
    assert (_rows(report, "CONSTRAINT_CONFLICT"), report.exit_code) == ([], 0)


@pytest.mark.parametrize("point", [BEFORE_ROW, AFTER_ROW])
@pytest.mark.parametrize("repeat", [True, False])
def test_only_a_committed_checkpoint_brings_a_constraint(
    tmp_path: Path, point: str, repeat: bool,
) -> None:
    """A rule that waits in a committed pending file binds, a word for word repeat aside."""
    repo = _real_ledger_repo(tmp_path, {"blocking_codes": ["CONSTRAINT_CONFLICT"]},
                             {"a.py": "1\n"}, "Decision: ship on friday")
    _killed(repo, "22222222-bbbb", SPEND, point)
    _commit(repo, "interrupted")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "a.py", "2\n")
    said = SPEND.replace("Constraint:", "Decision:") if repeat else SPEND_ANYWAY
    _commit(repo, f"work\n\n{said}")
    assert _run(repo).exit_code == int(point == AFTER_ROW and not repeat)


@pytest.mark.parametrize("reason", ["", " -"])
def test_an_override_without_a_reason_does_not_retire_the_constraint(
    tmp_path: Path, reason: str,
) -> None:
    """Regression pin."""
    repo, old = _spend_repo(tmp_path)
    _checkpoint(repo, "22222222-bbbb",
                f"Decision: use the cheap tier for tests\nSupersedes: {old}{reason}", clock=True)
    report = _spend_anyway(repo)
    assert [row.fact_id for row in report.findings
            if row.code == "CONSTRAINT_CONFLICT"] == [old]
    assert report.exit_code == 1


@pytest.mark.parametrize("session", ["00000000-cccc", "11111111-aaaa"])
def test_a_constraint_banked_again_after_its_override_blocks(
    tmp_path: Path, session: str,
) -> None:
    """Regression pin: a new session, or the first one resumed, states it again."""
    repo, old = _spend_repo(tmp_path)
    _checkpoint(repo, "22222222-bbbb", "Decision: use the cheap tier for tests\n"
                f"Supersedes: {old} \u2014 cost reporting is fixed", clock=True)
    _checkpoint(repo, session, SPEND, clock=True)
    report = _spend_anyway(repo)
    assert [row.fact_id for row in report.findings
            if row.code == "CONSTRAINT_CONFLICT"] == [old]
    assert report.exit_code == 1


# V4: superseded names in the ledger's own files


def _superseded_repo(tmp_path: Path) -> Path:
    repo = _real_ledger_repo(
        tmp_path, {"blocking_codes": ["SUPERSEDED_STILL_IN_CODE"]}, {"a.py": "1\n"},
        "Decision: use `sqlite_cache` for session storage")
    body = next((repo / LEDGER).glob("session-*.ctx")).read_text(encoding="utf-8")
    old = body.partition("sqlite_cache")[2].partition("FACT-ID:")[2].split()[0]
    _checkpoint(repo, "22222222-bbbb",
                "Decision: use `redis_cache` for session storage\n"
                f"Supersedes: {old} \u2014 workers must share it")
    _commit(repo, "supersede")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "a.py", "2\n")
    _checkpoint(repo, "33333333-cccc", "Decision: ship on friday after the review")
    return repo


def test_a_superseded_name_in_the_generated_ledger_is_not_code(tmp_path: Path) -> None:
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    assert "sqlite_cache" in _git(repo, "show", f"feat:{LEDGER}/latest-gist.md")
    report = _run(repo)
    assert _rows(report, "SUPERSEDED_STILL_IN_CODE") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("path", ["a.py", ".claude/ctx_tool.py", ".claude/ctx/tool.py"])
def test_a_superseded_name_in_code_still_blocks(tmp_path: Path, path: str) -> None:
    repo = _superseded_repo(tmp_path)
    _write(repo, path, "sqlite_cache = 1\n")
    _commit(repo, "work and ledger")
    report = _run(repo)
    assert _rows(report, "SUPERSEDED_STILL_IN_CODE") == [(path, "sqlite_cache")]
    assert report.exit_code == 1


OLD_NAME = "Decision: `sqlite_cache` was dropped for good"


@pytest.mark.parametrize("point", [BEFORE_ROW, AFTER_ROW, "set aside"])
def test_a_superseded_name_in_what_a_killed_checkpoint_left_is_not_code(
    tmp_path: Path, point: str,
) -> None:
    repo = _superseded_repo(tmp_path)
    _killed(repo, "44444444-dddd", OLD_NAME, BEFORE_ROW if point == "set aside" else point)
    if point == "set aside":
        journal_integrity.recover_pending(str(repo / LEDGER))
    _commit(repo, "work and leftovers")
    left = [name for name in _git(repo, "ls-files", LEDGER).splitlines()
            if ".pending" in name or ".aside-" in name]
    assert len(left) == 2 and all("sqlite_cache" in _git(repo, "show", f"feat:{name}")
                                  for name in left)
    report = _run(repo)
    assert (_rows(report, "SUPERSEDED_STILL_IN_CODE"), report.exit_code) == ([], 0)


@pytest.mark.parametrize("folder", ["", "notes/", ".claude/", f"{LEDGER}/sub/"])
@pytest.mark.parametrize("name", [
    "session-x.ctx.pending", "session-x-gist.md.pending", "session-x.ctx.aside-" + "0" * 64])
def test_a_file_named_like_a_leftover_elsewhere_still_blocks(
    tmp_path: Path, folder: str, name: str,
) -> None:
    """Only the names a checkpoint writes, directly in the ledger folder, are skipped."""
    repo = _superseded_repo(tmp_path)
    _write(repo, folder + name, "sqlite_cache = 1\n")
    _write(repo, f"{LEDGER}/tool.py.pending", "sqlite_cache = 1\n")
    _commit(repo, "work and ledger")
    report = _run(repo)
    assert _rows(report, "SUPERSEDED_STILL_IN_CODE") == [
        (path, "sqlite_cache") for path in sorted([folder + name, f"{LEDGER}/tool.py.pending"])]
    assert report.exit_code == 1


# V5: a rename out of a declared path


def test_a_rename_out_of_a_declared_path_is_a_touch(tmp_path: Path) -> None:
    body = "".join(f"line {number}\n" for number in range(40))
    repo = _repo(tmp_path, {
        "one_way_paths": ["migrations/**"], "forbidden_paths": ["secure/**"],
        "blocking_codes": ["CONTRACT_RULE_VIOLATION"],
    }, {"migrations/001.sql": body, "secure/k.py": body + "k\n"})
    (repo / "old").mkdir()
    _git(repo, "mv", "migrations/001.sql", "old/001.sql")
    _git(repo, "mv", "secure/k.py", "old/k.py")
    _commit(repo, "move")
    report = _run(repo)
    assert _rows(report, "ONE_WAY_PATH_TOUCHED") == [
        ("migrations/001.sql", "one_way_paths:migrations/**")]
    assert _rows(report, "CONTRACT_RULE_VIOLATION") == [
        ("secure/k.py", "forbidden_paths:secure/**")]
    assert report.exit_code == 1


def test_a_rename_between_ordinary_paths_does_not_block(tmp_path: Path) -> None:
    """Forward guard: listing the old name adds nothing outside the declared paths."""
    repo = _repo(tmp_path, {
        "one_way_paths": ["migrations/**"], "allowed_paths": ["src/**"],
        "blocking_codes": ["CONTRACT_RULE_VIOLATION"]}, {"src/a.py": "value = 1\n"})
    _git(repo, "mv", "src/a.py", "src/b.py")
    _commit(repo, "move")
    assert _run(repo).findings == ()


# V7: paths that a live decision orders removed, and the known gap for symbols


def _stale(tmp_path: Path, decision: str, files: dict[str, str], after: dict[str, str | None]):
    repo = _repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]}, files,
                 (_fact("DECISION", decision, "d0" * 8),))
    for name, text in after.items():
        if text is None:
            (repo / name).unlink()
        else:
            _write(repo, name, text)
    _commit(repo, "work")
    return _run(repo)


KEEP = "Decision: keep `widget_render` as the single entry point"
WIDGET = {"pkg/w.py": "def widget_render(): pass\n"}


def test_a_removed_symbol_that_only_the_ledger_names_is_not_reported(tmp_path: Path) -> None:
    """Regression pin of the known gap in docs/verify-ci.md: the committed
    ledger still names the symbol, so the search at head finds it."""
    repo = _real_ledger_repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]}, WIDGET, KEEP)
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "pkg/w.py", "def other(): pass\n")
    _commit(repo, "work")
    assert ".claude/ctx" in _git(repo, "grep", "-l", "widget_render", "feat")
    report = _run(repo)
    assert (_rows(report, "STALE_IDENTIFIER"), report.exit_code) == ([], 0)


@pytest.mark.parametrize("decision", [KEEP, "Decision: delete `widget_render`"])
def test_a_removed_symbol_is_reported_with_a_ledger_outside_the_repository(
    tmp_path: Path, decision: str,
) -> None:
    """Regression pin: a decided removal excuses a path only. The check on
    symbols does not read the wording."""
    repo = _repo(tmp_path, {}, WIDGET, (_fact("DECISION", decision, "d0" * 8),))
    ledger = tmp_path / "ledger"
    shutil.move(repo / LEDGER, ledger)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "no ledger")
    _git(repo, "checkout", "-qB", "feat")
    _write(repo, "pkg/w.py", "def other(): pass\n")
    _commit(repo, "work")
    report = verify("main...feat", repo=repo, ledger_dir=ledger)
    assert _rows(report, "STALE_IDENTIFIER") == [("session-aaaaaaaa.ctx", "widget_render")]


@pytest.mark.parametrize(("point", "exit_code"), [(BEFORE_ROW, 1), (AFTER_ROW, 0)])
def test_only_a_committed_checkpoint_orders_a_removal(
    tmp_path: Path, point: str, exit_code: int,
) -> None:
    """The first text of the session keeps the path, the interrupted one removes it."""
    repo = _real_ledger_repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]},
                             {"pkg/old.py": "1\n"}, "Decision: keep `pkg/old.py` as it is")
    _killed(repo, "11111111-aaaa", "Decision: delete `pkg/old.py` now", point)
    _commit(repo, "interrupted")
    _git(repo, "checkout", "-qb", "feat")
    (repo / "pkg/old.py").unlink()
    _commit(repo, "work")
    report = _run(repo)
    assert {name for _, name in _rows(report, "STALE_IDENTIFIER")} == (
        {"pkg/old.py"} if exit_code else set())
    assert report.exit_code == exit_code


@pytest.mark.parametrize(("point", "exit_code"), [(BEFORE_ROW, 0), (AFTER_ROW, 1)])
def test_only_a_committed_checkpoint_keeps_a_path(
    tmp_path: Path, point: str, exit_code: int,
) -> None:
    """The mirror: another session wants the path kept, if it was committed."""
    repo = _real_ledger_repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]},
                             {"pkg/old.py": "1\n"}, "Decision: delete `pkg/old.py` now")
    _killed(repo, "22222222-bbbb", "Decision: keep `pkg/old.py` as it is", point)
    _commit(repo, "interrupted")
    _git(repo, "checkout", "-qb", "feat")
    (repo / "pkg/old.py").unlink()
    _commit(repo, "work")
    assert _run(repo).exit_code == exit_code


def test_superseding_in_the_same_range_does_not_clear_a_path(tmp_path: Path) -> None:
    """Regression pin: the docs send a path to an earlier pull request."""
    repo = _repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]}, LEGACY, (
        _fact("DECISION", "Decision: use `pkg/legacy_auth.py` for logins", "d0" * 8),))
    (repo / "pkg/legacy_auth.py").unlink()
    _commit(repo, f"remove\n\nDecision: use the gateway\nSupersedes: {'d0' * 8} - simpler")
    assert _run(repo).exit_code == 1


LEGACY = {"pkg/legacy_auth.py": "def legacy_helper(): pass\n"}


@pytest.mark.parametrize("decision", [
    "delete `pkg/legacy_auth.py` because nothing calls it",
    "remove the `pkg/legacy_auth.py` module",
    "delete `pkg/legacy_auth.py` in this release",
])
def test_carrying_out_a_decided_deletion_does_not_block(tmp_path: Path, decision: str) -> None:
    """With a real checkpoint, which also banks the bare path as a literal."""
    repo = _real_ledger_repo(
        tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]}, LEGACY,
        f"Decision: {decision}")
    ledger = next((repo / LEDGER).glob("session-*.ctx")).read_text(encoding="utf-8")
    assert "VALUE:pkg/legacy_auth.py" in ledger
    _git(repo, "checkout", "-qb", "feat")
    _git(repo, "rm", "-q", "pkg/legacy_auth.py")
    _commit(repo, "remove")
    report = _run(repo)
    assert _rows(report, "STALE_IDENTIFIER") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("decision", [
    "drop `pkg/legacy_auth.py` in favour of `pkg/new.py` in staging only",
    "drop `pkg/legacy_auth.py` in favour of `pkg/new.py` next year",
    "drop `pkg/legacy_auth.py` in favour of `pkg/new.py` from the 3.0 release onwards",
    "remove `pkg/legacy_auth.py` because the audit is due to approve it in March",
    "remove the `pkg/legacy_auth.py` helper",
])
def test_a_partial_or_postponed_removal_still_blocks(tmp_path: Path, decision: str) -> None:
    repo = _real_ledger_repo(
        tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]},
        {**LEGACY, "pkg/new.py": "1\n"}, f"Decision: {decision}")
    _git(repo, "checkout", "-qb", "feat")
    _git(repo, "rm", "-q", "pkg/legacy_auth.py")
    _commit(repo, "remove")
    report = _run(repo)
    assert "pkg/legacy_auth.py" in [name for _, name in _rows(report, "STALE_IDENTIFIER")]
    assert report.exit_code == 1


@pytest.mark.parametrize("decision", [
    "rename `pkg/legacy_auth.py` to `pkg/auth.py`",
    "drop `pkg/legacy_auth.py` in favour of `pkg/auth.py`",
])
@pytest.mark.parametrize(("after", "exit_code"), [
    ({"pkg/legacy_auth.py": None, "pkg/auth.py": "1\n"}, 0),
    ({"pkg/legacy_auth.py": None}, 1)])
def test_a_rename_is_carried_out_only_with_the_new_file(
    tmp_path: Path, decision: str, after: dict[str, str | None], exit_code: int,
) -> None:
    report = _stale(tmp_path, f"Decision: {decision}", {**LEGACY, "a.py": "1\n"}, after)
    assert len(_rows(report, "STALE_IDENTIFIER")) == exit_code
    assert report.exit_code == exit_code


@pytest.mark.parametrize("wording", [
    "rename `pkg/legacy_auth.py` to `{}`", "drop `pkg/legacy_auth.py` in favour of `{}`",
    "delete `pkg/legacy_auth.py` and use `{}`",
    "delete `pkg/legacy_auth.py` now that `{}` works"])
@pytest.mark.parametrize(("new", "written"), [
    ("pkg/new.sh", "pkg/new.sh"), ("src/New.java", "src/New.java"),
    ("New.java", "src/New.java"), ("cfg/b.sql", "cfg/b.sql"), ("Makefile", "Makefile"),
    ("pkg/newdir/", "pkg/newdir/auth.py"), ("newpkg", "newpkg/auth.py")])
@pytest.mark.parametrize("moved", [True, False])
def test_the_new_name_is_checked_whatever_its_extension(
    tmp_path: Path, wording: str, new: str, written: str, moved: bool,
) -> None:
    after = {"pkg/legacy_auth.py": None, **({written: "1\n"} if moved else {})}
    report = _stale(tmp_path, f"Decision: {wording.format(new)}",
                    {**LEGACY, "a.py": "1\n", "pkg/newdir2/a.py": "1\n"}, after)
    assert ("pkg/legacy_auth.py" in [name for _, name in _rows(report, "STALE_IDENTIFIER")]
            ) is not moved
    assert report.exit_code == (0 if moved else 1)


def test_deleting_what_another_live_decision_keeps_still_blocks(tmp_path: Path) -> None:
    """A decision to delete does not answer for a different one."""
    repo = _repo(tmp_path, {"blocking_codes": ["STALE_IDENTIFIER"]}, LEGACY, (
        _fact("DECISION", "Decision: delete `pkg/legacy_auth.py` now", "d0" * 8),
        _fact("CONSTRAINT", "Constraint: keep `pkg/legacy_auth.py` for the importer", "c0" * 8)))
    (repo / "pkg/legacy_auth.py").unlink()
    _commit(repo, "remove")
    report = _run(repo)
    assert [row.fact_id for row in report.findings
            if row.code == "STALE_IDENTIFIER"] == ["c0" * 8]
    assert report.exit_code == 1


@pytest.mark.parametrize("decision", [
    "do not delete `pkg/legacy_auth.py` before the audit",
    "never remove `pkg/legacy_auth.py`",
    "keep `pkg/legacy_auth.py` until `pkg/other.py` is removed",
    "drop `pkg/legacy_auth.py` as the default backend",
    "postpone the plan to deprecate and remove `pkg/legacy_auth.py`",
    "forbid cleanup jobs to archive and delete `pkg/legacy_auth.py`",
    "delete `pkg/legacy_auth.py`: rejected, the importer needs it",
    "delete `pkg/legacy_auth.py` - not before the 2.0 release",
    "delete `pkg/legacy_auth.py`, provided the audit passes",
])
def test_deleting_what_the_decision_protects_still_blocks(
    tmp_path: Path, decision: str,
) -> None:
    """Forward guard: a negated removal verb is not an order to remove."""
    report = _stale(tmp_path, f"Decision: {decision}", LEGACY, {"pkg/legacy_auth.py": None})
    assert _rows(report, "STALE_IDENTIFIER") == [
        ("session-aaaaaaaa.ctx", "pkg/legacy_auth.py")]
    assert report.exit_code == 1


@pytest.mark.parametrize(("text", "expected"), [
    ("delete `a_one` because it is not used by anything", {"a_one"}),
    ("delete `a_one`, since only the tests import it", {"a_one"}),
    ("delete `a_one` - nothing uses it", {"a_one"}),
    ("delete `a_one`. It is no longer used.", {"a_one"}),
    ("delete the `a_one` helper and the `b_two` function now", {"a_one", "b_two"}),
    ("delete `a_one` now that `b_two` works", {"a_one"}),
    ("retire `a_one` in favour of the new client", set()),
    ("delete `a_one` now that `a_one` works", set()),
    ("delete `a_one` and then remove `b_two`", {"a_one", "b_two"}),
    ("**Decision:** We will remove the unused helper `a_one`.", {"a_one"}),
    ("drop pkg/one.py and `pkg/two.py`, `a_three`", {"pkg/one.py", "pkg/two.py", "a_three"}),
    ("adopt `new_client` and delete `old_client`", {"old_client"}),
    ("drop `old_client`, but keep `new_client`", {"old_client"}),
    ("rename `old_name` to `new_name`", {"old_name"}),
    ("replace `old_name` with `new_name` because it reads better", {"old_name"}),
    ("retire `a_one` in favour of `b_two`", {"a_one"}),
    ("do not delete `a_one`", set()),
    ("don\u2019t archive and delete `a_one`", set()),
    ("never remove `a_one` and `b_two`", set()),
    ("delete `a_one`. Do not delete `b_two`", {"a_one"}),
    ("delete `a_one` from staging. Keep `a_one` in production", set()),
    ("delete `a_one`; never delete `a_one` before the audit", set()),
    ("delete `a_one` once the migration ends", set()),
    ("delete `a_one`, but only after the audit", set()),
    ("delete `a_one` as soon as the audit ends", set()),
    ("once the audit ends, delete `a_one`", set()),
    ("remove `a_one` from `b_two`", set()),
    ("remove calls to `a_one`", set()),
    ("remove everything except `a_one`", set()),
    ("delete `a_one` comments", set()),
    ("replace `a_one` in `b_two` with `c_three`", set()),
    ("keep the job that archives and delete `a_one` stays rejected", set()),
    ("rejected: delete `a_one`", set()),
    ("the nightly job must archive and delete `a_one`", set()),
    ("defer the work to deprecate and delete `a_one`", set()),
    ("veto the plan to archive and delete `a_one`", set()),
    ("decline to archive and delete `a_one`", set()),
    ("block attempts to rename and delete `a_one`", set()),
    ("add a guard against jobs that archive and delete `a_one`", set()),
    ("we considered three options, delete `a_one`, wrap it or keep it", set()),
    ("delete `a_one`, wrap it or keep it", set()),
    ("delete `a_one` or wrap it", set()),
    ("delete `a_one`?", set()),
    ("delete `a_one` (the copy in staging)", set()),
    ("delete `a_one`. Do this only after the audit", set()),
    ("delete `a_one`. This is not approved", set()),
    ("retire `a_one` as the entry point", set()),
    ("delete `a_one` because it is unused, but only after the audit", set()),
    ("delete `a_one` because it is unused once the audit ends", set()),
    ("delete `a_one` because it is unused - rejected", set()),
    ("delete `a_one` because it is unused\u2014vetoed", set()),
    ("delete `a_one` because it is unused: vetoed", set()),
    ("delete `a_one` in favour of `b_two` once it lands", set()),
    ("delete `a_one` because it is unused (the copy in staging)", set()),
    ("delete `a_one` and use `a_one` in staging", set()),
    ("delete `a_one` and add `a_one`", set()),
    ("delete `a_one` tests", set()),
    ("drop `a_one` in favour of `b_two` in staging only", set()),
    ("drop `a_one` in favour of the new client next year", set()),
    ("delete `a_one` because nothing calls it any more", {"a_one"}),
    ("delete `a_one` because nothing calls it in staging", set()),
    ("delete `a_one` since `b_two` works in staging", set()),
    ("delete the `pkg/one.py` module", {"pkg/one.py"}),
    ("delete the `pkg/one.py` function", set()),
])
def test_what_a_decision_orders_removed(text: str, expected: set[str]) -> None:
    assert decided_removals(text, _NAMED) == expected


# V9: a file name that is not UTF-8


def _odd_repo(tmp_path: Path, contract: dict, body: bytes = b"secretword\n") -> Path:
    """``feat`` adds ``docs/caf<E9>.txt``. Built in the index, as some file systems
    refuse the name."""
    repo = _repo(tmp_path, contract)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, check=True,
                          input=body, capture_output=True).stdout.strip()
    subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=repo, check=True,
                   input=b"100644 " + blob + b"\tdocs/caf\xe9.txt\0", capture_output=True)
    _git(repo, "commit", "-qm", "odd name")
    return repo


def test_a_non_utf8_name_in_the_tree_does_not_stop_the_run(tmp_path: Path) -> None:
    repo = _odd_repo(tmp_path, {"name": "x"})
    _git(repo, "branch", "-f", "main", "feat")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "unrelated")
    report = _run(repo)
    assert (report.findings, report.exit_code) == ((), 0)


def test_a_changed_non_utf8_name_is_still_checked(tmp_path: Path) -> None:
    repo = _odd_repo(tmp_path, {
        "forbidden_paths": ["docs/*.txt"], "one_way_paths": ["docs/*.txt"],
        "forbidden_vocabulary": {"docs/*.txt": ["secretword"]},
        "blocking_codes": ["CONTRACT_RULE_VIOLATION"]})
    report = _run(repo)
    assert _rows(report, "CONTRACT_RULE_VIOLATION") == [
        ("docs/caf%E9.txt", "forbidden_vocabulary:secretword"),
        ("docs/caf%E9.txt", "forbidden_paths:docs/*.txt")]
    assert report.exit_code == 1
    assert render_markdown(report).encode("utf-8")


@pytest.mark.parametrize("name", [
    b"docs/a\n\xe9.txt", b"docs/a.txt\n\xe9", b"docs/\xe9\n", b"docs/a\t\xe9.txt",
    b"docs/a b\xe9.txt"])
def test_an_odd_name_with_white_space_is_read(tmp_path: Path, name: bytes) -> None:
    """The harmless ``docs/a.txt`` must not answer for ``docs/a.txt<newline><E9>``.
    Written as tree objects: git on Windows refuses such names in the index."""
    repo = _repo(tmp_path, {
        "forbidden_vocabulary": {"**": ["secretword"]},
        "blocking_codes": ["CONTRACT_RULE_VIOLATION"]})

    def git(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(["git", *args], cwd=repo, input=data, check=True,
                              capture_output=True).stdout

    def entry(kind: bytes, sha: bytes, path: bytes) -> bytes:
        return kind + b" " + sha.strip() + b"\t" + path + b"\0"

    docs = b"".join(
        entry(b"100644 blob", git("hash-object", "-w", "--stdin", data=body), path)
        for path, body in ((name[len(b"docs/"):], b"secretword\n"),
                           (b"a.txt", b"harmless\n")))
    root = git("ls-tree", "-z", "HEAD")
    assert b"\tdocs\0" not in root
    root += entry(b"040000 tree", git("mktree", "-z", data=docs), b"docs")
    tree = git("mktree", "-z", data=root).decode("ascii").strip()
    _git(repo, "update-ref", "HEAD",
         _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "odd name"))
    report = _run(repo)
    assert [row for _, row in _rows(report, "CONTRACT_RULE_VIOLATION")] == [
        "forbidden_vocabulary:secretword"]
    assert report.exit_code == 1


def test_a_non_utf8_name_does_not_hide_the_file_it_reads_like(tmp_path: Path) -> None:
    """The harmless ``caf<E9>.txt`` must not answer for a real ``caf%E9.txt``."""
    repo = _odd_repo(tmp_path, {
        "forbidden_vocabulary": {"docs/**": ["secretword"]},
        "blocking_codes": ["CONTRACT_RULE_VIOLATION"]}, b"harmless\n")
    _write(repo, "docs/caf%E9.txt", "secretword\n")
    _git(repo, "add", "docs/caf%E9.txt")
    _git(repo, "commit", "-qm", "the file with the plain name")
    report = _run(repo)
    assert _rows(report, "CONTRACT_RULE_VIOLATION") == [
        ("docs/caf%E9.txt", "forbidden_vocabulary:secretword")]
    assert report.exit_code == 1


def test_two_odd_names_that_would_read_the_same_stop_the_run(tmp_path: Path) -> None:
    """A backslash reads as a slash, so one of the pair would go unread."""
    git = GitRepo(tmp_path)
    with pytest.raises(VerifyError, match="differ only in their slashes"):
        git._names(b"docs\\caf\xe9.txt\0docs/caf\xe9.txt\0")


@pytest.mark.parametrize("pattern", ["docs/caf%E9.txt", "docs/caf?.txt", "*.txt"])
def test_a_glob_matches_an_odd_name_as_it_is_shown(tmp_path: Path, pattern: str) -> None:
    report = _run(_odd_repo(tmp_path, {
        "forbidden_paths": [pattern], "blocking_codes": ["CONTRACT_RULE_VIOLATION"]}))
    assert _rows(report, "CONTRACT_RULE_VIOLATION") == [
        ("docs/caf%E9.txt", f"forbidden_paths:{pattern}")]


# V10: markdown around the SHA and the acknowledgement


def _acknowledged(tmp_path: Path, body: str, sha: str = ""):
    repo = _repo(tmp_path, {"one_way_paths": ["migrations/**"], "require_attestation_sha": True,
                            "blocking_codes": ["ATTESTATION_SHA_MISMATCH"]})
    _write(repo, "migrations/2.sql", "x\n")
    head = _commit(repo, "migrate")
    return _run(repo, pr_body=body.replace("SHA", sha or head))


@pytest.mark.parametrize("line", [
    "**verified-sha:** SHA", "**verified-sha**: SHA", "__verified-sha:__ SHA",
    "verified-sha: `SHA`", "**verified-sha:** `SHA`",
])
def test_markdown_around_the_attested_sha_is_read(tmp_path: Path, line: str) -> None:
    report = _acknowledged(tmp_path, f"**one-way-ack:** owner approved\n{line}\n")
    assert _rows(report, "ATTESTATION_SHA_MISMATCH") == []
    assert report.exit_code == 0


@pytest.mark.parametrize("line", [
    "**verified-sha:** SHA", "verified-sha: `SHA`", "**verified-sha:** `SHA`",
    "- **head-sha:** `SHA`", "_head-sha_: `SHA`"])
def test_a_wrong_sha_in_markdown_is_reported_as_that_sha(tmp_path: Path, line: str) -> None:
    report = _acknowledged(tmp_path, f"one-way-ack: owner approved\n{line}\n", sha="0" * 40)
    assert _rows(report, "ATTESTATION_SHA_MISMATCH") == [("pr-body", "0" * 40)]
    assert {"ATTESTATION_SHA_MISMATCH", "ONE_WAY_PATH_TOUCHED"} <= set(report.blocking)


@pytest.mark.parametrize("line", [
    "**one-way-ack:** todo", "one-way-ack: `tbd`", "**one-way-ack: none**"])
def test_a_placeholder_in_markdown_is_not_a_reason(tmp_path: Path, line: str) -> None:
    report = _acknowledged(tmp_path, f"{line}\nverified-sha: SHA\n")
    assert "ONE_WAY_PATH_TOUCHED" in report.blocking
    assert report.exit_code == 1


def test_the_waiver_sha_must_stay_on_its_line(tmp_path: Path) -> None:
    """Forward guard: the added emphasis does not let the label reach the next line."""
    report = _acknowledged(tmp_path, "one-way-ack: owner approved\n**verified-sha:**\nSHA\n")
    assert "ONE_WAY_PATH_TOUCHED" in report.blocking
