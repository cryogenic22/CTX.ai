"""``ctxpack onboard --portable``: hook settings that can be committed.

The command strings under test are read back from the settings file that
``onboard`` wrote and run by a real ``sh`` with a synthetic hook payload.
PATH holds only what each test puts there, so "ctxpack is missing" does
not depend on the machine. Tests are red on the parent commit unless their
docstring calls them a regression pin or a forward guard. Windows is not
covered: every test that starts a shell is skipped there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from ctxpack.agent.ledger_root import resolve_ledger_root
from ctxpack.cli.main import _onboard_check, _runtime_identity, main

EVENTS = {"PreCompact": "pre-compact", "SessionStart": "session-start",
          "SessionEnd": "session-end", "Stop": "stop"}
SH = shutil.which("sh") or ""
MISSING = "CTX is off: ctxpack was not found"
FAILED = "CTX hook failed: ctxpack hook"
DECISION = "Decision: use plain paper because the printer has no tray."

posix = pytest.mark.skipif(sys.platform == "win32" or not SH,
                           reason="runs the written commands through sh")
safe_path = pytest.mark.skipif(sys.version_info < (3, 11),
                               reason="python -P needs Python 3.11")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("CTXPACK", "CLAUDE")):
            monkeypatch.delenv(name)


@pytest.fixture
def project(tmp_path):
    """A repository whose path has a space, with the agent in a subfolder."""
    root = tmp_path / "my project"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    return root


def _onboard(project: Path, *flags: str) -> None:
    assert main(["onboard", "--project-dir", str(project),
                 "--no-pr-template", *flags]) == 0


def _settings(project: Path) -> Path:
    return project / ".claude" / "settings.json"


def _hooks(project: Path) -> dict:
    return json.loads(_settings(project).read_text(encoding="utf-8"))["hooks"]


def _commands(project: Path, event: str) -> "list[str]":
    return [hook["command"] for entry in _hooks(project)[event]
            for hook in entry["hooks"]]


def _pkg_parent() -> str:
    import ctxpack
    return str(Path(ctxpack.__file__).resolve().parent.parent)


def _shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _python(path: Path, *, ctxpack: bool = True) -> Path:
    """An interpreter that can, or cannot, import this ctxpack."""
    if ctxpack:
        return _shim(path, f'PYTHONPATH="{_pkg_parent()}" '
                           f'exec "{sys.executable}" "$@"')
    return _shim(path, f'exec "{sys.executable}" -S "$@"')


def _script(path: Path) -> Path:
    """The ``ctxpack`` console script."""
    return _shim(path, f'PYTHONPATH="{_pkg_parent()}" exec "{sys.executable}" '
                       '-c "import sys; from ctxpack.cli.main import main; '
                       'sys.exit(main())" "$@"')


def _env(tmp_path: Path, project: "Path | None") -> "dict[str, str]":
    path = tmp_path / "bin"
    path.mkdir(exist_ok=True)
    env = {"PATH": str(path), "HOME": str(tmp_path / "home")}
    if project is not None:
        env["CLAUDE_PROJECT_DIR"] = str(project)
    return env


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps({
        "sessionId": "printer", "type": "assistant", "uuid": "u-1",
        "timestamp": "2026-01-02T03:04:05Z",
        "message": {"content": [{"type": "text", "text": DECISION}]},
    }) + "\n", encoding="utf-8")
    return path


def _run(command: str, tmp_path: Path, project: Path, *, event: str = "Stop",
         env: "dict[str, str] | None" = None, cwd: "Path | None" = None,
         session: str = "printer", **payload):
    body = {"hook_event_name": event, "session_id": session,
            "cwd": str(cwd or project), **payload}
    return subprocess.run(
        [SH, "-c", command], input=json.dumps(body), cwd=cwd or project,
        env=env or _env(tmp_path, project), capture_output=True, text=True,
        timeout=120)


def _run_event(tmp_path: Path, project: Path, event: str, **kwargs):
    (command,) = _commands(project, event)
    return _run(command, tmp_path, project, event=event, **kwargs)


# ── what is written ──

def test_nothing_written_names_this_machine(project, tmp_path):
    _onboard(project, "--portable")
    for path in (_settings(project), project / ".mcp.json"):
        text = path.read_text(encoding="utf-8")
        for local in (sys.executable, sys.prefix, sys.base_prefix,
                      str(tmp_path), _pkg_parent(), os.path.expanduser("~")):
            assert json.dumps(local)[1:-1] + os.sep not in text + os.sep, local
    assert json.loads((project / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"]["ctxpack"] == {
            "command": "python3",
            "args": ["-P", "-m", "ctxpack.integrations.mcp_server"]}
    for event in EVENTS:
        assert len(_commands(project, event)) == 1


@posix
def test_written_commands_are_valid_sh(project):
    _onboard(project, "--portable")
    for event in EVENTS:
        (command,) = _commands(project, event)
        assert "\n" not in command
        result = subprocess.run([SH, "-n", "-c", command],
                                capture_output=True, text=True, timeout=60)
        assert (result.returncode, result.stderr) == (0, "")


def test_without_the_flag_the_commands_are_as_before(project):
    """Regression pin: the default still writes this interpreter's path."""
    _onboard(project)
    exe = (f'"{sys.executable}"' if any(c in sys.executable for c in ' \\')
           else sys.executable)
    flag = " -P" if sys.version_info >= (3, 11) else ""
    base = f"{exe}{flag} -m ctxpack.cli.main hook"
    expected = {event: [{"hooks": [{"type": "command",
                                    "command": f"{base} {name}"}]}]
                for event, name in EVENTS.items()}
    expected["SessionStart"][0] = {"matcher": "startup|resume|compact|clear",
                                   **expected["SessionStart"][0]}
    assert _settings(project).read_text(encoding="utf-8") == json.dumps(
        {"hooks": expected}, indent=2) + "\n"
    entry = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"]["ctxpack"]
    assert entry["command"] == sys.executable


