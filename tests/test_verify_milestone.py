"""Opt-in milestone capture on ctxpack verify."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ctxpack.agent.contract import ContractError, TaskContract, load_contract
from ctxpack.agent.verify import verify

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_verify_reassert import _codes, _commit, _init, _repo, _write  # noqa: E402


def _milestone(on: bool, pattern: str = "") -> TaskContract:
    data: dict[str, object] = {"name": "milestone", "require_milestone_capture": on}
    if pattern:
        data["milestone_pattern"] = pattern
    return TaskContract.from_mapping(data)


def test_milestone_is_opt_in_and_blocks_when_enabled(tmp_path: Path) -> None:
    message = "Update the store\n\nMilestone: session-store\n"
    repo, spec = _repo(tmp_path, "value = 2\n", message)
    off = verify(
        spec, repo=repo, ledger_dir=tmp_path / "no-ledger", contract=_milestone(False))
    assert off.findings == ()
    assert off.exit_code == 0
    on = verify(
        spec, repo=repo, ledger_dir=tmp_path / "no-ledger", contract=_milestone(True))
    assert [row.code for row in on.findings] == ["MILESTONE_UNRECORDED"]
    assert on.exit_code == 1
    assert "MILESTONE_UNRECORDED" in on.blocking


def test_milestone_accepts_capture_and_ignores_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "src/app.py", "value = 1\n")
    _write(repo, "README.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "src/app.py", "value = 2\n")
    captured = _commit(
        repo, "Update\n\nMilestone: store\n\nDecision: use JSON cache now\n")
    ok = verify(
        f"{base}..{captured}", repo=repo, ledger_dir=tmp_path / "no-ledger",
        contract=_milestone(True))
    assert _codes(ok, "MILESTONE_UNRECORDED") == []
    _write(repo, "README.md", "notes\n")
    docs = _commit(repo, "Docs\n\nMilestone: notes\n")
    doc_report = verify(
        f"{captured}..{docs}", repo=repo, ledger_dir=tmp_path / "no-ledger",
        contract=_milestone(True))
    assert _codes(doc_report, "MILESTONE_UNRECORDED") == []


def test_milestone_custom_pattern_and_fenced_marker(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "value = 2\n", "Ship the store\n\nShip: session-store\n")
    custom = verify(
        spec, repo=repo, ledger_dir=tmp_path / "no-ledger",
        contract=_milestone(True, "(?im)^Ship:[ \\t]+\\S"))
    assert [row.code for row in custom.findings] == ["MILESTONE_UNRECORDED"]
    repo2, spec2 = _repo(
        tmp_path / "fenced", "value = 2\n",
        "Update\n\nMilestone: store\n\n```\nDecision: use JSON cache now\n```\n")
    fenced = verify(
        spec2, repo=repo2, ledger_dir=tmp_path / "no-ledger", contract=_milestone(True))
    assert [row.code for row in fenced.findings] == ["MILESTONE_UNRECORDED"]
    hidden = _repo(
        tmp_path / "hidden", "value = 2\n",
        "Update\n\n```\nMilestone: store\n```\n")
    quiet = verify(
        hidden[1], repo=hidden[0], ledger_dir=tmp_path / "no-ledger",
        contract=_milestone(True))
    assert quiet.findings == ()


def test_bad_milestone_pattern_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"milestone_pattern": "("}), encoding="utf-8")
    with pytest.raises(ContractError):
        load_contract(path)
