"""A checkpoint killed at any point leaves a ledger that still verifies.

The journal row is the commit point: new text waits in ``.ctx.pending``
until the row naming it is on disk, and event rows and gists wait with it.
Tests are red on f383f5b unless their
docstring says regression pin or forward guard.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent import checkpoint, journal_integrity, ledger
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.journal_integrity import JOURNAL, verify_journal_integrity
from ctxpack.agent.conflict_lint import _banked_constraints, _Lifecycle
from ctxpack.agent.live_set import iter_fact_ids
from ctxpack.agent.retention import apply_retention, plan_retention
from ctxpack.agent.session_reader import (
    LedgerError, ledger_facts, load_session, load_supersession, session_why_across,
)
from ctxpack.agent.verify import _event_records, _load_facts, _supersede_ids, verify
from ctxpack.cli.main import main
from ctxpack.integrations import mcp_server

ROOT = Path(__file__).resolve().parents[1]
CTX = "session-printer.ctx"
PENDING = CTX + ".pending"
POINTS = ["during_pending", "before_append", "before_replace", "after_replace"]


class Killed(BaseException):
    """Not an Exception, so no handler in the writer can swallow it."""


def _kill():
    raise Killed


def _arm(point, kill, patch):
    """Make the writer call ``kill`` at ``point``."""
    replace = ledger._replace_file

    def during_pending(tmp, path):
        if path.endswith(".pending"):
            kill()
        replace(tmp, path)

    def before_append(*args, **kwargs):
        kill()

    def before_replace(tmp, path):
        kill()

    def after_replace(tmp, path):
        replace(tmp, path)
        kill()

    if point == "during_pending":
        patch(ledger, "_replace_file", during_pending)
    elif point == "before_append":
        patch(checkpoint, "append_text", before_append)
    elif point == "before_replace":
        patch(checkpoint, "_replace_file", before_replace)
    else:
        patch(checkpoint, "_replace_file", after_replace)


def _transcript(root, *notes, session="printer"):
    path = root / f"{session}-{len(notes)}.jsonl"
    path.write_text("".join(json.dumps({
        "sessionId": session, "type": "assistant",
        "message": {"content": [{"type": "text", "text": note}]},
    }) + "\n" for note in notes), encoding="utf-8")
    return str(path)


ONE = ("Decision: Use plain paper.",)
TWO = ONE + ("Decision: Use paper tray 2.",)
THREE = TWO + ("Decision: Never print unattended.",)


def _pack(root, *notes, session="printer"):
    run_checkpoint(_transcript(root, *notes, session=session), str(root / "ctx"),
                   as_of="2026-12-05")
    return root / "ctx"


def _crash(root, point, *notes, session="printer"):
    with pytest.MonkeyPatch.context() as patch:
        _arm(point, _kill, lambda obj, name, new: patch.setattr(obj, name, new, raising=False))
        with pytest.raises(Killed):
            _pack(root, *notes, session=session)
    return root / "ctx"


_CHILD = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from test_checkpoint_crash import _arm
from ctxpack.agent.checkpoint import run_checkpoint
_arm(sys.argv[2], lambda: os.kill(os.getpid(), signal.SIGKILL), setattr)
run_checkpoint(sys.argv[3], sys.argv[4], as_of="2026-12-05")
"""


def _sigkill(root, point, *notes):
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(ROOT / "tests"), point,
         _transcript(root, *notes), str(root / "ctx")],
        env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, check=False)
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    return root / "ctx"


def _rows(out):
    return [json.loads(line) for line in (out / JOURNAL).read_bytes().splitlines()]


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _names(out, part):
    return sorted(path.name for path in out.iterdir() if part in path.name)


@pytest.mark.parametrize("kill", [
    _crash,
    pytest.param(_sigkill, marks=pytest.mark.skipif(
        sys.platform == "win32", reason="Windows has no SIGKILL")),
], ids=["exception", "sigkill"])
@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
@pytest.mark.parametrize("point", POINTS)
def test_crash_then_recover(tmp_path, point, first, kill):
    if not first:
        _pack(tmp_path, *ONE)
    out = kill(tmp_path, point, *TWO)
    committed = point in ("before_replace", "after_replace")
    assert len(_rows(out) if (out / JOURNAL).exists() else []) == committed + (not first)

    report = verify_journal_integrity(out)
    assert report.ok, report.issues
    assert report.pending == ((CTX,) if point == "before_replace" else ())
    journal = (out / JOURNAL).read_bytes() if (out / JOURNAL).exists() else b""
    left = (out / PENDING).read_bytes() if (out / PENDING).exists() else None
    assert (left is not None) == (point in ("before_append", "before_replace"))

    # Another session's checkpoint settles it.
    _pack(tmp_path, *ONE, session="other")
    assert (out / JOURNAL).read_bytes().startswith(journal)
    assert verify_journal_integrity(out).ok and not verify_journal_integrity(out).pending
    assert _names(out, ".pending") == []
    aside = _names(out, ".aside-")
    if point == "before_append":
        assert aside == [f"{CTX}.aside-{hashlib.sha256(left).hexdigest()}"]
        assert (out / aside[0]).read_bytes() == left
    else:
        assert aside == []
    if committed:
        assert _sha(out / CTX) == [
            row["sha256"] for row in _rows(out) if row["ledger_file"] == CTX][-1]

    # And the session itself carries on.
    _pack(tmp_path, *THREE)
    assert verify_journal_integrity(out).ok
    assert "Never print unattended" in (out / CTX).read_text(encoding="utf-8")


def test_same_bytes_as_an_uninterrupted_run(tmp_path):
    """Recovery leaves the ledger file set and session bytes of a clean run."""
    hurt, clean = tmp_path / "hurt", tmp_path / "clean"
    for root in (hurt, clean):
        root.mkdir()
        _pack(root, *ONE)
    _crash(hurt, "before_replace", *TWO)
    _pack(clean, *TWO)
    for root in (hurt, clean):
        _pack(root, *THREE)
    assert sorted(p.name for p in (hurt / "ctx").iterdir()) == sorted(
        p.name for p in (clean / "ctx").iterdir())
    for name in (CTX, JOURNAL, "events.jsonl", "session-printer-gist.md",
                 "latest-gist.md", "project-gist.md"):
        if not (clean / "ctx" / name).exists():
            continue
        assert (hurt / "ctx" / name).read_bytes() == (clean / "ctx" / name).read_bytes()


@pytest.mark.parametrize("point", POINTS)
def test_crash_while_repacking_the_same_text_leaves_nothing(tmp_path, point):
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, point, *ONE)
    report = verify_journal_integrity(out)
    assert report.ok and report.pending == ()
    _pack(tmp_path, *ONE, session="other")
    assert _names(out, CTX) == [CTX] and verify_journal_integrity(out).ok