# ── ctxpack present ──

INSTALLS = {
    "python3": lambda t, p: _python(t / "bin" / "python3"),
    "dot-venv": lambda t, p: _python(p / ".venv" / "bin" / "python"),
    "venv": lambda t, p: _python(p / "venv" / "bin" / "python"),
    "script": lambda t, p: _script(t / "bin" / "ctxpack"),
    "dot-venv-script": lambda t, p: _script(p / ".venv" / "bin" / "ctxpack"),
    "venv-script": lambda t, p: _script(p / "venv" / "bin" / "ctxpack"),
}


@posix
@pytest.mark.parametrize("install", [
    pytest.param(name, marks=[] if name.endswith("script") else [safe_path])
    for name in INSTALLS])
def test_hooks_record_and_brief_wherever_ctxpack_is(tmp_path, project, install):
    """Every event runs, with a python3 that lacks ctxpack ahead of it."""
    _onboard(project, "--portable")
    _python(tmp_path / "bin" / "python3", ctxpack=False)
    INSTALLS[install](tmp_path, project)
    ledger = project / ".claude" / "ctx"
    transcript = str(_transcript(tmp_path))
    for event in ("PreCompact", "Stop", "SessionEnd"):
        result = _run_event(tmp_path, project, event, cwd=project / "src",
                            transcript_path=transcript)
        assert result.returncode == 0, result.stderr
        assert "CTX" not in result.stdout + result.stderr
    # The payload reached ctxpack: it names the transcript and the cwd.
    rows = (ledger / "checkpoints.jsonl").read_text(encoding="utf-8")
    assert len(rows.splitlines()) >= 2
    result = _run_event(tmp_path, project, "SessionStart", source="startup",
                        cwd=project / "src", session="next")
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "use plain paper" in context
    assert not (ledger / "hook-failures.jsonl").exists()
    assert not (project / "src" / ".claude").exists()


@posix
@safe_path
def test_a_real_virtual_environment_is_found(tmp_path, project):
    """Not a shim: ``python -m venv`` with ctxpack on its path, and no
    CLAUDE_PROJECT_DIR, so the hook's own directory is the project."""
    _onboard(project, "--portable")
    venv.create(project / ".venv", with_pip=False, symlinks=True)
    (site,) = (project / ".venv" / "lib").glob("python*/site-packages")
    (site / "ctx.pth").write_text(_pkg_parent() + "\n", encoding="utf-8")
    result = _run_event(tmp_path, project, "SessionEnd",
                        env=_env(tmp_path, None),
                        transcript_path=str(_transcript(tmp_path)))
    assert (result.returncode, result.stderr.count("CTX")) == (0, 0)
    assert (project / ".claude" / "ctx" / "checkpoints.jsonl").exists()


@posix
@safe_path
def test_a_vendored_copy_in_the_project_is_not_run(tmp_path, project):
    """The hook starts in the project, where a stale ``ctxpack/`` may sit."""
    _onboard(project, "--portable")
    stale = project / "ctxpack"
    (stale / "cli").mkdir(parents=True)
    for name in ("__init__.py", "cli/__init__.py"):
        (stale / name).write_text("", encoding="utf-8")
    (stale / "cli" / "main.py").write_text("print('STALE')\n", encoding="utf-8")
    _python(tmp_path / "bin" / "python3")
    result = _run_event(tmp_path, project, "SessionEnd",
                        transcript_path=str(_transcript(tmp_path)))
    assert "STALE" not in result.stdout + result.stderr
    assert (project / ".claude" / "ctx" / "checkpoints.jsonl").exists()


def _fake(path: Path, label: str, *, identity: int = 0, hook: int = 0) -> Path:
    return _shim(path, f'case "$*" in *identity*) exit {identity};; esac\n'
                       f'read -r line; echo "{label} $line"; exit {hook}')


@posix
def test_first_working_candidate_runs_alone_and_gets_the_payload(
        tmp_path, project):
    """python3 has no ctxpack and eats its stdin; .venv holds one too old
    for the check; the script on PATH works; a later one is not reached."""
    _onboard(project, "--portable")
    _shim(tmp_path / "bin" / "python3", "while read -r line; do :; done; exit 1")
    _fake(project / ".venv" / "bin" / "python", "OLD", identity=2)
    _fake(tmp_path / "bin" / "ctxpack", "PATH")
    _fake(project / ".venv" / "bin" / "ctxpack", "LATE")
    result = _run_event(tmp_path, project, "Stop")
    assert result.returncode == 0
    (line,) = result.stdout.splitlines()
    assert line.startswith('PATH {"hook_event_name": "Stop"')


@posix
def test_python3_comes_before_the_project_environment(tmp_path, project):
    """The MCP entry can only use python3, so hooks must prefer it too."""
    _onboard(project, "--portable")
    _fake(tmp_path / "bin" / "python3", "PYTHON3")
    _fake(project / ".venv" / "bin" / "python", "VENV")
    assert _run_event(tmp_path, project, "Stop").stdout.startswith("PYTHON3 ")


