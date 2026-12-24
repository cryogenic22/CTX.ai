"""``ctxpack verify --report-only`` never fails on a finding and never hides one.

On the parent commit (e9c6bc2) the option and the notes do not exist, so
the tests fail there.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.verify import verify

from tests.test_verify import (
    CONSTRAINT, DECISION, ROOT, _commit, _git, _init, _ledger, _range_repo, _section, _write)


def _run(repo: Path, spec: str, *args: str):
    return subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "verify", "--range", spec, *args],
        cwd=repo, capture_output=True, check=False)


@pytest.fixture(autouse=True)
def _import_path(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))


def _facts(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ledger(path, [_section("ENTITY-CONSTRAINT-C0FFEE00", [
        ("CONSTRAINT", CONSTRAINT), ("FACT-ID", "c0ffee0000000001"),
        ("BASIS", "marker_stated"), ("STATUS", "current"), ("TURN", "1"),
        ("SRC", "session:aaaaaaaa#turn1")])])
    return path


def _conflict(tmp_path: Path) -> tuple[Path, str, list[str]]:
    """One blocking finding (the conflict) and one that does not block."""
    repo, spec = _range_repo(tmp_path, DECISION)
    ledger = _facts(tmp_path / "ledger")
    return repo, spec, ["--ledger-dir", str(ledger), "--block", "CONSTRAINT_CONFLICT"]


def test_json_carries_both_verdicts(tmp_path: Path) -> None:
    repo, spec, args = _conflict(tmp_path)
    gate = _run(repo, spec, *args)
    shown = _run(repo, spec, *args, "--report-only")
    assert (gate.returncode, shown.returncode) == (1, 0), shown.stderr
    real, report = json.loads(gate.stdout), json.loads(shown.stdout)
    assert (real["exit_code"], report["exit_code"]) == (1, 0)
    assert report["report_only"] == {
        "real_exit_code": 1, "reported_exit_code": 0, "would_block": 1}
    marks = {row["code"]: row.pop("would_block") for row in report["findings"]}
    assert marks == {"CONSTRAINT_CONFLICT": True, "UNRECORDED_MARKER": False}
    assert report["findings"] == real["findings"]
    assert report["blocking"] == real["blocking"]
    assert "coverage" in report


def test_markdown_marks_and_counts_blockers(tmp_path: Path) -> None:
    repo, spec, args = _conflict(tmp_path)
    proc = _run(repo, spec, *args, "--report-only", "--format", "md")
    assert proc.returncode == 0, proc.stderr
    text = proc.stdout.decode("utf-8")
    assert text.startswith(f"# ctxpack verify {spec}\n\nReport only: 1 of 2 findings would "
                           "block. Exit code 0 reported, 1 without --report-only.\n\n")
    assert "- CONSTRAINT_CONFLICT [warning, WOULD BLOCK] " in text
    assert "- UNRECORDED_MARKER [warning] " in text
    assert text.count("WOULD BLOCK") == 1
    assert "\nexit_code: 0\n" in text


def test_nothing_blocking_reports_zero(tmp_path: Path) -> None:
    repo, spec, args = _conflict(tmp_path)
    report = json.loads(_run(repo, spec, *args[:2], "--report-only").stdout)
    assert report["report_only"] == {
        "real_exit_code": 0, "reported_exit_code": 0, "would_block": 0}
    assert not any(row["would_block"] for row in report["findings"])


def test_blockers_past_the_cap_are_counted(tmp_path: Path) -> None:
    """Both blockers count although only the first finding is listed."""
    from ctxpack.agent.verify_report_only import render

    repo, spec = _range_repo(tmp_path, DECISION)
    report = verify(spec, repo=repo, ledger_dir=_facts(tmp_path / "ledger"),
                    block=["CONSTRAINT_CONFLICT", "UNRECORDED_MARKER"], max_findings=1,
                    coverage=True)
    assert [row.code for row in report.findings] == ["CONSTRAINT_CONFLICT"]
    assert [row.code for row in report.blockers] == ["CONSTRAINT_CONFLICT", "UNRECORDED_MARKER"]
    assert (report.dropped, report.exit_code) == (1, 1)
    assert json.loads(render(report, [], "json"))["report_only"]["would_block"] == 2
    assert "Report only: 2 of 2 findings would block." in render(report, [], "md")


def test_a_dropped_blocker_still_blocks(tmp_path: Path) -> None:
    """The only blocker sorts after the cap; the exit code still sees it."""
    repo, spec = _range_repo(tmp_path, DECISION)
    report = verify(spec, repo=repo, ledger_dir=_facts(tmp_path / "ledger"),
                    block=["UNRECORDED_MARKER"], max_findings=1)
    assert [row.code for row in report.findings] == ["CONSTRAINT_CONFLICT"]
    assert [row.code for row in report.blockers] == ["UNRECORDED_MARKER"]
    assert report.exit_code == 1


def test_acknowledged_row_is_not_marked(tmp_path: Path) -> None:
    """A waived path stays unmarked when an unwaivable one blocks beside it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, ".ctx/contract.json", '{"name": "c", "one_way_paths": ["migrations/**"]}')
    base = _commit(repo, "base")
    _write(repo, ".ctx/plan.md", "plan\n")
    _write(repo, "migrations/1.sql", "select 1;\n")
    head = _commit(repo, "change")
    body = tmp_path / "body.md"
    body.write_text(f"one-way-ack: additive table\nverified-sha: {head}\n", encoding="utf-8")
    report = json.loads(_run(
        repo, f"{base}..{head}", "--report-only", "--contract", ".ctx/contract.json",
        "--pr-body", str(body)).stdout)
    assert {row["location"]: row["would_block"] for row in report["findings"]} == {
        ".ctx/plan.md": True, "migrations/1.sql": False}
    assert report["report_only"]["real_exit_code"] == 1