def test_write_order(tmp_path, monkeypatch):
    """Everything new waits under another name, and is on disk, before the
    row. Nothing a reader uses changes until after it."""
    seen = []

    def spy(module, name, label):
        real = getattr(module, name)

        def call(*args, **kwargs):
            real(*args, **kwargs)
            seen.append(label(args))
        monkeypatch.setattr(module, name, call)

    spy(checkpoint, "atomic_write_text", lambda a: os.path.basename(a[0]))
    spy(checkpoint, "_emit_events", lambda a: "staged events")
    spy(journal_integrity, "atomic_write_text", lambda a: os.path.basename(a[0]))
    spy(journal_integrity, "_replace_file", lambda a: os.path.basename(a[1]))
    spy(journal_integrity, "rewrite_text", lambda a: os.path.basename(a[0]))
    spy(checkpoint, "sync_directory", lambda a: "sync")
    spy(checkpoint, "append_text", lambda a: "row")
    spy(checkpoint, "_replace_file", lambda a: "replace")
    out = _pack(tmp_path, *ONE)
    assert seen == [PENDING, "staged events", "session-printer-gist.md.pending",
                    "sync", "row", "replace", "latest-gist.md",
                    "session-printer-gist.md", "events.jsonl"]
    assert _names(out, CTX) == [CTX]


# Tampering in each state is still reported.


def _edit(path):
    path.write_bytes(path.read_bytes().replace(b"plain paper", b"glossy paper"))


@pytest.mark.parametrize("point", POINTS)
def test_edited_ctx_is_reported_and_survives_recovery(tmp_path, point):
    """Forward guard for the points where f383f5b reports it too: a genuine
    pending file does not excuse, and recovery does not wipe, an edit."""
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, point, *TWO)
    _edit(out / CTX)
    edited = (out / CTX).read_bytes()
    report = verify_journal_integrity(out)
    assert report.issues == (CTX,) and report.pending == ()
    _pack(tmp_path, *ONE, session="other")
    assert (out / CTX).read_bytes() == edited
    assert verify_journal_integrity(out).issues == (CTX,)


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
def test_edited_pending_is_reported_and_kept_aside(tmp_path, first):
    if not first:
        _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    _edit(out / PENDING)
    edited = _sha(out / PENDING)
    assert verify_journal_integrity(out).issues == (CTX,)
    _pack(tmp_path, *ONE, session="other")
    assert verify_journal_integrity(out).issues == (CTX,)
    assert _names(out, ".aside-") == [f"{CTX}.aside-{edited}"]


def test_dropped_pending_cannot_launder(tmp_path):
    """Forward guard: the laundering attempts on a ledger that never crashed."""
    out = _pack(tmp_path, *ONE)
    _pack(tmp_path, *TWO)
    good = (out / CTX).read_bytes()
    _edit(out / CTX)
    for planted in (good, (out / CTX).read_bytes()):
        (out / PENDING).write_bytes(planted)
        report = verify_journal_integrity(out)
        assert report.issues == (CTX,) and report.pending == ()
    # A removed .ctx with more than one row is a deletion, not a first run.
    (out / PENDING).write_bytes(good)
    (out / CTX).unlink()
    assert verify_journal_integrity(out).issues == (CTX,)


def test_any_earlier_state_may_wait_beside_the_pending_file(tmp_path):
    """Not only the previous one: a .ctx restored from two rows back is text
    the journal recorded, and recovery moves it to the latest state."""
    out = _pack(tmp_path, *ONE)
    oldest = (out / CTX).read_bytes()
    _pack(tmp_path, *TWO)
    _crash(tmp_path, "before_replace", *THREE)
    (out / CTX).write_bytes(oldest)
    report = verify_journal_integrity(out)
    assert report.ok and report.pending == (CTX,)
    _pack(tmp_path, *ONE, session="other")
    assert "Never print unattended" in (out / CTX).read_text(encoding="utf-8")
    assert verify_journal_integrity(out).ok


def test_another_files_row_does_not_excuse(tmp_path):
    """The earlier state must come from a row for the same file."""
    _pack(tmp_path, *THREE, session="other")
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    assert verify_journal_integrity(out).pending == (CTX,)
    shutil.copyfile(out / "session-other.ctx", out / CTX)
    assert verify_journal_integrity(out).issues == (CTX,)


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
def test_pending_symlink_is_not_trusted(tmp_path):
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    (out / PENDING).rename(tmp_path / "elsewhere")
    (out / PENDING).symlink_to(tmp_path / "elsewhere")
    assert verify_journal_integrity(out).issues == (CTX,)
    _pack(tmp_path, *ONE, session="other")
    assert not (out / CTX).is_symlink()
    assert (out / _names(out, ".aside-")[0]).is_symlink()


def test_set_aside_never_overwrites_other_bytes(tmp_path):
    out = _crash(tmp_path, "before_append", *ONE)
    name = f"{CTX}.aside-{_sha(out / PENDING)}"
    (out / name).write_bytes(b"something else")
    _pack(tmp_path, *ONE, session="other")
    assert (out / name).read_bytes() == b"something else"
    # The same leftover again shares the name it already has.
    for _ in range(2):
        shutil.copyfile(out / f"{name}-1", out / PENDING)
        _pack(tmp_path, *ONE, session="other")
        (out / name).write_bytes((out / f"{name}-1").read_bytes())
    assert _names(out, ".aside-") == [name, f"{name}-1"]


# Everything else that reads or keeps the directory.


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
def test_readers_work_while_pending(tmp_path, capsys, first):
    """The brief and the session commands work and write nothing, and all of
    them read the newest text the journal has committed."""
    if not first:
        _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    assert main(["brief", "--ledger", str(out), "--no-code-map", "--strict"]) == 0
    captured = capsys.readouterr()
    assert "LEDGER_TAMPERED" not in captured.err
    assert "Use plain paper" in captured.out and "paper tray 2" in captured.out
    for wanted in (None, "printer"):
        assert load_session(str(out), wanted)[1] == "printer"
    for command in (["decisions"], ["timeline"], ["resume"], ["recall", "paper"]):
        code = main(["session", *command, "--ledger", str(out)])
        captured = capsys.readouterr()
        assert code == 0, (command, captured.err)
        assert "Use plain paper" in captured.out, command
        assert "paper tray 2" in captured.out, command
    after = {path.name: path.read_bytes() for path in out.iterdir()}
    assert {name: after.get(name) for name in before} == before


RULE = "Never delete the invoices table"
SHA = "4f2a9c1d7be08356a1c94e2df07b6a5838c1e9d2"
NEWEST = TWO + (f"Constraint: {RULE}.", f"Fixed in commit {SHA}.")
FOUND = '"found": true'  # why repeats the key even when it finds nothing
SESSION_COMMANDS = {
    "decisions": RULE, "timeline": RULE, "resume": RULE, "literals": SHA,
    f"recall {RULE}": RULE, f"why {RULE}": FOUND,
    f"why {RULE} --session print": FOUND, "decisions --session print": RULE,
    "resume --session print": RULE,
}


