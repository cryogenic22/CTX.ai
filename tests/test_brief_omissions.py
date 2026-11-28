"""Budget drops name fact ids. Open constraints are named, not counted."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from ctxpack.agent.brief import brief, brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.session_reader import load_session, session_recall, session_why
from ctxpack.core.tokens import count_budget

_ID_LINE = re.compile(r"Omitted ids: ([0-9a-f,+]+)\.")


def _entry(role, content, ts="2026-10-04T10:00:00Z"):
    if role == "assistant" and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "type": role, "sessionId": "44444444-d", "timestamp": ts,
        "isSidechain": False, "isMeta": False, "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _pack(tmp_path, text):
    path = tmp_path / "session.jsonl"
    rows = [
        _entry("user", "Ship the ledger and keep the rules."),
        _entry("assistant", text, ts="2026-10-04T10:01:00Z"),
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-10-04")
    return str(out)


def _fixture_text() -> str:
    extra = (
        " and the lane stayed red after the retry budget was spent "
        "on that path without a shared lock"
    )
    parts = [
        "Constraint: keep the audit log for milestone 3 after the "
        "milestone ships and do not delete it.",
        "Constraint (M3 only): drop the draft index once this milestone lands.",
    ]
    for index in range(10):
        parts.append(
            f"Decision: module m{index:02d} uses strategy s{index:02d} "
            "because the cache key must stay stable."
        )
        parts.append(
            f"Rationale: strategy s{index:02d} keeps negation order and "
            "avoids a shared lock."
        )
        for kind, why in (
            ("memcached client", "leaked sockets under load"),
            ("file cache", "broke the deterministic replay"),
            ("process cache", "failed because workers did not share state"),
        ):
            parts.append(f"Rejected: the {kind} for m{index:02d} {why}{extra}")
    parts.append(
        "Rejected: the global lock for the last lane failed because it "
        "stalled the queue" + extra
    )
    return "\n".join(parts)


def _ids(text: str) -> list[str]:
    match = _ID_LINE.search(text)
    if not match:
        return []
    body = match.group(1)
    if ",+" in body:
        body = body.split(",+")[0]
    return [item for item in body.split(",") if item]


def test_manifest_lists_sorted_ids_and_recall_works(tmp_path):
    ledger = _pack(tmp_path, _fixture_text())
    tight = brief_result(ledger, budget=4000, unit="chars", code_map=False)
    wide = brief_result(ledger, budget=12000, unit="chars", code_map=False)
    assert count_budget(tight.text, "chars") <= 4000
    assert count_budget(wide.text, "chars") <= 12000
    assert tight.dropped["dead_ends"] > 0
    assert f"dropped {tight.dropped['dead_ends']} dead ends" in tight.text
    assert "dropped 1 constraint" not in tight.text
    ids = _ids(tight.text)
    assert ids
    assert ids == sorted(ids)
    assert all(len(item) == 16 for item in ids)
    assert "Recall: `ctxpack session why <id>`." in tight.text
    assert "  - Rationale:" in wide.text
    doc, sid = load_session(ledger)
    recalled = session_recall(doc, sid, section=ids[0])
    assert recalled["found"] is True
    assert ids[0] in recalled["text"].lower()
    why = session_why(doc, sid, ids[0], ledger_dir=ledger)
    assert why["found"] is True


def test_rejected_lines_sit_under_their_decision(tmp_path):
    ledger = _pack(tmp_path, _fixture_text())
    text = brief(ledger, budget=12000, unit="chars", code_map=False)
    marker = "uses strategy s00"
    start = text.find(marker)
    assert start != -1
    nxt = text.find("\n- Decision:", start)
    block = text[start:nxt if nxt != -1 else None]
    assert "  - Rationale: strategy s00 keeps negation order" in block
    assert "  - Rejected:" in block
    indented = text.count("\n  - Rejected:")
    assert indented > 0
    assert "do not delete it." in text


def test_open_constraint_is_named_not_counted(tmp_path):
    sentence = (
        "Constraint: do not drop this standing rule "
        + ("and keep the audit log intact " * 20)
    ).strip()
    ledger = _pack(tmp_path, sentence)
    result = brief_result(ledger, budget=220, unit="chars", code_map=False)
    assert count_budget(result.text, "chars") <= 220
    assert result.dropped["constraints"] == 1
    assert "dropped 1 constraint" not in result.text
    assert "## Omitted constraints" in result.text
    assert re.search(r"- `[0-9a-f]{16}`", result.text)


def test_hash_seed_does_not_change_omission_bytes(tmp_path):
    ledger = _pack(tmp_path, _fixture_text())
    code = (
        "from ctxpack.agent.brief import brief\n"
        f"print(brief({ledger!r}, budget=4000, unit='chars', code_map=False), end='')\n"
    )
    outs = []
    for seed in ("0", "17"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, env=env, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        outs.append(proc.stdout)
    assert outs[0] == outs[1]
    assert b"Omitted ids:" in outs[0]