# ── ctxpack absent or broken ──

@posix
@pytest.mark.parametrize("python3", [True, False],
                         ids=["python3-without-ctxpack", "empty-path"])
@pytest.mark.parametrize("event", list(EVENTS))
def test_missing_ctxpack_is_visible_and_never_blocks(
        tmp_path, project, event, python3):
    _onboard(project, "--portable")
    if python3:
        _python(tmp_path / "bin" / "python3", ctxpack=False)
    result = _run_event(tmp_path, project, event)
    assert result.returncode == 0
    shown, other = result.stdout, result.stderr
    if event != "SessionStart":
        shown, other = other, shown
    assert len(shown.splitlines()) == 1 and shown.startswith(MISSING)
    assert other == ""


@posix
@pytest.mark.parametrize("event", list(EVENTS))
def test_failing_ctxpack_is_visible_and_never_blocks(tmp_path, project, event):
    """Exit 2 is the code Claude Code treats as "block"."""
    _onboard(project, "--portable")
    _shim(tmp_path / "bin" / "ctxpack",
          'case "$*" in identity) exit 0;; esac; exit 2')
    result = _run_event(tmp_path, project, event)
    assert result.returncode == 0
    shown = result.stdout if event == "SessionStart" else result.stderr
    assert shown.startswith(f"{FAILED} {EVENTS[event]} exited")
    assert MISSING not in result.stdout + result.stderr


# ── running onboard again ──

def test_rerun_switches_form_and_never_duplicates(tmp_path):
    fresh = {}
    for name, flags in (("plain", ()), ("portable", ("--portable",))):
        where = tmp_path / name
        where.mkdir()
        _onboard(where, *flags)
        fresh[name] = (_settings(where).read_bytes(),
                       (where / ".mcp.json").read_bytes())
    assert fresh["plain"] != fresh["portable"]
    project = tmp_path / "both"
    project.mkdir()
    for name in ("portable", "portable", "plain", "plain", "portable"):
        _onboard(project, *(("--portable",) if name == "portable" else ()))
        assert (_settings(project).read_bytes(),
                (project / ".mcp.json").read_bytes()) == fresh[name], name


def test_rerun_replaces_the_committed_short_form(project):
    """CTX.ai's own settings use ``python3 -P -m ... || true``."""
    from ctxpack.cli.main import _portable_hook_command
    _onboard(project, "--portable")
    wanted = _settings(project).read_bytes()
    data = json.loads(wanted)
    for event, name in EVENTS.items():
        data["hooks"][event][0]["hooks"][0]["command"] = \
            _portable_hook_command(name)
    _settings(project).write_text(json.dumps(data), encoding="utf-8")
    _onboard(project, "--portable")
    assert _settings(project).read_bytes() == wanted