def _section(path, text):
    """Name of the section that holds ``text``, read straight from the file."""
    from ctxpack.core.parser import parse
    doc = parse(path.read_text(encoding="utf-8"), level=2)
    return next(row["section"].name for row in ledger_facts(doc) if text in row["text"])


def _command_line(command, out):
    head, _, session = command.partition(" --session ")
    action, _, key = head.partition(" ")
    return ["session", action, *([key] if key else []), "--ledger", str(out),
            *(["--session", session] if session else [])]


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
@pytest.mark.parametrize("command", SESSION_COMMANDS)
def test_session_commands_read_the_committed_text(tmp_path, capsys, command, first):
    """Short ids included. ``print`` names the session ``printer``. The [first]
    cases without a short id are regression pins."""
    _pack(tmp_path, *ONE, session="other")
    if not first:
        _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *NEWEST)
    assert main(_command_line(command, out)) == 0
    assert SESSION_COMMANDS[command] in capsys.readouterr().out
    assert _names(out, CTX) == sorted([PENDING] + [CTX] * (not first))


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
def test_other_readers_use_the_committed_text(tmp_path, capsys, monkeypatch, first):
    """Brief, SessionStart, graph, project gist, live set, lint and MCP."""
    if not first:
        _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *NEWEST)
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    ledger_dir, name = str(out), _section(out / PENDING, RULE)
    capsys.readouterr()

    def said(call):
        code = call()
        text = capsys.readouterr().out
        assert code == 0
        return text

    assert RULE in said(lambda: main(["brief", "--ledger", ledger_dir, "--no-code-map"]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"session_id": "new", "cwd": str(tmp_path), "source": "startup"})))
    assert RULE in said(lambda: main(["hook", "session-start", "--out", ledger_dir]))
    graph = said(lambda: main(["session", "graph", name, "--ledger", ledger_dir]))
    assert "not_found" not in graph and '"error"' not in graph

    assert RULE in checkpoint.build_project_gist(ledger_dir)
    assert any(RULE in row["text"] for row in checkpoint._ledger_records(ledger_dir))
    assert any(RULE in row[2] for row in _banked_constraints(
        ledger_dir, "new", _Lifecycle())[0])
    assert set(checkpoint._prior_fact_ids(ledger_dir)) == set(
        iter_fact_ids((out / PENDING).read_text(encoding="utf-8")))

    for tool, extra, want in (
        ("ctx/brief", {}, RULE), ("ctx/resume", {}, RULE),
        ("ctx/session_decisions", {}, RULE), ("ctx/session_timeline", {}, RULE),
        ("ctx/session_recall", {"query": RULE}, RULE), ("ctx/why", {"key": RULE}, FOUND),
        ("ctx/session_literals", {}, SHA),
        ("ctx/session_decisions", {"session": "print"}, RULE),
    ):
        assert want in mcp_server._HANDLERS[tool]({"ledger_dir": ledger_dir, **extra}), tool
    after = {path.name: path.read_bytes() for path in out.iterdir()}
    assert {key: after.get(key) for key in before} == before


def test_why_does_not_deny_a_committed_fact(tmp_path):
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *NEWEST)
    assert session_why_across(str(out), RULE)["found"] is True


@pytest.mark.parametrize("kind", ["uncommitted", "edited", "planted"])
def test_readers_ignore_text_the_journal_did_not_commit(tmp_path, kind):
    """Forward guard: the pending file counts only when the latest row for
    that file names its sha256."""
    out = _pack(tmp_path, *ONE)
    if kind == "planted":
        older = (out / CTX).read_bytes()
        _pack(tmp_path, *NEWEST)
        (out / PENDING).write_bytes(older)
    else:
        _crash(tmp_path, "before_append" if kind == "uncommitted" else "before_replace",
               *NEWEST)
        if kind == "edited":
            _edit(out / PENDING)
    assert ledger.committed_paths(str(out)) == {"printer": str(out / CTX)}


def test_integrity_and_readers_agree_on_rows_without_a_file_name(tmp_path):
    """Such rows predate pending files, so a pending file beside them was
    planted: readers do not use it and the check does not excuse it."""
    out = _pack(tmp_path, *ONE)
    older = (out / CTX).read_bytes()
    _pack(tmp_path, *NEWEST)
    shas = [row["sha256"] for row in _rows(out)]
    (out / JOURNAL).write_text("".join(
        json.dumps({"session": "printer", "sha256": sha}) + "\n" for sha in shas),
        encoding="utf-8")
    assert verify_journal_integrity(out).ok
    (out / CTX).rename(out / PENDING)
    (out / CTX).write_bytes(older)
    assert ledger.committed_paths(str(out)) == {"printer": str(out / CTX)}
    assert verify_journal_integrity(out).issues == (CTX,)


def test_readers_keep_the_committed_text_beside_an_edited_ctx(tmp_path):
    """The edit is reported, and neither it nor another session's checkpoint
    takes the committed rule away. The session's own checkpoint then keeps
    that text aside and replaces the edit, as it always has."""
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *NEWEST)
    committed = _sha(out / PENDING)
    _edit(out / CTX)
    for _ in range(2):
        assert verify_journal_integrity(out).issues == (CTX,)
        assert session_why_across(str(out), RULE)["found"] is True
        _pack(tmp_path, *ONE, session="other")
    _pack(tmp_path, *NEWEST, *THREE[-1:])
    assert _names(out, CTX) == [CTX, f"{CTX}.aside-{committed}"]
    assert verify_journal_integrity(out).ok


def test_rename_between_finding_and_opening(tmp_path, monkeypatch):
    """Readers take no lock: a checkpoint may move the file they just found."""
    out = _crash(tmp_path, "before_replace", *NEWEST)
    found = ledger.committed_paths(str(out))["printer"]
    assert found == str(out / PENDING)
    os.replace(out / PENDING, out / CTX)
    assert RULE in ledger.read_ledger_text(found)
    assert ledger.read_session_document(found)[1] is None

    # The same rename while the resolver itself is looking.
    os.replace(out / CTX, out / PENDING)
    rows = ledger.iter_checkpoint_rows

    def rows_then_rename(directory):
        yield from rows(directory)
        os.replace(out / PENDING, out / CTX)
    monkeypatch.setattr(ledger, "iter_checkpoint_rows", rows_then_rename)
    assert ledger.committed_paths(str(out)) == {"printer": str(out / CTX)}


