"""``Supersedes:`` and ``Retracted:`` lines, in every form of a ``Decision:`` line.

The checkpoint and verify read them through one pattern. A line that still has
no readable id is named in the gist.

Every test here fails on the parent commit unless its docstring says otherwise.
"""

from __future__ import annotations

import json

import pytest

from ctxpack.agent.brief import brief
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.transcript_parser import decision_marker, parse_transcript
from ctxpack.agent.verify import verify
from tests.test_read_current_facts import MEMCACHED, REDIS, VALKEY, _bank, _id
from tests.test_verify import CONSTRAINT, _ledger, _range_repo, _section

FID = "c0ffee0000000001"
OTHER = "d1" * 8
WHY = "agreed with billing"
DECISION = ("Decision: zero beta tenants get the legacy billing bypass. "
            + " ".join(CONSTRAINT.split()[1:7]))
LOST = ("`Supersedes:` or `Retracted:` line(s) had no full fact id "
        "directly after the colon")
MISSED = "further id(s) on `Supersedes:` or `Retracted:` lines not read as a target"

BOLD = MEMCACHED.replace("Decision:", "**Decision:**")
REWORDED = "Decision: Memcached is the cache from now on."

# ``W`` is the marker word, ``ID`` the id. Every line has a reason.
OLD_FORMS = [
    "W: ID - WHY",
    "W: ID \u2014 WHY",
    "- W: ID - WHY",
    "**W**: ID - WHY",
    "__W__: ID - WHY",
    "**W: ID - WHY**",
    "- **W**: ID - WHY",
]
NEW_FORMS = [
    "**W:** ID - WHY",
    "__W:__ ID - WHY",
    "*W:* ID - WHY",
    "_W:_ ID - WHY",
    "***W:*** ID - WHY",
    "- **W:** ID - WHY",
    "* **W:** ID - WHY",
    "1. **W:** ID - WHY",
    "### **W:** ID - WHY",
    "**W:** `ID` - WHY",
    "- **W:** `ID` - WHY",
    "**W:** **ID** - WHY",
    "**W:** **`ID`** - WHY",
    "**W:** __ID__ - WHY",
    "**W:**ID - WHY",
    "W: **ID** - WHY",
    "W: _ID_ - WHY",
    "W (M3 only): ID - WHY",
    "**W (step 4 only):** ID - WHY",
    "**w:** ID: WHY",
]
# Read by the ledger before, not by verify.
LEDGER_FORMS = ["W: `ID` - WHY", "1. W: ID - WHY", "## W: ID - WHY",
                "**W: `ID` - WHY**"]
NOTHING = [
    "> W: ID - WHY",
    "> **W:** ID - WHY",
    "```\nW: ID - WHY\n```",
    "```\n**W:** ID - WHY\n```",
    "~~~\nW: ID - WHY\n~~~",
    "````\n```\nW: ID - WHY\n````",
    "- ~~~\n  W: ID - WHY\n  ~~~",
    "`**W:** ID - WHY`",
    "This does not say W: ID - WHY",
    "- `x` W: ID - WHY",
]


def _line(form, word="Supersedes", fid=FID, why=WHY):
    return (form.replace("WHY", why).replace("ID", fid)
            .replace("W", word).replace("w:", word.lower() + ":"))