USER_HOOKS = [
    "./lint.sh",
    "echo 'the ctxpack hook ran'",
    "./my-ctxpack hook stop",
    "echo 'see the ctxpack hook docs'; ./then.sh stop",
    "echo 'ctxpack hook ran at stop' >> hooks.log",
    "notify-send 'ctxpack hook finished, session-end next'",
    "./watch.sh # must run after the ctxpack hook at session-end",
    "./watch.sh # not this; ctxpack hook stop",
    "tail -n1 'ctxpack hook stop.log'",
    "ctxpack hook stop-watcher",
    'echo "ctxpack hook stop"',
    "echo ctxpack hook stop",
    "timeout 5 echo ctxpack hook stop",
    "echo 'python3 -P -m ctxpack.cli.main hook stop || true'",
    "/bin/echo python3 -P -m ctxpack.cli.main hook stop",
    "python3 tools/log.py ctxpack hook stop",
    "echo 'first; ctxpack hook stop'",
    "echo \"it's; ctxpack hook stop\"",
    "bash -c \"echo 'ctxpack hook stop'\"",
    "cat <<EOF >> notes\nctxpack hook stop\nEOF",
    # Launchers that run something else, or nothing at all.
    "uvx --from ctxpack echo ctxpack hook stop",
    "uvx --with ctxpack hook stop",
    "uv run --with ctxpack hook stop",
    "uv tool install ctxpack hook stop",
    "uv pip install ctxpack hook stop",
    "uv run --unheard-of ctxpack hook stop",
    "pipx install ctxpack hook stop",
    "pipx run --spec ctxpack hook stop",
    "pipenv run echo ctxpack hook stop",
    "conda run -n ctxpack hook stop",
    "timeout -s KILL 60 echo ctxpack hook stop",
    "timeout ctxpack hook stop",
    "env -u ctxpack hook stop",
    "env -u FOO echo ctxpack hook stop",
    "command -v ctxpack hook stop",
    "sudo -l ctxpack hook stop",
    "setsid ./watch.sh ctxpack hook stop",
    "nohup echo python3 -m ctxpack.cli.main hook stop",
    "echo 2>/dev/null ctxpack hook stop",
    ">ctxpack hook stop",
    "echo done &>log ctxpack hook stop",
    "grep -m ctxpack hook stop",
    "grep -m ctxpack.cli.main hook stop",
    "pytest -m ctxpack hook stop",
    "python3 -c ctxpack hook stop",
    "python3 -mpdb ctxpack.cli.main hook stop",
    "/bin/echo tools/python -m ctxpack.cli.main hook stop",
    "bash notify.sh -c 'ctxpack hook stop'",
    "bash -nc 'ctxpack hook stop'",
    # The words follow a substitution, a bracket or a value that is not over.
    "echo $(date) ctxpack hook stop >> hooks.log",
    "echo $(date +%s) ctxpack hook stop >> hooks.log",
    "echo $(date) python3 -m ctxpack.cli.main hook stop >> hooks.log",
    "logger -t hooks `hostname` ctxpack hook stop",
    "echo `date` ctxpack hook stop",
    "./notify.sh $(git rev-parse HEAD) ctxpack hook stop",
    "echo $((1+1)) ctxpack hook stop",
    "echo $((2*(1+1))) ctxpack hook stop",
    "echo $(echo $(date) `date`) ctxpack hook stop",
    "echo $(case a in a) echo b;; esac) ctxpack hook stop",
    "echo $(date # why)\n) ctxpack hook stop",
    "echo ${X:-a; ctxpack hook stop }",
    "echo ${X:-)} $(date) ctxpack hook stop",
    "cat <(date) ctxpack hook stop",
    "names=(ctxpack hook stop); echo hi",
    "names=(a\nctxpack hook stop ); echo hi",
    "names=($(date) ctxpack hook stop ); echo hi",
    "echo \"$(echo \"a; ctxpack hook stop \")\"",
    "echo \"`echo \\\"a; ctxpack hook stop \\\"`\"",
    "echo \"${X:-it's}\" 'a; ctxpack hook stop '",
    "echo $'it\\'s; ctxpack hook stop ; '",
    "case a in a | ctxpack) echo hook stop;; esac",
    # The program is a script, or a variable that may hold any program.
    '"$CLAUDE_PROJECT_DIR"/.claude/hooks/notify.sh -m ctxpack hook stop',
    '"$CLAUDE_PROJECT_DIR"/.claude/hooks/notify.sh -m ctxpack.cli.main hook stop',
    "$CLAUDE_PROJECT_DIR/.claude/hooks/notify -m ctxpack.cli.main hook stop",
    '"${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/notify.sh" -m ctxpack hook stop',
    '"$(git rev-parse --show-toplevel)/notify.sh" -m ctxpack hook stop',
    '"$(pwd)/.claude/hooks/notify.sh" -m ctxpack.cli.main hook stop',
    "`pwd`/.claude/hooks/notify.sh -m ctxpack.cli.main hook stop",
    '"$(dirname "$(command -v python3)")/notify" -m ctxpack.cli.main hook stop',
    '"$CLAUDE_PROJECT_DIR"/.claude/hooks/notify$X.sh -m ctxpack hook stop',
    "$NOTIFY -m ctxpack hook stop", '"$NOTIFY" -m ctxpack.cli.main hook stop',
    '"${NOTIFY}" -m ctxpack.cli.main hook stop',
    "$(echo $NOTIFY) -m ctxpack.cli.main hook stop",
    "$PYTEST -m ctxpack hook stop", "$COPY -m ctxpack hook stop",
    "/opt/hooks/notify.sh -m ctxpack.cli.main hook stop",
    "/opt/hooks/notify.sh venv/bin/python -m ctxpack.cli.main hook stop",
    "/opt/hooks/run notify.sh venv/bin/python -m ctxpack.cli.main hook stop",
    '"/opt/hooks/notify" venv/bin/python -m ctxpack.cli.main hook stop',
    "/opt/hooks/notify venv/bin/python -m ctxpack hook stop",
    "a=(\n# don't )\n ctxpack hook stop\n)",
    "a=(# don't )\n ctxpack hook stop\n)",
    "a=(b \\\n# )\n ctxpack hook stop\n)",
    "a+=(b # )\n ctxpack hook stop\n)",
]