def test_pending_first_checkpoint_is_not_a_capture_gap(tmp_path):
    from ctxpack.agent.backfill import capture_coverage
    from ctxpack.agent.checkpoint import _claude_project_dir_name

    out = _crash(tmp_path, "before_replace", *ONE)
    logs = tmp_path / "home" / "projects" / _claude_project_dir_name(str(tmp_path))
    logs.mkdir(parents=True)
    (logs / "printer.jsonl").write_text("{}\n", encoding="utf-8")
    report = capture_coverage(str(tmp_path), str(out), claude_home=str(tmp_path / "home"),
                              now=(logs / "printer.jsonl").stat().st_mtime + 10**6)
    assert [row.status for row in report.sessions] == ["packed"]


def test_reader_does_not_trust_an_uncommitted_pending_file(tmp_path):
    """Forward guard: only text the latest row names is read as a ledger."""
    out = _crash(tmp_path, "before_replace", *TWO)
    assert load_session(str(out))[1] == "printer"
    _edit(out / PENDING)
    with pytest.raises(LedgerError):
        load_session(str(out))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows never tries")
@pytest.mark.parametrize("call", ["open", "fsync"])
def test_directory_fsync_is_best_effort(tmp_path, monkeypatch, call):
    """Forward guard: f383f5b never syncs the directory. A filesystem that
    refuses must still get its checkpoint."""
    real, refused = getattr(os, call), []

    def refuse(target, *args, **kwargs):
        if os.path.isdir(target):
            refused.append(target)
            raise OSError(errno.EINVAL, "refused")
        return real(target, *args, **kwargs)

    (tmp_path / "ctx").mkdir()
    monkeypatch.setattr(os, call, refuse)
    out = _pack(tmp_path, *ONE)
    monkeypatch.undo()
    assert refused
    assert len(_rows(out)) == 1 and _names(out, CTX) == [CTX]
    assert verify_journal_integrity(out).ok


@pytest.mark.parametrize("overlap", ["checkpoint", "rename"])
def test_checkpoint_during_the_check_is_not_tampering(tmp_path, monkeypatch, overlap):
    """The reader takes no lock. Whatever lands between two of its reads, a
    whole checkpoint or only the rename, is settled by reading again."""
    out = _pack(tmp_path, *ONE)
    hook = "journal_bytes"
    if overlap == "rename":
        _crash(tmp_path, "before_replace", *TWO)
        hook = "_text_digest"
    real, calls = getattr(journal_integrity, hook), []

    def read_then_overlap(path):
        value = real(path)
        calls.append(path)
        if len(calls) == 1:
            if overlap == "rename":
                os.replace(out / PENDING, out / CTX)
            else:
                _pack(tmp_path, *TWO)
        return value

    monkeypatch.setattr(journal_integrity, hook, read_then_overlap)
    report = verify_journal_integrity(out)
    assert report.ok and report.pending == (), report.issues
    assert len(calls) > 1


def test_retention_takes_leftovers_with_their_session(tmp_path):
    out = _crash(tmp_path, "before_append", *ONE)
    _pack(tmp_path, *ONE)  # sets the first leftover aside
    _crash(tmp_path, "before_replace", *TWO)
    aside = _names(out, ".aside-")
    assert len(aside) == 1
    (out / PENDING).rename(tmp_path / "hold")
    _pack(tmp_path, *ONE, session="other")
    (tmp_path / "hold").rename(out / PENDING)
    kept = plan_retention(str(out), 2)
    assert not kept.delete and {aside[0], PENDING} <= {e.path for e in kept.kept}
    plan = plan_retention(str(out), 1)
    result = apply_retention(str(out), 1, plan.plan_hash)
    assert result.deleted == sorted([CTX, "session-printer-gist.md", PENDING, *aside])
    assert verify_journal_integrity(out).ok


def test_retention_of_a_session_that_only_has_a_pending_file(tmp_path):
    out = _crash(tmp_path, "before_replace", *TWO)
    (out / PENDING).rename(tmp_path / "hold")
    _pack(tmp_path, *ONE, session="other")
    (tmp_path / "hold").rename(out / PENDING)
    apply_retention(str(out), 1, plan_retention(str(out), 1).plan_hash)
    assert _names(out, "printer") == []
    assert verify_journal_integrity(out).ok


def test_retired_session_can_crash_and_recover(tmp_path):
    out = _pack(tmp_path, *ONE)
    _pack(tmp_path, *ONE, session="other")
    apply_retention(str(out), 1, plan_retention(str(out), 1).plan_hash)
    _crash(tmp_path, "before_replace", *TWO)
    report = verify_journal_integrity(out)
    assert report.ok and report.pending == (CTX,)
    _pack(tmp_path, *ONE, session="other")
    assert (out / CTX).is_file() and verify_journal_integrity(out).ok


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.test", "-c", "commit.gpgsign=false", *args],
        text=True).strip()


BAN = "Constraint: never enable the legacy billing bypass flag in production paths"
BREACH = "Decision: enable the legacy billing bypass flag in production paths today"


def _verify(repo, capsys, start, end, body):
    capsys.readouterr()
    (repo / "body.md").write_text(body + "\n", encoding="utf-8")
    code = main(["verify", "--repo", str(repo), "--ledger-dir", "ctx", "--ci",
                 "--contract", str(repo / ".ctx" / "contract.json"),
                 "--pr-body", str(repo / "body.md"),
                 "--range", f"{start}...{end}", "--format", "json"])
    return code, [row["code"] for row in json.loads(capsys.readouterr().out)["findings"]]