def _parse(tmp_path, *texts):
    path = tmp_path / "s1.jsonl"
    path.write_text("\n".join(json.dumps({
        "type": "assistant", "sessionId": "s1", "timestamp": "2026-12-06T10:00:00Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
        for text in texts), encoding="utf-8")
    return parse_transcript(str(path))


def _recorded(parsed):
    """(replaced or retracted, id, reason) of each withdrawal in the ledger."""
    rows = []
    for entity in parsed.corpus.entities:
        held = {field.key: field.value for field in entity.fields}
        rows += [("Supersedes", value, held.get(key.replace("FACT-ID", "REASON"), ""))
                 for key, value in held.items() if key.startswith("SUPERSEDES-FACT-ID")]
        if "RETRACTS-FACT-ID" in held:
            rows.append(("Retracted", held["RETRACTS-FACT-ID"], held.get("REASON", "")))
    return rows


@pytest.fixture(scope="module")
def conflict(tmp_path_factory):
    """Whether verify reports a conflict for a decision with the given lines."""
    root = tmp_path_factory.mktemp("verify")
    repo, spec = _range_repo(root, "docs: a change")
    ledger = root / "ledger"
    _ledger(ledger, [_section("ENTITY-CONSTRAINT-C0FFEE00", [
        ("CONSTRAINT", CONSTRAINT), ("FACT-ID", FID),
        ("BASIS", "marker_stated"), ("STATUS", "current"), ("TURN", "1")])])

    def check(body):
        report = verify(spec, repo=repo, pr_body=body, ledger_dir=ledger)
        return "CONSTRAINT_CONFLICT" in {row.code for row in report.findings}
    return check


@pytest.mark.parametrize("form", OLD_FORMS + NEW_FORMS + LEDGER_FORMS)
def test_both_parsers_read_every_form(tmp_path, conflict, form):
    """Regression pin for the seven old forms."""
    stated = _line(form, "Decision", "use Redis for the cache")
    assert decision_marker(stated) == "decision", "the ledger's own yardstick"
    for word in ("Supersedes", "Retracted"):
        (kind, fid, why), = _recorded(
            parsed := _parse(tmp_path, f"{MEMCACHED}\n{_line(form, word)}"))
        assert (kind, fid, why.rstrip("*_")) == (word, FID, WHY)
        assert "withdrawals_unread" not in parsed.stats.to_dict()
    assert not conflict(f"{DECISION}\n{_line(form)}")


@pytest.mark.parametrize("form", NOTHING)
def test_a_quoted_or_fenced_line_counts_for_nothing(tmp_path, conflict, form):
    """Regression pin, except in verify for a plain quote, a tilde fence, a
    fence inside a longer one and a line that opens with inline code."""
    for word in ("Supersedes", "Retracted"):
        parsed = _parse(tmp_path, f"{MEMCACHED}\n\n{_line(form, word)}")
        assert _recorded(parsed) == []
        assert not getattr(parsed.stats, "withdrawals_unread", [])
    assert conflict(f"{DECISION}\n{_line(form)}")


@pytest.mark.parametrize("line", [
    f"Supersedes: {FID}", f"Supersedes: {FID} -", f"**Supersedes:** {FID}",
    f"**Supersedes: {FID}**", f"**Supersedes:** **{FID}**", f"_Supersedes: {FID}_",
    f"**Supersedes:** `{FID}` -", f"Supersedes: {FID} `why`",
    f"Supersedes: {OTHER}, {FID}", f"Supersedes: {FID}, {OTHER}",
    f"Supersedes: {OTHER} (cache), {FID} (queue)",
    f"Supersedes: {FID[:12]} - {WHY}", f"Supersedes: {FID}{'0' * 24} - {WHY}",
])
def test_verify_still_wants_an_id_and_a_reason(conflict, line):
    """Forward guard. ``**Supersedes: <id>**`` and a second id used to pass as
    the reason."""
    assert conflict(f"{DECISION}\n{line}")


@pytest.mark.parametrize("form", OLD_FORMS + NEW_FORMS + LEDGER_FORMS)
def test_verify_does_not_take_a_retraction_from_a_pull_request(conflict, form):
    """Forward guard: as before, a Retracted: line clears only in the ledger."""
    assert conflict(f"{DECISION}\n{_line(form, 'Retracted')}")


@pytest.mark.parametrize("between", [
    "1. Decision: use Redis for the cache.", "### Decision: use Redis for the cache.",
    "Decision (M3 only): use Redis for the cache.",
    "Confirmed: tests are green on both.", "Verdict: tests are green on both.",
    "Conclusion: tests are green on both.", "Invariant: tests are green on both."])
@pytest.mark.parametrize("form", ["Supersedes: ID - WHY", "1. **Supersedes:** ID - WHY"])
def test_an_override_does_not_reach_past_a_decision(conflict, between, form):
    """Verify does not read these decisions. The line under one is still its
    own, not one for the decision above it. Forward guard for the numbered line."""
    assert conflict(f"{DECISION}\n{between}\n{_line(form)}")


@pytest.mark.parametrize("line", [
    f"**Supersedes:** {OTHER} - {WHY}", f"1. **Supersedes:** `{OTHER}` - {WHY}",
    f"### Supersedes: {OTHER} - {WHY}"])
def test_a_repeat_of_the_rule_still_stands_alone_above_an_override(conflict, line):
    """Regression pin for the first line."""
    repeat = CONSTRAINT.replace("Constraint", "Decision")
    assert not conflict(f"{repeat}\n{line}")
    assert conflict(f"{repeat}\nexcept on Fridays.\n{line}")


def test_a_bold_line_takes_the_old_choice_out_of_the_brief(tmp_path, monkeypatch):
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}"),
        ("s2", f"{MEMCACHED}\n**Supersedes:** {_id(REDIS)} - faster\n"
               f"- **Retracted:** `{_id(VALKEY)}` - licence")])
    decisions = brief(str(out)).split("## Decisions")[1].split("\n## ")[0]
    assert MEMCACHED in decisions
    assert REDIS not in decisions and VALKEY not in decisions


