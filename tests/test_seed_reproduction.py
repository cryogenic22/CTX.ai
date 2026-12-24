"""The committed seed ledger rebuilds byte for byte.

`.ctx/seed/ledger-seed-2026-12-06.jsonl` was packed into `.claude/ctx/` with
`ctxpack checkpoint --transcript .ctx/seed/ledger-seed-2026-12-06.jsonl
--out .claude/ctx --as-of 2026-12-06`, on top of the ledger as it stood
before the seed. Any change to what a pinned checkpoint writes (a new
journal key, a different gist line) breaks that reproduction. This test
reruns it from the committed files alone, so it also works in a shallow
checkout without the earlier commit. It reads each file as the blob
committed at HEAD, not from the working copy, since a Windows checkout with
`core.autocrlf` turns every LF in the working copy into CRLF.

The ledger before the seed is the first 46 journal rows, the first 177
event rows and the twelve session files of the six earlier sessions, all
still committed unchanged. Nothing reads the old `latest-gist.md` or
`project-gist.md`, which the seed run rewrites. Every file the run writes
must match the sha256 committed with the seed.

Only version receipts may differ: the journal row's `redaction` field says
which scanner ran, and its `extractor` field and each fact's `EXTRACTOR:`
line say which extractor did. The rebuilt files must carry the current
versions, in exactly the places the seed run stamped, and with the recorded
versions put back there each file must match its sha256 like every other
file. An `EXTRACTOR:` line is part of the ledger's own bytes, so two fields
derived from those bytes follow it: the journal's `sha256` and the
`checkpoint` prefix on the seed's event rows. Each must equal the hash of
the ledger file the run wrote before the recorded one is put back. What a
new scanner or extractor does to this seed is not excused: any other
changed byte still fails.

One journal key is newer than the seed: ``said_times`` gives the turn and time
of each statement. The seed's row was written before it and stays as it is.
The rebuilt row must hold exactly the items that the seed's ledger file and its
one reply call for, and is compared without them.

If a change to pack output is deliberate, repack the seed in the same pull
request, say so there, and update the pins below from the new files.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess

import pytest

from ctxpack.cli.main import main
from ctxpack.core.factid import EXTRACTOR_VERSION
from ctxpack.core.redaction import REDACTION_VERSION

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER = ".claude/ctx"
SEED = ".ctx/seed/ledger-seed-2026-12-06.jsonl"
SEED_SHA256 = "4997b00dc859fed7db5f4eb495fbc110a937bdfb38ece97345045af12c478d79"

# the ledger before the seed: name -> (rows kept from the committed file,
# or None for the whole file; sha256 of the result)
BEFORE = {
    "checkpoints.jsonl": (46, "b8a94a8c26fd2968fa20ab04ad80bd418c2abb0bc7624d88275d114e471f2563"),
    "events.jsonl": (177, "c7f283a999180fce616708c48fbaa6c121252084ea40a7ab4ba318428dac31b0"),
    "session-04247ced-gist.md": (None, "e976a741c5f5efd615a679a830a1e4cfd603d2b39442c786f0394835df0194fb"),
    "session-04247ced.ctx": (None, "ec56441dc53b98f7850ad43eaca43d34a8c2ff4fd962fedf1985597f68e45adb"),
    "session-a21df970-gist.md": (None, "e189ab1430a00119f63abecfc6f0292d33fd237d76b4c835b867a2abcfad1625"),
    "session-a21df970.ctx": (None, "9746abf94e3085cbe43e03a6f5b47678d497fd82c88874f089ef80725cc9ed6d"),
    "session-a4fac788-gist.md": (None, "f3faf1ab7312d3f03f57dc18234a4dac7b5a82fe761e16ff8eb7b812f5028c8d"),
    "session-a4fac788.ctx": (None, "d558bb6df24ff3f4c9e398dcf2ccc40be52b7a39f8ce046ceab6a94a942be4a9"),
    "session-bae8e5d2-gist.md": (None, "c663143abde640d1909d6f50fa2e163a21b741f22ec15c78a59c165a603a0818"),
    "session-bae8e5d2.ctx": (None, "bed997a046a3c0d1fede9405f4b0f63c6636281ff5fbcddbba27540f4775e48b"),
    "session-bdfbd48b-gist.md": (None, "9742d113e239a366fad2d5d47ac3ad6abaf6296841248b38cbffff044a9eef05"),
    "session-bdfbd48b.ctx": (None, "a9a7528b6f5834212adf41ab3bf26d17ecccbbf01bf2e7962bf4ba1c6b4e28c6"),
    "session-eca3f61c-gist.md": (None, "4ff2637ba62380a9967775df771c643359158fee5a0448995f68f30d0e707ecb"),
    "session-eca3f61c.ctx": (None, "f948cd69c6c40bad50269a0d93591ab554b3a54485f95e054715ca034ca34f93"),
}

# what the seed run wrote, as committed with the seed
AFTER = {
    "checkpoints.jsonl": "c97438b5ac3a261f40cddc3911e60499fd00fd4ae79d5e1a5495e984a20b5d26",
    "events.jsonl": "3a4cd9f0991b4cd493f4fb162eee2975ce3ee7b41c7262820e2aa4886ef18d7e",
    "latest-gist.md": "114da1e6b1a5897f12598e5451378a20be9c8e7cc4d9dc7e938b5bb88575e664",
    "project-gist.md": "8cd76e08646eb6a6b93df10afe2ee15f75ebceeb26680d74bd8a6476c858611d",
    "session-ledger-seed-2026-12-06-gist.md": "114da1e6b1a5897f12598e5451378a20be9c8e7cc4d9dc7e938b5bb88575e664",
    "session-ledger-seed-2026-12-06.ctx": "a18d0c22d5eada9ed5a743a3fa60f87eab541bfb3af4844a427660f683a533d9",
    **{name: sha for name, (rows, sha) in BEFORE.items() if rows is None},
}
# rows of the committed journal and event log that the seed run leaves
AFTER_ROWS = {"checkpoints.jsonl": 47, "events.jsonl": 212}
# the scanner version stamped in the seed's own journal row
SEED_REDACTION = "redact/v2"
# the extractor version stamped by the seed run, and how many facts of its
# ledger file carry it: one `EXTRACTOR:` line each
SEED_LEDGER = "session-ledger-seed-2026-12-06.ctx"
SEED_EXTRACTOR = "tp/1.6"
SEED_FACTS = 34


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rows(data: bytes, count: int) -> bytes:
    end = 0
    for _ in range(count):
        end = data.index(b"\n", end) + 1
    return data[:end]


def _committed(path: str) -> bytes:
    # the raw blob at HEAD: no line-ending or other checkout filter applies
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    return subprocess.check_output(
        ["git", "-C", REPO, "cat-file", "blob", f"HEAD:{path}"], env=env)


def _ledger(name: str) -> bytes:
    return _committed(f"{LEDGER}/{name}")


def _receipt(version: str) -> bytes:
    return b'"redaction": "' + version.encode() + b'"'


def _with_seed_receipt(journal: bytes) -> bytes:
    """``journal`` with the current scanner version in its last row, and
    nowhere else, set back to the version the seed was written under."""
    assert journal.endswith(b"\n")
    at = journal.rfind(b"\n", 0, -1) + 1
    row = journal[at:]
    assert row.count(b'"redaction": ') == 1, "one receipt per row"
    assert row.count(_receipt(REDACTION_VERSION)) == 1, (
        "the row must carry the current redaction version")
    return journal[:at] + row.replace(
        _receipt(REDACTION_VERSION), _receipt(SEED_REDACTION))


def _without_times(journal: bytes, ledger: bytes) -> bytes:
    """``journal`` without the ``said_times`` of its last row, which must be
    one item for each decision, constraint and failed approach in ``ledger``,
    all dated by the seed's one reply."""
    stated = sorted(re.findall(
        rb"^\xc2\xb1ENTITY-(?:DECISION|CONSTRAINT|FAILED-APPROACH)-.*\n"
        rb"(?:(?!\xc2\xb1).*\n)*?FACT-ID:([0-9a-f]+)$", ledger, re.M))
    items = b', "said_times": ' + json.dumps([
        {"fact_id": fid.decode(), "turn": 1, "ts": "2026-12-06T00:00:01.000Z"}
        for fid in stated]).encode()
    at = journal.rfind(b"\n", 0, -1) + 1
    assert stated and journal[at:].count(items) == 1, "one time per statement"
    return journal[:at] + journal[at:].replace(items, b"")


