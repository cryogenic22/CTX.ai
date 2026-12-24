"""The brief says something whenever live facts exist.

Four ways it lost facts without a word: too many open constraints, one bad
byte in an optional file, two texts taken for one, and a resumed session
ranked as the oldest. Tests fail on the parent commit unless the docstring says
regression pin or forward guard.
"""

from __future__ import annotations

import hashlib
import io
import json
import re

import pytest

from ctxpack.agent import ledger as ledger_files
from ctxpack.agent.brief import _load_ledger, brief, brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.injection_log import read_injections
from ctxpack.agent.ledger import committed_events, journal_session_order
from ctxpack.agent.session_reader import session_resume, session_why_across
from ctxpack.agent.step_brief import step_brief
from ctxpack.agent.verify import VerifyError, _ledger_events
from ctxpack.cli.main import CLAUDE_SESSION_START_RESUME_LINE, main
from ctxpack.core.rank import load_events
from ctxpack.core.tokens import count_budget

MORE = re.compile(r"\.\.\. and (.+); run `ctxpack (brief [^`]+)`\.")


def _pack(tmp_path, sid, *texts, archive=False, before=()):
    rows = [{
        "type": "assistant", "sessionId": sid, "cwd": ".",
        "timestamp": f"2026-10-04T10:{i:02d}:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": text} if isinstance(text, str) else text]},
    } for i, text in enumerate(texts)]
    path = tmp_path / f"{sid}.jsonl"
    path.write_text("\n".join([*before, *map(json.dumps, rows)]) + "\n", encoding="utf-8")
    out = tmp_path / "ctx"
    run_checkpoint(str(path), str(out), as_of="2026-10-04", archive=archive)
    return str(out)


def _edit(name):
    return {"type": "tool_use", "name": "Edit", "input": {"file_path": name}}


def _rules(count):
    return "\n".join(
        f"Constraint: rule {i} never call module mod_{i} from the scheduler."
        for i in range(count))


def _hook(ledger, tmp_path, monkeypatch, capsys):
    payload = json.dumps({"session_id": "new", "cwd": str(tmp_path), "source": "startup"})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    capsys.readouterr()
    assert main(["hook", "session-start", "--out", ledger]) == 0
    got = capsys.readouterr()
    text = (json.loads(got.out)["hookSpecificOutput"]["additionalContext"]
            if got.out else "")
    return text, got.err


def _unnamed(text):
    """Open constraints the notice counts without naming them."""
    found = re.search(r"and (\d+) more constraint", text)
    return int(found[1]) if found else 0


# ── READ-2: hundreds of open constraints ──


@pytest.mark.parametrize("count", [420, 600])
def test_session_start_with_hundreds_of_constraints(
        tmp_path, monkeypatch, capsys, count):
    ledger = _pack(tmp_path, "many0001", _rules(count))
    text, _ = _hook(ledger, tmp_path, monkeypatch, capsys)
    lines = text.splitlines()
    assert lines[-1] == CLAUDE_SESSION_START_RESUME_LINE
    assert MORE.fullmatch(lines[-2])
    quoted = text.count("never call module")
    assert quoted > 80
    named = len(re.findall(r"^- `[0-9a-f]{16}`", text, re.M))
    assert named + _unnamed(text) == count
    assert read_injections(ledger)[-1]["outcome"] == "injected"


@pytest.mark.parametrize("unit,budgets", [
    ("chars", range(150, 6000, 390)), ("tokens", range(40, 1500, 97))])
def test_no_budget_with_room_for_the_notice_is_empty(tmp_path, unit, budgets):
    ledger = _pack(tmp_path, "many0002", _rules(150)
                   + "\nDecision: ship version 2.\nDecision: keep sqlite.")
    for budget in budgets:
        result = brief_result(ledger, budget=budget, unit=unit)
        assert result.text and count_budget(result.text, unit) <= budget
        found = MORE.search(result.text.splitlines()[-1])
        if found:
            named = len(re.findall(r"^- `[0-9a-f]{16}`", result.text, re.M))
            assert named + _unnamed(result.text) == result.dropped["constraints"]
            assert f"{result.dropped['decisions']} more decision" in found[1]
            # The names use the room there is, in either unit.
            assert count_budget(result.text, unit) > budget - 160


