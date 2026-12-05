"""A committed ledger lock sidecar is not out-of-scope work.

Regression tests for a false alarm found by the proof-plan catch test: an
honest checkpoint staged with ``git add -A`` commits ``.claude/ctx.ctxpack.lock``
beside the ledger, and verify reported CONTRACT_RULE_VIOLATION (blocking) on
every such PR. Only the selected ledger's own sidecar is exempt, and only
from ``allowed_paths``.

On ``3188d0a`` (no exemption) four tests fail: the sidecar, forbidden-path,
stray-lock and custom-ledger tests, because the ledger's own sidecar is
reported (twice under ``forbidden_paths``). On ``d945591`` (any
``*.ctxpack.lock`` exempt) three fail: the stray-lock, custom-ledger and
external-ledger tests. ``test_other_files_beside_the_ledger_still_count`` is
a regression pin on both.
"""

from __future__ import annotations

import json
from pathlib import Path

from ctxpack.agent.verify import verify

from tests.test_verify import _commit, _init, _write


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "docs/a.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "docs/a.md", "head\n")
    _write(repo, ".claude/ctx.ctxpack.lock", "")
    head = _commit(repo, "Docs update")
    return repo, f"{base}..{head}"


def _contract(tmp_path: Path, **extra) -> Path:
    path = tmp_path / "contract.json"
    path.write_text(json.dumps({"name": "c", "allowed_paths": ["docs/**", ".claude/ctx/**"],
                                **extra}), encoding="utf-8")
    return path


def test_sidecar_is_not_outside_allowed_paths(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    report = verify(spec, repo=repo, contract=_contract(tmp_path), ledger_dir=None)
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == []


def test_other_files_beside_the_ledger_still_count(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "docs/a.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, ".claude/ctx.notes", "x\n")
    head = _commit(repo, "Sneak a file")
    report = verify(f"{base}..{head}", repo=repo, contract=_contract(tmp_path),
                    ledger_dir=None)
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.notes"]


def test_forbidden_paths_still_cover_the_sidecar(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    contract = _contract(tmp_path, forbidden_paths=[".claude/*.lock"])
    report = verify(spec, repo=repo, contract=contract, ledger_dir=None)
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.ctxpack.lock"]


def test_stray_lock_file_elsewhere_is_still_flagged(tmp_path: Path) -> None:
    """Reviewer case: a file named like a sidecar is not exempt by its suffix."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "docs/a.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "secrets/x.ctxpack.lock", "token\n")
    _write(repo, ".claude/ctx.ctxpack.lock", "")
    head = _commit(repo, "Docs update")
    report = verify(f"{base}..{head}", repo=repo, contract=_contract(tmp_path), ledger_dir=None)
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == ["secrets/x.ctxpack.lock"]


def test_custom_ledger_exempts_only_its_own_sidecar(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "docs/a.md", "base\n")
    base = _commit(repo, "base")
    _write(repo, "memory/ledger.ctxpack.lock", "")
    _write(repo, ".claude/ctx.ctxpack.lock", "")
    head = _commit(repo, "Docs update")
    report = verify(f"{base}..{head}", repo=repo, contract=_contract(tmp_path),
                    ledger_dir=repo / "memory" / "ledger")
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.ctxpack.lock"]


def test_external_ledger_exempts_nothing_in_the_repo(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    report = verify(spec, repo=repo, contract=_contract(tmp_path), ledger_dir=tmp_path / "none")
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.ctxpack.lock"]
