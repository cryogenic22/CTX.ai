"""One ledger per project, wherever the agent has changed directory to.

A hook payload's ``cwd`` follows the agent's ``cd``. Tests are red on the
parent commit unless their docstring calls them a regression pin or a
forward guard. Repositories are faked with a bare ``.git`` marker.
"""

from __future__ import annotations

import io
import json
import os

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.hook_failures import read_hook_failures
from ctxpack.agent.ledger_root import default_read_ledger, resolve_ledger_root
from ctxpack.cli.main import main

LEDGER = os.path.join(".claude", "ctx")


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    """No project variable from an outer session, no real home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    for name in ("CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR", "CTXPACK_HOOK_SKIP"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / "src" / "sub dir").mkdir(parents=True)
    return root


def _transcript(tmp_path, sid, text):
    path = tmp_path / f"{sid}.jsonl"
    path.write_text(json.dumps({
        "type": "user", "sessionId": sid, "uuid": f"u-{sid}",
        "timestamp": "2026-01-02T03:04:05Z",
        "message": {"content": text}}) + "\n", encoding="utf-8")
    return path


def _hook(monkeypatch, event, cwd, transcript=None, sid="next-session", extra=()):
    payload = {"session_id": sid}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", event, *extra]) == 0


def _seed(tmp_path, directory, sid, text):
    out = directory / LEDGER
    run_checkpoint(str(_transcript(tmp_path, sid, text)), str(out))
    return out


def _ledgers(top):
    return sorted(os.path.relpath(base, top).replace(os.sep, "/")
                  for base, dirs, _files in os.walk(top)
                  if base.replace(os.sep, "/").endswith(".claude/ctx"))


@pytest.mark.parametrize("via", ["env", "walk"])
@pytest.mark.parametrize("event", ["pre-compact", "stop", "session-end"])
def test_checkpoint_hooks_write_the_project_ledger(
        tmp_path, project, monkeypatch, event, via):
    if via == "env":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    _hook(monkeypatch, event, project / "src" / "sub dir", transcript, "sess-one")
    assert _ledgers(project) == [".claude/ctx"]
    assert "Fridays" in (project / LEDGER / "latest-gist.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("via", ["env", "walk"])
def test_session_start_reads_the_project_ledger(
        tmp_path, project, monkeypatch, capsys, via):
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    if via == "env":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    capsys.readouterr()
    _hook(monkeypatch, "session-start", project)
    at_root = capsys.readouterr().out
    _hook(monkeypatch, "session-start", project / "src" / "sub dir")
    assert "Fridays" in at_root
    assert capsys.readouterr().out == at_root
    assert _ledgers(project) == [".claude/ctx"]


def test_project_dir_works_without_a_repository(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    (plain / "deep").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(plain))
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    _hook(monkeypatch, "session-end", plain / "deep", transcript, "sess-one")
    assert _ledgers(plain) == [".claude/ctx"]


def test_project_dir_that_does_not_contain_the_cwd_is_ignored(
        tmp_path, project, monkeypatch):
    """Forward guard: a variable left by an outer session names another
    project. ``proj-two`` also shares its name prefix."""
    other = tmp_path / "proj-two"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    _hook(monkeypatch, "session-end", other, transcript, "sess-one")
    assert _ledgers(other) == [".claude/ctx"]
    assert _ledgers(project) == []


@pytest.mark.parametrize("git_is_file", [True, False])
@pytest.mark.parametrize("via", ["env", "walk"])
def test_nested_repository_keeps_its_own_ledger(
        tmp_path, project, monkeypatch, git_is_file, via):
    """The write never lands in the parent, and lands at the nested root."""
    nested = project / ".claude" / "worktrees" / "topic"
    (nested / "src").mkdir(parents=True)
    if git_is_file:
        (nested / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    else:
        (nested / ".git").mkdir()
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    if via == "env":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    before = (project / LEDGER / "checkpoints.jsonl").read_bytes()
    transcript = _transcript(tmp_path, "sess-two", "Never edit the lockfile.")
    _hook(monkeypatch, "session-end", nested / "src", transcript, "sess-two")
    assert _ledgers(project) == [".claude/ctx", ".claude/worktrees/topic/.claude/ctx"]
    assert (project / LEDGER / "checkpoints.jsonl").read_bytes() == before


@pytest.mark.parametrize("via", ["env", "walk"])
def test_stray_ledger_does_not_hide_the_project_ledger(
        tmp_path, project, monkeypatch, capsys, via):
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    stray = _seed(tmp_path, project / "src", "sess-old", "Never edit the lockfile.")
    before = {p.name: p.read_bytes() for p in sorted(stray.iterdir())}
    if via == "env":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    capsys.readouterr()
    _hook(monkeypatch, "session-start", project / "src")
    out = capsys.readouterr().out
    assert "Fridays" in out and "lockfile" not in out
    assert {p.name: p.read_bytes() for p in sorted(stray.iterdir())} == before


def test_onboarded_subfolder_keeps_its_ledger(tmp_path, project, monkeypatch):
    """A monorepo package with its own ctxpack settings is not a stray."""
    pkg = project / "pkg"
    (pkg / "src").mkdir(parents=True)
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    _seed(tmp_path, pkg, "sess-two", "Never edit the lockfile.")
    settings = pkg / ".claude" / "settings.json"
    settings.write_text('{"permissions": {}}', encoding="utf-8")
    assert resolve_ledger_root(str(pkg / "src")) == os.path.realpath(project)
    settings.write_text('{"hooks": "python -m ctxpack hook stop"}', encoding="utf-8")
    assert resolve_ledger_root(str(pkg / "src")) == os.path.realpath(pkg)
    transcript = _transcript(tmp_path, "sess-new", "Never rename the table.")
    _hook(monkeypatch, "session-end", pkg / "src", transcript, "sess-new")
    assert _ledgers(project) == [".claude/ctx", "pkg/.claude/ctx"]


def test_no_climb_outside_a_repository(tmp_path, monkeypatch):
    """Forward guard: a ledger planted in a shared parent is not adopted."""
    shared = tmp_path / "shared"
    (shared / "work").mkdir(parents=True)
    _seed(tmp_path, shared, "sess-one", "Never deploy on Fridays.")
    assert resolve_ledger_root(str(shared / "work")) == str(shared / "work")


def test_home_repository_is_not_a_project(tmp_path):
    """Forward guard: tracked dotfiles do not make home the ledger root."""
    home = tmp_path / "home"
    (home / ".git").mkdir()
    (home / ".claude" / "ctx").mkdir(parents=True)
    work = home / "work"
    work.mkdir()
    assert resolve_ledger_root(str(work)) == str(work)


def test_absolute_out_is_unchanged(tmp_path, project, monkeypatch):
    """Regression pin."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    out = tmp_path / "elsewhere"
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    _hook(monkeypatch, "session-end", project / "src", transcript, "sess-one",
          extra=["--out", str(out)])
    assert (out / "latest-gist.md").is_file()
    assert _ledgers(project) == []