@pytest.mark.parametrize("unit", ["chars", "tokens"])
def test_the_command_in_the_notice_prints_every_fact(tmp_path, capsys, unit):
    ledger = _pack(tmp_path, "many0003", _rules(120), "\n".join(
        f"Decision: choice {i} uses strategy s{i}.\nRejected: path {i} failed."
        for i in range(20)))
    command = MORE.search(brief(ledger, budget=600, unit=unit))
    assert command
    capsys.readouterr()
    assert main([*command[2].split(), "--ledger", ledger, "--format", "json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["live"]["constraints"] == 120
    assert not any(printed["dropped"].values())


def test_a_dead_end_does_not_hide_the_notice(tmp_path):
    """With a dead end and 1500 characters, a tail that pushed the dead end
    out was dropped, and nothing said that facts were missing."""
    ledger = _pack(tmp_path, "many0004", _rules(200), "Rejected: the queue failed.")
    for budget in (1600, 3000):
        result = brief_result(ledger, budget=budget)
        assert len(result.text) <= budget
        assert result.shown["constraints"] > 10
        named = len(re.findall(r"^- `[0-9a-f]{16}`", result.text, re.M))
        assert named + _unnamed(result.text) == result.dropped["constraints"] > 0
        assert MORE.fullmatch(result.text.splitlines()[-1])


@pytest.mark.parametrize("unit,budgets", [
    ("chars", range(180, 2600, 31)), ("tokens", range(40, 640, 8))])
def test_the_notice_comes_after_the_unmarked_line(tmp_path, unit, budgets):
    turns = [json.dumps({
        "type": "user", "sessionId": "many0007", "cwd": ".",
        "timestamp": "2026-10-04T09:00:00Z", "message": {
            "role": "user", "content": "You must never edit the lock file. "
                                       "Always run the linter first."}})]
    ledger = _pack(tmp_path, "many0007", _rules(300), before=turns)
    both = 0
    for budget in budgets:
        text = brief(ledger, budget=budget, unit=unit)
        assert count_budget(text, unit) <= budget
        assert MORE.fullmatch(text.splitlines()[-1]), budget
        both += "_Unmarked, not binding" in text
    assert both


def test_the_notice_comes_after_the_code_map(tmp_path, monkeypatch):
    """Also when it names no constraint, because every one is shown."""
    monkeypatch.setattr(
        "ctxpack.agent.code_map.load_symbol_files",
        lambda *_a, **_k: [("src/part.py", 0, 0, "id0", ("  - `def part(value):`",))])
    ledger = _pack(tmp_path, "many0008", RULE, "\n".join(
        f"Decision: choice {i} uses strategy s{i}." for i in range(300)),
        "Rejected: the queue failed.", _edit("src/part.py"))
    seen = 0
    for budget in range(200, 3000, 70):
        text = brief(ledger, budget=budget)
        if "## Code map" in text and "... and" in text:
            seen += 1
            assert MORE.fullmatch(text.splitlines()[-1]), budget
    assert seen


def test_the_notice_leaves_the_code_map_its_room(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ctxpack.agent.code_map.load_symbol_files",
        lambda *_a, **_k: [("src/part.py", 0, 0, "id0", ("  - `def part(value):`",))])
    ledger = _pack(tmp_path, "many0005", _rules(300), _edit("src/part.py"))
    result = brief_result(ledger, budget=4000)
    assert "## Code map" in result.text and len(result.text) <= 4000
    assert result.text.count("never call module") > 20


@pytest.mark.parametrize("ack", [None, "t1"])
def test_a_larger_budget_keeps_every_row_shown_at_a_smaller_one(tmp_path, ack):
    """Forward guard, for rows of one size, across the budget where the full
    list of ids first fits. Rows of mixed sizes swap places on the parent too: a
    longer row that starts to fit can push shorter ones out."""
    ledger = _pack(tmp_path, "many0006", "\n".join(
        f"Constraint: rule {i:03d} never call module mod_{i:03d} from cron."
        for i in range(120)))
    everything = set(brief_result(ledger, budget=0).omitted_ids)
    before: set[str] = set()
    for budget in range(100, 11000, 150):
        shown = everything - set(brief_result(
            ledger, budget=budget, ack=bool(ack), ack_token=ack).omitted_ids)
        assert before <= shown, budget
        before = shown
    assert before == everything


def _ledger_with_changed_ports(tmp_path, rules, changes, long=-1):
    old = _pack(tmp_path, "ports001", "\n".join(
        f"Constraint: rule {i:03d} never call module mod_{i:03d} from cron."
        for i in range(rules)) + "\n" + "\n".join(
        f"Decision: port {i:02d} is 80{i:02d}." for i in range(changes)))
    ids = {str(row["text"]): row["fact_id"] for row in _load_ledger(old)[0]}
    return _pack(tmp_path, "ports002", "\n".join(
        f"Decision: port {i:02d} is 90{i:02d}{' or 9' * 90 if i == long else ''}.\n"
        f"Supersedes: {ids[f'Decision: port {i:02d} is 80{i:02d}.']} \u2014 moved"
        for i in range(changes)))


def test_a_changed_choice_is_shown_ahead_of_the_notice(tmp_path):
    """At every budget from the first that has room for it, across the one
    where the full list of ids first fits."""
    ledger = _ledger_with_changed_ports(tmp_path, 100, 1)
    tails = set()
    for unit, budgets in (("chars", range(480, 5200, 40)), ("tokens", range(120, 1300, 30))):
        for budget in budgets:
            result = brief_result(ledger, budget=budget, unit=unit)
            assert count_budget(result.text, unit) <= budget
            assert result.text.startswith("## Conflicts and changed choices"), budget
            assert "now: Decision: port 00 is 9000." in result.text
            assert result.shown["conflicts"] == 1
            assert "conflict" not in result.text.splitlines()[-1]
            tails.add(bool(MORE.fullmatch(result.text.splitlines()[-1])))
    assert tails == {True, False}


@pytest.mark.parametrize("rules,changes,ack", [(100, 4, "t1"), (90, 25, None), (0, 25, None)])
def test_a_larger_budget_keeps_every_conflict(tmp_path, rules, changes, ack):
    """Forward guard in some cases: Also where the full tail first fits, which leaves less room for them.
    The notice shows a bounded number, so the full tail is not put off."""
    ledger = _ledger_with_changed_ports(tmp_path, rules, changes)
    before: set[str] = set()
    full = []
    for budget in range(100, 8000, 70):
        text = brief(ledger, budget=budget, ack=bool(ack), ack_token=ack)
        shown = set(re.findall(r"  - now: (.+)", text))
        assert before <= shown, budget
        before = shown
        if "Omitted" in text and not MORE.search(text):
            full.append(budget)
    assert len(before) == changes
    assert full[0] < (5200 if rules else 1500)


def test_the_full_tail_is_not_given_up_again(tmp_path):
    """The shown conflicts stop at a long one that has no room. If shorter ones
    after it were taken, the full tail would come and go as the budget grows."""
    ledger = _ledger_with_changed_ports(tmp_path, 100, 25, long=9)
    rows = re.findall(r"  - now: (.+)", brief(ledger, budget=20000))
    assert [len(row) > 400 for row in rows].index(True) == 14
    bounded = [bool(MORE.search(brief(ledger, budget=budget)))
               for budget in range(3000, 8000, 50)]
    assert bounded == sorted(bounded, reverse=True) and any(bounded)


def test_conflicts_do_not_jump_a_configured_priority(tmp_path):
    """Forward guard: only a kind that ranks first goes ahead of the notice."""
    ledger = _ledger_with_changed_ports(tmp_path, 300, 1)
    result = brief_result(ledger, budget=3000, priority=["constraints"])
    assert result.shown["conflicts"] == 0
    assert "1 more conflict" in result.text.splitlines()[-1]


def test_a_brief_whose_tail_fits_keeps_its_bytes(tmp_path):
    """Regression pin: these three texts are the ones the parent commit gives."""
    ledger = _pack(tmp_path, "pinned01", _rules(40), "Decision: keep sqlite.")
    got = [hashlib.sha256(brief(ledger, budget=budget).encode()).hexdigest()[:16]
           for budget in (1700, 2600, 12000)]
    assert got == PINNED


PINNED = ["56a5107cb025ed69", "743f23fb80b79398", "c6139cde46b78345"]


def test_an_empty_ledger_still_gives_an_empty_brief(tmp_path):
    """Forward guard: no live fact, no notice."""
    (tmp_path / "ctx").mkdir()
    assert brief(str(tmp_path / "ctx")) == ""


# ── READ-6: one bad byte in an optional file ──

RULE = "Constraint: never deploy on Fridays."


def _healthy(tmp_path):
    ledger = _pack(tmp_path, "health01", f"{RULE}\nDecision: use sqlite.")
    return ledger, tmp_path / "ctx"


@pytest.mark.parametrize("name,data,rows", [
    ("plan.md", b"\xff\xfe- \x00s\x00", 0),
    ("plan.json", b"\xff\xfe", 0),
    ("plan.json", b"{not json", 0),
    ("plan.json", b'"a step"', 0),
    ("plan.json", b'["write tests", 7, null, {"text": "ship"}]', 2),
])
def test_a_bad_plan_file_costs_the_plan_only(
        tmp_path, monkeypatch, capsys, name, data, rows):
    ledger, folder = _healthy(tmp_path)
    clean = brief(ledger)
    (folder / name).write_bytes(data)
    capsys.readouterr()
    result = brief_result(ledger)
    assert name in capsys.readouterr().err
    assert [(d["path"], d["rows"]) for d in result.diagnostics] == [(name, rows)]
    if rows:
        assert "write tests" in result.text and "ship" in result.text
    else:
        assert result.text == clean
    assert RULE in session_resume(ledger)["gist"]
    text, err = _hook(ledger, tmp_path, monkeypatch, capsys)
    assert RULE in text and name in err


@pytest.mark.parametrize("bad,rows", [
    (b"\xff\xfe\n", 1), (b'[1, 2]\n"x"\nnull\n{bad\n', 4),
    (b'{"event": "\xe9"}\r\n', 1)])
def test_a_bad_event_row_costs_that_row_only(
        tmp_path, monkeypatch, capsys, bad, rows):
    ledger, folder = _healthy(tmp_path)
    clean, kept = brief(ledger), committed_events(ledger)
    path = folder / "events.jsonl"
    path.write_bytes(bad + path.read_bytes())
    capsys.readouterr()
    result = brief_result(ledger)
    assert result.text == clean
    assert f"{rows} row" in capsys.readouterr().err
    assert [(d["path"], d["rows"]) for d in result.diagnostics] == [
        ("events.jsonl", rows)]
    assert committed_events(ledger) == kept
    assert session_why_across(ledger, "sqlite")["found"] is True
    assert RULE in session_resume(ledger)["gist"]
    assert RULE in _hook(ledger, tmp_path, monkeypatch, capsys)[0]


def test_good_event_rows_load_as_before(tmp_path):
    """Regression pin: line ends, blank lines and non-ASCII text."""
    path = tmp_path / "events.jsonl"
    path.write_bytes('{"a": "é\u2028x"}\r\n\n  {"b": 1}  \r[2]\n{"c": 3}'.encode())
    assert load_events(str(path)) == [{"a": "é\u2028x"}, {"b": 1}, [2], {"c": 3}]
    assert load_events(str(tmp_path / "absent")) == []


def test_checks_still_refuse_what_the_brief_skips(tmp_path, capsys):
    """Forward guard: verify and ``brief --strict`` failed on such a file
    before the brief learned to read past it."""
    ledger, folder = _healthy(tmp_path)
    assert main(["brief", "--strict", "--ledger", ledger]) == 0
    path = folder / "events.jsonl"
    path.write_bytes(path.read_bytes() + b"\xff\n")
    with pytest.raises(UnicodeDecodeError):
        _ledger_events(folder)
    capsys.readouterr()
    assert main(["brief", "--strict", "--ledger", ledger]) != 0
    assert capsys.readouterr().out == ""


def test_strict_still_prints_past_a_torn_row(tmp_path, capsys):
    """Regression pin: a crash can leave a torn row, and no later checkpoint
    removes it, so refusing it would switch ``--strict`` off for good."""
    ledger, folder = _healthy(tmp_path)
    events, plan = folder / "events.jsonl", folder / "plan.json"
    good = events.read_bytes()
    for bad, steps in ((b'{"event":"x', None), (b"[1]\n3\nnull\n", None),
                       (b"", b'{"items":["a",3]}'),
                       (b"", b'\xef\xbb\xbf["a"]')):
        events.write_bytes(good + bad)
        if steps:
            plan.write_bytes(steps)
        capsys.readouterr()
        assert main(["brief", "--strict", "--ledger", ledger]) == 0
        assert RULE in capsys.readouterr().out


@pytest.mark.parametrize("name,bad", [
    ("events.jsonl", b"\xff\n"), ("events.jsonl", b"[" * 200000 + b"\n"),
    ("events.jsonl", b"1" * 5000 + b"\n"),
    ("plan.md", b"- a\xff\n"), ("plan.json", b'["a\xff"]')])
def test_strict_says_which_file_it_refused(tmp_path, capsys, name, bad):
    ledger, folder = _healthy(tmp_path)
    path = folder / name
    path.write_bytes((path.read_bytes() if path.exists() else b"") + bad)
    assert RULE in brief(ledger)
    if name == "events.jsonl":
        with pytest.raises((VerifyError, UnicodeDecodeError)):
            _ledger_events(folder)
    capsys.readouterr()
    assert main(["brief", "--strict", "--ledger", ledger]) == 1
    got = capsys.readouterr()
    assert got.out == ""
    assert f"--strict refused the brief, because {name} cannot be read" in got.err


# ── READ-7: near-duplicates ──


@pytest.mark.parametrize("one,other", [
    ("x >= 5 in prod", "x <= 5 in prod"),
    ("x > 5 in prod", "x >= 5 in prod"),
    ("x == 5 in prod", "x != 5 in prod"),
    ("total is a + b", "total is a * b"),
    ("total is a * b", "total is a b"),
    ("total is a / b", "total is a % b"),
    ("limit \u2264 9", "limit \u2265 9"),
    ("offset is -5 now", "offset is 5 now"),
    ("offset is x - 5", "offset is x + 5"),
    ("offset is x - 5", "offset is x 5"),
    ("offset is +5 now", "offset is 5 now"),
    ("offset is \u22125 now", "offset is 5 now"),
    ("bump lib to 1.10 now", "bump lib to 1-10 now"),
    ("bump lib to 1.10 now", "bump lib to 1 10 now"),
    ("use weight .5 now", "use weight 5 now"),
    ("edit a/b.py first", "edit a-b.py first"),
    ("edit a/b.py first", "edit a b.py first"),
    ("edit a-b.py first", "edit a b.py first"),
    ("edit a\\b first", "edit a b first"),
    ("read ../conf first", "read ./conf first"),
    ("run it with --force", "run it with force"),
    ("return !ready there", "return ready there"),
    ("credit floor is -$5", "credit floor is $5"),
    ("refund cap is -\u20ac20", "refund cap is \u20ac20"),
    ("refund cap is $20", "refund cap is \u20ac20"),
    ("area is `w`*`h`", "area is `w`-`h`"),
    ("area is `w`*`h`", "area is `w` `h`"),
    ("floor is -\u221e", "floor is \u221e"),
    ("floor is -`5`", "floor is `5`"),
    ("floor is -**5**", "floor is **5**"),
    ("floor is \u20135", "floor is 5"),
    ("floor is \u20145", "floor is 5"),
    ("size is n ** 2", "size is n 2"),
    ("size is n ** 2", "size is n * 2"),
    ("margin is price - cost", "margin is price cost"),
    ("margin is price - cost", "margin is price, cost"),
    ("margin is `price` - `cost`", "margin is price + cost"),
    ("margin is price \u2013 cost", "margin is price cost"),
    ("run if !`ready` there", "run if `ready` there"),
    ("run if !(a && b)", "run if !a && b"),
    ("total is (a + b) * c", "total is a + b * c"),
    ("total is a - (b - c)", "total is a - b - c"),
    ("split it on `,` only", "split it on `;` only"),
    ("use 1,5 litres", "use 1 5 litres"),
    ("start at 10:30 sharp", "start at 10.30 sharp"),
    ("size is 2**(a)**(b)", "size is 2(a)(b)"),
    ("lint src/**/a.py", "lint src/a.py"),
    ("lint **/a/** first", "lint /a/ first"),
    ("only call `save!` in jobs", "only call `save` in jobs"),
    ("return `n!` there", "return `n` there"),
    ("call `run()` first", "call `run` first"),
    ("end it with `x;` there", "end it with `x` there"),
    ("print ``a, b`` there", "print ``a b`` there"),
    ("pass `x \u2013 not y`", "pass `x not y`"),
    ("use `-` as separator", "use `--` as separator"),
    ("pipe to `tar xf -` there", "pipe to `tar xf` there"),
    ("run tar xf \u2013", "run tar xf"),
    ("take x[i:j] of it", "take x[i,j] of it"),
    ("take x[1:] of it", "take x[1] of it"),
    ("take x[:, 0] of it", "take x[: 0] of it"),
    ("take x[a[i], j] of it", "take x[a[i] j] of it"),
    ("take x['a'] of it", "take x[a] of it"),
    ("margin is price \u2014 cost", "margin is price cost"),
    ("scale a `*` (b mod c) there", "scale a `*` b mod c there"),
    ("run it when not (dry or test)", "run it when (not dry) or test"),
    ("run it when dry and (test or ci)", "run it when dry and test or ci"),
    ("run it when (dry or test) and ci", "run it when dry or test and ci"),
])
def test_texts_that_differ_in_meaning_stay_apart(tmp_path, one, other):
    ledger = _pack(tmp_path, "dupes001", f"Constraint: {one}.", f"Constraint: {other}.")
    result = brief_result(ledger)
    assert result.live["constraints"] == 2
    assert f"{one}." in result.text and f"{other}." in result.text


def test_a_dash_at_the_end_counts(tmp_path):
    """An ASCII one there is lost earlier: a fact id leaves out edge marks."""
    ledger = _pack(tmp_path, "dupes003", "Constraint: run tar xf \u2013",
                   "Constraint: run tar xf")
    assert brief_result(ledger).live["constraints"] == 2


@pytest.mark.parametrize("one,other", [
    ("size is 2**3**4", "size is 234"), ("we'll wait", "well wait")])
def test_bold_and_quotes_inside_a_word_are_not_removed(tmp_path, one, other):
    """Forward guard: bold marks and quotes go before the marks are read."""
    test_texts_that_differ_in_meaning_stay_apart(tmp_path, one, other)


@pytest.mark.parametrize("one,other", [
    ("use redis for the cache.", "Use Redis for the cache!"),
    ("use **redis** for the `cache`", "use redis for the cache"),
    ("use redis, not disk", "use redis - not disk"),
    ("use redis \u2014 not disk", "use redis; (not disk)"),
    ("use \u201credis\u201d...", "use 'redis'"),
    ("keep x >= 5", "keep x>=5."),
    ("**Cache:** use redis (v2).", "cache: use `redis`, v2"),
    ("use redis, not disk", "use redis not disk"),
    ("use redis \u2013 not disk", "use redis\u2014not disk"),
    ("don't use disk", "don\u2019t use \"disk\""),
    ("floor is \u22125", "floor is -5."),
    ("keep `a.b` and x[i]", "keep a.b and `x[i]`."),
    ("keep `x >= 5`!", "keep x >= 5"),
    ("use redis (or valkey) here", "use redis or valkey here"),
])
def test_cosmetic_punctuation_still_collapses(tmp_path, one, other):
    """Regression pin."""
    ledger = _pack(tmp_path, "dupes002", f"Decision: {one}", f"Decision: {other}")
    assert brief_result(ledger).live["decisions"] == 1


def test_one_file_spelled_two_ways_is_one_row(tmp_path):
    """Regression pin for the separator; paths that differ are two rows."""
    ledger = _pack(tmp_path, "files001", *map(
        _edit, ("src/a/b.py", "src\\a\\b.py", "./src/a/b.py")))
    assert brief_result(ledger).live["files"] == 1


# ── READ-8: a session that is resumed ──

LATEST = "Decision: LATEST choice, the parser is written in Rust."
OLD = "\n".join(f"Decision: old choice {i} on the exporter layout and its columns."
                for i in range(130))


def test_a_resumed_session_is_the_newest(tmp_path, monkeypatch, capsys):
    first = "Decision: start the parser work."
    _pack(tmp_path, "resumed1", first)
    _pack(tmp_path, "between1", OLD)
    ledger = _pack(tmp_path, "resumed1", first, LATEST)
    assert LATEST in _hook(ledger, tmp_path, monkeypatch, capsys)[0]
    assert brief(ledger).index(LATEST) < brief(ledger).index("old choice")
    # The order that the lint and the committed files use stays.
    assert journal_session_order(ledger) == ["resumed1", "between1"]
    assert ledger_files.recency_session_order(ledger) == ["between1", "resumed1"]


def test_archive_rows_do_not_make_a_session_newer(tmp_path):
    _pack(tmp_path, "older001", OLD)
    _pack(tmp_path, "newer001", LATEST)
    _pack(tmp_path, "older001", OLD, archive=True)
    ledger = _pack(tmp_path, "archive1", "Decision: from the archive.", archive=True)
    assert ledger_files.recency_session_order(ledger) == ["archive1", "older001", "newer001"]
    text = brief(ledger, budget=100000)
    assert text.index(LATEST) < text.index("old choice") < text.index("from the archive")


def test_the_step_brief_keeps_its_order(tmp_path):
    """Regression pin: it lists the oldest session first, by first checkpoint."""
    first = "Decision (M3 only): start the parser."
    _pack(tmp_path, "resumed2", first)
    _pack(tmp_path, "between2", "Decision (M3 only): keep the exporter.")
    ledger = _pack(tmp_path, "resumed2", first, "Decision (M3 only): use Rust.")
    text = step_brief(ledger, "M3").text
    assert text.index("start the parser") < text.index("use Rust") < text.index("keep the")
