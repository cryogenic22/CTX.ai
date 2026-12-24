"""Generated session output carries no machine path.

The public-hygiene gate stops a contributor from adding a home-directory
path, a session scratch path or a session link to this repository. Output
CTX renders from a ledger is a second route for the same text: the
committed ledger holds rows written before the gate existed, and the
SessionStart hook or ``ctxpack session resume`` can print them into a
session, from where they can be pasted anywhere. These tests run each
surface on a copy of the committed ledger and scan what it prints with
``scan_text`` from scripts/check_public_hygiene.py, loaded by file path,
so the test and the gate cannot drift apart.

The fix is at render time only. Ledger rows are append-only and
hash-chained, so they are never rewritten.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.core import artifact_privacy
from ctxpack.core.artifact_privacy import scan_public_line

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / ".claude" / "ctx"


def _gate():
    spec = importlib.util.spec_from_file_location(
        "_public_hygiene_gate", ROOT / "scripts" / "check_public_hygiene.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GATE = _gate()


def _assert_clean(surface: str, text: str, tmp_path) -> None:
    path = tmp_path / f"{surface.replace(' ', '-')}.txt"
    path.write_text(text, encoding="utf-8")
    findings = GATE.scan_text(str(path), surface, GATE.Names())
    if findings:
        first = findings[0]
        lines = len({finding.line for finding in findings})
        pytest.fail(
            f"{surface} output has {lines} line(s) matching the public-hygiene "
            f"patterns ({first.category}, first at line {first.line}). The "
            "renderer must drop or redact machine paths at render time. Do "
            "not edit ledger rows.", pytrace=False)


@pytest.fixture()
def ledger(tmp_path):
    """A copy of the committed ledger, so the hook's receipts land there."""
    copy = tmp_path / "ctx"
    shutil.copytree(LEDGER, copy)
    return copy


def _run(args, tmp_path, stdin=""):
    home = tmp_path / "claude-home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(home),
               PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    proc = subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", *args],
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        env=env, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_ledger_copy_has_text_to_render(ledger):
    """Forward guard: the committed ledger is not empty, so the scans
    below read real output."""
    assert any(ledger.glob("session-*.ctx"))


def test_session_start_output_is_clean(ledger, tmp_path):
    """Red on 31ac024: the Claude Code SessionStart output listed 16
    home-directory paths from older ledger files. From d54b970 on it
    passes only because the 9,000-character cap leaves those rows out, so
    there it is a regression pin; ``test_session_start_redacts_paths_that_fit``
    covers paths that do fit."""
    out = _run(["hook", "session-start", "--out", str(ledger)], tmp_path,
               json.dumps({"session_id": "new", "cwd": str(tmp_path)}))
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert text.strip()
    _assert_clean("session start", text, tmp_path)


def test_session_resume_output_is_clean(ledger, tmp_path):
    """Red on d54b970: the startup gist ``ctxpack session resume`` appends
    listed 16 home-directory paths."""
    text = _run(["session", "resume", "--ledger", str(ledger)], tmp_path)
    assert "--- startup gist ---" in text
    _assert_clean("session resume", text, tmp_path)


@pytest.mark.xfail(strict=True, reason=(
    "As #83 directs, ctxpack brief is not changed here, since other tests "
    "pin its bytes (tests/test_step_brief.py, tests/test_session_start_cap.py); "
    "it still prints the 16 paths. This xfail turns red once a later "
    "change cleans it."))
def test_brief_output_is_clean(ledger, tmp_path):
    text = _run(["brief", "--ledger", str(ledger)], tmp_path)
    _assert_clean("brief", text, tmp_path)


def redact_public_text(text: str) -> str:
    redact = getattr(artifact_privacy, "redact_public_text", None)
    assert redact is not None, (
        "ctxpack/core/artifact_privacy.py has no redact_public_text(); "
        "rendered output needs one redactor built on the gate's patterns.")
    return redact(text)


# Built from parts, as in tests/test_public_hygiene.py, so this file adds
# no line the public-hygiene gate would flag.
S, B = "/", "\\"
FAKE_USER = "quokka" + "leak"
HOME = S + "home" + S + FAKE_USER + S + "proj" + S + "notes.md"
MAC_HOME = S + "Users" + S + FAKE_USER + S + "code" + S + "a.py"
WIN_HOME = "C:" + B + "Users" + B + FAKE_USER + B + "repo" + B + "b.py"
ROOT_HOME = " " + S + "root" + S + ".claude" + S + "projects"
SCRATCH = S + "tmp" + S + "claude-" + "0" + S + "s" + S + "x"
ENCODED = "-home-" + FAKE_USER + "-side-proj"
WIN_ENCODED = "C--Users-" + FAKE_USER + "-Documents-x"
SESSION_ID = "session" + "_01" + "Kq7" * 8
SESSION_URL = "https://claude.ai/code/" + SESSION_ID