def test_cursor_ignores_the_claude_project_dir(tmp_path, project, monkeypatch):
    """Regression pin: Cursor anchors to the workspace root it names."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "conversation_id": "sess-one", "transcript_path": str(transcript),
        "workspace_roots": [str(project / "src")]})))
    assert main(["hook", "session-end", "--harness", "cursor"]) == 0
    assert _ledgers(project) == ["src/.claude/ctx"]


def test_capture_config_comes_from_the_project_root(tmp_path, project, monkeypatch):
    (project / "ctxpack.toml").write_text(
        '[capture]\nignore_turn_prefixes = ["Never deploy"]\n', encoding="utf-8")
    monkeypatch.chdir(project / "src")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("".join(json.dumps({
        "type": "user", "sessionId": "sess-one", "uuid": f"u{i}",
        "message": {"content": text}}) + "\n" for i, text in enumerate(
            ["Never deploy on Fridays.", "Never edit the lockfile."])),
        encoding="utf-8")
    _hook(monkeypatch, "session-end", project / "src", transcript, "sess-one")
    gist = (project / LEDGER / "latest-gist.md").read_text(encoding="utf-8")
    assert "lockfile" in gist
    assert "Fridays" not in gist


def test_capture_coverage_scans_the_project_root(tmp_path, project, monkeypatch):
    seen = []

    def spy(scan_root, out_dir, **_kwargs):
        seen.append((scan_root, out_dir))
        raise RuntimeError("stop here")

    monkeypatch.setattr("ctxpack.agent.backfill.capture_coverage", spy)
    _hook(monkeypatch, "session-start", project / "src")
    root = os.path.realpath(project)
    assert seen == [(root, os.path.join(root, ".claude/ctx"))]


def test_a_crashed_hook_records_its_failure_in_the_project_ledger(
        project, monkeypatch):
    monkeypatch.chdir(project / "src")
    assert main(["hook", "no-such-event"]) == 0  # argparse exits, the guard records
    assert _ledgers(project) == [".claude/ctx"]
    assert [r["code"] for r in read_hook_failures(str(project / LEDGER))] == ["hook_error"]


@pytest.mark.parametrize("command", [
    ["session", "resume"], ["session", "timeline"], ["brief"], ["prompt-wrap"]])
def test_read_commands_find_the_project_ledger(
        tmp_path, project, monkeypatch, capsys, command):
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    capsys.readouterr()
    monkeypatch.chdir(project / "src")
    assert main(command) == 0
    captured = capsys.readouterr()
    assert "Fridays" in captured.out
    assert "note:" not in captured.err


def test_read_command_prefers_the_current_directory_and_says_so(
        tmp_path, project, monkeypatch, capsys):
    """The ledger here is read, as on the parent. The note is new."""
    outer = _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    _seed(tmp_path, project / "src", "sess-old", "Never edit the lockfile.")
    capsys.readouterr()
    monkeypatch.chdir(project / "src")
    assert main(["brief"]) == 0
    captured = capsys.readouterr()
    assert "lockfile" in captured.out and "Fridays" not in captured.out
    assert "was not read" in captured.err
    assert os.path.realpath(project) in captured.err
    assert main(["brief", "--ledger", str(outer)]) == 0
    captured = capsys.readouterr()
    assert "Fridays" in captured.out and "was not read" not in captured.err


@pytest.mark.parametrize("command", [
    ["session", "resume"], ["session", "decisions"], ["brief"], ["prompt-wrap"]])
def test_checkpoint_in_a_subfolder_round_trips(
        tmp_path, project, monkeypatch, capsys, command):
    """Regression pin: what was just banked here is what is read here.

    ``ratify`` must find the fact as well. The transcript is resolved from
    the launch directory, as for a session started in ``src``."""
    from ctxpack.agent.backfill import transcript_dir_for

    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    monkeypatch.chdir(project / "src")
    live = transcript_dir_for(".")
    os.makedirs(live)
    _transcript(tmp_path, "sess-two", "Constraint: never edit the lockfile.").rename(
        os.path.join(live, "sess-two.jsonl"))
    assert main(["checkpoint"]) == 0
    capsys.readouterr()
    assert main(command) == 0
    out = capsys.readouterr().out
    assert "lockfile" in out and "Fridays" not in out
    events = (project / "src" / LEDGER / "events.jsonl").read_text(encoding="utf-8")
    fact_id = next(row["fact_id"] for row in map(json.loads, events.splitlines())
                   if row["detail"].get("kind") == "CONSTRAINT")
    assert main(["session", "ratify", fact_id]) == 0


def test_checkpoint_out_can_name_the_project_ledger(
        tmp_path, project, monkeypatch, capsys):
    """The documented way to bank into the project from a subfolder."""
    outer = _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    transcript = _transcript(tmp_path, "sess-two", "Never edit the lockfile.")
    monkeypatch.chdir(project / "src")
    assert main(["checkpoint", "--transcript", str(transcript),
                 "--out", str(outer)]) == 0
    capsys.readouterr()
    assert main(["brief"]) == 0
    assert "lockfile" in capsys.readouterr().out
    assert _ledgers(project) == [".claude/ctx"]


def test_reads_keep_a_package_ledger_after_its_hooks_are_removed(
        tmp_path, project, monkeypatch, capsys):
    """Regression pin."""
    pkg = project / "pkg"
    pkg.mkdir()
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    _seed(tmp_path, pkg, "sess-two", "Never edit the lockfile.")
    monkeypatch.chdir(pkg)
    assert main(["install", "--harness", "cursor"]) == 0
    assert main(["install", "--harness", "cursor", "--uninstall"]) == 0
    capsys.readouterr()
    assert main(["brief"]) == 0
    out = capsys.readouterr().out
    assert "lockfile" in out and "Fridays" not in out


@pytest.mark.parametrize("content", [
    '{"permissions": {"allow": ["Bash(ctxpack brief:*)"]}}',
    '{"permissions": {"allow": ["Bash(ctxpack hook stop)"]}, "hooks": {}}',
    '{"hooks": {"Stop": [{"command": "echo ctxpack"}]}}',
    '["ctxpack hook"]',
    '{"hooks": "ctxpack hook',
])
def test_a_settings_file_without_a_ctxpack_hook_is_not_onboarding(
        tmp_path, project, monkeypatch, content):
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    (project / "src" / ".claude").mkdir()
    (project / "src" / ".claude" / "settings.local.json").write_text(
        content, encoding="utf-8")
    transcript = _transcript(tmp_path, "sess-two", "Never edit the lockfile.")
    _hook(monkeypatch, "session-end", project / "src", transcript, "sess-two")
    assert _ledgers(project) == [".claude/ctx"]


def test_installed_claude_hooks_are_recognised(project, monkeypatch):
    """The installer's own output counts, not only a hand-written file."""
    monkeypatch.chdir(project / "src")
    assert main(["install", "--harness", "claude"]) == 0
    assert resolve_ledger_root(str(project / "src" / "sub dir")) == \
        os.path.realpath(project / "src")