@pytest.mark.parametrize("args", [
    ["--range", "HEAD"],
    ["--range", "no-such-ref..HEAD"],
    ["--range", "HEAD~1..HEAD", "--contract", "bad.json"],
    ["--range", "HEAD~1..HEAD", "--contract", "absent.json"],
    ["--range", "HEAD~1..HEAD", "--block", "NOT_A_CODE"],
    ["--range", "HEAD~1..HEAD", "--pr-body", "absent.md"],
    ["--range", "HEAD~1..HEAD", "--ci", "--local-uncommitted"],
    ["--range", "HEAD~1..HEAD", "--format", "xml"],
], ids=["not-a-range", "missing-base", "invalid-contract", "absent-contract",
        "unknown-code", "absent-body", "bad-flags", "bad-format"])
def test_a_check_that_did_not_run_exits_2(tmp_path: Path, args: list[str]) -> None:
    """The same arguments without the option exit 2 as well."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "bad.json", '{"name": "c", "no_such_field": 1}')
    _commit(repo, "base")
    _write(repo, "README.md", "head\n")
    _commit(repo, "head")
    # The control run proves the option itself is accepted.
    assert _run(repo, "HEAD~1..HEAD", "--report-only").returncode == 0
    for extra in ([], ["--report-only"]):
        proc = _run(repo, args[1], *args[2:], *extra)
        assert proc.returncode == 2, (extra, proc.stdout, proc.stderr)
        assert proc.stdout == b""


NO_CONTRACT = "no contract selected; no contract rule was checked"
NO_LEDGER = ("no ledger facts were read from the base commit or the selected directory, "
             "so no check against ledger facts ran; commit the ledger the hooks write")


def test_absent_ledger_and_contract_are_named(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    report = json.loads(_run(repo, spec, "--report-only").stdout)
    assert report["findings"] == []
    assert report["notes"] == [{"check": "contract", "message": NO_CONTRACT},
                               {"check": "ledger", "message": NO_LEDGER}]
    text = _run(repo, spec, "--report-only", "--format", "md").stdout.decode("utf-8")
    assert f"\nnote: {NO_CONTRACT}\nnote: {NO_LEDGER}\n" in text


def test_plain_run_names_gaps_on_stderr_only(tmp_path: Path) -> None:
    """Report bytes and exit code are unchanged; only stderr gains the notes."""
    repo, spec = _range_repo(tmp_path, "Update readme")
    proc = _run(repo, spec)
    assert proc.returncode == 0
    assert proc.stderr.decode("utf-8").splitlines() == [
        f"ctxpack verify: note: {NO_CONTRACT}", f"ctxpack verify: note: {NO_LEDGER}"]
    assert sorted(json.loads(proc.stdout)) == [
        "base", "blocking", "contract", "dropped", "exit_code", "findings", "head", "range"]


@pytest.mark.parametrize("ci", [[], ["--ci"]], ids=["plain", "ci"])
def test_committed_ledger_without_facts_is_named(tmp_path: Path, ci: list[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, ".claude/ctx/.gitkeep", "")
    base = _commit(repo, "base")
    _write(repo, "README.md", "head\n")
    head = _commit(repo, "head")
    proc = _run(repo, f"{base}..{head}", "--report-only", *ci)
    assert proc.returncode == 0, proc.stderr
    assert {"check": "ledger", "message": NO_LEDGER} in json.loads(proc.stdout)["notes"]


@pytest.mark.parametrize("case", ["first-ledger-in-change", "not-committed", "mistyped"])
def test_ledger_note_does_not_blame_the_hooks(tmp_path: Path, case: str) -> None:
    """Facts exist here, but not where verify reads, so the note only says that."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, ".claude/ctx/.gitkeep", "")
    base = _commit(repo, "base")
    ledger = _facts(tmp_path / "ledger")
    if case == "first-ledger-in-change":
        shutil.copytree(ledger, repo / ".claude" / "ctx", dirs_exist_ok=True)
    _write(repo, "README.md", "head\n")
    head = _commit(repo, "head")
    args: list[str] = []
    if case == "not-committed":
        shutil.copytree(ledger, repo / ".claude" / "ctx", dirs_exist_ok=True)
        args = ["--ledger-dir", ".claude/ctx"]
    elif case == "mistyped":
        args = ["--ledger-dir", str(tmp_path / "ledgr")]
    proc = _run(repo, f"{base}..{head}", "--report-only", *args)
    assert proc.returncode == 0, proc.stderr
    assert {"check": "ledger", "message": NO_LEDGER} in json.loads(proc.stdout)["notes"]
    assert b"recorded nothing" not in proc.stdout