# Started through a launcher or an option that an earlier version of the
# recogniser did not follow. ``test_the_recogniser_agrees_with_a_real_shell``
# runs those that need no download.
LAUNCHED = [
    "uvx ctxpack hook stop",
    "uvx --from ctxpack ctxpack hook stop",
    "uvx --from 'ctxpack[mcp]' --python 3.12 -q ctxpack hook stop",
    "uvx ctxpack@latest hook stop",
    "uvx.exe --from=ctxpack ctxpack.exe hook stop",
    "uv tool run --from ctxpack ctxpack hook stop",
    "uv run --with ctxpack ctxpack hook stop",
    "uv --directory tools run --frozen -- ctxpack hook stop",
    "uv run --project x python -m ctxpack.cli.main hook stop",
    "uv run --with ctxpack -m ctxpack.cli.main hook stop",
    "pipx run ctxpack hook stop",
    "pipx run 'ctxpack==1.4.0' hook stop",
    "pipx run --spec ctxpack ctxpack hook stop",
    "pipenv run ctxpack hook stop", "poetry -C tools run ctxpack hook stop",
    "pdm run -p tools ctxpack hook stop", "rye run ctxpack hook stop",
    "hatch run ctxpack hook stop", "hatch -e dev run ctxpack hook stop",
    "pixi run -e dev ctxpack hook stop",
    "conda run -n env --no-capture-output ctxpack hook stop",
    "micromamba run -p ./env python -m ctxpack.cli.main hook stop",
    "timeout -s KILL 60 ctxpack hook stop",
    "timeout --signal=KILL -k5 60s ctxpack hook stop",
    "env -u FOO ctxpack hook stop", "env -i -C sub A=1 ctxpack hook stop",
    "/usr/bin/env python3 -m ctxpack.cli.main hook stop",
    "setsid -w ctxpack hook stop", "nice -n 5 ctxpack hook stop",
    "nice -5 nohup ctxpack hook stop",
    "sudo -u me A=1 ctxpack hook stop", "time -p ctxpack hook stop",
    "exec -a ctx ctxpack hook stop",
    "2>/dev/null ctxpack hook stop", "<in.json >>out.log ctxpack hook stop",
    "ctxpack hook stop &>/dev/null",
    "python3 -mctxpack.cli.main hook stop",
    "python3 -Pm ctxpack.cli.main hook stop",
    "py -3.12 -m ctxpack.cli.main hook stop",
    '"$PYTHON" -m ctxpack.cli.main hook stop',
    "${PYTHON:-python3} -m ctxpack.cli.main hook stop",
    '"$CLAUDE_PROJECT_DIR"/.venv/bin/python -m ctxpack.cli.main hook stop',
    '"$CLAUDE_PROJECT_DIR"/.venv/bin/ctxpack hook stop',
    '"$(pwd)/.venv/bin/python" -m ctxpack.cli.main hook stop',
    "a=(b#) # )\n ctxpack hook stop",
    "a=(b#); ctxpack hook stop", "a=($(date)#); ctxpack hook stop",
    "a=(b\\ #); ctxpack hook stop", "a=(b\\\n#); ctxpack hook stop",
    "a=(b # )\n); ctxpack hook stop",
    "a=$((2#1)); ctxpack hook stop",
    "{ (echo $((2 # 1))); }; ctxpack hook stop",
    '"$(command -v python3)" -m ctxpack.cli.main hook stop',
    "bash -euo pipefail -c 'uvx --from ctxpack ctxpack hook stop'",
    "$(command -v python3) -m ctxpack.cli.main hook stop",
    "`command -v python3` -m ctxpack.cli.main hook stop",
    "T=$(date) ctxpack hook stop", "T=`date` ctxpack hook stop",
    "T=$((1+1)) ctxpack hook stop", "echo $(date); ctxpack hook stop",
    "echo $(ctxpack hook stop) done", "echo `ctxpack hook stop` done",
    'echo "$(ctxpack hook stop)"', "echo $(echo `ctxpack hook stop`)",
    "cat <(ctxpack hook stop)", "names=(a b); ctxpack hook stop",
    "echo ${X:-a} && ctxpack hook stop",
    "if (ctxpack hook stop); then echo hi; fi",
    "case a in (b) echo;; a) ctxpack hook stop;; esac",
    "case a in a) echo;; esac; ctxpack hook stop",
    "f() { ctxpack hook stop; }; f",
    "{ f() ( ctxpack hook stop ); }; f",
    "echo $(case a in a) echo b;; esac); ctxpack hook stop",
]
# Real calls that are not known. They are kept, and must be shown.
UNKNOWN_CALLS = [
    "direnv exec . ctxpack hook stop",
    "uv run --unheard-of ctxpack hook stop",
    "$(true) ctxpack hook stop",
    "./wrap.sh \"ctxpack\" hook stop\n# second line",
]


@pytest.mark.parametrize("flags", [(), ("--portable",)], ids=["plain", "portable"])
def test_hooks_ctxpack_did_not_write_are_kept(project, flags):
    theirs = [{"type": "command", "command": c, "timeout": 7} for c in USER_HOOKS]
    _onboard(project, *flags)
    ours = _hooks(project)["Stop"][0]["hooks"][0]
    _settings(project).write_text(json.dumps({
        "permissions": {"allow": ["Bash(ctxpack hook stop)"]},
        "hooks": {"Stop": [{"matcher": "x", "hooks": [*theirs[:2], ours,
                                                      *theirs[2:]]}],
                  "PostToolUse": [{"matcher": "Edit", "hooks": theirs}]},
    }), encoding="utf-8")
    for _ in range(2):
        _onboard(project, *flags)
        data = json.loads(_settings(project).read_text(encoding="utf-8"))
        assert data["permissions"] == {"allow": ["Bash(ctxpack hook stop)"]}
        assert data["hooks"]["PostToolUse"] == [
            {"matcher": "Edit", "hooks": theirs}]
        assert data["hooks"]["Stop"] == [
            {"matcher": "x", "hooks": theirs}, {"hooks": [ours]}]
    assert main(["install-hooks", "--uninstall",
                 "--project-dir", str(project)]) == 0
    assert _hooks(project) == {
        "Stop": [{"matcher": "x", "hooks": theirs}],
        "PostToolUse": [{"matcher": "Edit", "hooks": theirs}]}


@pytest.mark.parametrize("command", USER_HOOKS)
def test_cursor_installer_keeps_a_hook_that_only_mentions_ctxpack(
        project, command):
    path = project / ".cursor" / "hooks.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "hooks": {
        "stop": [{"command": command}]}}), encoding="utf-8")
    where = ["--harness", "cursor", "--project-dir", str(project)]
    assert main(["install-hooks", *where]) == 0
    installed = json.loads(path.read_text(encoding="utf-8"))["hooks"]["stop"]
    assert installed[0] == {"command": command} and len(installed) == 2
    assert main(["install-hooks", "--uninstall", *where]) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"] == {
        "stop": [{"command": command}]}


