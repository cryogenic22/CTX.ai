"""Transcript marker parsing: abbreviations, list and heading prefixes, Supersedes: binding, quoted mentions, time windows, and damaged
transcript rows. Every test is red on 08c84fd unless its docstring says it
is a regression pin or a forward guard."""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import sys

import pytest

from ctxpack.agent import marker_bind, transcript_parser
from ctxpack.agent.capture_config import strip_blocks, DEFAULT_IGNORE_BLOCKS
from ctxpack.agent.checkpoint import (
    _count_transcript_turns,
    run_checkpoint,
    should_checkpoint_on_stop,
)
from ctxpack.agent.transcript_adapters import read_jsonl
from ctxpack.agent.transcript_parser import (
    _BLOCK_START_RE,
    _is_marker_start,
    _join_soft_wraps,
    parse_transcript,
)
from ctxpack.core.factid import fact_id

SID = "markers0-0001"
REDIS = "Decision: use Redis for the cache."
TTL = "Constraint: cache TTL must be 30s."
REDIS_ID = fact_id("DECISION", REDIS)
TTL_ID = fact_id("CONSTRAINT", TTL)


def _user(text):
    return {"type": "user", "sessionId": SID, "message": {"content": text}}


def _said(*texts):
    return {"type": "assistant", "sessionId": SID, "message": {
        "content": [{"type": "text", "text": text} for text in texts]}}


def _write(tmp_path, rows, tail=b""):
    path = tmp_path / "t.jsonl"
    body = "".join(json.dumps(row) + "\n" for row in rows)
    path.write_bytes(body.encode("utf-8") + tail)
    return str(path)


def _facts(parsed, kind):
    key = {"DECISION": "DECISION", "CONSTRAINT": "RULE",
           "FAILED-APPROACH": "NOTE"}[kind]
    out = {}
    for entity in parsed.corpus.entities:
        if entity.name.rsplit("-", 1)[0] == kind:
            fields = {f.key: f.value for f in entity.fields}
            out[fields[key]] = fields
    return out


def _parse(tmp_path, *rows):
    return parse_transcript(_write(tmp_path, rows))


def _markers(tmp_path, text):
    """Every decision and constraint banked from one assistant reply."""
    parsed = _parse(tmp_path, _user("go now"), _said(text))
    return [*_facts(parsed, "DECISION"), *_facts(parsed, "CONSTRAINT")]


# ── abbreviations ──


@pytest.mark.parametrize("line", [
    "Constraint: never call internal APIs (e.g. billing) without a token",
    "Constraint: never call APIs, i.e. Billing, without a token",
    "Decision: use Postgres vs. MySQL, but not for analytics",
    "Decision: cap retries at max. 5 and never retry POST",
    "Decision: keep approx. 10 workers, never more",
    "Constraint: never deploy between 9 a.m. and 5 p.m. without approval",
    "Constraint: never copy logs, dumps, etc. to a laptop without approval",
    "Constraint: never reopen ticket no. 7 without approval",
    "Constraint: never deploy (see sec. 4) without approval",
    "Constraint: never copy logs, etc. (or dumps) to a laptop",
    "Constraint: wait at least 5 min. between deploys",
    "Constraint: never deploy after 5 p.m. on Fridays",
    "Constraint: send max. 5 retries per call",
    "Constraint: never reopen ticket no. 7, even with approval",
])
def test_abbreviation_does_not_cut_a_marker_line(tmp_path, line):
    assert _markers(tmp_path, line) == [line]


def test_abbreviation_does_not_cut_a_user_rule(tmp_path):
    rule = "Never call internal APIs (e.g. billing) without a token."
    assert list(_facts(_parse(tmp_path, _user(rule)), "CONSTRAINT")) == [rule]


@pytest.mark.parametrize("first,second", [
    ("Decision: cache pages, images, etc.", "Decision: use Redis for it."),
    ("Constraint: the retry count stays at the max.", "We chose Redis for it."),
    ("Decision: the answer to sharding is no.", "We chose Redis instead."),
    ("Decision: the answer to sharding is no.", "we chose Redis instead."),
    ("Decision: raise the climax.", "decision: use Redis for the cache."),
    ("Decision: use Redis (it is faster).", "We chose it for latency."),
    ("Decision: cap idle at 5 min.", "`Decision:` We chose Redis for it."),
    ("Decision: cap idle at 5 min.", "3 of us decided to use Redis."),
    ("Decision: cap idle at 5 min.", "3 or fewer of us chose Redis."),
    ("Decision: support png, jpg, etc.", "to be safe we chose Redis."),
    ("Decision: support png, jpg, etc.", "`a.py` shows we chose Redis."),
    ("Decision: support png, jpg, etc.", "we chose Redis for the index."),
    ("Decision: support png, jpg, etc.", "(we chose Redis for the index)"),
    ("Decision: set the effort to max.", "3 tests show we chose Redis."),
    ("Decision: the answer to sharding is no.", "3 of us chose Redis."),
    ("Decision: use Redis (faster than SQL.", "Constraint: never use disk)"),
    ("Decision: compare Redis vs.", "Constraint: never use the disk."),
])
def test_real_sentence_ends_still_split(tmp_path, first, second):
    """Regression pin: these already split, and their fact ids must hold."""
    assert sorted(_markers(tmp_path, f"{first} {second}")) == sorted(
        [first, second])


