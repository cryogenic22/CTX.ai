"""Build 3 journal acceptance tests using local Git objects and disk fixtures."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.agent.journal_integrity import (
    JOURNAL, journal_extension_issue, verify_journal_integrity,
)
from ctxpack.agent.retention import RECEIPT_SCHEMA, RETENTION_LOG

ROOT = Path(__file__).resolve().parents[1]
BASE = "50e95496328302e5d4ed761a338656976d87773f"
LEDGER = ".claude/ctx"
TARGET = "session-bdfbd48b.ctx"
CONTRACT = ".ctx/contract.json"
# A shallow CI checkout has no BASE, so _actual_ledger rebuilds BASE's ledger
# from HEAD and checks every file against BASE's own sha256. The journal and
# events log only grow, so BASE's copies are their first rows at HEAD, and
# BASE's latest-gist.md was a copy of session-eca3f61c's gist. Each checkpoint
# rewrites project-gist.md, so it cannot be rebuilt and the fallback leaves it
# out; none of the commands these tests run reads it.
BASE_LEDGER = {  # name at BASE: (name at HEAD, rows kept or None, sha256)
    "checkpoints.jsonl": ("checkpoints.jsonl", 46,
                          "b8a94a8c26fd2968fa20ab04ad80bd418c2abb0bc7624d88275d114e471f2563"),
    "events.jsonl": ("events.jsonl", 177,
                     "c7f283a999180fce616708c48fbaa6c121252084ea40a7ab4ba318428dac31b0"),
    "latest-gist.md": ("session-eca3f61c-gist.md", None,
                       "4ff2637ba62380a9967775df771c643359158fee5a0448995f68f30d0e707ecb"),
    "session-04247ced-gist.md": (None, None,
                                 "e976a741c5f5efd615a679a830a1e4cfd603d2b39442c786f0394835df0194fb"),
    "session-04247ced.ctx": (None, None,
                             "ec56441dc53b98f7850ad43eaca43d34a8c2ff4fd962fedf1985597f68e45adb"),
    "session-a21df970-gist.md": (None, None,
                                 "e189ab1430a00119f63abecfc6f0292d33fd237d76b4c835b867a2abcfad1625"),
    "session-a21df970.ctx": (None, None,
                             "9746abf94e3085cbe43e03a6f5b47678d497fd82c88874f089ef80725cc9ed6d"),
    "session-a4fac788-gist.md": (None, None,
                                 "f3faf1ab7312d3f03f57dc18234a4dac7b5a82fe761e16ff8eb7b812f5028c8d"),
    "session-a4fac788.ctx": (None, None,
                             "d558bb6df24ff3f4c9e398dcf2ccc40be52b7a39f8ce046ceab6a94a942be4a9"),
    "session-bae8e5d2-gist.md": (None, None,
                                 "c663143abde640d1909d6f50fa2e163a21b741f22ec15c78a59c165a603a0818"),
    "session-bae8e5d2.ctx": (None, None,
                             "bed997a046a3c0d1fede9405f4b0f63c6636281ff5fbcddbba27540f4775e48b"),
    "session-bdfbd48b-gist.md": (None, None,
                                 "9742d113e239a366fad2d5d47ac3ad6abaf6296841248b38cbffff044a9eef05"),
    "session-bdfbd48b.ctx": (None, None,
                             "a9a7528b6f5834212adf41ab3bf26d17ecccbbf01bf2e7962bf4ba1c6b4e28c6"),
    "session-eca3f61c-gist.md": (None, None,
                                 "4ff2637ba62380a9967775df771c643359158fee5a0448995f68f30d0e707ecb"),
    "session-eca3f61c.ctx": (None, None,
                             "f948cd69c6c40bad50269a0d93591ab554b3a54485f95e054715ca034ca34f93"),
}


def _env(seed="0"):
    return dict(os.environ, PYTHONPATH=str(ROOT), PYTHONHASHSEED=seed, PYTHONIOENCODING="utf-8",
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_SYSTEM=os.devnull, LC_ALL="C",
                GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
                GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00")


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], env=_env())


def _write(repo, name, data):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _commit(repo, message):
    _git(repo, "add", "-A")
    _git(repo, "commit", "--no-gpg-sign", "-m", message)
    return _git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "--object-format=sha1")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.test")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "core.filemode", "false")
    _write(root, CONTRACT, b"{}\n")
    return root


def _actual_ledger(repo):
    available = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{BASE}^{{commit}}"],
        capture_output=True, env=_env(), check=False)
    if available.returncode == 0:
        names = _git(ROOT, "ls-tree", "-r", "--name-only", "-z", BASE, "--", LEDGER)
        for raw in names.split(b"\0"):
            if raw:
                name = raw.decode()
                _write(repo, name, _git(ROOT, "show", f"{BASE}:{name}"))
    else:
        for name, (source, rows, _) in BASE_LEDGER.items():
            data = _git(ROOT, "show", f"HEAD:{LEDGER}/{source or name}")
            if rows is not None:
                end = 0
                for _ in range(rows):
                    end = data.index(b"\n", end) + 1
                data = data[:end]
            _write(repo, f"{LEDGER}/{name}", data)
    for name, (_, _, sha) in BASE_LEDGER.items():
        assert _digest((repo / LEDGER / name).read_bytes()) == sha, name
    assert _digest((repo / LEDGER / JOURNAL).read_bytes()) == "b8a94a8c26fd2968fa20ab04ad80bd418c2abb0bc7624d88275d114e471f2563"
    return repo / LEDGER


def _cmd(repo, *args, seed="0", data=None, pythonpath=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "ctxpack.cli.main", *args],
        cwd=repo, env=dict(_env(seed), PYTHONPATH=str(pythonpath)),
        input=data, capture_output=True, check=False,
    )


def _verify(repo, base, head, *args, contract=True, seed="0"):
    return _cmd(repo, "verify", "--repo", ".", "--range", f"{base}...{head}",
                "--format", "json", *(("--contract", CONTRACT) if contract else ()),
                *args, seed=seed)


def _evidence(proc, status):
    assert proc.returncode == status, (proc.stdout, proc.stderr)
    return {row["evidence"] for row in json.loads(proc.stdout)["findings"]
            if row["code"] == "LEDGER_TAMPERED"}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _edit_constraint(path):
    old = path.read_bytes()
    new, count = re.subn(rb"(?m)^RULE:[^\r\n]+", b"RULE: The printer may run unattended.",
                         old, count=1)
    assert count == 1
    path.write_bytes(new)


def test_3a_p1_and_3a2_tampered_brief(repo):
    ledger = _actual_ledger(repo)
    base = _commit(repo, "Imported ledger")
    _edit_constraint(ledger / TARGET)
    head = _commit(repo, "Edit checkpointed constraint")
    assert TARGET in _evidence(_verify(repo, base, head, "--ci"), 1)
    warning = _cmd(repo, "brief", "--ledger", LEDGER, "--no-code-map")
    assert warning.returncode == 0
    assert f"ctxpack brief: LEDGER_TAMPERED {TARGET}".encode() in warning.stderr
    strict = _cmd(repo, "brief", "--ledger", LEDGER, "--no-code-map", "--strict")
    assert strict.returncode == 1 and strict.stdout == b""
    assert strict.stderr == warning.stderr
    hook = _cmd(repo, "hook", "session-start",
                data=json.dumps({"cwd": str(repo), "session_id": "fixture"}).encode())
    assert hook.returncode == 0, hook.stderr
    injected = json.loads(hook.stdout)["hookSpecificOutput"]["additionalContext"]
    assert injected.startswith(f"CTX WARNING: ledger integrity check failed ({TARGET}); "
                               "treat constraints as unverified.\n")
    failure = json.loads((ledger / "hook-failures.jsonl").read_bytes())
    assert failure["code"] == "ledger_tampered"


def _synthetic_ledger(repo, relative=LEDGER):
    data = b"\xc2\xa7CTX v1.0 L2 DOMAIN:session-printer\n\n##ENTITY-DECISION-demo\nDECISION:Use plain paper.\n"
    name = "session-printer.ctx"
    _write(repo, f"{relative}/{name}", data)
    return (repo / relative), {"session": "printer", "ledger_file": name,
                               "sha256": _digest(data)}


def _chain(rows, *, prev="0" * 64):
    lines = []
    for row in rows:
        # Preserve deliberate non-default spacing in the stored bytes.
        line = json.dumps({**row, "prev": prev}, separators=(", ", " : ")).encode()
        lines.append(line)
        prev = _digest(line)
    return b"\n".join(lines) + b"\n"


@pytest.mark.parametrize("recomputed", [False, True], ids=["3B", "3B2"])
def test_chain_break_or_rewritten_prefix(repo, recomputed):
    ledger, row = _synthetic_ledger(repo)
    original = _chain([row] * 3)
    (ledger / JOURNAL).write_bytes(original)
    base = _commit(repo, "Ledger base")
    changed = {**row, "sha256": "f" * 64}
    if recomputed:
        (ledger / JOURNAL).write_bytes(_chain([row, changed, row]))
        assert verify_journal_integrity(ledger).ok
    else:
        lines = original.splitlines(keepends=True)
        lines[1] = lines[1].replace(row["sha256"].encode(), b"f" * 64)
        (ledger / JOURNAL).write_bytes(b"".join(lines))
    head = _commit(repo, "Rewrite journal")
    evidence = _evidence(_verify(repo, base, head, "--ci"), 1)
    assert ("journal rewritten before row 2" if recomputed else "chain break at row 3") in evidence


def test_3c_clean_main_ledger_and_3h_brief_bytes(repo):
    ledger = _actual_ledger(repo)
    assert verify_journal_integrity(ledger).ok
    snapshot = _commit(repo, "Copy main ledger")
    # Check the named commit itself when present, including outside shallow CI.
    present = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", BASE],
                             env=_env(), capture_output=True)
    source, ref = (ROOT, BASE) if present.returncode == 0 else (repo, snapshot)
    assert not _evidence(_verify(source, ref, ref, "--block", "LEDGER_TAMPERED",
                                 contract=False), 0)
    brief = _cmd(repo, "brief", "--ledger", LEDGER)
    assert brief.returncode == 0 and brief.stderr == b""
    # Repinned when unmarked rows left the binding sections: this ledger
    # holds 13 of them. Repinned again when sessions were ordered by their
    # last live checkpoint: one session that was resumed after another began
    # now lists its files first. No line was added, lost or reworded.
    # The Windows value is the same text with CRLF.
    expected = "bf8d27ef5af138aecbc041b15afb27a13a43f0902e09920bc9ee244418e35a4b" if sys.platform == "win32" else "cbe02b6cda57a704a57df1feff8e5f7f8fe669a7b85a346b41b9e38eee103c73"
    assert _digest(brief.stdout) == expected


def _transcript(root, name, note="Decision: Use plain paper."):
    turn = {"sessionId": "printer", "type": "assistant",
            "message": {"content": [{"type": "text", "text": note}]}}
    return _write(root, name, json.dumps(turn).encode() + b"\n")


def test_3d_legacy_genesis_seals_exact_raw_rows(repo, tmp_path):
    ledger, row = _synthetic_ledger(repo)
    legacy = json.dumps({"session": "printer", "sha256": row["sha256"]},
                        separators=(",", " : ")).encode()
    prefix = b"\r\n" + legacy + b"\r\n"
    (ledger / JOURNAL).write_bytes(prefix)
    base = _commit(repo, "Legacy base")
    run_checkpoint(str(_transcript(tmp_path, "one.jsonl")), str(ledger), as_of="2026-12-05")
    raw = (ledger / JOURNAL).read_bytes()
    assert raw.startswith(prefix)
    new_row = json.loads(raw[len(prefix):])
    assert new_row["prev"] == _digest(legacy + b"\n")
    assert new_row["ledger_file"] == row["ledger_file"]
    assert "sha256" in new_row and "ledger_sha256" not in new_row
    clean = _commit(repo, "Checkpoint")
    assert not _evidence(_verify(repo, base, clean, "--ci"), 0)
    (ledger / JOURNAL).write_bytes(raw.replace(b'"session" :', b'"session":', 1))
    tampered = _commit(repo, "Edit legacy row")
    assert "chain break at row 3" in _evidence(_verify(repo, base, tampered, "--ci"), 1)


def test_3e_disk_crlf_normalizes_but_git_prefix_is_exact(repo):
    ledger, row = _synthetic_ledger(repo)
    journal = ledger / JOURNAL
    journal.write_bytes(_chain([row, row]))
    base = _commit(repo, "LF ledger")
    path = ledger / row["ledger_file"]
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    journal.write_bytes(journal.read_bytes().replace(b"\n", b"\r\n"))
    assert verify_journal_integrity(ledger).ok
    head = _commit(repo, "Change line endings")
    assert "journal rewritten before row 1" in _evidence(_verify(repo, base, head), 1)


def test_3f_racing_writers_to_same_session(tmp_path):
    ledger = tmp_path / "ledger"
    commands = []
    for index in (1, 2):
        path = _transcript(tmp_path, f"run-{index}.jsonl", f"Decision: Use paper tray {index}.")
        commands.append([sys.executable, "-m", "ctxpack.cli.main", "checkpoint",
                         "--transcript", str(path), "--out", str(ledger),
                         "--as-of", "2026-12-05"])
    processes = [subprocess.Popen(command, cwd=tmp_path, env=_env(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for command in commands]
    for process in processes:
        stdout, stderr = process.communicate(timeout=25)
        assert process.returncode == 0, (stdout, stderr)
    data = (ledger / JOURNAL).read_bytes()
    assert b"\r" not in data
    first, second = data.splitlines()
    assert json.loads(first)["prev"] == "0" * 64
    assert json.loads(second)["prev"] == _digest(first)
    assert verify_journal_integrity(ledger).ok


@pytest.mark.parametrize("torn", [b'{"session":', b'{"session":"\xff', b"[]"])
@pytest.mark.parametrize("chained", [True, False])
def test_checkpoint_appends_after_invalid_journal_tail(tmp_path, torn, chained):
    ledger, row = _synthetic_ledger(tmp_path)
    journal = ledger / JOURNAL
    prefix = _chain([row]) if chained else json.dumps(row).encode() + b"\n"
    original = prefix + torn
    journal.write_bytes(original)
    transcript = _transcript(tmp_path, "new.jsonl")
    transcript.write_bytes(transcript.read_bytes().replace(b'"printer"', b'"next"'))

    result = _cmd(tmp_path, "checkpoint", "--transcript", str(transcript),
                  "--out", str(ledger), "--as-of", "2026-12-05")

    assert result.returncode == 0, result.stderr
    assert (ledger / "session-next.ctx").is_file()
    data = journal.read_bytes()
    assert data.startswith(original + b"\n")
    appended = json.loads(data[len(original) + 1:])
    assert appended["ledger_file"] == "session-next.ctx"
    assert appended["prev"] == _digest(torn if chained else original + b"\n")
    assert verify_journal_integrity(ledger).issues == ("invalid journal row 2",)


def test_unchained_append_and_retention_deletion(repo):
    ledger, row = _synthetic_ledger(repo)
    journal = ledger / JOURNAL
    base_prefix = json.dumps({"session": "printer", "sha256": row["sha256"]}).encode() + b"\n"
    journal.write_bytes(base_prefix)
    base = _commit(repo, "Legacy ledger")
    journal.write_bytes(base_prefix * 2)
    head = _commit(repo, "Append legacy")
    assert verify_journal_integrity(ledger).ok
    assert _evidence(_verify(repo, base, head, contract=False), 0) == {
        "unchained journal append at row 2",
    }
    assert _evidence(_verify(repo, base, head, "--block", "LEDGER_TAMPERED",
                             contract=False), 1) == {"unchained journal append at row 2"}
    journal.write_bytes(base_prefix)
    (ledger / row["ledger_file"]).unlink()
    assert verify_journal_integrity(ledger).issues == (row["ledger_file"],)
    _write(ledger, RETENTION_LOG, json.dumps({
        "schema": RECEIPT_SCHEMA, "deleted": [row["ledger_file"]],
    }).encode() + b"\n")
    assert verify_journal_integrity(ledger).ok


def test_explicit_repo_ledger_reads_committed_objects(repo):
    relative = "alternate"
    ledger, row = _synthetic_ledger(repo, relative)
    (ledger / JOURNAL).write_bytes(_chain([row]))
    base = _commit(repo, "Alternate ledger")
    path = ledger / row["ledger_file"]
    original = path.read_bytes()
    path.write_bytes(original + b"\nChanged.\n")
    head = _commit(repo, "Tamper")
    path.write_bytes(original)
    assert _evidence(_verify(repo, base, head, "--ledger-dir", relative, "--ci"), 1) == {
        row["ledger_file"],
    }
    path.write_bytes(b"bad local bytes")
    assert not _evidence(_verify(repo, base, base, "--ledger-dir", relative, "--ci"), 0)


def test_malformed_unhashed_and_missing_rows(tmp_path):
    ledger, row = _synthetic_ledger(tmp_path)
    assert verify_journal_integrity(ledger).issues == (row["ledger_file"],)
    journal = ledger / JOURNAL
    journal.write_bytes(b'{"session":"printer"}\n')
    report = verify_journal_integrity(ledger)
    assert report.ok and report.unhashed == 1
    journal.write_bytes(b'not json\n' + _chain([row]) + b'{"session":"printer"}\n')
    assert verify_journal_integrity(ledger).issues == (
        "invalid journal row 1", "chain break at row 2",
        "legacy journal row 3 after chain start")
    assert journal_extension_issue(b'{}', b'{}\n' + _chain([row])) is None


def test_integrity_os_and_seed_byte_pin(repo):
    ledger, row = _synthetic_ledger(repo)
    (ledger / JOURNAL).write_bytes(_chain([row]))
    base = _commit(repo, "Clean")
    path = ledger / row["ledger_file"]
    path.write_bytes(path.read_bytes() + b"\nChanged.\n")
    head = _commit(repo, "Tamper")
    for seed in ("0", "1", "random"):
        for _ in range(3):
            proc = _verify(repo, base, head, "--ci", seed=seed)
            assert _evidence(proc, 1) == {row["ledger_file"]}
            assert _digest(proc.stdout) == "509c352b8af8c3a554f3d666ddac46d479f6ad67148e869c0d40be98434b5d8b"



@pytest.mark.parametrize("missing_is_latest", [True, False])
def test_r1b_chained_row_requires_sha256(repo, missing_is_latest):
    ledger, row = _synthetic_ledger(repo)
    journal = ledger / JOURNAL
    journal.write_bytes(_chain([row]))
    base = _commit(repo, "Clean journal")
    missing = {key: value for key, value in row.items() if key != "sha256"}
    journal.write_bytes(_chain([row, missing] if missing_is_latest else [row, missing, row]))
    head = _commit(repo, "Drop checkpoint hash")

    assert verify_journal_integrity(ledger).issues == ("missing sha256 at row 2",)
    assert _evidence(_verify(repo, base, head, "--ci"), 1) == {"missing sha256 at row 2"}
    brief = _cmd(repo, "brief", "--ledger", LEDGER, "--strict")
    assert brief.returncode == 1
    assert brief.stdout == b""
    assert b"LEDGER_TAMPERED missing sha256 at row 2" in brief.stderr


def test_r1b3_corpus_legacy_journals_remain_valid():
    corpus = ROOT / "eval" / "verify-corpus-v2" / "cases"
    journals = sorted(corpus.glob(f"*/ledger/{JOURNAL}"))
    assert journals
    for journal in journals:
        report = verify_journal_integrity(journal.parent)
        assert report.ok and report.unhashed > 0, journal
