"""What a checkpoint does while it holds the ledger lock.

Trimming a gist renders it once and gives the bytes that rendering it again
for every dropped fact gave; a parse older than the journal is read again;
and a checkpoint that cannot get the lock says so in hook-failures.jsonl.

Tests are red on ea7bad3 unless their docstring says regression pin or
forward guard. None of them measures time: they count renders, characters
and parses.
"""

from __future__ import annotations

import io
import json
import random
import re
import sys
import types

import pytest

import ctxpack.agent.checkpoint as cp
from ctxpack.agent import filelock
from ctxpack.agent.hook_failures import (
    HOOK_FAILURES, read_hook_failures, record_hook_failure,
)
from ctxpack.agent.transcript_parser import ParsedTranscript
from ctxpack.cli.main import main
from ctxpack.core import tokens
from ctxpack.core.packer.ir import IRCorpus, IREntity, IRField, IRSource

NO_LIMIT = 10 ** 9
RANKS = [-1.5, 0.0, 0.5, 1.0, 1.8, 2.4]
DAY = "2026-12-05"


# The trimming loops of ea7bad3, kept as the oracle, with the rule that came
# after them: an unmarked row goes before every binding row. The loop asks for
# the lowest binding rank among the rows still there each time it drops one.
# ``header`` is what build_gist and build_project_gist put before the first
# section.

BINDING = ("CONSTRAINT", "DECISION")
UNMARKED_HEADING = f"\n## {cp.UNMARKED_TITLE}\n"


def _old_evict_key(row_rank, unmarked, binding):
    if not unmarked:
        return row_rank, 1
    return min([row_rank, *binding]), 0


def _old_of_kind(ents, unmarked_ids, prefix):
    unmarked = [e for e in ents
                if cp._field_value(e, "FACT-ID").lower() in unmarked_ids]
    if prefix == "UNMARKED":
        return [e for e in unmarked if e.name.startswith("CONSTRAINT")]
    names = {e.name for e in unmarked}
    return [e for e in ents if e.name.startswith(prefix) and e.name not in names]


def _old_tail(lines, budget):
    lines = list(lines)
    text = "\n".join(lines)
    while cp._count_bpe(text) > budget and len(lines) > 4:
        lines.pop()
        text = "\n".join(lines)
    return text


def _old_session(header, ents, unmarked_ids, ranks, budget):
    if not ranks:
        lines = list(header)
        for prefix, title, primary_key in cp._GIST_KINDS:
            matched = _old_of_kind(ents, unmarked_ids, prefix)
            if not matched:
                continue
            matched.sort(key=lambda e: e.sources[0].turn if e.sources else 0)
            capped_note = ""
            if prefix == "LITERAL" and len(matched) > cp._GIST_LITERAL_CAP:
                capped_note = (f" (showing {cp._GIST_LITERAL_CAP} most-recent"
                               f" of {len(matched)} — full set in the ledger)")
                matched = matched[-cp._GIST_LITERAL_CAP:]
            lines.append("")
            lines.append(f"## {title}{capped_note}")
            for e in matched:
                lines.append(cp._entity_line(prefix, e, primary_key))
        return _old_tail(lines, budget)

    sections = []
    for prefix, title, primary_key in cp._GIST_KINDS:
        matched = _old_of_kind(ents, unmarked_ids, prefix)
        if not matched:
            continue
        matched.sort(key=lambda e: e.sources[0].turn if e.sources else 0)
        total = len(matched)
        if prefix == "LITERAL" and total > cp._GIST_LITERAL_CAP:
            keep = sorted(
                matched,
                key=lambda e: (-cp._entity_rank(e, ranks),
                               -(e.sources[0].turn if e.sources else 0),
                               e.name))[:cp._GIST_LITERAL_CAP]
            keep_ids = {id(e) for e in keep}
            matched = [e for e in matched if id(e) in keep_ids]
        sections.append((prefix, title, primary_key, matched, total))

    def _render():
        lines = list(header)
        for prefix, title, primary_key, matched, total in sections:
            if not matched:
                continue
            note = ""
            if prefix == "LITERAL" and len(matched) < total:
                note = (f" (showing {len(matched)} highest-rank of {total} "
                        f"— full set in the ledger)")
            lines.append("")
            lines.append(f"## {title}{note}")
            for e in matched:
                lines.append(cp._entity_line(prefix, e, primary_key))
        return "\n".join(lines), lines

    text, lines = _render()
    while cp._count_bpe(text) > budget and len(lines) > 4:
        candidates = [(e, matched, prefix)
                      for prefix, _, _, matched, _ in sections
                      for e in matched]
        if not candidates:
            break
        binding = [cp._entity_rank(e, ranks) for e, _, prefix in candidates
                   if prefix in BINDING]
        victim, owner, _ = min(
            candidates,
            key=lambda pair: (_old_evict_key(cp._entity_rank(pair[0], ranks),
                                             pair[2] == "UNMARKED", binding),
                              pair[0].sources[0].turn
                              if pair[0].sources else 0,
                              pair[0].name))
        owner.remove(victim)
        text, lines = _render()
    return text