@pytest.mark.parametrize("second", [
    "don't push to main either.", "never push to main.",
    "and never push to main.", "when unsure, do not push."])
def test_new_rule_after_an_abbreviation_is_its_own_user_rule(tmp_path, second):
    """Regression pin: two user rules, not one."""
    first = "Never write to the temp folder etc."
    parsed = _parse(tmp_path, _user(f"{first} {second}"))
    assert list(_facts(parsed, "CONSTRAINT")) == [first, second]


@pytest.mark.parametrize("line", [
    "Decision: keep the logs, dumps, etc.|never on a laptop",
    "Decision: support png, jpg, etc.|in the viewer",
    "Constraint: allow max.|5 requests in flight",
    "Constraint: never reopen ticket no.|7 must stay closed",
])
def test_ambiguous_abbreviation_is_cut(tmp_path, line):
    """Regression pin, and a known limit: the next words could start a
    sentence, so a statement that may be finished keeps its text."""
    assert _markers(tmp_path, line.replace("|", " ")) == [line.split("|")[0]]


@pytest.mark.parametrize("number", ["2. ", "2) "])
@pytest.mark.parametrize("first", [
    "Decision: the answer to sharding is no.",
    "Decision: set the effort to max."])
def test_next_list_number_is_not_a_quantity(tmp_path, first, number):
    """Regression pin."""
    second = "We chose Redis for the cache."
    assert sorted(_markers(tmp_path, f"{first} {number}{second}")) == [
        first, second]


@pytest.mark.parametrize("line,after", [
    ("Decision: set the effort to max.", "3 files\nchanged, all green"),
    ("Decision: set the effort to max.", "3\nfiles changed, all green"),
    ("Decision: support png, jpg, etc.", "until\nthen the old path stays"),
])
def test_statement_is_not_joined_to_a_wrapped_remark(tmp_path, line, after):
    """Regression pin: a line end after "3 files" is not a sentence end."""
    assert _markers(tmp_path, f"- {line} {after}") == [line]


@pytest.mark.parametrize("after", [
    "", "\n\nTests ran.", "\n- Tests ran.", "\n1) Tests ran.", "\n### Tests",
    "\nRationale: more would hide the fault."])
def test_number_at_the_end_of_a_block_is_kept(tmp_path, after):
    rule = "Constraint: cap retries at max. 5"
    assert _markers(tmp_path, f"- {rule}{after}") == [rule]


def test_statement_inside_a_bracket_is_still_banked(tmp_path):
    """Regression pin: only an aside with no statement of its own is
    joined."""
    inner = "We chose Kafka over Redis for the events."
    text = f"Decision: use Kafka (tests ran. {inner} It is fast) for logs."
    assert inner in _markers(tmp_path, text)


@pytest.mark.parametrize("said_by,first,rest", [
    (_user, "Never call the APIs (e.g.", "billing) without a token, "),
    (_user, "Constraint: never call the APIs (see sec.",
     "4) without a token, "),
    (_said, "Constraint: never call the APIs (see sec.",
     "4) without a token, "),
])
def test_sentence_over_its_cap_is_not_lost(tmp_path, said_by, first, rest):
    """Regression pin, and a known limit: past the cap the sentence is cut
    at the abbreviation."""
    text = f"{first} {rest}" + "whatever the caller says, " * 40 + "ever."
    parsed = _parse(tmp_path, _user("go now"), said_by(text))
    assert list(_facts(parsed, "CONSTRAINT")) == [first]


@pytest.mark.parametrize("rest", [
    "Tests ran.\n- All good) now.", "a" * 900 + ") now."])
def test_unclosed_or_endless_bracket_protects_nothing(tmp_path, rest):
    """Regression pin: a bracket protects a full stop only when it closes
    on its own line and the sentence is within its length cap."""
    text = f"- {REDIS[:-1]} (it is fast. {rest}"
    assert _markers(tmp_path, text) == [f"{REDIS[:-1]} (it is fast."]


# ── wraps ──
#
# How lines are gathered into an item is unchanged. Joining more of them was
# tried, and each version changed the meaning of some rule.


