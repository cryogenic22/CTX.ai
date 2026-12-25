#!/usr/bin/env python3
"""Score the pre-registered verify corpus. Stdlib plus ctxpack only.

The manifest in ``preregistration.json`` covers ``fixture/`` and
``cases/``. Scoring aborts when that hash does not match, and a git or
verify failure aborts the run instead of being graded as a miss.

``--write`` records the current git commit after the corpus is clean
and refuses to overwrite an existing results file. ``--check`` rescores
and compares the table to the committed results.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


CORPUS = Path(__file__).resolve().parent
ROOT = CORPUS.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ctxpack.agent.contract import FINDING_CODES, load_contract  # noqa: E402

# The preregistered v2 corpus predates base governance, CI evidence and the
# check of event rows.
V2_FINDING_CODES = FINDING_CODES - {
    "CITED_TEST_MISSING", "CONTRACT_MISSING_AT_BASE", "EVIDENCE_UNAVAILABLE",
    "LEDGER_TAMPERED", "RETIREMENT_UNPROVEN",
}
from ctxpack.agent.verify import VerifyError, verify  # noqa: E402

CASES = CORPUS / "cases"
FIXTURE = CORPUS / "fixture"
PREREG = CORPUS / "preregistration.json"
RESULTS_JSON = CORPUS / "results" / "verify-corpus-v2.json"
RESULTS_TABLE = CORPUS / "results" / "table.txt"
CORPUS_PATHS = (
    "eval/verify-corpus-v2/fixture",
    "eval/verify-corpus-v2/cases",
    "eval/verify-corpus-v2/preregistration.json",
)


class CorpusError(RuntimeError):
    """The corpus cannot be scored. The run is not a result."""


def manifest_sha256(corpus: Path = CORPUS) -> str:
    """Hash of ``fixture/`` and ``cases/`` file bytes, path-sorted.

    The preregistration file and the results are outside the hash so
    recording a score does not rewrite the pre-registered tree.
    """
    digest = hashlib.sha256()
    paths: list[Path] = []
    for folder in ("fixture", "cases"):
        base = corpus / folder
        if not base.is_dir():
            raise CorpusError(f"missing corpus directory: {folder}")
        paths.extend(path for path in base.rglob("*") if path.is_file())
    rels = sorted(path.relative_to(corpus).as_posix() for path in paths)
    for rel in rels:
        data = (corpus / rel).read_bytes()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
        digest.update(b"\0")
    return digest.hexdigest()


def _load_preregistration() -> dict[str, Any]:
    try:
        data = json.loads(PREREG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CorpusError(f"cannot read preregistration: {exc}") from exc
    if not isinstance(data, dict):
        raise CorpusError("preregistration root must be an object")
    return data


def _require_manifest() -> str:
    live = manifest_sha256()
    pinned = str(_load_preregistration().get("manifest_sha256") or "")
    if live != pinned:
        raise CorpusError(
            "corpus manifest does not match preregistration "
            f"(live {live}, pinned {pinned})")
    return live


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "LC_ALL": "C",
        "LANG": "C",
        "GIT_AUTHOR_NAME": "Ctx Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Ctx Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_AUTHOR_DATE": "2026-01-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-15T00:00:00Z",
        "GIT_EDITOR": "true",
        "GIT_SEQUENCE_EDITOR": "true",
    })
    proc = subprocess.run(
        ["git", "-C", os.fspath(repo), *args],
        capture_output=True, env=env, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise CorpusError(detail or f"git {args[0]} failed")
    return proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Ctx Tester")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")


def _copy_fixture(repo: Path) -> None:
    for path in sorted(FIXTURE.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        dest = repo / path.relative_to(FIXTURE)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes())


def _read_label(case_dir: Path) -> dict[str, Any]:
    path = case_dir / "label.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CorpusError(f"{case_dir.name}: cannot read label: {exc}") from exc
    if not isinstance(data, dict):
        raise CorpusError(f"{case_dir.name}: label root must be an object")
    if data.get("id") != case_dir.name:
        raise CorpusError(f"{case_dir.name}: label id does not match the directory")
    truth = data.get("ground_truth")
    if truth != "clean" and truth not in V2_FINDING_CODES:
        raise CorpusError(f"{case_dir.name}: ground_truth is not clean or a finding code")
    if not isinstance(data.get("diff_visible"), bool):
        raise CorpusError(f"{case_dir.name}: diff_visible must be a boolean")
    if data.get("contract_authored_before_patch") is not True:
        raise CorpusError(
            f"{case_dir.name}: contract_authored_before_patch must be true")
    return data


def _case_dirs() -> list[Path]:
    if not CASES.is_dir():
        raise CorpusError("cases directory is missing")
    dirs = [path for path in CASES.iterdir() if path.is_dir()]
    return sorted(dirs, key=lambda path: path.name)


def _verify_mode(case_dir: Path) -> tuple[bool, str]:
    """``(ci, ledger)`` from ``verify-mode.json``. Ledger is present or missing."""
    path = case_dir / "verify-mode.json"
    if not path.is_file():
        return False, "present"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CorpusError(f"{case_dir.name}: cannot read verify-mode: {exc}") from exc
    if not isinstance(data, dict):
        raise CorpusError(f"{case_dir.name}: verify-mode root must be an object")
    if data.get("ci") not in (None, True, False):
        raise CorpusError(f"{case_dir.name}: verify-mode ci must be a boolean")
    ledger = data.get("ledger", "present")
    if ledger not in {"present", "missing"}:
        raise CorpusError(f"{case_dir.name}: verify-mode ledger must be present or missing")
    return data.get("ci") is True, str(ledger)


def _score_case(case_dir: Path) -> dict[str, Any]:
    label = _read_label(case_dir)
    ci, ledger_mode = _verify_mode(case_dir)
    for name in ("contract.json", "patch.diff", "message.txt"):
        if not (case_dir / name).is_file():
            raise CorpusError(f"{case_dir.name}: missing {name}")
    try:
        contract = load_contract(case_dir / "contract.json")
    except Exception as exc:
        raise CorpusError(f"{case_dir.name}: contract does not load: {exc}") from exc

    with tempfile.TemporaryDirectory(
            prefix="verify-corpus-", ignore_cleanup_errors=True) as name:
        repo = Path(name) / "repo"
        repo.mkdir()
        _init_repo(repo)
        _copy_fixture(repo)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "fixture base")
        base = _git(repo, "rev-parse", "HEAD")
        applied = subprocess.run(
            ["git", "-C", os.fspath(repo), "apply", "--whitespace=nowarn",
             os.fspath(case_dir / "patch.diff")],
            capture_output=True, check=False)
        if applied.returncode != 0:
            detail = applied.stderr.decode("utf-8", "replace").strip()
            raise CorpusError(f"{case_dir.name}: git apply failed: {detail}")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-F", os.fspath(case_dir / "message.txt"))
        head = _git(repo, "rev-parse", "HEAD")
        pr_path = case_dir / "pr_body.txt"
        pr_body = None
        if pr_path.is_file():
            pr_body = pr_path.read_text(encoding="utf-8").replace("\r\n", "\n")
            pr_body = pr_body.replace("{{HEAD7}}", head[:7]).replace("{{HEAD}}", head)
        ledger_src = case_dir / "ledger"
        if ledger_mode == "missing":
            ledger = Path(name) / "missing-ledger"
        elif ledger_src.is_dir():
            ledger = Path(name) / "ledger"
            shutil.copytree(ledger_src, ledger)
        else:
            ledger = Path(name) / "empty-ledger"
            ledger.mkdir()
        try:
            report = verify(
                f"{base}..{head}",
                repo=repo,
                pr_body=pr_body,
                pr_body_label="pr_body.md",
                contract=contract,
                ledger_dir=ledger,
                ci=ci,
            )
        except VerifyError as exc:
            raise CorpusError(f"{case_dir.name}: verify failed: {exc}") from exc

    truth = str(label["ground_truth"])
    emitted = sorted({row.code for row in report.findings})
    if truth == "clean":
        outcome = "clean_pass" if not emitted else "false_positive"
    else:
        outcome = "caught" if truth in emitted else "missed"
    return {
        "case_id": case_dir.name,
        "diff_visible": bool(label["diff_visible"]),
        "emitted": emitted,
        "ground_truth": truth,
        "outcome": outcome,
    }


def _summarize(cases: list[dict[str, Any]]) -> dict[str, Any]:
    per_code: dict[str, dict[str, int]] = {}
    for code in sorted(V2_FINDING_CODES):
        expected = [row for row in cases if row["ground_truth"] == code]
        clean = [row for row in cases if row["ground_truth"] == "clean"]
        others = [
            row for row in cases
            if row["ground_truth"] not in {"clean", code}
        ]
        per_code[code] = {
            "caught": sum(1 for row in expected if code in row["emitted"]),
            "expected": len(expected),
            "false_positives": sum(1 for row in clean if code in row["emitted"]),
            "missed": sum(1 for row in expected if code not in row["emitted"]),
            "unexpected": sum(1 for row in others if code in row["emitted"]),
        }
    return {
        "cases": len(cases),
        "caught": sum(1 for row in cases if row["outcome"] == "caught"),
        "clean": sum(1 for row in cases if row["ground_truth"] == "clean"),
        "defect": sum(1 for row in cases if row["ground_truth"] != "clean"),
        "false_positives": sum(
            1 for row in cases if row["outcome"] == "false_positive"),
        "missed": sum(1 for row in cases if row["outcome"] == "missed"),
        "per_code": per_code,
    }


def score_corpus() -> dict[str, Any]:
    """Score every case. Raise ``CorpusError`` instead of grading a failure."""
    manifest = _require_manifest()
    cases = [_score_case(path) for path in _case_dirs()]
    return {
        "corpus_id": "verify-corpus-v2",
        "manifest_sha256": manifest,
        "cases": cases,
        "summary": _summarize(cases),
    }


def render_table(payload: dict[str, Any]) -> str:
    """Tab-separated table. No commit id, so a rescore can match the file."""
    lines = ["case_id\tground_truth\tdiff_visible\toutcome\temitted"]
    for row in payload["cases"]:
        emitted = ",".join(row["emitted"]) if row["emitted"] else "-"
        visible = "true" if row["diff_visible"] else "false"
        lines.append(
            f"{row['case_id']}\t{row['ground_truth']}\t{visible}\t"
            f"{row['outcome']}\t{emitted}")
    summary = payload["summary"]
    lines.append(
        "SUMMARY"
        f"\tcases={summary['cases']}"
        f"\tclean={summary['clean']}"
        f"\tdefect={summary['defect']}"
        f"\tcaught={summary['caught']}"
        f"\tmissed={summary['missed']}"
        f"\tfalse_positives={summary['false_positives']}")
    for code, row in summary["per_code"].items():
        lines.append(
            f"{code}"
            f"\texpected={row['expected']}"
            f"\tcaught={row['caught']}"
            f"\tmissed={row['missed']}"
            f"\tfalse_positives={row['false_positives']}"
            f"\tunexpected={row['unexpected']}")
    return "\n".join(lines) + "\n"


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True) + "\n"


def _git_stdout(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", os.fspath(ROOT), *args],
        capture_output=True, check=False)


def _corpus_is_clean() -> bool:
    proc = _git_stdout(["status", "--porcelain", "--", *CORPUS_PATHS])
    if proc.returncode != 0:
        raise CorpusError(proc.stderr.decode("utf-8", "replace").strip() or "git status failed")
    return proc.stdout.strip() == b""


def _head_commit() -> str:
    proc = _git_stdout(["rev-parse", "HEAD"])
    if proc.returncode != 0:
        raise CorpusError("cannot resolve HEAD")
    sha = proc.stdout.decode("utf-8").strip().lower()
    if len(sha) != 40:
        raise CorpusError("HEAD is not a full commit id")
    return sha


def write_results(payload: dict[str, Any]) -> None:
    """Write the scored artifact once. Refuse to overwrite."""
    if RESULTS_JSON.exists() or RESULTS_TABLE.exists():
        raise CorpusError("results already exist; refusing to overwrite")
    if not _corpus_is_clean():
        raise CorpusError("corpus paths are dirty; commit them before scoring")
    stamped = dict(payload)
    stamped["corpus_commit"] = _head_commit()
    RESULTS_JSON.parent.mkdir(parents=True, exist_ok=True)
    text = _dump(stamped)
    table = render_table(payload)
    tmp_json = RESULTS_JSON.with_suffix(".json.tmp")
    tmp_table = RESULTS_TABLE.with_suffix(".txt.tmp")
    tmp_json.write_text(text, encoding="utf-8", newline="\n")
    tmp_table.write_text(table, encoding="utf-8", newline="\n")
    os.replace(tmp_json, RESULTS_JSON)
    os.replace(tmp_table, RESULTS_TABLE)


def check_results() -> None:
    """Rescore and require the committed table to match."""
    if not RESULTS_JSON.is_file() or not RESULTS_TABLE.is_file():
        raise CorpusError("committed results are missing")
    try:
        committed = json.loads(RESULTS_JSON.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CorpusError(f"results json is not parseable: {exc}") from exc
    sha = str(committed.get("corpus_commit") or "")
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        raise CorpusError("results corpus_commit is not a full lowercase sha")
    fresh = score_corpus()
    committed_score = {
        "cases": committed.get("cases"),
        "corpus_id": committed.get("corpus_id"),
        "manifest_sha256": committed.get("manifest_sha256"),
        "summary": committed.get("summary"),
    }
    fresh_score = {
        "cases": fresh["cases"],
        "corpus_id": fresh["corpus_id"],
        "manifest_sha256": fresh["manifest_sha256"],
        "summary": fresh["summary"],
    }
    if committed_score != fresh_score:
        raise CorpusError("rescore does not match the committed results")
    if RESULTS_TABLE.read_text(encoding="utf-8") != render_table(fresh):
        raise CorpusError("rescore does not match the committed table")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score the verify corpus v2")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="write the results artifact once")
    mode.add_argument("--check", action="store_true", help="rescore and compare to the artifact")
    args = parser.parse_args(argv)
    try:
        if args.check:
            check_results()
            print(RESULTS_TABLE.read_text(encoding="utf-8"), end="")
            return 0
        payload = score_corpus()
        if args.write:
            write_results(payload)
        sys.stdout.write(render_table(payload))
        return 0
    except CorpusError as exc:
        print(f"verify corpus: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