def _old_project(header, rows, ranks, budget):
    rows = {kind: list(found) for kind, found in rows.items()}

    def _render():
        lines = list(header)
        for kind, title in cp._PROJECT_KINDS:
            if not rows[kind]:
                continue
            lines.append("")
            lines.append(f"## {title}")
            for sid, turn, text, _score, fid in rows[kind]:
                tail = (f" (s:{sid}#turn{turn}, fact {fid})" if fid
                        else f" (s:{sid}#turn{turn})")
                lines.append(f"- {text}{tail}")
        return "\n".join(lines), lines

    text_out, lines = _render()
    if not ranks:
        return _old_tail(lines, budget)
    while cp._count_bpe(text_out) > budget and len(lines) > 4:
        candidates = [(row, kind) for kind, _ in cp._PROJECT_KINDS
                      for row in rows[kind]]
        if not candidates:
            break
        binding = [row[3] for row, kind in candidates if kind in BINDING]
        victim, kind = min(candidates,
                           key=lambda pair: (_old_evict_key(
                                                 pair[0][3],
                                                 pair[1] == "UNMARKED",
                                                 binding),
                                             pair[0][1],
                                             pair[0][0], pair[0][2]))
        rows[kind].remove(victim)
        text_out, lines = _render()
    return text_out


@pytest.fixture(params=["no tokenizer", "odd tokenizer"])
def tokenizer(request, monkeypatch):
    """tiktoken missing, or present with a count that is not monotonic."""
    module = None
    if request.param == "odd tokenizer":
        module = types.ModuleType("tiktoken")
        encoding = types.SimpleNamespace(
            encode=lambda text, **_: [0] * (len(text) % 97))
        module.get_encoding = lambda _name: encoding
        module.encoding_for_model = lambda _name: encoding
    monkeypatch.setitem(sys.modules, "tiktoken", module)


def _budgets(rng, full):
    size = cp._count_bpe(full)
    return [0, size, size - 1, size - 2, size // 2,
            *(rng.randrange(size) for _ in range(5))]


def _parsed(rng):
    """A generated session: ties, clones, stray CRs, more than 40 ids, and
    marked and unmarked rows with equal, zero and negative ranks."""
    ents, fids = [], []
    # No entity has the kind UNMARKED: the basis and the text decide.
    kinds = [kind for kind in cp._GIST_KINDS if kind[0] != "UNMARKED"]
    kinds = rng.sample(kinds, rng.randint(0, len(kinds)))
    for prefix, _title, key in kinds:
        many = rng.choice([1, 2, 5, 12]) if prefix != "LITERAL" else (
            rng.choice([1, 39, 40, 41, 60]))
        for i in range(many):
            fid = f"{len(ents):012x}"
            text = " ".join(rng.choices(
                ["never", "paper", "caf\u00e9", "a\rb", "c\r\nd", "\r", "tray"],
                k=rng.randint(1, 9)))
            fields = [IRField(key=key, value=text)]
            if rng.random() < 0.8:
                fields.append(IRField(key="FACT-ID", value=fid))
                fids.append(fid)
            if prefix in BINDING:
                basis = rng.choice(["", "marker_stated", "user_imperative", "inferred"])
                if basis:
                    fields.append(IRField(key="BASIS", value=basis))
            if prefix == "DECISION" and fids and rng.random() < 0.3:
                # Its text goes into the header, here with a CR at the end.
                fields[0].value = "Decision: use tray two.\r"
                fields.append(IRField(
                    key="SUPERSEDES-FACT-ID", value=rng.choice(fids)))
            if prefix == "FILE":
                fields.append(IRField(key="EDITS", value="3"))
            sources = [IRSource(file="t", turn=rng.randint(1, 6))]
            ents.append(IREntity(
                name=f"{prefix}-{rng.randint(1, 9):04d}", fields=fields,
                sources=sources if rng.random() < 0.9 else []))
            if rng.random() < 0.1:
                ents.append(ents[-1])
    ranks = {fid: rng.choice(RANKS) for fid in fids if rng.random() < 0.8}
    return (ParsedTranscript(corpus=IRCorpus(entities=ents),
                             session_id="printer", last_turn=6), ranks)