# ------------------------------------------------------ two ids on one line


@pytest.mark.parametrize("ids", [
    "A, B", "A and B", "A, and B", "A & B", "A B", "`A`, `B`", "**A**, **B**",
    "**A, B**", "_A, B_", "**`A`** and **`B`**", "A plus B", "A (cache), B (queue)",
    "A (cache), B", "`A` (cache) and `B` (queue, old)",
    "A | B", "A as well as B", "A and also B"])
@pytest.mark.parametrize("marker", ["W:", "**W:**"])
def test_every_id_on_a_line_is_recorded(tmp_path, conflict, ids, marker):
    ids = ids.replace("A", "\1").replace("B", "\2").replace("\1", OTHER).replace("\2", FID)
    for word in ("Supersedes", "Retracted"):
        line = f"{marker.replace('W', word)} {ids} - {WHY}"
        parsed = _parse(tmp_path, f"{MEMCACHED}\n{line}")
        assert _recorded(parsed) == [(word, OTHER, WHY), (word, FID, WHY)]
        assert not {"withdrawals_unread", "withdrawn_ids_missed"} & set(
            parsed.stats.to_dict())
    assert not conflict(f"{DECISION}\n{marker.replace('W', 'Supersedes')} {ids} - {WHY}")


@pytest.mark.parametrize("end,reason", [
    ("", ""), (".", ""), (" -", ""), (": gone", "gone"), (" \u2014 gone", "gone"),
    (". Both are gone", "")])
@pytest.mark.parametrize("label", ["", " (cache)"])
def test_what_closes_a_list_of_ids(tmp_path, label, end, reason):
    parsed = _parse(tmp_path, f"Retracted: {OTHER}{label}, {FID}{end}")
    assert _recorded(parsed) == [("Retracted", OTHER, reason), ("Retracted", FID, reason)]
    assert parsed.stats.withdrawn_ids_missed == []


@pytest.mark.parametrize("ids", [
    "A, B (still current), C", "A, B (still current), C (queue)", "A, B, C (queue)",
    "A (cache), B (still current), C", "A (cache), B, C (still current)",
    "`A` and **B** (still current) and C"])
@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
def test_brackets_are_labels_only_when_every_id_has_them(tmp_path, conflict, word, ids):
    """In verify a forward guard: before, a second id was never read."""
    third = "e2" * 8

    def line(first, last):
        named = {"A": first, "B": OTHER, "C": last}
        return f"{word}: " + "".join(named.get(c, c) for c in ids) + " - gone"

    parsed = _parse(tmp_path, f"{MEMCACHED}\n{line(FID, third)}")
    assert [row[:2] for row in _recorded(parsed)] == [(word, FID)]
    assert parsed.stats.withdrawn_ids_missed == [
        f"{OTHER} on the line for {FID}", f"{third} on the line for {FID}"]
    if word == "Supersedes":
        assert conflict(f"{DECISION}\n{line(third, FID)}")
        assert not conflict(f"{DECISION}\n{line(FID, third)}")


