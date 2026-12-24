"""A damaged ledger line costs that line, not every later session.

Tests are red on the parent commit unless their docstring says regression pin or
forward guard.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_checkpoint_crash import (  # noqa: E402, F401 (repo is a fixture)
    ONE, ROOT, TWO, _commit, _crash, _pack, _transcript, _verify, repo,
)
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.hook_failures import (
    read_hook_failures, record_hook_failure, status_payload,
)
from ctxpack.agent.journal_integrity import JOURNAL, verify_journal_integrity
from ctxpack.agent.ledger import committed_events, event_row, list_session_stems
from ctxpack.agent.verify import _ledger_events
from ctxpack.cli.main import main
from ctxpack.integrations import mcp_server

EVENTS = "events.jsonl"
BAD = (b'{"session": "printer", "event": "fact_retracted", '
       b'"fact_id": "0123456789abcdef", "detail": "\xff"}')
DAMAGED = {"category": "encoding_error", "code": "ledger_damaged",
           "event": "checkpoint", "session": "other"}


def _hurt(path, bad=BAD, at=1):
    """Put ``bad`` in as line ``at + 1``."""
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join([*lines[:at], bad, *lines[at:]]))


def _damage(capsys):
    return [line for line in capsys.readouterr().err.splitlines() if "DAMAGED" in line]


def _number(path, bad=BAD):
    return path.read_bytes().split(b"\n").index(bad) + 1


# ── events.jsonl ──


@pytest.mark.parametrize("bad", [
    BAD, b"\xff\xfe", b'{"event": "\xed\xa0\x80"}', b"\x80\x81\r", b"\xc3"])
def test_a_new_session_is_saved_and_the_bytes_are_kept(tmp_path, capsys, bad):
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS, bad)
    first = (out / EVENTS).read_bytes()
    _pack(tmp_path, *TWO, session="other")
    assert list_session_stems(str(out)) == ["other", "printer"]
    # Everything that was there, byte for byte, then the new session's rows.
    after = (out / EVENTS).read_bytes()
    assert after.startswith(first)
    rows = [json.loads(line) for line in after[len(first):].splitlines()]
    assert rows and {row["session"] for row in rows} == {"other"}
    # The session that owned the line is packed again: its rows are renewed,
    # the line stays, and the report gives its new number.
    _pack(tmp_path, *TWO)
    assert (out / EVENTS).read_bytes().split(b"\n").count(bad) == 1
    err = _damage(capsys)
    assert len(err) == 2
    assert "DAMAGED events.jsonl line 2 (not valid UTF-8)" in err[0]
    assert f"events.jsonl line {_number(out / EVENTS, bad)} (" in err[1]
    assert verify_journal_integrity(out).ok


def test_only_the_damaged_line_is_lost(tmp_path):
    """The gist, the rollup and the good rows are those of a clean ledger."""
    clean, hurt = tmp_path / "clean", tmp_path / "hurt"
    for root in (clean, hurt):
        root.mkdir()
        _pack(root, *TWO)
    _hurt(hurt / "ctx" / EVENTS)
    for root in (clean, hurt):
        _pack(root, *TWO, "Constraint: Never print in red.", session="other")
    good, bad = clean / "ctx", hurt / "ctx"
    kept = (bad / EVENTS).read_bytes().replace(BAD + b"\n", b"")
    assert kept == (good / EVENTS).read_bytes()
    for name in ("session-other.ctx", "latest-gist.md", "project-gist.md", JOURNAL):
        assert (bad / name).read_bytes() == (good / name).read_bytes()


@pytest.mark.parametrize("point", ["before_append", "before_replace"])
def test_a_killed_checkpoint_beside_a_damaged_line(tmp_path, point):
    """The commit point still holds: staged rows settle or go, the line stays."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    _crash(tmp_path, point, *TWO)
    assert (out / EVENTS).read_bytes().count(b'"journal_prev"')
    _pack(tmp_path, *ONE, session="other")
    data = (out / EVENTS).read_bytes()
    assert b'"journal_prev"' not in data and data.split(b"\n").count(BAD) == 1
    asserted = [row for line in data.split(b"\n") if line != BAD and line
                for row in [json.loads(line)]
                if row["session"] == "printer" and row["event"] == "fact_asserted"]
    assert len(asserted) == (2 if point == "before_replace" else 1)
    assert verify_journal_integrity(out).ok