@pytest.mark.parametrize("command", [
    ["session", "resume"], ["session", "timeline"], ["brief"], ["prompt-wrap"]])
def test_read_commands_find_the_ledger_a_cursor_package_writes(
        tmp_path, project, monkeypatch, capsys, command):
    """Red on the parent from ``pkg/src``. In ``pkg`` itself this is a
    regression pin: the outer ledger must not replace the package's."""
    pkg = project / "pkg"
    (pkg / "src").mkdir(parents=True)
    _seed(tmp_path, project, "sess-one", "Never deploy on Fridays.")
    monkeypatch.chdir(pkg)
    assert main(["install", "--harness", "cursor"]) == 0
    transcript = _transcript(tmp_path, "sess-two", "Never edit the lockfile.")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "conversation_id": "sess-two", "transcript_path": str(transcript),
        "workspace_roots": [str(pkg)]})))
    assert main(["hook", "session-end", "--harness", "cursor"]) == 0
    for where in (pkg, pkg / "src"):
        capsys.readouterr()
        monkeypatch.chdir(where)
        assert main(command) == 0
        captured = capsys.readouterr()
        assert "lockfile" in captured.out and "Fridays" not in captured.out
        assert "note:" not in captured.err


def test_project_dir_wins_over_an_onboarded_subfolder(
        tmp_path, project, monkeypatch):
    """One ledger per session: the project it was started in keeps it."""
    pkg = project / "pkg"
    (pkg / "src").mkdir(parents=True)
    (pkg / ".claude").mkdir()
    (pkg / ".claude" / "settings.json").write_text(
        '{"hooks": "python -m ctxpack hook stop"}', encoding="utf-8")
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    _hook(monkeypatch, "session-end", pkg / "src", transcript, "sess-one")
    assert _ledgers(project) == [".claude/ctx"]
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(pkg))
    _hook(monkeypatch, "session-end", pkg / "src", transcript, "sess-one")
    assert _ledgers(project) == [".claude/ctx", "pkg/.claude/ctx"]


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_nearest_onboarded_directory_wins(project, name):
    inner = project / "src" / "inner"
    (inner / "deep").mkdir(parents=True)
    for directory in (project, project / "src", inner):
        (directory / ".claude").mkdir()
        (directory / ".claude" / name).write_text(
            '{"hooks": "python -m ctxpack hook stop"}', encoding="utf-8")
    assert resolve_ledger_root(str(inner / "deep")) == os.path.realpath(inner)