def test_three_ids_with_a_label_each_are_all_recorded(tmp_path):
    ids = [FID, OTHER, "e2" * 8]
    parsed = _parse(tmp_path, "Retracted: "
                    + ", ".join(f"{fid} (part {n})" for n, fid in enumerate(ids)) + " - gone")
    assert _recorded(parsed) == [("Retracted", fid, "gone") for fid in ids]
    assert parsed.stats.withdrawn_ids_missed == []


@pytest.mark.parametrize("reason", [
    "`billing.py` moved it", "**both** are slow", '"one server" rule', "#53 removed them",
    "(see #53) too slow", "[billing] agreed", "~40 ms slower"])
def test_the_reason_after_labels_may_open_with_any_character(tmp_path, conflict, reason):
    """In verify a forward guard for a reason in plain words."""
    line = f"{OTHER} (cache), {FID} (queue) - {reason}"
    assert [row[1] for row in _recorded(_parse(tmp_path, f"Retracted: {line}"))] == [OTHER, FID]
    parsed = _parse(tmp_path, f"{MEMCACHED}\nSupersedes: {line}")
    assert [row[1] for row in _recorded(parsed)] == [OTHER, FID]
    assert parsed.stats.withdrawn_ids_missed == []
    assert not conflict(f"{DECISION}\nSupersedes: {line}")


def test_a_secret_that_backticks_split_is_not_whole_in_the_notice(tmp_path):
    token = "ghp_" + "a1B2" * 9
    parsed = _parse(tmp_path, f"Retracted: old key {token[:20]}`{token[20:]} - rotated `x`")
    assert len(parsed.stats.withdrawals_unread) == 1
    assert token not in parsed.stats.withdrawals_unread[0]


def test_a_middle_id_that_is_called_current_stays_in_the_brief(tmp_path, monkeypatch):
    """Forward guard: before, no second id was read."""
    out = _bank(tmp_path, monkeypatch, [
        ("s1", f"{REDIS}\n\n{VALKEY}\n\n{REWORDED}"),
        ("s2", f"{MEMCACHED}\nSupersedes: {_id(REDIS)}, {_id(VALKEY)} (still current), "
               f"{_id(REWORDED)} - too slow")])
    decisions = brief(str(out)).split("## Decisions")[1].split("\n## ")[0]
    assert VALKEY in decisions and REWORDED in decisions
    assert REDIS not in decisions


@pytest.mark.parametrize("line,reason", [
    (f"Supersedes: {FID} - {OTHER} covers it", f"{OTHER} covers it"),
    (f"Supersedes: {FID} - replaced, see {OTHER}", f"replaced, see {OTHER}"),
    (f"Supersedes: {FID} (cache) - moved in 6bc2456, 48ca559",
     "(cache) - moved in 6bc2456, 48ca559")])
def test_an_id_in_the_reason_is_no_target(tmp_path, line, reason):
    """Regression pin."""
    parsed = _parse(tmp_path, f"{MEMCACHED}\n{line}")
    assert _recorded(parsed) == [("Supersedes", FID, reason)]
    assert not getattr(parsed.stats, "withdrawals_unread", [])


