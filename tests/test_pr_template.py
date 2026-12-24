"""CTX.ai's own pull request template and the decision markers in it.

An unedited template must not look like a recorded choice, to ``ctxpack
verify`` or to a checkpoint. A filled-in one must.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.verify import verify

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / ".github" / "pull_request_template.md"
FILLED = {"Decision:": "Decision: use plain paper because the tray is empty.",
          "Constraint:": "Constraint: never print on both sides of a page."}


def _template() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    lines = text.splitlines()
    for wanted in ("Decision:", "Constraint:", "## What this does not prove"):
        assert lines.count(wanted) == 1, wanted
    return text


def _filled() -> str:
    text = _template()
    for label, line in FILLED.items():
        text = text.replace(f"\n{label}\n", f"\n{line}\n")
    return text


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Ctx Tester", "-c",
         "user.email=tester@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def report(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    shas = []
    for text in ("one\n", "two\n"):
        (repo / "README.md").write_text(text, encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-qm", "edit the readme")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return lambda body: verify(
        "..".join(shas), repo=repo, ledger_dir=tmp_path / "no-ledger",
        pr_body=body, coverage=True)


def _markers(result) -> "tuple[list[str], str]":
    rows = [f.evidence for f in result.findings if f.code == "UNRECORDED_MARKER"]
    (row,) = [r for r in result.coverage if r.check == "recorded_markers"]
    return rows, row.status


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_unedited_template_counts_no_decision_in_verify(report, newline):
    """GitHub sends the body with CRLF."""
    result = report(_template().replace("\n", newline))
    assert _markers(result) == ([], "skipped")


def test_filled_template_counts_both_lines_in_verify(report):
    rows, status = _markers(report(_filled()))
    assert (sorted(rows), status) == (sorted(FILLED.values()), "ran")


@pytest.mark.parametrize("filled", [False, True], ids=["unedited", "filled"])
def test_checkpoint_banks_only_a_filled_template(tmp_path, filled):
    """An agent that pastes the body into its reply."""
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({
        "sessionId": "printer", "type": "assistant", "uuid": "u-1",
        "timestamp": "2026-01-02T03:04:05Z",
        "message": {"content": [{"type": "text",
                                 "text": _filled() if filled else _template()}]},
    }) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(transcript), str(out), as_of="2026-01-02")
    packed = "\n".join(p.read_text(encoding="utf-8")
                       for p in sorted(out.glob("session-*.ctx")))
    assert ("use plain paper" in packed) is filled
    for kind in ("DECISION", "CONSTRAINT"):
        assert packed.count(f"±ENTITY-{kind}-") == int(filled), packed
