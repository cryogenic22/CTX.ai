"""SessionStart record check: seen / not seen / cannot tell.

The receipt in ``injections.jsonl`` proves only that the hook wrote bytes
to its stdout. Claude Code records a SessionStart it passed on in the
session transcript as an ``attachment`` row of type ``hook_success`` whose
``stdout`` carries the hook's JSON. The checkpoint copies what the
transcript shows (timestamp and sha256 of each SessionStart context, never
the text) into its journal row, and ``ctxpack session stats`` pairs those
records with the receipts.

The transcript format is Claude Code's own and can change without notice,
so the check reports "seen", "not seen" or "cannot tell" and never claims
that the model read anything. Every transcript here is synthetic.
"""

from __future__ import annotations

import hashlib
import io
import json
import random

import pytest

from ctxpack.agent.checkpoint import _claude_project_dir_name, run_checkpoint
from ctxpack.agent.injection_log import (
    INJECTION_LOG, SESSION_START_WINDOW_S, injection_stats,
)
from ctxpack.agent.session_reader import session_stats
from ctxpack.cli.main import main

SID = "5e55a0aa-0000-4000-8000-000000000001"
OTHER = "5e55a0bb-0000-4000-8000-000000000002"
GIST_A = "## Decisions\n- the renderer stores the page title once.\n"
GIST_B = "## Decisions\n- the parser keeps negations in place.\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _turn(role, text, ts, sid=SID, **extra):
    content = text if role == "user" else [{"type": "text", "text": text}]
    row = {"type": role, "sessionId": sid, "timestamp": ts,
           "isSidechain": False, "isMeta": False, "cwd": ".",
           "uuid": f"{role}-{ts}", "message": {"role": role,
                                               "content": content}}
    row.update(extra)
    return row


def _start(ts, context, *, sid=SID, event="SessionStart", source="resume",
           stdout=None, sidechain=False):
    """A Claude Code ``hook_success`` attachment row (synthetic)."""
    if stdout is None:
        stdout = json.dumps({"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": context}})
    return {
        "type": "attachment", "sessionId": sid, "timestamp": ts,
        "isSidechain": sidechain, "uuid": f"att-{ts}-{event}",
        "parentUuid": None,
        "attachment": {
            "type": "hook_success", "hookEvent": event,
            "hookName": f"{event}:{source}", "toolUseID": "tool-1",
            "command": "ctxpack hook session-start", "stdout": stdout,
            "stderr": "", "exitCode": 0, "durationMs": 300, "content": "",
        },
    }


def _checkpoint(tmp_path, rows, *, name="s.jsonl", out=None):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                    encoding="utf-8")
    out = out or tmp_path / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-12-01")
    return out


def _journal_rows(out):
    return [json.loads(line) for line in
            (out / "checkpoints.jsonl").read_text(encoding="utf-8")
            .splitlines() if line.strip()]


def _receipts(out, rows):
    with open(out / INJECTION_LOG, "a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def _receipt(ts, context, *, sid=SID, trigger="resume", outcome="injected",
             schema="ctx-injections/v2"):
    row = {"ts": ts, "schema": schema, "session": sid,
           "source": "session-start", "outcome": outcome,
           "bytes": len(context.encode("utf-8")),
           "sha256": _sha(context) if context else "",
           "gap_warning": False}
    if trigger is not None:
        row["trigger"] = trigger
    return row


def _check(out):
    return session_stats(str(out))["startup_injection"]["transcript_check"]


def _counts(check):
    return (check["seen"], check["not_seen"], check["cannot_tell"])


# ── the hook logs Claude Code's `source` as `trigger` ──