@pytest.mark.parametrize("text,rule", [
    ("Constraint: never deploy to production\nwithout approval",
     "Constraint: never deploy to production without approval"),
    ("- Constraint: never deploy to production\n  without approval",
     "Constraint: never deploy to production without approval"),
    # Known limits: a rule is cut where an unindented line follows a list
    # item or heading, and where a line ends on a full stop, "e.g." too.
    ("- Constraint: never deploy to production\nwithout approval",
     "Constraint: never deploy to production"),
    ("- Constraint: never copy logs, dumps,\nkeys or tokens",
     "Constraint: never copy logs, dumps,"),
    ("- Constraint: never deploy unless\nOps approves",
     "Constraint: never deploy unless"),
    ("Constraint: never call internal APIs (e.g.\nbilling) without a token",
     "Constraint: never call internal APIs (e.g."),
    ("- Constraint: never call internal APIs (e.g.\n  billing) with a token",
     "Constraint: never call internal APIs (e.g."),
    ("Constraint: never copy logs, etc.\nto a laptop",
     "Constraint: never copy logs, etc."),
])
def test_wrapped_marker_is_gathered_as_before(tmp_path, text, rule):
    """Regression pin, by fact id."""
    parsed = _parse(tmp_path, _user("go now"), _said(text))
    assert {value: fields["FACT-ID"] for value, fields in
            _facts(parsed, "CONSTRAINT").items()} == {
        rule: fact_id("CONSTRAINT", rule)}


@pytest.mark.parametrize("head", ["1) ", "### "])
def test_new_prefixes_are_cut_at_the_same_wrap(tmp_path, head):
    """Known limit: the same as for a bullet or "1."."""
    assert _markers(tmp_path, f"{head}Constraint: never deploy to production\n"
                              "without approval") == [
        "Constraint: never deploy to production"]


def test_user_ban_wrapped_after_an_item_keeps_its_condition(tmp_path):
    """Regression pin: the unindented lines are one paragraph of their own."""
    parsed = _parse(tmp_path, _user(
        "- Constraint: keep the nightly backups for ninety days and\n"
        "never delete a customer workspace from the production\n"
        "database unless the owner has confirmed it in writing."))
    rule = ("never delete a customer workspace from the production database "
            "unless the owner has confirmed it in writing.")
    assert _facts(parsed, "CONSTRAINT")[rule]["FACT-ID"] == fact_id(
        "CONSTRAINT", rule)


@pytest.mark.parametrize("text,joined", [
    ("- Decision: use Redis\nand Lua\n  not Memcached\nand more",
     "- Decision: use Redis\nand Lua not Memcached and more"),
    ("### Decision: use Redis\n  and Lua\nand more",
     "### Decision: use Redis\nand Lua and more"),
    ("1) Decision: use Redis,\nand Lua", "1) Decision: use Redis,\nand Lua"),
    ("1) Decision: use Redis,\n   and Lua", "1) Decision: use Redis, and Lua"),
    ("we agreed\n1) Decision: use Redis\n### Decision: use Lua",
     "we agreed\n1) Decision: use Redis\n### Decision: use Lua"),
])
def test_line_joining_is_unchanged(text, joined):
    """Regression pin."""
    assert _join_soft_wraps(text) == joined


@pytest.mark.parametrize("marker", [
    "Decision:", "**Constraint:**", "Supersedes:", "Rationale:", "Rejected:",
    "Retracted:"])
@pytest.mark.parametrize("prefix", [
    "1) ", "### ", "- ### ", "### 1) ", "* 2) ", "-### ", "-1) ", "1)", "###"])
def test_new_prefixes_do_not_change_line_joining(prefix, marker):
    """Forward guard: the joiner breaks at a block start or a marker, so a
    new marker form must already be a block start."""
    line = f"{prefix}{marker} use Redis"
    assert not _is_marker_start(line) or _BLOCK_START_RE.match(line)


@pytest.mark.parametrize("head", ["- ", "### ", "1) "])
def test_new_line_after_a_marker_item_is_not_absorbed(tmp_path, head):
    """An item or heading ends where the next line starts a sentence of its
    own. The bullet case is a regression pin (its fact id must hold)."""
    assert _markers(tmp_path, f"{head}{REDIS[:-1]}\nTests are running.") == [
        REDIS[:-1]]


@pytest.mark.parametrize("line", [
    "not done yet: the docs and the migration.",
    "never mind the old runbook",
    "`make test` passes with 40 green.",
    "3 files changed, nothing deleted",
    "we measured latency on every shard",
    "after that I ran the tests",
    "until then the old path stays",
    "to do: the docs",
    "but: the docs are missing",
])
def test_unrelated_line_after_a_marker_item_is_not_absorbed(tmp_path, line):
    """Regression pin: the item was complete, so its fact id must hold."""
    assert _markers(tmp_path, f"- {REDIS[:-1]}\n{line}") == [REDIS[:-1]]