def test_contract_and_facts_leave_no_notes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, ".ctx/contract.json", '{"name": "c"}')
    _facts(repo / ".claude" / "ctx")
    base = _commit(repo, "base")
    _write(repo, "README.md", "head\n")
    head = _commit(repo, "head")
    args = ["--contract", ".ctx/contract.json"]
    assert json.loads(_run(repo, f"{base}..{head}", "--report-only", *args).stdout)["notes"] == []
    assert _run(repo, f"{base}..{head}", *args).stderr == b""


def test_contract_added_by_the_change_is_named(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "README.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, ".ctx/contract.json", '{"name": "c"}')
    head = _commit(repo, "add contract")
    report = json.loads(_run(repo, f"{base}..{head}", "--report-only",
                             "--contract", ".ctx/contract.json").stdout)
    assert report["notes"][0]["message"] == (
        "contract is absent at the base commit; no contract rule was checked")


def test_ci_gap_findings_are_not_repeated_as_notes(tmp_path: Path) -> None:
    repo, spec = _range_repo(tmp_path, "Update readme")
    args = ["--ci", "--contract", ".ctx/contract.json"]
    assert _run(repo, spec, *args).returncode == 1
    proc = _run(repo, spec, *args, "--report-only")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["notes"] == []
    assert {row["code"]: row["would_block"] for row in report["findings"]} == {
        "CONTRACT_MISSING_AT_BASE": True, "LEDGER_UNAVAILABLE": True}
    assert report["report_only"]["real_exit_code"] == 1


def test_findings_log_keeps_the_real_blocking_state(tmp_path: Path) -> None:
    repo, spec, args = _conflict(tmp_path)
    log = tmp_path / "log.jsonl"
    proc = _run(repo, spec, *args, "--report-only", "--findings-log", str(log))
    assert proc.returncode == 0, proc.stderr
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert {row["code"]: row["blocking"] for row in rows} == {
        "CONSTRAINT_CONFLICT": True, "UNRECORDED_MARKER": False}
    assert {row["severity"] for row in rows} == {"warning"}


def test_docs_show_a_working_report_only_command_first(tmp_path: Path) -> None:
    """The first command in the guide runs as written on a repository without CTX."""
    text = (ROOT / "docs" / "verify-ci.md").read_text(encoding="utf-8")
    first = re.search(r"```(?:bash|yaml)\n(.*?)```", text, re.S).group(1).split()
    assert first[:3] == ["ctxpack", "verify", "--report-only"]
    repo, _ = _range_repo(tmp_path, "Update readme")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    proc = subprocess.run([sys.executable, "-m", "ctxpack.cli.main", *first[1:]],
                          cwd=repo, capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert b"Report only: 0 of 0 findings would block." in proc.stdout