def _run_hook(tmp_path, monkeypatch, capsys, payload_extra):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (home / "projects" / _claude_project_dir_name(str(repo))).mkdir(
        parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    out = repo / ".claude" / "ctx"
    if not (out / "checkpoints.jsonl").exists():
        _checkpoint(tmp_path, [
            _turn("user", "set the title", "2026-11-30T09:00:00Z",
                  sid="prior000-0000"),
            _turn("assistant", "Decision: keep the title in mdsite.toml.",
                  "2026-11-30T09:00:01Z", sid="prior000-0000"),
        ], name="prior.jsonl", out=out)
    payload = {"cwd": str(repo), "session_id": SID, **payload_extra}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", "session-start", "--out", str(out)]) == 0
    capsys.readouterr()
    return out, json.loads(
        (out / INJECTION_LOG).read_text(encoding="utf-8").splitlines()[-1])


def test_hook_logs_each_claude_code_source_as_trigger(
        tmp_path, monkeypatch, capsys):
    for source in ("startup", "resume", "clear", "compact"):
        _, row = _run_hook(tmp_path, monkeypatch, capsys, {"source": source})
        assert row["trigger"] == source
        assert row["source"] == "session-start"   # CTX path key unchanged
        assert row["schema"] == "ctx-injections/v2"


def test_unknown_source_is_logged_as_other_never_echoed(
        tmp_path, monkeypatch, capsys):
    secret = "AKIAIOSFODNN7EXAMPLE"
    out, row = _run_hook(tmp_path, monkeypatch, capsys, {"source": secret})
    assert row["trigger"] == "other"
    assert secret not in (out / INJECTION_LOG).read_text(encoding="utf-8")
    _, row = _run_hook(tmp_path, monkeypatch, capsys, {"source": 42})
    assert row["trigger"] == "other"


def test_absent_source_leaves_no_trigger_key(tmp_path, monkeypatch, capsys):
    """Forward guard (passes on the parent, which logs no trigger at all):
    absent is not zero, so no `source` in the payload means no `trigger`
    on the row, never a made-up value."""
    _, row = _run_hook(tmp_path, monkeypatch, capsys, {})
    assert "trigger" not in row
    _, row = _run_hook(tmp_path, monkeypatch, capsys, {"source": None})
    assert "trigger" not in row


def test_stats_count_triggers_and_unrecorded_rows(tmp_path):
    out = _checkpoint(tmp_path, [
        _turn("user", "go", "2026-12-01T09:00:00Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:05Z"),
    ])
    _receipts(out, [
        _receipt("2026-12-01T08:00:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T08:10:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T08:20:00+00:00", GIST_A, trigger="compact"),
        _receipt("2026-12-01T08:30:00+00:00", GIST_A, trigger=None),
        # a tampered row cannot put free text into the stats output
        _receipt("2026-12-01T08:40:00+00:00", GIST_A,
                 trigger="AKIAIOSFODNN7EXAMPLE"),
    ])
    stats = injection_stats(str(out))
    assert stats["by_trigger"] == {"compact": 1, "other": 1, "resume": 2}
    assert stats["trigger_unrecorded"] == 1
    assert "AKIAIOSFODNN7EXAMPLE" not in json.dumps(stats)


# ── the checkpoint copies what the transcript shows ──


def test_journal_lists_session_start_records_without_their_text(tmp_path):
    out = _checkpoint(tmp_path, [
        _start("2026-12-01T09:00:00.400Z", GIST_A, source="startup"),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Working on it.", "2026-12-01T09:00:03.250Z"),
        _start("2026-12-01T10:00:00.700Z", GIST_B, source="compact"),
        _turn("assistant", "Carrying on.", "2026-12-01T10:00:04.100Z"),
    ])
    row = _journal_rows(out)[-1]
    assert row["session_start_records"] == [
        ["2026-12-01T09:00:00.400Z", _sha(GIST_A)],
        ["2026-12-01T10:00:00.700Z", _sha(GIST_B)],
    ]
    assert row["last_assistant_ts"] == "2026-12-01T10:00:04.100Z"
    assert "session_start_unparsed" not in row
    text = (out / "checkpoints.jsonl").read_text(encoding="utf-8")
    assert "renderer stores the page title" not in text


def test_other_hooks_sidechains_and_other_sessions_are_not_listed(tmp_path):
    """Adversarial: the same context under a different hook event, in a
    sidechain, or stamped with another session id is not a SessionStart
    record of this session. Forward guard on `main` (passes there, which
    writes none of these keys); fails on round 0, which wrote an empty
    list for every row."""
    out = _checkpoint(tmp_path, [
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _start("2026-12-01T09:00:02Z", GIST_A, event="UserPromptSubmit"),
        _start("2026-12-01T09:00:03Z", GIST_A, sidechain=True),
        _start("2026-12-01T09:00:04Z", GIST_A, sid=OTHER),
        _turn("assistant", "Done.", "2026-12-01T09:00:05Z"),
    ])
    row = _journal_rows(out)[-1]
    # no SessionStart record of this session: the row carries none of the
    # new keys, so it packs to the same bytes as before they existed
    for key in ("session_start_records", "session_start_unparsed",
                "last_assistant_ts"):
        assert key not in row


def test_unparsable_stdout_is_counted_not_listed(tmp_path):
    out = _checkpoint(tmp_path, [
        _start("2026-12-01T09:00:00Z", "", stdout="not json"),
        _start("2026-12-01T09:00:01Z", "", stdout=json.dumps(["x"])),
        _start("2026-12-01T09:00:02Z", "", stdout=json.dumps(
            {"hookSpecificOutput": {"additionalContext": 7}})),
        _turn("user", "go", "2026-12-01T09:00:03Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:05Z"),
    ])
    row = _journal_rows(out)[-1]
    assert row["session_start_records"] == []
    assert row["session_start_unparsed"] == 3


def test_pinned_checkpoints_reproduce_the_records(tmp_path):
    rows = [
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:03Z"),
    ]
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _journal_rows(_checkpoint(tmp_path / "a", rows))[-1]
    b = _journal_rows(_checkpoint(tmp_path / "b", rows))[-1]
    assert a["session_start_records"] == [
        ["2026-12-01T09:00:00.400Z", _sha(GIST_A)]]
    assert a["session_start_records"] == b["session_start_records"]
    assert a["last_assistant_ts"] == b["last_assistant_ts"]


# ── pairing receipts with records ──


def _session(tmp_path, *rows):
    return _checkpoint(tmp_path, list(rows))


def test_receipt_with_its_record_is_seen(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [_receipt("2026-12-01T09:00:00+00:00", GIST_A)])
    check = _check(out)
    assert _counts(check) == (1, 0, 0)
    assert check["checked"] == 1
    assert check["by_trigger"] == {
        "resume": {"seen": 1, "not_seen": 0, "cannot_tell": 0}}


def test_identical_text_pairs_once_and_only_inside_the_window(tmp_path):
    """Adversarial, from real data: an unchanged ledger emits the same text
    at every start, so a hash match alone would mark every one of them
    seen. Only the record written within seconds of a receipt pairs with
    it, and each record pairs once."""
    out = _session(
        tmp_path,
        _turn("user", "go", "2026-12-01T08:00:01Z"),
        _turn("assistant", "Working.", "2026-12-01T08:00:20Z"),
        _start("2026-12-01T09:00:00.900Z", GIST_A),
        _turn("assistant", "Done.", "2026-12-01T09:05:00Z"))
    _receipts(out, [
        _receipt("2026-12-01T08:00:00+00:00", GIST_A),   # dropped
        _receipt("2026-12-01T08:59:00+00:00", GIST_A),   # 60.9 s before it
        _receipt("2026-12-01T09:00:00+00:00", GIST_A,    # its own start
                 trigger="compact"),
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),   # a second receipt
        _receipt("2026-12-01T09:00:01+00:00", GIST_A),   # after the record
    ])
    check = _check(out)
    assert _counts(check) == (1, 4, 0)
    # the record pairs with its own start, not the oldest receipt
    assert check["by_trigger"] == {
        "compact": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
        "resume": {"seen": 0, "not_seen": 4, "cannot_tell": 0},
    }


