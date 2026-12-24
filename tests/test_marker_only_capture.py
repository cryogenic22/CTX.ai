"""Binding lanes show only facts a marker line stated.

The parser banks some sentences with no marker: a user sentence that
holds a word such as "never" (basis ``user_imperative``) and an assistant
sentence with a decision verb (basis ``inferred``). Those rows stay in
the ledger with their basis, but no surface may show them as a decision
taken or a rule to follow. Unmarked user sentences go to a section that
says it is not binding, assistant ones are counted, and one line says how
to list both.

Every test here fails on f383f5b unless its docstring says otherwise.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import random
import subprocess
from pathlib import Path

import pytest

import ctxpack.agent.checkpoint as cp
from ctxpack.agent.brief import _collect_items, brief, brief_result
from ctxpack.agent.checkpoint import build_gist, build_project_gist, run_checkpoint
from ctxpack.agent.capture_config import CaptureConfig
from ctxpack.agent.conflict_lint import lint_decisions
from ctxpack.agent.live_set import (
    is_unmarked,
    live_set_from_records,
    unmarked_note_short,
)
from ctxpack.agent.session_reader import (
    load_session,
    session_decisions,
    session_recall,
    session_resume,
    session_unmarked,
    session_why,
)
from ctxpack.agent.step_brief import step_brief
from ctxpack.agent.transcript_parser import parse_transcript
from ctxpack.agent.verify import _load_facts, _without_emphasis, verify
from ctxpack.cli.main import main
from ctxpack.core.factid import fact_id
from ctxpack.core.tokens import count_budget

USER_DEBRIS = [
    "The audit's sharpest point is that nobody has ever measured how often "
    "the agents drift, so never assume it.",
    "The reviewer notes that the authors built the tool, so they shouldn't "
    "grade it themselves.",
    "> Never merge on a Friday.",
]
ASSISTANT_DEBRIS = [
    "Working on item 3 now: I've reproduced the crash and I'm choosing the "
    "smallest fix.",
    "I'll use a fresh directory rather than removing one.",
    "Its root cause is that the assertion compares two short wall-clock loops.",
]
# Neither the old rules nor the new ones bank these.
NEVER_BANKED = [
    "Checking whether the reviewer has replied yet.",
    "Run three arms on about 8 tasks, 3 repeats each.",
]
MARKED_RULE = "Constraint: no rules-file generation until marker-only capture ships."
MARKED_DECISIONS = [
    "Decision: the seed uses a fixed session id.",
    "- **Decision:** bulleted and bold forms still count.",
]
USER_ORDER = "Never push to main without asking me first."
TITLE = "Unmarked, not binding"
LIST = "ctxpack session decisions --unmarked"


def _entry(role, content, sid):
    return {"type": role, "sessionId": sid, "isSidechain": False,
            "timestamp": "2026-12-06T10:00:00Z", "isMeta": False,
            "message": {"role": role, "content": content}}


def _pack(tmp_path, out, sid, user, assistant):
    rows = [_entry("user", text, sid) for text in user]
    rows += [_entry("assistant", [{"type": "text", "text": text}], sid)
             for text in assistant]
    path = tmp_path / f"{sid}.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    run_checkpoint(str(path), str(out), as_of="2026-12-06")
    return str(path)


def _sections(text):
    """Heading (text before any bracket) -> body, for ``## `` headings."""
    out = {"": ""}
    name = ""
    for line in text.splitlines():
        if line.startswith("## "):
            name = line[3:].split(" (")[0]
            out[name] = ""
        else:
            out[name] += line + "\n"
    return out


def _bare(text):
    """The sentence as it is banked: no quote mark or bullet in front."""
    return text.lstrip("> -")


@pytest.fixture
def mixed(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "mixed001", USER_DEBRIS,
          ASSISTANT_DEBRIS + NEVER_BANKED + [MARKED_RULE] + MARKED_DECISIONS)
    return out


def _assert_lanes(text, constraints_title):
    parts = _sections(text)
    binding = parts[constraints_title] + parts["Decisions"]
    assert MARKED_RULE in parts[constraints_title]
    for decision in MARKED_DECISIONS:
        assert _bare(decision) in parts["Decisions"]
    for debris in USER_DEBRIS:
        assert _bare(debris) not in binding
        assert _bare(debris) in parts[TITLE]
    for debris in ASSISTANT_DEBRIS + NEVER_BANKED:
        assert debris not in text
    # One line, with the split that the bank holds.
    lines = [line for line in text.splitlines() if LIST in line]
    assert len(lines) == 1
    assert "6 candidates" in lines[0]
    assert "3 from user turns, 3 from assistant turns" in lines[0]


def test_session_gist_keeps_unmarked_rows_out_of_the_binding_sections(mixed):
    _assert_lanes((mixed / "latest-gist.md").read_text(encoding="utf-8"),
                  "Constraints")


def test_legacy_gist_render_applies_the_same_split(tmp_path):
    path = _pack(tmp_path, tmp_path / "ctx", "legacy01", USER_DEBRIS,
                 ASSISTANT_DEBRIS + [MARKED_RULE] + MARKED_DECISIONS)
    _assert_lanes(build_gist(parse_transcript(path)), "Constraints")


def test_brief_keeps_unmarked_rows_out_of_open_constraints(mixed):
    _assert_lanes(brief(str(mixed)), "Open constraints")
    result = brief_result(str(mixed))
    assert result.live["constraints"] == 1
    assert result.live["decisions"] == 2
    assert result.live["unmarked"] == 3


def test_session_start_output_applies_the_split(mixed, monkeypatch, capsys, tmp_path):
    import io
    payload = json.dumps({"session_id": "other001", "cwd": str(tmp_path)})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert main(["hook", "session-start", "--out", str(mixed)]) == 0
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    _assert_lanes(text, "Open constraints")


def test_project_gist_applies_the_split(mixed, tmp_path):
    _pack(tmp_path, mixed, "later001", ["Please carry on with the next item."], [])
    text = (mixed / "project-gist.md").read_text(encoding="utf-8")
    _assert_lanes(text, "Constraints")


def test_project_gist_with_only_inferred_rows_still_counts_them(tmp_path):
    """Absent is not zero: a rollup whose only rows are inferred decisions
    must not vanish."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "infer001", [], [ASSISTANT_DEBRIS[1]])
    text = build_project_gist(str(out))
    assert "1 candidate in these sessions" in text
    assert "## " not in text


def test_project_gist_keeps_rows_from_before_source_role(tmp_path):
    """Regression pin: the committed project-gist.md holds rows older than
    the SOURCE-ROLE field, and the seed must rebuild it byte for byte. The
    brief, which a new session reads, has no such exception."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "older001", [USER_ORDER], [])
    path = out / "session-older001.ctx"
    path.write_text("\n".join(
        line for line in path.read_text(encoding="utf-8").split("\n")
        if not line.startswith("SOURCE-ROLE:")), encoding="utf-8")
    parts = _sections(build_project_gist(str(out)))
    assert USER_ORDER in parts["Constraints"] and TITLE not in parts


def test_the_brief_has_no_exception_for_older_rows(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "older001", [USER_ORDER], [])
    path = out / "session-older001.ctx"
    path.write_text("\n".join(
        line for line in path.read_text(encoding="utf-8").split("\n")
        if not line.startswith("SOURCE-ROLE:")), encoding="utf-8")
    parts = _sections(brief(str(out)))
    assert "Open constraints" not in parts and USER_ORDER in parts[TITLE]


def _assert_trio(result):
    assert [r["text"] for r in result["constraints"]] == [MARKED_RULE]
    assert [r["text"] for r in result["decisions"]] == [
        _bare(text) for text in MARKED_DECISIONS]


def test_session_decisions_lists_unmarked_rows_apart_with_a_label(mixed):
    result = session_decisions(*load_session(str(mixed)))
    _assert_trio(result)
    rows = result["unmarked"]
    assert [r["text"] for r in rows] == [
        _bare(text) for text in USER_DEBRIS + ASSISTANT_DEBRIS]
    assert {r["label"] for r in rows} == {"unmarked"}
    assert [r["basis"] for r in rows] == ["user_imperative"] * 3 + ["inferred"] * 3
    assert result["counts"]["unmarked"] == 6


def test_resume_shows_marked_rows_and_counts_the_rest(mixed, capsys):
    for result in (session_resume(str(mixed)),
                   session_resume(str(mixed), "mixed001")):
        _assert_trio(result)
        assert result["counts"]["unmarked"] == 6
        assert "6 candidates" in result["unmarked"] and LIST in result["unmarked"]
        assert "\n" not in result["unmarked"]
    assert main(["session", "resume", "--ledger", str(mixed)]) == 0
    out = capsys.readouterr().out
    assert LIST in out.split("--- startup gist ---")[0]


