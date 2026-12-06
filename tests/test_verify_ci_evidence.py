"""Build 2 verifies recorded Actions evidence without live requests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import pytest

from ctxpack.agent import ci_evidence
from ctxpack.agent.contract import ContractError, TaskContract
from ctxpack.agent.verify import verify

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "ci_evidence"
CHECKS = [{"workflow": ".github/workflows/ci.yml", "job": "ci-required"}]
CONTRACT = ".ctx/contract.json"


def _env():
    return dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_SYSTEM=os.devnull, LC_ALL="C",
                GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
                GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00")


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args],
                                   env=_env(), stderr=subprocess.PIPE).decode().strip()


def _write(repo, name, text):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _contract(repo, required):
    data = {"require_verifier_evidence": True, "verifier_command": "make check"}
    if required:
        data["required_checks"] = CHECKS
    return _write(repo, CONTRACT, json.dumps(data, sort_keys=True) + "\n")


def _commit(repo, message):
    _git(repo, "add", "-A")
    _git(repo, "commit", "--no-gpg-sign", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path, required=True):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--object-format=sha1")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.test")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "core.filemode", "false")
    _write(repo, ".claude/ctx/.gitkeep", "")
    _write(repo, "src/a.py", "value = 1\n")
    _contract(repo, required)
    base = _commit(repo, "base")
    _write(repo, "src/a.py", "value = 2\n")
    head = _commit(repo, "Update")
    _write(repo, "body.md", f"verifier: make check | pass | {head}\n")
    return repo, base, head


def _record(repo, head, name):
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8").replace("{{HEAD}}", head)
    return _write(repo, "evidence.json", text)


def _invoke(repo, base, head, *args, ci=True, seed="0", pythonpath=ROOT, script=None, actions=None):
    env = dict(_env(), PYTHONPATH=str(pythonpath), PYTHONHASHSEED=seed)
    env.pop("GITHUB_TOKEN", None)
    env.pop("GITHUB_ACTIONS", None)
    if actions is not None:
        env["GITHUB_ACTIONS"] = actions
    entry = ["-m", "ctxpack.cli.main"] if script is None else ["-c", script]
    return subprocess.run(
        [sys.executable, *entry, "verify", "--repo", ".",
         "--range", f"{base}...{head}", "--contract", CONTRACT, "--format", "json",
         *(["--ci"] if ci else []), *args],
        cwd=repo, env=env, capture_output=True, check=False,
    )


def _codes(proc, exit_code):
    assert proc.returncode == exit_code, (proc.stdout, proc.stderr)
    report = json.loads(proc.stdout)
    codes = {row["code"] for row in report["findings"]}
    assert codes <= set(report["blocking"])
    return codes


@pytest.mark.parametrize(("fixture", "body", "status", "expected"), [
    pytest.param("fail", True, 1, {"UNVERIFIED_CLAIM", "VERIFIER_EVIDENCE_MISSING"}, id="2A-P5"),
    pytest.param("ok", True, 0, set(), id="2B"),
    pytest.param("spoof", False, 1, {"VERIFIER_EVIDENCE_MISSING"}, id="2D"),
    pytest.param("pending", False, 1, {"VERIFIER_EVIDENCE_MISSING"}, id="2E"),
    pytest.param("newest", False, 1, {"VERIFIER_EVIDENCE_MISSING"}, id="newest-run-and-attempt"),
])
def test_required_actions_evidence(tmp_path, fixture, body, status, expected):
    repo, base, head = _repo(tmp_path)
    _record(repo, head, fixture)
    args = ["--pr-body", "body.md"] if body else []
    proc = _invoke(repo, base, head, "--evidence-json", "evidence.json", *args)
    assert _codes(proc, status) == expected


@pytest.mark.parametrize("actions", [None, "true"], ids=["2C", "R1A3"])
def test_missing_token_does_not_open_socket(tmp_path, monkeypatch, actions):
    repo, base, head = _repo(tmp_path)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if actions is not None:
        monkeypatch.setenv("GITHUB_ACTIONS", actions)

    def forbidden(*args, **kwargs):
        pytest.fail("missing token must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    report = verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=True)
    assert report.exit_code == 1
    assert {row.code for row in report.findings} == {"EVIDENCE_UNAVAILABLE"}
    assert _codes(_invoke(repo, base, head, actions=actions), 1) == {"EVIDENCE_UNAVAILABLE"}


# 2G (``--ci`` with ``require_verifier_evidence`` and no ``required_checks``)
# used to pin exit 0 and the baseline bytes here, as compatibility for
# rollout R1. That configuration now fails closed under ``--ci``: see
# ``test_2g_ci_without_required_checks_fails_closed``. The re-pin was
# approved by the reviewer as a deliberate behaviour change.
@pytest.mark.parametrize("required", [True], ids=["2F"])
def test_inactive_matches_base_bytes(tmp_path, monkeypatch, required):
    repo, base, head = _repo(tmp_path, required)
    args = ["--pr-body", "body.md"]
    if required:
        _record(repo, head, "fail")
        args.extend(["--evidence-json", "evidence.json"])
    proc = _invoke(repo, base, head, *args, ci=not required)
    missing = _invoke(repo, base, head, "--pr-body", "body.md",
                      "--evidence-json", "missing.json", ci=not required)
    assert (proc.returncode, proc.stdout) == (missing.returncode, missing.stdout)
    _codes(proc, 0)
    # Base digests use the same commit SHAs, with the unknown key ignored
    # by the baseline parser in 2F. 2G runs the unmodified baseline.
    expected = {
        True: "cfaea0e2b8d6c032e93cb6974c0dc7d56b6d874e781b49adfeac90026755dd48",
        False: "c3295b3e5378226fa862c07bf51a6ddb346ef0aaa4ec75b2caaba1639c34d92c",
    }
    assert hashlib.sha256(proc.stdout).hexdigest() == expected[required]

    def forbidden(*args, **kwargs):
        pytest.fail("inactive evidence mode must not load evidence")

    monkeypatch.setattr("ctxpack.agent.verify.load_evidence", forbidden)
    report = verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=not required,
                    pr_body=(repo / "body.md").read_text(encoding="utf-8"))
    assert report.exit_code == 0


@pytest.mark.parametrize("claim", ["120 passed", "Coverage: 98%", "all tests passed"])
def test_prose_alone_cannot_attest(tmp_path, claim):
    repo, base, head = _repo(tmp_path)
    _record(repo, head, "fail")
    _write(repo, "body.md", claim + "\n")
    proc = _invoke(repo, base, head, "--evidence-json", "evidence.json",
                   "--pr-body", "body.md")
    assert _codes(proc, 1) == {"UNVERIFIED_CLAIM", "VERIFIER_EVIDENCE_MISSING"}


def test_head_contract_cannot_remove_required_checks(tmp_path):
    repo, base, _ = _repo(tmp_path)
    _contract(repo, False)
    head = _commit(repo, "Edit contract")
    _record(repo, head, "fail")
    assert _codes(_invoke(repo, base, head, "--evidence-json", "evidence.json"), 1) == {
        "VERIFIER_EVIDENCE_MISSING", "ONE_WAY_PATH_TOUCHED",
    }


def test_no_matching_run_and_bad_recording_fail_closed(tmp_path):
    repo, base, head = _repo(tmp_path)
    _record(repo, "f" * 40, "ok")
    assert _codes(_invoke(repo, base, head, "--evidence-json", "evidence.json"), 1) == {
        "EVIDENCE_UNAVAILABLE",
    }
    assert _codes(_invoke(repo, base, head, "--evidence-json", "missing.json"), 1) == {
        "EVIDENCE_UNAVAILABLE",
    }


def test_fetcher_reads_only_the_selected_run(tmp_path, monkeypatch):
    repo, base, head = _repo(tmp_path)
    payload = json.loads(_record(repo, head, "newest").read_bytes())
    seen = []

    class Opener:
        def open(self, request, *, timeout):
            seen.append(request.full_url)
            assert timeout == 10
            assert request.get_header("Authorization") == "Bearer throwaway"
            response = payload["jobs"]["82"] if "/82/jobs?" in request.full_url else payload["runs"]
            return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setenv("GITHUB_TOKEN", "throwaway")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setattr(ci_evidence, "build_opener", lambda *args: Opener())
    report = verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=True)
    assert report.exit_code == 1
    assert seen == [
        f"https://api.github.com/repos/example/project/actions/runs?head_sha={head}&per_page=100",
        "https://api.github.com/repos/example/project/actions/runs/82/jobs?filter=latest&per_page=100",
    ]
    assert [row.evidence for row in report.findings] == ["run 82; conclusion failure"]


def test_api_error_keeps_diagnostics_and_token_out_of_report(tmp_path, monkeypatch):
    repo, base, head = _repo(tmp_path)

    class Opener:
        def open(self, *args, **kwargs):
            raise URLError("throwaway token or raw response")

    monkeypatch.setenv("GITHUB_TOKEN", "throwaway")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setattr(ci_evidence, "build_opener", lambda *args: Opener())
    report = verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=True)
    assert report.exit_code == 1
    assert [(row.code, row.evidence) for row in report.findings] == [
        ("EVIDENCE_UNAVAILABLE", "GitHub Actions request failed"),
    ]


@pytest.mark.parametrize("value", [None, {}, [{"workflow": ".github/workflows/ci.yml"}],
                                  [{"workflow": "../ci.yml", "job": "test"}]])
def test_required_checks_schema_rejects_invalid_rows(value):
    with pytest.raises(ContractError, match="required_checks"):
        TaskContract.from_mapping({"required_checks": value})


def test_evidence_report_hash_seed_and_os_pin(tmp_path):
    repo, base, head = _repo(tmp_path)
    _record(repo, head, "fail")
    outputs = []
    for seed in ("0", "1", "random"):
        for _ in range(3):
            proc = _invoke(repo, base, head, "--evidence-json", "evidence.json",
                           "--pr-body", "body.md", seed=seed)
            assert _codes(proc, 1) == {"UNVERIFIED_CLAIM", "VERIFIER_EVIDENCE_MISSING"}
            outputs.append(hashlib.sha256(proc.stdout).hexdigest())
    assert outputs == ["75f720275fd86222c70305ca188a14d4b40cc9dbba3d78c13dc74679f2e88b4d"] * 9



def test_r1a_actions_ci_refuses_recorded_evidence(tmp_path, monkeypatch):
    from ctxpack.agent.verify import VerifyError

    repo, base, head = _repo(tmp_path)
    fixture = _record(repo, head, "ok")

    def forbidden(*args, **kwargs):
        pytest.fail("refused evidence must not be loaded")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("ctxpack.agent.verify.load_evidence", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    with pytest.raises(VerifyError, match="--evidence-json.*GITHUB_ACTIONS"):
        verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=True,
               evidence_json=fixture)

    proc = _invoke(repo, base, head, "--evidence-json", fixture.name, actions="true")
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert b"--evidence-json" in proc.stderr and b"GITHUB_ACTIONS" in proc.stderr


@pytest.mark.parametrize(("actions", "ci", "fixture", "baseline"), [
    pytest.param(None, True, "ok", "cfaea0e2b8d6c032e93cb6974c0dc7d56b6d874e781b49adfeac90026755dd48", id="R1A2-unset"),
    pytest.param("", True, "ok", "cfaea0e2b8d6c032e93cb6974c0dc7d56b6d874e781b49adfeac90026755dd48", id="R1A2-empty"),
    pytest.param("true", False, "fail", "cfaea0e2b8d6c032e93cb6974c0dc7d56b6d874e781b49adfeac90026755dd48", id="R1A4"),
])
def test_recorded_evidence_compatible_outside_actions_ci(tmp_path, actions, ci, fixture, baseline):
    repo, base, head = _repo(tmp_path)
    path = _record(repo, head, fixture)
    proc = _invoke(repo, base, head, "--pr-body", "body.md", "--evidence-json",
                   path.name, actions=actions, ci=ci)
    assert _codes(proc, 0) == set()
    assert hashlib.sha256(proc.stdout).hexdigest() == baseline


NEW_2G_SHA256 = "66bdcf92358536d3906298fce036d61d5eda3bfd1f6bbbfb33d494db31a13c9a"


def test_2g_ci_without_required_checks_fails_closed(tmp_path, monkeypatch):
    """Fix: under --ci, required verifier evidence with no required_checks blocks.

    A prose ``verifier:`` line is not evidence in CI mode. The finding is
    EVIDENCE_UNAVAILABLE, it blocks, and no evidence is fetched or loaded.
    """
    repo, base, head = _repo(tmp_path, required=False)
    proc = _invoke(repo, base, head, "--pr-body", "body.md")
    assert _codes(proc, 1) == {"EVIDENCE_UNAVAILABLE"}
    report = json.loads(proc.stdout)
    assert [(row["code"], row["location"], row["evidence"]) for row in report["findings"]] == [
        ("EVIDENCE_UNAVAILABLE", "github-actions", "required_checks not set")]
    assert "EVIDENCE_UNAVAILABLE" in report["blocking"]
    assert hashlib.sha256(proc.stdout).hexdigest() == NEW_2G_SHA256

    def forbidden(*args, **kwargs):
        pytest.fail("no evidence may be loaded when required_checks is not set")

    monkeypatch.setattr("ctxpack.agent.verify.load_evidence", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    api = verify(f"{base}...{head}", repo=repo, contract=CONTRACT, ci=True,
                 pr_body=(repo / "body.md").read_text(encoding="utf-8"))
    assert api.exit_code == 1
    assert [(row.code, row.evidence) for row in api.findings] == [
        ("EVIDENCE_UNAVAILABLE", "required_checks not set")]


def test_2g_ci_without_a_body_still_fails_closed(tmp_path):
    """Fix: the gap does not depend on what the body says."""
    repo, base, head = _repo(tmp_path, required=False)
    proc = _invoke(repo, base, head)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    report = json.loads(proc.stdout)
    assert ("EVIDENCE_UNAVAILABLE", "required_checks not set") in {
        (row["code"], row["evidence"]) for row in report["findings"]}
    assert "EVIDENCE_UNAVAILABLE" in report["blocking"]


def test_2g_head_contract_cannot_lift_the_requirement(tmp_path):
    """Fix: the base contract governs, so dropping the field at head does not help."""
    repo, base, _ = _repo(tmp_path, required=False)
    _write(repo, CONTRACT, json.dumps({}, sort_keys=True) + "\n")
    head = _commit(repo, "Drop the verifier requirement")
    _write(repo, "body.md", f"verifier: make check | pass | {head}\n")
    proc = _invoke(repo, base, head, "--pr-body", "body.md")
    assert _codes(proc, 1) == {"EVIDENCE_UNAVAILABLE", "ONE_WAY_PATH_TOUCHED"}


def test_2g_configuration_outside_ci_is_unchanged(tmp_path):
    """Regression pin: without --ci the same contract keeps exit 0 and its bytes.

    Passes on the parent commit. Only --ci changes.
    """
    repo, base, head = _repo(tmp_path, required=False)
    proc = _invoke(repo, base, head, "--pr-body", "body.md", ci=False)
    assert _codes(proc, 0) == set()
    assert hashlib.sha256(proc.stdout).hexdigest() == (
        "c3295b3e5378226fa862c07bf51a6ddb346ef0aaa4ec75b2caaba1639c34d92c")


def test_ci_without_any_verifier_requirement_stays_quiet(tmp_path):
    """Regression pin: a contract that asks for no verifier evidence gets no new row.

    Passes on the parent commit.
    """
    repo, base, _ = _repo(tmp_path, required=False)
    _write(repo, CONTRACT, json.dumps({"require_test_evidence": False}, sort_keys=True) + "\n")
    base = _commit(repo, "Plain contract")
    _write(repo, "src/a.py", "value = 3\n")
    head = _commit(repo, "Update again")
    proc = _invoke(repo, base, head)
    assert "EVIDENCE_UNAVAILABLE" not in _codes(proc, 0)


def test_coverage_counts_the_fail_closed_row_as_run(tmp_path):
    """Fix: the CI evidence row says it ran when the missing field is reported."""
    repo, base, head = _repo(tmp_path, required=False)
    proc = _invoke(repo, base, head, "--pr-body", "body.md", "--coverage")
    report = json.loads(proc.stdout)
    rows = {row["check"]: row for row in report["coverage"]}
    assert rows["ci_evidence"]["status"] == "ran"
    assert "required_checks" in rows["ci_evidence"]["detail"]
