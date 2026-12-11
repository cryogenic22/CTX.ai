"""A pinned (--as-of) checkpoint writes a byte-reproducible journal row.

Phase 1 exit criterion 1 and committed seeds need the whole pack, journal
included, to reproduce byte for byte. With --as-of the journal row takes
``ts`` from the transcript's last timestamp and leaves out ``latency_ms``.
Live hook packs never pass --as-of and keep a wall-clock ``ts`` and a
measured ``latency_ms``.
"""

import hashlib
import json
import os

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.cli.main import main

AS_OF = "2026-07-03"
LAST_TS = "2026-07-03T10:07:30Z"


def _entry(etype, content, ts):
    row = {"type": etype, "sessionId": "feedbeef-asof", "isSidechain": False,
           "isMeta": False, "message": {"role": etype, "content": content}}
    if ts is not None:
        row["timestamp"] = ts
    return row


def _write(tmp_path, entries, name="session.jsonl"):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return str(path)


def _transcript(tmp_path, last_ts=LAST_TS, trailing_untimed=False):
    entries = [
        _entry("user", "Fix the retry bug. Do not touch the auth service.",
               "2026-07-03T10:00:00Z"),
        _entry("assistant", [{"type": "text",
                              "text": "Decision: use exponential backoff with "
                                      "base 750ms."}],
               "2026-07-03T10:03:00Z"),
        _entry("assistant", [{"type": "text",
                              "text": "Constraint: never retry a 4xx."}],
               last_ts),
    ]
    if trailing_untimed:
        entries.append(_entry("user", "Thanks, that is all.", None))
    return _write(tmp_path, entries)


def _journal_bytes(out):
    with open(os.path.join(out, "checkpoints.jsonl"), "rb") as fh:
        return fh.read()


def _rows(out):
    return [json.loads(line) for line in
            _journal_bytes(out).decode("utf-8").splitlines() if line.strip()]


def test_two_pinned_packs_from_clean_trees_give_equal_journal_sha256(tmp_path):
    """Red on the parent commit: the row carried wall-clock ts and latency."""
    transcript = _transcript(tmp_path)
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    run_checkpoint(transcript, a, as_of=AS_OF)
    run_checkpoint(transcript, b, as_of=AS_OF)
    assert (hashlib.sha256(_journal_bytes(a)).hexdigest()
            == hashlib.sha256(_journal_bytes(b)).hexdigest())


def test_pinned_row_takes_last_transcript_timestamp_and_no_latency(tmp_path):
    """Red on the parent commit: ts was the wall clock."""
    out = str(tmp_path / "ctx")
    run_checkpoint(_transcript(tmp_path), out, as_of=AS_OF)
    (row,) = _rows(out)
    assert row["ts"] == LAST_TS
    assert "latency_ms" not in row


def test_pinned_ts_skips_a_trailing_entry_without_a_timestamp(tmp_path):
    """Forward guard: the last entry that HAS a timestamp sets ts."""
    out = str(tmp_path / "ctx")
    run_checkpoint(_transcript(tmp_path, trailing_untimed=True), out,
                   as_of=AS_OF)
    (row,) = _rows(out)
    assert row["ts"] == LAST_TS


def test_pinned_ts_falls_back_to_as_of_without_any_timestamp(tmp_path):
    """Forward guard: no timestamp anywhere gives ts == the --as-of date."""
    entries = [
        _entry("user", "Fix the retry bug. Do not touch the auth service.", None),
        _entry("assistant", [{"type": "text",
                              "text": "Decision: use exponential backoff with "
                                      "base 750ms."}], None),
    ]
    out = str(tmp_path / "ctx")
    run_checkpoint(_write(tmp_path, entries), out, as_of=AS_OF)
    (row,) = _rows(out)
    assert row["ts"] == AS_OF
    assert "latency_ms" not in row


def test_cli_checkpoint_as_of_reproduces_the_journal(tmp_path):
    """Red on the parent commit: the CLI path a committed seed uses."""
    transcript = _transcript(tmp_path)
    outs = [str(tmp_path / "x"), str(tmp_path / "y")]
    for out in outs:
        assert main(["checkpoint", "--transcript", transcript, "--out", out,
                     "--as-of", AS_OF]) == 0
    assert _journal_bytes(outs[0]) == _journal_bytes(outs[1])


def test_live_pack_without_as_of_keeps_wall_clock_ts_and_latency(tmp_path):
    """Regression pin: hook-driven packs (no --as-of) are unchanged."""
    out = str(tmp_path / "ctx")
    run_checkpoint(_transcript(tmp_path), out)
    (row,) = _rows(out)
    assert row["ts"] != LAST_TS
    assert row["ts"][:4].isdigit() and "T" in row["ts"]
    assert isinstance(row["latency_ms"], float)


def test_pinned_rerun_still_appends_a_chained_row(tmp_path):
    """Regression pin: a second pinned pack into the same tree appends."""
    out = str(tmp_path / "ctx")
    transcript = _transcript(tmp_path)
    run_checkpoint(transcript, out, as_of=AS_OF)
    first = _journal_bytes(out)
    run_checkpoint(transcript, out, as_of=AS_OF)
    rows = _rows(out)
    assert len(rows) == 2
    assert _journal_bytes(out).startswith(first)
    assert rows[1]["prev"] == hashlib.sha256(first.rstrip(b"\n")).hexdigest()