def test_a_record_stamped_just_before_the_receipt_is_cannot_tell(tmp_path):
    """A record never pairs with a later receipt. But an unpaired record of
    the same text stamped shortly before the receipt may be this very start
    under clock skew or a slow receipt write, so the receipt is "cannot
    tell", not "not seen". A record further back than the window is some
    other start."""
    out = _session(
        tmp_path,
        _start("2026-12-01T08:59:59.700Z", GIST_A),   # 0.3 s early
        _start("2026-12-01T09:59:58.000Z", GIST_B),   # a clock 2 s behind
        _start("2026-12-01T10:58:00.000Z", GIST_A),   # 60 s early
        _turn("user", "go", "2026-12-01T11:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T11:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        _receipt("2026-12-01T10:00:00+00:00", GIST_B),
        _receipt("2026-12-01T10:59:00+00:00", GIST_A),
    ])
    assert _counts(_check(out)) == (0, 1, 2)


def test_each_record_pairs_with_the_nearest_earlier_receipt(tmp_path):
    """A dropped start followed within the window by a recorded start of the
    same text: the record belongs to the later receipt, so the per-trigger
    split is right as well as the total."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:05.400Z", GIST_A, source="compact"),
        _turn("user", "go", "2026-12-01T09:00:06Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T09:00:05+00:00", GIST_A, trigger="compact"),
    ])
    assert _check(out)["by_trigger"] == {
        "compact": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
        "resume": {"seen": 0, "not_seen": 1, "cannot_tell": 0},
    }


def test_records_pair_in_time_order_not_file_order(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:03.400Z", GIST_A),
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:04Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        _receipt("2026-12-01T09:00:03+00:00", GIST_A),
    ])
    assert _counts(_check(out)) == (2, 0, 0)


def test_each_receipt_takes_one_record(tmp_path):
    """Regression pin (passes on the parent): two starts of the same text
    in the same second, both recorded, are two seen starts; one receipt
    never takes both records."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.300Z", GIST_A),
        _start("2026-12-01T09:00:00.600Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
    ])
    assert _counts(_check(out)) == (2, 0, 0)