def _swap(row: bytes, key: str, now: str, then: str) -> bytes:
    """``row`` with its one JSON string field ``key`` set from exactly
    ``now`` to ``then``."""
    field = b'"' + key.encode() + b'": '
    assert row.count(field) == 1, f"one {key} per row"
    stamp = field + b'"' + now.encode() + b'"'
    assert row.count(stamp) == 1, f"the row must carry the current {key}"
    return row.replace(stamp, field + b'"' + then.encode() + b'"')


def _with_seed_extractor(ledger: bytes, facts: int = SEED_FACTS) -> bytes:
    """``ledger`` with the extractor version put back to the seed's on its
    ``EXTRACTOR:`` field lines. Every such line must hold the current stamp
    and nothing else, and there must be ``facts`` of them, one per fact.
    The same text inside another line is content and is left alone."""
    lines = ledger.split(b"\n")
    stamps = [i for i, line in enumerate(lines)
              if line.startswith(b"EXTRACTOR:")]
    assert len(stamps) == facts, "one extractor stamp per fact"
    for i in stamps:
        assert lines[i] == b"EXTRACTOR:" + EXTRACTOR_VERSION.encode(), (
            "the fact must carry the current extractor version")
        lines[i] = b"EXTRACTOR:" + SEED_EXTRACTOR.encode()
    return b"\n".join(lines)


