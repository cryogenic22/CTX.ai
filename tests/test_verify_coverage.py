"""Verify can report what it checked, so an empty check is not read as a clean one.

Forward guards for the opt-in coverage section (``--coverage``). Each test feeds
an input that is absent or present and requires the matching row to say so. On
the parent commit (3188d0a) these fail: there is no ``coverage`` option.

``test_default_report_has_no_coverage`` is a regression pin: without the option
the report keeps its earlier keys, so the existing byte pins still hold.

Round-2 forward guards (reviewer finding: rows said "ran" when only a PR
body existed): a row says ``ran`` only when its input exists or a contract
makes the input's absence a finding. On ``d945591`` the attestation,
claims, cited-tests, stale-identifier and milestone cases below fail.
"""

from __future__ import annotations

import json
from pathlib import Path

from ctxpack.agent.contract import load_contract
from ctxpack.agent.verify import render_json, render_markdown, verify as _verify
from ctxpack.agent.verify_coverage import check_coverage

from tests.test_verify import CONSTRAINT, DECISION, _ledger, _range_repo, _section


def verify(*args, **kwargs):
    return _verify(*args, coverage=True, **kwargs)


def _rows(report) -> dict[str, dict]:
    return {row["check"]: row for row in report.to_dict()["coverage"]}


def _constraint_ledger(path: Path) -> None:
    _ledger(path, [
        _section("ENTITY-CONSTRAINT-C0FFEE00", [
            ("CONSTRAINT", CONSTRAINT),
            ("FACT-ID", "c0ffee0000000001"),
            ("BASIS", "marker_stated"),
            ("STATUS", "current"),
            ("TURN", "1"),
            ("SRC", "session:aaaaaaaa#turn1"),
        ]),
    ])


def test_missing_ledger_skips_every_ledger_check(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    report = verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger")
    assert report.findings == ()
    rows = _rows(report)
    for check in ("ledger", "constraint_conflict", "stale_identifier",
                  "superseded_facts", "scoped_paths"):
        assert rows[check]["status"] == "skipped", check
        assert rows[check]["detail"] == "ledger has no facts", check
    assert report.to_dict()["coverage_summary"]["ran"] == 0


def test_ledger_facts_make_ledger_checks_run(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, DECISION)
    ledger = tmp_path / "ledger"
    _constraint_ledger(ledger)
    report = verify(spec, repo=repo, ledger_dir=ledger)
    rows = _rows(report)
    assert rows["ledger"]["status"] == "ran"
    # The constraint names no file or code identifier, so nothing can go stale.
    assert rows["stale_identifier"]["status"] == "skipped"
    assert rows["stale_identifier"]["detail"] == "live facts name no identifiers"
    assert rows["constraint_conflict"]["status"] == "ran"
    assert rows["recorded_markers"]["status"] == "ran"
    assert "CONSTRAINT_CONFLICT" in {row.code for row in report.findings}


def test_constraint_conflict_skipped_without_decision_lines(tmp_path: Path) -> None:
    """A constraint is live but nothing was marked: the conflict check cannot fire."""
    repo, spec = _range_repo(tmp_path, "Enable the bypass flag quietly")
    ledger = tmp_path / "ledger"
    _constraint_ledger(ledger)
    report = verify(spec, repo=repo, ledger_dir=ledger)
    rows = _rows(report)
    assert rows["constraint_conflict"]["status"] == "skipped"
    assert rows["constraint_conflict"]["detail"] == "no Decision lines in commits or PR body"
    assert rows["recorded_markers"]["status"] == "skipped"


def test_stale_identifier_runs_when_a_live_fact_names_one(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    ledger = tmp_path / "ledger"
    _ledger(ledger, [
        _section("ENTITY-DECISION-0BADF00D", [
            ("DECISION", "Decision: keep totals in `src/billing/totals.py`"),
            ("FACT-ID", "0badf00d00000001"),
            ("BASIS", "marker_stated"),
            ("STATUS", "current"),
            ("TURN", "1"),
            ("SRC", "session:aaaaaaaa#turn1"),
        ]),
    ])
    rows = _rows(verify(spec, repo=repo, ledger_dir=ledger))
    assert rows["stale_identifier"]["status"] == "ran"
    assert rows["stale_identifier"]["detail"] == "1 identifiers named by 1 live facts"


def test_attestation_skipped_without_a_sha_line(tmp_path: Path) -> None:
    """Reviewer case: a body with no verified-sha line must not say the SHA check ran."""
    repo, spec = _range_repo(tmp_path, "Update readme")
    report = verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                    pr_body="Updates the readme. Tests: 3 passed")
    rows = _rows(report)
    assert rows["attestation_sha"] == {
        "check": "attestation_sha", "codes": ["ATTESTATION_SHA_MISMATCH"],
        "detail": "no verified-sha or other SHA line in PR body", "status": "skipped"}
    stated = _rows(verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                          pr_body="verified-sha: 0123abc\n"))
    assert stated["attestation_sha"]["status"] == "ran"
    assert stated["attestation_sha"]["detail"] == "1 stated SHAs compared to the change"