def test_unparsable_records_alone_give_cannot_tell(tmp_path):
    """Regression pin (passes on the parent): a transcript whose only
    SessionStart records cannot be read gives no reason to expect a
    readable one, so a miss there is "cannot tell"."""
    out = _session(
        tmp_path,
        _start("2026-12-01T08:00:00Z", "", stdout="not json"),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [_receipt("2026-12-01T08:30:00+00:00", GIST_A)])
    assert _journal_rows(out)[-1]["session_start_unparsed"] == 1
    assert _counts(_check(out)) == (0, 0, 1)


def test_the_window_is_half_open(tmp_path):
    """Regression pin (passes on the parent): a record pairs from the
    receipt's second up to, but not including, 10 seconds after it."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:09.999Z", GIST_A),
        _start("2026-12-01T10:00:10.000Z", GIST_B),
        _turn("user", "go", "2026-12-01T10:00:11Z"),
        _turn("assistant", "Done.", "2026-12-01T10:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        _receipt("2026-12-01T10:00:00+00:00", GIST_B),
    ])
    assert _counts(_check(out)) == (1, 1, 0)


def _ledger_row(tmp_path, records, receipts,
                last="2026-12-01T11:00:00Z"):
    """A ledger whose journal row is written by hand, so its records can be
    in any order and of any shape. The adapter writes them in transcript
    order."""
    out = tmp_path / "ctx"
    out.mkdir(parents=True)
    row = {"session": SID, "session_start_records": records,
           "last_assistant_ts": last}
    (out / "checkpoints.jsonl").write_text(json.dumps(row) + "\n",
                                           encoding="utf-8")
    _receipts(out, receipts)
    return out


@pytest.mark.parametrize("naive", ["2026-12-01T09:59:59",
                                   "2026-12-01T10:00:00.300"])
def test_a_record_without_a_usable_time_gives_cannot_tell(tmp_path, naive):
    """A record whose time cannot be parsed (a naive timestamp, stamped
    just before or just after the receipt) could be any start of its text,
    so an unpaired receipt of that text is "cannot tell", not "not seen".
    A receipt of other text still reads "not seen"."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _start(naive, GIST_A),
        _turn("user", "go", "2026-12-01T10:40:00Z"),
        _turn("assistant", "Done.", "2026-12-01T11:00:00Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T10:00:00+00:00", GIST_A, trigger="compact"),
        _receipt("2026-12-01T10:30:00+00:00", GIST_B, trigger="clear"),
    ])
    assert _check(out)["by_trigger"] == {
        "clear": {"seen": 0, "not_seen": 1, "cannot_tell": 0},
        "compact": {"seen": 0, "not_seen": 0, "cannot_tell": 1},
        "resume": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
    }