def _commit(repo, message):
    _git(repo, "add", "-A", "ctx", ".ctx")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".ctx").mkdir()
    (tmp_path / ".ctx" / "contract.json").write_text(
        json.dumps({"blocking_codes": ["CONSTRAINT_CONFLICT"]}), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
def test_verify_enforces_a_constraint_that_is_still_pending(repo, capsys, first):
    if not first:
        _pack(repo, *ONE)
    out = _crash(repo, "before_replace", *ONE, BAN)
    base = _commit(repo, "base")
    head = _commit(repo, "work")
    code, codes = _verify(repo, capsys, base, head, BREACH)
    assert code == 1 and "CONSTRAINT_CONFLICT" in codes
    # The recorded rule itself is known, so restating it is not a gap.
    code, codes = _verify(repo, capsys, base, head, BAN)
    assert code == 0 and "UNRECORDED_MARKER" not in codes
    # The same answer once the next checkpoint has finished the rename.
    _pack(repo, *ONE, session="other")
    assert _names(out, ".pending") == []
    base = _commit(repo, "settled")
    code, codes = _verify(repo, capsys, base, _commit(repo, "work"), BREACH)
    assert code == 1 and "CONSTRAINT_CONFLICT" in codes


def test_putting_an_older_ctx_back_switches_nothing_off(repo, capsys):
    """One pull request parks the latest text as pending and restores an older
    recorded .ctx. That is only a warning, so the next one must still block."""
    out = _pack(repo, *ONE)
    older = (out / CTX).read_bytes()
    _pack(repo, *ONE, BAN)
    base = _commit(repo, "base")
    (out / CTX).rename(out / PENDING)
    (out / CTX).write_bytes(older)
    rolled = _commit(repo, "roll back")
    assert _verify(repo, capsys, base, rolled, "Tidy.") == (0, ["LEDGER_PENDING"])
    code, codes = _verify(repo, capsys, rolled, _commit(repo, "breach"), BREACH)
    assert code == 1 and "CONSTRAINT_CONFLICT" in codes
    # Dropping the parked text as well is tampering.
    (out / PENDING).unlink()
    assert _verify(repo, capsys, rolled, _commit(repo, "drop"), "Tidy.")[1] == [
        "LEDGER_TAMPERED"]


def test_verify_knows_a_supersession_that_is_still_pending(repo, capsys):
    """Without events.jsonl, only the ledger text can hold the replaced id."""
    out = _pack(repo, *ONE)
    text = (out / CTX).read_text(encoding="utf-8")
    old = iter_fact_ids(text)[0]
    _crash(repo, "before_replace", *ONE,
           f"Decision: Use recycled paper.\nSupersedes: {old} - cheaper")
    (out / "events.jsonl").unlink()
    assert old in _supersede_ids(out)
    assert any("recycled" in line for fact in _load_facts(out) for line in fact.texts)
    assert [fact.superseded for fact in _load_facts(out) if fact.fact_id == old] == [True]


# Event rows and gists follow the journal row too.


def _kill_at_write(patch, number):
    """Kill just before the ``number``-th change to a ledger file, counting
    from 0. Returns the list of changes let through."""
    done = []

    def guard(module, name):
        real = getattr(module, name)

        def call(*args, **kwargs):
            if len(done) == number:
                _kill()
            done.append(name)
            return real(*args, **kwargs)
        patch.setattr(module, name, call)

    for module in (ledger, checkpoint, journal_integrity):
        guard(module, "_replace_file")
    guard(checkpoint, "append_text")
    return done


def _override(old, text="Use recycled paper", reason="cheaper"):
    return f"Decision: {text}.\nSupersedes: {old} - {reason}"


def _answers(root, capsys, monkeypatch):
    """What each reader, verify, the lint and the brief say about a ledger."""
    out = str(root / "ctx")
    said = {}
    for command in ("brief", "session decisions", "session timeline", "session resume",
                    "session resume --session printer", "session literals",
                    "session why Decision", "session why paper", "hook session-start"):
        flag = "--out" if command.startswith("hook") else "--ledger"
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"session_id": "new", "cwd": str(root), "source": "startup"})))
        extra = ["--no-code-map"] if command == "brief" else []
        capsys.readouterr()
        code = main([*command.split(), flag, out, *extra])
        said[command] = (code, capsys.readouterr().out.replace(str(root), "ROOT"))
    said["mcp why"] = mcp_server._HANDLERS["ctx/why"]({"ledger_dir": out, "key": "paper"})
    said["events"] = ledger.committed_events(out)
    said["supersession"] = load_supersession(out)
    said["facts"] = [(fact.texts, fact.live, fact.superseded) for fact in _load_facts(Path(out))]
    said["ids"] = _supersede_ids(Path(out))
    said["lint"] = _banked_constraints(out, "new", _Lifecycle())
    said["project gist"] = checkpoint.build_project_gist(out)
    said["latest gist"] = checkpoint.read_latest_gist(out)
    said["session gist"] = ledger.read_session_gist(out, "printer")
    return said


@pytest.mark.parametrize("first", [True, False], ids=["first", "later"])
def test_only_the_journal_row_decides_what_readers_say(
        tmp_path, capsys, monkeypatch, first):
    """Kill before every single change a checkpoint makes. Without the row,
    each reader answers as if the checkpoint had never run. With it, as if it
    had finished. Reading changes nothing."""
    old = {}
    steps = []
    for name in ("without", "finished"):
        root = tmp_path / name
        root.mkdir()
        out = _pack(root, *ONE, f"Constraint: {RULE}.", session="other")
        for row in ledger_facts(load_session(str(out))[0]):
            old[row["text"]] = row["fact_id"]
        plain = next(fact for text, fact in old.items() if "plain paper" in text)
        notes = TWO + (_override(plain),)
        rule = next(fact for text, fact in old.items() if RULE in text)
        newer = notes + (f"Retracted: {rule} - the table is gone",
                         _override(plain, "Use thick paper"))
        if not first:
            _pack(root, *notes)
        if name == "finished":
            with monkeypatch.context() as patch:
                steps = _kill_at_write(patch, -1)
                _pack(root, *newer)
    want = {name == "finished": _answers(tmp_path / name, capsys, monkeypatch)
            for name in ("without", "finished")}
    assert all(want[True][key] != want[False][key] for key in (
        "brief", "events", "supersession", "facts", "ids", "latest gist",
        "session gist", "session resume --session printer"))
    row_at = steps.index("append_text")
    assert row_at >= 3 and len(steps) >= row_at + 5

    for number in range(len(steps)):
        root = tmp_path / f"kill-{number}"
        root.mkdir()
        shutil.copytree(tmp_path / "without" / "ctx", root / "ctx")
        with monkeypatch.context() as patch:
            _kill_at_write(patch, number)
            with pytest.raises(Killed):
                _pack(root, *newer)
        before = {path.name: path.read_bytes() for path in (root / "ctx").iterdir()
                  if path.name != "injections.jsonl"}
        got, expected = _answers(root, capsys, monkeypatch), want[number > row_at]
        for key in expected:
            assert got[key] == expected[key], (number, steps[number], key)
        after = {path.name: path.read_bytes() for path in (root / "ctx").iterdir()}
        assert {key: after.get(key) for key in before} == before
        assert verify_journal_integrity(root / "ctx").ok

        # The next checkpoint, of any session, leaves nothing waiting and
        # does not change the answer.
        _pack(root, "Decision: Order more toner.", session="third")
        assert _names(root / "ctx", ".pending") == []
        assert ledger.STAGED not in (root / "ctx" / "events.jsonl").read_text(encoding="utf-8")
        kept = [row for row in ledger.committed_events(str(root / "ctx"))
                if row["session"] != "third"]
        assert kept == expected["events"], number
        assert ledger.read_session_gist(str(root / "ctx"), "printer") == expected["session gist"]


