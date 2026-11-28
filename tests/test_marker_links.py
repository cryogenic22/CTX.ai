"""Rationale and Rejected lines link to the nearest prior anchor."""

from __future__ import annotations

import json

from ctxpack.agent.checkpoint import build_gist, run_checkpoint
from ctxpack.agent.live_set import is_milestone_stale
from ctxpack.agent.marker_bind import scope_token
from ctxpack.agent.transcript_parser import parse_transcript


def _entry(role, content, ts="2026-10-04T10:00:00Z"):
    if role == "assistant" and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "type": role,
        "sessionId": "44444444-d",
        "timestamp": ts,
        "isSidechain": False,
        "isMeta": False,
        "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _write(path, rows):
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return str(path)


def _field(entity, key):
    for item in entity.fields:
        if item.key == key:
            return item.value
    return ""


def _by_kind(parsed):
    out: dict[str, list] = {}
    for entity in parsed.corpus.entities:
        kind = entity.name.rsplit("-", 1)[0]
        out.setdefault(kind, []).append(entity)
    return out


def test_scope_token_normalizes_explicit_ids():
    assert scope_token("M3") == "3"
    assert scope_token("milestone 3 only") == "3"
    assert scope_token("step 4") == "4"
    assert scope_token("") == ""


def test_mention_of_milestone_3_is_not_a_scope():
    mention = (
        "Constraint: keep the audit log for milestone 3 after the "
        "milestone ships and do not delete it."
    )
    explicit = "Constraint (M3 only): drop the draft index once this milestone lands."
    until = "Decision: until Milestone 3, build uses the title mdsite as a fallback."
    assert not is_milestone_stale(mention, {"3"})
    assert not is_milestone_stale(mention, {"m3"})
    assert not is_milestone_stale(
        "Constraint: the rule in milestone 3 still applies within milestone 3.",
        {"3"},
    )
    assert is_milestone_stale(explicit, {"3"})
    assert is_milestone_stale(explicit, {"Milestone 3"})
    assert is_milestone_stale(until, {"m3"})


def test_capture_counts_and_same_turn_links(tmp_path):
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
            parts.append(
                f"Rejected: the {kind} for m{index:02d} {why} and the lane "
                "stayed red after the retry budget was spent on that path "
                "without a shared lock"
            )
    parts.append(
        "Rejected: the global lock for the last lane failed because it "
        "stalled the queue and the lane stayed red after the retry budget "
        "was spent on that path without a shared lock"
    )
    path = _write(tmp_path / "session.jsonl", [
        _entry("user", "Ship the ledger and keep the rules."),
        _entry("assistant", "\n".join(parts), ts="2026-10-04T10:01:00Z"),
    ])
    parsed = parse_transcript(path)
    assert parsed.stats.decisions == 10
    assert parsed.stats.constraints == 2
    assert parsed.stats.failed_approaches == 31
    assert parsed.stats.rationales == 10
    kinds = _by_kind(parsed)
    linked_rejected = [
        entity for entity in kinds["FAILED-APPROACH"]
        if _field(entity, "LINKED-FACT-ID")
    ]
    linked_notes = [
        entity for entity in kinds["RATIONALE"] if _field(entity, "LINKED-FACT-ID")
    ]
    assert len(linked_rejected) == 31
    assert len(linked_notes) == 10
    decision_ids = {_field(entity, "FACT-ID") for entity in kinds["DECISION"]}
    for entity in linked_notes:
        assert _field(entity, "LINKED-FACT-ID") in decision_ids
    mention = next(
        entity for entity in kinds["CONSTRAINT"] if "do not delete" in _field(entity, "RULE")
    )
    scoped = next(
        entity for entity in kinds["CONSTRAINT"] if "(M3 only)" in _field(entity, "RULE")
    )
    assert "do not delete it." in _field(mention, "RULE")
    assert _field(scoped, "RULE").startswith("Constraint (M3 only):")


def test_link_is_nearest_preceding_anchor_in_the_same_turn(tmp_path):
    first = (
        "Decision: keep the cache in redis.\n"
        "Rationale: redis survives a process restart.\n"
        "Rejected: the process dict, because it breaks test isolation.\n"
        "Constraint: do not share that dict across workers.\n"
        "Rejected: the file cache, because it broke the deterministic replay."
    )
    second = "Rejected: the later queue, because it stalled the workers badly."
    path = _write(tmp_path / "session.jsonl", [
        _entry("assistant", first),
        _entry("assistant", second, ts="2026-10-04T10:05:00Z"),
    ])
    kinds = _by_kind(parse_transcript(path))
    decisions = { _field(entity, "DECISION"): _field(entity, "FACT-ID")
                  for entity in kinds["DECISION"] }
    constraints = { _field(entity, "RULE"): _field(entity, "FACT-ID")
                    for entity in kinds["CONSTRAINT"] }
    by_note = {_field(entity, "NOTE"): entity for entity in kinds["FAILED-APPROACH"]}
    notes = {_field(entity, "NOTE"): entity for entity in kinds["RATIONALE"]}
    redis = decisions["Decision: keep the cache in redis."]
    rule = next(fid for text, fid in constraints.items() if "do not share" in text)
    assert _field(notes["Rationale: redis survives a process restart."],
                  "LINKED-FACT-ID") == redis
    assert _field(by_note["Rejected: the process dict, because it breaks test isolation."],
                  "LINKED-FACT-ID") == redis
    assert _field(by_note["Rejected: the file cache, because it broke the deterministic replay."],
                  "LINKED-FACT-ID") == rule
    later = by_note["Rejected: the later queue, because it stalled the workers badly."]
    assert _field(later, "LINKED-FACT-ID") == ""


def test_scope_line_and_mention_diverge_in_the_gist(tmp_path):
    text = (
        "Constraint: keep the audit log for milestone 3 after the "
        "milestone ships and do not delete it.\n"
        "Constraint (M3 only): drop the draft index once this milestone lands.\n"
        "Constraint: keep every release note after the milestone work ends.\n"
        "Scope: M3"
    )
    path = _write(tmp_path / "session.jsonl", [_entry("assistant", text)])
    parsed = parse_transcript(path)
    open_gist = build_gist(parsed, done_milestones=())
    done = build_gist(parsed, done_milestones={"3"})
    assert "do not delete it." in done
    assert "drop the draft index" not in done
    assert "keep every release note" not in done
    assert "Dropped 2 stale items" in done
    assert "drop the draft index" in open_gist
    assert "keep every release note" in open_gist
    out = tmp_path / "ctx"
    run_checkpoint(path, str(out), as_of="2026-10-04")
    ledger = next(out.glob("session-*.ctx")).read_text(encoding="utf-8")
    assert "SCOPE:3" in ledger.replace(" ", "")