@pytest.mark.parametrize("rest,reason", [
    (f", {OTHER} was only a draft", f"{OTHER} was only a draft"),
    (f" - Redis, {OTHER} - Memcached", f"Redis, {OTHER} - Memcached"),
    (f" - Redis; `{OTHER}` - Memcached", f"Redis; `{OTHER}` - Memcached"),
    (f" - Redis and {OTHER} - Memcached", f"Redis and {OTHER} - Memcached"),
    (f" - Redis plus {OTHER} - Memcached", f"Redis plus {OTHER} - Memcached"),
    (f" (Redis), {OTHER} (Memcached)", f"(Redis), {OTHER} (Memcached)"),
    (f" - slow, and also {OTHER} - gone", f"slow, and also {OTHER} - gone"),
    (f" - slow as well as {OTHER}", f"slow as well as {OTHER}"),
    (f" - Redis | {OTHER} - Memcached", f"Redis | {OTHER} - Memcached"),
    (f" - slow. {OTHER} - gone", "slow"),
    (f", {OTHER} (still current)", f"{OTHER} (still current)"),
    (f", {OTHER} (still current) - too slow", f"{OTHER} (still current) - too slow"),
    (f", {OTHER}, which stays", f"{OTHER}, which stays"),
    (f" {OTHER} stays", f"{OTHER} stays"),
    (f" and {OTHER}; both slow", f"and {OTHER}; both slow"),
    (f", {OTHER}.json - moved", f"{OTHER}.json - moved"),
    (f" (Redis), {OTHER}, which stays", f"(Redis), {OTHER}, which stays"),
    (f" - merged into 6bc2456 and {OTHER}, which stay",
     f"merged into 6bc2456 and {OTHER}, which stay"),
    (f", {OTHER[:8]} - gone", f"{OTHER[:8]} - gone")])
@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
def test_a_second_id_that_may_be_part_of_the_reason_is_named(
        tmp_path, word, rest, reason):
    line = f"{word}: {FID}{rest}"
    parsed = _parse(tmp_path, f"{MEMCACHED}\n{line}")
    assert _recorded(parsed) == [(word, FID, reason)]
    shown = OTHER if OTHER in line else OTHER[:8]
    assert parsed.stats.to_dict()["withdrawn_ids_missed"] == [
        f"{shown} on the line for {FID}"]
    first = f"{MEMCACHED}\n{line}"
    text = _gist(tmp_path, first)
    assert f"_1 {MISSED} ({shown} on the line for {FID})" in text and LOST not in text
    # The same line again settles nothing.
    assert MISSED in _gist(tmp_path, first, first)
    # Given on a line of its own, in the same message, a later or an earlier one.
    own = f"{word}: {OTHER} - gone"
    assert MISSED not in _gist(tmp_path, first, f"{MEMCACHED}\n{own}")
    assert MISSED not in _gist(tmp_path, f"{MEMCACHED}\n{own}", first)
    assert MISSED not in _gist(tmp_path, f"{first}\n{own}")
    # A mention only: said again without it.
    again = f"{word}: {FID} - merged, the others stay"
    assert MISSED not in _gist(tmp_path, first, f"{MEMCACHED}\n{again}")
    assert MISSED in _gist(tmp_path, f"{MEMCACHED}\n{again}", first)
    # Not by a line that still shows it, or one that gives another id.
    for other in (f"{word}: {FID} - merged into {shown}", f"{word}: {'e2' * 8} - gone"):
        assert MISSED in _gist(tmp_path, first, f"{MEMCACHED}\n{other}")
    # Whatever decision stands above it.
    for decision in (BOLD, REWORDED, VALKEY):
        assert MISSED not in _gist(tmp_path, first, f"{decision}\n{again}")
        assert MISSED not in _gist(tmp_path, f"{decision}\n{line}", f"{MEMCACHED}\n{again}")
    # But not by a line of the other kind.
    if word == "Supersedes":
        assert MISSED in _gist(tmp_path, first, f"Retracted: {FID} - merged")


@pytest.mark.parametrize("rest", [
    ", 1000000 rows were too many", ", 20261206 - gone", " and 1234567 more",
    f" - slow.\n\n{OTHER} stays as it is."])
def test_a_number_or_a_new_paragraph_is_no_second_id(tmp_path, rest):
    """Forward guard."""
    text = _gist(tmp_path, f"Retracted: {FID}{rest}")
    assert LOST not in text and MISSED not in text


# ------------------------------------------------- a line without a readable id


def _gist(tmp_path, *texts):
    _parse(tmp_path, *texts)
    result = run_checkpoint(str(tmp_path / "s1.jsonl"), str(tmp_path / "led"))
    with open(result.gist_path, encoding="utf-8") as handle:
        return handle.read()