def test_the_named_command_and_its_mcp_twin_list_every_session(mixed, tmp_path, capsys):
    pytest.importorskip("mcp")
    from ctxpack.integrations.mcp_server import handle_resume, handle_session_decisions
    _pack(tmp_path, mixed, "second01", [USER_ORDER], [])
    assert main(["session", "decisions", "--unmarked", "--ledger", str(mixed)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 7
    assert [r["session"] for r in listed["unmarked"]] == ["mixed001"] * 6 + ["second01"]
    assert listed["unmarked"][-1]["text"] == USER_ORDER
    assert "7 candidates across all sessions" in brief(str(mixed))
    assert json.loads(handle_session_decisions(
        {"ledger_dir": str(mixed), "unmarked": True})) == listed
    assert main(["session", "decisions", "--unmarked", "--session", "second01",
                 "--ledger", str(mixed)]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1
    _assert_trio(json.loads(handle_session_decisions(
        {"ledger_dir": str(mixed), "session": "mixed001"})))
    _assert_trio(json.loads(handle_resume(
        {"ledger_dir": str(mixed), "session": "mixed001"})))


def test_the_list_command_reports_a_missing_ledger(tmp_path, capsys):
    """An unknown ledger is an error, never a count of zero."""
    assert main(["session", "decisions", "--unmarked",
                 "--ledger", str(tmp_path / "none")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: no session ledger yet: no checkpoint has run." in captured.err


def test_a_retracted_candidate_leaves_the_count_and_the_list(mixed, tmp_path, capsys):
    row = session_decisions(*load_session(str(mixed)))["unmarked"][0]
    _pack(tmp_path, mixed, "retract1", [],
          [f"Retracted: {row['fact_id']} - a relayed remark, not a rule."])
    assert "5 candidates across all sessions" in brief(str(mixed))
    assert main(["session", "decisions", "--unmarked", "--ledger", str(mixed)]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 5


def test_unmarked_rows_stay_in_the_ledger_and_can_be_recalled(mixed):
    """Regression pin: moved, never deleted. The .ctx row, its basis and
    both recall paths are as before."""
    doc, sid = load_session(str(mixed))
    for text, basis in ((_bare(USER_DEBRIS[1]), "user_imperative"),
                        (ASSISTANT_DEBRIS[1], "inferred")):
        found = [{f["key"]: f["value"] for f in match["fields"]}
                 for match in session_why(doc, sid, text)["matches"]]
        fields = next(row for row in found if row["BASIS"] == basis)
        assert text in session_recall(doc, sid, section=fields["FACT-ID"])["text"]


def test_a_session_with_no_markers_still_shows_the_users_instruction(tmp_path):
    """The first session of someone who never writes a marker."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "first001", [USER_ORDER], [ASSISTANT_DEBRIS[1]])
    for text in ((out / "latest-gist.md").read_text(encoding="utf-8"),
                 brief(str(out))):
        parts = _sections(text)
        assert USER_ORDER in parts[TITLE]
        assert "Constraints" not in parts and "Open constraints" not in parts
        assert "Decisions" not in parts
        assert "2 candidates" in text and LIST in text


def test_no_unmarked_row_means_no_count_line_in_the_gist(tmp_path):
    """The gist bytes of a fully marked session do not move (the committed
    seed depends on it). JSON output still says zero."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "marked01", [], [MARKED_RULE] + MARKED_DECISIONS)
    assert "nmarked" not in (out / "latest-gist.md").read_text(encoding="utf-8")
    assert "nmarked" not in brief(str(out))
    result = session_resume(str(out))
    assert result["unmarked"] == "" and result["counts"]["unmarked"] == 0


@pytest.mark.parametrize("line", [
    "Constraint: never push to main.",
    "- Constraint: never push to main.",
    "**Constraint:** never push to main.",
    "- **Constraint (M3 only):** never push to main.",
])
def test_a_marker_line_the_user_wrote_is_binding(tmp_path, line):
    """Forward guard: the parser stamps a user's marker line
    ``user_imperative`` too, so a split on basis alone would demote it."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "usermark", [line], [])
    gist = _sections((out / "latest-gist.md").read_text(encoding="utf-8"))
    assert _bare(line) in gist["Constraints"] and TITLE not in gist
    assert _bare(line) in _sections(brief(str(out)))["Open constraints"]


@pytest.mark.parametrize("kind,basis,text,expected", [
    ("CONSTRAINT", "user_imperative", "Never push to main.", True),
    ("CONSTRAINT", "user_imperative", "Constraint: never push.", False),
    ("CONSTRAINT", "user_imperative", "`Constraint:` lines must not wrap.", True),
    ("CONSTRAINT", "user_imperative", "This constraint: never push.", True),
    ("CONSTRAINT", "marker_stated", "Invariant: never push.", False),
    # A quoted or numbered marker line in an assistant turn: the parser saw
    # no marker, and the stored text has lost the quote mark.
    ("DECISION", "inferred", "Decision: we'll use the cache.", True),
    # Basis not recorded: unknown is not unmarked.
    ("CONSTRAINT", "", "Never push to main.", False),
    # Dead ends have their own unmarked convention and stay where they are.
    ("FAILED-APPROACH", "inferred", "The cache didn't work.", False),
])
def test_what_counts_as_unmarked(kind, basis, text, expected):
    assert is_unmarked(kind, basis, text) is expected


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_fact_marked_in_any_session_is_marked(order):
    rows = [{"fact_id": "a" * 16, "kind": "DECISION", "turn": 1,
             "text": "Decision: we'll use the cache.", "basis": basis}
            for basis in ("inferred", "marker_stated")]
    live = live_set_from_records([rows[i] for i in order])
    assert live.live_ids == {"a" * 16} and live.unmarked_ids == frozenset()
    # A copy with no recorded basis is not evidence of a marker.
    live = live_set_from_records([rows[0], {**rows[0], "basis": ""}])
    assert live.unmarked_ids == {"a" * 16}


def test_an_earlier_unmarked_copy_does_not_date_the_marked_one():
    """Red before the marked copy replaced the unmarked one whole: the row
    kept the older session and turn, so it was the first to be dropped."""
    row = {"fact_id": "a" * 16, "kind": "DECISION",
           "text": "Decision: we'll use the cache."}
    live = live_set_from_records([
        {**row, "session": "one", "turn": 1, "basis": "inferred"},
        {**row, "session": "two", "turn": 9, "basis": "marker_stated"}])
    held, = live.facts
    assert (held.session, held.turn) == ("two", 9)


def test_budget_drops_unmarked_rows_before_any_binding_row(tmp_path, monkeypatch):
    """The rank floor for constraints must not keep an unmarked sentence in
    the gist at the cost of a marked decision."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "budget01", [
        f"Never touch the generated file number {i} in the build tree." for i in range(6)],
        [f"Decision: keep module {i} on the synchronous code path." for i in range(6)])
    full = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert _sections(full)[TITLE].count("- ") == 6
    path = str(tmp_path / "budget01.jsonl")
    ranks = cp.rank.fold_events(cp.rank.load_events(str(out / "events.jsonl")))
    # Room for the header and the six decisions, not for much else.
    asked = [i for i, line in enumerate(full.splitlines()) if line.startswith("## Unmarked")]
    room = cp._count_bpe("\n".join(full.splitlines()[:asked[0]])) + 40
    monkeypatch.setattr(cp, "GIST_BPE_BUDGET", room)
    monkeypatch.setattr(cp, "PROJECT_GIST_BPE_BUDGET", room)
    for text in (build_gist(parse_transcript(path), ranks=ranks),
                 build_project_gist(str(out), ranks=ranks)):
        parts = _sections(text)
        assert parts["Decisions"].count("- ") == 6
        assert parts.get(TITLE, "").count("- ") < 6
        assert "6 candidates" in text


def test_the_count_survives_a_brief_too_small_for_the_rows(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "tight001", [
        f"Never touch the generated file number {i} in the build tree. " * 2
        for i in range(40)],
        [f"Decision: keep module {i} on the synchronous code path." for i in range(5)])
    result = brief_result(str(out), budget=1000)
    assert "40 candidates across all sessions" in result.text
    assert len(result.text) <= 1000 and result.shown["decisions"] == 5
    assert result.shown["unmarked"] > 0 and result.dropped["unmarked"] > 0


def test_step_brief_labels_an_unmarked_row(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "steps001",
          ["Never touch the auth service until milestone 3 is done."], [])
    parts = _sections(step_brief(str(out), "M3").text)
    assert "auth service" in parts[TITLE] and "Open constraints" not in parts


def test_step_brief_counts_an_unmarked_decision(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "steps002", [], [
        "We chose Redis until milestone 3 because it is simple.\n"
        "Rejected: Memcached loses data on restart.",
        "Decision (M3 only): keep sqlite for the queue."])
    result = step_brief(str(out), "M3")
    assert "chose Redis" not in result.text
    assert "Memcached" in result.text and "keep sqlite" in result.text
    assert "1 candidate for this step" in result.text and LIST in result.text
    assert result.unmarked == json.loads(result.to_json())["unmarked"] == 1
    # The count takes only spare room, and the JSON keeps it when there is none.
    plain = result.text.index("_" + TITLE)
    bare = result.text[:plain] + result.text[result.text.index("<<<end"):]
    tight = step_brief(str(out), "M3", budget=len(bare))
    assert tight.text == bare and tight.ids == result.ids and tight.unmarked == 1
    short = step_brief(str(out), "M3", budget=len(bare) + 90)
    assert LIST in short.text and "candidate" not in short.text


def test_step_brief_with_only_an_unmarked_decision_is_not_silent(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "steps003", [],
          ["We chose Redis until milestone 3 because it is simple."])
    result = step_brief(str(out), "M3")
    assert result.ids == () and LIST in result.text
    assert step_brief(str(out), "M4").text == ""
    # An id from another step does not silence it: no row of this step was seen.
    assert LIST in step_brief(str(out), "M3", seen=["f" * 16]).text


@pytest.mark.parametrize("row", [
    "Decision (M3 only): keep sqlite for the queue.",
    "Rejected: Memcached loses data on restart.",
])
def test_step_brief_is_empty_once_every_row_was_seen(tmp_path, row):
    """The count alone is not news: its rows have no id to pass back."""
    out = tmp_path / "ctx"
    chose = "We chose Redis until milestone 3 because it is simple."
    _pack(tmp_path, out, "steps004",
          ["Never touch the auth service until milestone 3 is done."],
          [f"{chose}\n{row}"])
    first = step_brief(str(out), "M3")
    assert len(first.ids) == 2 and LIST in first.text and first.unmarked == 2
    part = step_brief(str(out), "M3", seen=first.ids[:1])
    assert part.ids == first.ids[1:] and part.text
    again = step_brief(str(out), "M3", seen=first.ids)
    assert again.text == "" and again.ids == again.dropped_ids == ()
    assert json.loads(again.to_json())["unmarked"] == 1


def test_step_brief_seen_covers_rows_linked_to_an_unmarked_decision(tmp_path):
    """The rejected line is the only row to show. The rationale explains
    a decision that is only counted, so it is not a row left to show."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "steps005", [], [
        "We chose Redis until milestone 3 because it is simple.\n"
        "Rationale: the team knows it.\n"
        "Rejected: Memcached loses data on restart."])
    first = step_brief(str(out), "M3")
    assert len(first.ids) == 1 and first.dropped_ids == ()
    assert step_brief(str(out), "M3", seen=first.ids).text == ""


def test_step_brief_reports_an_unmarked_row_that_did_not_fit(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "steps006",
          ["Never touch the auth service until milestone 3 is done."],
          [f"Decision (M3 only): keep sqlite {' '.join(WORDS * 3)}."])
    whole = step_brief(str(out), "M3")
    assert len(whole.ids) == 2 and whole.dropped_ids == ()
    row = step_brief(str(out), "M3", budget=len(whole.text) - 1)
    assert row.ids == whole.ids[:1] and row.dropped_ids == whole.ids[1:]
    # No room for the decision: it is named before anything is counted.
    tiny = step_brief(str(out), "M3", budget=150)
    assert whole.ids[0] in tiny.text and LIST not in tiny.text
    assert set(tiny.dropped_ids) == set(whole.ids) and tiny.unmarked == 1


# ── the count line gives way to marked rows ──

LONG_RULE = ("Constraint: module {} must stay synchronous and must keep its "
             "public interface unchanged.")


def _tight(tmp_path, rules, decisions, unmarked=True):
    out = tmp_path / ("ctx" if unmarked else "marked")
    user, assistant = "Please carry on with the work.", "Working through the list."
    if unmarked:
        user = "Never touch the auth service."
        assistant = "We chose Redis for the queue because it is simple."
    _pack(tmp_path, out, "tight002", [user],
          [assistant] + [LONG_RULE.format(i) for i in range(rules)]
          + [f"Decision: keep module {i} on the old path." for i in range(decisions)])
    return out


@pytest.mark.parametrize("unit", ["chars", "tokens"])
@pytest.mark.parametrize("rules,decisions", [(1, 1), (8, 0), (0, 12), (30, 5)])
def test_unmarked_rows_never_empty_a_brief_or_hide_a_marked_row(
        tmp_path, rules, decisions, unit):
    """Against the same ledger without them, at every budget."""
    out = str(_tight(tmp_path, rules, decisions))
    bare = str(_tight(tmp_path, rules, decisions, unmarked=False))
    step = 60 if unit == "chars" else 15
    counted = []
    for budget in range(step, step * 65, step):
        row = brief_result(out, budget=budget, unit=unit)
        marked = brief_result(bare, budget=budget, unit=unit)
        assert marked.live["unmarked"] == 0 and row.live["unmarked"] == 1
        assert row.shown["unmarked"] + row.dropped["unmarked"] == 1
        assert _without_unmarked(row.text) == _without_unmarked(marked.text)
        if LIST in row.text:
            counted.append(("candidate" in row.text, row.shown["unmarked"]))
    # The full line, the short one, and the short one in place of the row.
    assert {(True, 1), (False, 1)} <= set(counted)
    if rules == 8:
        assert (False, 0) in counted


WORDS = "alpha beta gamma delta epsilon zeta eta theta iota kappa".split()


def _varied(tmp_path, seed):
    """The same seeded ledger twice, with and without unmarked rows.

    Rows run from a few words to a few lines, because a swap needs a short
    row that fits where a longer one stopped fitting.
    """
    rng = random.Random(seed)

    def words(low, high):
        return " ".join(rng.choice(WORDS) for _ in range(rng.randint(low, high)))

    outs = tmp_path / "with", tmp_path / "without"
    for part in range(3):
        rows = [("user", "Please carry on with the work.", True)]
        for i in range(rng.randint(6, 16) * (1 + seed % 3)):
            tag = f"{part}-{i}"
            line = rng.choice([
                f"Constraint: {words(2, 45)} rule {tag}.",
                f"Decision: {words(2, 45)} choice {tag}.",
                f"Decision (M3 only): {words(2, 30)} choice {tag}.\n"
                f"Rationale: {words(2, 12)} reason {tag}.",
                f"Rejected: {words(2, 20)} attempt {tag}.",
            ])
            rows.append(("assistant", line, True))
            if rng.random() < 0.4:
                rows.append(rng.choice([
                    ("user", f"Never touch the {words(1, 25)} service {tag}.", False),
                    ("user", f"Never touch {tag} until milestone 3 is done.", False),
                    ("assistant", f"We chose {words(1, 9)} {tag} until milestone 3.\n"
                                  f"Rationale: {words(1, 9)} loose {tag}.", False),
                ]))
        rows.append(("user", f"Never touch the vault {part}.", False))
        for out, keep in zip(outs, ((True, False), (True,))):
            sid = f"varied{part:02d}"
            path = tmp_path / f"{sid}.jsonl"
            path.write_text("\n".join(
                json.dumps(_entry(role, [{"type": "text", "text": text}], sid))
                for role, text, marked in rows if marked in keep), encoding="utf-8")
            run_checkpoint(str(path), str(out), as_of="2026-12-06")
    return str(outs[0]), str(outs[1])


def _facts(out):
    """Id and text of every row in the ledger, rationales included."""
    return {item.record_id: item.text
            for item in _collect_items(out, done_milestones=())[0]}


def _without_unmarked(text):
    """Non-blank lines of ``text`` less the unmarked section and count line."""
    kept, inside = [], False
    for line in filter(None, text.splitlines()):
        if line.startswith("## "):
            inside = line == f"## {TITLE}"
        inside = inside and line.startswith(("## ", "- ", "  - "))
        if not inside and LIST not in line:
            kept.append(line)
    return kept


@pytest.mark.parametrize("seed", range(6))
def test_marked_rows_are_fitted_as_if_no_unmarked_row_existed(tmp_path, seed):
    """Which records are quoted and which are named, not how many."""
    out, bare = _varied(tmp_path, seed)
    facts = _facts(bare)
    assert len(facts) > 15
    seen = set()
    for unit, budgets in (
            ("chars", [*range(150, 4600, 131), 8000, None, 40000]),
            ("tokens", range(40, 1200, 97))):
        for budget in budgets:
            row = brief_result(out, budget=budget, unit=unit)
            marked = brief_result(bare, budget=budget, unit=unit)
            for wanted in ("quoted", "named"):
                got, floor = (
                    {fid for fid, text in facts.items()
                     if (text if wanted == "quoted" else fid) in result.text}
                    for result in (row, marked))
                assert got == floor, (wanted, unit, budget)
            assert _without_unmarked(row.text) == _without_unmarked(marked.text)
            assert set(marked.omitted_ids) <= set(row.omitted_ids)
            for kind in ("conflicts", "constraints", "decisions", "dead_ends"):
                assert row.shown[kind] == marked.shown[kind]
                assert row.dropped[kind] == marked.dropped[kind]
            assert count_budget(row.text, unit) <= row.budget
            # The line is left out only when the space left cannot hold it.
            short = unmarked_note_short(99) + "\n"
            if marked.text and LIST not in row.text:
                assert count_budget(marked.text + short, unit) > row.budget
            seen.add((LIST in row.text, row.shown["unmarked"] > 0))
    # Never a row without the line. The sweep reaches both ends.
    assert (False, True) not in seen
    assert {(True, True), (False, False)} <= seen


@pytest.mark.parametrize("seed", range(6))
def test_step_brief_fits_marked_rows_first(tmp_path, seed):
    out, bare = _varied(tmp_path, seed)
    facts = _facts(bare)
    counted = 0
    for budget in [*range(150, 3400, 131), None, 20000]:
        row = step_brief(out, "M3", budget=budget)
        marked = step_brief(bare, "M3", budget=budget)
        assert [fid for fid in row.ids if fid in marked.ids] == list(marked.ids)
        assert not {fid for fid in row.ids if fid in facts} - set(marked.ids)
        assert set(marked.dropped_ids) <= set(row.dropped_ids)
        assert _without_unmarked(row.text) == _without_unmarked(marked.text)
        assert len(row.text) <= (budget or 2000)
        counted += LIST in row.text
    assert counted


def test_a_stale_unmarked_row_takes_no_space(tmp_path):
    """The stale notice stands above every marked row, so it counts only
    rows that were binding."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "stale001",
          ["Never touch the auth service until milestone 3 is done."],
          ["Decision: keep sqlite for the queue."])
    assert "stale" not in brief(str(out), done_milestones=["M3"])
    _pack(tmp_path, out, "stale002", [],
          ["Decision (M3 only): keep the old queue name."])
    assert "_Dropped 1 stale item" in brief(str(out), done_milestones=["M3"])


def test_marked_rows_that_do_not_fit_are_not_hidden_behind_the_count(tmp_path):
    """With no room for a marked row or for the tail, the brief is empty. A
    line on unmarked rows alone would read as "nothing binding". The first
    check is a forward guard; the second fails on f383f5b."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "tight003", ["Never touch the auth service."],
          [LONG_RULE.format(i) for i in range(9)])
    assert brief(str(out), budget=95) == ""
    alone = tmp_path / "alone"
    _pack(tmp_path, alone, "tight004", ["Never touch the auth service."], [])
    assert LIST in brief(str(alone), budget=95)


def test_session_start_at_its_floor_keeps_the_marked_rules(
        tmp_path, monkeypatch, capsys):
    """A count line of fixed length once left this output empty."""
    import io
    out = _tight(tmp_path, 12, 0)
    (tmp_path / "ctxpack.toml").write_text("[brief]\nbudget = 1000\n", encoding="utf-8")
    payload = json.dumps({"session_id": "other001", "cwd": str(tmp_path)})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert main(["hook", "session-start", "--out", str(out)]) == 0
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    rows = session_decisions(*load_session(str(out)))["constraints"]
    assert len(rows) == 12
    assert sum(row["text"] in text for row in rows) >= 4


CONTEXT = {"sha256": "a" * 64, "source": "instruction", "label": "",
           "text": "Ops note: the lab printer stays paused on weekends.",
           "session": "tight002"}


def test_a_verbatim_context_row_is_not_displaced_by_the_count(tmp_path, monkeypatch):
    """Regression pin: captured context is opted in to, so it goes first."""
    out = str(_tight(tmp_path, 1, 0))
    bare = str(_tight(tmp_path, 1, 0, unmarked=False))
    monkeypatch.setattr("ctxpack.agent.brief.merge_rows", lambda rows: [CONTEXT])
    for budget in range(60, 500, 10):
        result = brief_result(out, budget=budget)
        plain = brief_result(bare, budget=budget)
        assert result.shown["constraints"] == plain.shown["constraints"]
        assert result.live == {**plain.live, "unmarked": 1}
        assert _without_unmarked(result.text) == _without_unmarked(plain.text)


def test_plan_files_code_map_and_context_keep_their_space(tmp_path, monkeypatch):
    """Everything that is not unmarked goes first, whatever its priority."""
    monkeypatch.setattr("ctxpack.agent.brief.merge_rows", lambda rows: [CONTEXT])
    monkeypatch.setattr(
        "ctxpack.agent.code_map.load_symbol_files",
        lambda *_a, **_k: [
            (f"src/part{i}.py", 0, i, f"id{i}", (f"  - `def part_{i}(value):`",))
            for i in range(6)])
    outs = {}
    for marked_only in (False, True):
        out = tmp_path / f"ctx{marked_only}"
        user = [] if marked_only else [
            f"Never touch the {word} service." for word in WORDS]
        rows = [_entry("user", text, "tight002")
                for text in ["Please carry on with the work.", *user]]
        rows.append(_entry("assistant", [
            {"type": "text", "text": LONG_RULE.format(1)},
            {"type": "text", "text": "Decision: keep sqlite for the queue."},
            *({"type": "tool_use", "name": "Edit",
               "input": {"file_path": f"src/part{i}.py"}} for i in range(6))],
            "tight002"))
        path = tmp_path / "tight002.jsonl"
        path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        run_checkpoint(str(path), str(out), as_of="2026-12-06")
        (out / "plan.md").write_text("- [ ] write the notes\n", encoding="utf-8")
        outs[marked_only] = str(out)
    mapped = 0
    for budget in [*range(200, 2000, 30), None]:
        row, marked = (
            brief_result(outs[key], budget=budget, ack=True, ack_token="tok1")
            for key in (False, True))
        assert _without_unmarked(row.text) == _without_unmarked(marked.text)
        assert len(row.text) <= row.budget
        assert row.shown == {**marked.shown, "unmarked": row.shown["unmarked"]}
        mapped += "## Code map" in row.text
    assert mapped and row.shown["unmarked"] == len(WORDS)
    # The count line ends the brief proper; the ack and the context follow.
    assert row.text.index("## Code map") < row.text.index(LIST) < row.text.index("CTX-Ack:")


def test_omitted_ids_name_ledger_records_only(tmp_path):
    """prompt-wrap prints this list as record ids."""
    out = str(_tight(tmp_path, 3, 3))
    known = {fact_id for fact_id in brief_result(out, budget=0).omitted_ids}
    assert len(known) == 7  # three rules, three decisions, one user sentence
    assert all(len(fact_id) == 16 and int(fact_id, 16) >= 0 for fact_id in known)
    for budget in range(60, 1200, 20):
        result = brief_result(out, budget=budget)
        assert set(result.omitted_ids) <= known
        assert len(result.omitted_ids) == sum(result.dropped.values())


# ── conflict lint and verify ──

RULE = "never enable the legacy billing bypass flag in production"
DRIFT = "Decision: we will enable the legacy billing bypass flag in production today."


def test_gist_conflict_against_an_unmarked_sentence_says_so(tmp_path):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "rule0001", [RULE.capitalize() + "."], [])
    _pack(tmp_path, out, "drift001", [], [DRIFT])
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    row = next(line for line in gist.splitlines() if "constraint_collision" in line)
    assert "unmarked, not binding" in row
    journal = (out / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(journal[-1])["lint_conflicts"] == 1


def test_gist_conflict_against_a_marked_rule_is_not_softened(tmp_path):
    """Regression pin: the ordinary conflict row is unchanged."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "rule0001", [], [f"Constraint: {RULE}."])
    _pack(tmp_path, out, "drift001", [], [DRIFT])
    gist = (out / "latest-gist.md").read_text(encoding="utf-8")
    assert "constraint_collision" in gist and "not binding" not in gist


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
            cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    shas = []
    for name, message in (("a.txt", "start"), ("b.txt", f"more\n\n{DRIFT}")):
        (repo / name).write_text(name, encoding="utf-8")
        git("add", name)
        git("commit", "-q", "-m", message)
        shas.append(git("rev-parse", "HEAD"))
    return repo, "..".join(shas)


@pytest.mark.parametrize("user,assistant,conflicts", [
    ([RULE.capitalize() + "."], [], False),
    # The positive controls: a marker line, from either side, still blocks.
    ([f"Constraint: {RULE}."], [], True),
    ([], [f"Constraint: {RULE}."], True),
])
def test_only_a_marked_constraint_can_block_verify(tmp_path, user, assistant, conflicts):
    """The first case fails on f383f5b. The other two are regression pins."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "rule0001", user, assistant)
    repo, span = _repo(tmp_path)
    report = verify(span, repo=repo, ledger_dir=Path(out),
                    block=["CONSTRAINT_CONFLICT"], coverage=True)
    found = [f for f in report.findings if f.code == "CONSTRAINT_CONFLICT"]
    assert bool(found) is conflicts
    assert report.exit_code == (1 if conflicts else 0)
    row = next(r for r in report.coverage if r.check == "constraint_conflict")
    if conflicts:
        assert row.status == "ran"
    else:
        assert row.status == "skipped"
        assert row.detail == "no marked live constraints; 1 unmarked, not compared"


def test_unmarked_rows_cannot_crowd_a_marked_conflict_out(tmp_path):
    """The lint stops at a row cap. In verify, unmarked sentences must not
    use it up before the marked rule is reached."""
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "rule0001",
          [f"{RULE.capitalize()}, case {i}." for i in range(30)],
          [f"Constraint: {RULE}."])
    repo, span = _repo(tmp_path)
    report = verify(span, repo=repo, ledger_dir=Path(out),
                    block=["CONSTRAINT_CONFLICT"], coverage=True)
    assert [f.fact_id for f in report.findings
            if f.code == "CONSTRAINT_CONFLICT"] == [
        session_decisions(*load_session(str(out)))["constraints"][0]["fact_id"]]
    row = next(r for r in report.coverage if r.check == "constraint_conflict")
    assert row.detail.endswith("; 30 unmarked, not compared")


@pytest.mark.parametrize("line,governs", [
    ("We chose to keep the src layout.", False),
    # Regression pin: a marked decision with a path tag still reports.
    ("Decision: we keep the src layout.", True),
])
def test_only_a_marked_decision_governs_paths(tmp_path, line, governs):
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "paths001", [], [f"{line}\nPaths: *.txt"])
    repo, span = _repo(tmp_path)
    report = verify(span, repo=repo, ledger_dir=Path(out), coverage=True)
    assert governs is any(
        f.code == "SCOPED_PATH_TOUCHED" for f in report.findings)
    row = next(r for r in report.coverage if r.check == "scoped_paths")
    assert row.status == ("ran" if governs else "skipped")


@pytest.mark.parametrize("quote,conflicts", [("> ", False), ("", True)])
def test_a_quoted_decision_in_a_committed_ledger_is_not_checked(
        tmp_path, quote, conflicts):
    """The quoted case fails on f383f5b. The marked one is a regression pin."""
    repo, span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    _pack(tmp_path, out, "rule0001", [], [f"Constraint: {RULE}."])
    _pack(tmp_path, out, "drift001", [], [
        f"{quote}Decision: we'll use the legacy billing bypass flag in production."])
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".claude"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ledger"], cwd=repo, check=True)
    # The base commit has no ledger, so the one on disk is read.
    report = verify("HEAD~1..HEAD", repo=repo,
                    block=["CONSTRAINT_CONFLICT"])
    assert conflicts is any(
        f.code == "CONSTRAINT_CONFLICT" for f in report.findings)


# ── a marked copy is binding however the unmarked copy arrived ──
# These fail on 7202f8f unless the docstring or a comment says otherwise.

PLAN = "Decision: we'll use the legacy billing bypass flag in production."
BAN = "Constraint: do not use the legacy billing bypass flag in production."
FORMS = [PLAN.replace("Decision:", form) for form in (
    "**Decision:**", "- Decision:", "Decision (step 4 only):")]
PLAN_ID = fact_id("DECISION", PLAN)
BAN_ID = fact_id("CONSTRAINT", BAN)


def _write_turns(tmp_path, sid, *turns):
    """One transcript, turn numbers from 0."""
    path = tmp_path / f"{sid}.jsonl"
    path.write_text("\n".join(json.dumps(_entry(
        role, text if role == "user" else [{"type": "text", "text": text}], sid))
        for role, text in turns), encoding="utf-8")
    return str(path)


def _turns(tmp_path, sid, *turns, capture=None):
    """The transcript, checkpointed into ``ctx``."""
    path = _write_turns(tmp_path, sid, *turns)
    run_checkpoint(path, str(tmp_path / "ctx"), as_of="2026-12-06",
                   capture=capture)
    return path


def _rows(path, kind):
    """(turn, fields) of every banked row of ``kind``."""
    return [(e.sources[0].turn, {f.key: f.value for f in e.fields})
            for e in parse_transcript(path).corpus.entities
            if e.name.startswith(kind + "-")]


def _events(tmp_path, event, sid):
    lines = (tmp_path / "ctx" / "events.jsonl").read_text(encoding="utf-8")
    return [row for row in map(json.loads, lines.splitlines())
            if row["event"] == event and row["session"] == sid]


def _gist_rows(tmp_path):
    text = (tmp_path / "ctx" / "latest-gist.md").read_text(encoding="utf-8")
    return [line for line in text.splitlines() if "constraint_collision" in line]


@pytest.mark.parametrize("sessions", [
    [[f"> {PLAN}", PLAN]],
    [[f'"{PLAN}"', PLAN]],
    [[PLAN, f"> {PLAN}"]],
    [[f"> {PLAN}"], [PLAN]],
    [[PLAN], [f"> {PLAN}"]],
    *([[f"> {PLAN}", form]] for form in FORMS),
    *([[form, f"> {PLAN}"]] for form in FORMS),
    *([[form]] for form in FORMS),
    [[f"> {PLAN}"], [FORMS[0]]],
])
def test_verify_blocks_a_marked_decision_that_was_also_quoted(
        tmp_path, capsys, sessions):
    """The whole path, from transcripts to the exit code of the command.
    The first case fails on 7202f8f. The second (typed in quote marks, so a
    row of its own) and the next three are regression pins. The cases with a
    bold or "(step 4 only)" marker fail on 0d6b6b8, where verify read only
    rows that start with "Decision:". The bulleted ones are regression pins:
    a plain bullet is not stored."""
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    _pack(tmp_path, out, "rule0001", [], [BAN])
    for i, turns in enumerate(sessions):
        _pack(tmp_path, out, f"drift00{i}", [], turns)
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".claude"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ledger"], cwd=repo, check=True)
    marked = [turn for turns in sessions for turn in turns
              if not turn.startswith((">", '"'))]
    plain = PLAN in marked
    code = main(["verify", "--range", "HEAD~1..HEAD", "--repo", str(repo),
                 "--block", "CONSTRAINT_CONFLICT"])
    found = [(f["code"], f["fact_id"]) for f in
             json.loads(capsys.readouterr().out)["findings"]]
    assert ("CONSTRAINT_CONFLICT", BAN_ID) in found and code == 1
    for text in (brief(str(out)), build_project_gist(str(out)),
                 (out / "latest-gist.md").read_text(encoding="utf-8")):
        parts = _sections(text)
        assert any(turn in parts["Decisions"] for turn in marked)
        # Beside another form, the plain quote is a row of its own: counted.
        assert "nmarked" not in text or not plain


@pytest.mark.parametrize("line", [
    f"> {FORMS[0]}",
    f"{FORMS[0]}\nSupersedes: {BAN_ID} - the owner agreed.",
])
def test_verify_reads_no_more_than_open_decisions(tmp_path, line):
    """Forward guard for reading bold rows: a quote, and a decision that
    declares its override, still raise nothing."""
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    # A retirement counts only when recorded times prove the order, so these
    # checkpoints have no pinned date and the later line has a later time.
    for sid, text, when in (("rule0001", BAN, "2026-12-06T10:00:00Z"),
                            ("drift001", line, "2999-01-01T10:00:00Z")):
        row = _entry("assistant", [{"type": "text", "text": text}], sid)
        path = tmp_path / f"{sid}.jsonl"
        path.write_text(json.dumps({**row, "timestamp": when}), encoding="utf-8")
        run_checkpoint(str(path), str(out))
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".claude"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ledger"], cwd=repo, check=True)
    report = verify("HEAD~1..HEAD", repo=repo, block=["CONSTRAINT_CONFLICT"])
    assert "CONSTRAINT_CONFLICT" not in [f.code for f in report.findings]
    assert report.exit_code == 0


def _withdraw(line):
    return f"Retracted: {fact_id('DECISION', line)} - the owner withdrew the plan."


BOLD, SCOPED = FORMS[0], FORMS[2]
HISTORIES = [
    # A withdrawn decision, in another session or in the same one.
    *([("s1", form), ("s2", _withdraw(form))] for form in (BOLD, SCOPED)),
    *([("s1", form), ("s1", _withdraw(form))] for form in (BOLD, SCOPED)),
    # A quote of it after that states nothing.
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s3", f"> {BOLD}")],
    [("s1", BOLD), ("s1", _withdraw(BOLD)), ("s1", f"> {BOLD}")],
    # Withdrawn, stated again, withdrawn again.
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s3", BOLD), ("s4", _withdraw(BOLD))],
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s2", BOLD), ("s2", _withdraw(BOLD))],
    # Only ever quoted.
    [("s1", f"> {PLAN}"), ("s2", _withdraw(PLAN))],
    [("s1", f"> {BOLD}"), ("s2", _withdraw(BOLD))],
]
OPEN = [
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s3", BOLD)],
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s2", BOLD)],
    [("s1", SCOPED), ("s2", _withdraw(SCOPED)), ("s3", SCOPED)],
    [("s1", BOLD), ("s2", _withdraw(BOLD)), ("s3", PLAN)],
    [("s1", PLAN), ("s2", _withdraw(PLAN))],
    [("s1", PLAN), ("s2", _withdraw(PLAN)), ("s3", PLAN)],
    [("s1", f"> {PLAN}"), ("s2", _withdraw(PLAN)), ("s3", PLAN)],
]


class _Killed(BaseException):
    """Not an Exception, so no handler in the writer can swallow it."""


def _die(*_args, **_kwargs):
    raise _Killed


def _verify_history(tmp_path, monkeypatch, history, pinned, kill=""):
    """Checkpoint each line 30 seconds after it is said, a minute apart, then
    commit and run verify. ``kill`` names the call in the writer at which the
    last checkpoint dies: ``append_text`` writes the journal row that commits
    it, and ``_replace_file`` comes right after that row."""
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    held = {}
    for minute, (sid, line) in enumerate([("s0", BAN), *history]):
        row = _entry("assistant", [{"type": "text", "text": line}], sid)
        when = f"2026-12-06T10:{minute:02d}:00Z"
        moment = datetime.datetime.fromisoformat(f"2026-12-06T10:{minute:02d}:30+00:00")

        class _Clock(datetime.datetime):
            @classmethod
            def now(cls, tz=None, at=moment):
                return at

        held.setdefault(sid, []).append(json.dumps({**row, "timestamp": when}))
        path = tmp_path / f"{sid}.jsonl"
        path.write_text("\n".join(held[sid]), encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(datetime, "datetime", _Clock)
            dies = kill and minute == len(history)
            if dies:
                patch.setattr(cp, kill, _die)
            with pytest.raises(_Killed) if dies else contextlib.nullcontext():
                run_checkpoint(str(path), str(out),
                               **({"as_of": "2026-12-06"} if pinned else {}))
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".claude"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ledger"], cwd=repo, check=True)
    return main(["verify", "--range", "HEAD~1..HEAD", "--repo", str(repo),
                 "--block", "CONSTRAINT_CONFLICT"])


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("history,code", [
    *((history, 0) for history in HISTORIES), *((history, 1) for history in OPEN)])
def test_a_withdrawn_decision_does_not_block_verify(
        tmp_path, monkeypatch, capsys, history, code, pinned):
    """The histories that exit 0 fail on 3430d56. The rest are forward guards:
    a decision stated again is open, and a plain "Decision:" row stays open
    after a retraction, as it did before this change."""
    assert _verify_history(tmp_path, monkeypatch, history, pinned) == code
    found = [f["code"] for f in json.loads(capsys.readouterr().out)["findings"]]
    assert found.count("CONSTRAINT_CONFLICT") == code


@pytest.mark.parametrize("pinned", [False, True])
def test_recorded_times_date_a_retraction_from_a_resumed_session(
        tmp_path, monkeypatch, capsys, pinned):
    """The session that withdraws was first checkpointed before the one that
    decided. The recorded message times prove the order. With pinned dates
    this was open until the journal recorded them for every statement: that
    case fails on the parent commit."""
    code = _verify_history(tmp_path, monkeypatch, [
        ("s1", "Decision: keep the notes."), ("s2", BOLD),
        ("s1", _withdraw(BOLD))], pinned)
    assert code == 0, capsys.readouterr().out


@pytest.mark.parametrize("last,code", [("Thanks.", 0), (BOLD, 1)])
def test_sessions_packed_long_after_they_ended_keep_their_order(
        tmp_path, last, code):
    """As ``backfill`` packs them. The first case is a regression pin; the
    other fails on the parent commit, which clears a decision stated again."""
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    said = [("s0", BAN), ("s1", BOLD), ("s2", _withdraw(BOLD)), ("s1", last)]
    held = {}
    for day, (sid, line) in enumerate(said, 1):
        held.setdefault(sid, []).append(json.dumps({
            **_entry("assistant", [{"type": "text", "text": line}], sid),
            "timestamp": f"2026-10-0{day}T10:00:00Z"}))
    for sid, lines in held.items():
        path = tmp_path / f"{sid}.jsonl"
        path.write_text("\n".join(lines), encoding="utf-8")
        run_checkpoint(str(path), str(out), archive=True)
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", ".claude"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "ledger"], cwd=repo, check=True)
    assert main(["verify", "--range", "HEAD~1..HEAD", "--repo", str(repo),
                 "--block", "CONSTRAINT_CONFLICT"]) == code


@pytest.mark.parametrize("kill,committed", [
    ("append_text", False), ("_replace_file", True)])
@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("history,before,after", [
    # What the last checkpoint does: mark a quoted decision, in a session of
    # its own or in the one with the quote.
    ([("s1", f"> {PLAN}"), ("s2", PLAN)], 0, 1),
    ([("s1", f"> {PLAN}"), ("s1", PLAN)], 0, 1),
    # Retract a decision.
    ([("s1", BOLD), ("s2", _withdraw(BOLD))], 1, 0),
    ([("s1", BOLD), ("s1", _withdraw(BOLD))], 1, 0),
    # State it again.
    ([("s1", BOLD), ("s2", _withdraw(BOLD)), ("s3", BOLD)], 0, 1),
    ([("s1", BOLD), ("s2", _withdraw(BOLD)), ("s2", BOLD)], 0, 1),
])
def test_a_killed_checkpoint_counts_only_once_it_is_committed(
        tmp_path, monkeypatch, capsys, history, before, after, pinned, kill,
        committed):
    """Before its journal row, a checkpoint marks, retracts and restates
    nothing. After it, the pending file counts in full."""
    code = _verify_history(tmp_path, monkeypatch, history, pinned, kill)
    codes = [f["code"] for f in json.loads(capsys.readouterr().out)["findings"]]
    out = tmp_path / "repo" / ".claude" / "ctx"
    assert list(out.glob("session-*.ctx.pending"))  # something is left over
    assert "LEDGER_TAMPERED" not in codes
    assert ("LEDGER_PENDING" in codes) is committed
    assert code == (after if committed else before)


@pytest.mark.parametrize("kill,committed", [
    ("append_text", False), ("_replace_file", True)])
def test_session_reads_take_marks_from_committed_text_only(
        tmp_path, monkeypatch, kill, committed):
    """The quote is checkpointed. The checkpoint with the marked copy dies."""
    _turns(tmp_path, "quote001", ("assistant", f"> {PLAN}"), ("user", f'"{BAN}"'))
    with monkeypatch.context() as patch:
        patch.setattr(cp, kill, _die)
        with pytest.raises(_Killed):
            _turns(tmp_path, "marks001", ("assistant", PLAN), ("assistant", BAN))
    out = str(tmp_path / "ctx")
    trio = session_decisions(*load_session(out, "quote001"), ledger_dir=out)
    assert trio["counts"]["unmarked"] == (0 if committed else 2)
    assert trio["counts"]["decisions"] == trio["counts"]["constraints"] == committed
    assert session_unmarked(out)["count"] == (0 if committed else 2)
    assert (PLAN in _sections(brief(out)).get("Decisions", "")) is committed
    entities = parse_transcript(
        _write_turns(tmp_path, "drift001", ("assistant", PLAN))).corpus.entities
    assert {row["against_unmarked"] for row in
            lint_decisions(entities, out, "drift001")} == {not committed}


@pytest.mark.parametrize("missing,withdrawn", [
    ("s1", False), ("s2", False), ("both", False), ("", True)])
def test_a_retraction_of_unknown_order_leaves_the_decision_open(
        tmp_path, missing, withdrawn):
    """The first three cases fail on a5b54aa, where the retraction counted as
    the last word when the journal did not name both sessions. In the last
    case it names both: a regression pin."""
    for sid, line in (("s1", BOLD), ("s2", _withdraw(BOLD))):
        _turns(tmp_path, sid, ("assistant", line))
    journal = tmp_path / "ctx" / "checkpoints.jsonl"
    journal.write_text("".join(
        line for line in journal.read_text(encoding="utf-8").splitlines(True)
        if missing != "both" and json.loads(line)["session"] != missing),
        encoding="utf-8")
    fact, = (f for f in _load_facts(tmp_path / "ctx") if f.kind == "DECISION")
    assert fact.withdrawn is withdrawn


def test_a_later_turn_of_one_session_needs_no_journal(tmp_path):
    """Regression pin: turns order the lines of one session."""
    _turns(tmp_path, "s1", ("assistant", BOLD), ("assistant", _withdraw(BOLD)))
    (tmp_path / "ctx" / "checkpoints.jsonl").unlink()
    fact, = (f for f in _load_facts(tmp_path / "ctx") if f.kind == "DECISION")
    assert fact.withdrawn


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("history,code", [
    # One message: the retraction counts as later, in either order and in the
    # session that decided or a later one.
    ([("s1", BOLD), ("s2", f"{_withdraw(BOLD)}\n\n{BOLD}")], 0),
    ([("s1", BOLD), ("s2", f"{BOLD}\n\n{_withdraw(BOLD)}")], 0),
    ([("s1", f"{_withdraw(BOLD)}\n\n{BOLD}")], 0),
    # Two messages: the later one counts.
    ([("s1", BOLD), ("s2", _withdraw(BOLD)), ("s2", BOLD)], 1),
    ([("s1", BOLD), ("s1", _withdraw(BOLD)), ("s1", BOLD)], 1),
    # A later session states it again.
    ([("s1", BOLD), ("s2", f"{_withdraw(BOLD)}\n\n{BOLD}"), ("s3", BOLD)], 1),
])
def test_a_retraction_beside_the_decision_counts_as_later(
        tmp_path, monkeypatch, capsys, history, code, pinned):
    """The rules in docs/verify-ci.md. The cases that exit 0 are regression
    pins. Those that exit 1 fail on 3ca1055. The one in a single session was
    pinned as cleared until the row recorded when it was stated again: it
    fails on the parent commit, and the check is now stricter there."""
    assert _verify_history(tmp_path, monkeypatch, history, pinned) == code
    found = [f["code"] for f in json.loads(capsys.readouterr().out)["findings"]]
    assert found.count("CONSTRAINT_CONFLICT") == code


def test_a_marker_said_later_in_an_older_session_reopens(
        tmp_path, monkeypatch, capsys):
    """This pinned a documented limit as exit 0: sessions were ordered by their
    first checkpoint only. The journal now records when the line was said, so
    the limit is gone and the check is stricter. Fails on the parent commit."""
    code = _verify_history(tmp_path, monkeypatch, [
        ("s1", "Decision: keep the notes."), ("s2", _withdraw(BOLD)),
        ("s1", BOLD)], True)
    assert code == 1, capsys.readouterr().out


@pytest.mark.parametrize("line", [
    "> Constraint: never rename the public modules.",
    "1) Constraint: never rename the public modules.",
    "### Constraint: never rename the public modules.",
    "- **Constraint:** never rename the public modules.",
])
def test_every_marker_form_of_a_user_rule_is_binding(tmp_path, line):
    """Regression pin against main. The first form is a documented limit: a
    rule that the user only quoted counts as marked, as it did there."""
    _turns(tmp_path, "forms001", ("user", line))
    text = brief(str(tmp_path / "ctx"))
    assert "never rename the public modules" in _sections(text)["Open constraints"]
    assert TITLE not in text


def test_the_mcp_schema_says_what_unmarked_covers(mixed):
    """Fails on a5b54aa: the text said "all sessions" although a given
    session narrows the list."""
    pytest.importorskip("mcp")
    from ctxpack.integrations.mcp_server import TOOLS, handle_session_decisions
    tool, = (tool for tool in TOOLS if tool.name == "ctx/session_decisions")
    assert tool.inputSchema["properties"]["unmarked"]["description"] == (
        "Only rows no marker line stated (not binding), from all sessions "
        "unless session is given.")
    given = {"ledger_dir": str(mixed), "unmarked": True}
    assert json.loads(handle_session_decisions(given))["scope"] == "all sessions"
    assert json.loads(handle_session_decisions(
        {**given, "session": "mixed001"}))["scope"] == "mixed001"


def test_a_banked_quote_takes_the_marked_copy_whole(tmp_path):
    path = _turns(
        tmp_path, "raise001",
        ("assistant", f"> {PLAN}\nPaths: old/**\nScope: M3"),
        ("user", "Please carry on with the work."),
        ("assistant", f"{PLAN}\nPaths: src/**\n"
                      f"Supersedes: {'a' * 16} - the vendor changed the terms.\n"
                      "Rationale: the vendor needs one more release.\n"
                      "Rejected: a second flag loses the audit trail."),
        ("assistant", PLAN))
    (turn, row), = _rows(path, "DECISION")
    assert (turn, row["TURN"], row["BASIS"]) == (2, "2", "marker_stated")
    assert row["FACT-ID"] == PLAN_ID and row["DECISION"] == PLAN
    # The first assertion and every later one are still on record.
    assert row["SOURCE-ROLE"] == "assistant"
    assert row["SOURCE-ROLES"] == "assistant@0,assistant@2,assistant@3"
    assert row["SUPERSEDES-FACT-ID"] == "a" * 16
    assert row["SUPERSEDES-REASON"] == "the vendor changed the terms"
    # The binding of the quote does not limit the decision.
    assert row["PATHS"] == "src/**" and "SCOPE" not in row
    for kind in ("RATIONALE", "FAILED-APPROACH"):
        assert [r["LINKED-FACT-ID"] for _, r in _rows(path, kind)] == [PLAN_ID]
    event, = (row for row in _events(tmp_path, "fact_asserted", "raise001")
              if row["fact_id"] == PLAN_ID)
    assert (event["turn"], event["detail"]["basis"], event["detail"]["marker"]) == (
        2, "marker_stated", "decision")


def test_scope_of_a_quote_cannot_make_the_marked_decision_stale(tmp_path):
    _turns(tmp_path, "scope001", ("assistant", f"> {PLAN}\nScope: M3"),
           ("assistant", PLAN))
    assert PLAN in _sections(
        brief(str(tmp_path / "ctx"), done_milestones=["M3"]))["Decisions"]


def test_a_retirement_the_quote_declared_still_counts(tmp_path):
    """The Supersedes line is unquoted, so it was said. Across sessions the
    edge counts from either copy, and one session must agree."""
    path = _turns(
        tmp_path, "retire01", ("assistant", BAN),
        ("assistant", f"> {PLAN}\n\nSupersedes: {BAN_ID} - the ban expired."),
        ("assistant", PLAN))
    (turn, row), = _rows(path, "DECISION")
    assert turn == 2 and row["SUPERSEDES-FACT-ID"] == BAN_ID
    parts = _sections(brief(str(tmp_path / "ctx")))
    assert PLAN in parts["Decisions"] and "Open constraints" not in parts


def test_checkpointing_a_raised_session_again_changes_nothing(tmp_path):
    """The rebuild pin is a regression pin. The first run, on a transcript
    that stops before the marked line, must not leave its row behind."""
    turns = [("assistant", BAN), ("assistant", f"> {PLAN}"), ("assistant", PLAN)]
    names = ("session-again001.ctx", "events.jsonl", "latest-gist.md")

    def read():
        return [(tmp_path / "ctx" / name).read_bytes() for name in names]

    _turns(tmp_path, "again001", *turns[:2])
    _turns(tmp_path, "again001", *turns)
    grown = read()
    _turns(tmp_path, "again001", *turns)
    assert read()[:2] == grown[:2]
    ((_, row),) = _rows(str(tmp_path / "again001.jsonl"), "DECISION")
    assert row["BASIS"] == "marker_stated"


def test_a_quoted_decision_is_dated_when_it_was_marked(tmp_path):
    """The rule was set after the quote and before the decision, so the
    decision breaks it. Dated at the quote, it would come first."""
    _turns(tmp_path, "dated001", ("assistant", f"> {PLAN}"),
           ("assistant", BAN), ("assistant", PLAN))
    row, = _gist_rows(tmp_path)
    assert "turn 2 decision" in row and "not binding" not in row


def test_a_decision_marked_before_the_rule_is_not_redated(tmp_path):
    """Regression pin: only an unmarked row takes a later copy."""
    path = _turns(tmp_path, "dated002", ("assistant", PLAN), ("assistant", BAN),
                  ("assistant", f"> {PLAN}"), ("assistant", PLAN))
    assert [turn for turn, _ in _rows(path, "DECISION")] == [0]
    assert _gist_rows(tmp_path) == []


def test_a_repeated_quote_keeps_its_first_turn(tmp_path):
    """Regression pin: a second unmarked copy is evidence, not a new date."""
    path = _turns(tmp_path, "twice001", ("assistant", f"> {PLAN}"),
                  ("user", "Please carry on."), ("assistant", f"> {PLAN}"))
    (turn, row), = _rows(path, "DECISION")
    assert (turn, row["BASIS"], row["SOURCE-ROLES"]) == (
        0, "inferred", "assistant@0,assistant@2")


# The one form in which an unmarked user row and an assistant's marked row
# share a name: the parser reads the marker with code spans blanked.
SPAN_BAN = "Constraint `billing`: never use the legacy billing bypass flag in production."


def test_a_user_sentence_marked_later_by_the_assistant(tmp_path):
    path = _turns(tmp_path, "usera001", ("user", SPAN_BAN), ("assistant", PLAN),
                  ("assistant", SPAN_BAN), ("assistant", f"{PLAN[:-1]} today."))
    (turn, row), = _rows(path, "CONSTRAINT")
    assert (turn, row["STATED-TURN"], row["BASIS"]) == (2, "2", "marker_stated")
    # Who said it first is provenance and does not move.
    assert row["SOURCE-ROLE"] == "user"
    assert row["SOURCE-ROLES"] == "user@0,assistant@2"
    assert SPAN_BAN in _sections(brief(str(tmp_path / "ctx")))["Open constraints"]
    # Only the decision made after the rule breaks it.
    held, = _gist_rows(tmp_path)
    assert "turn 3 decision" in held and "not binding" not in held


def test_a_users_own_marked_line_keeps_its_row(tmp_path):
    """Regression pin: it was binding from the start, so a later marked
    copy from the assistant does not move it."""
    path = _turns(tmp_path, "userb001", ("user", BAN), ("assistant", BAN))
    (turn, row), = _rows(path, "CONSTRAINT")
    assert (turn, row["BASIS"], row["SOURCE-ROLES"]) == (
        0, "user_imperative", "user@0,assistant@1")
    assert BAN in _sections(brief(str(tmp_path / "ctx")))["Open constraints"]


def test_marker_provenance_and_the_row_name_the_same_line(tmp_path):
    """With the unmarked-capture setting on, the event already carried the
    provenance of the marked line, beside the basis and turn of the quote."""
    _turns(tmp_path, "prove001", ("assistant", f"> {PLAN}"), ("assistant", PLAN),
           capture=CaptureConfig(unmarked=("instruction",)))
    event, = (row for row in _events(tmp_path, "fact_asserted", "prove001")
              if row["fact_id"] == PLAN_ID)
    assert event["detail"]["provenance"]["sha256"] == hashlib.sha256(
        PLAN.encode("utf-8")).hexdigest()
    assert (event["turn"], event["detail"]["basis"]) == (1, "marker_stated")


@pytest.mark.parametrize("quoted_first", [True, False])
@pytest.mark.parametrize("same_session", [True, False])
def test_a_rule_also_typed_in_quote_marks_is_not_softened(
        tmp_path, quoted_first, same_session):
    """Fails on 7202f8f with the quote first. The rest are regression pins."""
    turns = [("user", f'"{BAN}"'), ("assistant", BAN)]
    if not quoted_first:
        turns.reverse()
    if same_session:
        _turns(tmp_path, "rules001", *turns, ("assistant", PLAN))
    else:
        for i, turn in enumerate(turns):
            _turns(tmp_path, f"rules00{i}", turn)
        _turns(tmp_path, "drift001", ("assistant", PLAN))
    row, = _gist_rows(tmp_path)
    assert BAN_ID in row and "not binding" not in row
    assert BAN in _sections(brief(str(tmp_path / "ctx")))["Open constraints"]


def test_a_rule_marked_after_the_decision_does_not_harden_the_row(tmp_path):
    """Forward guard: when the decision was made, only the quote existed."""
    _turns(tmp_path, "after001", ("user", f'"{BAN}"'), ("assistant", PLAN),
           ("assistant", BAN))
    row, = _gist_rows(tmp_path)
    assert "unmarked, not binding" in row


def test_a_rule_without_an_id_does_not_harden_another(tmp_path):
    """Forward guard: rows from before FACT-ID have no id to share."""
    out = tmp_path / "ctx"
    _turns(tmp_path, "noids001", ("user", f'"{BAN}"'),
           ("assistant", "Constraint: never rename the public modules."))
    path = out / "session-noids001.ctx"
    path.write_text("\n".join(
        line for line in path.read_text(encoding="utf-8").split("\n")
        if not line.startswith("FACT-ID:")), encoding="utf-8")
    entities = parse_transcript(
        _turns(tmp_path, "drift001", ("assistant", PLAN))).corpus.entities
    row, = lint_decisions(entities, str(out), "drift001")
    assert row["against_unmarked"] is True


@pytest.mark.parametrize("kind,quote,line", [
    ("decisions", ("assistant", f"> {PLAN}"), PLAN),
    ("constraints", ("user", f'"{BAN}"'), BAN),
])
def test_session_reads_agree_with_the_brief_on_a_quoted_copy(
        tmp_path, capsys, kind, quote, line):
    """The newest session holds only the quote, an earlier one the marker."""
    pytest.importorskip("mcp")
    from ctxpack.integrations.mcp_server import handle_session_decisions
    out = str(tmp_path / "ctx")
    _turns(tmp_path, "older001", ("assistant", line))
    _turns(tmp_path, "newer001", quote)
    assert main(["session", "decisions", "--ledger", out]) == 0
    for result in (json.loads(capsys.readouterr().out), session_resume(out),
                   json.loads(handle_session_decisions({"ledger_dir": out}))):
        assert result["session"] == "newer001"
        assert len(result[kind]) == 1 and not result["unmarked"]
        assert result["counts"]["unmarked"] == 0


# ── with the rules verify got in the meantime: repeats, removals, report-only ──
# The cases that fail say so. "Plain merge" is this change laid on c32717a with
# only the text conflicts settled.

def _commit_all(repo, message):
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A", "."], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", message], cwd=repo, check=True)


def _said_and_banked(tmp_path, banked, said):
    """The rule and ``banked`` in a ledger that the last commit adds, with
    ``said`` in its message. The base has no ledger, so the new one is read."""
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    _pack(tmp_path, out, "rule0001", [], [BAN])
    _pack(tmp_path, out, "drift001", [], [banked])
    _commit_all(repo, f"work\n\n{said}")
    return ["verify", "--range", "HEAD~1..HEAD", "--repo", str(repo),
            "--block", "CONSTRAINT_CONFLICT"]


SAME = BAN.replace("Constraint:", "Decision:")
BOLD_SAME = SAME.replace("Decision:", "**Decision:**")
WHOLE_SAME, WHOLE_PLAN = f"**{SAME}**", f"**{PLAN}**"
SCOPED_SAME = SAME.replace("Decision:", "Decision (step 4 only):")
OVERRIDE = f"Supersedes: {BAN_ID} - the owner agreed."


@pytest.mark.parametrize("banked,said,code", [
    (BOLD_SAME, SAME, 0), (SAME, BOLD_SAME, 0),
    (BOLD_SAME, BOLD_SAME, 0), (SAME, SAME, 0),
    (BOLD_SAME, "", 1), (SAME, "", 1),
    (BOLD_SAME, f"{SAME}\nexcept on friday", 1),
    (FORMS[0], f"{PLAN}\nSupersedes: {BAN_ID} - the owner agreed.", 0),
    (PLAN, f"{FORMS[0]}\nSupersedes: {BAN_ID} - the owner agreed.", 0),
    (FORMS[0], f"{PLAN}\nSupersedes: {BAN_ID}", 1),
    (FORMS[0], f"{SAME}\nSupersedes: {BAN_ID} - the owner agreed.", 1),
    # Bold as a whole line, on either side.
    (WHOLE_SAME, SAME, 0), (WHOLE_SAME, BOLD_SAME, 0), (WHOLE_SAME, WHOLE_SAME, 0),
    (SAME, WHOLE_SAME, 0), (BOLD_SAME, WHOLE_SAME, 0),
    (WHOLE_SAME, "", 1), (SAME, f"{WHOLE_SAME}\nexcept on friday", 1),
    (WHOLE_PLAN, f"{FORMS[0]}\n{OVERRIDE}", 0), (WHOLE_PLAN, f"{PLAN}\n{OVERRIDE}", 0),
    (PLAN, f"{WHOLE_PLAN}\n{OVERRIDE}", 0), (FORMS[0], f"{WHOLE_PLAN}\n{OVERRIDE}", 0),
    (WHOLE_PLAN, f"{WHOLE_PLAN}\n{OVERRIDE}", 0),
    (WHOLE_PLAN, f"{WHOLE_SAME}\n{OVERRIDE}", 1),
    # A scoped line in a commit is not read, so the copy must drop the scope.
    (SCOPED_SAME, SCOPED_SAME, 1), (SCOPED_SAME, SAME, 0), (SCOPED_SAME, WHOLE_SAME, 0),
    (FORMS[2], f"{FORMS[2]}\n{OVERRIDE}", 1), (FORMS[2], f"{PLAN}\n{OVERRIDE}", 0),
])
def test_a_commit_line_answers_for_its_ledger_copy_in_either_form(
        tmp_path, capsys, banked, said, code):
    """A repeat of the rule, or an override, said in a commit covers the same
    decision in the ledger however either of them is bold. The two bold and
    plain pairs of each kind fail on the plain merge. Where a whole line is bold, a repeat fails
    when only the bold at the marker is dropped. The rest are forward guards or
    pin the limit for scoped lines: the ledger alone cannot show what followed
    the sentence, and an override covers its own decision only."""
    assert main(_said_and_banked(tmp_path, banked, said)) == code, (
        capsys.readouterr().out)


CODE_BAN = "Constraint: do not use the `billing bypass` flag in production."


@pytest.mark.parametrize("form", ["**Decision:**{}", "**Decision:{}**"])
def test_a_bold_commit_line_keeps_its_inline_code(tmp_path, capsys, form):
    """A bold line in a commit was read without its inline code, so it never
    matched the ledger's copy of itself."""
    line = form.format(CODE_BAN.partition(":")[2])
    repo, _span = _repo(tmp_path)
    out = repo / ".claude" / "ctx"
    _pack(tmp_path, out, "rule0001", [], [CODE_BAN])
    _pack(tmp_path, out, "drift001", [], [line])
    args = ["verify", "--range", "HEAD~1..HEAD", "--repo", str(repo),
            "--block", "CONSTRAINT_CONFLICT"]
    _commit_all(repo, "work")
    assert main(args) == 1
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "commit", "-q", "--amend", "-m", f"work\n\n{line}"],
                   cwd=repo, check=True)
    capsys.readouterr()
    assert main(args) == 0, capsys.readouterr().out


@pytest.mark.parametrize("line,plain", [
    ("**Decision:** use X", "Decision: use X"),
    ("**Decision: use X**", "Decision: use X"),
    ("**Decision: use X**.", "Decision: use X."),
    ("**Decision: use X** because Y", "Decision: use X because Y"),
    ("**Decision**: use X", "Decision: use X"),
    ("* *Decision*: use X", "* Decision: use X"),
    ("__Decision: use X__", "Decision: use X"),
    ("- **Decision (step 4 only): use X**", "- Decision (step 4 only): use X"),
    ("_Decision: use foo_bar_", "Decision: use foo_bar"),
    ("**Decision: run `tests/**` now**", "Decision: run `tests/**` now"),
    ("**Decision: 5 ** 2 is right**", "Decision: 5 ** 2 is right"),
    ("**Decision:** pass **kwargs**", "Decision: pass **kwargs**"),
    # Nothing the marker word opened, or nothing that closes it.
    ("Decision: pass **kwargs**", "Decision: pass **kwargs**"),
    ("**Decision: use X", "**Decision: use X"),
    ("no marker **here**", "no marker **here**"),
])
def test_only_the_marks_the_marker_word_opens_are_dropped(line, plain):
    """Forward guard: marks that belong to the sentence stay, so two different
    statements never become one."""
    assert _without_emphasis(line) == plain


@pytest.mark.parametrize("word", ["Verdict:", "Conclusion:", "**Confirmed:**"])
def test_verify_does_not_compare_the_aliases_of_decision(tmp_path, capsys, word):
    """Regression pin of the limit in docs/verify-ci.md."""
    args = _said_and_banked(tmp_path, PLAN.replace("Decision:", word), "")
    assert main(args) == 0, capsys.readouterr().out
    text = brief(str(tmp_path / "repo" / ".claude" / "ctx"))
    assert word in _sections(text)["Decisions"]


def test_report_only_shows_a_bold_conflict_and_never_fails(tmp_path, capsys):
    """Fails on c32717a, which does not read the bold row."""
    args = _said_and_banked(tmp_path, FORMS[0], "")
    assert main(args) == 1
    real = json.loads(capsys.readouterr().out)
    assert main([*args, "--report-only"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["report_only"] == {
        "real_exit_code": 1, "reported_exit_code": 0, "would_block": 1}
    marks = [row.pop("would_block") for row in shown["findings"]]
    assert shown["findings"] == real["findings"] and sum(marks) == 1


def test_report_only_says_that_unmarked_rows_were_not_compared(tmp_path, capsys):
    """Fails on c32717a, where the unmarked rule would block."""
    repo, span = _repo(tmp_path)
    out = tmp_path / "ctx"
    _pack(tmp_path, out, "rule0001", [f"{RULE.capitalize()}."], [])
    assert main(["verify", "--range", span, "--repo", str(repo), "--ledger-dir",
                 str(out), "--block", "CONSTRAINT_CONFLICT", "--report-only"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["report_only"]["real_exit_code"] == 0
    row = next(r for r in shown["coverage"] if r["check"] == "constraint_conflict")
    assert (row["status"], row["detail"]) == (
        "skipped", "no marked live constraints; 1 unmarked, not compared")


OLD, NEW = "pkg/old.py", "pkg/new.py"
MOVE = f"Decision: rename `{OLD}` to `{NEW}`."
MOVE_PROSE = f"We will rename `{OLD}` to `{NEW}` now."


@pytest.mark.parametrize("sessions,stale", [
    ([[MOVE]], []),
    ([[MOVE.replace("Decision:", "**Decision:**")]], []),
    # Not stated with a marker: the ledger's other rows still name the file.
    ([[f"> {MOVE}"]], ["LITERAL"]),
    ([[MOVE_PROSE]], ["LITERAL"]),
    # Stated with one in any session, whichever came first. The unmarked row
    # itself says that the file goes, so it is not stale.
    ([[f"> {MOVE}"], [MOVE]], []),
    ([[MOVE], [f"> {MOVE}"]], []),
    ([[MOVE_PROSE], [MOVE]], []),
    # Withdrawn: nothing is ordered any more.
    ([[MOVE], [f"Retracted: {fact_id('DECISION', MOVE)} - it is still used."]],
     ["LITERAL"]),
])
def test_only_a_marked_decision_orders_a_removal(tmp_path, sessions, stale):
    """The two unmarked cases fail on c32717a and on the plain merge, where any
    decision row settled what other rows name. The rest are regression pins."""
    report, kinds = _renamed(tmp_path, [("assistant", s) for s in sessions])
    assert kinds == stale
    assert report.exit_code == bool(stale)


def _renamed(tmp_path, sessions):
    """Bank the sessions, rename the file, and return what kinds are stale."""
    repo, _span = _repo(tmp_path)
    (repo / "pkg").mkdir()
    (repo / OLD).write_text("1\n", encoding="utf-8")
    out = repo / ".claude" / "ctx"
    for i, (role, turns) in enumerate(sessions):
        _pack(tmp_path, out, f"sess000{i}", *(
            (turns, []) if role == "user" else ([], turns)))
    _commit_all(repo, "ledger")
    (repo / OLD).rename(repo / NEW)
    _commit_all(repo, "rename the file")
    report = verify("HEAD~1..HEAD", repo=repo, block=["STALE_IDENTIFIER"])
    kind_of = {fact.fact_id: fact.kind for fact in _load_facts(out)}
    if any(MOVE_PROSE in turns or f"> {MOVE}" in turns for _role, turns in sessions):
        assert "DECISION" in kind_of.values()  # the unmarked row was banked
    return report, sorted({kind_of[f.fact_id] for f in report.findings
                           if f.code == "STALE_IDENTIFIER"})


def test_a_marked_removal_does_not_answer_for_an_unmarked_rule(tmp_path):
    """Regression pin: unmarked does not mean unseen. The user's sentence is
    judged on its own words, as a marked rule is."""
    report, kinds = _renamed(tmp_path, [
        ("user", [f"Never move `{OLD}` without asking me."]), ("assistant", [MOVE])])
    assert (report.exit_code, kinds) == (1, ["CONSTRAINT"])


@pytest.mark.parametrize("pinned", [False, True])
def test_a_supersedes_line_retires_a_rule_also_under_an_unmarked_decision(
        tmp_path, monkeypatch, capsys, pinned):
    """Regression pin: the ``Supersedes:`` line is the declaration, with its id
    and reason. The decision above it settles nothing by itself, so the same
    history without that line blocks. A pinned date proves no order."""
    quote = "> Decision: we'll use the cheap tier for tests."
    line = f"{quote}\nSupersedes: {BAN_ID} - the owner agreed."
    assert _verify_history(
        tmp_path, monkeypatch, [("s1", line), ("s2", PLAN)], pinned) == int(pinned)
    (tmp_path / "b").mkdir()
    assert _verify_history(
        tmp_path / "b", monkeypatch, [("s1", quote), ("s2", PLAN)], pinned) == 1
    capsys.readouterr()


def test_the_pull_request_template_asks_for_marker_lines(tmp_path):
    """Forward guard: what the template tells people to write is binding, and
    its own instructions bank nothing, marked or not."""
    from tests.test_pr_template import FILLED, _filled, _template

    out = tmp_path / "ctx"
    _pack(tmp_path, out, "blank001", [_template()], [_template()])
    trio = session_decisions(*load_session(str(out)))
    assert not (trio["decisions"] or trio["constraints"] or trio["unmarked"])
    _pack(tmp_path, out, "filled01", [], [_filled()])
    trio = session_decisions(*load_session(str(out), "filled01"))
    assert [row["text"] for row in trio["decisions"] + trio["constraints"]] == [
        *FILLED.values()]
    assert trio["unmarked"] == []
