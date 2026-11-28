"""Code-map budget: whole files, no mid-line cuts, decisions stay first."""

from __future__ import annotations

import json

from ctxpack.agent.brief import brief, brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.code_map import (
    MapFile,
    fit_map,
    insert_map,
    section_allowance,
)
from ctxpack.core.tokens import count_budget


def _entry(role, content, sid="44444444-d", ts="2026-10-04T10:00:00Z"):
    if role == "assistant" and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "type": role,
        "sessionId": sid,
        "timestamp": ts,
        "isSidechain": False,
        "isMeta": False,
        "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _pack(tmp_path, rows):
    path = tmp_path / "session.jsonl"
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-10-04")
    return str(out)


def _file(display, session_ord, turn, line):
    return MapFile(display, session_ord, turn, display, (line,))


def test_default_share_of_the_default_budget_is_2400():
    assert section_allowance(12000, 0.2) == 2400
    assert section_allowance(80, 0.2) == 16
    assert section_allowance(0, 0.2) == 0


def test_fit_drops_the_lowest_priority_file_first():
    new = _file("src/new.py", 2, 2, "  - `def new_marker(alpha, beta):`")
    old_line = "  - `def old_sentence_must_stay_whole(alpha, beta, gamma):`"
    old = _file("src/old.py", 1, 1, old_line)
    pair = (old, new)
    full = fit_map(pair, 10000, "chars")
    one = fit_map((new,), 10000, "chars")
    assert len(one) < len(full)
    need = next(
        limit for limit in range(1, len(full) + 1)
        if "new_marker" in fit_map(pair, limit, "chars")
        and "old_sentence_must_stay_whole" not in fit_map(pair, limit, "chars")
    )
    fitted = fit_map(pair, need, "chars")
    assert "def new_marker(alpha, beta):" in fitted
    assert "old_sentence_must_stay_whole" not in fitted
    assert "Code map dropped 1 file." in fitted
    assert "src/new.py" in fitted
    assert "src/old.py" not in fitted


def test_fit_never_cuts_a_symbol_line():
    line = "  - `def keep_the_whole_sentence(alpha, beta, gamma):`"
    item = _file("src/a.py", 1, 1, line)
    tight = fit_map((item,), 30, "chars")
    assert tight == ""
    assert "keep_the_whole_sentence" not in tight
    disclosed = fit_map((item,), 40, "chars")
    assert "keep_the_whole_sentence" not in disclosed
    assert disclosed.strip().endswith("Code map dropped 1 file.")
    wide = fit_map((item,), 10000, "chars")
    assert line in wide
    assert "alpha, be`" not in wide


def test_insert_keeps_the_notice_last_and_the_ack():
    body = (
        "## Decisions\n"
        "- Decision: keep the parser path whole.\n"
        "\n"
        "Omitted by budget: dropped 1 decision.\n"
    )
    ack = (
        "CTX-Ack: abc\n"
        "Echo `CTX-Ack: abc` in your next reply or commit message.\n"
    )
    block = "## Code map\n- `src/a.py`\n  - `def retry(n: int) -> int:`\n"
    out = insert_map(body + ack, block)
    assert out.index("keep the parser path whole") < out.index("## Code map")
    assert out.index("## Code map") < out.index("Omitted by budget:")
    assert out.index("Omitted by budget:") < out.index("CTX-Ack:")
    assert "def retry(n: int) -> int:" in out
    assert out.endswith("\n")


def test_map_uses_only_leftover_room_under_the_share(monkeypatch, tmp_path):
    new_line = "  - `def new_marker(alpha, beta, gamma):`"
    old_line = "  - `def old_sentence_must_stay_whole(alpha, beta, gamma):`"
    rows = (
        ("src/new.py", 2, 2, "new", (new_line,)),
        ("src/old.py", 1, 1, "old", (old_line,)),
    )
    monkeypatch.setattr(
        "ctxpack.agent.code_map.load_symbol_files",
        lambda *_a, **_k: rows,
    )
    pair = (
        _file("src/new.py", 2, 2, new_line),
        _file("src/old.py", 1, 1, old_line),
    )
    full = fit_map(pair, 100000, "chars")
    need = next(
        limit for limit in range(1, len(full) + 1)
        if "new_marker" in fit_map(pair, limit, "chars")
        and "old_sentence_must_stay_whole" not in fit_map(pair, limit, "chars")
    )
    budget = need * 5
    ledger = _pack(tmp_path, [_entry("assistant", [
        {"type": "text", "text": "Constraint: do not drop open constraints for the map."},
        {"type": "text", "text": "Decision: keep this decision ahead of the map."},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/new.py"}},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/old.py"}},
    ])])
    off = brief_result(ledger, budget=budget, code_map=False)
    on = brief_result(ledger, budget=budget, code_map_share=0.2)
    assert off.shown["decisions"] == on.shown["decisions"] == 1
    assert off.shown["constraints"] == on.shown["constraints"] == 1
    assert on.text.index("do not drop open constraints") < on.text.index("## Code map")
    assert "keep this decision ahead of the map" in on.text
    assert count_budget(on.text, "chars") <= budget
    start = on.text.index("## Code map")
    notice = on.text.find("Omitted by budget:")
    section = on.text[start:notice if notice != -1 else None]
    assert count_budget(section, "chars") <= section_allowance(budget, 0.2)
    assert new_line.strip() in on.text
    assert "old_sentence_must_stay_whole" not in on.text
    assert "Code map dropped 1 file." in on.text