@pytest.mark.parametrize("item,line", [
    ("Constraint: only deploy to cluster A", "Never mind the old runbook."),
    ("Decision: go with option A", "No other files changed."),
    ("Decision: go with option a", "No other files changed."),
    ("Decision: join the filters with AND", "Tests pass: 40 green."),
    ("Decision: keep the file it was loaded from", "Tests pass: 40 green."),
    ("Decision: keep the file it was loaded from", "nothing else changed"),
    ("Constraint: keep the host we deploy to", "Tests pass: 40 green."),
    ("Decision: keep the tool we started with", "Tests pass: 40 green."),
    ("Decision: drop the flag we can do without", "Tests pass: 40 green."),
    ("Decision: name the branch what-if", "Tests pass: 40 green."),
    ("Decision: log who deployed and when", "Tests pass: 40 green."),
    ("Decision: leave the feature flag on",
     "3 files changed, nothing deleted."),
    ("Decision: leave the feature flag on", "`make test` passes."),
    ("Constraint: keep telemetry on", "nothing else changed"),
    ("Constraint: only drain the shards we take writes in", "(done)"),
    ("Decision: support png, jpg, etc.", "we measured latency too"),
    ("Decision: set the retry effort to max.", "3 files changed"),
])
@pytest.mark.parametrize("head", ["- ", "1. ", "### "])
def test_complete_item_does_not_take_the_next_line(tmp_path, head, item, line):
    """The item is complete, so its fact id must hold. The bullet and "1."
    cases are regression pins."""
    parsed = _parse(tmp_path, _user("go now"), _said(f"{head}{item}\n{line}"))
    kind = item.split(":")[0].upper()
    assert {rule: fields["FACT-ID"]
            for rule, fields in _facts(parsed, kind).items()} == {
        item: fact_id(kind, item)}


def test_statement_ending_on_no_is_complete(tmp_path):
    """Regression pin."""
    done = "Decision: the answer to sharding is no"
    assert _markers(tmp_path, f"- {done}\nTests are running.") == [done]


@pytest.mark.parametrize("tail", [
    "and we measured latency, " + "shard by shard, " * 60,
    "and we measured it,\n" + "shard by shard,\n" * 60,
    "because the rota is empty\n  " + "shard by shard, " * 60,
    "because the rota is empty\n" + "  shard by shard\n" * 60,
])
def test_long_text_after_an_item_leaves_it_alone(tmp_path, tail):
    """Regression pin: neither lost nor banked with a cut tail."""
    assert _markers(tmp_path, f"- {REDIS[:-1]}\n{tail}") == [REDIS[:-1]]


# Lines that break mid-sentence, as text wrapped at a column does.
FILLER = " The restore path" + "\n  takes most of a day. The restore path" * 40


@pytest.mark.parametrize("first,rest", [
    ("never delete a workspace", "unless the owner has confirmed it."),
    ("never push without a green build", "and a second reviewer."),
    ("page when lag passes 30 seconds or the", "disk fills up."),
    ("never copy logs, dumps,", "keys or tokens."),
])
@pytest.mark.parametrize("head", ["- ", "1. ", "- **"])
@pytest.mark.parametrize("filler", [0, 500, 1500])
def test_indented_wrap_joins_whatever_the_item_length(
        tmp_path, head, first, rest, filler):
    """Regression pin: the 08c84fd text and fact id. The length cap is for
    the marker's sentence, not for the item."""
    label = "Constraint:**" if head == "- **" else "Constraint:"
    text = f"{head}{label} {first}\n  {rest}{FILLER[:filler]}"
    rule = f"{head[2:] if '*' in head else ''}{label} {first} {rest}"
    parsed = _parse(tmp_path, _user("go now"), _said(text))
    assert {value: fields["FACT-ID"] for value, fields in
            _facts(parsed, "CONSTRAINT").items()} == {
        rule: fact_id("CONSTRAINT", rule)}


@pytest.mark.parametrize("wrap", ["unless the owner agrees", "and the"])
def test_overlong_indented_sentence_banks_no_fragment(tmp_path, wrap):
    """Regression pin: nothing is banked, rather than a blanket ban."""
    text = (f"- Constraint: never delete a workspace\n  {wrap}\n"
            + "  and the window has passed\n" * 40)
    assert _markers(tmp_path, text) == []


# ── prefixes ──


@pytest.mark.parametrize("prefix", ["1) ", "### ", "- ### ", "### 1) ", "12) "])
def test_numbered_and_heading_markers_bank_the_plain_fact(tmp_path, prefix):
    parsed = _parse(tmp_path, _user("go now"),
                    _said(f"{prefix}{REDIS}\n\n{prefix}{TTL}\n\n"
                          f"{prefix}Rejected: Memcached, it lost data."))
    decision = _facts(parsed, "DECISION")[REDIS]
    assert (decision["FACT-ID"], decision["BASIS"]) == (
        REDIS_ID, "marker_stated")
    assert _facts(parsed, "CONSTRAINT")[TTL]["FACT-ID"] == TTL_ID
    assert list(_facts(parsed, "FAILED-APPROACH")) == [
        "Rejected: Memcached, it lost data."]


def test_quoted_and_plain_headings_mint_no_marker(tmp_path):
    """Forward guard: a blockquote stays quoted behind either new prefix,
    and a heading without a marker keeps its hashes (and fact id)."""
    assert _markers(tmp_path, f"> ### {REDIS}\n\n> 1) {TTL}\n\n"
                              "### `Decision:` lines are explained here\n\n"
                              "### We chose Kafka for events") == [
        "### We chose Kafka for events"]


