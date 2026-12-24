"""Issue #52 capture/brief acceptance cases with synthetic local inputs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import urllib.request
from unittest.mock import Mock

import pytest

from ctxpack.agent.brief import brief, brief_result
from ctxpack.agent.capture_config import CaptureConfig
from ctxpack.agent.checkpoint import run_checkpoint
from tests.test_seed_reproduction import (
    _with_seed_checkpoint, _with_seed_extractor, _with_seed_extractor_receipt,
    _with_seed_receipt,
)

FIXTURES = Path(__file__).parent / "fixtures" / "unmarked"
NOTE = "Ops note 2: The lab printer queue is named west-3 and stays paused on weekends."
LONG_NOTE = NOTE + " Never purge it. Keep  two backups."


def _opener(text):
    return {"type": "user", "sessionId": "test-session",
            "timestamp": "2026-11-30T11:01:00Z", "message": {"content": text}}


def _hook(text):
    return {"hook_event_name": "PostToolUse", "timestamp": "2026-11-30T11:02:00Z",
            "hookSpecificOutput": {"additionalContext": text}}


def _capture(tmp_path, *events, **kwargs):
    tmp_path.mkdir(parents=True, exist_ok=True)
    transcript = tmp_path / "input.jsonl"
    transcript.write_bytes("".join(json.dumps(row) + "\n" for row in events).encode("utf-8"))
    ledger = tmp_path / "ledger"
    run_checkpoint(str(transcript), str(ledger), capture=CaptureConfig(
        unmarked=("hook_context", "instruction")), **kwargs)
    return ledger, _rows(ledger)


def _rows(ledger):
    events = map(json.loads, (ledger / "events.jsonl").read_text(encoding="utf-8").splitlines())
    return [row["detail"] for row in events if row["event"] == "context_captured"]


def test_labelled_opener_and_whole_brief(tmp_path):
    ledger, rows = _capture(tmp_path, _opener(NOTE))
    assert [(row["label"], row["text"]) for row in rows] == [("Ops note 2", NOTE)]
    assert rows[0]["source"] == "instruction"
    assert brief(str(ledger)).splitlines().count(NOTE) == 1


def test_labelled_hook_and_provenance(tmp_path):
    ledger, rows = _capture(tmp_path, _opener("Hello."), _hook(NOTE))
    assert len(rows) == 1
    assert rows[0]["source"] == "hook_context"
    assert rows[0]["event"] == "PostToolUse"
    assert rows[0]["ts"] == "2026-11-30T11:02:00Z"
    assert brief(str(ledger)).splitlines().count(NOTE) == 1


def test_three_sentence_note_is_one_verbatim_row(tmp_path):
    note = LONG_NOTE + "  "
    ledger, rows = _capture(tmp_path, _opener(note + "\r\n"))
    assert [row["text"] for row in rows] == [note]
    assert note in brief(str(ledger)).splitlines()
    assert "Never purge it" not in next(ledger.glob("*.ctx")).read_text(encoding="utf-8")


def test_budget_drop_lists_hash_and_label_without_any_note_body(tmp_path):
    note = LONG_NOTE + " Leave it as configured." * 20
    ledger, rows = _capture(tmp_path, _opener(note))
    digest = hashlib.sha256(note.encode()).hexdigest()
    assert rows[0]["sha256"] == digest
    for budget in (0, 40, 260):
        result = brief_result(str(ledger), budget=budget)
        assert json.loads(result.to_json())["dropped_context"] == [
            {"sha256": digest, "label": "Ops note 2"}]
        assert "The lab printer" not in result.text
        assert "Never purge it" not in result.text
        if budget == 260:
            assert f"`{digest}` — Ops note 2" in result.text


def test_overflow_preserves_ordinary_brief(tmp_path):
    assistant = {"type": "assistant", "sessionId": "test-session",
                 "message": {"content": [{"type": "text",
                                          "text": "Decision: Use blank paper."}]}}
    ordinary, _ = _capture(tmp_path / "ordinary", _opener("Hello."), assistant)
    notes = [f"Ops note {i}: " + "Paper is blue. " * 50 for i in range(40)]
    ledger, _ = _capture(tmp_path / "overflow", _opener("Hello."), assistant,
                         _hook("\n".join(notes + [NOTE])))
    budget = 160
    expected = brief(str(ordinary), budget=budget)
    result = brief_result(str(ledger), budget=budget)
    assert expected.startswith("## Decisions")
    assert result.text.startswith(expected)
    assert result.text.splitlines().count(NOTE) == 1
    assert len(result.text) <= budget
    assert dict(result.dropped_context) == {
        hashlib.sha256(note.encode()).hexdigest(): f"Ops note {i}"
        for i, note in enumerate(notes)
    }


def test_exact_dedupe_prioritizes_hook_evidence(tmp_path):
    ledger, rows = _capture(tmp_path, _opener(NOTE + "\n" + NOTE), _hook(NOTE),
                            hook_events=[_hook(NOTE), _hook(NOTE.lower())])
    row = next(row for row in rows if row["text"] == NOTE)
    assert row["source"] == "hook_context"
    assert [evidence["source"] for evidence in row["provenance"]] == [
        "hook_context", "instruction"]
    lines = brief(str(ledger)).splitlines()
    assert lines.count(NOTE) == lines.count(NOTE.lower()) == 1


def test_checkpoint_cli_reads_separate_hook_events(tmp_path):
    (tmp_path / "ctxpack.toml").write_text(
        '[capture]\nunmarked = ["hook_context"]\n', encoding="utf-8")
    (tmp_path / "session.jsonl").write_text(json.dumps(_opener("Note: Do not print.")),
                                            encoding="utf-8")
    (tmp_path / "hooks.jsonl").write_text(json.dumps(_hook(NOTE)), encoding="utf-8")
    subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "checkpoint", "--transcript",
         "session.jsonl", "--hook-events", "hooks.jsonl", "--out", "ledger"],
        cwd=tmp_path, check=True, capture_output=True,
        env=dict(os.environ, PYTHONPATH=str(FIXTURES.parents[2]), PYTHONUTF8="1"),
    )
    assert [row["text"] for row in _rows(tmp_path / "ledger")] == [NOTE]


def test_redaction_retains_hash_only(tmp_path):
    secret = "Side note: The fixture secret is BLUEBIRD."
    ledger, rows = _capture(tmp_path, _opener(secret), _hook(secret),
                            redact_capture=lambda text: "BLUEBIRD" in text)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    assert rows == [{"sha256": digest}]
    assert "BLUEBIRD" not in brief_result(str(ledger), budget=0).to_json()
    for path in ledger.iterdir():
        if path.is_file():
            assert b"BLUEBIRD" not in path.read_bytes()


def test_network_and_model_clients_are_unused(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("external call from capture or brief")

    forbidden = Mock(side_effect=fail)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    for name in ("openai", "anthropic", "tiktoken"):
        monkeypatch.setitem(sys.modules, name, forbidden)
    ledger, _ = _capture(tmp_path, _opener(NOTE), _hook(NOTE))
    assert NOTE in brief(str(ledger), unit="tokens")
    forbidden.assert_not_called()
    assert not forbidden.mock_calls


# extractor stamps and event rows each fixture run writes
STAMPED = {"on": (2, 11), "off": (3, 4)}


def _render_fixture(transcript, out, mode):
    # Use the public checkpoint path and on-disk TOML, as a harness does.
    os.chdir(out)
    if mode == "on":
        Path("ctxpack.toml").write_bytes(
            b'[capture]\nunmarked = ["hook_context", "instruction"]\n')
    result = run_checkpoint(
        transcript, "ledger", **({"as_of": "2026-11-30"} if mode == "off" else {}))
    Path("brief.md").write_bytes(brief("ledger", unit="tokens", code_map=False).encode("utf-8"))
    files = ["ledger/events.jsonl", result.ctx_path, "brief.md"]
    if mode == "on":
        cli_bytes = subprocess.check_output(
            [sys.executable, "-m", "ctxpack.cli.main", "brief", "--ledger", "ledger",
             "--unit", "tokens", "--no-code-map"])
        assert cli_bytes == Path("brief.md").read_bytes()
        files.append("ledger/checkpoints.jsonl")
    ledger = Path(result.ctx_path).read_bytes()
    facts, events = STAMPED[mode]
    for file in files:
        name = Path(file).name
        contents = Path(file).read_bytes()
        if name == "checkpoints.jsonl":
            # goldens.json, like the seed, was written under redact/v2 and
            # tp/1.6: only those versions and the ledger hashes that follow
            # may differ, and each must be right for this run. The "on" hash
            # of this file moved once: the row gained ``said_times``, since its
            # ``ts`` is the first message time and dates no later statement.
            contents = _with_seed_extractor_receipt(
                _with_seed_receipt(contents), ledger, facts)
        elif name == "events.jsonl":
            contents = _with_seed_checkpoint(
                contents, ledger, facts, first=0, total=events)
        elif file == result.ctx_path:
            contents = _with_seed_extractor(contents, facts)
        print(name, hashlib.sha256(contents).hexdigest())


def _subprocess_run(tmp_path, mode, seed):
    env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONUTF8="1",
               PYTHONPATH=str(FIXTURES.parents[2]))
    out = subprocess.check_output(
        [sys.executable, __file__, str(FIXTURES / "transcript.jsonl"), str(tmp_path), mode],
        env=env, encoding="utf-8",
    )
    return dict(line.split() for line in out.splitlines())


@pytest.mark.parametrize("seed", ["0", "1", "random"])
def test_determinism(tmp_path, seed):
    expected = json.loads((FIXTURES / "goldens.json").read_bytes())["on"]
    for run in range(3):
        out = tmp_path / str(run)
        out.mkdir()
        assert _subprocess_run(out, "on", seed) == expected
        rows = _rows(out / "ledger")
        assert {row["text"] for row in rows} == {
            NOTE + " It has  two backups.", "Printer note: The display is green.",
            "Paper is blue.", "It is clean.", "The room has 3 trays.",
            "Use the printer after lunch.", "Keep the drawer closed.",
            'Paper format is "A4".',
        }


def test_codex_wrapper_skipped_and_ordinary_brief_preserved(tmp_path):
    on, off = tmp_path / "on", tmp_path / "off"
    on.mkdir()
    off.mkdir()
    _subprocess_run(on, "on", "0")
    _subprocess_run(off, "off", "0")
    rendered = (on / "brief.md").read_bytes()
    ordinary = (off / "brief.md").read_bytes()
    assert rendered.startswith(ordinary + b"\n## Captured context\n")
    for note in (NOTE + " It has  two backups.", "Printer note: The display is green."):
        assert rendered.splitlines().count(note.encode()) == 1
    for excluded in (b"Repo note", b"Product note", b"Developer note",
                     b"Segment developer note"):
        assert all(excluded not in p.read_bytes() for p in (on / "ledger").glob("*")
                   if p.is_file())
        assert excluded not in rendered


def test_flag_off_matches_1_2_0(tmp_path):
    expected = json.loads((FIXTURES / "goldens.json").read_bytes())["off"]
    assert _subprocess_run(tmp_path, "off", "0") == expected


if __name__ == "__main__":
    _render_fixture(*sys.argv[1:])