def _all_text(monkeypatch, name, build):
    with monkeypatch.context() as patch:
        patch.setattr(cp, name, NO_LIMIT)
        return build()


def _header(full, body):
    assert full.endswith(body)
    return full[:len(full) - len(body)].removesuffix("\n").split("\n")


@pytest.mark.parametrize("ranked", [True, False])
def test_session_gist_is_what_the_old_loop_gave(monkeypatch, tokenizer, ranked):
    """Regression pin: byte equality with the loop this change replaced."""
    trimmed = some_unmarked_left = 0
    for seed in range(60):
        rng = random.Random(seed)
        parsed, ranks = _parsed(rng)
        ranks = ranks if ranked else None
        conflicts = [{"decision_turn": 2, "case": "protected_subject",
                      "against_src": "policy", "against": "the\rtray"}
                     ] * rng.randint(0, 2)

        def build():
            return cp.build_gist(parsed, ranks=ranks, conflicts=conflicts)

        live, live_ids = cp._live_for_entities(
            parsed.corpus.entities, session="printer")
        ents, unmarked = (cp._entities_for_gist(parsed.corpus.entities, live_ids),
                          live.unmarked_ids)
        full = _all_text(monkeypatch, "GIST_BPE_BUDGET", build)
        header = _header(full, _old_session([], ents, unmarked, ranks, NO_LIMIT))
        for budget in _budgets(rng, full):
            monkeypatch.setattr(cp, "GIST_BPE_BUDGET", budget)
            got = build()
            want = _old_session(header, ents, unmarked, ranks, budget)
            assert got == want, (seed, budget)
            trimmed += got != full
            some_unmarked_left += got != full and UNMARKED_HEADING in got
    assert trimmed > 300
    assert some_unmarked_left > 20


def _transcript(path, *notes, session="printer", asked=()):
    path.write_text("".join(json.dumps({
        "sessionId": session, "type": role,
        "message": {"content": [{"type": "text", "text": note}]},
    }) + "\n" for role, said in (("user", asked), ("assistant", notes))
        for note in said), encoding="utf-8")
    return str(path)


def _ledger(root, rng, sessions=4, notes=8, unmarked=0):
    for s in range(sessions):
        lines, asked = [], [f"Never fold sheet {s}{i} in the tray." for i in range(unmarked)]
        for i in range(notes):
            word = " ".join(rng.choices(["tray", "paper", "caf\u00e9", "ink"], k=3))
            lines.append(rng.choice([
                f"Decision: Use {word} {s}{i}.",
                f"Constraint: never print {word} {s}{i}.",
                f"The {word} {s}{i} approach didn't work because it jams."]))
        cp.run_checkpoint(
            _transcript(root / f"{s}.jsonl", *lines, session=f"printer{s}", asked=asked),
            str(root / "ctx"), as_of=DAY)
    return str(root / "ctx")


_ROW = re.compile(r"- (.*) \(s:(\S+)#turn(\d+), fact (\w+)\)")