@pytest.mark.parametrize("command", [
    'ctxpack hook "stop"', "ctxpack hook 'stop'",
    'python3 -m ctxpack.cli.main hook "stop"',
    'python3 -P -m ctxpack.cli.main hook "stop"',
    "ctxpack hook $CTX_EVENT", 'ctxpack hook --out "a&b" stop',
    "ctxpack hook \\\n  stop", "ctxpack \\\n hook stop", *LAUNCHED,
])
def test_a_handwritten_call_is_replaced_and_removed(project, command, capsys):
    """Regression pin for most: the parent commit, which matches the words
    anywhere, replaces and removes them too. It misses the line break
    before ``hook`` and a version or ``.exe`` after ``ctxpack``."""
    fresh = project / "fresh"
    fresh.mkdir()
    _onboard(fresh)
    path = _settings(project)
    path.parent.mkdir()
    seeded = json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": command}]}]}})
    path.write_text(seeded, encoding="utf-8")
    _onboard(project)
    assert _hooks(project) == _hooks(fresh)
    path.write_text(seeded, encoding="utf-8")
    assert main(["install-hooks", "--uninstall",
                 "--project-dir", str(project)]) == 0
    assert _hooks(project) == {}
    assert "Kept a" not in capsys.readouterr().out


def _kept(event: str, command: str) -> str:
    return (f"Kept a {event} hook that names ctxpack. Delete it yourself if "
            f"it runs ctxpack: {json.dumps(command)}")


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_a_kept_hook_that_names_ctxpack_is_shown(project, harness, capsys):
    """One line each, in file order, and the hook itself is not touched."""
    commands = [*UNKNOWN_CALLS, "./lint.sh", "echo 'the ctxpack hook ran'",
                "echo ctxpack", "ctxpack verify"]
    shown = [*UNKNOWN_CALLS, "echo 'the ctxpack hook ran'"]
    items = [{"type": "command", "command": c} for c in commands]
    path = _settings(project)
    seeded = {"Stop": [{"hooks": items}],
              "PostToolUse": [{"matcher": "Edit", "hooks": items[:1]}]}
    if harness == "cursor":
        path = project / ".cursor" / "hooks.json"
        seeded = {"stop": items, "afterFileEdit": items[:1]}
    first, second = seeded
    path.parent.mkdir()
    path.write_text(json.dumps({"hooks": seeded}), encoding="utf-8")
    expected = [*(_kept(first, c) for c in shown),
                _kept(second, UNKNOWN_CALLS[0])]
    where = ["--harness", harness, "--project-dir", str(project)]
    runs = [["install-hooks", *where], ["install-hooks", "--uninstall", *where]]
    if harness == "claude":
        runs.insert(0, ["onboard", "--no-pr-template",
                        "--project-dir", str(project)])
    for run in runs:
        capsys.readouterr()
        assert main(run) == 0
        out = capsys.readouterr().out.splitlines()
        assert [line for line in out if line.startswith("Kept")] == expected
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"] == seeded


@pytest.mark.parametrize("harness", ["claude", "cursor"])
def test_a_removed_hook_that_did_other_work_is_shown(project, harness, capsys):
    """The whole hook goes, so its text is printed, once per hook."""
    from ctxpack.cli.main import _portable_search_command
    written = _portable_search_command("stop")
    more = ["./lint.sh && ctxpack hook stop", "./lint.sh; ctxpack hook stop",
            "command ./lint.sh; ctxpack hook stop",
            "command -p rm -rf tmp; ctxpack hook stop",
            "bash -c './lint.sh && ctxpack hook stop'",
            "ctxpack hook stop | tee log", "ctxpack verify; ctxpack hook stop",
            "echo $(./lint.sh) && ctxpack hook stop",
            "./lint.sh; ctxpack hook stop",
            f"{written}; ./lint.sh",
            written.replace("|| return 0; ", "|| return 0; ./lint.sh; ", 1),
            "ctxpack hook stop <<EOF\n{}\nEOF\n./lint.sh",
            "ctxpack hook stop <<-'EOF'\n{}\nEOF",
            "echo stopped >> sessions.log; ctxpack hook stop",
            "cat >> payloads.jsonl; ctxpack hook stop",
            "cat >| x; ctxpack hook stop", "date &> x; ctxpack hook stop",
            "date >& x; ctxpack hook stop", 'date > "$X"; ctxpack hook stop',
            "echo $(date > x); ctxpack hook stop",
            "bash -c 'date > x; ctxpack hook stop'",
            "{ date; ctxpack hook stop; } > x", "ctxpack hook stop 2>>x",
            # An old unquoted path with a space, or a script and its argument.
            "/opt/my tools/bin/python3 -P -m ctxpack.cli.main hook stop"]
    plain = [written, "ctxpack hook stop >/dev/null 2>&1 <in.json",
             "ctxpack hook stop &>/dev/null; ctxpack hook stop 3>&-",
             "echo off >&2; ctxpack hook stop 2> /dev/stdout",
             "ctxpack hook stop <<<'{}'",
             "ctxpack hook stop || true", "T=1; timeout 5 ctxpack hook stop",
             'cd "$CLAUDE_PROJECT_DIR" && ctxpack hook stop',
             "if command -v ctxpack; then ctxpack hook stop; fi",
             "command -V ctxpack && command ctxpack hook stop",
             "bash -lc 'cd x && ctxpack hook stop'",
             "echo $(date) | (ctxpack hook stop)"]
    items = [{"type": "command", "command": c} for c in [*plain, *more]]
    path, event, seeded = _settings(project), "Stop", [{"hooks": items}]
    if harness == "cursor":
        path, event = project / ".cursor" / "hooks.json", "stop"
        seeded = items
    path.parent.mkdir()
    where = ["--harness", harness, "--project-dir", str(project)]
    runs = [["install-hooks", *where], ["install-hooks", "--uninstall", *where]]
    if harness == "claude":
        runs.append(["onboard", "--no-pr-template",
                     "--project-dir", str(project)])
    for run in runs:
        path.write_text(json.dumps({"hooks": {event: seeded}}),
                        encoding="utf-8")
        capsys.readouterr()
        assert main(run) == 0
        out = capsys.readouterr().out.splitlines()
        assert [line for line in out if line.startswith("Removed a ")] == [
            f"Removed a {event} hook that may do something besides running ctxpack."
            f" Add that part again if you need it: {json.dumps(c)}"
            for c in more]
        assert "lint.sh" not in path.read_text(encoding="utf-8")