def test_a_damaged_retraction_is_not_applied_and_the_user_is_told(tmp_path, capsys):
    """The JSON round the bad byte is whole, so using the row was possible."""
    out = _pack(tmp_path, *ONE)
    assert event_row(BAD.decode("utf-8", "surrogateescape")) == {}
    _hurt(out / EVENTS)
    rows = committed_events(str(out), own={"session": "x"})
    assert rows and not any(row["event"] == "fact_retracted" for row in rows)
    capsys.readouterr()
    _pack(tmp_path, *ONE, session="other")
    err = capsys.readouterr().err
    for part in ("retracted or superseded a fact, that was NOT applied",
                 "backup or version control", "state the retraction or",
                 "`ctxpack brief --strict` refuses, and so does `ctxpack verify`"):
        assert part in err


def test_a_torn_event_row_is_named_too(tmp_path, capsys):
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS, b'{"event": "fact_ret')
    _hurt(out / EVENTS, b"[1]")
    _pack(tmp_path, *ONE, session="other")
    err = capsys.readouterr().err
    assert "DAMAGED events.jsonl lines 2, 3 (not a JSON object)" in err
    # verify always read past such a row, so the message must not claim it.
    assert "refuses" not in err and "verify" not in err
    assert _ledger_events(out)


def test_a_value_the_json_reader_gives_up_on_is_named(tmp_path, capsys):
    """verify and --strict refuse this one, so the message says that they do."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS, b"[" * 100000)
    _pack(tmp_path, *ONE, session="other")
    err = _damage(capsys)
    assert len(err) == 1 and "line 2 (a value too large for the JSON reader)" in err[0]
    assert "`ctxpack brief --strict` refuses, and so does `ctxpack verify`" in err[0]
    assert main(["brief", "--ledger", str(out), "--strict"]) == 1
    with pytest.raises(ValueError):
        _ledger_events(out)


def test_the_next_session_still_gets_its_brief(tmp_path, monkeypatch, capsys):
    """The message says so, and says which two commands refuse."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    capsys.readouterr()
    _pack(tmp_path, *TWO, session="other")
    message = _damage(capsys)[0]
    assert ("SessionStart and `ctxpack brief` still give the brief, without it"
            in message)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path), "session_id": "next", "source": "startup"})))
    assert main(["hook", "session-start", "--out", str(out)]) == 0
    got = capsys.readouterr()
    context = json.loads(got.out)["hookSpecificOutput"]["additionalContext"]
    assert "Use paper tray 2" in context
    assert "skipped 1 row of events.jsonl (encoding_error)" in got.err
    assert main(["brief", "--ledger", str(out)]) == 0
    assert "Use paper tray 2" in capsys.readouterr().out
    assert main(["brief", "--ledger", str(out), "--strict"]) == 1
    assert "`ctxpack brief --strict` refuses" in message


