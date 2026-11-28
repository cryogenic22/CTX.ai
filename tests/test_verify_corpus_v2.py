"""The verify corpus v2 scorer runs in CI and stays deterministic."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "eval" / "verify-corpus-v2"
SCRIPT = CORPUS / "run_corpus.py"

from ctxpack.agent.contract import FINDING_CODES  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("verify_corpus_v2", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _labels() -> list[dict]:
    rows = []
    for path in sorted((CORPUS / "cases").iterdir()):
        if not path.is_dir():
            continue
        rows.append(json.loads((path / "label.json").read_text(encoding="utf-8")))
    return rows


def test_corpus_shape_covers_codes_and_clean_cases() -> None:
    labels = _labels()
    assert len(labels) >= 20
    clean = [row for row in labels if row["ground_truth"] == "clean"]
    assert len(clean) >= 6
    truths = {row["ground_truth"] for row in labels}
    assert FINDING_CODES <= truths
    for row in labels:
        case = CORPUS / "cases" / row["id"]
        assert (case / "contract.json").is_file()
        assert (case / "patch.diff").is_file()
        assert (case / "message.txt").is_file()
        assert row["contract_authored_before_patch"] is True
        assert isinstance(row["diff_visible"], bool)
        contract_text = (case / "contract.json").read_text(encoding="utf-8")
        assert contract_text.endswith("\n")
        assert "\r" not in contract_text


def test_corpus_rescore_matches_committed_results() -> None:
    module = _load()
    module.check_results()


def test_corpus_table_is_stable_across_hash_seeds() -> None:
    script = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "script = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('verify_corpus_v2', script)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "table = module.render_table(module.score_corpus())\n"
        "sys.stdout.buffer.write(table.encode('utf-8'))\n"
    )
    outputs = []
    for seed in ("0", "1", "random"):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(ROOT)
        proc = subprocess.run(
            [sys.executable, "-c", script, str(SCRIPT)],
            cwd=str(ROOT), env=env, capture_output=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr.decode("utf-8", "replace"))
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1] == outputs[2]
    assert b"\r" not in outputs[0]


def test_corpus_commit_predates_results_when_present() -> None:
    payload = json.loads(
        (CORPUS / "results" / "verify-corpus-v2.json").read_text(encoding="utf-8"))
    sha = payload["corpus_commit"]
    assert len(sha) == 40
    kind = subprocess.run(
        ["git", "cat-file", "-t", sha], cwd=str(ROOT), capture_output=True)
    if kind.returncode != 0:
        pytest.skip("corpus commit object is not in this clone")
    assert kind.stdout.strip() == b"commit"
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=str(ROOT))
    assert ancestor.returncode == 0
    diff = subprocess.run(
        ["git", "diff", "--exit-code", sha, "HEAD", "--",
         "eval/verify-corpus-v2/fixture",
         "eval/verify-corpus-v2/cases",
         "eval/verify-corpus-v2/preregistration.json"],
        cwd=str(ROOT))
    assert diff.returncode == 0
    present = subprocess.run(
        ["git", "cat-file", "-e",
         f"{sha}:eval/verify-corpus-v2/results/verify-corpus-v2.json"],
        cwd=str(ROOT))
    assert present.returncode != 0
