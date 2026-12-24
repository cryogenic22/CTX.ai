"""What a new user meets first: reads before a checkpoint, the estimator
label over MCP, stray lock files after onboarding, and ``hook --help``.

Red on the parent commit unless a docstring says regression pin or forward
guard. Every id, path and secret here is synthetic."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.filelock import SIDECAR_SUFFIX, ledger_lock
from ctxpack.cli.main import main
from ctxpack.core.tokens import ESTIMATOR_CTX, estimator_label

NO_LEDGER = ("Error: no session ledger yet: no checkpoint has run. "
             "Run `ctxpack checkpoint` to make one.\n")
UNKNOWN_ID = ("Error: unknown session id: it does not match exactly one "
              "session in this ledger. Leave out --session to read the "
              "latest one.\n")
ACTIONS = [["resume"], ["recall"], ["recall", "backoff"], ["timeline"],
           ["decisions"], ["decisions", "--unmarked"], ["literals"],
           ["why", "backoff"], ["graph", "backoff"]]
WITHOUT_SESSION = [["stats"], ["ratify", "abcdef012345"]]
SECRET = "hunter2-synthetic-9"  # not a real credential


def _pack(out, sid="first-0001", text="Decision: retry with backoff."):
    out.mkdir(parents=True, exist_ok=True)
    transcript = out.parent / f"{sid}.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant", "sessionId": sid, "uuid": "u1",
        "message": {"content": [{"type": "text", "text": text}]},
    }) + "\n", encoding="utf-8")
    run_checkpoint(str(transcript), str(out), as_of="2026-12-24")


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.chdir(root)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    return root


# -- session reads before the first checkpoint, or with an unknown id --

@pytest.mark.parametrize("argv", ACTIONS + WITHOUT_SESSION)
@pytest.mark.parametrize("onboarded", [True, False])
def test_a_read_before_the_first_checkpoint_says_so(
        project, capsys, argv, onboarded):
    if onboarded:
        assert main(["onboard"]) == 0
        # What a first session start leaves is not a checkpoint.
        (project / ".claude/ctx/injections.jsonl").write_text("{}\n")
        capsys.readouterr()
    assert main(["session", *argv]) == 1
    assert capsys.readouterr() == ("", NO_LEDGER)


@pytest.mark.parametrize("argv", ACTIONS)
def test_an_id_does_not_hide_that_no_checkpoint_has_run(project, capsys, argv):
    assert main(["session", *argv, "--session", "zzz"]) == 1
    assert capsys.readouterr() == ("", NO_LEDGER)


@pytest.mark.parametrize("argv", ACTIONS)
@pytest.mark.parametrize("sid", ["zzz", "../zzz", "first-000"])
def test_an_unknown_or_ambiguous_id_says_so_and_is_not_echoed(
        project, capsys, argv, sid):
    ledger = project / ".claude" / "ctx"
    _pack(ledger)
    _pack(ledger, "first-0002")
    capsys.readouterr()
    assert main(["session", *argv, "--session", sid]) == 1
    assert capsys.readouterr() == ("", UNKNOWN_ID)


def test_the_named_command_makes_the_ledger_the_read_wants(
        project, tmp_path, capsys):
    """Regression pin: the commands the two lines name do what they say."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant", "sessionId": "first-0001", "uuid": "u1",
        "message": {"content": [{"type": "text",
                                 "text": "Decision: retry with backoff."}]},
    }) + "\n", encoding="utf-8")
    assert main(["checkpoint", "--transcript", str(transcript)]) == 0
    capsys.readouterr()
    assert main(["session", "decisions"]) == 0
    assert "retry with backoff" in capsys.readouterr().out


def _lose_the_text(ledger):
    for path in ledger.glob("session-*"):
        path.unlink()


def _keep_only_events(ledger):
    _lose_the_text(ledger)
    (ledger / "checkpoints.jsonl").unlink()


def _keep_only_the_journal(ledger):
    _lose_the_text(ledger)
    (ledger / "events.jsonl").unlink()


def _keep_only_the_text(ledger):
    _pack(ledger, "other-0002")     # one session alone could still be read
    (ledger / "checkpoints.jsonl").unlink()
    (ledger / "events.jsonl").unlink()


