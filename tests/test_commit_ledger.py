"""commit-ledger stages only the ledger and uses a fixed message."""

from __future__ import annotations

import os
import subprocess

from ctxpack.agent.commit_ledger import commit_message
from ctxpack.agent.prompt_wrap import ledger_head_hash
from ctxpack.cli.main import main


def _git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", repo, *args],
        check=check, capture_output=True, text=True, encoding="utf-8",
    )


def _init(repo):
    os.makedirs(repo)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev Example")
    _git(repo, "config", "commit.gpgsign", "false")
    readme = os.path.join(repo, "README")
    with open(readme, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("hi\n")
    _git(repo, "add", "README")
    _git(repo, "commit", "-m", "init")


def test_commit_ledger_message_is_the_head_and_leaves_other_files(tmp_path, capsys):
    repo = str(tmp_path / "repo")
    _init(repo)
    ledger = os.path.join(repo, "ctx")
    os.makedirs(ledger)
    with open(os.path.join(ledger, "a.txt"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("A\n")
    with open(os.path.join(repo, "other.txt"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("nope\n")
    assert main(["commit-ledger", "--ledger", ledger, "--repo", repo]) == 0
    out = capsys.readouterr().out
    head = ledger_head_hash(ledger)
    message = commit_message(head)
    assert out == "commit-ledger: committed\n" + message
    assert "Date" not in message
    shown = _git(repo, "show", "--name-only", "--format=%B", "HEAD").stdout
    assert shown.startswith(message)
    assert "ctx/a.txt" in shown.replace("\\", "/")
    assert "other.txt" not in shown.split("\n\n")[-1]
    status = _git(repo, "status", "--porcelain").stdout
    assert "other.txt" in status
    assert main(["commit-ledger", "--ledger", ledger, "--repo", repo]) == 0
    assert capsys.readouterr().out == "commit-ledger: clean\n"


def test_commit_ledger_rejects_a_path_outside_the_repo(tmp_path, capsys):
    repo = str(tmp_path / "repo")
    _init(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    assert main(["commit-ledger", "--ledger", str(outside), "--repo", repo]) == 1
    err = capsys.readouterr().err
    assert "outside the repository" in err
