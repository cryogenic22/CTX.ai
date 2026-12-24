"""CLI for the cloud-agent orchestrator protocol.

``prompt-wrap`` prints the block to prepend. ``commit-ledger`` commits
the ledger directory. ``status`` prints recent hook failures.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from ..agent.commit_ledger import CommitLedgerError, commit_ledger, commit_message
from ..agent.hook_failures import (
    format_status,
    format_status_json,
    status_payload,
)
from ..agent.prompt_wrap import ledger_head_hash, render_prompt_block


def register_commands(sub: Any) -> None:
    """Register ``prompt-wrap``, ``commit-ledger``, and ``status``."""
    _add_prompt_wrap(sub)
    _add_commit_ledger(sub)
    _add_status(sub)


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "prompt-wrap":
        return _cmd_prompt_wrap(args)
    if args.command == "commit-ledger":
        return _cmd_commit_ledger(args)
    if args.command == "status":
        return _cmd_status(args)
    print(f"Error: unknown command {args.command}", file=sys.stderr)
    return 2


def _add_prompt_wrap(sub: Any) -> None:
    parser = sub.add_parser(
        "prompt-wrap",
        help="Print a stable brief block to prepend to an agent prompt")
    parser.add_argument("--ledger", default=None,
                        help="Ledger directory (default: .claude/ctx)")
    parser.add_argument("--budget", type=int, default=None,
                        help="Brief budget (default: composer setting)")
    parser.add_argument("--unit", choices=["chars", "tokens"], default=None,
                        help="Budget unit (default: chars)")


def _add_commit_ledger(sub: Any) -> None:
    parser = sub.add_parser(
        "commit-ledger",
        help="Stage and commit the ledger directory")
    parser.add_argument("--ledger", default=None,
                        help="Ledger directory (default: .claude/ctx)")
    parser.add_argument("--repo", default=".",
                        help="Git repository (default: current directory)")


def _add_status(sub: Any) -> None:
    parser = sub.add_parser(
        "status",
        help="Report recent hook failures from the ledger")
    parser.add_argument("--ledger", default=None,
                        help="Ledger directory (default: .claude/ctx)")
    parser.add_argument("--limit", type=int, default=20,
                        help="How many recent failures to print (default: 20)")
    parser.add_argument("--format", dest="status_format",
                        choices=["text", "json"], default="text")


def _cmd_prompt_wrap(args: argparse.Namespace) -> int:
    ledger = _ledger_dir(args.ledger)
    try:
        sys.stdout.write(render_prompt_block(
            ledger, budget=args.budget, unit=args.unit))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


def _cmd_commit_ledger(args: argparse.Namespace) -> int:
    ledger = args.ledger if args.ledger is not None else ".claude/ctx"
    try:
        outcome = commit_ledger(ledger, repo=args.repo)
    except CommitLedgerError as exc:
        print(f"commit-ledger: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(f"commit-ledger: {outcome}\n")
    if outcome == "committed":
        head = ledger_head_hash(ledger)
        sys.stdout.write(commit_message(head))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    ledger = _ledger_dir(args.ledger)
    payload = status_payload(ledger, limit=args.limit)
    if args.status_format == "json":
        sys.stdout.write(format_status_json(payload))
    else:
        sys.stdout.write(format_status(payload))
    return 0


def _ledger_dir(explicit: str | None) -> str:
    if explicit is None:
        from ..agent.ledger_root import default_read_ledger
        return default_read_ledger()
    if not os.path.isdir(explicit):
        print(
            f"warning: ledger directory does not exist: {explicit}",
            file=sys.stderr,
        )
    return explicit
