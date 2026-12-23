"""Claude Code's SessionStart output fits its limit and ends with the
resume pointer.

Claude Code replaces a hook's ``additionalContext`` past 10,000
characters with a file path and a short preview. It counts characters the
way JavaScript counts string length, in UTF-16 code units, so a character
outside the Basic Multilingual Plane (an emoji, say) counts twice. These
tests measure with their own UTF-16 formula, never with the hook's
``claude_len``, so a wrong ``claude_len`` cannot pass them.

The output's last line points at ``ctxpack session resume``, because the
capped brief can leave facts out. That has to hold at every configured
budget and with the session-start warnings present, since the warnings
share the budget.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from ctxpack.agent.backfill import (
    CoverageReport, SessionCoverage, format_gap_warning)
from ctxpack.agent.brief import BriefConfig
from ctxpack.agent.checkpoint import _claude_project_dir_name, run_checkpoint
from ctxpack.cli import main as cli
from ctxpack.core.tokens import count_budget

CLAUDE_CODE_LIMIT = 10_000
RESUME = "`ctxpack session resume`"
ROCKET = "\U0001F680"
SID = "33333333-c"


def utf16_units(text: str) -> int:
    """JavaScript's ``string.length``: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _entry(role, text, ts):
    content = text if role == "user" else [{"type": "text", "text": text}]
    return {
        "type": role, "sessionId": SID, "timestamp": ts,
        "isSidechain": False, "isMeta": False, "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _ledger(tmp_path, rule):
    """A ledger of 200 constraints, each written by ``rule(i)``."""
    rows = []
    for i in range(200):
        ts = f"2026-10-05T{10 + i // 60}:{i % 60:02d}:00Z"
        rows.append(_entry("user", f"rule {i}", ts))
        rows.append(_entry("assistant", rule(i), ts.replace(":00Z", ":30Z")))
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(transcript), str(out), as_of="2026-10-05")
    return str(out)


def _emoji_ledger(tmp_path):
    return _ledger(tmp_path, lambda i: (
        f"Constraint: rule {i} keeps the marker {ROCKET * 40} exactly as "
        "written."))


def _plain_ledger(tmp_path):
    return _ledger(tmp_path, lambda i: (
        f"Constraint: rule {i} keeps module m{i} on the parser path and "
        "never on the writer path."))


def _hook(ledger, cwd, env=None):
    proc = subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "hook", "session-start",
         "--out", ledger],
        input=json.dumps({"session_id": "new", "cwd": str(cwd)}),
        capture_output=True, text=True, encoding="utf-8", check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout:
        return ""
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]


def _last_line(text):
    return text.rstrip("\n").rsplit("\n", 1)[-1]


def _too_long(n):
    return (f"SessionStart output is {n} UTF-16 units. Claude Code truncates "
            "at 10,000 and JavaScript counts UTF-16. Measure with "
            "claude_len() in ctxpack/cli/main.py, not len().")


def _no_pointer(budget):
    return (f"Output at configured budget {budget} ends without the resume "
            "pointer. Budgets under MIN_SESSION_START_BUDGET are raised to "
            "it when settings load.")


@pytest.mark.parametrize("config", ["", '[brief]\nbudget = 5000\nunit = "tokens"\n'])
def test_emoji_dense_output_stays_under_claude_codes_limit(tmp_path, config):
    """Red on d54b970: the cap counted code points, so a ledger of emoji
    went out at about 9,000 characters but far more UTF-16 units. Under
    either budget unit the output fits Claude Code's limit and still uses
    at least half of it, so the cap does not throw away more than it must."""
    ledger = _emoji_ledger(tmp_path)
    if config:
        (tmp_path / "ctx" / "ctxpack.toml").write_text(config, encoding="utf-8")
    emitted = _hook(ledger, tmp_path)
    # The ledger is dense enough that code points and UTF-16 units differ.
    assert emitted.count(ROCKET) > 1000
    units = utf16_units(emitted)
    assert units <= CLAUDE_CODE_LIMIT, _too_long(units)
    assert units > CLAUDE_CODE_LIMIT // 2
    assert RESUME in _last_line(emitted)


def test_claude_len_counts_utf16_units():
    """``claude_len`` is the hook's one measure of Claude Code's length."""
    claude_len = getattr(cli, "claude_len", None)
    assert claude_len is not None, (
        "ctxpack/cli/main.py has no claude_len(); the cap loop must measure "
        "Claude Code's length in UTF-16 units with it.")
    for text in ("", "plain", "café", ROCKET, f"a{ROCKET}b\n",
                 "中文", "\r\n", ROCKET * 3 + "x" * 5):
        assert claude_len(text) == utf16_units(text), repr(text)


