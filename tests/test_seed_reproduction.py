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

One field may differ. The journal row's `redaction` field is a receipt of
which scanner ran, so a later scanner stamps its own version there. The
rebuilt row must carry the current version, and with the recorded version
put back in that one place the journal must match its sha256 like every
other file. The scanner's effect on this seed is not excused: any other
changed byte still fails.

If a change to pack output is deliberate, repack the seed in the same pull
request, say so there, and update the pins below from the new files.
"""

from __future__ import annotations

import hashlib
import os
import subprocess

import pytest

from ctxpack.cli.main import main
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
    for name in written:
        data = (out / name).read_bytes()
        if name == "checkpoints.jsonl":
            data = _with_seed_receipt(data)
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
