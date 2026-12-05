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
    assert _load().V2_FINDING_CODES <= truths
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


_CORPUS_INPUTS = (
    "eval/verify-corpus-v2/fixture",
    "eval/verify-corpus-v2/cases",
    "eval/verify-corpus-v2/preregistration.json",
)
_RESULTS = "eval/verify-corpus-v2/results/verify-corpus-v2.json"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)


def _commit_that_landed(root: Path, sha: str) -> str | None:
    """Oldest commit on HEAD's history whose results file names ``sha``."""
    for commit in _git(root, "log", "--reverse", "--format=%H", "HEAD", "--", _RESULTS).stdout.split():
        shown = _git(root, "show", f"{commit}:{_RESULTS}")
        if shown.returncode == 0 and json.loads(shown.stdout).get("corpus_commit") == sha:
            return commit
    return None


def _preregistration_problems(root: Path, sha: str) -> list[str] | None:
    """Why ``sha`` does not show the corpus was fixed before its results.

    ``None`` means the clone lacks the recorded commit object. The commit
    must predate the results file and carry today's corpus inputs. It is an
    ancestor of HEAD after a merge commit; after a squash merge its content
    lands under a new id, so the commit that first records ``sha`` in the
    results must carry byte-identical inputs instead.
    """
    kind = _git(root, "cat-file", "-t", sha)
    if kind.returncode != 0:
        return None
    if kind.stdout.strip() != "commit":
        return ["not a commit"]
    problems: list[str] = []
    if _git(root, "merge-base", "--is-ancestor", sha, "HEAD").returncode != 0:
        landed = _commit_that_landed(root, sha)
        if landed is None:
            problems.append("not an ancestor, and no commit on HEAD's history records it")
        elif _git(root, "diff", "--quiet", sha, landed, "--", *_CORPUS_INPUTS).returncode != 0:
            problems.append("inputs changed between the recorded commit and the commit that landed it")
    if _git(root, "diff", "--quiet", sha, "HEAD", "--", *_CORPUS_INPUTS).returncode != 0:
        problems.append("inputs changed since the recorded commit")
    if _git(root, "cat-file", "-e", f"{sha}:{_RESULTS}").returncode == 0:
        problems.append("results already present at the recorded commit")
    return problems


def test_corpus_commit_predates_results_when_present() -> None:
    """Regression fix: the recorded commit 684d008 reached main by squash
    merge (#48), so the old ancestor-only check failed on every full clone of
    main. Red on 3188d0a."""
    payload = json.loads(
        (CORPUS / "results" / "verify-corpus-v2.json").read_text(encoding="utf-8"))
    sha = payload["corpus_commit"]
    assert len(sha) == 40
    problems = _preregistration_problems(ROOT, sha)
    if problems is None:
        pytest.skip("corpus commit object is not in this clone")
    assert problems == []


def _squash_repo(tmp_path: Path, landed_cases: str) -> tuple[Path, str]:
    """Branch commit fixes the inputs; a squash commit on main lands results naming it."""
    repo = tmp_path / "repo"
    (repo / "eval" / "verify-corpus-v2" / "cases").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    cases = repo / "eval" / "verify-corpus-v2" / "cases" / "c1.json"
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "prereg")
    cases.write_text("prereg\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "preregister")
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    cases.parent.mkdir(parents=True, exist_ok=True)
    cases.write_text(landed_cases)
    results = repo / _RESULTS
    results.parent.mkdir(parents=True)
    results.write_text(json.dumps({"corpus_commit": sha}))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "squash")
    return repo, sha


def test_squash_landed_preregistration_is_accepted(tmp_path: Path) -> None:
    """Forward guard: identical inputs under a squash commit pass."""
    repo, sha = _squash_repo(tmp_path, "prereg\n")
    assert _preregistration_problems(repo, sha) == []


def test_unrecorded_stray_commit_is_rejected(tmp_path: Path) -> None:
    """Forward guard: a commit that is neither an ancestor nor recorded in HEAD's results fails."""
    repo, _ = _squash_repo(tmp_path, "prereg\n")
    _git(repo, "checkout", "-q", "-b", "stray", "prereg")
    (repo / "stray.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "stray")
    stray = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    assert _preregistration_problems(repo, stray) == [
        "not an ancestor, and no commit on HEAD's history records it",
    ]


def test_squash_that_changed_inputs_is_rejected(tmp_path: Path) -> None:
    """Forward guard: the squash path cannot hide inputs edited after preregistration."""
    repo, sha = _squash_repo(tmp_path, "edited after the results\n")
    assert _preregistration_problems(repo, sha) == [
        "inputs changed between the recorded commit and the commit that landed it",
        "inputs changed since the recorded commit",
    ]