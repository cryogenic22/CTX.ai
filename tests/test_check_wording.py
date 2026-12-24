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

from tests.test_public_hygiene import _commit_tree

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_wording.py"
STEM = "deliv"
WORDS = {form: STEM + tail for form, tail in (
    ("verb", "er"), ("noun", "ery"), ("plural", "eries"), ("past", "ered"),
    ("third", "ers"), ("ing", "ering"))}
ENUM = WORDS["noun"].capitalize()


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


@pytest.mark.parametrize("case", [str.capitalize, str.upper])
@pytest.mark.parametrize("form", sorted(WORDS))
def test_every_capitalised_form_is_flagged(tmp_path, form, case):
    word = case(WORDS[form])
    root, base, head = _repo(tmp_path, {}, {"a.md": f"# {word} check\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f"a.md:1:3: {word}\n" in out


@pytest.mark.parametrize("text", [
    f"`{ENUM}.INJECTED` and ``{ENUM}.EMPTY``",
    f"if outcome is {ENUM}.FAILED:",
    f"`{ENUM}` and ``{ENUM}``",
    f"`core.states.{ENUM}`",
    f"`states.{WORDS['noun']}`",                      # dotted, lowercase
    f"`{ENUM}Log` `{WORDS['past']}_at` `{WORDS['noun'].upper()}_KEY`",
])
def test_an_identifier_is_not_flagged(tmp_path, text):
    """Forward guard: these pass before the match ignores case too, except
    the dotted lowercase name, which was flagged."""
    root, base, head = _repo(tmp_path, {}, {"a.md": text + "\n"})
    code, out, _ = _run(root, base, head)
    assert code == 0, out


@pytest.mark.parametrize("text, word", [
    (f"`{WORDS['past']}` is a claim", WORDS["past"]),  # regression pin
    (f"`{WORDS['noun']}` is a claim", WORDS["noun"]),  # regression pin
    (f"`{WORDS['past'].capitalize()}` is a claim", WORDS["past"].capitalize()),
    (f"`{WORDS['past'].upper()}` is a claim", WORDS["past"].upper()),
    (f"`{ENUM} check`", ENUM),                         # prose in backticks
    (f"`a.b` {ENUM} `c.d`", ENUM),                     # between two spans
    (f"see {ENUM}.", ENUM),                            # end of a sentence
    (f"{ENUM}.Then it stops", ENUM),                   # no space after it
    (f"`the {WORDS['noun']} in a.md`", WORDS["noun"]),  # regression pin
    (f"{ENUM}.INJECTED is not {WORDS['noun']}", WORDS["noun"]),  # pin
    (f"```{ENUM}```", ENUM),                           # a fence, not a span
    (f"``{ENUM}```", ENUM),                            # unequal backticks
    (f"```{ENUM}``", ENUM),
    (f"{ENUM.upper()}.THEN it stops", ENUM.upper()),   # not the enum's name
])
def test_a_word_that_is_not_an_identifier_is_still_flagged(tmp_path, text, word):
    """The rows marked "pin" are regression pins: a lowercase word stays
    flagged in backticks and beside an exempt name. The rest are new."""
    root, base, head = _repo(tmp_path, {}, {"a.md": text + "\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f": {word}\n" in out
    assert "1 finding(s)" in out


@pytest.mark.parametrize("text, column, word", [
    (f"_{WORDS['past']}_", 2, WORDS["past"]),
    (f"_{WORDS['past'].capitalize()}_.", 2, WORDS["past"].capitalize()),
    (f"__{WORDS['past'].upper()}__ to the agent", 3, WORDS["past"].upper()),
    (f"_{WORDS['past']} to the agent_", 2, WORDS["past"]),
    (f"so _the text was {WORDS['past']}_", 18, WORDS["past"]),
    (f"__one _{WORDS['past']}_ two__", 8, WORDS["past"]),
])
def test_underscore_emphasis_does_not_hide_the_word(tmp_path, text, column, word):
    root, base, head = _repo(tmp_path, {}, {"a.md": text + "\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f"a.md:1:{column}: {word}\n" in out
    assert "1 finding(s)" in out


@pytest.mark.parametrize("text", [
    f"def _{WORDS['verb']}(self, row_id):",
    f"for _{WORDS['past']}, _ in rows:",
    f"x_{WORDS['past']}_ = 1",
    f"_{WORDS['past']}, row_id, id_ = row",
    f"`_{WORDS['past']}_` and `__{WORDS['noun']}__`",
    f"`_{WORDS['noun']} or a_ b` and `a _b or {WORDS['noun']}_`",
    f"_ {WORDS['noun']}_ and _{WORDS['noun']} _",       # a space inside the mark
    f"_{ENUM}.INJECTED_",
])
def test_an_underscore_in_a_name_is_not_emphasis(tmp_path, text):
    """Forward guard: these pass before emphasis is read too."""
    root, base, head = _repo(tmp_path, {}, {"a.md": text + "\n"})
    code, out, _ = _run(root, base, head)
    assert code == 0, out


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


@pytest.mark.parametrize("name, shown", [
    ('q"x.md', 'q"x.md'), ("back\\slash.md", "back\\slash.md"),
    ("two\nlines.md", "two\\nlines.md"), ("caf\u00e9.md", "caf\u00e9.md"),
    ("sp ace.md", "sp ace.md")])
def test_a_file_name_git_quotes_does_not_hide_the_file(tmp_path, name, shown):
    """Red on 1313147: the first four were skipped (git quotes non-ASCII
    names too by default); the last was printed with git's trailing tab."""
    root, base, _ = _repo(tmp_path, {}, {})
    head = _commit_tree(root, base, {name: f"x {WORDS['noun']}\n"})
    code, out, _ = _run(root, base, head)
    assert code == 1, out
    assert f"{shown}:1:3: {WORDS['noun']}\n" in out
    assert "1 added line(s) in 1 file(s)" in out


def test_it_runs_from_the_files_the_workflow_copies(tmp_path):
    """Forward guard: CI loads the gate as five files in a directory of its
    own, so an import of anything else would stop it."""
    repo_root = SCRIPT.parent.parent
    gate = tmp_path / "gate"
    for rel in ("scripts/check_public_hygiene.py", "scripts/check_wording.py",
                "ctxpack/core/artifact_privacy.py"):
        (gate / rel).parent.mkdir(parents=True, exist_ok=True)
        (gate / rel).write_bytes((repo_root / rel).read_bytes())
    for rel in ("ctxpack/__init__.py", "ctxpack/core/__init__.py"):
        (gate / rel).write_text("", encoding="utf-8")
    root, base, head = _repo(tmp_path, {}, {"a.md": f"x {WORDS['noun']}\n"})
    names = tmp_path / "names.hmac"
    names.write_text("", encoding="utf-8")
    for script, extra, code in (("check_wording.py", [], 1),
                                ("check_public_hygiene.py", ["--names", str(names)], 0)):
        proc = subprocess.run(
            [sys.executable, "-I", str(gate / "scripts" / script), "--repo", str(root),
             "--base", base, "--head", head, *extra],
            capture_output=True, text=True, check=False, cwd=tmp_path)
        assert proc.returncode == code, proc.stderr
