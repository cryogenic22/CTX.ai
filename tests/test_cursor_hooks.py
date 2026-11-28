"""Cursor hook install, uninstall, and session-start output.

Fixtures are synthetic. Claude Code install and hook stdout stay on
their existing path: these tests assert that path is unchanged when
--harness is omitted.
"""

import io
import json

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.cursor_hooks import (
    remove_brief_rule,
    render_brief_rule,
    write_brief_rule,
)
from ctxpack.cli.main import main


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                    encoding="utf-8")
    return str(path)


def _tiny_transcript(tmp_path):
    rows = [{"type": "user", "sessionId": "sess-cursor", "uuid": "u1",
             "message": {"content":
                         "Ship the fix. Do not bump the major version."}}]
    return _write_jsonl(tmp_path / "tiny.jsonl", rows)


def _commands(hooks):
    out = {}
    for event, items in hooks.items():
        out[event] = [item.get("command", "") for item in items
                      if isinstance(item, dict)]
    return out


def test_cursor_install_merges_and_is_idempotent(tmp_path):
    hooks_path = tmp_path / ".cursor" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    original = {
        "version": 1,
        "extra": {"keep": True},
        "hooks": {
            "afterFileEdit": [{"command": ".cursor/hooks/format.sh"}],
            "sessionStart": [
                {"command": ".cursor/hooks/mine.sh"},
                {"command": "python -m ctxpack.cli.main hook session-start"},
            ],
            "preCompact": "not-a-list",
        },
    }
    # preCompact is not a list: refuse, leave bytes alone
    hooks_path.write_text(json.dumps(original), encoding="utf-8")
    before = hooks_path.read_bytes()
    rc = main(["install", "--harness", "cursor", "--project-dir", str(tmp_path)])
    assert rc == 1
    assert hooks_path.read_bytes() == before
    assert not (tmp_path / ".claude" / "settings.json").exists()

    original["hooks"]["preCompact"] = [{"command": ".cursor/hooks/audit.sh"}]
    hooks_path.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    assert main(["install", "--harness", "cursor",
                 "--project-dir", str(tmp_path)]) == 0
    first = hooks_path.read_bytes()
    assert main(["install-hooks", "--harness", "cursor",
                 "--project-dir", str(tmp_path)]) == 0
    assert hooks_path.read_bytes() == first

    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["extra"] == {"keep": True}
    commands = _commands(data["hooks"])
    assert commands["afterFileEdit"] == [".cursor/hooks/format.sh"]
    assert commands["preCompact"][0] == ".cursor/hooks/audit.sh"
    assert len(commands["sessionStart"]) == 2
    assert commands["sessionStart"][0] == ".cursor/hooks/mine.sh"
    assert commands["sessionStart"][1].endswith(
        "hook session-start --harness cursor")
    joined = " ".join(commands["sessionStart"])
    assert joined.count("ctxpack.cli.main hook") == 1
    for event, arg in (
            ("sessionEnd", "session-end"),
            ("preCompact", "pre-compact"),
            ("stop", "stop")):
        ctx = [c for c in commands[event] if "ctxpack.cli.main hook" in c]
        assert len(ctx) == 1
        assert ctx[0].endswith(f"hook {arg} --harness cursor")
    ignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert ".cursor/rules/ctxpack-brief.mdc" in ignore.splitlines()


def test_cursor_install_refuses_unparseable_json(tmp_path):
    path = tmp_path / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text("{", encoding="utf-8")
    before = path.read_bytes()
    assert main(["install", "--harness", "cursor",
                 "--project-dir", str(tmp_path)]) == 1
    assert path.read_bytes() == before


def test_cursor_uninstall_removes_only_ctxpack(tmp_path):
    assert main(["install", "--harness", "cursor",
                 "--project-dir", str(tmp_path)]) == 0
    path = tmp_path / ".cursor" / "hooks.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["afterFileEdit"] = [{"command": ".cursor/hooks/format.sh"}]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    rule = write_brief_rule(str(tmp_path), "Decision: keep the brief rule.")
    assert rule and "alwaysApply: true" in open(rule, encoding="utf-8").read()

    assert main(["install", "--harness", "cursor", "--uninstall",
                 "--project-dir", str(tmp_path)]) == 0
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "sessionStart" not in data["hooks"]
    assert data["hooks"]["afterFileEdit"][0]["command"].endswith("format.sh")
    assert not (tmp_path / ".cursor" / "rules" / "ctxpack-brief.mdc").exists()
    snapshot = path.read_bytes()
    assert main(["install", "--harness", "cursor", "--uninstall",
                 "--project-dir", str(tmp_path)]) == 0
    assert path.read_bytes() == snapshot


def test_uninstall_keeps_user_text_around_the_brief_block(tmp_path):
    text = render_brief_rule("brief body")
    text = text.replace("---\n", "---\n# user note\n", 1)
    path = tmp_path / ".cursor" / "rules" / "ctxpack-brief.mdc"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    assert remove_brief_rule(str(tmp_path)) is True
    kept = path.read_text(encoding="utf-8")
    assert "brief body" not in kept
    assert "# user note" in kept
    assert "ctxpack:cursor-brief" not in kept