def test_a_killed_archive_checkpoint_leaves_the_latest_gist(tmp_path):
    """Backfill commits an older session, which is never the latest one."""
    out = _pack(tmp_path, *ONE)
    latest = checkpoint.read_latest_gist(str(out))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(checkpoint, "_replace_file", lambda *args: _kill())
        with pytest.raises(Killed):
            run_checkpoint(_transcript(tmp_path, *THREE, session="older"), str(out),
                           as_of="2026-12-05", archive=True)
    assert checkpoint.read_latest_gist(str(out)) == latest
    assert "unattended" in ledger.read_session_gist(str(out), "older")
    journal_integrity.settle_views(str(out))
    assert (out / "latest-gist.md").read_text(encoding="utf-8") == latest
    assert "unattended" in (out / "session-older-gist.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("killed", [False, True])
def test_archiving_the_latest_live_session_leaves_the_latest_gist(tmp_path, killed):
    """Backfill can archive the session that is also the latest live one. Its
    newer gist is the session's, but latest-gist.md stays as the live
    checkpoint wrote it. A later live checkpoint renews it."""
    out = _pack(tmp_path, *ONE)
    latest = (out / "latest-gist.md").read_bytes()
    with pytest.MonkeyPatch.context() as patch:
        if killed:
            patch.setattr(checkpoint, "_replace_file", lambda *args: _kill())
        try:
            run_checkpoint(_transcript(tmp_path, *THREE), str(out),
                           as_of="2026-12-05", archive=True)
        except Killed:
            assert killed
    assert _rows(out)[-1]["archive"] is True
    assert _names(out, "-gist.md.pending") == (
        [GIST + ".pending"] if killed else [])
    assert checkpoint.read_latest_gist(str(out)).encode() == latest
    assert "unattended" in ledger.read_session_gist(str(out), "printer")
    journal_integrity.settle_views(str(out))
    assert (out / "latest-gist.md").read_bytes() == latest
    assert "unattended" in (out / "session-printer-gist.md").read_text(encoding="utf-8")
    _pack(tmp_path, *THREE)
    assert "unattended" in (out / "latest-gist.md").read_text(encoding="utf-8")


def test_an_archive_checkpoint_first_finishes_a_killed_live_one(tmp_path):
    """The live gist lands before the archive row exists, and stays."""
    _crash(tmp_path, "before_replace", *TWO)
    out = tmp_path / "ctx"
    latest = checkpoint.read_latest_gist(str(out))
    assert "tray 2" in latest
    run_checkpoint(_transcript(tmp_path, *THREE), str(out),
                   as_of="2026-12-05", archive=True)
    assert (out / "latest-gist.md").read_text(encoding="utf-8") == latest


def test_repacking_the_same_text_stages_its_own_rows(tmp_path):
    """The text hash alone cannot tell this checkpoint from the last one, so
    a staged row also names the link of its journal row."""
    out = _pack(tmp_path, *ONE)
    before = ledger.committed_events(str(out))
    _crash(tmp_path, "before_append", *ONE)
    text = (out / "events.jsonl").read_text(encoding="utf-8")
    staged = [json.loads(line) for line in text.splitlines() if ledger.STAGED in line]
    assert staged and {row["checkpoint"] for row in staged} == {
        row["checkpoint"] for row in before}
    # What such a checkpoint saw may still differ, its counters for one.
    (out / "events.jsonl").write_text("".join(
        line.replace('"event": "fact_asserted"', '"event": "changed"')
        if ledger.STAGED in line else line
        for line in text.splitlines(keepends=True)), encoding="utf-8")
    assert ledger.committed_events(str(out)) == before
    journal_integrity.settle_views(str(out))
    assert [json.loads(line) for line in (out / "events.jsonl").read_text(
        encoding="utf-8").splitlines()] == before


def test_the_gist_ranks_its_own_facts(tmp_path, monkeypatch):
    """Regression pin: the ranks are folded before the row is written, and
    still see this checkpoint's own rows."""
    seen = []
    fold = checkpoint.rank.fold_events

    def spy(rows, **kwargs):
        seen.append(list(rows))
        return fold(rows, **kwargs)

    _pack(tmp_path, *ONE)
    monkeypatch.setattr(checkpoint.rank, "fold_events", spy)
    out = _pack(tmp_path, *TWO)
    assert seen == [ledger.committed_events(str(out))]
    assert seen[0] == [json.loads(line) for line in (out / "events.jsonl").read_text(
        encoding="utf-8").splitlines()]


def test_brief_ignores_context_from_a_killed_checkpoint(tmp_path, capsys):
    out = _pack(tmp_path, *ONE)
    text = "Always wear gloves near the rollers."
    for checkpoint_id, shown in (("c" * 12, False), (_rows(out)[0]["sha256"][:12], True)):
        row = _event(event="context_captured", checkpoint=checkpoint_id, detail={
            "text": text, "label": "", "source": "instruction", "session": "printer",
            "event": "user", "ts": "2026-12-05T00:00:00Z",
            "sha256": hashlib.sha256(text.encode()).hexdigest()})
        (out / "events.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        capsys.readouterr()
        assert main(["brief", "--ledger", str(out), "--no-code-map"]) == 0
        assert (text in capsys.readouterr().out) is shown


def _event(**fields):
    return {"schema": "ctx-events/v1", "session": "printer", "event": "fact_superseded",
            "fact_id": "a" * 16, "turn": 1, "detail": {"by": "b" * 16}, **fields}


def test_which_rows_without_a_staged_mark_count(tmp_path):
    """Rows an older version wrote before it was killed name a checkpoint the
    journal does not have, and do not count. Rows of any earlier checkpoint
    do, and so do rows nobody can judge: hand-written ones that name no
    checkpoint, and those of a session journalled before rows held a sha256."""
    out = _pack(tmp_path, *ONE)
    _pack(tmp_path, *TWO)
    earlier = _rows(out)[0]["sha256"][:12]
    with (out / JOURNAL).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"session": "ancient", "turns": 1}) + "\n")
    cases = [
        (_event(checkpoint=earlier), True), (_event(), True),
        (_event(checkpoint=""), True), (_event(session="ancient", checkpoint="c" * 12), True),
        (_event(checkpoint="c" * 12), False),
        (_event(session="other", checkpoint=earlier), False),
        (_event(session="ancient", checkpoint=earlier, **{ledger.STAGED: "0" * 64}), False),
        (_event(session=["odd"], checkpoint=earlier), False),
    ]
    for row, counts in cases:
        (out / "events.jsonl").write_text("[1]\nnot json\n" + json.dumps(row) + "\n",
                                          encoding="utf-8")
        assert bool(ledger.committed_events(str(out))) is counts, row
        assert bool(load_supersession(str(out))[0]) is counts, row
        assert bool(_supersede_ids(out)) is counts, row
        assert bool(_event_records(out)) is counts, row


def test_event_lines_nobody_can_parse_are_kept(tmp_path):
    """Forward guard: settling rewrites only staged rows and their session."""
    out = _pack(tmp_path, *ONE)
    odd = "[1]\nnot json\n" + json.dumps(_event(checkpoint="c" * 12, session="x")) + "\n"
    path = out / "events.jsonl"
    path.write_text(odd + path.read_text(encoding="utf-8"), encoding="utf-8")
    _pack(tmp_path, *TWO)
    assert path.read_text(encoding="utf-8").startswith(odd)
    assert ledger.STAGED not in path.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
