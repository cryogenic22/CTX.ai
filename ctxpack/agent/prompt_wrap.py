"""Stable block an orchestrator prepends to a cloud-agent prompt.

Cursor cloud agents do not run ``sessionStart``. The process that
launches the agent, and the process that sends each later user message,
prepends :func:`render_prompt_block`.

The block is the ledger brief with the code map off, the omitted record
ids, and the ledger head hash. The code map reads source files outside
the ledger, so it is left out: the bytes then depend on the ledger
directory, the brief settings the composer already loads, and the budget
and unit. No clock, no ack token, and no ``PYTHONHASHSEED``.

The first two lines are the banner and ``head <sha256>``. Those lines
stay byte-identical across calls while the ledger files that enter the
hash stay byte-identical.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Optional

from .brief import brief_result

BEGIN = "<<<ctxpack-prompt v1>>>"
END = "<<<end ctxpack-prompt>>>"
_SKIP_PREFIX = ".ctxpack-"


def ledger_head_hash(ledger_dir: str) -> str:
    """SHA-256 of sorted file names and bytes in ``ledger_dir``.

    Names are the basename only. Temp files whose names start with
    ``.ctxpack-`` are skipped. Symlinks are skipped. A missing directory
    hashes as no files.
    """
    digest = hashlib.sha256()
    for name in _ledger_files(os.path.abspath(ledger_dir)):
        path = os.path.join(os.path.abspath(ledger_dir), name)
        with open(path, "rb") as handle:
            payload = handle.read()
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


def render_prompt_block(
    ledger_dir: str,
    *,
    budget: Optional[int] = None,
    unit: Optional[str] = None,
) -> str:
    """One prompt block. Same inputs, same bytes."""
    head = ledger_head_hash(ledger_dir)
    result = brief_result(
        ledger_dir, budget=budget, unit=unit, ack=False, code_map=False)
    encoded = json.dumps(
        list(result.omitted_ids), ensure_ascii=True, separators=(",", ":"))
    body = result.text
    if body and not body.endswith("\n"):
        body += "\n"
    return (
        f"{BEGIN}\n"
        f"head {head}\n"
        f"omissions {encoded}\n"
        "---\n"
        f"{body}"
        f"{END}\n"
    )


def _ledger_files(base: str) -> list[str]:
    try:
        listed = os.listdir(base)
    except OSError:
        return []
    names: list[str] = []
    for name in listed:
        if name.startswith(_SKIP_PREFIX) or name.endswith(".tmp"):
            continue
        path = os.path.join(base, name)
        if os.path.isfile(path) and not os.path.islink(path):
            names.append(name)
    names.sort()
    return names