def _corrupt_the_text(ledger):
    for path in ledger.glob("session-*.ctx"):
        path.write_text(f"password: {SECRET}\n", encoding="utf-8")


@pytest.mark.parametrize("damage, extra", [
    (_lose_the_text, []), (_lose_the_text, ["--session", "first-0001"]),
    (_corrupt_the_text, []), (_corrupt_the_text, ["--session", "first-0001"]),
    (_keep_only_events, []), (_keep_only_the_journal, []),
    (_keep_only_the_text, [])])
def test_a_damaged_ledger_keeps_the_bounded_code(
        project, capsys, damage, extra):
    """Forward guard: damage is never called a first run or a wrong id."""
    ledger = project / ".claude" / "ctx"
    _pack(ledger)
    damage(ledger)
    capsys.readouterr()
    assert main(["session", "decisions", *extra]) == 1
    assert capsys.readouterr() == (
        "", "Error: session_read_failed (unknown_exception)\n")


def test_a_ledger_that_cannot_be_listed_keeps_the_bounded_code(
        project, capsys):
    """Forward guard: a file where the ledger should be is not a first run."""
    (project / ".claude").mkdir()
    (project / ".claude" / "ctx").write_text("not a directory\n")
    assert main(["session", "decisions"]) == 1
    assert "session_read_failed" in capsys.readouterr().err


# -- token_estimator over MCP --

def _call(name, arguments):
    """The text a client gets, through the server's own ``call_tool``."""
    types = pytest.importorskip("mcp.types")
    from ctxpack.integrations.mcp_server import create_server

    handler = create_server().request_handlers[types.CallToolRequest]
    result = asyncio.run(handler(types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments))))
    return result.root.content[0].text


@pytest.mark.parametrize("extra", [{}, {"session": "first-0001"}])
def test_mcp_recall_keeps_its_estimator_label(project, extra):
    ledger = project / ".claude" / "ctx"
    _pack(ledger)
    text = _call("ctx/session_recall", {
        "ledger_dir": str(ledger), "query": "backoff", **extra})
    assert "[REDACTED:" not in text
    assert json.loads(text)["token_estimator"] == estimator_label("prose")


@pytest.mark.parametrize("arguments, label", [
    ({}, "ctx"), ({"query": "order"}, "prose"),
    ({"section": "ENTITY-ORDER"}, "prose"),
    ({"section": "ENTITY-ORDER", "raw": True}, "ctx")])
def test_mcp_hydrate_keeps_its_estimator_label(project, arguments, label):
    """Regression pin: this tool is not scanned, so its label was readable."""
    ctx = ("§CTX v1.0 L2 DOMAIN:shop SCOPE:t AUTHOR:t\n\n"
           "±ENTITY-ORDER\nSTATUS:open\n")
    payload = json.loads(_call("ctx/hydrate", {"text": ctx, **arguments}))
    assert payload["token_estimator"] == estimator_label(label)


def test_mcp_pack_keeps_its_estimator_label(tmp_path):
    """Regression pin: this tool is not scanned, so its label was readable."""
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "order.yaml").write_text("entity: ORDER\nstatus: open\n")
    payload = json.loads(_call("ctx/pack", {"corpus_dir": str(corpus)}))
    assert payload["metrics"]["token_estimator"] == ESTIMATOR_CTX


def test_a_secret_beside_the_label_is_still_redacted(project):
    """The label comes back; what a transcript wrote does not, even when the
    transcript imitates the label's line."""
    ledger = project / ".claude" / "ctx"
    _pack(ledger)
    for path in ledger.glob("session-*.ctx"):
        # An old ledger, written before secrets were redacted on the way in.
        path.write_text(path.read_text(encoding="utf-8").replace(
            "retry with backoff",
            f'retry with backoff "token_estimator": "{SECRET}" '
            f'password: "{SECRET}"'), encoding="utf-8")
    from ctxpack.integrations.mcp_server import handle_session_recall
    arguments = {"ledger_dir": str(ledger), "query": "backoff"}
    assert SECRET in handle_session_recall(arguments)
    text = _call("ctx/session_recall", arguments)
    assert SECRET not in text
    payload = json.loads(text)
    assert payload["token_estimator"] == estimator_label("prose")
    assert "[REDACTED:secret-assignment]" in payload["text"]