def test_required_but_absent_input_counts_as_ran(tmp_path: Path) -> None:
    """When the contract requires a line, its absence is a finding, so the check ran."""
    repo, spec = _range_repo(tmp_path, "Update readme")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "name": "c", "require_attestation_sha": True, "require_test_evidence": True,
    }), encoding="utf-8")
    report = verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                    contract=load_contract(contract), pr_body="Updates the readme.")
    rows = _rows(report)
    assert rows["attestation_sha"]["status"] == "ran"
    assert rows["attestation_sha"]["detail"] == (
        "contract requires a SHA line; none found, reported missing")
    assert "ATTESTATION_SHA_MISMATCH" in {row.code for row in report.findings}
    assert rows["test_claims"]["status"] == "ran"


def test_body_inputs_skip_with_reasons(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "name": "c", "check_cited_tests": True, "require_milestone_capture": True,
    }), encoding="utf-8")
    rows = _rows(verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                        contract=load_contract(contract), pr_body="Updates the readme."))
    assert rows["test_claims"]["detail"] == "no test claim or not-run note in PR body"
    assert rows["test_claims"]["status"] == "skipped"
    assert rows["cited_tests"]["detail"] == "PR body cites no test names"
    assert rows["milestone_capture"]["detail"] == "no commit matches the milestone pattern"
    assert all(rows[c]["status"] == "skipped" for c in ("cited_tests", "milestone_capture"))
    off = _rows(verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                       pr_body="Adds `test_ghost_case`."))
    assert off["cited_tests"]["detail"] == "no contract selected"


def test_contract_rows_follow_the_contract(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "name": "c", "allowed_paths": ["README.md"], "one_way_paths": ["migrations/**"],
        "require_test_evidence": True,
    }), encoding="utf-8")
    report = verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
                    contract=load_contract(contract), pr_body="Tests: 3 passed")
    rows = _rows(report)
    assert rows["path_rules"]["status"] == "ran"
    assert rows["one_way_paths"]["status"] == "ran"
    assert rows["test_claims"]["detail"].endswith("(evidence required)")
    assert rows["flag_rules"] == {
        "check": "flag_rules", "codes": ["CONTRACT_RULE_VIOLATION"],
        "detail": "contract sets no flag-off invariants", "status": "skipped"}
    assert rows["milestone_capture"]["status"] == "skipped"
    assert rows["ci_evidence"]["detail"] == "not in --ci mode"


def test_no_contract_and_no_body(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    report = verify(spec, repo=repo, ledger_dir=tmp_path / "no-ledger")
    rows = _rows(report)
    assert rows["path_rules"]["detail"] == "no contract selected"
    assert rows["test_claims"] == {
        "check": "test_claims", "codes": ["UNVERIFIED_CLAIM"],
        "detail": "no PR body", "status": "skipped"}


def test_coverage_is_deterministic_and_rendered(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, DECISION)
    ledger = tmp_path / "ledger"
    _constraint_ledger(ledger)
    first = render_json(verify(spec, repo=repo, ledger_dir=ledger))
    second = render_json(verify(spec, repo=repo, ledger_dir=ledger))
    assert first == second
    parsed = json.loads(first)
    assert [row["check"] for row in parsed["coverage"]] == sorted(
        row["check"] for row in parsed["coverage"])
    assert parsed["coverage_summary"]["total"] == len(parsed["coverage"]) == 18
    md = render_markdown(verify(spec, repo=repo, ledger_dir=ledger))
    assert "## What was checked" in md
    assert "checks_ran: " in md
    assert "- constraint_conflict: ran" in md


def test_check_coverage_counts_retired_facts() -> None:
    class Fact:
        def __init__(self, kind, live, superseded=False, retracted=False, paths=""):
            self.kind, self.live, self.superseded = kind, live, superseded
            self.retracted, self.paths = retracted, paths

    rows = {row.check: row for row in check_coverage(
        facts=[Fact("DECISION", False, superseded=True), Fact("DECISION", True, paths="src/**")],
        problem="", marker_kinds=[], contract=None, pr_body=None, ci=False,
        committed_ledger=False, implicit_governance=False)}
    assert rows["superseded_facts"].status == "ran"
    assert rows["superseded_facts"].detail == "1 superseded or retracted facts"
    assert rows["scoped_paths"].status == "ran"
    assert rows["ledger_integrity"].status == "skipped"
    unreadable = {row.check: row for row in check_coverage(
        facts=[], problem="unreadable", marker_kinds=[], contract=None, pr_body=None,
        ci=True, committed_ledger=True, implicit_governance=False)}
    assert unreadable["ledger"].detail == "ledger unreadable"
    assert unreadable["ci_evidence"].detail == "no contract selected"


def test_default_report_has_no_coverage(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, DECISION)
    ledger = tmp_path / "ledger"
    _constraint_ledger(ledger)
    report = _verify(spec, repo=repo, ledger_dir=ledger)
    assert report.coverage == ()
    parsed = report.to_dict()
    assert "coverage" not in parsed and "coverage_summary" not in parsed
    md = render_markdown(report)
    assert "What was checked" not in md and "checks_ran" not in md


def test_cli_coverage_flag(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo, spec = _range_repo(tmp_path, "Update readme")
    base = [sys.executable, "-m", "ctxpack.cli.main", "verify", "--repo", str(repo),
            "--range", spec, "--ledger-dir", str(tmp_path / "no-ledger")]
    plain = subprocess.run(base, capture_output=True, check=False)
    flagged = subprocess.run(base + ["--coverage"], capture_output=True, check=False)
    assert plain.returncode == flagged.returncode == 0, (plain.stderr, flagged.stderr)
    assert "coverage" not in json.loads(plain.stdout)
    assert json.loads(flagged.stdout)["coverage_summary"]["total"] == 18
