"""CITED_TEST_MISSING: a PR body names a test the head commit does not contain.

Forward guards for a check added after the proof-plan history replay. Three
of eleven labelled problem PRs named a test that was not in the merged tree
and none of thirty-nine clean PRs did; one of the three said the test was
replaced, so the rule (which reads that as a dismissal) fires on two of
eleven and none of thirty-nine, in-sample. On the parent commit (3188d0a)
the fires-tests fail: the code does not exist. The stays-quiet tests are
forward guards that bound the new check (polarity, fences, prose).

Review round 1 found the rule too weak to run by default: it false-fired on
3 of 5 honest bodies (a test promised in a follow-up, a moved test, a test
in another repository) and missed 6 of 6 seeded false claims (name only in
a code comment, no backticks, a claim on a line that says "Replaced"). It is
now opt-in through the contract's ``check_cited_tests``.
``test_off_by_default`` fails on ``d945591``.
"""

from __future__ import annotations

import json
from pathlib import Path

from ctxpack.agent.contract import FINDING_CODES
from ctxpack.agent.verify import cited_test_names, verify

from tests.test_verify import _commit, _init, _write


def _repo(tmp_path: Path, test_source: str = "") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "README.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "README.md", "head\n")
    if test_source:
        _write(repo, "tests/test_feature.py", test_source)
    head = _commit(repo, "Add feature")
    return repo, f"{base}..{head}"


def _opted(tmp_path: Path, **extra) -> Path:
    path = tmp_path / "contract.json"
    path.write_text(json.dumps({"name": "c", "check_cited_tests": True, **extra}),
                    encoding="utf-8")
    return path


def _codes(report) -> list[tuple[str, str]]:
    return [(row.code, row.evidence) for row in report.findings
            if row.code == "CITED_TEST_MISSING"]


def test_fires_when_cited_test_is_absent(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "def test_present_case():\n    assert True\n")
    body = "Adds `test_receipt_total_matches_lines`; 3 passed."
    report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == [("CITED_TEST_MISSING", "test_receipt_total_matches_lines")]
    assert report.exit_code == 0  # report-only unless a contract blocks it


def test_quiet_when_cited_test_exists(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "def test_present_case():\n    assert True\n")
    body = "New test `test_present_case` passes."
    report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == []


def test_removed_test_is_a_dismissal_not_a_claim(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    for body in ("Removed `test_flaky_retry` because it raced.",
                 "`test_old_name` was renamed.",
                 "Deleted the obsolete `test_legacy_path`."):
        report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
        assert _codes(report) == [], body


def test_node_id_in_pasted_output_counts(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "def test_present_case():\n    assert True\n")
    body = ("Run:\n```\ntests/test_feature.py::test_present_case PASSED\n"
            "tests/test_feature.py::test_ghost_case PASSED\n```\n")
    report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == [("CITED_TEST_MISSING", "test_ghost_case")]


def test_bare_names_in_fences_and_prose_are_not_read(tmp_path: Path) -> None:
    """Precision bound: only inline code and node ids are treated as citations."""
    repo, spec = _repo(tmp_path)
    body = "test_ghost_case passes in prose.\n```\ntest_other_ghost\n```\n"
    report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == []


def test_file_names_are_not_test_names(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    body = "Adds `tests/test_feature.py`, `test_feature.py` and `pytest -k test_feature`."
    report = verify(spec, repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == []


def test_qualified_and_called_forms_count() -> None:
    body = "`TestCart.test_total_rounds` and `TestCart::test_vat_split` and `test_bare()`"
    assert cited_test_names(body) == ["test_bare", "test_total_rounds", "test_vat_split"]


def test_names_are_sorted_unique_and_capped() -> None:
    body = " ".join(f"`test_case_{i:03d}`" for i in reversed(range(60)))
    names = cited_test_names(body + " `test_case_001`")
    assert names == sorted(names) and len(names) == 50 == len(set(names))


def test_contract_can_block_it(tmp_path: Path) -> None:
    assert "CITED_TEST_MISSING" in FINDING_CODES
    repo, spec = _repo(tmp_path)
    contract = _opted(tmp_path, blocking_codes=["CITED_TEST_MISSING"])
    report = verify(spec, repo=repo, pr_body="Adds `test_ghost_case`.",
                    contract=contract, ledger_dir=tmp_path / "none")
    assert report.exit_code == 1
    assert "CITED_TEST_MISSING" in report.blocking


def test_cited_module_counts_when_its_file_exists(tmp_path: Path) -> None:
    """Held-out false alarm on a real PR: the body cited a test module by
    its dotted name; the file existed but the name appeared in no file's
    text."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "README.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "tests/test_overlap_flags.py", "def test_shape():\n    assert True\n")
    head = _commit(repo, "Add tests")
    body = "Ran `tests.test_overlap_flags` and `test_overlap_flags`."
    report = verify(f"{base}..{head}", repo=repo, pr_body=body, ledger_dir=tmp_path / "none",
                    contract=_opted(tmp_path))
    assert _codes(report) == []


def test_off_by_default(tmp_path: Path) -> None:
    """No contract, or a contract without check_cited_tests: the check stays silent."""
    repo, spec = _repo(tmp_path)
    body = "Adds `test_receipt_total_matches_lines`; 3 passed."
    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"name": "c", "blocking_codes": ["CITED_TEST_MISSING"]}),
                     encoding="utf-8")
    for contract in (None, plain):
        report = verify(spec, repo=repo, pr_body=body, contract=contract,
                        ledger_dir=tmp_path / "none")
        assert _codes(report) == [], contract
        assert report.exit_code == 0
