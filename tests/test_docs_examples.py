"""Commands and examples in the guides that can be run as written."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ctxpack.agent.checkpoint import run_checkpoint
from tests.test_journal_integrity import _env

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "verify-ci.md").read_text(encoding="utf-8")
LEDGER = ".claude/ctx"


def _blocks(text: str, language: str) -> "list[str]":
    return re.findall(rf"```{language}\n(.*?)```", text, re.S)


def _part(heading: str) -> str:
    """The text under a heading of docs/verify-ci.md, up to the next heading."""
    text = GUIDE.split(f"\n{heading}\n", 1)[1]
    return re.split(r"\n#{2,3} ", text, maxsplit=1)[0]


def _transcript(root: Path, name: str, *said: str) -> Path:
    path = root / f"{name}.jsonl"
    path.write_text("".join(json.dumps({
        "type": "assistant", "sessionId": name,
        "timestamp": f"2026-12-20T10:00:{index:02d}.000Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }) + "\n" for index, text in enumerate(said)), encoding="utf-8")
    return path


def test_readme_marker_examples_are_stored_whole(tmp_path: Path) -> None:
    examples = [line for block in _blocks(README, "text") for line in block.splitlines()
                if line.startswith(("Decision:", "Constraint:"))]
    assert {line.split(":")[0] for line in examples} == {"Decision", "Constraint"}
    run_checkpoint(str(_transcript(tmp_path, "s", *examples)), str(tmp_path / "ctx"))
    gist = (tmp_path / "ctx" / "latest-gist.md").read_text(encoding="utf-8")
    for line in examples:
        assert f"- {line} (turn" in gist


def test_workflow_snippets_read_the_edited_description() -> None:
    snippets = _blocks(GUIDE, "yaml")
    assert any("types: [opened, edited, synchronize, reopened]" in text for text in snippets)
    verify = [text for text in snippets if "ctxpack verify" in text]
    assert len(verify) == 3
    for text in verify:
        assert "--pr-body" in text
        # The description reaches the shell only as an environment variable.
        used = [line.strip() for line in text.splitlines() if "pull_request.body" in line]
        assert used == ["PR_BODY: ${{ github.event.pull_request.body }}"]


@pytest.mark.skipif(sys.platform == "win32", reason="the snippet is for a Linux runner")
def test_evidence_snippet_passes_a_hostile_description_unchanged(tmp_path: Path) -> None:
    script = _part("### Workflow snippet for rollout R2").split("run: |\n", 1)[1].split("```")[0]
    tools = tmp_path / "bin"
    tools.mkdir()
    fake = tools / "ctxpack"
    fake.write_text('#!/bin/sh\nfor a; do printf "%s\\n" "$a"; done > args\n', encoding="utf-8")
    fake.chmod(0o755)
    body = "one-way-ack: `touch owned` $(touch owned) \"; touch owned; ' %s\nlast line"
    shell = shutil.which("bash") or "sh"
    subprocess.run([shell, "-e", "-c", script], cwd=tmp_path, check=True, env={
        **_env(), "PATH": f"{tools}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path),
        "PR_BODY": body, "BASE": "b", "HEAD": "h"})
    assert (tmp_path / "pr_body.md").read_text(encoding="utf-8") == body
    assert not (tmp_path / "owned").exists()
    args = (tmp_path / "args").read_text(encoding="utf-8").splitlines()
    assert args[args.index("--pr-body") + 1] == str(tmp_path / "pr_body.md")


LOCK = f"{LEDGER}.ctxpack.lock"
STORE = "src/cache_store.py"
KEPT = f"Decision: keep the cache in {STORE} because it is shared."
SIMPLER = "### Simpler: keep the ledger out of feature branches"
CHECK = "ctxpack verify --range origin/main..HEAD --block LEDGER_TAMPERED"


class _Parallel:
    """Branches one and two each committed their own session; one has merged."""

    def __init__(self, root: Path) -> None:
        self.root, self.repo, self.env = root, root / "work", _env()
        self.env.update(GIT_EDITOR="true", GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="f@example.test", GIT_COMMITTER_EMAIL="f@example.test")
        self.names = {"<id>.jsonl": str(root / "two.jsonl")}
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.save("base", "Constraint: never store customer emails in the log files.")
        self.origin()
        self.git("switch", "-q", "-c", "one", "main")
        self.save("one", KEPT, code=STORE)
        self.git("switch", "-q", "-c", "two", "main")
        # One session, saved in several commits. The second has only the ledger.
        said = [f"Decision: put job {n} in its own process because it is slow." for n in "abc"]
        for count, code in ((1, "two.txt"), (2, ""), (3, "more.txt")):
            self.save("two", *said[:count], code=code)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "Merge one", "one")
        self.names["<merge-commit>"] = self.git("rev-parse", "HEAD").strip()
        self.origin()
        self.git("switch", "-q", "two")

    def git(self, *args: str, code: int = 0) -> str:
        proc = subprocess.run(["git", *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, encoding="utf-8")
        assert proc.returncode == code, (args, proc.stdout, proc.stderr)
        return proc.stdout

    def origin(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "main")

    def pack(self, name: str, *said: str) -> None:
        run_checkpoint(str(_transcript(self.root, name, *said)), str(self.repo / LEDGER))

    def save(self, name: str, *said: str, code: str = "base.txt") -> None:
        self.pack(name, *said)
        if code:
            (self.repo / code).parent.mkdir(exist_ok=True)
            (self.repo / code).write_text(name + "\n", encoding="utf-8")
        self.git("add", "-A", "--", ".", f":(exclude){LOCK}")
        self.git("commit", "-q", "-m", name)

    def run(self, command: str) -> "subprocess.CompletedProcess[str]":
        words = [self.names.get(word, word) for word in shlex.split(command)]
        if words[0] == "ctxpack":
            words[:1] = [sys.executable, "-m", "ctxpack.cli.main"]
        return subprocess.run(words, cwd=self.repo, env=self.env,
                              capture_output=True, text=True, encoding="utf-8")

    def follow(self, block: str, *, conflicts: str = "", skip: str = "never") -> None:
        for command in block.splitlines():
            if command.startswith(skip) or command == "git fetch origin":
                continue
            proc = self.run(command)
            stopped = bool(conflicts) and command.startswith(conflicts)
            assert (proc.returncode != 0) == stopped, (command, proc.stdout, proc.stderr)

    def tampered(self) -> "list[dict]":
        proc = self.run(CHECK + " --format json")
        rows = [row for row in json.loads(proc.stdout)["findings"]
                if row["code"] == "LEDGER_TAMPERED"]
        assert proc.returncode == (1 if rows else 0), proc.stderr
        return rows

    def sessions(self) -> "list[str]":
        found = self.git("ls-tree", "-r", "--name-only", "HEAD", "--", LEDGER).split()
        return sorted(Path(name).stem[len("session-"):] for name in found
                      if name.endswith(".ctx"))


@pytest.fixture
def work(tmp_path: Path) -> _Parallel:
    made = _Parallel(tmp_path)
    assert made.tampered()
    return made


@pytest.mark.parametrize("transcript", [True, False], ids=["saved-again", "transcript-gone"])
@pytest.mark.parametrize("way", ["merge", "rebase"])
def test_documented_steps_settle_a_parallel_ledger(work, way, transcript) -> None:
    listed = work.run(_blocks(_part("## Parallel pull requests"), "bash")[0].splitlines()[1])
    assert listed.stdout.split() == [f"{LEDGER}/session-two.ctx"]
    skip = "never" if transcript else "ctxpack checkpoint"
    if way == "merge":
        work.follow(_blocks(_part("### Merge"), "bash")[0], conflicts="git merge", skip=skip)
    else:
        start, stop, last = _blocks(_part("### Rebase"), "bash")
        work.follow(start, conflicts="git rebase")
        stops = 0
        while (work.repo / ".git" / "rebase-merge").exists():
            stops += 1
            assert stops <= 3, work.git("status")
            for command in stop.splitlines():
                proc = work.run(command)
                # Only the last line may fail: the rebase stopped on the next commit.
                assert proc.returncode == 0 or command == "git rebase --continue", proc.stderr
        assert stops == 3
        assert "more.txt" in work.git("show", "--stat", "--format=", "HEAD")
        if transcript:
            work.follow(last)
    assert work.git("status", "--porcelain", "-uall") == f"?? {LOCK}\n"
    assert work.tampered() == []
    assert work.sessions() == ["base", "one", *(["two"] if transcript else [])]
    assert all((work.repo / name).exists() for name in (STORE, "two.txt", "more.txt"))
    if transcript:
        gist = (work.repo / LEDGER / "session-two-gist.md").read_text(encoding="utf-8")
        assert all(f"put job {n} in its own process" in gist for n in "abc")


def test_documented_steps_revert_a_merged_pull_request(work) -> None:
    work.git("switch", "-q", "-c", "plain", "main")
    work.git("revert", "--no-edit", "-m", "1", work.names["<merge-commit>"])
    assert work.tampered()
    work.follow(_blocks(_part("### Revert of a merged pull request"), "bash")[0])
    assert work.tampered() == []
    assert work.sessions() == ["base", "one"]
    assert not (work.repo / STORE).exists()


@pytest.mark.parametrize("removal", [False, True], ids=["retraction-only", "removal-stated"])
def test_revert_of_a_named_file_needs_the_documented_removal(work, removal) -> None:
    part = _part("### Revert of a merged pull request")
    stated = _blocks(part, "text")[0].strip()
    assert STORE in stated
    work.git("switch", "-q", "main")
    gist = (work.repo / LEDGER / "session-one-gist.md").read_text(encoding="utf-8")
    fact = re.search(re.escape(KEPT) + r" \(turn \d+, fact (\w+)\)", gist).group(1)
    said = f"Retracted: {fact} - the change was reverted."
    work.save("withdraw", *([f"{said}\n{stated}"] if removal else [said]))
    work.origin()
    work.follow(_blocks(part, "bash")[0], conflicts="git revert")
    proc = work.run("ctxpack verify --ci --range origin/main..HEAD "
                    "--block STALE_IDENTIFIER,LEDGER_TAMPERED --format json")
    stale = [row["evidence"] for row in json.loads(proc.stdout)["findings"]
             if row["code"] == "STALE_IDENTIFIER"]
    assert (proc.returncode, stale) == ((0, []) if removal else (1, [STORE])), proc.stderr


def test_documented_steps_keep_the_ledger_off_a_branch(work) -> None:
    leave_out, take_off, check = _blocks(_part(SIMPLER), "bash")
    assert check.strip() == CHECK
    work.follow(take_off)
    assert work.tampered() == []
    work.git("merge", "-q", "-m", "Update", "origin/main")
    work.pack("three", "Decision: put job three in its own process because it is slow.")
    (work.repo / "three.txt").write_text("three\n", encoding="utf-8")
    work.follow(leave_out)
    work.git("commit", "-q", "-m", "three")
    assert (work.repo / LEDGER / "session-three.ctx").exists()
    assert work.sessions() == ["base", "one"]
    assert (work.git("ls-files", "three.txt", LOCK), work.tampered()) == ("three.txt\n", [])


def test_keeping_both_sides_names_the_documented_steps(work) -> None:
    ours = {name: (work.repo / LEDGER / name).read_bytes()
            for name in ("checkpoints.jsonl", "events.jsonl")}
    work.git("merge", "origin/main", code=1)
    for name, text in ours.items():
        base = work.git("show", f"origin/main:{LEDGER}/{name}").encode()
        rows = text.splitlines(keepends=True)
        added = [row for row in rows if row not in base.splitlines(keepends=True)]
        (work.repo / LEDGER / name).write_bytes(base + b"".join(added))
    work.git("checkout", "--ours", f"{LEDGER}/latest-gist.md")
    work.git("add", "-A")
    work.git("commit", "-q", "--no-edit")
    (row,) = work.tampered()
    assert row["evidence"].startswith("chain break at row")
    assert "'Parallel pull requests' in docs/verify-ci.md" in row["message"]
    assert "\n## Parallel pull requests\n" in GUIDE


def test_decision_in_a_changed_ledger_is_compared_only_when_repeated(work) -> None:
    """Regression pin of the limit in docs/verify-ci.md, "Retracted decisions"."""
    said = "Decision: store customer emails in the log files for support."
    work.git("switch", "-q", "main")
    work.save("late", said)
    args = "ctxpack verify --range origin/main..HEAD --format json"
    assert "CONSTRAINT_CONFLICT" not in work.run(args).stdout
    (work.root / "body.md").write_text(said + "\n", encoding="utf-8")
    work.names["BODY"] = str(work.root / "body.md")
    assert "CONSTRAINT_CONFLICT" in work.run(args + " --pr-body BODY").stdout
