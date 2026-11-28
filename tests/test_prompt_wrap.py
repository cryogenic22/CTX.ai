"""Orchestrator prompt block: stable bytes, omission ids, head hash."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

from ctxpack.agent.brief import brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.prompt_wrap import (
    BEGIN,
    END,
    ledger_head_hash,
    render_prompt_block,
)
from ctxpack.cli.main import main


def _entry(role, content, sid="44444444-d", ts="2026-10-04T10:00:00Z"):
    if role == "assistant" and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "type": role,
        "sessionId": sid,
        "timestamp": ts,
        "isSidechain": False,
        "isMeta": False,
        "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _pack(tmp_path, n=8):
    rows = []
    for i in range(n):
        rows.append(_entry("user", f"step {i}", ts=f"2026-10-04T10:00:{i:02d}Z"))
        rows.append(_entry(
            "assistant",
            f"Decision: module m{i} uses strategy s{i} because constraint c{i} applies.",
            ts=f"2026-10-04T10:01:{i:02d}Z",
        ))
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-10-04")
    return str(out)


def test_head_hash_is_sorted_names_and_bytes(tmp_path):
    ledger = tmp_path / "ctx"
    ledger.mkdir()
    (ledger / "b.txt").write_bytes(b"B")
    (ledger / "a.txt").write_bytes(b"A")
    (ledger / ".ctxpack-left.tmp").write_bytes(b"skip")
    digest = ledger_head_hash(str(ledger))
    expect = hashlib.sha256()
    expect.update(b"a.txt\0A\0")
    expect.update(b"b.txt\0B\0")
    assert digest == expect.hexdigest()
    assert "\n" not in digest


def test_prompt_block_is_stable_and_names_omissions(tmp_path, capsys):
    ledger = _pack(tmp_path)
    first = render_prompt_block(ledger, budget=180, unit="chars")
    second = render_prompt_block(ledger, budget=180, unit="chars")
    assert first == second
    assert first.startswith(BEGIN + "\nhead ")
    assert first.endswith(END + "\n")
    assert "\r" not in first
    result = brief_result(ledger, budget=180, unit="chars", code_map=False)
    encoded = json.dumps(list(result.omitted_ids), separators=(",", ":"))
    assert f"omissions {encoded}\n" in first
    assert result.omitted_ids
    assert list(result.omitted_ids) == sorted(result.omitted_ids)
    head = ledger_head_hash(ledger)
    assert f"head {head}\n" in first
    assert main(["prompt-wrap", "--ledger", ledger, "--budget", "180",
                 "--unit", "chars"]) == 0
    assert capsys.readouterr().out == first


def test_outside_edit_keeps_the_block_and_ledger_edit_changes_the_head(tmp_path):
    ledger = _pack(tmp_path, n=2)
    outside = tmp_path / "note.py"
    outside.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    before = render_prompt_block(ledger, budget=4000)
    outside.write_text("def beta():\n    return 2\n", encoding="utf-8")
    assert render_prompt_block(ledger, budget=4000) == before
    marker = tmp_path / "ctx" / "plan.md"
    marker.write_text("ship the lock\n", encoding="utf-8", newline="\n")
    after = render_prompt_block(ledger, budget=4000)
    assert after != before
    assert after.splitlines()[0] == before.splitlines()[0]
    assert after.splitlines()[1] != before.splitlines()[1]


def test_prompt_wrap_bytes_ignore_hash_seed(tmp_path):
    ledger = _pack(tmp_path, n=3)
    def run(seed: str) -> bytes:
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        return subprocess.check_output(
            [sys.executable, "-m", "ctxpack.cli.main", "prompt-wrap",
             "--ledger", ledger, "--budget", "500", "--unit", "chars"],
            env=env,
        )
    assert run("11") == run("97")