@pytest.mark.parametrize("line", [
    "## Scope: M3", "1) Scope: M3", "## Paths: src/**", "1) Paths: src/**"])
def test_section_heading_does_not_narrow_an_earlier_decision(tmp_path, line):
    """Regression pin: a rule written without a limit is banked without one."""
    parsed = _parse(tmp_path, _user("go now"),
                    _said(f"{REDIS}\n\n{line}\nstuff here"))
    fields = _facts(parsed, "DECISION")[REDIS]
    assert "SCOPE" not in fields and "PATHS" not in fields


@pytest.mark.parametrize("line,key,value", [
    ("- Scope: M3", "SCOPE", "3"), ("Paths: src/**", "PATHS", "src/**")])
def test_scope_line_still_limits_its_decision(tmp_path, line, key, value):
    """Regression pin."""
    parsed = _parse(tmp_path, _user("go now"), _said(f"{REDIS}\n\n{line}"))
    assert _facts(parsed, "DECISION")[REDIS][key] == value


# The prefix as first written: its two parts can both take "- ", so it names
# the same lines at a quadratic cost.
_PLAIN_PREFIX = r"(?:(?:[-*•]|\d{1,3}[.)]|\#{1,6})\s+)*(?:[-*•]\s*)*"


def _prefixed_patterns():
    found = {name: value for module in (marker_bind, transcript_parser)
             for name, value in vars(module).items()
             if isinstance(value, re.Pattern)
             and marker_bind.MARKER_PREFIX in value.pattern}
    assert len(found) == 7, sorted(found)
    return found


def test_prefix_accepts_the_same_lines_as_the_plain_form():
    """Regression pin: every marker pattern matches the same generated
    lines, over the same span, as with the plain prefix."""
    pairs = [(new, re.compile(new.pattern.replace(
        marker_bind.MARKER_PREFIX, _PLAIN_PREFIX), new.flags))
        for new in _prefixed_patterns().values()]
    parts = ["-", "*", "**", "•", "_", "#", "######", "#######", "1.", "123)",
             "1234.",
             " ", "\t", "\u00a0", ">", "x"]
    words = ["Decision: a", "**Constraint:** b", "Rationale: c",
             "Supersedes: d", "Retracted: e", "Rejected: f",
             "ctx-incident: g", "__Decision__ : h"]
    matched = 0
    for length in range(5):
        for prefix in itertools.product(parts, repeat=length):
            word = words[sum(map(parts.index, prefix)) % len(words)]
            line = "".join(prefix) + word
            for new, plain in pairs:
                a, b = new.match(line), plain.match(line)
                assert (a and (a.regs, a.groups())) == (
                    b and (b.regs, b.groups())), line
                matched += a is not None
    assert matched > 1000