@pytest.mark.parametrize("ranked", [True, False])
def test_project_gist_is_what_the_old_loop_gave(
        tmp_path, monkeypatch, tokenizer, ranked):
    """Regression pin: byte equality with the loop this change replaced."""
    trimmed = some_unmarked_left = 0
    for seed in range(3):
        rng = random.Random(seed)
        root = tmp_path / str(seed)
        root.mkdir()
        out = _ledger(root, rng, unmarked=2)
        full = _all_text(monkeypatch, "PROJECT_GIST_BPE_BUDGET",
                         lambda: cp.build_project_gist(out))
        kind_of = {f"## {title}": kind for kind, title in cp._PROJECT_KINDS}
        rows = {kind: [] for kind, _ in cp._PROJECT_KINDS}
        kind = None
        for line in full.split("\n"):
            kind = kind_of.get(line, kind)
            found = _ROW.fullmatch(line)
            if found:
                text, sid, turn, fid = found.groups()
                rows[kind].append((sid, int(turn), text, 0.0, fid))
        assert sum(map(len, rows.values())) >= 20
        assert len(rows["UNMARKED"]) == 8
        header = _header(full, _old_project([], rows, None, NO_LIMIT))
        for _ in range(4):
            ranks = {row[4]: rng.choice(RANKS)
                     for found in rows.values() for row in found}
            scored = {k: [(*row[:3], ranks[row[4]], row[4]) for row in found]
                      for k, found in rows.items()}
            for budget in _budgets(rng, full):
                monkeypatch.setattr(cp, "PROJECT_GIST_BPE_BUDGET", budget)
                got = cp.build_project_gist(
                    out, ranks=ranks if ranked else None)
                want = _old_project(
                    header, scored, ranks if ranked else None, budget)
                assert got == want, (seed, budget)
                trimmed += got != full
                some_unmarked_left += got != full and UNMARKED_HEADING in got
    assert trimmed > 80
    assert some_unmarked_left > 10


@pytest.fixture
def work(monkeypatch):
    """Characters counted against a budget, and fact lines rendered."""
    seen = {"chars": 0, "lines": 0}
    fold, line = tokens.normalize_newlines, cp._entity_line

    def counted_fold(text):
        seen["chars"] += len(text)
        return fold(text)

    def counted_line(*args):
        seen["lines"] += 1
        return line(*args)

    monkeypatch.setattr(tokens, "normalize_newlines", counted_fold)
    monkeypatch.setattr(cp, "_entity_line", counted_line)
    return seen


@pytest.mark.parametrize("ranked", [True, False])
def test_a_long_session_gist_is_rendered_once(work, monkeypatch, ranked):
    """The unranked case never rendered twice, but counted every time."""
    ents = [IREntity(
        name=f"DECISION-{i:04d}", sources=[IRSource(file="t", turn=i)],
        fields=[IRField(key="DECISION", value=f"Decision: Use paper tray {i}.")])
        for i in range(600)]
    parsed = ParsedTranscript(
        corpus=IRCorpus(entities=ents), session_id="printer", last_turn=600)
    ranks = {"0" * 12: 1.0} if ranked else None
    full = _all_text(monkeypatch, "GIST_BPE_BUDGET",
                     lambda: cp.build_gist(parsed, ranks=ranks))
    work.update(chars=0, lines=0)
    assert len(cp.build_gist(parsed, ranks=ranks)) < len(full) / 2
    assert work["lines"] == 600
    assert work["chars"] < 4 * len(full)


@pytest.mark.parametrize("ranked", [True, False])
def test_a_long_project_gist_is_counted_once(tmp_path, work, monkeypatch, ranked):
    out = _ledger(tmp_path, random.Random(1), sessions=2, notes=150)
    ranks = {"0" * 12: 1.0} if ranked else None
    full = _all_text(monkeypatch, "PROJECT_GIST_BPE_BUDGET",
                     lambda: cp.build_project_gist(out, ranks=ranks))
    work.update(chars=0)
    assert len(cp.build_project_gist(out, ranks=ranks)) < len(full) / 2
    assert work["chars"] < 4 * len(full)


NOTES = ("Decision: Use plain paper.", "Decision: Use paper tray 2.",
         "Constraint: never print unattended.")


@pytest.fixture
def parses(monkeypatch):
    """Every parse a checkpoint makes. ``then`` runs after the first one."""
    calls = types.SimpleNamespace(options=[], then=None)
    parse = cp.parse_transcript

    def spy(path, **options):
        options["hook_events"] = list(options["hook_events"])
        calls.options.append((path, options))
        parsed = parse(path, **options)
        then, calls.then = calls.then, None
        if then:
            then()
        return parsed

    monkeypatch.setattr(cp, "parse_transcript", spy)
    return calls