@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
@pytest.mark.parametrize("payload", [
    f"{FID[:12]} - {WHY}", f"`{FID[:8]}`", f"<{FID}> - {WHY}", f'"{FID}" - {WHY}',
    f"fact {FID} - {WHY}", f"{FID}{'0' * 24} - {WHY}", "the old Redis choice",
    "the id format decision", "/v1 caching", "TTL",
    "None-handling in the parser", "none.py layout", "NA region pricing",
    f"none - {FID[:8]} was wrong", f"none of these but {FID[:8]}",
    "no-cache header rule", "no earlier release date", "now-removed cache layer",
    "(the Redis one)", "nothing leaves the EU region",
    f"nothing banked but {FID[:8]}", f"accepts {FID[:8]}"])
def test_a_line_without_a_readable_id_is_named_in_the_gist(tmp_path, word, payload):
    for marker in (f"{word}:", f"- **{word}:**"):
        text = _gist(tmp_path, f"{MEMCACHED}\n{marker} {payload}")
        shown = f"{marker} {payload}".replace("`", "")
        assert f"_1 {LOST} (`{shown}`). Such a line withdraws nothing." in text
        # It says nothing about what is current.
        assert "stays current" not in text and "NOT recorded" not in text


@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
@pytest.mark.parametrize("payload", [
    f"decision {FID} - {WHY}", f"[{FID}] - {WHY}", f"<{FID}> - {WHY}",
    f"the Redis decision ({FID}) - {WHY}"])
def test_a_full_id_that_does_not_come_first_is_not_called_missing(
        tmp_path, word, payload):
    """The line shows its full id, so the notice has to say where it belongs."""
    lost = f"{MEMCACHED}\n**{word}:** {payload}"
    text = _gist(tmp_path, lost)
    assert f"_1 {LOST} (`**{word}:** {payload}`). Such a line withdraws" in text
    assert "with the full id first, then a dash and the same words" in text
    again = f"{MEMCACHED}\n**{word}:** {FID} - {payload}"
    assert LOST not in _gist(tmp_path, lost, again)


@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
@pytest.mark.parametrize("items", [
    f"- {FID} - {WHY}", f"- Redis decision {FID} - gone\n- {OTHER} - gone",
    f"\n1. the Redis one\n   from March\n2. `{FID[:8]}`",
    f"\n{FID} - {WHY}", f"\n`{FID[:8]}` - {WHY}", f"\n**{FID}** - {WHY}"])
def test_ids_in_a_list_below_the_marker_are_named(tmp_path, word, items):
    text = _gist(tmp_path, f"{MEMCACHED}\n\n**{word}:**\n{items}")
    assert f"_1 {LOST} (`**{word}:**`)" in text


def test_a_list_is_named_until_each_item_has_its_id(tmp_path):
    lost = f"**Retracted:**\n- Redis decision {FID} - gone\n- `{OTHER[:8]}`"
    first, second = f"Retracted: {FID} - gone", f"Retracted: {OTHER} - gone"
    assert LOST in _gist(tmp_path, lost, first)
    assert LOST in _gist(tmp_path, lost, second)
    assert LOST not in _gist(tmp_path, lost, first, second)
    # A second list under the same words does not hide the first.
    again = "**Retracted:**\n- decision ab12cd34ef - gone"
    assert LOST in _gist(tmp_path, lost, again, "Retracted: ab12cd34ef000000 - gone")