def test_a_combined_hook_that_stays_is_not_called_removed(project, capsys):
    """An install only replaces hooks of the events it writes."""
    path = _settings(project)
    path.parent.mkdir()
    path.write_text(json.dumps({"hooks": {"PostToolUse": [{"hooks": [
        {"type": "command", "command": "./lint.sh; ctxpack hook stop"}]}]}}),
        encoding="utf-8")
    where = ["--project-dir", str(project)]
    assert main(["install-hooks", *where]) == 0
    assert "Removed a " not in capsys.readouterr().out
    assert main(["install-hooks", "--uninstall", *where]) == 0
    assert "Removed a PostToolUse hook" in capsys.readouterr().out


def test_nothing_is_shown_for_a_project_without_such_hooks(project, capsys):
    """Forward guard: a fresh install and removal print no such line."""
    for run in (["onboard", "--no-pr-template"], ["onboard", "--portable"],
                ["install-hooks", "--uninstall"],
                ["install-hooks", "--uninstall"]):
        assert main([*run, "--project-dir", str(project)]) == 0
    out = capsys.readouterr().out
    assert "Kept a" not in out and "Removed a " not in out


# Bash 3.2, which macOS ships, calls these a syntax error and runs nothing.
OLD_BASH_REJECTS = ("{ (echo $((2 # 1))); }; ctxpack hook stop",
                    "echo $(case a in a) echo b;; esac); ctxpack hook stop")


def _bash_major(bash: str) -> int:
    out = subprocess.run([bash, "-c", "echo ${BASH_VERSINFO[0]}"],
                         capture_output=True, text=True, check=True).stdout
    return int(out)


@posix
@pytest.mark.parametrize("command", [
    c for c in [*USER_HOOKS, *LAUNCHED]
    if c.split()[0] in ("command", "echo", "env", "nice", "nohup", "setsid",
                        "timeout", "time", "exec", "2>/dev/null", ">ctxpack",
                        "bash", "cat", "tail", "grep", "case", "if", "f()", "{",
                        '"$(command') or c[:2] in ("T=", "na", "a=", "a+")
    or c.startswith(("$", '"$', "`", "/opt", '"/opt'))
    # Unquoted, so the space in this project's path would split it.
    and not c.startswith(("$(command", "`command"))])
def test_the_recogniser_agrees_with_a_real_shell(project, command):
    """A stand-in ``ctxpack`` and ``python3`` leave a mark when they run.
    Commands whose launcher is not on this machine are skipped."""
    from ctxpack.agent.cursor_hooks import is_ctxpack_command
    bash = shutil.which("bash")
    name = command.split()[0]
    if not bash or name in ("setsid", "timeout", "nice") \
            and not shutil.which(name):
        pytest.skip("needs bash and the launcher")
    if "uvx" in command:
        pytest.skip("uvx would fetch a package")
    mark = project / "ran"
    for program in ("ctxpack", "python3"):
        _shim(project / "bin" / program,
              f'case "$*" in *hook\\ stop*) echo x > "{mark}";; esac')
    for script in (".claude/hooks/notify.sh", ".claude/hooks/notify", "notify.sh"):
        _shim(project / script, "exit 0")
    _shim(project / ".venv/bin/python", 'exec python3 "$@"')
    _shim(project / ".venv/bin/ctxpack", 'exec ctxpack "$@"')
    (project / "sub").mkdir()
    (project / "in.json").write_text("{}", encoding="utf-8")
    path = os.pathsep.join([str(project / "bin"), os.environ["PATH"]])
    # ``env -i`` clears PATH, so the stand-in is found by its full path.
    line = command.replace(
        "A=1 ctxpack", f"A=1 '{project / 'bin' / 'ctxpack'}'")
    done = subprocess.run([bash, "-c", line], cwd=project, input="",
                          env={**os.environ, "PATH": path, "PYTHON": "python3",
                               "CLAUDE_PROJECT_DIR": str(project),
                               "NOTIFY": str(project / "notify.sh")},
                          capture_output=True, text=True, timeout=60)
    if command in OLD_BASH_REJECTS and _bash_major(bash) < 4:
        assert done.returncode != 0 and not mark.exists(), done.stderr
        return
    assert mark.exists() == is_ctxpack_command(command)