def _with_seed_extractor_receipt(journal: bytes, ledger: bytes,
                                 facts: int = SEED_FACTS) -> bytes:
    """``journal`` with the ``extractor`` of its last row put back, and the
    ``sha256`` there, which must be the hash of ``ledger`` as written."""
    assert journal.endswith(b"\n")
    at = journal.rfind(b"\n", 0, -1) + 1
    row = _swap(journal[at:], "extractor", EXTRACTOR_VERSION, SEED_EXTRACTOR)
    return journal[:at] + _swap(row, "sha256", _sha(ledger),
                                _sha(_with_seed_extractor(ledger, facts)))


def _with_seed_checkpoint(events: bytes, ledger: bytes,
                          facts: int = SEED_FACTS, *,
                          first: int = BEFORE["events.jsonl"][0],
                          total: int = AFTER_ROWS["events.jsonl"]) -> bytes:
    """``events`` with the ``checkpoint`` of each row the run added, those
    after the ``first`` rows, put back. It must be the hash prefix of
    ``ledger`` as written."""
    before = _rows(events, first)
    rows = events[len(before):].splitlines(keepends=True)
    assert len(rows) == total - first, "every row of the run, no other"
    now = _sha(ledger)[:12]
    then = _sha(_with_seed_extractor(ledger, facts))[:12]
    return before + b"".join(_swap(row, "checkpoint", now, then)
                             for row in rows)


def test_the_pins_are_the_committed_seed():
    """Regression pin: the pinned bytes are still what is committed. Later
    checkpoints may append rows and rewrite the two rollup gists, so only
    the parts the seed run left are compared."""
    assert _sha(_committed(SEED)) == SEED_SHA256
    for name, sha in AFTER.items():
        if name in AFTER_ROWS:
            assert _sha(_rows(_ledger(name), AFTER_ROWS[name])) == sha, name
        elif name not in ("latest-gist.md", "project-gist.md"):
            assert _sha(_ledger(name)) == sha, name


def test_the_seed_reproduces_byte_for_byte(tmp_path):
    out = tmp_path / "ctx"
    out.mkdir()
    for name, (rows, sha) in BEFORE.items():
        data = _ledger(name)
        if rows is not None:
            data = _rows(data, rows)
        assert _sha(data) == sha, f"cannot rebuild {name} as it was"
        (out / name).write_bytes(data)
    seed = tmp_path / SEED.rsplit("/", 1)[1]
    seed.write_bytes(_committed(SEED))
    assert _sha(seed.read_bytes()) == SEED_SHA256

    assert main(["checkpoint", "--transcript", str(seed), "--out", str(out),
                 "--as-of", "2026-12-06"]) == 0

    written = sorted(os.listdir(out))
    assert written == sorted(AFTER)
    ledger = (out / SEED_LEDGER).read_bytes()
    for name in written:
        data = (out / name).read_bytes()
        if name == "checkpoints.jsonl":
            data = _with_seed_extractor_receipt(
                _with_seed_receipt(_without_times(data, ledger)), ledger)
        elif name == "events.jsonl":
            data = _with_seed_checkpoint(data, ledger)
        elif name == SEED_LEDGER:
            data = _with_seed_extractor(data)
        assert _sha(data) == AFTER[name], name