def _map_chars(text: str) -> int:
    start = text.find("## Code map")
    if start < 0:
        return 0
    rest = text[start:]
    for marker in ("\nOmitted by budget:", "\nCTX-Ack:"):
        idx = rest.find(marker)
        if idx != -1:
            rest = rest[:idx]
    return count_budget(rest, "chars")


def test_floor_reserves_room_without_dropping_decisions(monkeypatch, tmp_path):
    """A full fact budget used to leave the map a scrap. The floor takes
    file lines first and leaves every decision and constraint in place."""
    params = ", ".join(f"p{n}: int" for n in range(24))
    line = f"  - `def handle({params}) -> int:`"

    def fake(_ledger, rows):
        return tuple(
            (path.replace("\\", "/"), session_ord, turn, record_id, (line,))
            for session_ord, turn, record_id, path in rows
        )

    monkeypatch.setattr("ctxpack.agent.code_map.load_symbol_files", fake)
    blocks = []
    for i in range(24):
        blocks.append({"type": "text", "text": (
            f"Constraint: keep policy p{i:02d} on the parser path because "
            f"the session must not drop negation or reorder the live set "
            f"for module m{i:02d}."
        )})
    for i in range(48):
        blocks.append({"type": "text", "text": (
            f"Decision: module m{i:02d} uses strategy s{i:02d} because "
            f"constraint c{i:02d} applies to the parser path and the cache "
            f"key must stay stable across the briefing budget."
        )})
    for i in range(36):
        blocks.append({
            "type": "tool_use", "name": "Edit",
            "input": {"file_path": f"pkg/mod_{i:02d}.py"},
        })
    ledger = _pack(tmp_path, [_entry("assistant", blocks)])
    before = brief_result(ledger, code_map_floor=0)
    after = brief_result(ledger)
    assert before.live["decisions"] == 48
    assert before.live["constraints"] == 24
    assert before.live["files"] == 36
    assert after.shown["decisions"] == before.shown["decisions"] == 48
    assert after.shown["constraints"] == before.shown["constraints"] == 24
    assert after.shown["files"] < before.shown["files"]
    assert count_budget(after.text, "chars") <= 12000
    starved = _map_chars(before.text)
    reserved = _map_chars(after.text)
    assert starved < section_allowance(12000, 0.1)
    assert reserved > starved
    # A file that does not fit whole is omitted, so the map can stop
    # short of the floor by less than one file block.
    one_file = len("- `pkg/mod_00.py`\n") + len(line) + 1
    assert reserved + one_file >= section_allowance(12000, 0.1)


def test_disabled_map_matches_a_missing_parser(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ctxpack.agent.code_map.load_symbol_files",
        lambda *_a, **_k: (
            ("src/a.py", 1, 1, "a", ("  - `def retry(n: int) -> int:`",)),
        ),
    )
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("def retry(n: int) -> int:\n    return n\n", encoding="utf-8")
    ledger = _pack(tmp_path, [_entry("assistant", [
        {"type": "text", "text": "Decision: edit the retry helper."},
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/a.py"}},
    ])])
    (tmp_path / "ctxpack.toml").write_text(
        "[brief]\ncode_map = false\n", encoding="utf-8")
    disabled = brief(ledger, budget=4000)
    assert "## Code map" not in disabled
    forced = brief(ledger, budget=4000, code_map=True)
    assert "def retry(n: int) -> int:" in forced
    assert str(tmp_path) not in forced