def test_the_advice_works(tmp_path, capsys):
    """Taking the line out by hand ends the report and lets verify read."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    _pack(tmp_path, *ONE, session="other")
    data = (out / EVENTS).read_bytes()
    (out / EVENTS).write_bytes(data.replace(BAD + b"\n", b""))
    capsys.readouterr()
    _pack(tmp_path, *TWO, session="other")
    assert capsys.readouterr().err == ""
    assert _ledger_events(out)
    assert status_payload(str(out))["ledger_damage"] == []


# ── the report ──


def _hook(tmp_path, out, monkeypatch, session="other"):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path), "session_id": session,
        "transcript_path": _transcript(tmp_path, *TWO, session=session)})))
    return main(["hook", "session-end", "--out", str(out)])


def test_each_checkpoint_reports_again(tmp_path, monkeypatch, capsys):
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    capsys.readouterr()
    for count in (1, 2):
        assert _hook(tmp_path, out, monkeypatch) == 0
        err = capsys.readouterr().err
        assert "events.jsonl line 2 " in err and "checkpoint: " in err
        assert read_hook_failures(str(out)) == [DAMAGED] * count
    assert main(["checkpoint", "--transcript", _transcript(tmp_path, *TWO, session="other"),
                 "--out", str(out)]) == 0
    assert "events.jsonl line 2 " in capsys.readouterr().err
    assert len(read_hook_failures(str(out))) == 3

    assert main(["status", "--ledger", str(out)]) == 0
    report = capsys.readouterr().out
    assert report.startswith("hook-failures-total: 3\nledger-damaged-rows: 3 (")
    assert "DAMAGED events.jsonl line 2 (not valid UTF-8)" in report
    assert main(["status", "--ledger", str(out), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["ledger_damage"] == [
        {"file": EVENTS, "lines": [2], "reason": "not valid UTF-8"}]


def test_repeated_damage_does_not_hide_a_real_failure(tmp_path, capsys):
    """30 later rows would fill the default list of 20."""
    out = _pack(tmp_path, *ONE)
    record_hook_failure(str(out), event="session-end", code="checkpoint_failed",
                        exc=OSError(), session="lost")
    _hurt(out / EVENTS)
    _pack(tmp_path, *ONE, session="other")
    path = out / "hook-failures.jsonl"
    first, damaged = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(first + damaged * 30)
    capsys.readouterr()
    assert main(["status", "--ledger", str(out)]) == 0
    report = capsys.readouterr().out.splitlines()
    assert report[:2] == ["hook-failures-total: 31",
                          "session-end checkpoint_failed io_error session=lost"]
    assert report[2].startswith("ledger-damaged-rows: 30 (")
    assert report[3].startswith("ctxpack: DAMAGED events.jsonl line 2 ")
    assert len(report) == 4
    payload = status_payload(str(out))
    assert payload["ledger_damaged_total"] == 30
    assert payload["hook_failures_total"] == 31
    assert [row["session"] for row in payload["hook_failures_shown"]] == ["lost"]
    assert status_payload(str(out), limit=0)["hook_failures_shown"] == []


# ── a stderr that nobody reads ──


class _Broken(io.StringIO):
    def write(self, text):
        raise BrokenPipeError(32, "Broken pipe")


def _hurt_all(out):
    """One damaged line in every file whose damage a checkpoint reports."""
    _hurt(out / EVENTS)
    _hurt(out / JOURNAL, b"\xff", at=0)
    for name in ("session-printer.ctx", "session-other.ctx"):
        (out / name).write_bytes((out / name).read_bytes() + b"\xff\n")
    (out / "protected.json").write_bytes(b"\xff")


@pytest.mark.parametrize("state", ["broken", "closed", "absent"])
def test_a_report_nobody_reads_does_not_fail_the_checkpoint(
        tmp_path, monkeypatch, capsys, state):
    out = _pack(tmp_path, *ONE)
    _pack(tmp_path, *ONE, session="other")
    _hurt_all(out)
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr("sys.stderr", {
        "broken": _Broken(), "closed": closed, "absent": None}[state])
    call = ["checkpoint", "--transcript",
            _transcript(tmp_path, *TWO, session="other"), "--out", str(out)]
    assert main(call) == 0
    stdout = capsys.readouterr().out
    assert "Checkpoint receipt: session other" in stdout and "DAMAGED" not in stdout
    assert b"paper tray 2" in (out / "session-other.ctx").read_bytes()
    assert read_hook_failures(str(out)) == [DAMAGED] * 5


@pytest.mark.parametrize("hurt", [False, True], ids=["healthy", "damaged"])
def test_a_hook_whose_stderr_is_broken_saves_and_records(tmp_path, monkeypatch, hurt):
    """The hook's own summary line comes after the commit as well."""
    out = _pack(tmp_path, *ONE)
    if hurt:
        _hurt(out / EVENTS)
    monkeypatch.setattr("sys.stderr", _Broken())
    assert _hook(tmp_path, out, monkeypatch) == 0
    assert list_session_stems(str(out)) == ["other", "printer"]
    assert read_hook_failures(str(out)) == [DAMAGED] * hurt