def test_claude_install_does_not_write_cursor_hooks(tmp_path):
    assert main(["install-hooks", "--project-dir", str(tmp_path)]) == 0
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(
        encoding="utf-8"))
    assert "PreCompact" in settings["hooks"]
    assert "SessionStart" in settings["hooks"]
    assert not (tmp_path / ".cursor" / "hooks.json").exists()
    assert main(["install", "--harness", "claude", "--uninstall",
                 "--project-dir", str(tmp_path)]) == 0
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(
        encoding="utf-8"))
    assert settings.get("hooks", {}) == {}


def test_cursor_session_start_emits_additional_context_and_rule(
        tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    transcript = _tiny_transcript(tmp_path)
    out = repo / ".claude" / "ctx"
    run_checkpoint(transcript, str(out), as_of="2026-11-28")
    monkeypatch.chdir(other)
    payload = {
        "cwd": str(other),
        "workspace_roots": [str(repo)],
        "conversation_id": "conv-cursor-1",
        "hook_event_name": "sessionStart",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", "session-start", "--harness", "cursor",
                 "--out", ".claude/ctx"]) == 0
    raw = capsys.readouterr().out
    body = json.loads(raw)
    assert "hookSpecificOutput" not in body
    gist = body["additional_context"]
    assert "Do not bump the major version." in gist
    rule = (repo / ".cursor" / "rules" / "ctxpack-brief.mdc").read_text(
        encoding="utf-8")
    assert "alwaysApply: true" in rule
    assert "Do not bump the major version." in rule
    assert "ctxpack:cursor-brief:start" in rule
    first = (repo / ".cursor" / "rules" / "ctxpack-brief.mdc").read_bytes()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", "session-start", "--harness", "cursor",
                 "--out", ".claude/ctx"]) == 0
    assert (repo / ".cursor" / "rules" / "ctxpack-brief.mdc").read_bytes() == first
    # the ledger was anchored to the workspace root, not the other cwd
    assert out.is_dir()
    assert not (other / ".claude").exists()


def test_cursor_stop_uses_transcript_env_and_refreshes_rule(
        tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    transcript = _tiny_transcript(repo)
    monkeypatch.setenv("CURSOR_TRANSCRIPT_PATH", transcript)
    monkeypatch.setenv("CURSOR_PROJECT_DIR", str(repo))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "hook_event_name": "stop",
        "conversation_id": "conv-cursor-2",
    })))
    assert main(["hook", "stop", "--harness", "cursor",
                 "--out", ".claude/ctx"]) == 0
    err = capsys.readouterr().err
    assert "ctxpack checkpoint:" in err
    rule = (repo / ".cursor" / "rules" / "ctxpack-brief.mdc").read_text(
        encoding="utf-8")
    assert "Do not bump the major version." in rule
    assert (repo / ".claude" / "ctx").is_dir()


def test_cursor_hook_file_edges(tmp_path):
    from ctxpack.agent.cursor_hooks import (
        ensure_brief_gitignored,
        install_cursor_hooks,
        uninstall_cursor_hooks,
        write_brief_rule,
    )

    path = tmp_path / ".cursor" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    assert install_cursor_hooks(
        str(tmp_path), {"sessionStart": "python -m ctxpack.cli.main hook x"}
    ) is None
    assert path.read_text(encoding="utf-8") == "[]"
    path.write_text('{"hooks": []}\n', encoding="utf-8")
    assert uninstall_cursor_hooks(str(tmp_path)) is None
    assert path.read_text(encoding="utf-8") == '{"hooks": []}\n'
    assert uninstall_cursor_hooks(str(tmp_path / "absent")) == ""

    assert write_brief_rule(str(tmp_path), " \n") is None
    loose = tmp_path / ".cursor" / "rules" / "ctxpack-brief.mdc"
    loose.parent.mkdir(parents=True, exist_ok=True)
    loose.write_text("user preface\n", encoding="utf-8")
    write_brief_rule(str(tmp_path), "kept brief")
    text = loose.read_text(encoding="utf-8")
    assert text.startswith("user preface\n")
    assert "kept brief" in text

    ignore = tmp_path / ".gitignore"
    ignore.write_text("README.md")
    ensure_brief_gitignored(str(tmp_path))
    once = ignore.read_text(encoding="utf-8")
    assert once.endswith(".cursor/rules/ctxpack-brief.mdc\n")
    ensure_brief_gitignored(str(tmp_path))
    assert ignore.read_text(encoding="utf-8") == once


def test_claude_session_start_stdout_shape_unchanged(tmp_path, monkeypatch,
                                                     capsys):
    transcript = _tiny_transcript(tmp_path)
    out = tmp_path / "ctx"
    run_checkpoint(transcript, str(out), as_of="2026-11-28")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path),
        "session_id": "sess-claude",
        "transcript_path": transcript,
    })))
    assert main(["hook", "session-start", "--out", str(out)]) == 0
    body = json.loads(capsys.readouterr().out)
    assert "additional_context" not in body
    assert "Do not bump the major version." in body["hookSpecificOutput"][
        "additionalContext"]
    assert not (tmp_path / ".cursor").exists()
