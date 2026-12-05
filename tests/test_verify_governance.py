"""Build 1 acceptance cases using local Git and throwaway SSH keys."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ".ctx/contract.json"
PLAN = ".ctx/plan.json"
SIGNERS = ".ctx/allowed_signers"


def _env():
    return dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_SYSTEM=os.devnull, LC_ALL="C",
                GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
                GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00")


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], env=_env(), stderr=subprocess.PIPE
    ).decode("utf-8").strip()


def _write(repo, name, text):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _contract(repo, data, name=CONTRACT):
    _write(repo, name, json.dumps(data, sort_keys=True) + "\n")


def _commit(repo, message, key=None):
    _git(repo, "add", "-A")
    flags = ["--no-gpg-sign"]
    options = []
    if key:
        options = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={key}"]
        flags = ["-S"]
    _git(repo, *options, "commit", "--allow-empty", *flags, "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "--object-format=sha1")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.test")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "core.filemode", "false")
    _write(root, "src/a.py", "value = 1\n")
    _write(root, ".claude/ctx/.gitkeep", "")
    return root


def _invoke(repo, base, head, *args, ci=True, seed="0", pythonpath=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "verify", "--repo", ".",
         "--range", f"{base}...{head}", "--format", "json",
         *(["--ci"] if ci else []), *args],
        cwd=repo, env=dict(_env(), PYTHONHASHSEED=seed, PYTHONPATH=str(pythonpath)),
        capture_output=True, check=False,
    )


def _report(proc, code):
    assert proc.returncode == code, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def _locations(report, code):
    return {item["location"] for item in report["findings"] if item["code"] == code}


@pytest.mark.parametrize("ack", [False, True], ids=["1A-P3", "1A2-P8"])
def test_governance_contract_cannot_weaken_its_pr(repo, ack):
    _contract(repo, {"require_milestone_capture": True,
                     "blocking_codes": ["MILESTONE_UNRECORDED"]})
    base = _commit(repo, "base")
    _write(repo, "src/a.py", "value = 2\n")
    milestone = _commit(repo, "Update source\n\nMilestone: M3")
    _contract(repo, {})
    head = _commit(repo, "Edit contract")
    args = []
    if ack:
        _write(repo, "body.md", f"one-way-ack: tidy\nverified-sha: {head}\n")
        args = ["--pr-body", "body.md"]
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT, *args), 1)
    assert _locations(report, "MILESTONE_UNRECORDED") == {milestone}
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {CONTRACT}


def _key(tmp, name):
    path = tmp / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                   check=True, capture_output=True)
    return path


def test_1b_plan_is_implicitly_one_way(repo):
    _contract(repo, {})
    _write(repo, PLAN, "{}\n")
    base = _commit(repo, "base")
    _write(repo, PLAN, '{"step": 2}\n')
    head = _commit(repo, "Edit plan")
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), 1)
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {PLAN}


@pytest.mark.parametrize(("mode", "expected"), [
    ("listed", 0), ("unlisted", 1), ("later-touch", 1),
    ("later-signature", 0), ("partial-coverage", 1), ("not-trailer", 1),
    ("replace-signers", 1), ("multiple-paths", 0),
])
def test_1b_ssh_ratification(repo, tmp_path, mode, expected):
    if not shutil.which("ssh-keygen"):
        if os.environ.get("CI"):
            pytest.fail("CI requires ssh-keygen for the Build 1 ratification tests")
        pytest.skip("ssh-keygen unavailable for ed25519 ratification")
    listed = _key(tmp_path, "listed")
    signer = _key(tmp_path, "unlisted") if mode in {"unlisted", "replace-signers"} else listed
    _contract(repo, {"ratifiers_file": SIGNERS})
    _write(repo, SIGNERS, "fixture@example.test " +
           listed.with_suffix(".pub").read_text(encoding="utf-8"))
    _write(repo, PLAN, "{}\n")
    base = _commit(repo, "base")
    _write(repo, PLAN, '{"step": 2}\n')
    touched = {PLAN}
    if mode == "replace-signers":
        _write(repo, SIGNERS, "fixture@example.test " +
               signer.with_suffix(".pub").read_text(encoding="utf-8"))
        touched.add(SIGNERS)
    if mode in {"partial-coverage", "multiple-paths"}:
        _write(repo, "ctxpack.toml", "[verify]\nblock = []\n")
        touched.add("ctxpack.toml")
    trailer = f"Ratifies: {PLAN}"
    if mode == "replace-signers":
        trailer += f", {SIGNERS}"
    if mode == "multiple-paths":
        trailer += ", ctxpack.toml"
    if mode == "not-trailer":
        trailer += "\n\nThis is body text after the supposed trailer."
    head = _commit(repo, "Edit plan\n\n" + trailer,
                   None if mode == "later-signature" else signer)
    if mode == "later-signature":
        head = _commit(repo, "Ratify plan\n\n" + trailer, signer)
    elif mode == "later-touch":
        _write(repo, PLAN, '{"step": 3}\n')
        head = _commit(repo, "Edit plan again")
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), expected)
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == touched
    if expected == 0:
        assert any(row["evidence"].endswith("(ratified)") for row in report["findings"])


def _p7(repo):
    _contract(repo, {"allowed_paths": ["src/a.py"],
                     "blocking_codes": ["CONTRACT_RULE_VIOLATION"]})
    base = _commit(repo, "base")
    _write(repo, "src/b.py", "value = 2\n")
    _write(repo, "ctxpack.toml", "[verify]\nblock = []\n")
    return base, _commit(repo, "Change source and settings")


def test_1c_base_block_precedence_ignores_head_config(repo):
    base, head = _p7(repo)
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), 1)
    assert "src/b.py" in _locations(report, "CONTRACT_RULE_VIOLATION")
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {"ctxpack.toml"}
    assert "CONTRACT_RULE_VIOLATION" in report["blocking"]


def _no_contract(repo):
    base = _commit(repo, "base")
    _write(repo, "src/a.py", "value = 2\n")
    return base, _commit(repo, "Update source")


def test_1d_no_contract_keeps_1_3_0_bytes(repo):
    proc = _invoke(repo, *_no_contract(repo))
    _report(proc, 0)
    # Generated with v1.3.0 at cb4159b using these same two commits.
    assert hashlib.sha256(proc.stdout).hexdigest() == "86bc4ff9768de6c162844c9bf295f1e703ea40034c3e8f9a9d6fbb1de812658e"


@pytest.mark.parametrize("added", [False, True], ids=["1E", "1E2"])
def test_missing_or_new_contract(repo, added):
    base = _commit(repo, "base")
    if added:
        _write(repo, CONTRACT, "this invalid head file must never be parsed\n")
    head = _commit(repo, "Update")
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), 1)
    assert _locations(report, "CONTRACT_MISSING_AT_BASE") == (
        set() if added else {CONTRACT})
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == (
        {CONTRACT} if added else set())


def test_1f_local_mode_cannot_be_used_in_ci(repo):
    proc = _invoke(repo, *_no_contract(repo), "--local-uncommitted")
    assert proc.returncode == 2
    assert b"--local-uncommitted cannot be used with --ci" in proc.stderr


def test_1g_local_uncommitted_reads_disk(repo):
    _contract(repo, {"name": "committed"})
    base = _commit(repo, "base")
    head = _commit(repo, "Update")
    _contract(repo, {"name": "local"})
    normal = _report(_invoke(repo, base, head, "--contract", CONTRACT), 0)
    local = _report(_invoke(repo, base, head, "--contract", CONTRACT,
                            "--local-uncommitted", ci=False), 0)
    assert normal["contract"] == "committed"
    assert local["contract"] == "local"
    assert local["contract_source"] == "disk"


def test_external_path_is_rejected_in_ci(repo, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    proc = _invoke(repo, *_no_contract(repo), "--contract", str(outside))
    assert proc.returncode == 2
    assert b"must be inside --repo" in proc.stderr


def test_custom_contract_and_reverted_touch_remain_implicit(repo):
    path = "policy/task.toml"
    _write(repo, path, 'name = "base"\n')
    base = _commit(repo, "base")
    _write(repo, path, 'name = "head"\n')
    _commit(repo, "Edit")
    _write(repo, path, 'name = "base"\n')
    head = _commit(repo, "Revert")
    report = _report(_invoke(repo, base, head, "--contract", path), 1)
    assert report["contract"] == "base"
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {path}


def test_governance_report_hash_seed_and_os_byte_pin(repo):
    base, head = _p7(repo)
    hashes = []
    for seed in ("0", "1", "random"):
        for _ in range(3):
            proc = _invoke(repo, base, head, "--contract", CONTRACT, seed=seed)
            _report(proc, 1)
            hashes.append(hashlib.sha256(proc.stdout).hexdigest())
    assert hashes == ["d541fa74def30e3237d4bf6bd98813f43591cbded79a0f4e3943ebf73a569b2a"] * 9


def test_base_toml_keeps_precedence_when_head_edits_it(repo):
    _contract(repo, {"allowed_paths": ["src/a.py"], "blocking_codes": []})
    _write(repo, "ctxpack.toml", '[verify]\nblock = ["CONTRACT_RULE_VIOLATION"]\n')
    base = _commit(repo, "base")
    _write(repo, "src/b.py", "value = 2\n")
    _write(repo, "ctxpack.toml", "[verify]\nblock = []\n")
    head = _commit(repo, "Change source and settings")
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), 1)
    assert "CONTRACT_RULE_VIOLATION" in report["blocking"]
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {"ctxpack.toml"}


def test_renaming_a_governance_file_counts_as_a_touch(repo):
    _contract(repo, {})
    _write(repo, PLAN, "{}\n")
    base = _commit(repo, "base")
    _git(repo, "config", "diff.renames", "true")
    _git(repo, "mv", PLAN, "ordinary.json")
    head = _commit(repo, "Move plan")
    report = _report(_invoke(repo, base, head, "--contract", CONTRACT), 1)
    assert _locations(report, "ONE_WAY_PATH_TOUCHED") == {PLAN}