@pytest.mark.parametrize("text", [
    "Supersedes: <fact_id> - <reason>",
    "**Supersedes:** `<fact_id>` \u2014 <reason>",
    "Supersedes: fact_id - reason",
    "Supersedes: <id1>, <id2> - reason",
    "Supersedes: [id] - reason",
    "Retracted: ... and why",
    "Supersedes: none.",
    "**Retracted:** n/a",
    "Supersedes: none - this is a new choice",
    "**Supersedes:** none \u2014 this is a new area.",
    "Supersedes: None (first decision on this topic)",
    "Supersedes: **None** - this is a new choice",
    "Supersedes: N/A, nothing banked before",
    "Supersedes: nothing: this is new",
    "Supersedes: tbd. We look it up later.",
    "Supersedes: none yet, this is new",
    "Supersedes: -", "Supersedes: \u2014", "**Retracted:** ---", "Supersedes: no",
    "Retracted: no.", "Supersedes: not applicable",
    "Supersedes: none of the banked decisions",
    "**Supersedes:** (none)", "Supersedes: (none, first of its kind)",
    "Supersedes: no earlier decision", "Supersedes: no banked decision on this",
    "Supersedes: nothing banked", "Supersedes: nothing in the ledger",
    "Supersedes: not needed", "**Retracted:** Not needed, all still hold.",
    "Supersedes: accepts exact 16-hex and 64-hex ids and flags an ambiguous one",
    "Supersedes: and Retracted: lines are now read in bold.",
    "**Supersedes:** and **Retracted:** lines are read in bold.",
    "**Supersedes:** now works in both parsers.",
    "Supersedes: line, or had two lines, the second was dropped.",
    "### Retracted:\n\nThese lines withdraw a fact.",
    "**Retracted:**\n\n- the Redis decision was wrong",
    f"### Retracted:\n\nThese lines withdraw a fact.\n- commit {FID[:9]}",
    f"### Retracted:\n- **Decision:** we keep {FID[:9]}",
    "Supersedes: lines go right under the decision.",
    "Supersedes:/Retracted: lines are left out of the literals.",
    "The old plan supersedes: nothing at all here.",
    "This supersedes the old Redis choice.",
    "It retracted the claim, and the word Retracted: is a marker.",
    "`Supersedes: the old choice` is how you write it.",
    "> Supersedes: the old Redis choice",
    "```\nSupersedes: the old Redis choice\n```",
    '"Supersedes: the old Redis choice" was the line.',
])
def test_a_mention_of_the_words_is_not_named(tmp_path, text):
    """Forward guard."""
    parsed = _parse(tmp_path, f"{MEMCACHED}\n\n{text}")
    assert not getattr(parsed.stats, "withdrawals_unread", [])
    assert _recorded(parsed) == []


@pytest.mark.parametrize("lost,right", [
    (f"{MEMCACHED}\nSupersedes: {FID[:9]} - {WHY}",
     f"{MEMCACHED}\nSupersedes: {FID} - {WHY}"),
    (f"Retracted: {FID}{'0' * 24} - {WHY}", f"Retracted: {FID} - {WHY}"),
    (f"Retracted: the Redis choice - {WHY}",
     f"**Retracted:** `{FID}` - the Redis choice, {WHY}")])
def test_a_line_said_again_with_its_id_is_no_longer_named(tmp_path, lost, right):
    assert LOST in _gist(tmp_path, lost)
    assert LOST not in _gist(tmp_path, lost, right)
    # The order does not matter, in one message or two: the fact is withdrawn.
    assert LOST not in _gist(tmp_path, right, lost)
    assert LOST not in _gist(tmp_path, f"{lost}\n{right.splitlines()[-1]}")
    assert LOST not in _gist(tmp_path, f"{right}\n{lost.splitlines()[-1]}")
    # A line about another fact says nothing of this one.
    assert LOST in _gist(tmp_path, lost, f"{VALKEY}\nSupersedes: {OTHER} - {WHY}")


@pytest.mark.parametrize("lost", [
    f"{FID[:8]} - we no longer run Redis.", "the Redis decision, we no longer run it.",
    "the Redis decision - gone too", f"{FID[:8]} and ab12cd3 - gone too"])
@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
def test_a_line_about_another_fact_does_not_clear_the_notice(tmp_path, word, lost):
    other = f"{MEMCACHED}\n{word}: {OTHER} - gone too"
    assert LOST in _gist(tmp_path, f"{MEMCACHED}\n{word}: {lost}", "ok", other)
    if FID[:8] in lost:
        same = f"{MEMCACHED}\n{word}: {FID} - gone"
        assert (LOST in _gist(tmp_path, f"{MEMCACHED}\n{word}: {lost}", other, same)
                ) == (" and " in lost)