def test_session_start_redacts_paths_that_fit(tmp_path):
    """Red on 2281157 (main before this change): a small ledger whose
    session edited files under a home directory listed those paths in the
    SessionStart output, since the brief fits the budget whole."""
    rows = [{
        "type": "user", "sessionId": "44444444-e",
        "timestamp": "2026-12-01T09:00:00Z", "isSidechain": False,
        "message": {"role": "user", "content": "fix the notes"},
    }, {
        "type": "assistant", "sessionId": "44444444-e",
        "timestamp": "2026-12-01T09:00:05Z", "isSidechain": False,
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Decision: keep the notes in one file."},
        ] + [{"type": "tool_use", "id": f"t{i}", "name": "Edit",
              "input": {"file_path": path}}
             for i, path in enumerate((HOME, MAC_HOME, WIN_HOME))]},
    }]
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    ledger = tmp_path / "small"
    run_checkpoint(str(transcript), str(ledger), as_of="2026-12-01")
    out = _run(["hook", "session-start", "--out", str(ledger)], tmp_path,
               json.dumps({"session_id": "new", "cwd": str(tmp_path)}))
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    _assert_clean("session start", text, tmp_path)
    # The rows are still there, with the user name gone.
    assert "proj" + S + "notes.md" in text
    assert FAKE_USER not in text


def test_session_resume_redacts_every_field(tmp_path):
    """Red on 2281157: a decision naming a home directory came back from
    ``session_resume`` (the CLI and MCP resume) with the path in it."""
    from ctxpack.agent.session_reader import session_resume

    rows = [{
        "type": "user", "sessionId": "55555555-f",
        "timestamp": "2026-12-01T09:00:00Z", "isSidechain": False,
        "message": {"role": "user", "content": "where do notes go"},
    }, {
        "type": "assistant", "sessionId": "55555555-f",
        "timestamp": "2026-12-01T09:00:05Z", "isSidechain": False,
        "message": {"role": "assistant", "content": [{"type": "text", "text":
            f"Decision: the notes live in {HOME} and nowhere else."}]},
    }]
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    ledger = tmp_path / "small"
    run_checkpoint(str(transcript), str(ledger), as_of="2026-12-01")
    result = session_resume(str(ledger))
    _assert_clean("session resume",
                  json.dumps(result, indent=2, ensure_ascii=False), tmp_path)
    assert any("~/proj/notes.md" in json.dumps(item)
               for item in result["decisions"])


def test_rendered_decisions_keep_their_meaning(tmp_path):
    """Red on b8b7df4, the first form of this change (and on f383f5b, where
    the name survived): ``~<name>/x`` was rendered as ``~/x``, which is the
    reader's own home, and an import and a rate lost a word the same way. The
    ES import and "~ten/day" are red on c344750, which replaced a word."""
    plain = ("always import '~bootstrap/scss/variables' first.",
             "run the sampler at ~half/day.",
             "import Foo from '~components/Foo' in every page.",
             "keep the rate at ~ten/day at most.")
    text = "\n".join("Decision: " + line for line in (
        *plain, f"always copy ~{FAKE_USER}/keys/notes.md before cleanup."))
    rows = [{
        "type": role, "sessionId": "66666666-a",
        "timestamp": "2026-12-01T09:00:00Z", "isSidechain": False,
        "message": {"role": role, "content": content},
    } for role, content in (
        ("user", "set the rules"),
        ("assistant", [{"type": "text", "text": text}]))]
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    ledger = tmp_path / "small"
    run_checkpoint(str(transcript), str(ledger), as_of="2026-12-01")
    start = json.loads(_run(
        ["hook", "session-start", "--out", str(ledger)], tmp_path,
        json.dumps({"session_id": "new", "cwd": str(tmp_path)})))
    for out in (start["hookSpecificOutput"]["additionalContext"],
                _run(["session", "resume", "--ledger", str(ledger)], tmp_path)):
        for line in plain:
            assert line.rstrip(".") in out
        assert "~<user>/keys/notes.md" in out
        assert "~/keys" not in out
        # The literals list still holds the path without its tilde: nothing
        # left in that value says its first part is a user name.
        assert "~" + FAKE_USER not in out


@pytest.mark.parametrize("raw, expected", [
    (HOME, "~/proj/notes.md"),
    (MAC_HOME, "~/code/a.py"),
    ("- " + WIN_HOME, "- ~" + B + "repo" + B + "b.py"),
    (ROOT_HOME, " ~/.claude/projects"),
    (SCRATCH, "<scratch>/s/x"),
    (SESSION_URL + " ok", "https://<session link> ok"),
    ("id " + SESSION_ID + ".", "id <session id>."),
    ("two " + HOME + " and " + WIN_HOME,
     "two ~/proj/notes.md and ~" + B + "repo" + B + "b.py"),
], ids=["home", "mac-home", "windows-home", "root-home", "scratch",
        "session-link", "session-id", "two-homes"])
