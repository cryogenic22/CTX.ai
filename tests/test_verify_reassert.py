from __future__ import annotations

import os
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.term_match import distinctive_terms, term_in
from ctxpack.agent.verify import VerifyError, verify

ROOT = Path(__file__).resolve().parents[1]
OLD = "Decision: use SQLite cache for the session store"
NEW = "Decision: use JSON cache for the session store"
OLD_ID = "1111111111111111"
NEW_ID = "2222222222222222"


def _git(root: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Ctx Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Ctx Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_AUTHOR_DATE": "2026-01-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-15T00:00:00Z",
    })
    proc = subprocess.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, env=env)
    return proc.stdout.decode("utf-8").strip()


def _init(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tester@example.com")
    _git(root, "config", "user.name", "Ctx Tester")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "config", "core.autocrlf", "false")


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _section(name: str, fields: list[tuple[str, str]]) -> str:
    lines = [f"##{name}"]
    lines.extend(f"{key}:{value}" for key, value in fields)
    return "\n".join(lines)


def _decision(name: str, fact_id: str, text: str, turn: int, supersedes: str = "") -> str:
    fields = [
        ("DECISION", text),
        ("FACT-ID", fact_id),
        ("BASIS", "marker_stated"),
        ("STATUS", "current"),
        ("TURN", str(turn)),
        ("SRC", f"session:aaaaaaaa#turn{turn}"),
    ]
    if supersedes:
        fields.extend([
            ("SUPERSEDES-FACT-ID", supersedes),
            ("SUPERSEDES-REASON", "replaced"),
        ])
    return _section(name, fields)


def _ledger(path: Path, sections: list[str], events: str = "") -> None:
    path.mkdir(parents=True)
    body = "§CTX v1.0 L2 DOMAIN:session-aaaaaaaa\n\n" + "\n\n".join(sections) + "\n"
    (path / "session-aaaaaaaa.ctx").write_text(body, encoding="utf-8", newline="\n")
    if events:
        (path / "events.jsonl").write_text(events, encoding="utf-8", newline="\n")


def _pair() -> list[str]:
    return [
        _decision("ENTITY-DECISION-SQL1", OLD_ID, OLD, 1),
        _decision("ENTITY-DECISION-JSON", NEW_ID, NEW, 2, OLD_ID),
    ]


def _repo(tmp_path: Path, head_text: str, message: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _init(repo)
    _write(repo, "src/app.py", "value = 1\n")
    base = _commit(repo, "base")
    _write(repo, "src/app.py", head_text)
    head = _commit(repo, message)
    return repo, f"{base}..{head}"


def _codes(report, code: str) -> list:
    return [row for row in report.findings if row.code == code]


def test_terms_drop_cover_words_and_keep_token_boundaries() -> None:
    terms = distinctive_terms(OLD, NEW)
    assert "sqlite" in terms
    assert "cache" not in terms
    assert "json" not in terms
    assert term_in("sqlite", 'store = "SQLite cache"')
    assert term_in("sqlite", "sqlite_cache = 1")
    assert not term_in("sqlite", "sqlitemode = 1")
    assert not term_in("brief", "briefing still uses checkpoint.py")
    assert term_in("legacy_hook", "legacy_hook = 2")


def test_sqlite_reassertion_is_not_an_identifier_hit(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, 'value = 1\nstore = "SQLite cache"\n', "update store")
    ledger = tmp_path / "ledger"
    _ledger(ledger, _pair())
    report = verify(spec, repo=repo, ledger_dir=ledger)
    assert _codes(report, "SUPERSEDED_STILL_IN_CODE") == []
    rows = _codes(report, "SUPERSEDED_REASSERTED")
    assert [(row.location, row.evidence, row.fact_id) for row in rows] == [
        ("src/app.py", "sqlite", OLD_ID)]
    assert report.exit_code == 0
    blocked = verify(
        spec, repo=repo, ledger_dir=ledger, block=["SUPERSEDED_REASSERTED"])
    assert blocked.exit_code == 1


def test_successor_and_paraphrase_do_not_match(tmp_path: Path) -> None:
    repo, spec = _repo(
        tmp_path, 'value = 1\nstore = "JSON cache"\n', "use the file database")
    ledger = tmp_path / "ledger"
    _ledger(ledger, _pair())
    report = verify(spec, repo=repo, ledger_dir=ledger)
    assert report.findings == ()


def test_negated_mention_still_matches(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "value = 1\n# do not use SQLite\n", "note")
    ledger = tmp_path / "ledger"
    _ledger(ledger, _pair())
    rows = _codes(verify(spec, repo=repo, ledger_dir=ledger), "SUPERSEDED_REASSERTED")
    assert [row.evidence for row in rows] == ["sqlite"]


def test_commit_message_and_pr_body_match(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "value = 2\n", "keep the SQLite cache")
    ledger = tmp_path / "ledger"
    _ledger(ledger, _pair())
    head = spec.split("..", 1)[1]
    report = verify(
        spec, repo=repo, ledger_dir=ledger,
        pr_body="The store stays on SQLite cache.\n", pr_body_label="pr_body.md")
    places = {(row.location, row.evidence) for row in _codes(report, "SUPERSEDED_REASSERTED")}
    assert (head, "sqlite") in places
    assert ("pr_body.md", "sqlite") in places
    assert "src/app.py" not in {row.location for row in report.findings}

def test_retracted_fact_uses_live_text_as_cover(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, 'value = 1\nstore = "SQLite cache"\n', "update store")
    ledger = tmp_path / "ledger"
    _ledger(
        ledger,
        [
            _decision("ENTITY-DECISION-SQL1", OLD_ID, OLD, 1),
            _decision("ENTITY-DECISION-JSON", NEW_ID, NEW, 2),
        ],
        events=(
            '{"event":"fact_retracted","fact_id":"1111111111111111",'
            '"detail":{"reason":"withdrawn"},"turn":3,"session":"aaaaaaaa"}\n'
        ),
    )
    rows = _codes(verify(spec, repo=repo, ledger_dir=ledger), "SUPERSEDED_REASSERTED")
    assert [row.evidence for row in rows] == ["sqlite"]


def test_base_tip_ledger_beats_the_feature_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "src/app.py", "value = 1\n")
    _ledger(repo / ".claude/ctx", [_decision("ENTITY-DECISION-SQL1", OLD_ID, OLD, 1)])
    _commit(repo, "sqlite is current")
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-b", "feature")
    _write(repo, "src/app.py", 'value = 1\nstore = "SQLite cache"\n')
    _commit(repo, "feature keeps the store")
    _git(repo, "checkout", "main")
    shutil_ledger = repo / ".claude/ctx/session-aaaaaaaa.ctx"
    shutil_ledger.write_text(
        "§CTX v1.0 L2 DOMAIN:session-aaaaaaaa\n\n"
        + _decision("ENTITY-DECISION-SQL1", OLD_ID, OLD, 1) + "\n\n"
        + _decision("ENTITY-DECISION-JSON", NEW_ID, NEW, 2, OLD_ID) + "\n",
        encoding="utf-8", newline="\n")
    _commit(repo, "main supersedes sqlite with json")
    _git(repo, "checkout", "feature")
    report = verify("main..feature", repo=repo)
    rows = _codes(report, "SUPERSEDED_REASSERTED")
    assert [row.evidence for row in rows] == ["sqlite"]