@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
@pytest.mark.parametrize("first,second", [
    (MEMCACHED, BOLD), (BOLD, MEMCACHED), (MEMCACHED, REWORDED), (REWORDED, VALKEY)])
def test_the_same_words_after_the_id_settle_a_line_under_any_decision(
        tmp_path, word, first, second):
    lost = f"{word}: the Redis decision - too slow"
    right = f"**{word}:** {FID} - the Redis decision - too slow"
    assert LOST in _gist(tmp_path, f"{first}\n{lost}")
    assert LOST not in _gist(tmp_path, f"{first}\n{lost}", f"{second}\n{right}")
    assert LOST not in _gist(tmp_path, f"{first}\n{right}", f"{second}\n{lost}")
    assert LOST not in _gist(tmp_path, f"{first}\n_{lost}_", f"{second}\n{right}")
    # Not the same words under the other marker, nor only the same reason.
    other = "Retracted" if word == "Supersedes" else "Supersedes"
    assert LOST in _gist(tmp_path, f"{first}\n{lost}",
                         f"{second}\n{right.replace(word, other)}")
    assert LOST in _gist(tmp_path, f"{first}\n{lost}", f"{second}\n{word}: {FID} - too slow")


@pytest.mark.parametrize("word", ["Supersedes", "Retracted"])
@pytest.mark.parametrize("again", [
    f"W: {FID[:8]} - {WHY}", f"W: `{FID[:8]}`",
    f"## W:\n- Redis ({FID[:8]})\n- <{FID}> - {WHY}",
    f"W: {FID[:8]} - replaced by ab12cd34, see 6bc2456",
    f"W: {OTHER} - {WHY}, {FID} had the same problem"])
def test_a_summary_does_not_undo_a_recorded_line(tmp_path, word, again):
    """An agent restates its marker lines in the closing message."""
    first = f"{MEMCACHED}\n{word}: {FID} - {WHY}"
    again = again.replace("W:", f"{word}:")
    for texts in ([first, "ok", f"{MEMCACHED}\n{again}"], [f"{first}\n{again}"],
                  [f"{MEMCACHED}\n{again}\n{word}: {FID} - x"]):
        text = _gist(tmp_path, *texts)
        assert LOST not in text and MISSED not in text
    # Nothing recorded before it: still named, except the last, which is a second id.
    assert (MISSED if OTHER in again else LOST) in _gist(
        tmp_path, f"{MEMCACHED}\n{again.replace(f'<{FID}>', OTHER[:9])}")


@pytest.mark.parametrize("line", [
    f"{FID[:8]} - Redis, {OTHER[:8]} - Memcached", f"{FID[:8]} and {OTHER[:8]} - gone",
    f"{FID[:8]} - Redis; `{OTHER[:8]}` (queue) - Memcached"])
def test_each_shortened_id_of_a_line_has_to_be_given(tmp_path, line):
    one, two = f"Retracted: {FID} - gone", f"Retracted: {OTHER} - gone"
    assert LOST in _gist(tmp_path, f"Retracted: {line}", one)
    assert LOST in _gist(tmp_path, f"Retracted: {line}", two)
    assert LOST not in _gist(tmp_path, f"Retracted: {line}", one, two)


def test_the_gist_names_the_first_lines_only(tmp_path):
    texts = [f"Retracted: old choice number {n} " + "and more " * 20 for n in range(9)]
    text = _gist(tmp_path, *texts)
    row, = [line for line in text.splitlines() if LOST in line]
    assert row.startswith("_9 ") and ", ...)" in row and len(row) < 1500


def test_a_user_line_is_not_named(tmp_path):
    """Forward guard: only an assistant message withdraws a fact."""
    path = tmp_path / "s1.jsonl"
    path.write_text(json.dumps({
        "type": "user", "sessionId": "s1", "timestamp": "2026-12-06T10:00:00Z",
        "message": {"role": "user", "content": "Supersedes: the old Redis choice"}}),
        encoding="utf-8")
    assert not getattr(parse_transcript(str(path)).stats, "withdrawals_unread", [])