@pytest.mark.parametrize("broken", [
    "not a record",
    ["2026-12-01T09:00:00.500Z", None],
    ["2026-12-01T09:00:00.500Z", 42],
    ["2026-12-01T09:00:00.500", None],
    ["2026-12-01T09:00:00.500", 42],
], ids=["not-a-pair", "null-text", "number-text", "null-text-naive-time",
        "number-text-naive-time"])
def test_an_unreadable_record_entry_gives_cannot_tell(tmp_path, broken):
    """An entry that is not a [time, sha256] pair, or whose text is not a
    string, could be any start at all, so no unpaired receipt of that
    session reads "not seen". Red on 22cbd99 for the four cases with a
    non-string text (#87); "not-a-pair" is a regression pin there. The
    naive-time cases cover the record with no usable time: a null text
    and a number text must both block, whatever the time.
    "number-text-naive-time" came after #88 merged as 45e8a71 and passes
    there, so it is a regression pin on that commit; it is the only case
    red when the string check covers only records with a readable time
    and untimed text is not passed through str()."""
    out = _ledger_row(tmp_path, [
        ["2026-12-01T09:00:00.400Z", _sha(GIST_A)], broken], [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        _receipt("2026-12-01T10:00:00+00:00", GIST_B, trigger="compact"),
    ])
    assert _counts(_check(out)) == (1, 0, 1)