def test_marker_matching_is_linear_in_the_line():
    """Red on the plain prefix, where each of the first three lines costs
    minutes. The limit is on the child's own processor time, some 20 times
    what it needs, so other work on the machine does not count. The wall
    timeout is only for systems without that limit."""
    child = """
import re, sys
try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
except ImportError:
    pass
from tests.test_marker_parsing import _prefixed_patterns
for unit in ("- ", "-   ", "- * ", "1) ", "# ", "-", "- 1) "):
    line = (unit * 100_000)[:100_000]
    for pattern in _prefixed_patterns().values():
        assert pattern.match(line) is None
print("done")
"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    result = subprocess.run([sys.executable, "-B", "-c", child], cwd=root,
                            capture_output=True, text=True, timeout=300)
    assert result.stdout.strip() == "done", (result.returncode, result.stderr)


# ── Supersedes: ──


def _override(tmp_path, *texts):
    return _parse(tmp_path, _user("go now"), _said(f"{REDIS}\n{TTL}"),
                  _said(*texts))


def _targets(parsed):
    return {text: fields["SUPERSEDES-FACT-ID"]
            for kind in ("DECISION", "CONSTRAINT")
            for text, fields in _facts(parsed, kind).items()
            if "SUPERSEDES-FACT-ID" in fields}


def test_supersedes_binds_to_the_constraint_it_follows(tmp_path):
    new = "Constraint: cache TTL must be 60s."
    parsed = _override(tmp_path, "Decision: use Memcached for the queue.\n"
                                 f"{new}\nSupersedes: {TTL_ID} — new ttl")
    assert _targets(parsed) == {new: TTL_ID}


def test_constraint_override_reaches_the_ledger_and_gist(tmp_path):
    path = _write(tmp_path, [
        _user("go now"), _said(TTL),
        _said("Constraint: cache TTL must be 60s.\n"
              f"Supersedes: {TTL_ID} — new ttl")])
    result = run_checkpoint(path, str(tmp_path / "led"))
    events = (tmp_path / "led" / "events.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in events.splitlines()]
    assert [r["fact_id"] for r in rows if r["event"] == "fact_superseded"] == [
        TTL_ID]
    with open(result.gist_path, encoding="utf-8") as f:
        rules = f.read().split("## Constraints")[1].split("##")[0]
    assert "60s" in rules and "30s" not in rules


@pytest.mark.parametrize("repeat", [8, 40])
def test_long_supersedes_reason_keeps_the_edge(tmp_path, repeat):
    new = "Decision: use Memcached for the cache."
    parsed = _override(tmp_path, f"{new}\nSupersedes: {REDIS_ID} — "
                       + "the benchmark showed lower tail latency, " * repeat)
    assert _targets(parsed) == {new: REDIS_ID}


def test_unmarked_decision_does_not_take_the_edge(tmp_path):
    new = "Decision: use Memcached for the cache."
    parsed = _override(tmp_path, f"{new} We switched to it for latency.\n"
                                 f"Supersedes: {REDIS_ID} — faster")
    assert _targets(parsed) == {new: REDIS_ID}


def test_dropped_supersedes_is_counted_and_shown(tmp_path):
    new = "Decision: use Memcached for the cache."
    path = _write(tmp_path, [
        _user("go now"), _said(f"{REDIS}\n{TTL}"),
        _said(f"{new}\nSupersedes: {REDIS_ID}\n"
              f"Supersedes: {TTL_ID} — new ttl"),
        # another text block: nothing in it to bind to
        _said("Decision: use Kafka for the queue.",
              f"Supersedes: {TTL_ID} — new ttl")])
    parsed = parse_transcript(path)
    assert _targets(parsed) == {new: REDIS_ID}
    # the second target's reason must not be filed under the first
    assert "SUPERSEDES-REASON" not in _facts(parsed, "DECISION")[new]
    assert parsed.stats.to_dict()["supersedes_dropped"] == [TTL_ID]
    result = run_checkpoint(path, str(tmp_path / "led"))
    with open(result.gist_path, encoding="utf-8") as f:
        assert (f"_1 `Supersedes:` target(s) NOT recorded ({TTL_ID})"
                in f.read())


@pytest.mark.parametrize("dropped,restated", [
    (REDIS_ID, REDIS_ID),
    (REDIS_ID, REDIS_ID + "0" * 48),
    (REDIS_ID + "0" * 48, REDIS_ID),
])
def test_restated_supersedes_clears_the_notice(tmp_path, dropped, restated):
    """In either id width."""
    new = "Decision: use Kafka for the queue."
    path = _write(tmp_path, [
        _user("go now"), _said(f"{REDIS}\n{TTL}"),
        _said(f"Supersedes: {dropped} — orphan"),
        _said(f"Supersedes: {TTL_ID} — orphan"),
        _said(f"{new}\nSupersedes: {restated} — restated")])
    parsed = parse_transcript(path)
    assert _targets(parsed) == {new: restated}
    assert parsed.stats.to_dict()["supersedes_dropped"] == [TTL_ID]


@pytest.mark.parametrize("repeat", [8, 40])
def test_long_user_supersedes_is_not_banked_as_a_rule(tmp_path, repeat):
    """Regression pin: cut, it would lose "except on Mondays"."""
    parsed = _parse(tmp_path, _user(
        f"Supersedes: {TTL_ID} — you must never do the long thing, "
        + "for the reasons we discussed, " * repeat + "except on Mondays."))
    assert _facts(parsed, "CONSTRAINT") == {}


@pytest.mark.parametrize("quoted", [
    "```\nSupersedes: {id} — old\n```",
    "- ```\n  Supersedes: {id} — old\n  ```",
    "`Supersedes: {id} — old`",
    "> Supersedes: {id} — old",
    "This does not say Supersedes: {id} — old",
])
def test_quoted_or_negated_supersedes_is_ignored(tmp_path, quoted):
    """Forward guard: only a statement makes an edge or counts as dropped."""
    parsed = _override(tmp_path, "Constraint: cache TTL must be 60s.\n"
                                 + quoted.format(id=TTL_ID))
    assert _targets(parsed) == {}
    assert "supersedes_dropped" not in parsed.stats.to_dict()


# ── quoted mentions and list fences ──


@pytest.mark.parametrize("before", [
    "I updated the `# Session memory` heading in the README.",
    "The # Project memory heading moved.",
    "The parser strips `<task-notification>` blocks.",
    "Run this:\n\n- ```bash\n  make\n  ```",
    "Run this:\n\n1. ~~~\n   make\n   ~~~",
    "The `# Session memory (session s1, 4 turns)` header is fine.",
])
def test_mention_or_list_fence_does_not_eat_the_reply(tmp_path, before):
    assert _markers(tmp_path, f"{before}\n\n{REDIS}") == [REDIS]


@pytest.mark.parametrize("quoted", [
    "- ```bash\n  {line}\n  ```",
    "- ```\n{line}\n- ```\n{line}",
    "# Session memory (session s1, 4 turns)\n{line}",
    "Pasted:\n  # Project memory\n{line}",
    "> # Session memory (session s1, 4 turns)\n\n{line}",
    "<task-notification>\n{line}\n</task-notification>",
    "- ```\ncode:\n\n{line}\n```",
    "- ```\n  code\n\n  {line}\n  ```",
    "- ```\n  code\n\n```\n```\n{line}\n```",
    "- ```\n  code\n\n  more\n{line}\n  ```",
    "- ```\n  code\n\n  ```\n- ```\n{line}\n  ```",
    "```\n  code\n\n{line}\n```",
    "The `old` gist: # Session memory (session s1, 4 turns) `x`\n- {line}",
    "Old gist: # Session memory (session s1, 4 turns)\n- {line}",
    "Old gist: # Project memory (1 earlier session, oldest first)\n- {line}",
    "- # Session memory\n- {line}",
    "Mind the ` key: # Session memory (session s1, 4 turns)\n- {line}",
])
def test_quoted_material_still_banks_nothing(tmp_path, quoted):
    """Most list fences are red on the parent; the rest are forward guards:
    the narrower rules keep real quotations out."""
    text = quoted.format(line=REDIS)
    assert _markers(tmp_path, text) == []


@pytest.mark.parametrize("mark", ["```", "~~~"])
def test_bare_fence_mark_on_an_item_hides_the_next_lines(tmp_path, mark):
    """Known limit, in docs/session-memory-onboarding.md: the mark opens a
    fence, as in Markdown. Closing it, ending the item or putting a word before
    the mark (forward guards) keeps what follows."""
    item = f"- {mark} approx value\n"
    assert _markers(tmp_path, f"{item}{REDIS}\n- {REDIS}") == []
    for text in (f"{item}  {mark}\n{REDIS}", f"{item}\n{REDIS}",
                 f"- the {mark} mark\n{REDIS}"):
        assert _markers(tmp_path, text) == [REDIS], text


@pytest.mark.parametrize("before", [
    "- ```bash\n  make\n", "- ``` is the marker we strip\n",
    "- ```bash\n  make\n\n- ```bash\n  make\n  ```\n",
])
def test_list_fence_ends_with_its_item(tmp_path, before):
    """Regression pin, except the last case, which is red on the parent."""
    assert _markers(tmp_path, f"{before}\n{REDIS}") == [REDIS]


@pytest.mark.parametrize("before", [
    "Continue from this gist: ", "- ", "**", "`old` ", "Pasted:\n",
    "Read `# Session memory` first: ",
])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_pasted_gist_banks_nothing(tmp_path, before, role):
    """Regression pin, on gists this code wrote."""
    old = _write(tmp_path, [_user("Never deploy on Fridays."), _said(TTL)])
    result = run_checkpoint(old, str(tmp_path / "led"))
    with open(result.gist_path, encoding="utf-8") as f:
        gist = f.read()
    assert "Never deploy on Fridays." in gist and "30s" in gist
    pasted = before + gist
    rows = ([_user(pasted)] if role == "user" else
            [_user("go now"), _said(pasted)])
    parsed = parse_transcript(_write(tmp_path, rows))
    assert _facts(parsed, "CONSTRAINT") == {}
    assert _facts(parsed, "DECISION") == {}


def test_bare_gist_heading_in_a_user_turn_still_fails_closed(tmp_path):
    """Regression pin: a hand-trimmed paste has no generated header."""
    parsed = _parse(tmp_path, _user(
        "Use this: # Session memory\n- Never deploy on Fridays."))
    assert _facts(parsed, "CONSTRAINT") == {}


def test_unclosed_notification_in_a_user_turn_still_fails_closed(tmp_path):
    """Regression pin: user-role behaviour is unchanged."""
    parsed = _parse(tmp_path, _user("<task-notification>\nNever deploy it."))
    assert parsed.corpus.entities == []


def test_configured_delimiters_still_match_anywhere():
    """Forward guard: only the two gist headings can be a mention."""
    assert strip_blocks("see CTX BRIEFING: old", DEFAULT_IGNORE_BLOCKS,
                        keep_mentions=True) == ("see ", True)
    assert strip_blocks("a # Notes b", (("# Notes", ""),),
                        keep_mentions=True) == ("a ", True)


# ── time windows ──


@pytest.mark.parametrize("rule", [
    "Never deploy between 09:00 and 17:00 UTC.",
    "- Don't run backups from 9:00 to 17:30.",
    "Deploys must never run from 9:00 a.m. to 5:00 p.m. on Fridays.",
    "Never deploy at 9:00 a.m. to 10:00 or 11:00 on Fridays.",
])
def test_user_rule_with_a_time_window_is_banked(tmp_path, rule):
    assert list(_facts(_parse(tmp_path, _user(rule)), "CONSTRAINT")) == [
        rule.removeprefix("- ")]


@pytest.mark.parametrize("noise", [
    "0:12 and then you never touch the dial 0:15 until it stops",
    "Never touch 0:12 the dial 0:15 until it 0:19 stops",
])
def test_timestamped_prose_is_still_noise(tmp_path, noise):
    """Regression pin: transcript-style prose banks no rule."""
    assert _facts(_parse(tmp_path, _user(noise)), "CONSTRAINT") == {}


# ── damaged rows ──

LATER = "Constraint: never delete the audit table."


@pytest.mark.parametrize("bad", [
    json.dumps(_said("Decision: ship the emoji \ud83d thing today")).encode(),
    json.dumps({"type": "user", "sessionId": SID, "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": "fail \ud83d"},
    ]}}).encode(),
    b'{"type":"user","message":{"content":"caf\xc3 please"}}',
    b'{"type":"assistant","message":"x"}',
    b'{"type":"assistant","message":{"content":[{"type":"text","text":null}]}}',
    b'{"type":"assistant","message":{"content":[{"type":"tool_use",'
    b'"name":"Bash","input":"ls"}]}}',
    b'{"type":"assistant","message":{"content":[{"type":"tool_use",'
    b'"name":"TodoWrite","input":{"todos":["x"]}}]}}',
    b"null", b"[1]", b"12",
    b'{"n":' + b"9" * 5000 + b"}\n{broken",
])
def test_damaged_row_does_not_lose_the_session(tmp_path, bad):
    path = _write(tmp_path, [_user("please do the work now"), _said(REDIS)],
                  bad + b"\n" + json.dumps(_said(LATER)).encode() + b"\n")
    ledger = str(tmp_path / "led")
    assert should_checkpoint_on_stop(path, ledger, SID)
    run_checkpoint(path, ledger)
    parsed = parse_transcript(path)
    assert LATER in _facts(parsed, "CONSTRAINT")
    assert parsed.stats.to_dict()["damaged_lines"] >= 1
    # the parse and the stop debounce agree on which rows are turns
    assert _count_transcript_turns(path) == parsed.last_turn


def _nested(depth):
    return b'{"n":' + b"[" * depth + b"]" * depth + b"}"


def test_deeply_nested_row_is_skipped(tmp_path):
    path = _write(tmp_path, [_user("go now")],
                  _nested(200_000) + b"\n" + json.dumps(_said(LATER)).encode())
    parsed = parse_transcript(path)
    assert LATER in _facts(parsed, "CONSTRAINT")
    assert parsed.stats.damaged_lines == 1


def test_damaged_sidechain_row_does_not_lose_the_session(tmp_path):
    parsed = _parse(
        tmp_path, _user("go now"), _said(LATER),
        {"type": "assistant", "isSidechain": True, "message": "x"},
        {"type": "assistant", "isSidechain": True, "message": {"content": [
            {"type": "text", "text": "Verdict: APPROVE the parser change."}]}})
    assert LATER in _facts(parsed, "CONSTRAINT")
    assert parsed.stats.findings == 1 and parsed.stats.damaged_lines == 1


@pytest.mark.parametrize("arguments", [
    '{"command": "echo \\ud83d", "description": "say \\ud83d"}',
    '{"n": ' + "9" * 5000 + "}",
    _nested(200_000).decode(),
])
def test_damaged_codex_arguments_do_not_lose_the_session(tmp_path, arguments):
    def item(**payload):
        return {"type": "response_item", "payload": payload}
    path = _write(tmp_path, [
        {"type": "session_meta", "payload": {"id": SID}},
        item(type="function_call", name="Bash", arguments=arguments),
        item(type="message", role="assistant",
             content=[{"type": "output_text", "text": LATER}])])
    result = run_checkpoint(path, str(tmp_path / "led"))
    with open(result.gist_path, encoding="utf-8") as f:
        assert LATER in f.read()


def test_damaged_session_start_context_does_not_lose_the_session(tmp_path):
    stdout = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", '
              '"additionalContext": "gist \\ud83d"}}')
    parsed = _parse(
        tmp_path, _user("go now"), _said(LATER),
        {"type": "attachment", "timestamp": "2026-01-01T00:00:00Z",
         "sessionId": SID, "attachment": {
             "type": "hook_success", "hookEvent": "SessionStart",
             "stdout": stdout}})
    assert LATER in _facts(parsed, "CONSTRAINT")
    assert len(parsed.session_start_records) == 1


def test_undamaged_transcript_reports_no_damage(tmp_path):
    """Absent means none seen. An escaped emoji, a literal
    replacement character and a half-written last line are not damage."""
    rows = [_user("ship \U0001f680 and \ufffd now"), _said(REDIS)]
    path = _write(tmp_path, rows, b'{"type":"user","message":{"cont\xc3')
    stats = parse_transcript(path).stats.to_dict()
    assert "damaged_lines" not in stats and "supersedes_dropped" not in stats
    assert read_jsonl(path) == rows
