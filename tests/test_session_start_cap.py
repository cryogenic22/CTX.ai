"""Claude Code's SessionStart output stays under its 10,000-character cap.

Claude Code replaces a hook's ``additionalContext`` over 10,000 characters
with a file path and a 2,000-character preview. The SessionStart hook for
Claude Code therefore uses the lower of the configured brief budget and
``CLAUDE_SESSION_START_MAX_CHARS``. ``ctxpack brief`` and the Cursor hook
keep the configured budget (12,000 characters by default).
"""

from __future__ import annotations

import json
import subprocess
import sys

from ctxpack.agent.brief import BriefConfig, brief, brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.core import factid
from ctxpack.core.tokens import count_budget

CLAUDE_CODE_CAP = 10000
# The hook's cap, restated here so the behaviour tests also run against a
# commit that does not have the constant yet.
CLAUDE_SESSION_START_MAX_CHARS = 9000
OLD = ("Decision: the renderer keeps the page title in the front matter of "
       "every page, so a site rename touches each page.")
NEW = "Decision: the renderer stores the page title once, in mdsite.toml."


def _entry(role, text, sid, ts):
    content = text if role == "user" else [{"type": "text", "text": text}]
    return {
        "type": role, "sessionId": sid, "timestamp": ts,
        "isSidechain": False, "isMeta": False, "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _large_ledger(tmp_path):
    """A changed choice plus enough decisions to pass 12,000 characters."""
    rows = [
        _entry("user", "set the title", "11111111-a", "2026-10-04T09:00:00Z"),
        _entry("assistant", OLD, "11111111-a", "2026-10-04T09:00:01Z"),
        _entry("user", "change it", "22222222-b", "2026-10-05T09:00:00Z"),
        _entry("assistant",
               f"{NEW}\nSupersedes: {factid.fact_id('DECISION', OLD)} — "
               "mdsite.toml now owns the title.",
               "22222222-b", "2026-10-05T09:00:01Z"),
    ]
    for i in range(150):
        ts = f"2026-10-05T1{i // 60}:{i % 60:02d}:00Z"
        rows.append(_entry("user", f"step {i}", "22222222-b", ts))
        rows.append(_entry(
            "assistant",
            f"Decision: module m{i} uses strategy s{i} because constraint "
            f"c{i} applies to the parser path.",
            "22222222-b", ts.replace(":00Z", ":30Z")))
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(transcript), str(out), as_of="2026-10-05")
    return str(out)


def _hook(ledger, payload, *extra):
    proc = subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", "hook", "session-start",
         "--out", ledger, *extra],
        input=json.dumps(payload), capture_output=True, text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _claude_context(ledger, tmp_path):
    out = _hook(ledger, {"session_id": "new", "cwd": str(tmp_path)})
    return out["hookSpecificOutput"]["additionalContext"]


def test_claude_session_start_stays_under_the_cap(tmp_path):
    """Red on the parent commit: the default 12,000 budget passed through."""
    ledger = _large_ledger(tmp_path)
    # The ledger is big enough that the default brief overflows the cap.
    assert count_budget(brief(ledger), "chars") > CLAUDE_CODE_CAP
    emitted = _claude_context(ledger, tmp_path)
    assert len(emitted) <= CLAUDE_SESSION_START_MAX_CHARS < CLAUDE_CODE_CAP


def test_claude_session_start_keeps_the_conflicts_block_whole(tmp_path):
    """Red on the parent commit: the output it checks was over the cap."""
    ledger = _large_ledger(tmp_path)
    emitted = _claude_context(ledger, tmp_path)
    assert len(emitted) < CLAUDE_CODE_CAP
    assert "Changed choices" in emitted
    assert f"was: {OLD.removeprefix('Decision: ')}\n" in emitted
    assert f"now: {NEW}\n" in emitted


def test_tokens_budget_is_capped_to_the_same_characters(tmp_path):
    """Red on the parent commit: 5,000 tokens let about 20,000 chars out."""
    ledger = _large_ledger(tmp_path)
    (tmp_path / "ctx" / "ctxpack.toml").write_text(
        '[brief]\nbudget = 5000\nunit = "tokens"\n', encoding="utf-8")
    emitted = _claude_context(ledger, tmp_path)
    assert len(emitted) <= CLAUDE_SESSION_START_MAX_CHARS


def test_integrity_warning_shares_the_capped_budget(tmp_path):
    """Red on the parent commit: warning plus brief went over the cap."""
    ledger = _large_ledger(tmp_path)
    for path in (tmp_path / "ctx").glob("session-*.ctx"):
        path.write_text(path.read_text(encoding="utf-8") + "\n",
                        encoding="utf-8")
    emitted = _claude_context(ledger, tmp_path)
    assert emitted.startswith("CTX WARNING: ledger integrity check failed")
    assert len(emitted) <= CLAUDE_SESSION_START_MAX_CHARS


def test_a_smaller_configured_budget_still_wins(tmp_path):
    """Regression pin: a budget under the cap is used as configured."""
    ledger = _large_ledger(tmp_path)
    (tmp_path / "ctx" / "ctxpack.toml").write_text(
        "[brief]\nbudget = 3000\n", encoding="utf-8")
    emitted = _claude_context(ledger, tmp_path)
    assert count_budget(emitted, "chars") <= 3000
    assert emitted.strip() == brief(ledger).strip()


def test_brief_keeps_its_12000_default(tmp_path):
    """Regression pin: the cap is for Claude Code's hook only."""
    ledger = _large_ledger(tmp_path)
    result = brief_result(ledger)
    assert result.budget == 12000
    assert count_budget(result.text, "chars") > CLAUDE_SESSION_START_MAX_CHARS


def test_cursor_session_start_is_not_capped(tmp_path):
    """Regression pin: Cursor's hook keeps the configured budget."""
    ledger = _large_ledger(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    out = _hook(ledger, {"conversation_id": "new",
                         "workspace_roots": [str(project)]},
                "--harness", "cursor")
    emitted = out["additional_context"]
    assert len(emitted) > CLAUDE_SESSION_START_MAX_CHARS
    assert emitted.strip() == brief(ledger).strip()


def test_settings_helper_caps_chars_and_tokens():
    """Forward guard: the helper's arithmetic for both units."""
    from ctxpack.cli import main as cli

    assert cli.CLAUDE_SESSION_START_MAX_CHARS == CLAUDE_SESSION_START_MAX_CHARS
    _claude_session_start_settings = cli._claude_session_start_settings
    cap = CLAUDE_SESSION_START_MAX_CHARS
    assert _claude_session_start_settings(BriefConfig()).budget == cap
    small = BriefConfig(budget=500)
    assert _claude_session_start_settings(small) is small
    tokens = _claude_session_start_settings(
        BriefConfig(budget=5000, unit="tokens"))
    assert (tokens.budget, tokens.unit) == (cap // 4, "tokens")
    # A tokens budget of cap // 4 cannot let more than cap characters out.
    assert count_budget("x" * cap, "tokens") <= cap // 4
    assert count_budget("x" * (cap + 1), "tokens") > cap // 4