def test_pairing_pairs_as_many_records_as_possible(tmp_path):
    """Nearest-earlier alone is greedy. Receipts at :00 and :09, records at
    :09.1 and :10.0, same text: the :10.0 record can only pair with the :09
    receipt, so the :09.1 record must take the :00 one. Both starts are
    recorded, and both read "seen"."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:09.100Z", GIST_A),
        _start("2026-12-01T09:00:10.000Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:11Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T09:00:09+00:00", GIST_A, trigger="compact"),
    ])
    assert _check(out)["by_trigger"] == {
        "compact": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
        "resume": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
    }


def test_records_out_of_order_in_the_journal_row_still_pair(tmp_path):
    """Regression pin (passes on the #82 merge commit, whose nearest-earlier
    pairing gives the same answer in either order). The check sorts the
    records by time itself. Taken in row order here, the :05.5 record would
    claim the :00 receipt first and the :00.5 record would be left over;
    this test fails if that sort is removed."""
    out = _ledger_row(tmp_path, [
        ["2026-12-01T09:00:05.500Z", _sha(GIST_A)],
        ["2026-12-01T09:00:00.500Z", _sha(GIST_A)]], [
        _receipt("2026-12-01T09:00:00+00:00", GIST_A, trigger="resume"),
        _receipt("2026-12-01T09:00:05+00:00", GIST_A, trigger="compact"),
    ], last="2026-12-01T09:00:30Z")
    assert _check(out)["by_trigger"] == {
        "compact": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
        "resume": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
    }


def _most_pairs_by_search(records, receipts, window):
    """The most one-to-one pairs, by trying every assignment."""
    best = 0

    def walk(step, used, count):
        nonlocal best
        if count + len(records) - step <= best:
            return
        if step == len(records):
            best = count
            return
        at, sha = records[step]
        for spot, (when, text) in enumerate(receipts):
            if spot not in used and text == sha and when <= at < when + window:
                walk(step + 1, used | {spot}, count + 1)
        walk(step + 1, used, count)

    walk(0, frozenset(), 0)
    return best


def test_seen_is_the_most_pairs_possible(tmp_path):
    """400 seeded random cases, receipts on whole seconds and records on
    tenths, two texts, records in random row order: the number of "seen"
    receipts equals the largest one-to-one pairing an exhaustive search
    finds. Record stamps carry three fraction digits, as Claude Code
    writes them; Python 3.10 reads only three or six."""
    rng = random.Random(84)
    texts = [_sha(GIST_A), _sha(GIST_B)]
    for case in range(400):
        receipts = [(rng.randrange(0, 25), rng.choice(texts))
                    for _ in range(rng.randint(1, 5))]
        records = [(rng.randrange(0, 300) / 10, rng.choice(texts))
                   for _ in range(rng.randint(0, 5))]
        expected = _most_pairs_by_search(
            sorted(records), receipts, SESSION_START_WINDOW_S)
        row_order = records[:]
        rng.shuffle(row_order)
        out = _ledger_row(tmp_path / str(case), [
            [f"2026-12-01T09:00:{at:06.3f}Z", sha] for at, sha in row_order], [
            {**_receipt(f"2026-12-01T09:00:{when:02d}+00:00", GIST_A),
             "sha256": sha} for when, sha in receipts],
            last="2026-12-01T10:00:00Z")
        assert _check(out)["seen"] == expected, (case, receipts, records)


def test_not_seen_needs_the_session_to_move_past_the_window(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T08:00:00.300Z", GIST_B),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:05Z"))
    _receipts(out, [
        # no assistant turn 10 s or more after it yet
        _receipt("2026-12-01T09:00:00+00:00", GIST_A),
        # the session moved on well past this one
        _receipt("2026-12-01T08:30:00+00:00", GIST_A),
    ])
    assert _counts(_check(out)) == (0, 1, 1)


def test_cannot_tell_without_a_journal_row_or_the_field(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        # a session no checkpoint has read
        _receipt("2026-12-01T09:00:00+00:00", GIST_A, sid=OTHER),
    ])
    # an older checkpoint row for a third session, written before the
    # field existed: absent is not empty
    third = "5e55a0cc-0000-4000-8000-000000000003"
    rows = _journal_rows(out)
    legacy = dict(rows[-1], session=third)
    for key in ("session_start_records", "last_assistant_ts",
                "session_start_unparsed"):
        legacy.pop(key, None)
    with open(out / "checkpoints.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(legacy) + "\n")
    _receipts(out, [_receipt("2026-12-01T08:00:00+00:00", GIST_A, sid=third)])
    assert _counts(_check(out)) == (0, 0, 2)


def test_a_match_in_another_sessions_transcript_does_not_count(tmp_path):
    _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A, sid=OTHER),
        _turn("user", "go", "2026-12-01T09:00:01Z", sid=OTHER),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z", sid=OTHER))
    out = _checkpoint(tmp_path, [
        _start("2026-12-01T07:00:00.100Z", GIST_B),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"),
    ], name="mine.jsonl")
    _receipts(out, [_receipt("2026-12-01T09:00:00+00:00", GIST_A)])
    assert _counts(_check(out)) == (0, 1, 0)


def test_not_seen_needs_a_claude_code_receipt_and_a_recording_transcript(
        tmp_path):
    """Negative evidence needs a reason to expect the record. A receipt
    with no `trigger` (written before this change, or by the Cursor hook)
    and a transcript holding no SessionStart record at all (a Claude Code
    version that does not write them) both give "cannot tell". A record
    that matches is still "seen" either way."""
    out = _session(
        tmp_path,
        _start("2026-12-01T08:00:00.200Z", GIST_B),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T08:00:00+00:00", GIST_B, trigger=None),
        _receipt("2026-12-01T08:30:00+00:00", GIST_A, trigger=None),
    ])
    assert _counts(_check(out)) == (1, 0, 1)

    bare = _checkpoint(tmp_path, [
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"),
    ], name="bare.jsonl", out=tmp_path / "bare")
    _receipts(bare, [_receipt("2026-12-01T08:30:00+00:00", GIST_A)])
    assert _counts(_check(bare)) == (0, 0, 1)


def test_only_injected_v2_receipts_are_checked(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("user", "go", "2026-12-01T09:00:01Z"),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [
        _receipt("2026-12-01T08:00:00+00:00", "", outcome="empty"),
        _receipt("2026-12-01T08:10:00+00:00", "", outcome="failed"),
        # legacy v1 rows hold an 8-character prefix, which cannot join
        dict(_receipt("2026-12-01T09:00:00+00:00", GIST_A,
                      schema="ctx-injections/v1"), session=SID[:8]),
    ])
    check = _check(out)
    assert check["checked"] == 1
    assert _counts(check) == (0, 0, 1)


def test_no_receipt_log_means_no_check(tmp_path):
    """Forward guard (passes on the parent, which has no check): with no
    receipt log there is nothing to pair, so no check is reported, not a
    check of zero starts."""
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    assert session_stats(str(out))["startup_injection"] == {}


def test_the_check_never_claims_delivery_or_use(tmp_path):
    out = _session(
        tmp_path,
        _start("2026-12-01T09:00:00.400Z", GIST_A),
        _turn("assistant", "Done.", "2026-12-01T09:00:30Z"))
    _receipts(out, [_receipt("2026-12-01T09:00:00+00:00", GIST_A)])
    check = _check(out)
    assert check["measures"] == "sessionstart_record_in_transcript"
    assert check["window_s"] == 10
    words = json.dumps(check).lower()
    for word in ("deliver", "read", "used", "consum"):  # wording-ok: the words this guard forbids
        assert word not in words


# ── end to end: the real hook, then a transcript that records it ──


def test_a_real_hook_receipt_pairs_with_its_transcript_record(
        tmp_path, monkeypatch, capsys):
    import datetime

    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (home / "projects" / _claude_project_dir_name(str(repo))).mkdir(
        parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    out = repo / ".claude" / "ctx"
    _checkpoint(tmp_path, [
        _turn("user", "set the title", "2026-11-30T09:00:00Z",
              sid="prior000-0000"),
        _turn("assistant", "Decision: keep the title in mdsite.toml.",
              "2026-11-30T09:00:01Z", sid="prior000-0000"),
    ], name="prior.jsonl", out=out)

    stdouts = []
    for source in ("compact", "resume"):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"cwd": str(repo), "session_id": SID, "source": source})))
        assert main(["hook", "session-start", "--out", str(out)]) == 0
        stdouts.append(capsys.readouterr().out.strip())
    receipts = [json.loads(line) for line in
                (out / INJECTION_LOG).read_text(encoding="utf-8")
                .splitlines()]

    def at(row, seconds):
        when = datetime.datetime.fromisoformat(row["ts"])
        return (when + datetime.timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # the compaction start is recorded; the resume start is not
    rows = [_start(at(receipts[0], 0.5), "", source="compact",
                   stdout=stdouts[0]),
            _turn("user", "go", at(receipts[1], 1)),
            _turn("assistant", "Done.", at(receipts[1], 30))]
    _checkpoint(tmp_path, rows, name="live.jsonl", out=out)
    check = _check(out)
    assert check["checked"] == 2
    assert check["by_trigger"] == {
        "compact": {"seen": 1, "not_seen": 0, "cannot_tell": 0},
        "resume": {"seen": 0, "not_seen": 1, "cannot_tell": 0},
    }
