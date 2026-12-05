"""Read one snapshot of GitHub Actions evidence for the requested head."""

from __future__ import annotations

import json
import os
import re
from http.client import HTTPException
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .contract import TaskContract


class EvidenceError(ValueError):
    """A fixed diagnostic safe to include in the verify report."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def latest_runs(
    contract: TaskContract, head: str, runs: Iterable[Mapping[str, Any]],
) -> dict[str, tuple[int, int]]:
    """Map a workflow to (run id, attempt), selecting the newest run."""
    wanted = {check.workflow for check in contract.required_checks}
    ranked: dict[str, tuple[int, int, int]] = {}
    for row in runs:
        path = row.get("path")
        if not isinstance(path, str) or row.get("head_sha") != head:
            continue
        workflow = path.partition("@")[0]
        if workflow not in wanted:
            continue
        number, attempt, run_id = (row.get(key) for key in ("run_number", "run_attempt", "id"))
        if not (type(number) is int and number > 0
                and type(attempt) is int and attempt > 0
                and type(run_id) is int and run_id > 0):
            continue
        rank = (number, attempt, run_id)
        if rank > ranked.get(workflow, (0, 0, 0)):
            ranked[workflow] = rank
    return {path: (rank[2], rank[1]) for path, rank in sorted(ranked.items())}


def _rows(payload: object, key: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(rows := payload.get(key), list):
        raise EvidenceError("invalid evidence payload")
    if not all(isinstance(row, dict) for row in rows):
        raise EvidenceError("invalid evidence payload")
    if payload.get("total_count", len(rows)) != len(rows):
        raise EvidenceError("incomplete evidence payload")
    return rows


def load_evidence(
    contract: TaskContract, head: str, recorded: str | os.PathLike[str] | None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Load recorded REST responses or read GitHub Actions with stdlib HTTPS."""
    if recorded is not None:
        try:
            payload = json.loads(Path(recorded).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, RecursionError):
            raise EvidenceError("cannot read evidence JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), dict):
            raise EvidenceError("invalid evidence payload")
        runs = _rows(payload.get("runs"), "workflow_runs")
        selected = latest_runs(contract, head, runs)
        by_run = {}
        for run_id in sorted({run_id for run_id, _ in selected.values()}):
            if str(run_id) in payload["jobs"]:
                by_run[str(run_id)] = _rows(payload["jobs"][str(run_id)], "jobs")
        return runs, by_run

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token:
        raise EvidenceError("GITHUB_TOKEN is missing")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in {".", ".."} for part in repo.split("/")
    ):
        raise EvidenceError("GITHUB_REPOSITORY is missing or invalid")
    actions = f"https://api.github.com/repos/{repo}/actions"
    opener = build_opener(_NoRedirect())

    def get(path: str, **query: str) -> Any:
        url = f"{actions}/{path}?{urlencode(dict(query, per_page='100'))}"
        try:
            request = Request(url, headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            })
            with opener.open(request, timeout=10) as response:
                return json.load(response)
        except (URLError, OSError, HTTPException, ValueError, RecursionError):
            raise EvidenceError("GitHub Actions request failed") from None

    runs = _rows(get("runs", head_sha=head), "workflow_runs")
    selected = latest_runs(contract, head, runs)
    by_run = {
        str(run_id): _rows(get(f"runs/{run_id}/jobs", filter="latest"), "jobs")
        for run_id in sorted({run_id for run_id, _ in selected.values()})
    }
    return runs, by_run