def _rows(out):
    return [json.loads(line) for line in
            (out / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()]


def test_an_older_parse_does_not_replace_a_newer_checkpoint(tmp_path, parses):
    path, out = tmp_path / "t.jsonl", tmp_path / "ctx"
    _transcript(path, *NOTES[:2])

    def overtaken():
        _transcript(path, *NOTES)
        cp.run_checkpoint(str(path), str(out), as_of=DAY)

    parses.then = overtaken
    events = [{"hook_event_name": "Stop"}]
    result = cp.run_checkpoint(
        str(path), str(out), as_of=DAY, hook_events=iter(events),
        redact_capture=lambda text: False)
    assert "never print unattended" in (out / "session-printer.ctx").read_text(
        encoding="utf-8")
    assert result.turns == 3
    assert [row["turns"] for row in _rows(out)] == [3, 3]
    first, _overtaking, again = parses.options
    assert first == again
    assert first[1]["hook_events"] == events


def test_a_rewound_transcript_is_read_again_and_written(tmp_path, parses):
    path, out = tmp_path / "t.jsonl", tmp_path / "ctx"
    cp.run_checkpoint(_transcript(path, *NOTES), str(out), as_of=DAY)
    assert len(parses.options) == 1
    _transcript(path, NOTES[0])
    cp.run_checkpoint(str(path), str(out), as_of=DAY)
    assert len(parses.options) == 3
    assert "never print" not in (out / "session-printer.ctx").read_text(
        encoding="utf-8")
    assert [row["turns"] for row in _rows(out)] == [3, 1]
    # The journal's last row now agrees, so the next one parses once.
    cp.run_checkpoint(str(path), str(out), as_of=DAY)
    assert len(parses.options) == 4


def test_a_longer_other_session_causes_no_second_parse(tmp_path, parses):
    """Forward guard: the usual checkpoint parses once, outside the lock."""
    path, out = tmp_path / "t.jsonl", tmp_path / "ctx"
    cp.run_checkpoint(_transcript(tmp_path / "o.jsonl", *NOTES, session="other"),
                      str(out), as_of=DAY)
    for count in (1, 2, 2):
        cp.run_checkpoint(_transcript(path, *NOTES[:count]), str(out), as_of=DAY)
    assert len(parses.options) == 4


def test_a_second_parse_that_is_hollow_keeps_the_newer_ledger(tmp_path, parses):
    path, out = tmp_path / "t.jsonl", tmp_path / "ctx"
    _transcript(path, *NOTES[:2])

    def overtaken():
        _transcript(path, *NOTES)
        cp.run_checkpoint(str(path), str(out), as_of=DAY)
        path.write_text(30 * (json.dumps({
            "sessionId": "printer", "type": "assistant", "isMeta": True,
            "message": {"content": []}}) + "\n"), encoding="utf-8")

    parses.then = overtaken
    with pytest.raises(cp.HollowTranscriptError):
        cp.run_checkpoint(str(path), str(out), as_of=DAY)
    assert "never print unattended" in (out / "session-printer.ctx").read_text(
        encoding="utf-8")
    assert len(_rows(out)) == 1


def test_a_checkpoint_that_cannot_get_the_lock_leaves_a_record(
        tmp_path, monkeypatch, capsys):
    """The hook recorded this failure under the lock it could not get."""
    path, out = tmp_path / "t.jsonl", tmp_path / "ctx"
    _transcript(path, *NOTES)
    out.mkdir()
    # No waiting: the default bound is 5 seconds.
    monkeypatch.setattr(filelock.ledger_lock.__wrapped__, "__defaults__", (0.0,))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "cwd": str(tmp_path), "session_id": "printer",
        "transcript_path": str(path)})))
    sidecar = filelock.lock_sidecar(str(out))
    filelock._seed(sidecar)
    held = filelock._try_lock(sidecar)
    assert held is not None
    try:
        assert main(["hook", "session-end", "--out", str(out)]) == 0
    finally:
        filelock._unlock_fd(held)
    assert [p.name for p in out.iterdir()] == [HOOK_FAILURES]
    row = {"category": "runtime_error", "code": "ledger_lock_timeout",
           "event": "session-end", "session": "printer"}
    assert read_hook_failures(str(out)) == [row]
    capsys.readouterr()
    assert main(["status", "--ledger", str(out)]) == 0
    assert "session-end ledger_lock_timeout" in capsys.readouterr().out
    # The next row lands after it, not over it.
    record_hook_failure(str(out), event="stop", code="hook_error")
    assert [r["event"] for r in read_hook_failures(str(out))] == [
        "session-end", "stop"]
