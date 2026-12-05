"""Offline checks for the base workflow and its PR-state reader."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
READER = ROOT / "scripts" / "ci_pr_state.py"
BASE = "3188d0a4ac8794153bc9aecc293c9efbd387209d"
HEAD = "a" * 40
READ_PERMISSIONS = {"contents": "read", "actions": "read", "pull-requests": "read"}
EVENT_ENV = {
    "PR_NUMBER": "${{ github.event.number }}",
    "EVENT_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    "EVENT_BASE_SHA": "${{ github.event.pull_request.base.sha }}",
}
PIN = (
    "/tmp/ctxpack-1.4.0-py3-none-any.whl",
    "https://github.com/cryogenic22/CTX.ai/releases/download/v1.4.0/ctxpack-1.4.0-py3-none-any.whl",
    "280aeb7ea571533ba6afd1f48acc7f68b3188b4bc2a0d9038d5069331d37fc19",
)


def _workflow(name):
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _checkout(job):
    return next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))


def _runs(job):
    return "\n".join(step["run"] for step in job["steps"] if "run" in step)


def _pin(job):
    run = _runs(job)
    assert "sha256sum -c -" in run
    assert 'pip install --disable-pip-version-check --no-cache-dir "${wheel}"' in run
    return tuple(re.findall(rf'^\s*{key}="([^"]+)"$', run, re.M)[0]
                 for key in ("wheel", "url", "expected"))


def _verify_args(job):
    run = _runs(job)
    assert ' --range "${EVENT_BASE_SHA}...${EVENT_HEAD_SHA}"' in run
    assert "--contract .ctx/contract.json" in run
    assert "--pr-body /tmp/pr_body.md" in run
    assert "--ci" in run and "--format md" in run
    assert "--evidence-json" not in run
    assert 'python -I scripts/ci_pr_state.py "${PR_NUMBER}" "${EVENT_HEAD_SHA}" /tmp/pr_body.md' in run
    assert set(job["env"].items()) >= set(EVENT_ENV.items())
    assert "github.event." not in run
    assert "github.head_ref" not in run


def test_w1_w2_ctx_verify_uses_base_worktree_only():
    workflow = _workflow("ctx-verify.yml")
    assert workflow["on"] == {"pull_request_target": {
        "branches": ["main"], "types": ["opened", "edited", "synchronize", "reopened"],
    }}
    assert workflow["permissions"] == READ_PERMISSIONS
    assert "secrets." not in (WORKFLOWS / "ctx-verify.yml").read_text(encoding="utf-8")
    job = workflow["jobs"]["verify"]
    assert job["name"] == "verify"
    checkout = _checkout(job)
    assert checkout["uses"] == "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803"
    assert checkout["with"] == {"fetch-depth": "0", "persist-credentials": "false"}
    run = _runs(job)
    assert not re.search(r"\b(?:git\s+(?:checkout|merge|worktree|switch)|gh\s+pr\s+checkout|"
                         r"npm)\b", run)
    assert not re.search(r"(?m)\bpip\s+install\s+\.(?:\s|$)", run)
    assert 'git fetch origin "refs/pull/${PR_NUMBER}/head"' in run
    assert '!= "${EVENT_HEAD_SHA}"' in run
    for variable, pattern in (("PR_NUMBER", "[0-9]+"), ("EVENT_HEAD_SHA", "[0-9a-f]{40}"),
                              ("EVENT_BASE_SHA", "[0-9a-f]{40}")):
        assert f'! "${{{variable}}}" =~ ^{pattern}$' in run
    assert all("download-artifact" not in step.get("uses", "") for step in job["steps"])
    _verify_args(job)


def test_w3_verify_evidence_runs_after_aggregator_with_same_pin():
    workflow = _workflow("ci.yml")
    jobs = workflow["jobs"]
    assert jobs["ci-required"]["needs"] == [
        "core", "test", "replay-byte-pin", "extras", "gates", "artifact", "code", "quality",
    ]
    assert set(jobs) == set(jobs["ci-required"]["needs"]) | {"ci-required", "verify-evidence"}
    job = jobs["verify-evidence"]
    assert job["needs"] == ["ci-required"]
    assert job["if"] == "${{ always() && github.event_name == 'pull_request' }}"
    assert job["permissions"] == READ_PERMISSIONS
    assert _checkout(job)["with"]["fetch-depth"] == "0"
    assert _pin(job) == _pin(_workflow("ctx-verify.yml")["jobs"]["verify"]) == PIN
    _verify_args(job)

    # A full checkout can also compare the original jobs' bytes directly.
    original = subprocess.run(["git", "show", f"{BASE}:.github/workflows/ci.yml"],
                              cwd=ROOT, capture_output=True, check=False)
    if original.returncode == 0:
        current = (WORKFLOWS / "ci.yml").read_bytes().replace(b"\r\n", b"\n")
        assert current.split(b"\n  verify-evidence:", 1)[0] == original.stdout


def _reader(tmp_path, payload):
    fixture = tmp_path / "pr.json"
    fixture.write_bytes(json.dumps(payload).encode("utf-8"))
    output = tmp_path / "body.md"
    proc = subprocess.run([sys.executable, "-I", str(READER), "42", HEAD, str(output),
                           "--from-json", str(fixture)],
                          cwd=tmp_path, capture_output=True, check=False)
    return proc, output


@pytest.mark.parametrize("body", [
    """$(touch X)\n`touch X`\n" ' ${{ secrets.GITHUB_TOKEN }}\nPY\nEOF\r\nTélex 測試\r\n""",
    "",
    None,
])
def test_w4_exact_body_bytes(tmp_path, body):
    proc, output = _reader(tmp_path, {"head": {"sha": HEAD}, "body": body})
    assert proc.returncode == 0, proc.stderr
    assert output.read_bytes() == (body or "").encode("utf-8")
    assert not (tmp_path / "X").exists()


def test_w5_stale_head_removes_previous_body(tmp_path):
    output = tmp_path / "body.md"
    output.write_bytes(b"previous body")
    proc, _ = _reader(tmp_path, {"head": {"sha": "b" * 40}, "body": "new body"})
    assert proc.returncode == 2
    assert b"current PR head differs from the event head" in proc.stderr
    assert not output.exists()


@pytest.mark.parametrize("failure", [False, True])
def test_live_reader_uses_current_api_response_without_logging_token(tmp_path, monkeypatch, capsys, failure):
    spec = importlib.util.spec_from_file_location("ci_pr_state", READER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    body = "current body\r\n"
    output = tmp_path / "body.md"

    class FakeOpener:
        def open(self, request, timeout):
            assert request.full_url == "https://api.github.com/repos/example/project/pulls/42"
            assert request.get_header("Authorization") == "Bearer test-token"
            assert timeout == 15
            if failure:
                raise URLError("test-token")
            return io.BytesIO(json.dumps({"head": {"sha": HEAD}, "body": body}).encode())

    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setattr(module, "build_opener", lambda *args: FakeOpener())
    monkeypatch.setattr(sys, "argv", ["ci_pr_state.py", "42", HEAD, str(output)])

    assert module.main() == (2 if failure else 0)
    if failure:
        assert not output.exists()
        assert "test-token" not in capsys.readouterr().err
    else:
        assert output.read_bytes() == body.encode("utf-8")