@pytest.mark.parametrize("command", [
    "ctxpack hook stop", "/opt/tools/bin/ctxpack hook stop || true",
    'cd "$CLAUDE_PROJECT_DIR" && ctxpack hook stop 2>>hook.log',
    "if command -v ctxpack; then ctxpack hook stop; fi",
    "CTX=1 timeout 30 ctxpack hook stop", "uv run ctxpack hook stop",
    "bash -lc 'ctxpack hook stop'", "cat | (ctxpack hook stop)",
    "python3 .venv/bin/ctxpack hook stop",
    "python -X utf8 -m ctxpack.cli.main hook stop",
    "/opt/my tools/bin/python3 -P -m ctxpack.cli.main hook stop",
    "/opt/o'neil/bin/python3 -P -m ctxpack.cli.main hook stop",
    "C:\\Program Files (x86)\\Py\\python.exe -m ctxpack.cli.main hook stop",
    "python -m ctxpack.cli.main hook --out notes stop",
    '"C:\\Python\\python.exe" -P -m ctxpack.cli.main hook session-start',
])
def test_older_forms_are_still_recognised(command):
    """Regression pin: hooks that earlier versions or people wrote."""
    from ctxpack.agent.cursor_hooks import is_ctxpack_command
    assert is_ctxpack_command(command)


# ── onboard --check ──

def _approving(prefix, cwd):
    version, root = _runtime_identity()
    return {"version": version, "root": root}, None


@pytest.mark.parametrize("flags", [
    pytest.param((), marks=safe_path), ("--portable",)], ids=["plain", "portable"])
def test_check_accepts_both_forms(project, flags, capsys):
    """The plain case is a regression pin; the portable one is new."""
    _onboard(project, *flags)
    assert _onboard_check(str(project), probe=_approving) == 0, \
        capsys.readouterr().err


def test_check_rejects_an_edited_portable_hook(project, capsys):
    """Close to the written text is not enough: it runs in a shell."""
    _onboard(project, "--portable")
    data = json.loads(_settings(project).read_text(encoding="utf-8"))
    data["hooks"]["Stop"][0]["hooks"][0]["command"] += "; ./extra.sh"
    _settings(project).write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert _onboard_check(str(project), probe=_approving) == 1
    err = capsys.readouterr().err
    assert "re-run `ctxpack onboard --portable`" in err
    assert err.count("FAIL:") == 1


def _check(tmp_path, project, monkeypatch, capsys) -> "tuple[int, str]":
    capsys.readouterr()
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep
                       + str(Path(SH).parent))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    # Another session's project must not redirect the check.
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "elsewhere"))
    return _onboard_check(str(project)), capsys.readouterr().err


@posix
@safe_path
def test_check_launches_the_portable_search(
        tmp_path, project, monkeypatch, capsys):
    _onboard(project, "--portable")
    _python(tmp_path / "bin" / "python3")
    code, err = _check(tmp_path, project, monkeypatch, capsys)
    assert code == 0, err


@posix
@safe_path
def test_check_separates_hooks_from_mcp_in_a_venv_only_project(
        tmp_path, project, monkeypatch, capsys):
    """The hooks find .venv. The MCP entry cannot, and the check says so."""
    _onboard(project, "--portable")
    _python(tmp_path / "bin" / "python3", ctxpack=False)
    _python(project / ".venv" / "bin" / "python")
    code, err = _check(tmp_path, project, monkeypatch, capsys)
    assert code == 1
    assert "FAIL: MCP: runtime probe failed" in err
    assert "FAIL: hooks" not in err


@posix
def test_check_reports_missing_and_different_ctxpack(
        tmp_path, project, monkeypatch, capsys):
    _onboard(project, "--portable")
    _python(tmp_path / "bin" / "python3", ctxpack=False)
    code, err = _check(tmp_path, project, monkeypatch, capsys)
    assert code == 1
    assert "FAIL: hooks: runtime probe failed" in err
    assert MISSING in err
    _shim(tmp_path / "bin" / "ctxpack",
          """echo '{"version": "0.0.1", "root": "/elsewhere/ctxpack"}'""")
    code, err = _check(tmp_path, project, monkeypatch, capsys)
    assert code == 1
    assert "hooks: launch resolves to a DIFFERENT ctxpack" in err


# ── ledger root ──

def test_a_portable_subproject_keeps_its_own_ledger(project):
    """The repository has a ledger; ``packages/api`` was onboarded too."""
    (project / ".claude" / "ctx").mkdir(parents=True)
    sub = project / "packages" / "api"
    (sub / "deep").mkdir(parents=True)
    assert resolve_ledger_root(str(sub / "deep")) != str(sub)
    _onboard(sub, "--portable")
    assert os.path.realpath(resolve_ledger_root(str(sub / "deep"))) == \
        os.path.realpath(sub)


@pytest.mark.parametrize("command", USER_HOOKS)
def test_a_hook_that_only_mentions_ctxpack_is_not_a_project(project, command):
    (project / ".claude" / "ctx").mkdir(parents=True)
    sub = project / "packages"
    (sub / ".claude").mkdir(parents=True)
    _settings(sub).write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": command},
        {"type": "command", "command": "./x stop"}]}]}}), encoding="utf-8")
    assert os.path.realpath(resolve_ledger_root(str(sub))) == \
        os.path.realpath(project)


@pytest.mark.parametrize("command", [
    'ctxpack hook "stop"', "uvx --from ctxpack ctxpack hook stop",
    "pipx run ctxpack hook stop", "conda run -n env ctxpack hook stop"])
def test_a_handwritten_call_marks_a_project(project, command):
    """Regression pin: the settings file escapes the quotes, and the words
    before ``ctxpack`` are a launcher's."""
    (project / ".claude" / "ctx").mkdir(parents=True)
    sub = project / "packages"
    (sub / ".claude").mkdir(parents=True)
    _settings(sub).write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"command": command}]}]}}), encoding="utf-8")
    assert os.path.realpath(resolve_ledger_root(str(sub))) == \
        os.path.realpath(sub)