def test_only_the_redaction_receipt_may_differ():
    """Can-fail check on ``_with_seed_receipt`` (new with redact/v3): from
    the committed journal, the current receipt is accepted, and any other
    changed field, a change to an earlier row, or a stale receipt is not."""
    pin = AFTER["checkpoints.jsonl"]
    committed = _rows(_ledger("checkpoints.jsonl"), 47)
    old, new = _receipt(SEED_REDACTION), _receipt(REDACTION_VERSION)
    assert committed.count(old) == 1
    rebuilt = committed.replace(old, new)
    assert _sha(_with_seed_receipt(rebuilt)) == pin

    for was, now in ((b'"redactions": 0', b'"redactions": 1'),
                     (b'"extractor": "tp/', b'"extractor": "tq/'),
                     (b'"decisions": 24', b'"decisions": 23'),
                     (b'"lint_status": "ok"', b'"lint_status": "OK"')):
        at = rebuilt.rindex(was)
        assert at > rebuilt[:-1].rindex(b"\n"), was    # in the seed's row
        changed = rebuilt[:at] + now + rebuilt[at + len(was):]
        assert _sha(_with_seed_receipt(changed)) != pin, was
    assert _sha(_with_seed_receipt(b" " + rebuilt)) != pin
    if REDACTION_VERSION != SEED_REDACTION:
        with pytest.raises(AssertionError, match="current redaction"):
            _with_seed_receipt(committed)


def test_only_the_right_times_may_be_added():
    """Can-fail check on ``_without_times`` (new with ``said_times``)."""
    ledger = _ledger(SEED_LEDGER)
    committed = _rows(_ledger("checkpoints.jsonl"), 47)
    facts = sorted(
        block.split("FACT-ID:")[1].split("\n")[0]
        for block in ledger.decode("utf-8").split("\u00b1ENTITY-")[1:]
        if block.startswith(("DECISION-", "CONSTRAINT-", "FAILED-APPROACH-")))
    items = [{"fact_id": fid, "turn": 1, "ts": "2026-12-06T00:00:01.000Z"}
             for fid in facts]
    assert 1 < len(items) < SEED_FACTS

    def with_times(items):
        return committed[:-2] + b', "said_times": ' + json.dumps(
            items).encode() + b"}\n"

    pin = AFTER["checkpoints.jsonl"]
    assert not _rejected(_without_times, with_times(items), ledger, pin=pin)
    for what, changed in {
            "missing": items[1:], "none": [], "twice": items + items[:1],
            "wrong turn": [{**items[0], "turn": 0}, *items[1:]],
            "wrong time": [{**items[0], "ts": "2026-12-06T00:00:00.000Z"},
                           *items[1:]],
            "other order": items[::-1]}.items():
        assert _rejected(_without_times, with_times(changed), ledger, pin=pin), what
    assert _rejected(_without_times, committed, ledger, pin=pin)


NOW = b"EXTRACTOR:" + EXTRACTOR_VERSION.encode()
THEN = b"EXTRACTOR:" + SEED_EXTRACTOR.encode()


def _rebuilt_ledger() -> bytes:
    """The committed seed ledger as the current extractor would stamp it."""
    committed = _ledger(SEED_LEDGER)
    assert committed.count(THEN) == committed.count(
        b"\n" + THEN + b"\n") == SEED_FACTS
    return committed.replace(THEN, NOW)


def _rejected(restore, *files: bytes, pin: str) -> bool:
    """True when ``restore`` refuses the files, or leaves bytes that do not
    match the pin."""
    try:
        return _sha(restore(*files)) != pin
    except AssertionError:
        return True


def test_only_the_extractor_stamps_may_differ():
    """Can-fail check on ``_with_seed_extractor`` (new with tp/1.7): the
    current stamp on every fact is accepted. A stale, missing, extra, moved
    or altered stamp, a stamp in prose, and any other change are not."""
    pin = AFTER[SEED_LEDGER]
    rebuilt = _rebuilt_ledger()
    assert not _rejected(_with_seed_extractor, rebuilt, pin=pin)

    line = b"\n" + NOW + b"\n"
    first = rebuilt.index(line)
    after = first + len(line)
    rule = rebuilt.index(b"\nRULE:") + 1
    changes = {
        "every stamp stale": rebuilt.replace(NOW, THEN),
        "one stamp stale": rebuilt.replace(NOW, THEN, 1),
        "missing": rebuilt.replace(line, b"\n", 1),
        "extra": rebuilt.replace(line, line + NOW + b"\n", 1),
        "moved up a line": (
            rebuilt[:rebuilt.rindex(b"\n", 0, first)] + line.rstrip(b"\n")
            + rebuilt[rebuilt.rindex(b"\n", 0, first):first]
            + rebuilt[after - 1:]),
        "longer version": rebuilt.replace(NOW, NOW + b"0", 1),
        "trailing space": rebuilt.replace(NOW, NOW + b" ", 1),
        "indented": rebuilt.replace(NOW, b" " + NOW, 1),
        "other key": rebuilt.replace(NOW, b"X" + NOW, 1),
        "carriage return": rebuilt.replace(line, line[:-1] + b"\r\n", 1),
        "stamp in prose": rebuilt.replace(b"\nRULE:", b"\nRULE:" + NOW, 1),
        "stamp in prose for a missing one": rebuilt.replace(
            line, b"\n", 1).replace(b"\nRULE:", b"\nRULE:" + NOW, 1),
        "one letter of a fact": (
            rebuilt[:rule + 6] + b"~" + rebuilt[rule + 7:]),
        "one byte at the end": rebuilt + b"\n",
        "one byte at the start": b" " + rebuilt,
    }
    for what, changed in changes.items():
        assert changed != rebuilt, what
        assert _rejected(_with_seed_extractor, changed, pin=pin), what
    # a fact that names the seed's version in its text must keep naming it
    prose = rebuilt.replace(b"\nRULE:", b"\nRULE:" + THEN, 1)
    assert prose.count(THEN) == 1
    assert _rejected(_with_seed_extractor, prose, pin=pin)
    own = _sha(prose.replace(NOW, THEN))
    assert not _rejected(_with_seed_extractor, prose, pin=own)
    assert _rejected(_with_seed_extractor, prose.replace(THEN, NOW), pin=own)
    with pytest.raises(AssertionError, match="current extractor"):
        _with_seed_extractor(_ledger(SEED_LEDGER))
    with pytest.raises(AssertionError, match="one extractor stamp per fact"):
        _with_seed_extractor(changes["missing"])


