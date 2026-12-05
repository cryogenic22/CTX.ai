"""A committed ledger lock sidecar is not out-of-scope work.

Regression test for a false alarm found by the proof-plan catch test: an
honest checkpoint staged with ``git add -A`` commits ``.claude/ctx.ctxpack.lock``
beside the ledger, and verify reported CONTRACT_RULE_VIOLATION (blocking) on
every such PR. On the parent commit (3188d0a) two tests fail: the sidecar is
reported as outside allowed paths (and, under forbidden_paths, twice).
``test_other_files_beside_the_ledger_still_count`` is a regression pin: only
the sidecar is exempt, so it passes on the parent too.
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
    report = verify(spec, repo=repo, contract=_contract(tmp_path), ledger_dir=tmp_path / "none")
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
                    ledger_dir=tmp_path / "none")
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.notes"]


def test_forbidden_paths_still_cover_the_sidecar(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path)
    contract = _contract(tmp_path, forbidden_paths=[".claude/*.lock"])
    report = verify(spec, repo=repo, contract=contract, ledger_dir=tmp_path / "none")
    assert [row.location for row in report.findings
            if row.code == "CONTRACT_RULE_VIOLATION"] == [".claude/ctx.ctxpack.lock"]