def test_session_start_with_a_broken_stderr_gives_the_brief(
        tmp_path, monkeypatch, capsys):
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    monkeypatch.setattr("sys.stderr", _Broken())
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path), "session_id": "next"})))
    assert main(["hook", "session-start", "--out", str(out)]) == 0
    assert "Use plain paper" in capsys.readouterr().out
    assert read_hook_failures(str(out)) == []


@pytest.mark.parametrize("unbuffered", ["", "1"], ids=["buffered", "unbuffered"])
@pytest.mark.parametrize("hook", [False, True], ids=["checkpoint", "hook"])
def test_a_real_process_with_a_broken_stderr_pipe_exits_0(tmp_path, hook, unbuffered):
    """With a buffer, Python flushes stderr again on exit: that gave 120."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    transcript = _transcript(tmp_path, *TWO, session="other")
    call = (["hook", "session-end"] if hook
            else ["checkpoint", "--transcript", transcript])
    reader, writer = os.pipe()
    os.close(reader)
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "ctxpack.cli.main", *call, "--out", str(out)],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT),
                               "PYTHONUNBUFFERED": unbuffered},
            input=json.dumps({"cwd": str(tmp_path), "session_id": "other",
                              "transcript_path": transcript}).encode(),
            stdout=subprocess.PIPE, stderr=writer, check=False)
    finally:
        os.close(writer)
    assert proc.returncode == 0
    assert hook or b"Checkpoint receipt: session other" in proc.stdout
    assert list_session_stems(str(out)) == ["other", "printer"]
    assert read_hook_failures(str(out)) == [DAMAGED]


def test_a_stderr_that_recovers_is_used_again(tmp_path):
    """Dropping one message must not silence the ones after it."""
    path = tmp_path / "err"
    code = ("import os; from ctxpack.core.errors import warn\n"
            "kept = os.dup(2); r, w = os.pipe(); os.close(r); os.dup2(w, 2)\n"
            "warn('lost')\n"
            "try: os.write(2, b'x')\n"
            "except OSError: pass  # Still the broken pipe, as it should be.\n"
            "else: raise SystemExit(3)\n"
            "os.dup2(kept, 2); warn('seen')\n")
    with open(path, "wb") as handle:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code], stderr=handle, check=False,
            env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": ""})
    assert (proc.returncode, path.read_bytes().split()) == (0, [b"seen"])


def test_the_failure_row_is_written_before_the_message(tmp_path, monkeypatch):
    """A process killed while it prints still leaves the row."""
    out = _pack(tmp_path, *ONE)
    (out / "protected.json").write_bytes(b"\xff")
    seen = []

    class Watch(io.StringIO):
        def write(self, text):
            if "DAMAGED" in text:
                seen.append(read_hook_failures(str(out)))
            return len(text)

    monkeypatch.setattr("sys.stderr", Watch())
    _pack(tmp_path, *ONE, session="other")
    assert seen == [[DAMAGED]]


def test_mcp_checkpoint_carries_the_report(tmp_path):
    out = _pack(tmp_path, *ONE)
    call = {"transcript": _transcript(tmp_path, *TWO, session="other"),
            "ledger_dir": str(out)}
    assert "ledger_damage" not in json.loads(mcp_server.handle_checkpoint(call))
    _hurt(out / EVENTS)
    got = json.loads(mcp_server.handle_checkpoint(call))
    assert got["session"] == "other"
    assert len(got["ledger_damage"]) == 1 and "line 2 " in got["ledger_damage"][0]


def test_a_healthy_ledger_reports_nothing(tmp_path, capsys):
    """Forward guard: no stderr, no failure row."""
    out = _pack(tmp_path, *ONE)
    _pack(tmp_path, *TWO, session="other")
    assert capsys.readouterr().err == ""
    assert read_hook_failures(str(out)) == []


def test_many_damaged_lines_stay_one_message(tmp_path, capsys):
    out = _pack(tmp_path, *ONE)
    (out / EVENTS).write_bytes(b"\xff\n" * 500)
    _pack(tmp_path, *ONE, session="other")
    err = _damage(capsys)
    assert len(err) == 1 and "8, 9, 10 and 490 more (" in err[0]
    assert (out / EVENTS).read_bytes().startswith(b"\xff\n" * 500)


def test_status_survives_a_bad_byte_in_its_own_file(tmp_path, capsys):
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    _pack(tmp_path, *ONE, session="other")
    path = out / "hook-failures.jsonl"
    path.write_bytes(b"\xff\n" + path.read_bytes())
    assert main(["status", "--ledger", str(out)]) == 0
    assert "hook-failures-total: 1" in capsys.readouterr().out


# ── what must not become more lenient ──


def test_verify_still_refuses_the_events_file(tmp_path):
    """Forward guard: the brief and the checkpoint read past it, verify does not."""
    out = _pack(tmp_path, *ONE)
    _hurt(out / EVENTS)
    with pytest.raises(ValueError):
        _ledger_events(out)


def test_verify_gives_no_verdict_before_or_after_a_checkpoint(repo, capsys):
    """verify takes its facts from the base commit and refuses when it cannot,
    whatever a checkpoint did after the damage."""
    out = _pack(repo, *ONE)
    _hurt(out / EVENTS)
    for run in (lambda: None, lambda: _pack(repo, *ONE, session="other")):
        run()
        base = _commit(repo, "ledger")
        head = _commit(repo, "work")
        assert _verify(repo, capsys, base, head, "Tidy.") == (1, ["LEDGER_UNAVAILABLE"])
        assert main(["verify", "--repo", str(repo), "--ledger-dir", "ctx",
                     "--range", f"{base}...{head}"]) == 2


@pytest.mark.parametrize("last", [True, False], ids=["last", "middle"])
def test_a_damaged_journal_row_is_still_damage(repo, capsys, last):
    out = _pack(repo, *ONE)
    if not last:
        _pack(repo, *ONE, session="third")
    base = _commit(repo, "base")
    path = out / JOURNAL
    good = path.read_bytes()
    lines = good.split(b"\n")
    lines[0] = lines[0].replace(b'"entities"', b'"entit\xffes"')
    hurt = b"\n".join(lines)
    path.write_bytes(hurt)
    before = verify_journal_integrity(out).issues
    assert "invalid journal row 1" in before
    capsys.readouterr()
    _pack(repo, *TWO, session="other")
    err = capsys.readouterr().err
    assert "DAMAGED checkpoints.jsonl line 1 (not valid UTF-8)" in err
    assert "reports LEDGER_TAMPERED" in err and "Do not edit a row" in err
    # Saved, the old bytes untouched, and every issue still there.
    assert "other" in list_session_stems(str(out))
    assert path.read_bytes().startswith(hurt)
    assert set(before) <= set(verify_journal_integrity(out).issues)
    if last:  # The new row covers the damaged bytes: touch them and it shows.
        after = path.read_bytes()
        assert "chain break at row 2" not in verify_journal_integrity(out).issues
        path.write_bytes(after.replace(b"\xff", b"\xfe"))
        assert "chain break at row 2" in verify_journal_integrity(out).issues
        path.write_bytes(after)
    assert read_hook_failures(str(out)) == [DAMAGED]
    codes = _verify(repo, capsys, base, _commit(repo, "checkpoint"), "Tidy.")[1]
    assert "LEDGER_TAMPERED" in codes


def test_restoring_the_folder_ends_journal_damage(tmp_path, capsys):
    """Regression pin for the advice given: restore, then checkpoint again."""
    out = _pack(tmp_path, *ONE)
    kept = {path.name: path.read_bytes() for path in out.iterdir()}
    (out / JOURNAL).write_bytes(kept[JOURNAL].replace(b'"entities"', b'"\xff"'))
    _pack(tmp_path, *TWO, session="other")
    for path in out.iterdir():
        path.unlink()
    for name, data in kept.items():
        (out / name).write_bytes(data)
    capsys.readouterr()
    _pack(tmp_path, *TWO, session="other")
    assert capsys.readouterr().err == ""
    assert verify_journal_integrity(out).ok


# ── other files the checkpoint reads ──


def test_a_damaged_session_file_is_named_and_can_be_packed_again(tmp_path, capsys):
    out = _pack(tmp_path, *ONE)
    path = out / "session-printer.ctx"
    path.write_bytes(path.read_bytes() + b"\xff\n")
    hurt = path.read_bytes()
    _pack(tmp_path, *ONE, session="other")
    err = capsys.readouterr().err
    number = hurt.count(b"\n")
    assert f"DAMAGED session-printer.ctx line {number} (not valid UTF-8)" in err
    assert "none of its facts, retractions or supersessions" in err
    assert path.read_bytes() == hurt
    assert verify_journal_integrity(out).issues == ("session-printer.ctx",)
    _pack(tmp_path, *ONE)
    assert verify_journal_integrity(out).ok
    assert status_payload(str(out))["ledger_damage"] == []


def test_damage_in_the_sessions_own_file_is_named_before_it_goes(tmp_path, capsys):
    """Packing the session again replaces the damaged bytes."""
    out = _pack(tmp_path, *ONE)
    path = out / "session-printer.ctx"
    hurt = path.read_bytes() + b"\xff\n"
    path.write_bytes(hurt)
    number = hurt.count(b"\n")
    own = {**DAMAGED, "session": "printer"}
    # Killed before the commit: reported, and the bytes are still there.
    _crash(tmp_path, "before_append", *TWO)
    assert f"DAMAGED session-printer.ctx line {number} (" in capsys.readouterr().err
    assert path.read_bytes() == hurt
    assert read_hook_failures(str(out)) == [own]
    got = json.loads(mcp_server.handle_checkpoint({
        "transcript": _transcript(tmp_path, *TWO), "ledger_dir": str(out)}))
    err = _damage(capsys)
    assert err == got["ledger_damage"] and len(err) == 1
    assert f"DAMAGED session-printer.ctx line {number} (not valid UTF-8)" in err[0]
    assert "This checkpoint replaces the file" in err[0]
    assert "The file is kept as it is" not in err[0]
    assert b"\xff" not in path.read_bytes() and b"tray 2" in path.read_bytes()
    assert read_hook_failures(str(out)) == [own] * 2
    assert verify_journal_integrity(out).ok
    _pack(tmp_path, *TWO)
    assert _damage(capsys) == []


def test_a_damaged_protected_list_is_named(tmp_path, capsys):
    """Its subjects were dropped without a word."""
    out = _pack(tmp_path, *ONE)
    data = b'[\n"nightly ledger export",\n"caf\xe9 printer"]\n'
    (out / "protected.json").write_bytes(data)
    _pack(tmp_path, *ONE, session="other")
    err = capsys.readouterr().err
    assert "DAMAGED protected.json line 3 (not valid UTF-8)" in err
    assert "no protected subject is checked" in err
    assert (out / "protected.json").read_bytes() == data


def test_a_damaged_config_still_refuses_and_is_named(tmp_path, monkeypatch, capsys):
    """Without its [capture] rules a session could bank what they exclude."""
    out = _pack(tmp_path, *ONE)
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    config = b'[capture]\r\nignore_blocks = ["<x>:::</x>"] # \xff\r\n'
    (tmp_path / "ctxpack.toml").write_bytes(config)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(UnicodeDecodeError):
        run_checkpoint(_transcript(tmp_path, *TWO, session="other"), str(out))
    assert "ctxpack.toml line 2 is not valid UTF-8" in capsys.readouterr().err
    assert {path.name: path.read_bytes() for path in out.iterdir()} == before
    assert _hook(tmp_path, out, monkeypatch) == 0
    err = capsys.readouterr().err
    assert "ctxpack.toml line 2 is not valid UTF-8" in err
    assert "no session is saved until" in err
    assert read_hook_failures(str(out)) == [{
        **DAMAGED, "code": "checkpoint_failed", "event": "session-end"}]
    assert (tmp_path / "ctxpack.toml").read_bytes() == config


@pytest.mark.parametrize("name", ["plan.md", "plan.json"])
def test_a_plan_file_is_not_read_by_a_checkpoint(tmp_path, capsys, name):
    """Regression pin: the brief reads the plan, the checkpoint does not."""
    out = _pack(tmp_path, *ONE)
    (out / name).write_bytes(b"\xff\n")
    _pack(tmp_path, *ONE, session="other")
    assert "other" in list_session_stems(str(out))
    assert capsys.readouterr().err == ""
    assert (out / name).read_bytes() == b"\xff\n"