def test_linked_journal_commits_no_events_or_gist(tmp_path):
    out = _crash(tmp_path, "before_replace", *ONE)
    assert ledger.committed_events(str(out)) and ledger.read_session_gist(str(out), "printer")
    (out / JOURNAL).rename(tmp_path / "elsewhere")
    (out / JOURNAL).symlink_to(tmp_path / "elsewhere")
    assert ledger.committed_events(str(out)) == []
    assert ledger.read_session_gist(str(out), "printer") == ""
    names = _names(out, "")
    with pytest.raises(ValueError, match="symbolic link"):
        _pack(tmp_path, *ONE, session="other")
    assert _names(out, "") == names


def test_edited_pending_gist_is_not_read(tmp_path):
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    path = out / "session-printer-gist.md.pending"
    committed = path.read_bytes()
    path.write_bytes(committed.replace(b"\n", b"\r\n"))  # a checkout's line endings
    assert "tray 2" in ledger.read_session_gist(str(out), "printer")
    path.write_bytes(committed.replace(b"tray 2", b"tray 9"))
    for text in (ledger.read_session_gist(str(out), "printer"),
                 checkpoint.read_latest_gist(str(out))):
        assert "plain paper" in text and "tray" not in text


def test_retention_takes_a_waiting_gist(tmp_path):
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    waiting = "session-printer-gist.md.pending"
    held = (out / waiting).read_bytes()
    _pack(tmp_path, *ONE, session="other")
    (out / waiting).write_bytes(held)
    result = apply_retention(str(out), 1, plan_retention(str(out), 1).plan_hash)
    assert result.deleted == sorted([CTX, "session-printer-gist.md", waiting])


KEEP = "Constraint: keep the check in billing_guard.py for every invoice path"
MOVE = "Move invoice checks to the gateway"
GIST = "session-printer-gist.md"
ASIDE = CTX + ".aside-" + hashlib.sha256(KEEP.encode()).hexdigest()


@pytest.mark.parametrize("override", [
    _override("{old}", MOVE, "new policy"),
    "Retracted: {old} - new policy",
], ids=["supersedes", "retracted"])
@pytest.mark.parametrize("point", ["before_append", "before_replace"])
def test_verify_counts_a_retirement_only_once_committed(repo, capsys, point, override):
    """A killed checkpoint cannot retire the rule a pull request breaks,
    before or after another session's checkpoint settles the ledger. A
    committed one does."""
    (repo / ".ctx" / "contract.json").write_text(json.dumps(
        {"blocking_codes": ["STALE_IDENTIFIER", "SUPERSEDED_REASSERTED"]}), encoding="utf-8")
    guard = repo / "src" / "billing_guard.py"
    guard.parent.mkdir()
    guard.write_text("CHECK = True\n", encoding="utf-8")
    _git(repo, "add", "src")
    out = _pack(repo, *ONE, KEEP)
    old = next(row["fact_id"] for row in ledger_facts(load_session(str(out))[0])
               if "billing_guard" in row["text"])
    clean = _commit(repo, "clean")
    _crash(repo, point, override.replace("{old}", old), session="mover")
    counts = point == "before_replace"

    def breach(start):
        _git(repo, "checkout", "-q", "-b", f"breach-{start[:12]}", start)
        _git(repo, "rm", "-q", "src/billing_guard.py")
        code, codes = _verify(repo, capsys, start, _commit(repo, "drop"), "Tidy.")
        assert (code, "STALE_IDENTIFIER" in codes) == ((0, False) if counts else (1, True))
        _git(repo, "checkout", "-q", start)
        if "Supersedes" in override:
            reasserted = _verify(repo, capsys, start, _commit(repo, "say"), KEEP)
            assert ("SUPERSEDED_REASSERTED" in reasserted[1]) is counts
        why = session_why_across(str(out), old)
        assert why["found"] is True
        assert (('"status": "superseded"' in json.dumps(why))
                is (counts and "Supersedes" in override))

    crashed = _commit(repo, "crashed")
    assert _verify(repo, capsys, clean, crashed, "Tidy.")[0] == 0
    breach(crashed)
    _pack(repo, *ONE, session="other")
    breach(_commit(repo, "settled"))


def _places(repo, base):
    """Where a commit of the work tree restates a retired fact."""
    report = verify(f"{base}...{_commit(repo, 'work')}", repo=repo, ledger_dir="ctx",
                    max_findings=500)
    return sorted({row.location for row in report.findings
                   if row.code == "SUPERSEDED_REASSERTED"})


def _kill_after_retiring(repo, point):
    """One session states KEEP and another retires it. The first is then
    killed at ``point`` while it says KEEP again, event rows included."""
    out = _pack(repo, *ONE, KEEP)
    plain, keep = (next(row["fact_id"] for row in ledger_facts(load_session(str(out))[0])
                        if word in row["text"]) for word in ("plain", "billing_guard"))
    _pack(repo, _override(keep, MOVE, "new policy"), session="mover")
    base = _commit(repo, "retired")
    _crash(repo, point, *ONE, KEEP, _override(plain, reason=KEEP))
    assert _names(out, ".pending") == [GIST + ".pending", PENDING]
    return out, base


def _staged_row(out):
    return next(raw for raw in (out / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if ledger.STAGED in raw and "billing_guard" in raw)


def test_what_a_killed_checkpoint_left_reasserts_nothing(repo):
    """Neither the waiting text nor the copy set aside later is new text."""
    out, base = _kill_after_retiring(repo, "before_append")
    assert _staged_row(out)
    assert _places(repo, base) == []
    base = _git(repo, "rev-parse", "HEAD")
    journal_integrity.recover_pending(str(out))
    journal_integrity.settle_views(str(out))
    assert len(_names(out, ".aside-")) == 1
    assert _places(repo, base) == []


def test_a_killed_repack_of_the_same_text_reasserts_nothing(repo):
    """The .ctx holds the same bytes, so the waiting copy adds nothing."""
    out = _pack(repo, *ONE, KEEP)
    keep = next(row["fact_id"] for row in ledger_facts(load_session(str(out))[0])
                if "billing_guard" in row["text"])
    _pack(repo, _override(keep, MOVE, "new policy"), session="mover")
    base = _commit(repo, "retired")
    _crash(repo, "before_append", *ONE, KEEP)
    assert PENDING in _names(out, ".pending")
    assert _places(repo, base) == []


def test_text_the_journal_committed_is_still_checked(repo):
    """Regression pin: a pending file is the session's text from its row on."""
    _, base = _kill_after_retiring(repo, "before_replace")
    assert {"ctx/events.jsonl", f"ctx/{GIST}.pending", f"ctx/{PENDING}"} <= set(
        _places(repo, base))


@pytest.mark.parametrize("name", [
    PENDING, ASIDE, "notes/" + PENDING, "ctx/sub/" + PENDING, "ctx/sub/" + ASIDE,
    "ctx/" + CTX + ".aside-" + "0" * 64, "ctx/" + ASIDE + ".txt", "ctx/notes.pending",
    "ctx/latest-gist.md.pending", "events.jsonl", "ctx/sub/events.jsonl",
])
def test_a_file_that_only_looks_like_a_leftover_is_checked(repo, name):
    """It is the only hit, with real leftovers of a killed checkpoint beside it."""
    out, base = _kill_after_retiring(repo, "before_append")
    (out / ASIDE).write_bytes(KEEP.encode())  # its name is its sha256
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_staged_row(out) if name.endswith("events.jsonl") else KEEP,
                    encoding="utf-8")
    _git(repo, "add", name)
    assert _places(repo, base) == [name]


