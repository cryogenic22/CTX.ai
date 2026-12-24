"""Rows that verify gave about the files ctxpack writes itself.

Each fixed case sits next to a guard: the same words where they are a real
re-assertion, or a decision that the ledger at the head does not hold. Tests
marked "Forward guard" or "Regression pin" already pass on the parent commit.
The others fail there.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ctxpack.agent.verify import render_json, verify
from tests.test_verify import _commit, _git, _init, _write
from tests.test_verify_false_blocks import (
    AFTER_ROW, LEDGER, _checkpoint, _killed, _real_ledger_repo, _rows, _superseded_repo,
)

OLD = "Decision: use `sqlite_cache` for session storage"
WAS = "  - was: use `sqlite_cache` for session storage\n"
SHIP = "Decision: ship on friday after the review"
NOT_YET = "marker is recorded in this pull request's ledger, not yet on the base"
NOWHERE = "marker is not recorded in the ledger"


def _verify(repo: Path, pr_body: str | None = None):
    return verify("main...feat", repo=repo, ci=True, pr_body=pr_body)


def _places(repo: Path) -> set[str]:
    return {place for place, _ in _rows(_verify(repo), "SUPERSEDED_REASSERTED")}


def _append(repo: Path, name: str, line: str) -> str:
    path = repo / name
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    _write(repo, name, text + line)
    return name


# The generated gists


def test_the_gists_of_a_new_session_do_not_reassert_what_was_replaced(tmp_path: Path) -> None:
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    added = _git(repo, "diff", "main...feat", "--", f"{LEDGER}/session-33333333-cccc-gist.md")
    assert "+" + WAS in added
    assert _places(repo) == set()


def test_the_waiting_gist_of_a_killed_checkpoint_is_read_the_same_way(tmp_path: Path) -> None:
    repo = _superseded_repo(tmp_path)
    _killed(repo, "44444444-dddd", "Decision: name the release after a river", AFTER_ROW)
    _commit(repo, "work and ledger")
    waiting = f"{LEDGER}/session-44444444-dddd-gist.md.pending"
    assert WAS in _git(repo, "show", f"feat:{waiting}")
    assert _places(repo) == set()


def test_the_project_gist_may_list_a_fact_that_is_on_the_base(tmp_path: Path) -> None:
    """The last session on the base joins the project gist only in the next one.

    Its text shares the word "nightly" with the choice that was replaced.
    """
    repo = _real_ledger_repo(tmp_path, {}, {"a.py": "1\n"},
                             "Decision: copy the nightly archive to tape")
    old = _fact_id(repo, "nightly archive")
    _checkpoint(repo, "22222222-bbbb", "Decision: copy each archive to object storage\n"
                f"Supersedes: {old} \u2014 tapes were lost\n\n"
                "Decision: run nightly checks on every branch")
    _commit(repo, "supersede")
    _git(repo, "checkout", "-qb", "feat")
    _checkpoint(repo, "33333333-cccc", SHIP)
    _commit(repo, "ledger")
    project = f"{LEDGER}/project-gist.md"
    assert "+- Decision: run nightly checks" in _git(repo, "diff", "main...feat", "--", project)
    assert _places(repo) == set()


def _fact_id(repo: Path, words: str) -> str:
    for path in sorted((repo / LEDGER).glob("session-*.ctx")):
        found = path.read_text(encoding="utf-8").partition(words)[2]
        if found:
            return found.partition("FACT-ID:")[2].split()[0]
    raise AssertionError(words)


@pytest.mark.parametrize("name", ["latest-gist.md", "project-gist.md",
                                  "session-33333333-cccc-gist.md"])
@pytest.mark.parametrize("line", [
    f"- {OLD}\n", WAS.rstrip("\n") + ", and that still holds\n", f"  - now: {OLD}\n"])
def test_a_line_the_ledger_does_not_render_is_still_read(
    tmp_path: Path, name: str, line: str,
) -> None:
    """Forward guard: a decision written into a generated gist by hand."""
    repo = _superseded_repo(tmp_path)
    edited = _append(repo, f"{LEDGER}/{name}", line)
    _commit(repo, "work and ledger")
    assert edited in _places(repo)


@pytest.mark.parametrize("name", [
    "latest-gist.md", "notes/session-x-gist.md", f"{LEDGER}/sub/project-gist.md",
    f"{LEDGER}/notes.md", f"{LEDGER}/my-gist.md"])
def test_a_file_that_only_has_such_a_name_is_still_read(tmp_path: Path, name: str) -> None:
    """Forward guard: only gists directly in the ledger directory are special."""
    repo = _superseded_repo(tmp_path)
    _append(repo, name, WAS)
    _commit(repo, "work and ledger")
    assert name in _places(repo)


def test_a_selected_ledger_directory_is_read_the_same_way(tmp_path: Path) -> None:
    """The rule follows ``--ledger-dir``."""
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    _git(repo, "checkout", "-q", "main")
    shutil.copytree(repo / LEDGER, repo / "memory")
    _commit(repo, "a second ledger")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "merge", "-q", "--no-edit", "main")
    shutil.copytree(repo / LEDGER, repo / "memory", dirs_exist_ok=True)
    _commit(repo, "a new session there too")
    assert "+" + WAS in _git(repo, "diff", "main...feat", "--", "memory")
    report = verify("main...feat", repo=repo, ledger_dir=repo / "memory")
    assert _rows(report, "SUPERSEDED_REASSERTED") == []


def test_a_session_that_decides_it_again_is_found_in_its_ctx_and_its_gists(
    tmp_path: Path,
) -> None:
    """Forward guard: the generated files of a real re-assertion."""
    repo = _superseded_repo(tmp_path)
    _checkpoint(repo, "44444444-dddd", OLD)
    _checkpoint(repo, "55555555-eeee", "Decision: name the release after a river")
    _commit(repo, "work and ledger")
    stem = f"{LEDGER}/session-44444444-dddd"
    assert {f"{stem}.ctx", f"{stem}-gist.md", f"{LEDGER}/project-gist.md"} <= _places(repo)


def test_a_fact_made_current_by_removing_rows_is_found_in_the_project_gist(
    tmp_path: Path,
) -> None:
    """Forward guard: no added text says so, except in the generated gist."""
    repo = _superseded_repo(tmp_path)
    shutil.rmtree(repo / LEDGER)
    _git(repo, "checkout", "main~1", "--", LEDGER)
    _checkpoint(repo, "33333333-cccc", SHIP)
    _commit(repo, "drop the session that replaced it")
    report = _verify(repo)
    assert {place for place, _ in _rows(report, "SUPERSEDED_REASSERTED")} == {
        f"{LEDGER}/project-gist.md"}
    assert _rows(report, "LEDGER_TAMPERED")


# A marker that the pull request's own ledger holds


def _markers(repo: Path, body: str) -> list[str]:
    return [row.message for row in _verify(repo, body).findings
            if row.code == "UNRECORDED_MARKER"]


@pytest.mark.parametrize(("banked", "stated"), [
    (SHIP, SHIP),
    ("Decision: use `river_name` for releases", "Decision: use `river_name` for releases"),
    ("**Decision:** freeze the api on monday", "- Decision: freeze the api on monday"),
    ("Constraint: never deploy without a review", "Constraint: never deploy without a review"),
    ("Rejected: a second queue because it lost jobs",
     "Rejected: a second queue because it lost jobs"),
])
def test_a_marker_in_the_ledger_at_head_is_named_as_such(
    tmp_path: Path, banked: str, stated: str,
) -> None:
    repo = _superseded_repo(tmp_path)
    _checkpoint(repo, "44444444-dddd", banked)
    _commit(repo, "work and ledger")
    label = stated.lstrip("- ").partition(":")[0]
    assert _markers(repo, stated + "\n") == [f"{label} {NOT_YET}"]
    report = verify("main...feat", repo=repo, ci=True, pr_body=stated + "\n",
                    block=["UNRECORDED_MARKER"])
    assert report.exit_code == 1  # a repository that blocks on the code keeps its block


def test_a_decision_with_inline_code_that_is_on_the_base_gets_no_row(tmp_path: Path) -> None:
    """It is not "not yet on the base", and it is recorded."""
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    assert _markers(repo, "Decision: use `redis_cache` for session storage\n") == []


@pytest.mark.parametrize("stated", [
    "Decision: ship on friday",  # part of the recorded sentence
    "Decision: ship on friday after the review without tests",
    "Constraint: ship on friday after the review",
    "Rejected: ship on friday after the review",
    "Decision: name the release after a river",
])
def test_a_marker_that_head_does_not_hold_is_not_vouched_for(
    tmp_path: Path, stated: str,
) -> None:
    """Regression pin: the message for these stays as it was."""
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    assert _markers(repo, stated + "\n") == [f"{stated.partition(':')[0]} {NOWHERE}"]


def test_a_decision_withdrawn_again_at_head_is_not_vouched_for(tmp_path: Path) -> None:
    """Regression pin. The ledger holds the text, but not as a current fact."""
    repo = _superseded_repo(tmp_path)
    _checkpoint(repo, "44444444-dddd", "Decision: ship on monday instead\n"
                f"Supersedes: {_fact_id(repo, 'ship on friday')} \u2014 the review is late")
    _commit(repo, "work and ledger")
    assert _markers(repo, SHIP + "\n") == [f"Decision {NOWHERE}"]


def test_a_supersedes_line_counts_when_head_records_the_replacement(tmp_path: Path) -> None:
    repo = _superseded_repo(tmp_path)
    old = _fact_id(repo, "ship on friday")
    line = f"Supersedes: {old} \u2014 the review is late"
    _commit(repo, "work and ledger")
    assert _markers(repo, line + "\n") == [f"Supersedes {NOWHERE}"]
    _checkpoint(repo, "44444444-dddd", f"Decision: ship on monday instead\n{line}")
    _commit(repo, "supersede")
    assert _markers(repo, line + "\n") == [f"Supersedes {NOT_YET}"]
    other = f"Supersedes: {'0' * 16} \u2014 see {old}"
    assert _markers(repo, other + "\n") == [f"Supersedes {NOWHERE}"]


def test_every_id_on_a_bold_supersedes_line_must_be_recorded(tmp_path: Path) -> None:
    repo = _superseded_repo(tmp_path)
    _checkpoint(repo, "55555555-eeee", "Decision: tag the release by hand")
    ship, tag = _fact_id(repo, "ship on friday"), _fact_id(repo, "tag the release")
    both = f"**Supersedes:** `{ship}`, {tag} - the review is late"
    _checkpoint(repo, "44444444-dddd", f"Decision: ship on monday instead\n{both}")
    _commit(repo, "supersede")
    assert _markers(repo, both + "\n") == [f"Supersedes {NOT_YET}"]
    assert _markers(repo, both.replace(tag, "0" * 16) + "\n") == [f"Supersedes {NOWHERE}"]


def test_a_head_ledger_that_cannot_be_read_vouches_for_nothing(tmp_path: Path) -> None:
    """Regression pin: the damage has its own row and verify does not crash."""
    repo = _superseded_repo(tmp_path)
    _write(repo, f"{LEDGER}/events.jsonl", "")
    (repo / LEDGER / "events.jsonl").write_bytes(b'{"event": "\xff"}\n')
    _commit(repo, "work and ledger")
    report = _verify(repo, SHIP + "\n")
    assert [row.message for row in report.findings if row.code == "UNRECORDED_MARKER"] == [
        f"Decision {NOWHERE}"]


def test_an_unreadable_base_is_not_said_to_lack_the_marker(tmp_path: Path) -> None:
    """The base may hold the fact, so the row says that it was not read."""
    repo = _superseded_repo(tmp_path)
    _commit(repo, "work and ledger")
    events = repo / LEDGER / "events.jsonl"
    good = events.read_bytes() if events.exists() else b""
    events.write_bytes(good + b'{"event": "\xff"}\n')
    _commit(repo, "damage")
    _git(repo, "branch", "-f", "main", "HEAD")
    events.write_bytes(good)
    _commit(repo, "repair")
    assert _markers(repo, SHIP + "\n") == [
        "Decision marker is recorded in this pull request's ledger, "
        "the base ledger could not be read"]


def test_a_repository_without_a_ledger_gets_the_same_report(tmp_path: Path) -> None:
    """Regression pin of the exact rows, with a gist that nobody generated."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _git(repo, "checkout", "-qb", "main")
    _write(repo, "a.py", "1\n")
    _commit(repo, "base")
    _git(repo, "checkout", "-qb", "feat")
    _write(repo, "latest-gist.md", WAS)
    _commit(repo, "work")
    report = json.loads(render_json(verify("main...feat", repo=repo, pr_body=SHIP + "\n")))
    assert report["findings"] == [{
        "code": "UNRECORDED_MARKER", "evidence": SHIP, "fact_id": None,
        "location": "pr-body", "message": f"Decision {NOWHERE}", "severity": "warning"}]
    assert report["exit_code"] == 0