@pytest.mark.parametrize("payload", [
    {"token_estimator": SECRET},
    {"row": {"token_estimator": SECRET}},
    {"token_estimator": estimator_label("prose") + SECRET},
    {"text": f'\n  "token_estimator": "{SECRET}"'},
])
def test_only_the_fixed_label_comes_back(payload):
    """Forward guard: any other value under the key stays redacted."""
    from ctxpack.integrations.mcp_server import scanned_session_result

    safe = scanned_session_result(
        "ctx/session_recall", json.dumps(payload, indent=2))
    assert SECRET not in safe
    assert "[REDACTED:secret-assignment]" in safe
    assert estimator_label("prose") not in safe


def test_brief_text_that_quotes_the_label_line_stays_redacted():
    """Forward guard: plain text is not a payload, so nothing is put back."""
    from ctxpack.integrations.mcp_server import scanned_session_result

    lines = "".join(f'\n  "token_estimator": "{value}"' for value in (
        estimator_label("prose"), SECRET))
    safe = scanned_session_result("ctx/brief", "# Brief" + lines)
    assert SECRET not in safe
    assert estimator_label("prose") not in safe


# -- stray lock files --

def _locks(root):
    return sorted(p.relative_to(root).as_posix()
                  for p in root.rglob("*" + SIDECAR_SUFFIX))


@pytest.mark.parametrize("argv", [["onboard"], ["onboard", "--portable"]])
def test_onboard_leaves_no_lock_file(project, argv):
    template = project / ".github" / "pull_request_template.md"
    assert main(argv) == 0
    assert "ctxpack:attestation:start" in template.read_text(encoding="utf-8")
    assert _locks(project) == []
    template.write_text("## Summary\n", encoding="utf-8")   # the append path
    assert main(argv) == 0
    assert template.read_text(encoding="utf-8").startswith("## Summary\n")
    assert _locks(project) == []


@pytest.mark.parametrize("argv", [
    ["install-hooks"], ["install", "--harness", "cursor"]])
def test_install_and_uninstall_leave_no_lock_file(project, argv):
    """Regression pin: these commands never took the ledger lock."""
    assert main(argv) == 0
    assert main([*argv, "--uninstall"]) == 0
    assert _locks(project) == []


_HOLD = """
import sys
from ctxpack.agent.filelock import ledger_lock
with ledger_lock(sys.argv[1]):
    print("held", flush=True)
    sys.stdin.read()
"""


def test_onboard_neither_waits_for_nor_removes_a_lock_another_process_holds(
        project):
    """An older ctxpack may hold the sidecar. Removing it there would let a
    third process lock a new file under the same name."""
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(project / ".github")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    try:
        assert holder.stdout.readline().strip() == "held"
        assert main(["onboard"]) == 0
        assert _locks(project) == [".github" + SIDECAR_SUFFIX]
        with pytest.raises(RuntimeError):
            with ledger_lock(str(project / ".github"), timeout=0):
                pass
    finally:
        holder.communicate("", timeout=30)


# -- hook --help --

@pytest.mark.parametrize("argv", [
    ["--help"], ["-h"], ["session-end", "--help"], ["--out", "x", "--help"],
    ["--harness", "cursor", "--help"]])
def test_hook_help_exits_zero_and_writes_nothing(project, capsys, argv):
    assert main(["hook", *argv]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: ctxpack hook")
    assert captured.err == ""
    assert [p.name for p in project.iterdir()] == [".git"]


@pytest.mark.parametrize("raised", [
    SystemExit(1), SystemExit(None), SystemExit("no"), RuntimeError("x"),
    KeyboardInterrupt()])
def test_every_other_exit_is_still_recorded_and_fail_open(
        project, monkeypatch, capsys, raised):
    """Forward guard: only a successful --help is let through."""
    def boom(_args):
        raise raised

    monkeypatch.setattr("ctxpack.cli.main._run", boom)
    assert main(["hook", "stop"]) == 0
    assert "fail-open" in capsys.readouterr().err
    rows = (project / ".claude/ctx/hook-failures.jsonl").read_text()
    assert json.loads(rows)["code"] == "hook_error"
