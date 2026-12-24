"""Step handback and scoped-path reporting use only local synthetic inputs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from ctxpack import step_brief
from ctxpack.agent.brief import _load_ledger, brief
from ctxpack.agent.capture_config import CaptureConfig
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.marker_bind import normalize_path, paths_match, paths_tokens
from ctxpack.core.tokens import count_budget
from tests.test_seed_reproduction import _with_seed_extractor

FIXTURES = Path(__file__).parent / "fixtures" / "step_brief"
ROOT = Path(__file__).resolve().parents[1]


def _checkpoint(tmp_path, turns, *, session="fixture-step", context=""):
    tmp_path.mkdir(parents=True, exist_ok=True)
    ledger = tmp_path / "ledger"
    transcript = tmp_path / f"{session}.jsonl"
    transcript.write_bytes("".join(json.dumps({
        "type": "assistant", "sessionId": session, "message": {
            "content": [{"type": "text", "text": turn}]}},
    ) + "\n" for turn in turns).encode())
    run_checkpoint(str(transcript), str(ledger), as_of="2026-12-04",
                   capture=CaptureConfig(unmarked=("hook_context",) if context else ()),
                   hook_events=[{"additionalContext": context}] if context else ())
    return ledger


def _facts(ledger):
    return {row["text"]: row for row in _load_ledger(str(ledger))[0] if row["fact_id"]}


def test_checkpoint_roundtrip(tmp_path):
    ledger = _checkpoint(tmp_path, [
        "Constraint: Keep the printer queue paused.\nScope: M4, M3, M4\n"
        r"Paths: ./tests/test_m3_*.py, src\a\**, /bad, C:\bad, ../bad, a..b, {foo,bar,baz}",
        "Constraint (M3 only): Use blank paper.\nPaths: x",
    ])
    facts = _facts(ledger)
    constraint = facts["Constraint: Keep the printer queue paused."]
    assert constraint["paths"] == "src/a/**,tests/test_m3_*.py"
    assert constraint["scope"] == "3,4"
    assert facts["Constraint (M3 only): Use blank paper."]["paths"] == "x"
    assert step_brief(str(ledger), "M3").ids
    assert not step_brief(str(ledger), "M3", done=["M3", "M4"]).text


@pytest.mark.parametrize(("glob", "path", "matches"), [
    ("src/*.py", "src/x.py", True), ("src/*.py", "src/a/x.py", False),
    ("src/**", "src/a/x.py", True), ("src/**/x.py", "src/x.py", True),
    ("src/?.py", "src/a.py", True), ("src/?.py", "src/aa.py", False),
    ("src/?.py", "src//.py", False), ("src/*.py", "Src/x.py", False),
    (r".\src\*.py", r"src\x.py", True),
])
def test_glob_table(glob, path, matches):
    assert paths_match(paths_tokens(glob), (normalize_path(path),)) is matches


def test_live_selection_and_links(tmp_path):
    first = "Constraint: Keep the printer queue paused."
    second = "Decision: Use blank paper."
    stale = "Decision: Close the second tray."
    ledger = _checkpoint(tmp_path, [
        first + "\nScope: M3\nRationale: Weekend maintenance.\nRejected: Printing on weekends.",
        second + "\nPaths: src/a/**",
        "Decision: Use plain envelopes.",
        "Decision: Switch to the first tray.\nScope: M2",
        stale + "\nScope: M3",
        "Decision: Leave the second tray open.",
    ])
    facts = _facts(ledger)
    _checkpoint(tmp_path, [
        "Decision: Leave the second tray open.\nSupersedes: " + facts[stale]["fact_id"],
    ], session="fixture-next")
    f1, f2 = facts[first]["fact_id"], facts[second]["fact_id"]
    result = step_brief(str(ledger), "M3", done=("M2",))
    assert f1 in result.ids and f2 not in result.ids and stale not in result.text
    assert "Rationale: Weekend maintenance." in result.text
    assert "Rejected: Printing on weekends." in result.text
    assert "plain envelopes" not in result.text
    result = step_brief(str(ledger), "M3", paths=("src/a/x.py",), done=("M2",))
    assert f1 in result.ids and f2 in result.ids
    assert step_brief(str(ledger), "M3", paths=("src/a/x.py",), seen=(f1,)).ids == (f2,)
    assert step_brief(str(ledger), "M9").text == ""
    assert step_brief(str(ledger), "M2", done=("M2",)).text == ""


def test_label_and_exact_text_offline(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("step-brief attempted to use a network or model client")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    for name in ("openai", "anthropic", "tiktoken"):
        monkeypatch.setitem(sys.modules, name, None)
    note = "Pinned note: Télex  ACTIVE; keep  both.  "
    ledger = _checkpoint(
        tmp_path, ["Decision: Read the queue display."],
        context=note + "\nOther note: No tag.")
    (tmp_path / "ctxpack.toml").write_text(
        '[step.labels]\n"Pinned note" = ["M7", "notes/**"]\n', encoding="utf-8")
    result = step_brief(str(ledger), "M7")
    assert note in result.text.splitlines()
    assert "Other note" not in result.text
    assert step_brief(str(ledger), "M9", paths=["notes/display"]).ids == result.ids


@pytest.mark.parametrize("unit", ["chars", "tokens"])
def test_budget_preserves_whole_rows_and_constraints(tmp_path, unit):
    constraint = "Constraint: Use blue paper."
    ledger = _checkpoint(tmp_path, [constraint + "\nScope: M3"] + [
        f"Decision: {'Word ' * 20}{i}.\nScope: M3" for i in range(3)
    ])
    budget = 300 if unit == "chars" else 75
    result = step_brief(str(ledger), "M3", budget=budget, unit=unit)
    assert count_budget(result.text, unit) <= budget
    assert constraint in result.text
    for row in _facts(ledger).values():
        if row["fact_id"] in result.ids:
            assert row["text"] in result.text
        else:
            assert row["text"] not in result.text
    assert result.dropped_ids
    assert "Omitted ids: " + ",".join(result.dropped_ids) in result.text


def _cli(ledger, seed, *args):
    return subprocess.check_output(
        [sys.executable, "-m", "ctxpack.cli.main", "step-brief",
         "--ledger", str(ledger), "--step", "M3", *args],
        env=dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(ROOT)),
    )


def test_determinism_api_cli_os(tmp_path):
    ledger = _checkpoint(tmp_path, ["Constraint: Use blue paper.\nScope: M3"])
    _checkpoint(tmp_path, ["Decision: Use plain envelopes.\nPaths: src/a/**"],
                session="fixture-next")
    other = tmp_path / "permuted"
    other.mkdir()
    for path in sorted(ledger.iterdir(), reverse=True):
        if path.is_file():
            shutil.copyfile(path, other / path.name)
    api = step_brief(str(ledger), "M3", paths=("src/a/x.py", "notes/y"),
                     done=("M2", "M1"), seen=("a", "b"))
    md = _cli(ledger, "11", "--paths", "src/a/x.py,notes/y", "--done", "M2,M1",
              "--seen", "a,b")
    args = ("--paths", r"notes/y,src\a\x.py", "--seen", "b,a", "--done", "M1,M2")
    assert md == _cli(other, "97", *args) == api.text.encode("utf-8")
    assert md == (FIXTURES / "step.md").read_bytes()
    result = json.loads(_cli(other, "97", *args, "--format", "json"))
    assert result["text"].encode("utf-8") == md
    assert result["ids"] == list(api.ids)


def test_pre_change_ledger_and_brief_bytes(tmp_path):
    old_brief = (FIXTURES / "brief.md").read_bytes()
    assert brief(str(FIXTURES)).encode("utf-8") == old_brief
    ledger = _checkpoint(tmp_path, [
        "Constraint: The printer must remain idle.\nScope: M3\nDecision: Use plain paper.",
    ], session="legacy-step")
    original = next(FIXTURES.glob("session-*.ctx"))
    # the fixture was written under tp/1.6: only the stamp on each of its
    # two facts may differ, and it must be the current one
    assert _with_seed_extractor((ledger / original.name).read_bytes(),
                                facts=2) == original.read_bytes()
    assert brief(str(ledger)).encode("utf-8") == old_brief
