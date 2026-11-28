"""Code map built from the structural graph, byte-stable across hash seeds."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ctxpack.agent.brief import brief, brief_result
from ctxpack.agent.checkpoint import run_checkpoint
from ctxpack.cli.main import main
from ctxpack.core.tokens import count_budget


def _entry(role, content, sid="44444444-d", ts="2026-10-04T10:00:00Z"):
    if role == "assistant" and isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "type": role,
        "sessionId": sid,
        "timestamp": ts,
        "isSidechain": False,
        "isMeta": False,
        "cwd": ".",
        "message": {"role": role, "content": content},
    }


def _pack(tmp_path, rows, ledger="ctx"):
    path = tmp_path / "session.jsonl"
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    out = tmp_path / ledger
    out.parent.mkdir(parents=True, exist_ok=True)
    run_checkpoint(str(path), str(out), as_of="2026-10-04")
    return str(out)


_PY = '''\
class Retry:
    def run(self) -> None:
        return None


def retry(n: int) -> int:
    return n


def folded(
    alpha: int,
    beta: int,
) -> int:
    return alpha
'''

_TSX = '''\
export function Card(title: string) {
  return <div>{title}</div>;
}

export function useTitle(value: string) {
  return value;
}

export class Panel {
  label(): string {
    return "ok";
  }
}

export type Id = string;
'''


def _write_pair(root):
    src = root / "src"
    web = root / "web"
    src.mkdir(parents=True, exist_ok=True)
    web.mkdir(parents=True, exist_ok=True)
    (src / "retry.py").write_text(_PY, encoding="utf-8")
    (web / "Card.tsx").write_text(_TSX, encoding="utf-8")


def _touch(root, rel):
    return {
        "type": "tool_use",
        "name": "Edit",
        "input": {"file_path": rel},
    }


def test_python_and_tsx_symbols_are_one_line_and_relative(tmp_path):
    root = tmp_path / "repo"
    _write_pair(root)
    ledger = _pack(root, [_entry("assistant", [
        {"type": "text", "text": "Constraint: do not cut a signature in half."},
        {"type": "text", "text": "Decision: record the retry helper."},
        _touch(root, "src/retry.py"),
        _touch(root, "web/Card.tsx"),
        _touch(root, "tmp/noise.py"),
    ])], ledger=".claude/ctx")
    (root / "tmp").mkdir()
    (root / "tmp" / "noise.py").write_text("def noise():\n    return 0\n", encoding="utf-8")
    text = brief(ledger, budget=12000)
    assert text.index("do not cut a signature") < text.index("## Code map")
    assert text.index("record the retry helper") < text.index("## Code map")
    assert "class Retry:" in text
    assert "def retry(n: int) -> int:" in text
    assert "def run" not in text
    folded = [line for line in text.splitlines() if "def folded" in line]
    assert len(folded) == 1
    assert "alpha" in folded[0] and "beta" in folded[0]
    assert "\n" not in folded[0]
    assert "function Card(title: string)" in text
    assert "function useTitle(value: string)" in text
    assert "class Panel" in text
    assert "Id" in text
    assert "src/retry.py" in text
    assert "web/Card.tsx" in text
    assert "noise" not in text
    assert str(root) not in text
    assert "\\" not in text
    for line in text.splitlines():
        if line.startswith("  - `"):
            assert line.endswith("`")


def test_absolute_paths_are_relativized():
    # pytest's tmp_path lives under a ``tmp`` segment, which the brief
    # already treats as scratch. The map is tested from a home directory
    # so the absolute ledger path is not discarded before resolution.
    base = Path(tempfile.mkdtemp(prefix="cmroot-", dir=str(Path.home())))
    try:
        root = base / "repo"
        _write_pair(root)
        abs_py = str((root / "src" / "retry.py").resolve())
        ledger = _pack(root, [_entry("assistant", [
            {"type": "text", "text": "Decision: edit retry."},
            _touch(root, abs_py),
        ])], ledger=".claude/ctx")
        text = brief(ledger, budget=8000)
        section = text[text.index("## Code map"):]
        assert "src/retry.py" in section
        assert abs_py not in section
        assert "def retry(n: int) -> int:" in section
        assert "\\" not in section
    finally:
        shutil.rmtree(base)


def test_no_code_map_flag_matches_the_ledger_only_brief(tmp_path, capsys):
    root = tmp_path / "repo"
    _write_pair(root)
    ledger = _pack(root, [_entry("assistant", [
        {"type": "text", "text": "Decision: edit retry."},
        _touch(root, "src/retry.py"),
    ])], ledger=".claude/ctx")
    shown = brief(ledger, budget=8000)
    hidden = brief(ledger, budget=8000, code_map=False)
    assert "## Code map" in shown
    assert "## Code map" not in hidden
    assert "Decision: edit retry." in hidden
    assert main([
        "brief", "--ledger", ledger, "--budget", "8000", "--no-code-map",
    ]) == 0
    assert capsys.readouterr().out == hidden


def test_long_signature_is_dropped_whole(tmp_path):
    root = tmp_path / "repo"
    src = root / "src"
    src.mkdir(parents=True)
    (src / "new.py").write_text(
        "def keep_whole(alpha, beta, gamma):\n    return alpha\n",
        encoding="utf-8")
    params = ", ".join(f"p{i}" for i in range(200))
    (src / "old.py").write_text(
        f"def old_sentence_must_stay_whole({params}):\n    return p0\n",
        encoding="utf-8")
    ledger = _pack(root, [
        _entry("assistant", [
            {"type": "text", "text": "Decision: prefer the new helper."},
            _touch(root, "src/old.py"),
        ], ts="2026-10-04T10:00:00Z"),
        _entry("assistant", [
            _touch(root, "src/new.py"),
        ], ts="2026-10-04T11:00:00Z"),
    ], ledger=".claude/ctx")
    wide = brief(ledger, budget=12000, code_map_share=1)
    assert "def keep_whole(alpha, beta, gamma):" in wide
    assert "def old_sentence_must_stay_whole(" in wide
    tight = brief_result(ledger, budget=12000, code_map_share=0.05)
    assert count_budget(tight.text, "chars") <= 12000
    assert "def keep_whole(alpha, beta, gamma):" in tight.text
    assert "old_sentence_must_stay_whole" not in tight.text
    assert "Code map dropped 1 file." in tight.text
    assert "prefer the new helper" in tight.text


def test_hashseed_does_not_change_brief_bytes(tmp_path):
    root = tmp_path / "repo"
    _write_pair(root)
    ledger = _pack(root, [_entry("assistant", [
        {"type": "text", "text": "Decision: record the retry helper."},
        _touch(root, "src/retry.py"),
        _touch(root, "web/Card.tsx"),
    ])], ledger=".claude/ctx")
    code = (
        "from ctxpack.agent.brief import brief\n"
        f"print(brief({ledger!r}, budget=8000, unit='chars'), end='')\n"
    )
    outs = []
    for seed in ("0", "17"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, env=env, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        outs.append(proc.stdout)
    assert outs[0] == outs[1]
    assert b"## Code map" in outs[0]
    assert b"def retry" in outs[0]
    assert str(root).encode() not in outs[0]