def _warnings(mtime):
    """The two session-start warnings at their longest realistic size.

    The capture-gap line comes from the real formatter, naming the most
    sessions it lists. The integrity line has the hook's wording (see
    ``_cmd_hook`` in ctxpack/cli/main.py) with a six-digit row number.
    """
    gap = format_gap_warning(CoverageReport(sessions=[
        SessionCoverage(session=f"{i:08x}-0000-0000-0000-000000000000",
                        transcript="", mtime=mtime, status="unpacked")
        for i in range(12)]))
    integrity = ("CTX WARNING: ledger integrity check failed (chain break "
                 "at row 123456); treat constraints as unverified.")
    return gap, integrity


# Dense where the warnings and the floor matter, sparse up to the cap.
BUDGETS = sorted(set(range(0, 1201, 100)) | set(range(1500, 9001, 1500)) | {
    1, 50, 250, 999, 1001})


@pytest.mark.parametrize("unit", ["chars", "tokens"])
def test_every_budget_keeps_the_resume_pointer(tmp_path, unit):
    """Red on d54b970: under the size of the warnings the hook printed
    nothing, warnings included, and just above it the warnings without
    the pointer.

    In-process sweep of the configured budget through the same settings
    helper and composer the Claude Code hook uses. The ledger is ASCII, so
    UTF-16 units and characters agree.
    """
    ledger = _plain_ledger(tmp_path)
    gap, integrity = _warnings(time.time() - 86400)
    footer = cli.CLAUDE_SESSION_START_RESUME_LINE
    for budget in BUDGETS:
        configured = budget if unit == "chars" else budget // 4
        settings = cli._claude_session_start_settings(
            BriefConfig(budget=configured, unit=unit))
        for warning in ("", gap, f"{integrity}\n\n{gap}"):
            text, _ = cli._session_start_context(
                ledger, settings, warning, footer)
            if text or warning:
                # Output with a warning is never empty.
                assert _last_line(text) == footer, _no_pointer(configured)
                assert count_budget(text, unit) <= settings.budget
            if warning:
                assert text.startswith(warning.split("\n", 1)[0]), budget
            assert utf16_units(text) <= CLAUDE_CODE_LIMIT


def test_low_budgets_are_raised_when_settings_load():
    """Red on d54b970, which has no floor: the settings helper raises a
    budget under ``MIN_SESSION_START_BUDGET`` to it, in either unit."""
    floor = getattr(cli, "MIN_SESSION_START_BUDGET", None)
    assert floor is not None, (
        "ctxpack/cli/main.py has no MIN_SESSION_START_BUDGET; budgets too "
        "small for the warnings and the resume pointer must be raised to it "
        "when settings load.")
    assert floor <= cli.CLAUDE_SESSION_START_MAX_CHARS
    helper = cli._claude_session_start_settings
    for budget in (0, 1, 250, 300, floor - 1):
        assert helper(BriefConfig(budget=budget)).budget == floor
        assert helper(BriefConfig(budget=budget // 4, unit="tokens")).budget \
            == -(-floor // 4)
    assert helper(BriefConfig(budget=floor)).budget == floor
    kept = BriefConfig(budget=floor + 1)
    assert helper(kept) is kept


@pytest.mark.parametrize("budget", [250, 300])
def test_real_hook_keeps_the_pointer_with_both_warnings(tmp_path, budget):
    """Red on d54b970 at the two budgets the review found: the hook, run as
    Claude Code runs it with a capture gap and a failed integrity check,
    printed no resume pointer (at these budgets it printed nothing, the
    two warnings included)."""
    ledger = _plain_ledger(tmp_path)
    home = tmp_path / "home"
    tdir = home / "projects" / _claude_project_dir_name(str(tmp_path))
    tdir.mkdir(parents=True)
    gone = tdir / "gonesess-0000-0000-0000-000000000000.jsonl"
    gone.write_text(json.dumps({
        "type": "user", "sessionId": gone.stem, "uuid": "u1",
        "message": {"content": "an unpacked session"}}) + "\n",
        encoding="utf-8")
    when = time.time() - 86400
    os.utime(gone, (when, when))
    for path in (tmp_path / "ctx").glob("session-*.ctx"):
        path.write_text(path.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8")
    (tmp_path / "ctx" / "ctxpack.toml").write_text(
        f"[brief]\nbudget = {budget}\n", encoding="utf-8")
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(home))
    emitted = _hook(ledger, tmp_path, env)
    assert RESUME in _last_line(emitted), _no_pointer(budget)
    assert emitted.startswith("CTX WARNING: ledger integrity check failed")
    assert "[ctx capture gap]" in emitted