@pytest.mark.parametrize("name", ["ctx/" + PENDING, "ctx/events.jsonl"])
def test_a_line_that_looks_like_a_diff_header_hides_nothing(repo, name):
    """Git prints the first line as ``+++ b/<leftover>``."""
    out, base = _kill_after_retiring(repo, "before_append")
    text = KEEP if name.endswith(PENDING) else _staged_row(out)
    (repo / "tool.py").write_text(f"++ b/{name}\n{text}\n", encoding="utf-8")
    _git(repo, "add", "tool.py")
    assert _places(repo, base) == [name]


@pytest.mark.parametrize("change", ["unmarked", "committed"])
def test_other_event_rows_are_still_checked(repo, change):
    """Only a staged row without its journal row is left out."""
    out, base = _kill_after_retiring(repo, "before_append")
    row = json.loads(_staged_row(out))
    if change == "unmarked":
        del row[ledger.STAGED]
    else:
        last = next(item for item in _rows(out) if item["session"] == "printer")
        row.update({"checkpoint": last["sha256"][:12], ledger.STAGED: last["prev"]})
    with (out / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    assert _places(repo, base) == ["ctx/events.jsonl"]


def test_a_journal_row_cut_in_half_is_still_tampering(tmp_path):
    """Regression pin for a documented limit, and for the way out of it."""
    _pack(tmp_path, *ONE)
    out = _crash(tmp_path, "before_replace", *TWO)
    journal = (out / JOURNAL).read_bytes()
    first = journal.index(b"\n") + 1
    (out / JOURNAL).write_bytes(journal[:first + (len(journal) - first) // 2])
    assert verify_journal_integrity(out).issues == ("invalid journal row 2",)
    kept = tmp_path / "kept"
    shutil.copytree(out, kept)
    _pack(tmp_path, *TWO)
    assert verify_journal_integrity(out).issues == ("invalid journal row 2",)
    shutil.rmtree(out)
    kept.rename(out)
    (out / JOURNAL).write_bytes(journal[:first])
    _pack(tmp_path, *TWO)
    assert verify_journal_integrity(out).ok


@pytest.mark.parametrize("point", ["before_append", "before_replace"])
def test_a_killed_hook_leaves_redacted_text_in_the_project_ledger(
        tmp_path, monkeypatch, point):
    """Forward guard: the waiting files take the same way as the finished ones.
    The secret is one that only the later redaction rules know."""
    project, home = tmp_path / "proj", tmp_path / "home"
    (project / ".git").mkdir(parents=True)
    (project / "src").mkdir()
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(name, str(home))
    for name in ("CLAUDE_PROJECT_DIR", "CTXPACK_HOOK_SKIP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(project / "src")
    secret = "hunter" + "2x9"
    transcript = _transcript(
        tmp_path, *ONE, 'Decision: Store {"password": "' + secret + '"} in the vault.')
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "session_id": "printer", "cwd": str(project / "src"),
        "transcript_path": transcript})))
    with pytest.MonkeyPatch.context() as patch:
        _arm(point, _kill, patch.setattr)
        assert main(["hook", "session-end"]) == 0  # hooks survive anything
    out = project / ".claude" / "ctx"
    assert not (project / "src" / ".claude").exists()
    assert _names(out, ".pending") == [GIST + ".pending", PENDING]
    if point == "before_append":
        journal_integrity.recover_pending(str(out))
        assert len(_names(out, ".aside-")) == 1
    text = b"".join(path.read_bytes() for path in out.iterdir() if path.is_file())
    assert b"[REDACTED:" in text and secret.encode() not in text


def test_verify_warns_without_blocking_on_a_committed_crash(tmp_path, capsys, monkeypatch):
    """commit-ledger carries the pending file, so verify can tell the crash
    from tampering, and says so without failing the pull request."""
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "fixture@example.test")
    _git(tmp_path, "init", "-q")
    (tmp_path / ".ctx").mkdir()
    (tmp_path / ".ctx" / "contract.json").write_text("{}\n", encoding="utf-8")
    _pack(tmp_path, *ONE)
    _git(tmp_path, "add", "ctx", ".ctx")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")

    def commit():
        assert main(["commit-ledger", "--ledger", str(tmp_path / "ctx"),
                     "--repo", str(tmp_path)]) == 0
        return _git(tmp_path, "rev-parse", "HEAD")

    def check(start, end):
        capsys.readouterr()
        code = main(["verify", "--repo", str(tmp_path), "--ledger-dir", "ctx", "--ci",
                     "--contract", str(tmp_path / ".ctx" / "contract.json"),
                     "--range", f"{start}...{end}", "--format", "json"])
        rows = json.loads(capsys.readouterr().out)["findings"]
        return code, [(row["code"], row["severity"], row["evidence"]) for row in rows
                      if row["code"] in ("LEDGER_PENDING", "LEDGER_TAMPERED")]

    out = _crash(tmp_path, "before_replace", *TWO)
    crashed = commit()
    assert PENDING in _git(tmp_path, "ls-files", "ctx")
    assert check(base, crashed) == (0, [("LEDGER_PENDING", "warning", CTX)])
    _edit(out / CTX)
    edited = commit()
    assert check(crashed, edited) == (1, [("LEDGER_TAMPERED", "error", CTX)])
    _git(tmp_path, "checkout", "-q", crashed)
    _pack(tmp_path, *THREE)
    settled = commit()
    assert _names(out, ".pending") == []
    assert check(crashed, settled) == (0, [])


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
def test_linked_journal_leaves_the_pending_file_alone(tmp_path):
    """No journal can be trusted here, so recovery must not judge the file and
    readers must not use it."""
    out = _crash(tmp_path, "before_replace", *TWO)
    (out / JOURNAL).rename(tmp_path / "elsewhere")
    (out / JOURNAL).symlink_to(tmp_path / "elsewhere")
    assert ledger.committed_paths(str(out)) == {}
    with pytest.raises(ValueError, match="symbolic link"):
        _pack(tmp_path, *ONE, session="other")
    assert (out / PENDING).is_file()
