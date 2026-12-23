"""Can-fail guard for the public-hygiene gate (scripts/check_public_hygiene.py).

The boundary: nothing a pull request adds to public CTX.ai may carry a
home-directory path with a real user name, root's home, a Claude Code
scratch path, a session link or id, or a private name. Files already on
the base branch are out of scope.

Every leak-shaped string below is assembled at runtime, so this file's own
lines never trip the gate when it scans the pull request that adds them.
The test key is synthetic and exists only here.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import check_public_hygiene as gate_module  # noqa: E402
from check_public_hygiene import (  # noqa: E402
    BINARY_NOT_ALLOWED,
    KEY_ENV,
    GateError,
    key_check_line,
    load_names,
    main as gate_main,
    name_key_from_env,
    run,
)

from ctxpack.core.artifact_privacy import (  # noqa: E402
    FICTIONAL_HOME_USERS,
    NAME_HASH_PREFIX,
    PUBLIC_ENCODED_HOME,
    PUBLIC_HOME_PATH,
    PUBLIC_PRIVATE_NAME,
    PUBLIC_ROOT_HOME,
    PUBLIC_SCRATCH,
    PUBLIC_SESSION_ID,
    PUBLIC_SESSION_URL,
    private_name_hash,
    scan_public_line,
)

S = "/"
B = "\\"
FAKE_USER = "quokka" + "leak"
HOME = S + "home" + S + FAKE_USER + S + "proj" + S + "notes.md"
MAC_HOME = S + "Users" + S + FAKE_USER + S + "code"
WIN_HOME = "C:" + B + "Users" + B + FAKE_USER + B + "repo"
ROOT_HOME = " " + S + "root" + S + ".claude" + S + "projects"
SCRATCH = S + "tmp" + S + "claude-" + "0" + S + "s" + S + "x"
ENCODED = "-home-" + FAKE_USER + "-proj"
MAC_ENCODED = "-Users-" + FAKE_USER + "-proj"
WIN_ENCODED = "C--Users-" + FAKE_USER + "-Documents-x"
WSL_ENCODED = "-mnt-c-Users-" + FAKE_USER + "-proj"
SESSION_ID = "session" + "_01" + "Kq7" * 8
SESSION_URL = "https://claude.ai/code/" + SESSION_ID
FAKE_NAME = "zebra" + "-quartz"
TEST_KEY_TEXT = "test-only-key-" + "0123456789abcdef" * 2
TEST_KEY = TEST_KEY_TEXT.encode("utf-8")
OTHER_KEY = ("other-key-" + "fedcba9876543210" * 2).encode("utf-8")


def _git(root: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Ctx Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Ctx Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_AUTHOR_DATE": "2026-01-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-15T00:00:00Z",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    proc = subprocess.run(["git", "-C", str(root), *args], env=env,
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _commit(root: Path, files: "dict[str, str | bytes]", message: str = "change") -> str:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _names_file(path: Path, key: bytes = TEST_KEY) -> Path:
    path.write_text("# test names\n" + key_check_line(key) + "\n"
                    + private_name_hash(FAKE_NAME, key) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV, TEST_KEY_TEXT)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    base = _commit(root, {"README.md": "hello\n"}, "base")
    return root, base, _names_file(tmp_path / "names.hmac")


def _gate(root: Path, base: str, head: str, names: Path, *extra: str) -> int:
    return gate_main(["--repo", str(root), "--base", base, "--head", head,
                      "--names", str(names), *extra])


def _categories(root, base, head, names, body=None, title=None, key=TEST_KEY):
    findings, _ = run(str(root), base, head, names, body, title, key)
    return {(f.where, f.category) for f in findings}


# ── the line matcher ──

@pytest.mark.parametrize("text,category", [
    ("see " + HOME, PUBLIC_HOME_PATH),
    ("cd " + MAC_HOME, PUBLIC_HOME_PATH),
    ("exe = " + WIN_HOME, PUBLIC_HOME_PATH),
    ("transcript at" + ROOT_HOME, PUBLIC_ROOT_HOME),
    ("scratch " + SCRATCH, PUBLIC_SCRATCH),
    ("link " + SESSION_URL, PUBLIC_SESSION_URL),
    ("trailer: " + SESSION_ID, PUBLIC_SESSION_ID),
    ("https://claude.ai/" + "chat/" + "0f" * 16, PUBLIC_SESSION_URL),
    ("https://chatgpt.com/" + "codex/" + "tasks/x", PUBLIC_SESSION_URL),
])
def test_each_category_is_caught(text, category):
    assert category in {c for c, _ in scan_public_line(text)}


@pytest.mark.parametrize("text", [
    "plain code, no paths",
    S + "home" + S + "dev" + S + "repo",            # fictional fixture user
    S + "home" + S + "runner" + S + "work" + S + "x",  # GitHub Actions runner
    "@app.post(\"" + S + "users" + S + "{uid}\")",      # a REST route
    S + "home" + S + "<user>" + S + "x",               # a placeholder
    S + "home" + S + "$USER" + S + "x",                # a variable
    "_Generated by [Claude Code](https://claude.ai/code)_",  # product link
    "https://example.com" + S + "home" + S + "someone" + S,  # inside a URL
    "b\"class C:\\n\" and b'\\\\n---\\\\n'",          # old false alarms
    S + "tmp" + S + "ctx-venv" + S + "bin" + S + "ctxpack",  # ordinary tmp path
])
def test_ordinary_text_passes(text):
    assert scan_public_line(text) == []


@pytest.mark.parametrize("text,column", [
    (ENCODED, 1),
    ("dir " + MAC_ENCODED, 5),
    ("in " + WIN_ENCODED + B + "memory", 4),
    ("in " + WIN_ENCODED.lower() + S + "memory", 4),
    ("(" + WSL_ENCODED + ")", 2),
    ("projects" + S + "-home-" + FAKE_USER + S + "x.jsonl", 10),
    ("$HOME" + S + ".claude" + S + "projects" + S + WIN_ENCODED, 24),
    (S + "tmp" + S + "claude-" + "1000" + S + ENCODED + S + "abc", 18),
    ("-home-" + "-" + FAKE_USER + "-proj", 1),   # a name starting "_" or "."
    ("-home-" + FAKE_USER + ".x-proj", 1),
    # After a newline escape, as in a directory listing kept in JSON.
    (B + "n" + ENCODED, 3), (B + "r" + B + "n" + WIN_ENCODED, 5),
    (B + "t" + MAC_ENCODED, 3),
    # Ordinary text of the same shape, a known cost (see AGENTS.md).
    ("-home-" + "price-index", 1), ("-Users-" + "guide", 1),
])
def test_encoded_project_directory_is_caught(text, column):
    """Red on f383f5b: the gate knew only paths with real separators."""
    assert (PUBLIC_ENCODED_HOME, column) in scan_public_line(text)


@pytest.mark.parametrize("text", [
    "ls ~" + FAKE_USER + S + "x", "'~" + FAKE_USER + B + "x'",
    "import the keys from '~" + FAKE_USER + S + "x'",
    "done" + B + "n~" + FAKE_USER + S + "x",
    "~n" + S + "keys.md", "~half" + S + "day" + S + "x",
    "~half" + S + "day.txt", "~half" + S + "day-x",
    "~half" + S + "day" + S, "~half" + S + "day" + S + ".x",
    "~dozen" + S + "request",   # not a unit of time
    "~max" + S + "min",   # ordinary text, a known cost (see AGENTS.md)
])
def test_another_users_home_in_tilde_form_is_caught(text):
    """Red on f383f5b: only the expanded home directory was a finding."""
    assert PUBLIC_HOME_PATH in {c for c, _ in scan_public_line(text)}


@pytest.mark.parametrize("text", [
    "working from-home-office today", "a work-from-home-office-day plan",
    "run --home-dir x", "run --home-dir-path x", "run -home-dir x",
    "-users-file-path x", "the end-users-guide-v2 page",
    "vac--users-of-it",
    "-home-dev-proj", "C--Users-dev-proj", S + "-home-runner" + S + "x",
    "-home-<name>-proj", "-Users-$USER-proj", "C--Users-{user}-x",
    "https://example.com/" + "-home-" + "page-one",
    "see ~/notes and ~" + B + "notes", "~dev" + S + "x", "~<name>" + S + "x",
    "HEAD~1/x", "~5/day", "~10k/month", "~~old/new~~", "PROGRA~A" + B + "x",
    "~half/day", "at ~Twice/week.", "~n/2", "about ~n/k, or less",
    "import '~bootstrap/scss/variables' first", '@import "~pkg/a.css";',
    '{"t": "@import ' + B + '"~' + "pkg/a.css" + B + '""}',
    "@use '~pkg/a'", "require('~pkg/a.css')", "src: url(~pkg/a.woff)",
    # Read as a flag, so a bare home directory is missed here (known).
    "`-home-dir`",
    "npm ~1.2.3", "about ~max tokens", "example.com" + S + "~docs" + S,
    # What the gate sees when it reads an image as text.
    (b"\x89\xf1 ~Vc" + b"/\xff").decode("utf-8", "replace"),
])
def test_prose_flags_and_fictional_users_are_not_encoded_names(text):
    """Forward guard: bounds what the encoded and tilde patterns may hit;
    the parent commit had neither."""
    assert scan_public_line(text) == []


@pytest.mark.parametrize("text", [
    "import Foo from '~pkg/Foo'", "import useFoo from '~pkg/x';",
    "Decision: import Foo from '~pkg/Foo' in every page.",
    "import type Foo from '~pkg/x'",
    'import { a, b as c } from "~pkg/x"', "import {a} from'~pkg/x'",
    "import type { A } from '~pkg/x'", "import foo, { a } from '~pkg/x'",
    "import * as foo from '~pkg/x'", "import foo, * as bar from '~pkg/x'",
    "export { a } from '~pkg/x'", "export * from '~pkg/x'",
    "export * as foo from '~pkg/x'", "export type { A } from '~pkg/x'",
    "} from '~" + "pkg/x';",   # the last line of a clause over several lines
    '{"t": "import Foo from ' + B + '"~' + "pkg/x" + B + '""}',
    "import { " + "aLongName, " * 15 + "b } from '~pkg/x'",
    "import('~pkg/x')", "await import( '~pkg/x' )",
    "~four/week", "~ten/day", "~few/week", "~several/hour", "~ten/second",
    "~forty/minute", "~some/month", "~ninety/year",
])
def test_es_imports_and_spelled_out_rates_pass(text):
    """Red on c344750, which knew no import with "from" or "import(" and
    only a short list of number words."""
    assert scan_public_line(text) == []


@pytest.mark.parametrize("text", [
    "@forward '~pkg/a'", "@forward" + " " * 12 + "'~" + "pkg/a'",
])
def test_forwarded_package_passes(text):
    """Regression pin: c344750 allowed this without a test."""
    assert scan_public_line(text) == []


@pytest.mark.parametrize("before", [
    "import the keys from '", "import keys from '", "import SSH from '",
    "Import Keys from '", "import all Keys from '", "copy {keys} from '",
    "import the {keys} from '", "import * from '", "export keys from '",
    "import { a } and copy from '", "import Foo from ",
    # Real imports, a known cost (see AGENTS.md).
    "composes: a from '", "@import (reference) '", "@import '~dev/b', '",
])
def test_prose_near_an_import_does_not_hide_a_name(before):
    """Forward guard: bounds the import exemption; c344750 caught these."""
    text = before + "~" + FAKE_USER + S + "x'"
    assert PUBLIC_HOME_PATH in {c for c, _ in scan_public_line(text)}


def test_encoded_name_in_a_diff_fails_the_gate_without_echo(repo, capsys):
    """Red on f383f5b, whose gate reported the diff clean."""
    root, base, names = repo
    head = _commit(root, {"notes.md": "in " + ENCODED + S + "abc\n"})
    assert _gate(root, base, head, names) == 1
    out = capsys.readouterr().out
    assert "notes.md:1:4: " + PUBLIC_ENCODED_HOME in out
    assert FAKE_USER not in out


def test_private_names_match_by_keyed_hash_only():
    hashes = frozenset({private_name_hash(FAKE_NAME, TEST_KEY)})
    assert scan_public_line("the " + FAKE_NAME + " repo", hashes, TEST_KEY) == [
        (PUBLIC_PRIVATE_NAME, 5)]
    assert scan_public_line("see " + FAKE_NAME.upper() + "-notes", hashes, TEST_KEY)
    pair = frozenset({private_name_hash("zebra quartz", TEST_KEY)})
    assert scan_public_line("a Zebra Quartz idea", pair, TEST_KEY)
    assert scan_public_line("zebra alone", hashes, TEST_KEY) == []
    assert scan_public_line("the " + FAKE_NAME + " repo") == []
    # The same entries under another key match nothing.
    assert scan_public_line("the " + FAKE_NAME + " repo", hashes, OTHER_KEY) == []


def test_a_name_hash_cannot_be_checked_without_the_key():
    """Round 2 item 1: the stored value is keyed, so a reader who guesses
    the name cannot confirm it with a plain sha256."""
    entry = private_name_hash(FAKE_NAME, TEST_KEY)
    assert entry.startswith(NAME_HASH_PREFIX)
    plain = hashlib.sha256(FAKE_NAME.encode("utf-8")).hexdigest()
    assert plain not in entry
    assert entry != private_name_hash(FAKE_NAME, OTHER_KEY)
    assert entry == private_name_hash("  " + FAKE_NAME.upper(), TEST_KEY)
    with pytest.raises(ValueError):
        private_name_hash(FAKE_NAME, b"")
    with pytest.raises(ValueError):
        scan_public_line("text", frozenset({entry}))


def test_report_never_carries_the_matched_text():
    rows = scan_public_line("see " + HOME + " and " + SESSION_URL)
    assert all(isinstance(col, int) for _, col in rows)
    assert FAKE_USER not in repr(rows)


def test_fictional_allowlist_covers_the_e6a_fixture_users():
    """Regression pin: the gate's allowlist holds every fictional user the
    E-6A fixture gate allows, so the two lists cannot drift apart."""
    tree = ast.parse((REPO / "tests" / "test_fixture_privacy.py").read_text(encoding="utf-8"))
    e6a = next(ast.literal_eval(node.value) for node in ast.walk(tree)
               if isinstance(node, ast.Assign)
               and any(getattr(t, "id", "") == "ALLOWED_FICTIONAL_USERS" for t in node.targets))
    assert set(e6a) <= FICTIONAL_HOME_USERS
    assert FICTIONAL_HOME_USERS - set(e6a) == {"runner"}


# ── the gate over a real git range ──

def test_clean_diff_passes(repo, capsys):
    root, base, names = repo
    head = _commit(root, {"src/app.py": "print('hello')\n"}, "add app")
    assert _gate(root, base, head, names) == 0
    out = capsys.readouterr().out
    assert "1 added line(s) in 1 file(s), 1 commit message(s)" in out
    assert "private-name check checked (1 listed); 0 finding(s)" in out


def test_fake_local_path_fails_and_is_not_echoed(repo, capsys):
    root, base, names = repo
    head = _commit(root, {"docs/setup.md": "ok\nclone into " + HOME + "\n"}, "add setup")
    assert _gate(root, base, head, names) == 1
    out = capsys.readouterr().out
    assert f"docs/setup.md:2:12: {PUBLIC_HOME_PATH}" in out
    assert FAKE_USER not in out


def test_existing_content_is_not_scanned(repo):
    """Files already on the base branch are out of scope, so today's main
    passes: a leak at base plus a clean change is clean."""
    root, _, names = repo
    base = _commit(root, {"old/ledger.jsonl": HOME + "\n"}, "old leak")
    head = _commit(root, {"old/ledger.jsonl": HOME + "\nclean line\n"}, "append clean")
    assert _gate(root, base, head, names) == 0


def test_a_rename_carries_no_new_lines(repo):
    root, _, names = repo
    base = _commit(root, {"a/old.txt": "x\n" * 20 + HOME + "\n"}, "old leak")
    _git(root, "mv", "a/old.txt", "a/new.txt")
    _git(root, "commit", "-q", "-m", "rename")
    head = _git(root, "rev-parse", "HEAD")
    assert _gate(root, base, head, names) == 0


@pytest.mark.parametrize("rel", [".claude/ctx/events.jsonl", ".ctx/contract.json"])
def test_ledger_and_contract_files_are_scanned(repo, rel):
    root, base, names = repo
    head = _commit(root, {rel: '{"cwd": "' + HOME + '"}\n'}, "bank")
    assert (rel, PUBLIC_HOME_PATH) in _categories(root, base, head, names)


def test_commit_messages_are_scanned(repo):
    root, base, names = repo
    head = _commit(root, {"src/a.py": "x = 1\n"}, "change\n\nClaude-Session: " + SESSION_URL)
    found = _categories(root, base, head, names)
    assert {cat for where, cat in found if where.startswith("commit ")} == {
        PUBLIC_SESSION_URL, PUBLIC_SESSION_ID}


def test_pr_description_is_scanned(repo, tmp_path):
    root, base, names = repo
    head = _commit(root, {"src/a.py": "x = 1\n"})
    body = tmp_path / "body.md"
    body.write_text("## Summary\n\nnotes in " + SCRATCH + "\n", encoding="utf-8")
    assert ("PR description", PUBLIC_SCRATCH) in _categories(root, base, head, names, str(body))
    assert _gate(root, base, head, names, "--pr-body", str(body)) == 1


def test_new_file_path_with_a_private_name_fails(repo):
    root, base, names = repo
    head = _commit(root, {"docs/" + FAKE_NAME + "-notes.md": "clean\n"}, "add notes")
    assert ("docs/" + FAKE_NAME + "-notes.md", PUBLIC_PRIVATE_NAME) in _categories(
        root, base, head, names)


def test_content_that_looks_like_a_header_is_still_content(repo):
    """An added line whose text starts "++ b/" must be scanned as content,
    not mistaken for a diff header."""
    root, base, names = repo
    head = _commit(root, {"x.txt": "first\n++ b/" + HOME + "\n"}, "tricky")
    assert ("x.txt", PUBLIC_HOME_PATH) in _categories(root, base, head, names)


def test_pr_title_is_scanned(repo, tmp_path, capsys):
    """Round 2 item 3: the title becomes the squash commit subject."""
    root, base, names = repo
    head = _commit(root, {"src/a.py": "x = 1\n"})
    title = tmp_path / "title.md"
    title.write_text("fix: see " + SESSION_URL + "\n", encoding="utf-8")
    assert ("PR title", PUBLIC_SESSION_URL) in _categories(
        root, base, head, names, title=str(title))
    assert _gate(root, base, head, names, "--pr-title", str(title)) == 1
    assert "PR title scanned" in capsys.readouterr().out


# ── binary content (round 2 item 2) ──

def test_nul_bytes_outside_the_allowlist_fail(repo, capsys):
    root, base, names = repo
    head = _commit(root, {"img.bin": b"\x00\x01" + HOME.encode() + b"\x00"}, "binary")
    assert _gate(root, base, head, names) == 1
    out = capsys.readouterr().out
    assert f"img.bin:0:0: {BINARY_NOT_ALLOWED}" in out
    assert FAKE_USER not in out


def test_utf16_text_fails_rather_than_passing_unread(repo):
    root, base, names = repo
    head = _commit(root, {"docs/notes.md": ("clone into " + HOME + "\n").encode("utf-16")})
    assert ("docs/notes.md", BINARY_NOT_ALLOWED) in _categories(root, base, head, names)


def test_a_text_file_that_gains_nul_bytes_fails(repo):
    root, _, names = repo
    base = _commit(root, {"notes.txt": "plain\n"}, "text")
    head = _commit(root, {"notes.txt": b"plain\n\x00\n"}, "nul")
    assert ("notes.txt", BINARY_NOT_ALLOWED) in _categories(root, base, head, names)


@pytest.mark.parametrize("attributes", [
    "*.txt -diff\n", "*.txt binary\n", "*.txt diff=hidden\n"])
def test_gitattributes_in_the_same_pr_cannot_hide_text(repo, attributes):
    root, base, names = repo
    head = _commit(root, {".gitattributes": attributes,
                          "notes.txt": "clone into " + HOME + "\n"}, "attributes")
    assert ("notes.txt", PUBLIC_HOME_PATH) in _categories(root, base, head, names)


def test_an_allowlisted_binary_is_listed_and_its_bytes_still_scanned(repo, capsys):
    root, base, names = repo
    head = _commit(root, {"fig/plot.png": b"\x89PNG\x00\x01\n" + HOME.encode() + b"\n"},
                   "figure")
    found = _categories(root, base, head, names)
    assert ("fig/plot.png", BINARY_NOT_ALLOWED) not in found
    assert ("fig/plot.png", PUBLIC_HOME_PATH) in found
    _gate(root, base, head, names)
    assert "binary file on the allowlist, scanned as text: fig/plot.png" in (
        capsys.readouterr().out)


def test_a_binary_summary_from_git_fails_closed(repo, monkeypatch):
    """-a means git never prints "Binary files ... differ". If it ever
    does, the file went unread, so the gate must stop, not pass."""
    root, base, names = repo
    head = _commit(root, {"a.txt": "x\n"})
    real = gate_module._git

    def fake(repo_path, *args):
        out = real(repo_path, *args)
        if args and args[0] == "diff" and "-a" in args:
            out += "diff --git a/b.bin b/b.bin\nBinary files /dev/null and b/b.bin differ\n"
        return out

    monkeypatch.setattr(gate_module, "_git", fake)
    with pytest.raises(GateError):
        run(str(root), base, head, names, name_key=TEST_KEY)


def test_output_is_deterministic(repo, capsys):
    root, base, names = repo
    head = _commit(root, {"b.md": SESSION_URL + "\n", "a.md": HOME + "\n" + SCRATCH + "\n"})
    _gate(root, base, head, names)
    first = capsys.readouterr().out
    _gate(root, base, head, names)
    assert capsys.readouterr().out == first
    keys = [(m.group(1), int(m.group(2)), int(m.group(3)))
            for m in re.finditer(r"(?m)^([ab]\.md):(\d+):(\d+): ", first)]
    assert keys == sorted(keys) and len(keys) == 4


# ── failing closed ──

def test_an_unknown_revision_fails_closed(repo, capsys):
    root, base, names = repo
    assert _gate(root, base, "f" * 40, names) == 2
    assert "cannot run" in capsys.readouterr().err


def test_missing_range_fails_closed(repo):
    root, _, names = repo
    assert gate_main(["--repo", str(root), "--names", str(names)]) == 2


def test_names_file_must_hold_keyed_hashes_only(tmp_path):
    bad = tmp_path / "names.hmac"
    for text in (
        FAKE_NAME + "\n",                                          # a plain name
        hashlib.sha256(FAKE_NAME.encode()).hexdigest() + "\n",     # a plain sha256
        private_name_hash(FAKE_NAME, TEST_KEY) + "\n",             # no key-check line
        key_check_line(TEST_KEY) + "\n" + key_check_line(TEST_KEY) + "\n",
    ):
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(GateError):
            load_names(bad)
    with pytest.raises(GateError):
        load_names(tmp_path / "missing")


def test_committed_names_file_holds_no_unkeyed_value():
    """Forward guard (round 2 item 1): the committed list loads, which
    means every value in it is keyed. It holds no entries yet; the owner
    adds them with the key."""
    path = REPO / ".github" / "public-hygiene-names.hmac"
    load_names(path)
    assert not re.search(r"(?m)^[0-9a-f]{64}$", path.read_text(encoding="utf-8"))
    assert not (REPO / ".github" / "public-hygiene-names.sha256").exists()


def test_missing_key_reports_unavailable_and_other_checks_still_run(
        repo, monkeypatch, capsys):
    root, base, names = repo
    monkeypatch.delenv(KEY_ENV)
    head = _commit(root, {"docs/" + FAKE_NAME + ".md": "clone into " + HOME + "\n"})
    assert _gate(root, base, head, names) == 1
    out = capsys.readouterr().out
    assert f"docs/{FAKE_NAME}.md:1:12: {PUBLIC_HOME_PATH}" in out
    assert PUBLIC_PRIVATE_NAME not in out
    assert f"private-name check unavailable ({KEY_ENV} is not set)" in out
    assert "::warning::" not in out
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _gate(root, base, head, names)
    assert "::warning::public hygiene: private-name check unavailable" in (
        capsys.readouterr().out)


def test_a_key_that_does_not_match_the_names_file_fails_closed(repo, monkeypatch, capsys):
    root, base, names = repo
    monkeypatch.setenv(KEY_ENV, OTHER_KEY.decode())
    head = _commit(root, {"a.txt": "x\n"})
    assert _gate(root, base, head, names) == 2
    assert "does not match" in capsys.readouterr().err


def test_a_short_key_fails_closed(repo, monkeypatch):
    root, base, names = repo
    monkeypatch.setenv(KEY_ENV, "short")
    head = _commit(root, {"a.txt": "x\n"})
    assert _gate(root, base, head, names) == 2
    assert name_key_from_env({KEY_ENV: "  " + TEST_KEY_TEXT + "\n"}) == TEST_KEY
    assert name_key_from_env({}) is None


def test_hash_name_needs_the_key_and_prints_only_the_entry(monkeypatch, capsys):
    monkeypatch.delenv(KEY_ENV, raising=False)
    assert gate_main(["--hash-name", FAKE_NAME]) == 2
    assert capsys.readouterr().out == ""
    monkeypatch.setenv(KEY_ENV, TEST_KEY_TEXT)
    assert gate_main(["--hash-name", "  " + FAKE_NAME.upper() + " "]) == 0
    assert capsys.readouterr().out.strip() == private_name_hash(FAKE_NAME, TEST_KEY)
    assert gate_main(["--key-check"]) == 0
    assert capsys.readouterr().out.strip() == key_check_line(TEST_KEY)


def test_workflow_never_puts_the_pr_title_or_description_in_env():
    """Actions prints a step's ``env:`` values in the public log, so a
    title or description passed that way would repeat a leak there. The
    workflow must read both from the event payload file instead."""
    workflow = (REPO / ".github" / "workflows" / "public-hygiene.yml").read_text(
        encoding="utf-8")
    assert "pull_request.body }}" not in workflow
    assert "pull_request.title }}" not in workflow
    assert "GITHUB_EVENT_PATH" in workflow
    assert "--pr-title /tmp/pr_title.md" in workflow
    assert "--pr-body /tmp/pr_body.md" in workflow


def test_workflow_passes_the_key_only_as_a_secret():
    workflow = (REPO / ".github" / "workflows" / "public-hygiene.yml").read_text(
        encoding="utf-8")
    assert "CTX_HYGIENE_KEY: ${{ secrets.CTX_HYGIENE_KEY }}" in workflow
    assert ":.github/public-hygiene-names.hmac" in workflow
    assert "names.sha256" not in workflow
