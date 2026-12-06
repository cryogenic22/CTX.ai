"""Item 5: labels for acknowledged one-way changes and stale attestations.

Both labels change what a reader sees, not what blocks. An acknowledged
one-way row is labelled ``acknowledged`` only when the existing waiver
already removes its block. A stale attestation keeps its code, its
severity, and its block; its message says ``stale, recheck``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from ctxpack.agent.verify import render_json, render_markdown, verify

STALE_MESSAGE = "attestation SHA names an earlier commit on this branch; stale, recheck"
PLAIN_MESSAGE = "attestation SHA does not match head"


def _git(root: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Ctx Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Ctx Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_AUTHOR_DATE": "2026-01-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-15T00:00:00Z",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    proc = subprocess.run(
        ["git", "-C", str(root), *args], env=env, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout.decode("utf-8").strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")
    return root


def _contract(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _rows(report, code: str):
    return [row for row in report.findings if row.code == code]


def _migration_range(tmp_path: Path) -> tuple[Path, str, str, str]:
    """A range with two commits that both touch a one-way path."""
    root = _repo(tmp_path)
    _write(root, "README.md", "base\n")
    base = _commit(root, "base")
    _write(root, "migrations/001_init.sql", "create table t(id int);\n")
    first = _commit(root, "add migration")
    _write(root, "migrations/001_init.sql", "create table t(id int, name text);\n")
    head = _commit(root, "widen migration")
    return root, base, first, head


def _one_way(tmp_path: Path, **extra) -> Path:
    return _contract(tmp_path / "one-way.json", {
        "name": "one-way", "one_way_paths": ["migrations/**"], **extra})


def test_acknowledged_one_way_row_reads_acknowledged(tmp_path: Path) -> None:
    """Fix: a waived one-way row is labelled, in the report and both renderings."""
    root, base, _first, head = _migration_range(tmp_path)
    report = verify(
        f"{base}..{head}", repo=root, contract=_one_way(tmp_path),
        ledger_dir=tmp_path / "no-ledger", pr_body_label="pr_body.md",
        pr_body=f"one-way-ack: migration reviewed by the owner\nverified-sha: {head[:9]}\n")
    rows = _rows(report, "ONE_WAY_PATH_TOUCHED")
    assert [(row.location, row.severity) for row in rows] == [
        ("migrations/001_init.sql", "acknowledged")]
    assert report.exit_code == 0
    assert "ONE_WAY_PATH_TOUCHED" not in report.blocking
    parsed = json.loads(render_json(report))
    assert [item["severity"] for item in parsed["findings"]
            if item["code"] == "ONE_WAY_PATH_TOUCHED"] == ["acknowledged"]
    assert ("- ONE_WAY_PATH_TOUCHED [acknowledged] migrations/001_init.sql fact -"
            in render_markdown(report).splitlines())


def test_acknowledged_label_holds_when_the_contract_lists_the_code(tmp_path: Path) -> None:
    """Fix: a contract that lists the code is waived the same way, so it is labelled."""
    root, base, _first, head = _migration_range(tmp_path)
    report = verify(
        f"{base}..{head}", repo=root,
        contract=_one_way(tmp_path, blocking_codes=["ONE_WAY_PATH_TOUCHED"]),
        ledger_dir=tmp_path / "no-ledger", pr_body_label="pr_body.md",
        pr_body=f"one-way-ack: owner signed the migration\nVerified-SHA: {head}\n")
    assert [row.severity for row in _rows(report, "ONE_WAY_PATH_TOUCHED")] == [
        "acknowledged"]
    assert report.exit_code == 0


def test_unacknowledged_one_way_row_still_errors(tmp_path: Path) -> None:
    """Regression pin: every body that does not waive the block keeps an error row.

    These pass on the parent commit and must keep passing: the label may
    only follow the waiver, never replace it.
    """
    root, base, first, head = _migration_range(tmp_path)
    spec = f"{base}..{head}"
    contract = _one_way(tmp_path)
    bodies = {
        "no body": None,
        "no acknowledgement": "nothing to say\n",
        "placeholder reason": f"one-way-ack: TODO\nverified-sha: {head}\n",
        "reason on the next line": f"one-way-ack:\nverified-sha: {head}\n",
        "no sha": "one-way-ack: migration reviewed by the owner\n",
        "earlier commit": (
            "one-way-ack: migration reviewed by the owner\n"
            f"verified-sha: {first}\n"),
        "fenced": (
            "```\none-way-ack: migration reviewed by the owner\n"
            f"verified-sha: {head}\n```\n"),
    }
    for name, body in bodies.items():
        report = verify(
            spec, repo=root, contract=contract, ledger_dir=tmp_path / "no-ledger",
            pr_body=body, pr_body_label="pr_body.md")
        rows = _rows(report, "ONE_WAY_PATH_TOUCHED")
        assert [row.severity for row in rows] == ["error"], name
        assert report.exit_code == 1, name
        assert "ONE_WAY_PATH_TOUCHED" in report.blocking, name
        assert "[acknowledged]" not in render_markdown(report), name


def test_acknowledgement_does_not_relabel_governance_paths(tmp_path: Path) -> None:
    """Fix: an acknowledged declared path is labelled; the contract file it rides with is not.

    ``one-way-ack`` never waives a change to the contract itself, so that
    row stays an error and the range still blocks.
    """
    root = _repo(tmp_path)
    _write(root, ".ctx/contract.json", json.dumps({
        "name": "governed", "one_way_paths": ["migrations/**"]}) + "\n")
    base = _commit(root, "base")
    _write(root, "migrations/001_init.sql", "create table t(id int);\n")
    _write(root, ".ctx/contract.json", json.dumps({
        "name": "governed", "one_way_paths": []}) + "\n")
    head = _commit(root, "migration and a contract edit")
    report = verify(
        f"{base}..{head}", repo=root, contract=".ctx/contract.json",
        ledger_dir=tmp_path / "no-ledger", pr_body_label="pr_body.md",
        pr_body=f"one-way-ack: migration reviewed by the owner\nverified-sha: {head}\n")
    labels = {row.location: row.severity
              for row in _rows(report, "ONE_WAY_PATH_TOUCHED")}
    assert labels == {
        ".ctx/contract.json": "error",
        "migrations/001_init.sql": "acknowledged",
    }
    assert report.exit_code == 1
    assert "ONE_WAY_PATH_TOUCHED" in report.blocking


def test_stale_attestation_says_recheck_and_still_blocks(tmp_path: Path) -> None:
    """Fix: a SHA for an earlier commit on the branch reads ``stale, recheck``.

    The code, severity, evidence and block are unchanged, so a stale body
    is never dropped or waved through.
    """
    root, base, first, head = _migration_range(tmp_path)
    contract = _contract(tmp_path / "attest.json", {
        "name": "attest", "blocking_codes": ["ATTESTATION_SHA_MISMATCH"]})
    for token in (first, first[:7]):
        report = verify(
            f"{base}..{head}", repo=root, contract=contract,
            ledger_dir=tmp_path / "no-ledger", pr_body_label="pr_body.md",
            pr_body=f"verified-sha: {token}\n")
        rows = _rows(report, "ATTESTATION_SHA_MISMATCH")
        assert [(row.severity, row.evidence, row.message) for row in rows] == [
            ("error", token, STALE_MESSAGE)], token
        assert report.exit_code == 1
        assert "ATTESTATION_SHA_MISMATCH" in report.blocking
        assert f"  message: {STALE_MESSAGE}" in render_markdown(report).splitlines()


def test_sha_off_the_branch_keeps_the_plain_mismatch(tmp_path: Path) -> None:
    """Regression pin: only an earlier commit inside the range counts as stale.

    The base itself, a commit on another branch, and a hex string that
    resolves to nothing keep the existing message. These pass on the
    parent commit.
    """
    root, base, _first, head = _migration_range(tmp_path)
    _git(root, "checkout", "-q", "-b", "side", base)
    _write(root, "notes.md", "side\n")
    side = _commit(root, "side branch")
    _git(root, "checkout", "-q", "-")
    unknown = "deadbee" if not head.startswith("deadbee") else "feedbee"
    for token in (base, side, unknown):
        report = verify(
            f"{base}..{head}", repo=root, ledger_dir=tmp_path / "no-ledger",
            pr_body=f"verified-sha: {token}\n", pr_body_label="pr_body.md")
        rows = _rows(report, "ATTESTATION_SHA_MISMATCH")
        assert [(row.evidence, row.message) for row in rows] == [
            (token, PLAIN_MESSAGE)], token


def test_head_attestation_is_still_clean(tmp_path: Path) -> None:
    """Regression pin: a SHA that names head produces no attestation row."""
    root, base, _first, head = _migration_range(tmp_path)
    report = verify(
        f"{base}..{head}", repo=root, ledger_dir=tmp_path / "no-ledger",
        pr_body=f"verified-sha: {head[:7]}\n", pr_body_label="pr_body.md")
    assert _rows(report, "ATTESTATION_SHA_MISMATCH") == []