def test_only_the_extractor_receipts_may_differ():
    """Can-fail check on ``_with_seed_extractor_receipt`` and
    ``_with_seed_checkpoint`` (new with tp/1.7): the journal and event log
    may differ only by the stamp and the hash of the ledger as written."""
    ledger = _rebuilt_ledger()
    old, new = AFTER[SEED_LEDGER].encode(), _sha(ledger).encode()
    was = b'"extractor": "' + SEED_EXTRACTOR.encode() + b'"'
    now = b'"extractor": "' + EXTRACTOR_VERSION.encode() + b'"'

    pin = AFTER["checkpoints.jsonl"]
    committed = _rows(_ledger("checkpoints.jsonl"), 47)
    at = committed.rindex(b"\n", 0, -1) + 1
    earlier, row = committed[:at], committed[at:]
    assert row.count(was) == row.count(old) == 1
    row = row.replace(was, now).replace(old, new)
    restore = _with_seed_extractor_receipt
    assert not _rejected(restore, earlier + row, ledger, pin=pin)
    for what, changed in {
        "stale extractor": row.replace(now, was),
        "missing extractor": row.replace(now + b", ", b""),
        "extractor twice": row.replace(now, now + b", " + now),
        "extractor in prose": row.replace(
            now + b", ", b"").replace(b'"cwd": ""', b'"cwd": ' + now),
        "stale ledger hash": row.replace(new, old),
        "another ledger hash": row.replace(new, b"0" * 64),
        "missing ledger hash": row.replace(
            b'"sha256": "' + new + b'", ', b""),
        "another count": row.replace(b'"decisions": 24', b'"decisions": 23'),
        "another gist hash": row.replace(
            b'"gist_sha256": "1', b'"gist_sha256": "2'),
    }.items():
        assert changed != row, what
        assert _rejected(restore, earlier + changed, ledger, pin=pin), what
    assert _rejected(restore, b" " + earlier + row, ledger, pin=pin)
    # the 46 rows before the seed are older than the field: none may gain it
    assert b'"extractor"' not in earlier
    restamped = earlier.replace(b"{", b"{" + now + b", ", 1)
    assert _rejected(restore, restamped + row, ledger, pin=pin)

    pin = AFTER["events.jsonl"]
    committed = _rows(_ledger("events.jsonl"), AFTER_ROWS["events.jsonl"])
    old, new = old[:12], new[:12]
    assert committed.count(old) == 35
    events = committed.replace(old, new)
    restore = _with_seed_checkpoint
    assert not _rejected(restore, events, ledger, pin=pin)
    for what, changed in {
        "every hash stale": committed,
        "one hash stale": events.replace(new, old, 1),
        "another hash": events.replace(new, b"0" * 12, 1),
        "missing hash": events.replace(
            b'"checkpoint": "' + new + b'", ', b"", 1),
        "another fact id": events.replace(
            b'"2d9a37042d0e9458"', b'"2d9a37042d0e9459"'),
        "row dropped": _rows(events, 211),
        "row added": events + events[events.rindex(b"\n", 0, -1) + 1:],
        "earlier row": b" " + events,
    }.items():
        assert changed != events, what
        assert _rejected(restore, changed, ledger, pin=pin), what
