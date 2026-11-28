"""Hook failures stay fail-open and land in the ledger for status."""

from __future__ import annotations

import io
import json

from ctxpack.agent.hook_failures import HOOK_FAILURES, read_hook_failures
from ctxpack.cli.main import main


def test_checkpoint_hook_records_a_bounded_failure(tmp_path, monkeypatch, capsys):
    secret = "AKIAIOSFODNN7EXAMPLE"
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    out = tmp_path / "ctx"

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"exploded while holding {secret}")

    monkeypatch.setattr("ctxpack.agent.checkpoint.run_checkpoint", boom)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path),
        "session_id": "tc17sess-0000",
        "transcript_path": str(transcript),
    })))
    assert main(["hook", "session-end", "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert secret not in err
    assert "checkpoint_failed" in err
    rows = read_hook_failures(str(out))
    assert rows == [{
        "category": "runtime_error",
        "code": "checkpoint_failed",
        "event": "session-end",
        "session": "tc17sess-0000",
    }]
    stored = (out / HOOK_FAILURES).read_text(encoding="utf-8")
    assert secret not in stored
    assert "RuntimeError" not in stored
    assert main(["status", "--ledger", str(out)]) == 0
    report = capsys.readouterr().out
    assert report == (
        "hook-failures-total: 1\n"
        "session-end checkpoint_failed runtime_error session=tc17sess-0000\n"
    )
    assert secret not in report


def test_status_json_is_sorted_and_limits_the_tail(tmp_path, capsys):
    out = tmp_path / "ctx"
    out.mkdir()
    path = out / HOOK_FAILURES
    rows = []
    for index in range(3):
        rows.append(json.dumps({
            "category": "io_error",
            "code": "emit_failed",
            "event": "session-start",
            "schema": "ctx-hook-failures/v1",
            "session": f"s{index}",
        }, sort_keys=True))
    path.write_text("\n".join(rows) + "\nnot json\n", encoding="utf-8", newline="\n")
    assert main(["status", "--ledger", str(out), "--limit", "2",
                 "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hook_failures_total"] == 3
    assert [row["session"] for row in payload["hook_failures_shown"]] == ["s1", "s2"]
    assert list(payload) == sorted(payload)


def test_status_on_a_missing_ledger_is_zero(capsys):
    assert main(["status", "--ledger", "no-such-ledger-dir"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "hook-failures-total: 0\n"
    assert "no-such-ledger-dir" in captured.err