def test_ci_missing_ledger_fails_closed(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "value = 2\n", "edit")
    missing = tmp_path / "missing-ledger"
    closed = verify(spec, repo=repo, ledger_dir=missing, ci=True)
    assert closed.exit_code == 1
    assert [row.code for row in closed.findings] == ["LEDGER_UNAVAILABLE"]
    assert closed.findings[0].evidence == "missing"
    assert "LEDGER_UNAVAILABLE" in closed.blocking
    quiet = verify(spec, repo=repo, ledger_dir=missing, ci=False)
    assert quiet.findings == ()
    assert quiet.exit_code == 0

def test_ci_unreadable_ledger_is_a_finding(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, "value = 2\n", "edit")
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "session-aaaaaaaa.ctx").write_bytes(b"\xff\xfe not text")
    closed = verify(spec, repo=repo, ledger_dir=ledger, ci=True)
    assert closed.exit_code == 1
    assert [row.code for row in closed.findings] == ["LEDGER_UNAVAILABLE"]
    assert closed.findings[0].evidence == "unreadable"
    with pytest.raises(VerifyError):
        verify(spec, repo=repo, ledger_dir=ledger, ci=False)

def test_reassert_json_is_stable_across_hash_seeds(tmp_path: Path) -> None:
    repo, spec = _repo(tmp_path, 'value = 1\nstore = "SQLite cache"\n', "update store")
    ledger = tmp_path / "ledger"
    _ledger(ledger, _pair())
    script = (
        "import os,sys\nfrom ctxpack.agent.verify import render_json,verify\n"
        "r=verify(os.environ['RANGE'],repo=os.environ['REPO_DIR'],"
        "ledger_dir=os.environ['LEDGER'])\n"
        "sys.stdout.buffer.write(render_json(r).encode())\n")
    outputs = []
    for seed in ("0", "1", "random"):
        env = os.environ.copy()
        env.update({"PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT),
                    "RANGE": spec, "REPO_DIR": str(repo), "LEDGER": str(ledger)})
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=str(ROOT), env=env,
            capture_output=True, check=True)
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1] == outputs[2] and b"\r" not in outputs[0]
    assert b"SUPERSEDED_REASSERTED" in outputs[0]


def test_scoped_path_report_only(tmp_path):
    from ctxpack.agent.checkpoint import run_checkpoint
    from ctxpack.agent.verify import _load_facts

    repo = tmp_path / "repo"
    repo.mkdir()
    _init(repo)
    _write(repo, "src/a/a.py", "value = 1\n")
    base = _commit(repo, "base")
    _write(repo, "src/a/a.py", "value = 2\n")
    touched = _commit(repo, "Update value")
    _write(repo, "unrelated.txt", "unrelated\n")
    head = _commit(repo, "Add unrelated file")
    transcript = tmp_path / "scoped.jsonl"
    _write(tmp_path, transcript.name, json.dumps({
        "type": "assistant", "sessionId": "scoped", "message": {"content": [{
            "type": "text",
            "text": ("Constraint: Keep the public name.\nPaths: src/a/**\n"
                     "Decision: Use the first tray.\nPaths: src/a/*.py"),
        }]},
    }) + "\n")
    ledger = tmp_path / "ledger"
    run_checkpoint(str(transcript), str(ledger), as_of="2026-12-04")
    expected_ids = sorted(
        row.fact_id for row in _load_facts(ledger) if row.paths)
    report = verify(f"{base}..{head}", repo=repo, ledger_dir=ledger)
    warnings = [f for f in report.findings if f.code == "SCOPED_PATH_TOUCHED"]
    assert report.exit_code == 0
    assert len(warnings) == 1
    assert warnings[0].location == touched
    assert warnings[0].severity == "warning"
    assert warnings[0].evidence == ", ".join(expected_ids)
    assert not any(f.code == "SCOPED_PATH_TOUCHED" for f in verify(
        f"{touched}..{head}", repo=repo, ledger_dir=ledger).findings)
