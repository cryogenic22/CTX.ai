"""Portable hooks for CTX.ai's own committed config, and a visible signal
when CTX is off.

The hook commands under test are read from this repository's committed
``.claude/settings.json`` and run through ``bash``, with a ``python3`` on
PATH that either can or cannot import ctxpack. That is what a cloud
session does with them. The ``onboard --check`` cases cover the portable
form with both a stub probe and a real launch, and the MCP cases cover
the clean error when the ``mcp`` extra is missing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.cli.main import _onboard_check, _runtime_identity, main

REPO = Path(__file__).resolve().parent.parent
EVENTS = {"PreCompact": "pre-compact", "SessionStart": "session-start",
          "SessionEnd": "session-end", "Stop": "stop"}
WARNING = ("CTX is off for this session: python3 could not start the ctxpack "
           "hook, so nothing will be recorded. Install ctxpack for python3 to "
           "turn it on.")

posix_shell = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None
    or sys.version_info < (3, 11),
    reason="runs the committed hook commands through bash with -P (3.11+)")


def _committed_command(event: str) -> str:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(
        encoding="utf-8"))
    commands = [hook["command"] for entry in settings["hooks"][event]
                for hook in entry["hooks"]]
    assert len(commands) == 1, commands
    return commands[0]


def _pkg_parent() -> str:
    import ctxpack
    return str(Path(ctxpack.__file__).resolve().parent.parent)


def _env(tmp_path: Path, *, ctxpack: bool, python_on_path: bool = True) -> dict:
    """PATH holds ``python3`` and ``python`` shims for this interpreter.
    With ``ctxpack=False`` they run it with ``-S`` and no PYTHONPATH, so
    ctxpack cannot be imported whether it is installed or not."""
    shims = tmp_path / "bin"
    shims.mkdir(exist_ok=True)
    if python_on_path:
        flags = "" if ctxpack else " -S"
        for name in ("python3", "python"):
            shim = shims / name
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}"{flags} "$@"\n',
                            encoding="utf-8")
            shim.chmod(0o755)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PYTHON", "CTXPACK"))}
    env["PATH"] = str(shims) + (os.pathsep + os.environ.get("PATH", "")
                                if python_on_path else "")
    if ctxpack:
        env["PYTHONPATH"] = _pkg_parent()
    return env


def _run_hook(event: str, project: Path, env: dict, payload: dict | None = None):
    body = {"hook_event_name": event, "session_id": "printer",
            "cwd": str(project), **(payload or {})}
    return subprocess.run(
        [shutil.which("bash") or "bash", "-c", _committed_command(event)],
        input=json.dumps(body), cwd=project, env=env, capture_output=True,
        text=True, timeout=120)


# ── the committed config is the portable form ──

def test_committed_hooks_and_mcp_use_the_portable_form():
    """Forward guard: CTX.ai's own hooks are portable and fail open."""
    from ctxpack.cli.main import _portable_hook_command
    for event, name in EVENTS.items():
        command = _committed_command(event)
        assert command == _portable_hook_command(name)
        assert command.startswith(f"python3 -P -m ctxpack.cli.main hook {name} || ")
    assert _committed_command("SessionStart").endswith(f"|| echo '{WARNING}'")
    mcp = json.loads((REPO / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["ctxpack"] == {
        "command": "python3",
        "args": ["-P", "-m", "ctxpack.integrations.mcp_server"]}


def test_warning_is_one_line_and_safe_inside_single_quotes():
    from ctxpack.cli.main import _CTX_OFF_WARNING
    assert _CTX_OFF_WARNING == WARNING
    assert "'" not in WARNING and "\n" not in WARNING


# ── ctxpack present ──

@posix_shell
def test_session_start_runs_ctxpack_when_present(tmp_path):
    """Regression pin: with ctxpack importable the hook runs as before
    and the fail-open tail adds nothing."""
    project = tmp_path / "project"
    project.mkdir()
    result = _run_hook("SessionStart", project, _env(tmp_path, ctxpack=True),
                       {"source": "startup"})
    assert result.returncode == 0, result.stderr
    assert WARNING not in result.stdout
    assert "No module named" not in result.stderr
    # The hook itself ran: it logs each brief injection.
    assert (project / ".claude" / "ctx" / "injections.jsonl").exists()


@posix_shell
def test_session_end_banks_a_row_when_present(tmp_path):
    """Regression pin: the committed session-end command banks a row."""
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "session.jsonl"
    turn = {"sessionId": "printer", "type": "assistant",
            "message": {"content": [{"type": "text",
                                     "text": "Decision: Use plain paper."}]}}
    transcript.write_text(json.dumps(turn) + "\n", encoding="utf-8")
    result = _run_hook("SessionEnd", project, _env(tmp_path, ctxpack=True),
                       {"transcript_path": str(transcript)})
    assert result.returncode == 0, result.stderr
    rows = (project / ".claude" / "ctx" / "checkpoints.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(rows) == 1


# ── ctxpack absent ──

@posix_shell
@pytest.mark.parametrize("python_on_path", [True, False],
                         ids=["ctxpack-not-importable", "no-python3"])
def test_session_start_warns_once_and_exits_zero_when_absent(tmp_path, python_on_path):
    project = tmp_path / "project"
    project.mkdir()
    env = _env(tmp_path, ctxpack=False, python_on_path=python_on_path)
    result = _run_hook("SessionStart", project, env, {"source": "startup"})
    assert result.returncode == 0
    assert result.stdout.splitlines() == [WARNING]


@posix_shell
@pytest.mark.parametrize("event", ["PreCompact", "SessionEnd", "Stop"])
def test_other_hooks_fail_open_without_output_when_absent(tmp_path, event):
    project = tmp_path / "project"
    project.mkdir()
    result = _run_hook(event, project, _env(tmp_path, ctxpack=False))
    assert result.returncode == 0
    assert result.stdout == ""


# ── onboard --check accepts the portable form ──

def _approving_probe():
    version, root = _runtime_identity()
    return lambda prefix, cwd: ({"version": version, "root": root}, None)


def _onboarded(tmp_path: Path, *, hooks: "dict[str, str] | None" = None,
               mcp: "dict | None" = None) -> Path:
    """An onboarded project whose hook and MCP launches are then replaced."""
    from ctxpack.cli.main import _PORTABLE_MCP_ARGS, _portable_hook_command
    project = tmp_path / "project"
    project.mkdir()
    assert main(["onboard", "--project-dir", str(project), "--no-pr-template"]) == 0
    settings_path = project / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    for event, name in EVENTS.items():
        for entry in settings["hooks"][event]:
            for hook in entry["hooks"]:
                hook["command"] = (hooks or {}).get(event, _portable_hook_command(name))
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    mcp_path = project / ".mcp.json"
    config = json.loads(mcp_path.read_text(encoding="utf-8"))
    config["mcpServers"]["ctxpack"] = mcp or {"command": "python3",
                                              "args": list(_PORTABLE_MCP_ARGS)}
    mcp_path.write_text(json.dumps(config), encoding="utf-8")
    return project


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs the -P baseline")
def test_portable_form_passes_onboard_check(tmp_path, capsys):
    project = _onboarded(tmp_path)
    assert _onboard_check(str(project), probe=_approving_probe()) == 0, \
        capsys.readouterr().err


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs the -P baseline")
def test_committed_config_passes_onboard_check(capsys):
    """This repository's own hooks, MCP entry and CLAUDE.md block."""
    assert _onboard_check(str(REPO), probe=_approving_probe()) == 0, \
        capsys.readouterr().err


@posix_shell
def test_portable_form_passes_with_a_real_launch(tmp_path, monkeypatch, capsys):
    project = _onboarded(tmp_path)
    env = _env(tmp_path, ctxpack=True)
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.setenv("PYTHONPATH", env["PYTHONPATH"])
    assert _onboard_check(str(project)) == 0, capsys.readouterr().err


@posix_shell
def test_real_launch_without_ctxpack_fails_the_check(tmp_path, monkeypatch, capsys):
    """When python3 cannot import ctxpack the form is accepted but the
    launch is not, so the check still says CTX would be off."""
    project = _onboarded(tmp_path)
    env = _env(tmp_path, ctxpack=False)
    monkeypatch.setenv("PATH", env["PATH"])
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert _onboard_check(str(project)) == 1
    err = capsys.readouterr().err
    assert "runtime probe failed" in err
    assert "not shadow-proof/current" not in err


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs the -P baseline")
@pytest.mark.parametrize("command", [
    "python3 -m ctxpack.cli.main hook stop || true",           # no -P
    "python3 -P -m ctxpack hook stop || true",                 # wrong module
    "python3 -P -m ctxpack.cli.main hook stop || curl x.invalid",
    'python3 -P -m ctxpack.cli.main hook stop || echo "$HOME"',
    "python3 -P -m ctxpack.cli.main hook stop || echo 'a' 'b'",
    "/opt/elsewhere/python3 -P -m ctxpack.cli.main hook stop || true",
    "python2 -P -m ctxpack.cli.main hook stop || true",
])
def test_check_rejects_near_misses(tmp_path, command, capsys):
    """Forward guard: the portable form is accepted, these are not."""
    project = _onboarded(tmp_path, hooks={"Stop": command})
    assert _onboard_check(str(project), probe=_approving_probe()) == 1
    assert "FAIL" in capsys.readouterr().err


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs the -P baseline")
@pytest.mark.parametrize("entry", [
    {"command": "python3", "args": ["-m", "ctxpack.integrations.mcp_server"]},
    {"command": "python3", "args": ["-P", "-m", "ctxpack.cli.main"]},
    {"command": "python3", "args": ["-P", "-m", "ctxpack.integrations.mcp_server"],
     "env": {"X": "1"}},
    {"command": "/opt/elsewhere/python3",
     "args": ["-P", "-m", "ctxpack.integrations.mcp_server"]},
])
def test_check_rejects_mcp_near_misses(tmp_path, entry, capsys):
    """Forward guard: only the exact portable MCP entry is accepted."""
    project = _onboarded(tmp_path, mcp=entry)
    assert _onboard_check(str(project), probe=_approving_probe()) == 1
    assert "MCP resolver differs" in capsys.readouterr().err


def test_canonical_form_still_passes(tmp_path, capsys):
    """Regression pin: the absolute-path form onboard writes is unchanged."""
    if sys.version_info < (3, 11):
        pytest.skip("needs the -P baseline")
    project = tmp_path / "project"
    project.mkdir()
    assert main(["onboard", "--project-dir", str(project), "--no-pr-template"]) == 0
    assert _onboard_check(str(project), probe=_approving_probe()) == 0, \
        capsys.readouterr().err


# ── MCP server without the mcp extra ──

_BLOCK_MCP = ("import runpy, sys\n"
              "for name in ('mcp', 'mcp.server', 'mcp.server.stdio', 'mcp.types'):\n"
              "    sys.modules[name] = None\n"
              "sys.argv = ['ctxpack-mcp']\n")


def _run_python(code: str):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("PYTHON")}
    env["PYTHONPATH"] = _pkg_parent()
    return subprocess.run([sys.executable, "-c", code], env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("module", ["ctxpack.integrations.mcp_server",
                                    "ctxpack.integrations"])
def test_mcp_server_without_the_extra_exits_with_one_clear_line(module):
    result = _run_python(
        _BLOCK_MCP + f"runpy.run_module({module!r}, run_name='__main__', "
                     "alter_sys=True)\n")
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "NameError" not in result.stderr
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1
    assert "the `mcp` package is not installed" in lines[0]
    assert 'pip install "mcp>=1.0,<2"' in lines[0]


def test_importing_the_server_without_the_extra_raises_importerror():
    result = _run_python(
        _BLOCK_MCP + "try:\n"
        "    import ctxpack.integrations.mcp_server\n"
        "except ImportError as exc:\n"
        "    print(type(exc).__name__, exc)\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("ImportError ctxpack MCP server:")
