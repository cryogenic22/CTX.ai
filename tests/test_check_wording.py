"""scripts/check_wording.py: what a pull request adds says "emitted" or
"recorded", never that the agent received session context.

Each test builds a throwaway git repository, commits a base and a head,
and runs the script as CI does. The flagged words are built from parts,
so this file adds no line the gate itself would flag.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_wording.py"
STEM = "deliv"
WORDS = {form: STEM + tail for form, tail in (
    ("verb", "er"), ("noun", "ery"), ("plural", "eries"), ("past", "ered"),
    ("third", "ers"), ("ing", "ering"))}


def _git(root: Path, *args: str) -> str:
    env = dict(os.environ,
               GIT_AUTHOR_NAME="Ctx Tester", GIT_AUTHOR_EMAIL="tester@example.com",
               GIT_COMMITTER_NAME="Ctx Tester", GIT_COMMITTER_EMAIL="tester@example.com")
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, env=env, check=True)
    return proc.stdout.strip()


def _repo(tmp_path: Path, base: "dict[str, str]", head: "dict[str, str | None]"):
    """A repository with ``base`` committed, then ``head`` applied (None
    deletes a file). Returns the root and the two commit ids."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    for name, text in base.items():
        (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "base")
    base_sha = _git(root, "rev-parse", "HEAD")
    for name, text in head.items():
        if text is None:
            (root / name).unlink()
        else:
            (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "head")
    return root, base_sha, _git(root, "rev-parse", "HEAD")


def _run(root: Path, base: str, head: str, *extra: str):
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--repo", str(root),
         "--base", base, "--head", head, *extra],
        capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def test_an_added_line_is_flagged(tmp_path):
    root, base, head = _repo(
        tmp_path, {"notes.md": "first line\n"},
        {"notes.md": f"first line\nclean line\nthe hook {WORDS['past']} the brief\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1
    assert f"notes.md:3:10: {WORDS['past']}" in out
    assert "emitted it ('emitted') or the transcript recorded it" in out
    assert "1 finding(s)" in out


@pytest.mark.parametrize("form", sorted(WORDS))
def test_every_form_is_flagged(tmp_path, form):
    root, base, head = _repo(tmp_path, {}, {"a.md": f"x {WORDS[form]} y\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f"a.md:1:3: {WORDS[form]}" in out


@pytest.mark.parametrize("text", [
    "Delivery.EMITTED stays the enum name",          # capitalised enum
    f"a {STEM}erable is a thing to hand over",       # a longer word
    f"un{STEM}ered mail",                            # inside a word
    "the hook emitted it and the transcript recorded it",
])
def test_other_text_is_not_flagged(tmp_path, text):
    root, base, head = _repo(tmp_path, {}, {"a.md": text + "\n"})
    code, out, _ = _run(root, base, head)
    assert code == 0, out
    assert "0 finding(s)" in out


def test_wording_ok_with_a_reason_waives_the_line(tmp_path):
    root, base, head = _repo(tmp_path, {}, {"a.py": (
        f"PARCEL = '{WORDS['noun']} van'  # wording-ok: about parcels\n")})
    code, out, _ = _run(root, base, head)
    assert code == 0, out


def test_wording_ok_without_a_reason_does_not(tmp_path):
    root, base, head = _repo(tmp_path, {}, {"a.py": (
        f"x = '{WORDS['noun']}'  # wording-ok:\n")})
    code, out, _ = _run(root, base, head)
    assert code == 1, out


def test_a_removed_line_is_not_flagged(tmp_path):
    root, base, head = _repo(
        tmp_path, {"a.md": f"keep\nthe {WORDS['noun']} check\n"},
        {"a.md": "keep\n"})
    code, out, _ = _run(root, base, head)
    assert code == 0, out


def test_text_already_on_the_base_is_not_rescanned(tmp_path):
    root, base, head = _repo(
        tmp_path, {"a.md": f"old {WORDS['noun']} line\n"},
        {"a.md": f"old {WORDS['noun']} line\nnew emitted line\n"})
    code, out, _ = _run(root, base, head)
    assert code == 0, out
    assert "1 added line(s) in 1 file(s)" in out


def test_gitattributes_cannot_hide_a_file(tmp_path):
    root, base, head = _repo(
        tmp_path, {".gitattributes": "*.dat binary\n"},
        {"x.dat": f"{WORDS['verb']}\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f"x.dat:1:1: {WORDS['verb']}" in out


def test_pr_title_and_description_are_scanned(tmp_path):
    root, base, head = _repo(tmp_path, {}, {"a.md": "clean\n"})
    title = tmp_path / "title.md"
    body = tmp_path / "body.md"
    title.write_text("fix: count emitted starts\n", encoding="utf-8")
    body.write_text(f"Summary\n\nStarts {WORDS['past']} to the agent.\n",
                    encoding="utf-8")
    code, out, _ = _run(root, base, head, "--pr-title-file", str(title),
                        "--pr-body-file", str(body))
    assert code == 1, out
    assert f"PR description:3:8: {WORDS['past']}" in out
    assert "PR title scanned, PR description scanned" in out


def test_a_flagged_pr_title_fails(tmp_path):
    root, base, head = _repo(tmp_path, {}, {"a.md": "clean\n"})
    title = tmp_path / "title.md"
    title.write_text(f"fix: {WORDS['noun']} count\n", encoding="utf-8")
    code, out, _ = _run(root, base, head, "--pr-title-file", str(title))
    assert code == 1, out
    assert f"PR title:1:6: {WORDS['noun']}" in out


def test_a_pure_rename_adds_no_lines(tmp_path):
    """Regression pin: renaming a file that already holds the word is not
    new text, so it is not flagged again under its new name."""
    text = f"old {WORDS['noun']} line\n" + "".join(f"line {i}\n" for i in range(20))
    root, base, head = _repo(tmp_path, {"old.md": text},
                             {"old.md": None, "new.md": text})
    code, out, _ = _run(root, base, head)
    assert code == 0, out
    assert "0 added line(s)" in out


def test_ci_runs_it_from_the_base_commit_on_title_and_description():
    workflow = (SCRIPT.parent.parent / ".github" / "workflows"
                / "public-hygiene.yml").read_text(encoding="utf-8")
    assert 'git show "${wording}:scripts/check_wording.py"' in workflow
    assert 'wording="${BASE}"' in workflow
    step = workflow.split("- name: Check wording in what this pull request adds", 1)[1]
    assert "if: ${{ !cancelled() }}" in step
    assert "python3 -I /tmp/hygiene-gate/scripts/check_wording.py" in step
    assert "--pr-title-file /tmp/pr_title.md" in step
    assert "--pr-body-file /tmp/pr_body.md" in step
    assert "pull_request.title }}" not in step
    assert "pull_request.body }}" not in step


def test_a_git_failure_exits_2(tmp_path):
    root, _, head = _repo(tmp_path, {}, {"a.md": "clean\n"})
    code, out, err = _run(root, "no-such-commit", head)
    assert code == 2
    assert "cannot run" in err