def test_redaction_leaves_nothing_the_scan_reports(raw, expected):
    """Each kind the gate reports, other than a private name, is replaced,
    and never by something longer."""
    assert scan_public_line(raw)
    redacted = redact_public_text(raw)
    assert redacted == expected
    assert scan_public_line(redacted) == []
    assert len(redacted) < len(raw)


P = "<project dir>"


@pytest.mark.parametrize("raw, expected", [
    (ENCODED, P),
    ("in " + WIN_ENCODED + B + "memory", "in " + P + B + "memory"),
    ("see " + ENCODED + ", then " + WIN_ENCODED + ".",
     "see " + P + ", then " + P + "."),
    (S + "tmp" + S + "claude-" + "1000" + S + ENCODED + S + "abc",
     "<scratch>/" + P + "/abc"),
    (HOME[:HOME.index("proj")] + ".claude/projects/" + ENCODED + "/a.jsonl",
     "~/.claude/projects/" + P + "/a.jsonl"),
    ("-home-" + FAKE_USER + "-a.b-c/d", P + "/d"),
    ("ls ~" + FAKE_USER + S + "x", "ls ~<user>/x"),
    ("ls ~" + FAKE_USER + "/x https://example.com/~" + FAKE_USER + "/",
     "ls ~<user>/x https://example.com/~" + FAKE_USER + "/"),
    # Each replacement uncovers the next match.
    (ENCODED + S + "root" + S + "x", P + "~/x"),
    ("-home-" + "a-b" + "https://example.com/" + ENCODED,
     P + "https://example.com/" + ENCODED),
], ids=["encoded", "windows", "two", "scratch", "under-a-home", "dotted", "tilde-user",
        "tilde-in-url", "uncovered-root", "url-stays-masked"])
def test_encoded_project_names_are_redacted_whole(raw, expected):
    """Red on f383f5b: the user name survived in every one of these. The
    encoding loses where the name ends, so the whole segment goes."""
    assert scan_public_line(raw)
    redacted = redact_public_text(raw)
    assert redacted == expected
    assert scan_public_line(redacted) == []
    assert redact_public_text(redacted) == redacted


@pytest.mark.parametrize("before", [
    "import\n'", "import '\n", "url(\n", "require(\n'", "@use\r\n'",
    "import Foo\nfrom '", "import Foo from\n'", "import {\na } from '",
])
def test_an_import_does_not_reach_across_a_line_break(before):
    """The first five are red on c344750: the redactor kept a name that the
    gate, which reads single lines, reports. The rest are forward guards."""
    raw = before + "~" + FAKE_USER + S + "x'"
    assert scan_public_line(raw.split("\n")[-1])
    assert redact_public_text(raw) == before + "~<user>/x'"


def test_redaction_is_clean_and_idempotent_on_glued_text():
    """Red on f383f5b: joined fragments left findings behind, since one
    replacement can uncover another. Seeded, so the cases never change."""
    parts = (S, B, "-", " ", "home", "Users", "dev", "~", "~" + FAKE_USER,
             HOME, WIN_HOME, ENCODED, WIN_ENCODED, SCRATCH, SESSION_URL,
             S + "root" + S, "https://", "https://a.b/", ".", '"', "<", ">")
    pick = random.Random(89)
    for _ in range(20_000):
        raw = "".join(pick.choice(parts) for _ in range(pick.randint(2, 8)))
        redacted = redact_public_text(raw)
        assert scan_public_line(redacted) == [], raw
        assert redact_public_text(redacted) == redacted, raw


@pytest.mark.parametrize("raw", [
    "-home-dev-proj" + S + "abc",
    "-Users-Dev-proj",
    "import '~bootstrap/scss/variables' first",
    "import {\n  a,\n} from '~pkg/x'",
    "run the sampler at ~half/day",
    "from-home-office",
    "run --home-dir x",
    "-home-<name>-proj",
    "~/notes",
    S + "home" + S + "dev" + S + "repo",
    S + "home" + S + "<user>" + S + "x",
    "https://example.com" + S + "home" + S + "someone" + S,
    "relative" + S + "home" + "work.md",
    "ctxpack" + S + "cli" + S + "main.py",
], ids=["encoded-fictional", "encoded-fictional-case", "package-import",
        "import-over-lines",
        "rate", "prose", "flag", "encoded-placeholder",
        "plain-tilde", "fictional-user", "placeholder", "inside-a-url", "relative",
        "repo-path"])
def test_redaction_keeps_what_the_scan_allows(raw):
    """Text the gate does not report is left as it is. The encoded, tilde,
    import and rate rows are forward guards: f383f5b had no such patterns."""
    assert scan_public_line(raw) == []
    assert redact_public_text(raw) == raw