def test_custom_relative_out_is_looked_up_by_its_own_name(
        tmp_path, project, monkeypatch):
    """The existing ``memory`` ledger marks the root, not ``.claude/ctx``."""
    (project / "src" / "memory").mkdir()
    (project / LEDGER).mkdir(parents=True)
    transcript = _transcript(tmp_path, "sess-one", "Never deploy on Fridays.")
    _hook(monkeypatch, "session-end", project / "src" / "sub dir", transcript,
          "sess-one", extra=["--out", "memory"])
    assert (project / "src" / "memory" / "latest-gist.md").is_file()
    assert not (project / "memory").exists()


def test_unusable_project_dir_is_ignored(project, monkeypatch):
    """A relative value depends on the process directory, and a missing
    directory would be created by the write."""
    root = os.path.realpath(project)
    monkeypatch.chdir(project / "src")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", ".")
    assert resolve_ledger_root(str(project / "src" / "sub dir")) == root
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project / "gone"))
    assert resolve_ledger_root(str(project / "gone" / "deep")) == root


def test_a_cwd_at_the_root_is_returned_as_given(project, monkeypatch):
    """Regression pin: hooks at the root keep the paths they printed."""
    monkeypatch.chdir(project)
    assert resolve_ledger_root(".") == "."
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))
    assert resolve_ledger_root(".") == "."


def test_read_command_without_a_project_ledger_stays_on_the_default(
        project, monkeypatch, capsys):
    """Forward guard: nothing to find, so the default path is reported."""
    monkeypatch.chdir(project / "src")
    assert default_read_ledger() == ".claude/ctx"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("flags", [
    ["--harness", "cursor"], ["--harness=cursor"]])
def test_a_crashed_cursor_hook_still_records_where_it_ran(
        project, monkeypatch, flags):
    """Regression pin: Cursor runs hooks from the workspace root, and the
    crash record has no payload to name another."""
    monkeypatch.chdir(project / "src")
    assert main(["hook", "no-such-event", *flags]) == 0
    assert _ledgers(project) == ["src/.claude/ctx"]


@pytest.mark.skipif(os.name == "nt", reason="cannot remove the current directory")
def test_removed_process_directory_does_not_fail_the_hook(
        tmp_path, monkeypatch):
    """Regression pin: the parent commit exits 0 here too."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    _hook(monkeypatch, "session-end", None)
    invalid = str(tmp_path / "bad\0path")
    assert resolve_ledger_root(invalid) == invalid
    assert default_read_ledger() == ".claude/ctx"
