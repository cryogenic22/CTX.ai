"""CtxPack MCP Server — expose ctx/pack, ctx/parse, ctx/validate, ctx/format as MCP tools.

Usage:
    python -m ctxpack.integrations.mcp_server          # stdio transport (default)
    python -m ctxpack.integrations.mcp_server --port 8080  # HTTP transport

Requires: mcp (pip install mcp)

This server exposes three tool groups:
  doc tools      — ctx/pack, ctx/parse, ctx/validate, ctx/format, ctx/hydrate
  code tools     — ctx/code_pack + the symbol read path (optional [code] extra)
  session tools  — the checkpoint-ledger read path (ctx/session_recall,
                   session_timeline, session_decisions, session_literals,
                   why, graph_query, resume) plus the agent-invokable
                   write path (ctx/checkpoint)
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional  # noqa: F401

# ── MCP SDK import ──
# The tool table below is built from the SDK's types at import, so without
# the SDK this module cannot load. Say so plainly: launched as the server,
# print one line and exit 1; imported, raise ImportError with the same text
# (it used to fail later with a NameError on `Tool`).
MCP_MISSING_MESSAGE = (
    "ctxpack MCP server: the `mcp` package is not installed, so the server "
    "cannot start. Install it with: pip install \"mcp>=1.0,<2\"")
try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool

    HAS_MCP = True
except ImportError as _mcp_import_error:
    if __name__ == "__main__":
        print(MCP_MISSING_MESSAGE, file=sys.stderr)
        sys.exit(1)
    raise ImportError(MCP_MISSING_MESSAGE) from _mcp_import_error

# ── CtxPack imports ──
from ..core.errors import DiagnosticLevel, ParseError
from ..core.json_export import to_json
from ..core.parser import parse
from ..core.serializer import serialize, serialize_section
from ..core.telemetry import TelemetryLog
from ..core.tokens import ESTIMATOR_CTX, estimate_tokens, estimator_label
from ..core.validator import validate

# Packer import (may fail if corpus tools not needed)
try:
    from ..core.packer import pack
    HAS_PACKER = True
except ImportError:
    HAS_PACKER = False

# Code packer (optional — tree-sitter + tiktoken via [code] extra)
try:
    from ..core.code.pack import (
        Pack as CodePack,
        hydrate_symbol as code_hydrate_symbol,
        list_symbols as code_list_symbols,
        pack_codebase,
        pack_version as code_pack_version,
        raw_file as code_raw_file,
        render_manifest as code_render_manifest,
        search_symbols as code_search_symbols,
    )
    from ..core.code.telemetry import CodeTelemetry
    HAS_CODE_PACKER = True
except ImportError:
    HAS_CODE_PACKER = False

# Shared cache: the most recently built code pack. Re-set every time
# ctx/code_pack runs so subsequent tool calls operate on a consistent
# snapshot. Single-pack-at-a-time model is the v0 simplification;
# multi-pack support is a v0.1 item.
_CODE_PACK: "Optional[CodePack]" = None

# CP-041: process-wide code-packer telemetry sink. One per MCP boot.
# Lazily instantiated on first code-packer call so we don't write to
# .ctx-cache/ until the user opts in by using the tools.
_CODE_TELEMETRY: "Optional[CodeTelemetry]" = None


def _get_code_telemetry() -> "Optional[CodeTelemetry]":
    """Return the process-wide code telemetry sink, lazy-init."""
    global _CODE_TELEMETRY
    if not HAS_CODE_PACKER:
        return None
    if _CODE_TELEMETRY is None:
        _CODE_TELEMETRY = CodeTelemetry(
            path=os.environ.get(
                "CTXPACK_CODE_TELEMETRY",
                ".ctx-cache/code-telemetry.jsonl",
            ),
        )
    return _CODE_TELEMETRY


# ── Tool definitions ──

TOOLS = [
    Tool(
        name="ctx/pack",
        description=(
            "Pack a corpus directory (YAML, Markdown, JSON files) into compressed .ctx format. "
            "Returns the .ctx text and compression metrics."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "corpus_dir": {
                    "type": "string",
                    "description": "Path to the corpus directory containing source files",
                },
                "domain": {
                    "type": "string",
                    "description": "Domain label (e.g. 'pharma', 'finserv')",
                },
                "scope": {
                    "type": "string",
                    "description": "Scope label (e.g. 'data-governance')",
                },
                "author": {
                    "type": "string",
                    "description": "Author identifier",
                },
                "strict": {
                    "type": "boolean",
                    "description": "If true, only emit EXPLICIT certainty fields (no inferences)",
                    "default": False,
                },
                "layers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["L2", "L3"]},
                    "description": "Which layers to generate (default: ['L2'])",
                },
                "ascii_mode": {
                    "type": "boolean",
                    "description": "Use ASCII-only operators instead of Unicode",
                    "default": False,
                },
            },
            "required": ["corpus_dir"],
        },
    ),
    Tool(
        name="ctx/parse",
        description=(
            "Parse a .ctx file or string into a structured JSON AST. "
            "Returns the document structure with header, sections, and elements."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to a .ctx file to parse",
                },
                "text": {
                    "type": "string",
                    "description": "Raw .ctx text to parse (alternative to file_path)",
                },
                "level": {
                    "type": "integer",
                    "description": "Conformance level: 1 (header only), 2 (full structure), 3 (operators + cross-refs)",
                    "default": 2,
                    "enum": [1, 2, 3],
                },
            },
        },
    ),
    Tool(
        name="ctx/validate",
        description=(
            "Validate a .ctx file against the CTXPACK-SPEC. "
            "Returns a list of errors and warnings with line numbers."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to a .ctx file to validate",
                },
                "text": {
                    "type": "string",
                    "description": "Raw .ctx text to validate (alternative to file_path)",
                },
                "level": {
                    "type": "integer",
                    "description": "Conformance level (1, 2, or 3)",
                    "default": 2,
                    "enum": [1, 2, 3],
                },
            },
        },
    ),
    Tool(
        name="ctx/format",
        description=(
            "Reformat a .ctx file. Modes: canonical (sorted fields), "
            "ASCII (Unicode→ASCII fallbacks), natural-language (readable prose)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to a .ctx file to format",
                },
                "text": {
                    "type": "string",
                    "description": "Raw .ctx text to format (alternative to file_path)",
                },
                "canonical": {
                    "type": "boolean",
                    "description": "Sort header fields by spec order",
                    "default": False,
                },
                "ascii_mode": {
                    "type": "boolean",
                    "description": "Replace Unicode operators with ASCII",
                    "default": False,
                },
                "natural_language": {
                    "type": "boolean",
                    "description": "Emit readable L1 prose instead of .ctx notation",
                    "default": False,
                },
            },
        },
    ),
    Tool(
        name="ctx/hydrate",
        description=(
            "Section-level retrieval from a .ctx document. Returns readable Markdown prose "
            "by default (NOT .ctx notation — LLMs cannot reliably consume .ctx format). "
            "Primary path: provide 'section' name(s) for direct lookup. "
            "Fallback: provide 'query' for keyword matching."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to a .ctx file",
                },
                "text": {
                    "type": "string",
                    "description": "Raw .ctx text (alternative to file_path)",
                },
                "section": {
                    "type": "string",
                    "description": "Section name to hydrate (e.g. 'ENTITY-CUSTOMER'). Comma-separated for multiple.",
                },
                "query": {
                    "type": "string",
                    "description": "Keyword query for section matching (fallback if section not provided)",
                },
                "max_sections": {
                    "type": "integer",
                    "description": "Maximum number of sections to return (default: 5)",
                    "default": 5,
                },
                "include_header": {
                    "type": "boolean",
                    "description": "Include the document header in output (default: true)",
                    "default": True,
                },
                "raw": {
                    "type": "boolean",
                    "description": "Return raw .ctx notation instead of prose. Only use for machine-to-machine (diff, validate). Default: false (prose).",
                    "default": False,
                },
            },
        },
    ),
]


_CODE_TOOLS = [
    Tool(
        name="ctx/code_pack",
        description=(
            "Pack a code repository (Python only at v0) into a queryable "
            "index of symbols, decorators, FastAPI routes, dependencies, "
            "and Pydantic models. Caches the pack server-side; "
            "follow-up tools (ctx/code_list_symbols, ctx/code_hydrate_symbol, "
            "etc.) operate on the most recently packed root."
        ),
        inputSchema={
            "type": "object",
            "required": ["root"],
            "properties": {
                "root": {
                    "type": "string",
                    "description": "Absolute path to the codebase root.",
                },
                "include_body": {
                    "type": "boolean",
                    "description": "Include full source bodies on each entity. Default true.",
                    "default": True,
                },
            },
        },
    ),
    Tool(
        name="ctx/code_version",
        description="Return the content-hash pack_version. Cheap stale-pack probe.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="ctx/code_list_symbols",
        description=(
            "Return top-k symbols in a module, ranked by centrality. "
            "Returns catalog rows: '<qualified-name> | <kind> | <signature> | <docstring 1st line>'."
        ),
        inputSchema={
            "type": "object",
            "required": ["module"],
            "properties": {
                "module": {
                    "type": "string",
                    "description": "Module path relative to the pack root (e.g. 'src/api/routes.py').",
                },
                "k": {"type": "integer", "default": 50, "description": "Max symbols to return."},
                "context": {
                    "type": "string",
                    "description": "Optional working-set hint for per-turn ranking (currently logged, not used in ranking).",
                },
            },
        },
    ),
    Tool(
        name="ctx/code_hydrate_symbol",
        description=(
            "Return a symbol's full IRField content (signature, docstring, body, "
            "decorators, http_method/path, dependencies, pydantic_fields). "
            "depth=1 also returns 1-hop neighbour bodies budgeted to 4K BPE."
        ),
        inputSchema={
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Qualified symbol name (e.g. 'src/api/routes.py::create_user').",
                },
                "depth": {
                    "type": "integer",
                    "default": 0,
                    "description": "0 = just this symbol. 1 = also neighbour bodies (caller/callee), capped at 4K BPE.",
                },
            },
        },
    ),
    Tool(
        name="ctx/code_search_symbols",
        description=(
            "Fuzzy search across symbol names, signatures, and docstrings. "
            "Returns top-k matches ranked by hit location and centrality."
        ),
        inputSchema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Search text."},
                "k": {"type": "integer", "default": 10},
            },
        },
    ),
    Tool(
        name="ctx/code_raw_file",
        description=(
            "Escape hatch: return raw file bytes when the curated pack is insufficient. "
            "Subject only to .gitignore / .ctxpackignore exclusions. Path-traversal blocked."
        ),
        inputSchema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path relative to the pack root."},
            },
        },
    ),
    Tool(
        name="ctx/code_telemetry",
        description=(
            "Return aggregate telemetry signals for the current MCP "
            "session: per-event-type counts plus derived rates ("
            "raw_file_after_hydrate, reformulated_search, unknown_symbol). "
            "Use to debug agent behaviour and detect packer failure modes."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
]

_SESSION_COMMON_PROPS = {
    "ledger_dir": {
        "type": "string",
        "description": "Checkpoint ledger directory (default: .claude/ctx).",
        "default": ".claude/ctx",
    },
    "session": {
        "type": "string",
        "description": (
            "Session id (8-char prefix ok). Default: the most recent "
            "checkpointed session."
        ),
    },
}

_SESSION_TOOLS = [
    Tool(
        name="ctx/session_recall",
        description=(
            "Recall facts from a checkpointed session ledger (the pack-on-"
            "compact memory). Call with NO section/query first to get the "
            "section index, then call again with section=<name>[,<name>] "
            "to hydrate the ones you need (prose output). Without `session`, "
            "a miss in the latest session goes on to the others. Use this "
            "instead of grepping the raw transcript."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_SESSION_COMMON_PROPS,
                "section": {
                    "type": "string",
                    "description": "Section name(s), comma-separated (e.g. 'DECISION-9FF7E602').",
                },
                "query": {
                    "type": "string",
                    "description": "Keyword query — fallback when you don't know section names.",
                },
                "max_sections": {"type": "integer", "default": 5},
            },
        },
    ),
    Tool(
        name="ctx/session_timeline",
        description=(
            "The session ledger in turn order: what happened, when. "
            "Filter with kinds (DECISION, CONSTRAINT, FAILED-APPROACH, "
            "USER-REQUEST, TASK, ERROR, FILE, TOOL-BASH, LITERAL); limit "
            "returns the most recent N events."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_SESSION_COMMON_PROPS,
                "kinds": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Restrict to these kinds.",
                },
                "limit": {"type": "integer", "default": 0,
                          "description": "Return only the last N events."},
            },
        },
    ),
    Tool(
        name="ctx/session_decisions",
        description=(
            "Every decision, constraint, and failed approach from a "
            "checkpointed session in one call, each with turn provenance. "
            "The first thing to read when resuming work."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_SESSION_COMMON_PROPS,
                "unmarked": {
                    "type": "boolean", "default": False,
                    "description": "Only rows no marker line stated "
                                   "(not binding), from all sessions "
                                   "unless session is given.",
                },
            },
        },
    ),
    Tool(
        name="ctx/why",
        description=(
            "Provenance for a key/entity/value in the session ledger: "
            "which turn set it, and the SUPERSEDED chain when it was "
            "revised (oldest -> newest; current value wins)."
        ),
        inputSchema={
            "type": "object",
            "required": ["key"],
            "properties": {
                **_SESSION_COMMON_PROPS,
                "key": {
                    "type": "string",
                    "description": "Section name, field key, or value substring to trace.",
                },
            },
        },
    ),
    Tool(
        name="ctx/graph_query",
        description=(
            "Deterministic traversal over the packed entity graph — "
            "O(V+E) instead of in-context reasoning. Ops: neighbors "
            "(out/in/undirected), parents (who depends on X — the query "
            "models fail at in prose), bfs (reachable within depth), "
            "path (shortest, dependency direction by default). Operates "
            "on file_path/text if given, else the session ledger."
        ),
        inputSchema={
            "type": "object",
            "required": ["entity"],
            "properties": {
                **_SESSION_COMMON_PROPS,
                "file_path": {
                    "type": "string",
                    "description": "Path to a .ctx file (overrides session).",
                },
                "text": {
                    "type": "string",
                    "description": "Raw .ctx text (overrides session).",
                },
                "entity": {
                    "type": "string",
                    "description": "Start entity (e.g. 'ENTITY-ORDER' or just 'order').",
                },
                "op": {
                    "type": "string",
                    "enum": ["neighbors", "parents", "bfs", "path"],
                    "default": "neighbors",
                },
                "to": {
                    "type": "string",
                    "description": "Target entity (op=path only).",
                },
                "depth": {"type": "integer", "default": 2,
                          "description": "BFS depth (op=bfs only)."},
                "direction": {
                    "type": "string",
                    "enum": ["out", "in", "both"],
                    "default": "out",
                    "description": "Edge direction for bfs/path.",
                },
            },
        },
    ),
    Tool(
        name="ctx/session_literals",
        description=(
            "Every verbatim identifier banked in the session ledger "
            "(commit shas, PR numbers, versions, paths, URLs, domain "
            "ids), turn-ordered. Read this on resume so you write exact "
            "ids from the ledger instead of reconstructing them; "
            "ctx/why traces a single id's provenance."
        ),
        inputSchema={"type": "object", "properties": {**_SESSION_COMMON_PROPS}},
    ),
    Tool(
        name="ctx/brief",
        description=(
            "Budgeted ledger briefing, the same text as `ctxpack brief` "
            "and the SessionStart hook. Conflicts, constraints, decisions, "
            "dead ends, plan, then file names, then a code map of touched "
            "source files. The map reserves 10% of the budget and never "
            "takes more than 20%. Set code_map false to omit the map."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "ledger_dir": {
                    "type": "string",
                    "description": "Checkpoint ledger directory (default: .claude/ctx).",
                    "default": ".claude/ctx",
                },
                "budget": {
                    "type": "integer",
                    "description": "Hard cap (default 12000 chars, or ctxpack.toml [brief]).",
                },
                "unit": {
                    "type": "string",
                    "enum": ["chars", "tokens"],
                    "description": "Budget unit. chars is exact length; tokens is the offline estimate.",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "description": "md returns the briefing text; json wraps that same text.",
                    "default": "md",
                },
                "ack": {
                    "type": "boolean",
                    "description": "Append a CTX-Ack token. Omit for deterministic text.",
                    "default": False,
                },
                "code_map": {
                    "type": "boolean",
                    "description": "Include the code map. False matches --no-code-map.",
                    "default": True,
                },
                "code_map_share": {
                    "type": "number",
                    "description": "Max fraction of the budget for the code map (default 0.2).",
                },
                "code_map_floor": {
                    "type": "number",
                    "description": "Fraction reserved for the map before lower-priority facts (default 0.1).",
                },
            },
        },
    ),
    Tool(
        name="ctx/resume",
        description=(
            "One-call resume: the startup gist (project rollup + last "
            "session) plus every decision, constraint, failed approach, "
            "and verbatim identifier with turn provenance. The first "
            "thing to call after a /clear, a compaction, or any context "
            "loss — replaces chaining recall → decisions → why."
        ),
        inputSchema={"type": "object", "properties": {**_SESSION_COMMON_PROPS}},
    ),
    Tool(
        name="ctx/checkpoint",
        description=(
            "Checkpoint the CURRENT session now: pack the live Claude "
            "Code transcript into the .claude/ctx ledger + gist (the "
            "same write path the hooks run). Call before /clear or "
            "risky context loss to bank decisions/literals in one "
            "action. The live transcript is auto-resolved; pass "
            "'transcript' only to override."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "transcript": {
                    "type": "string",
                    "description": "Explicit transcript path (default: auto-resolve the project's live session).",
                },
                "project_dir": {
                    "type": "string",
                    "description": "Project root whose transcript to resolve (default: cwd).",
                },
                "ledger_dir": {
                    "type": "string",
                    "description": "Ledger output directory (default: .claude/ctx).",
                    "default": ".claude/ctx",
                },
                "session": {
                    "type": "string",
                    "description": "Session id prefix to select among transcripts (default: newest).",
                },
                "as_of": {
                    "type": "string",
                    "description": "Pin the ledger header date (YYYY-MM-DD) for byte-deterministic packs.",
                },
            },
        },
    ),
]

# Append code + session tools to the list MCP advertises.
TOOLS = TOOLS + _CODE_TOOLS + _SESSION_TOOLS


# ── Tool implementations ──


def _read_ctx_input(arguments: dict[str, Any]) -> str:
    """Read .ctx text from file_path or text argument."""
    if "text" in arguments and arguments["text"]:
        return arguments["text"]
    if "file_path" in arguments and arguments["file_path"]:
        path = arguments["file_path"]
        if not os.path.isfile(path):
            raise FileNotFoundError(f"File not found: {path}")
        with open(path, encoding="utf-8") as f:
            return f.read()
    raise ValueError("Provide either 'file_path' or 'text'")


def handle_pack(arguments: dict[str, Any]) -> str:
    """Handle ctx/pack tool call."""
    if not HAS_PACKER:
        return json.dumps({"error": "Packer module not available"})

    corpus_dir = arguments["corpus_dir"]
    if not os.path.isdir(corpus_dir):
        return json.dumps({"error": f"Directory not found: {corpus_dir}"})

    result = pack(
        corpus_dir,
        domain=arguments.get("domain"),
        scope=arguments.get("scope"),
        author=arguments.get("author"),
        strict=arguments.get("strict", False),
        layers=arguments.get("layers"),
    )

    ascii_mode = arguments.get("ascii_mode", False)
    ctx_text = serialize(result.document, ascii_mode=ascii_mode)

    # Whitespace word counts are never presented as tokens (W1-3): the
    # packer's source count is a word count, so the ratio is words/words;
    # the token estimate carries its estimator label (see core.tokens).
    ctx_words = len(ctx_text.split())
    output: dict[str, Any] = {
        "ctx_text": ctx_text,
        "metrics": {
            "source_words": result.source_token_count,
            "source_files": result.source_file_count,
            "entities": result.entity_count,
            "warnings": result.warning_count,
            "ctx_token_estimate": estimate_tokens(ctx_text, kind="ctx"),
            "token_estimator": ESTIMATOR_CTX,
            "compression_ratio_words": round(
                result.source_token_count / max(ctx_words, 1), 1
            ),
        },
    }

    if result.l3_document:
        output["l3_text"] = serialize(result.l3_document, ascii_mode=ascii_mode)
    if result.manifest_document:
        output["manifest_text"] = serialize(result.manifest_document, ascii_mode=ascii_mode)
    if result.provenance_text:
        output["provenance_text"] = result.provenance_text

    return json.dumps(output, indent=2)


def handle_parse(arguments: dict[str, Any]) -> str:
    """Handle ctx/parse tool call."""
    text = _read_ctx_input(arguments)
    level = arguments.get("level", 2)

    try:
        doc = parse(text, level=level)
    except ParseError as e:
        return json.dumps({"error": str(e)})

    return to_json(doc, indent=2)


def handle_validate(arguments: dict[str, Any]) -> str:
    """Handle ctx/validate tool call."""
    text = _read_ctx_input(arguments)
    level = arguments.get("level", 2)

    try:
        doc = parse(text, level=level)
    except ParseError as e:
        return json.dumps({
            "valid": False,
            "diagnostics": [{"level": "error", "message": str(e)}],
        })

    diagnostics = validate(doc, level=level)

    diag_list = []
    for d in diagnostics:
        entry: dict[str, Any] = {
            "level": d.level.value,
            "code": d.code,
            "message": d.message,
        }
        if d.span:
            entry["line"] = d.span.line
        diag_list.append(entry)

    errors = [d for d in diagnostics if d.level == DiagnosticLevel.ERROR]
    return json.dumps({
        "valid": len(errors) == 0,
        "errors": len(errors),
        "warnings": len(diagnostics) - len(errors),
        "diagnostics": diag_list,
    }, indent=2)


def handle_format(arguments: dict[str, Any]) -> str:
    """Handle ctx/format tool call."""
    text = _read_ctx_input(arguments)

    try:
        doc = parse(text, level=2)
    except ParseError as e:
        return json.dumps({"error": str(e)})

    formatted = serialize(
        doc,
        canonical=arguments.get("canonical", False),
        ascii_mode=arguments.get("ascii_mode", False),
        natural_language=arguments.get("natural_language", False),
    )
    return formatted


def handle_hydrate(arguments: dict[str, Any], telemetry: TelemetryLog | None = None) -> str:
    """Handle ctx/hydrate — section-level retrieval.

    Two paths:
    1. section param → direct name lookup (LLM-as-router, primary)
    2. query param → keyword matching (programmatic fallback)

    IMPORTANT: Output defaults to natural language prose (Markdown), NOT .ctx
    notation. LLMs cannot reliably consume .ctx L2 notation — they ignore it
    and fall back to training knowledge, causing hallucination. Set raw=true
    only for machine-to-machine use (diff, validate, version control).
    """
    from ..core.hydrator import hydrate_by_name, hydrate_by_query, list_sections

    text = _read_ctx_input(arguments)
    section_param = arguments.get("section", "")
    query = arguments.get("query", "")
    max_sections = arguments.get("max_sections", 5)
    include_header = arguments.get("include_header", True)
    raw_format = arguments.get("raw", False)  # Default: prose (not .ctx notation)

    try:
        doc = parse(text, level=2)
    except ParseError as e:
        return json.dumps({"error": str(e)})

    # Path 1: direct section lookup
    if section_param:
        names = [n.strip() for n in section_param.split(",") if n.strip()]
        result = hydrate_by_name(
            doc, names,
            include_header=include_header,
            telemetry=telemetry,
            question=query or section_param,
        )
    elif query:
        # Path 2: keyword-based matching
        result = hydrate_by_query(doc, query, max_sections=max_sections,
                                   include_header=include_header)
    else:
        # No section or query — return section listing. Q2-1 residual:
        # per-section counts estimate the raw .ctx serialization, so the
        # listing must carry the ctx estimator label like every other
        # token surface.
        sections_list = list_sections(doc)
        return json.dumps({
            "sections_matched": 0,
            "sections_available": len(sections_list),
            "available_sections": sections_list,
            "token_estimator": estimator_label("ctx"),
            "token_note": ("per-section 'tokens' estimate the raw .ctx "
                           "serialization, not the prose a hydrate emits"),
            "ctx_text": "",
        }, indent=2)

    # Serialize matched sections — prose by default, raw .ctx notation only if requested
    use_nl = not raw_format
    lines: list[str] = []
    if result.header_text:
        lines.append(result.header_text)
        lines.append("")

    for section in result.sections:
        for line in serialize_section(section, natural_language=use_nl):
            lines.append(line)
        lines.append("")

    # Q2-1: estimate the representation actually emitted (prose or raw
    # .ctx per raw_format), and say which estimator produced the number
    emitted = "\n".join(lines)
    kind = "prose" if use_nl else "ctx"
    return json.dumps({
        "sections_matched": len(result.sections),
        "sections_available": result.sections_available,
        "tokens_injected": estimate_tokens(emitted, kind=kind),
        "token_estimator": estimator_label(kind),
        "format": "prose" if use_nl else "ctx",
        "ctx_text": emitted,
    }, indent=2)


# ── Telemetry instance ──

_telemetry = TelemetryLog()


# ── Tool dispatch ──

# ── Code-packer tool handlers (CP-026/027/028/029/030/030.5) ──


def _no_code_packer() -> str:
    return json.dumps({
        "error": {
            "code": "internal_parse_error",
            "message": (
                "Code packer not available. Install the optional "
                "extra: pip install ctxpack[code]"
            ),
        }
    })


def handle_code_pack(arguments: dict[str, Any]) -> str:
    """Build a code pack from ``root`` and cache it for follow-up tools."""
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    global _CODE_PACK
    root = arguments.get("root")
    if not root:
        return json.dumps({"error": {"code": "invalid_input",
                                     "message": "root is required"}})
    if not os.path.isdir(root):
        return json.dumps({"error": {"code": "path_outside_root",
                                     "message": f"Not a directory: {root}"}})
    include_body = bool(arguments.get("include_body", True))
    import time as _time
    t0 = _time.perf_counter()
    # Reuse the prior pack as the incremental base, if any.
    _CODE_PACK = pack_codebase(
        root, include_body=include_body, prior=_CODE_PACK
    )
    latency_ms = (_time.perf_counter() - t0) * 1000
    tel = _get_code_telemetry()
    if tel is not None:
        tel.log_pack_built(
            root=str(root),
            entities=len(_CODE_PACK.entities),
            files=len(_CODE_PACK.files),
            pack_version=_CODE_PACK.version,
            latency_ms=latency_ms,
        )
    return json.dumps({
        "pack_version": _CODE_PACK.version,
        "files": len(_CODE_PACK.files),
        "entities": len(_CODE_PACK.entities),
        "warnings": len(_CODE_PACK.warnings),
        "root": _CODE_PACK.root,
        "latency_ms": latency_ms,
        "manifest": code_render_manifest(_CODE_PACK),
    })


def _require_pack() -> "Optional[str]":
    """Return a JSON error string if no pack is loaded, else None."""
    if _CODE_PACK is None:
        return json.dumps({"error": {
            "code": "pack_not_loaded",
            "message": "Call ctx/code_pack(root) first.",
        }})
    return None


def handle_code_version(_arguments: dict[str, Any]) -> str:
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    pack = _CODE_PACK
    if pack is None:
        return _require_pack() or _no_code_packer()
    return json.dumps(code_pack_version(pack))


def handle_code_list_symbols(arguments: dict[str, Any]) -> str:
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    pack = _CODE_PACK
    if pack is None:
        return _require_pack() or _no_code_packer()
    module = arguments.get("module", "")
    k = int(arguments.get("k", 50))
    context = arguments.get("context")
    alpha = float(arguments.get("alpha", 0.7))
    return json.dumps(code_list_symbols(
        pack, module, k=k, context=context, alpha=alpha,
        telemetry=_get_code_telemetry(),
    ))


def handle_code_hydrate_symbol(arguments: dict[str, Any]) -> str:
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    pack = _CODE_PACK
    if pack is None:
        return _require_pack() or _no_code_packer()
    name = arguments.get("name", "")
    depth = int(arguments.get("depth", 0))
    return json.dumps(code_hydrate_symbol(
        pack, name, depth=depth,
        telemetry=_get_code_telemetry(),
    ))


def handle_code_search_symbols(arguments: dict[str, Any]) -> str:
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    pack = _CODE_PACK
    if pack is None:
        return _require_pack() or _no_code_packer()
    query = arguments.get("query", "")
    k = int(arguments.get("k", 10))
    alpha = float(arguments.get("alpha", 0.7))
    return json.dumps(code_search_symbols(
        pack, query, k=k, alpha=alpha,
        telemetry=_get_code_telemetry(),
    ))


def handle_code_raw_file(arguments: dict[str, Any]) -> str:
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    pack = _CODE_PACK
    if pack is None:
        return _require_pack() or _no_code_packer()
    path = arguments.get("path", "")
    return json.dumps(code_raw_file(
        pack, path, telemetry=_get_code_telemetry(),
    ))


def handle_code_telemetry(_arguments: dict[str, Any]) -> str:
    """Return the current session's telemetry summary."""
    if not HAS_CODE_PACKER:
        return _no_code_packer()
    tel = _get_code_telemetry()
    if tel is None:
        return json.dumps({"error": {
            "code": "internal_parse_error",
            "message": "Telemetry sink unavailable.",
        }})
    return json.dumps(tel.summary())


# ── Session-ledger tool handlers (P4 read path) ──


def _with_session_doc(arguments: dict[str, Any], fn) -> str:
    """Load the requested/latest session ledger and apply ``fn(doc, sid)``."""
    from ..agent.session_reader import LedgerError, load_session

    try:
        doc, sid = load_session(
            arguments.get("ledger_dir") or ".claude/ctx",
            arguments.get("session"),
        )
    except LedgerError as e:
        return json.dumps({"error": {"code": "ledger_not_found",
                                     "message": str(e)}})
    except ParseError as e:
        return json.dumps({"error": {"code": "internal_parse_error",
                                     "message": str(e)}})
    return json.dumps(fn(doc, sid), indent=2)


def handle_session_recall(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import session_recall, session_recall_across

    ledger = arguments.get("ledger_dir") or ".claude/ctx"

    def recall(doc, sid):
        wanted: dict[str, Any] = {
            "section": arguments.get("section", ""),
            "query": arguments.get("query", ""),
            "max_sections": int(arguments.get("max_sections", 5)),
            "telemetry": _telemetry,
        }
        if arguments.get("session"):
            return session_recall(doc, sid, ledger_dir=ledger, **wanted)
        return session_recall_across(ledger, doc, sid, **wanted)

    return _with_session_doc(arguments, recall)


def handle_session_timeline(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import session_timeline

    kinds = arguments.get("kinds")
    return _with_session_doc(arguments, lambda doc, sid: session_timeline(
        doc, sid,
        kinds=list(kinds) if kinds else None,
        limit=int(arguments.get("limit", 0)),
    ))


def handle_session_decisions(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import (
        LedgerError,
        session_decisions,
        session_unmarked,
    )

    if arguments.get("unmarked"):
        try:
            return json.dumps(session_unmarked(
                arguments.get("ledger_dir") or ".claude/ctx",
                arguments.get("session")), indent=2)
        except LedgerError as e:
            return json.dumps({"error": {"code": "ledger_not_found",
                                         "message": str(e)}})
    return _with_session_doc(arguments, lambda doc, sid: session_decisions(
        doc, sid, ledger_dir=arguments.get("ledger_dir") or ".claude/ctx",
        current_only=not arguments.get("session")))


def handle_session_why(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import (
        LedgerError,
        session_why,
        session_why_across,
    )

    key = arguments.get("key", "")
    ledger_dir = arguments.get("ledger_dir") or ".claude/ctx"
    # Default: search the whole ledger ("what do we know across history?").
    # A `session` argument preserves explicit single-session scope.
    if arguments.get("session"):
        return _with_session_doc(
            arguments,
            lambda doc, sid: session_why(doc, sid, key, ledger_dir=ledger_dir))
    try:
        return json.dumps(session_why_across(ledger_dir, key), indent=2)
    except LedgerError as e:
        return json.dumps({"error": {"code": "ledger_not_found",
                                     "message": str(e)}})


def handle_session_literals(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import session_literals

    return _with_session_doc(arguments, session_literals)


def handle_brief(arguments: dict[str, Any]) -> str:
    """Same briefing text as ``ctxpack brief`` and ``ctxpack.brief``."""
    from ..agent.brief import brief_result

    budget = arguments.get("budget", None)
    if budget is not None:
        budget = int(budget)
    unit = arguments.get("unit") or None
    code_map = arguments.get("code_map", None)
    if code_map is not None:
        code_map = bool(code_map)
    share = arguments.get("code_map_share", None)
    if share is not None:
        share = float(share)
    floor = arguments.get("code_map_floor", None)
    if floor is not None:
        floor = float(floor)
    result = brief_result(
        arguments.get("ledger_dir") or ".claude/ctx",
        budget=budget,
        unit=unit,
        ack=bool(arguments.get("ack")),
        code_map=code_map,
        code_map_share=share,
        code_map_floor=floor,
    )
    if str(arguments.get("format") or "md") == "json":
        return result.to_json()
    return result.text


def handle_resume(arguments: dict[str, Any]) -> str:
    from ..agent.session_reader import LedgerError, session_resume

    try:
        result = session_resume(
            arguments.get("ledger_dir") or ".claude/ctx",
            arguments.get("session"),
        )
    except LedgerError as e:
        return json.dumps({"error": {"code": "ledger_not_found",
                                     "message": str(e)}})
    except ParseError as e:
        return json.dumps({"error": {"code": "internal_parse_error",
                                     "message": str(e)}})
    return json.dumps(result, indent=2)


def handle_checkpoint(arguments: dict[str, Any]) -> str:
    """Agent-invokable write path: one call banks the current session."""
    from ..agent.checkpoint import find_live_transcript, run_checkpoint

    transcript = arguments.get("transcript") or ""
    if not transcript:
        try:
            transcript = find_live_transcript(
                arguments.get("project_dir") or ".",
                arguments.get("session"),
            )
        except FileNotFoundError as e:
            return json.dumps({"error": {"code": "transcript_not_found",
                                         "message": str(e)}})
    if not os.path.isfile(transcript):
        return json.dumps({"error": {"code": "transcript_not_found",
                                     "message": f"Not a file: {transcript}"}})
    from ..agent.checkpoint import HollowTranscriptError
    from ..agent.transcript_adapters import TranscriptFormatError
    try:
        result = run_checkpoint(
            transcript,
            arguments.get("ledger_dir") or ".claude/ctx",
            as_of=arguments.get("as_of"),
        )
    except (TranscriptFormatError, HollowTranscriptError) as e:
        # fail-loud, nothing written: a hollow/foreign parse must
        # surface as an error object, never as a "banked" success
        return json.dumps({"error": {"code": "transcript_rejected",
                                     "message": str(e)}})
    return json.dumps({
        "session": result.session_id,
        "transcript": transcript,
        "ctx_path": result.ctx_path,
        "gist_path": result.gist_path,
        "turns": result.turns,
        # receipt: what this call actually added, and whether the
        # governance lint ran — so the caller can verify capture instead
        # of inferring it from turn-count growth
        "turns_new": result.turns_new,
        "entities": result.entities,
        "conflicts": result.conflicts,
        "gist_bpe": result.gist_bpe,
        "ledger_sha256": result.ledger_sha256,
        "gist_sha256": result.gist_sha256,
        "lint_status": result.lint_status,
        "lint_comparisons": result.lint_comparisons,
        "lint_conflicts": result.lint_conflicts,
        # stderr does not reach an MCP client
        **({"ledger_damage": result.damage} if result.damage else {}),
    }, indent=2)


def handle_graph_query(arguments: dict[str, Any]) -> str:
    from ..core.entity_graph import EntityGraph

    def _run(doc) -> dict[str, Any]:
        return EntityGraph.from_document(doc).query(
            arguments.get("op", "neighbors"),
            arguments.get("entity", ""),
            to=arguments.get("to", ""),
            depth=int(arguments.get("depth", 2)),
            direction=arguments.get("direction", "out"),
        )

    if arguments.get("file_path") or arguments.get("text"):
        try:
            doc = parse(_read_ctx_input(arguments), level=2)
        except ParseError as e:
            return json.dumps({"error": {"code": "internal_parse_error",
                                         "message": str(e)}})
        return json.dumps(_run(doc), indent=2)
    return _with_session_doc(
        arguments, lambda doc, sid: {"session": sid, **_run(doc)})


_HANDLERS = {
    "ctx/pack": handle_pack,
    "ctx/parse": handle_parse,
    "ctx/validate": handle_validate,
    "ctx/format": handle_format,
    "ctx/hydrate": lambda args: handle_hydrate(args, telemetry=_telemetry),
    # Code-packer tools (CP-026/027/028/029/030.5)
    "ctx/code_pack": handle_code_pack,
    "ctx/code_version": handle_code_version,
    "ctx/code_list_symbols": handle_code_list_symbols,
    "ctx/code_hydrate_symbol": handle_code_hydrate_symbol,
    "ctx/code_search_symbols": handle_code_search_symbols,
    "ctx/code_raw_file": handle_code_raw_file,
    "ctx/code_telemetry": handle_code_telemetry,
    # Session-ledger read path (P4)
    "ctx/session_recall": handle_session_recall,
    "ctx/session_timeline": handle_session_timeline,
    "ctx/session_decisions": handle_session_decisions,
    "ctx/why": handle_session_why,
    "ctx/graph_query": handle_graph_query,
    "ctx/session_literals": handle_session_literals,
    "ctx/brief": handle_brief,
    "ctx/resume": handle_resume,
    "ctx/checkpoint": handle_checkpoint,
}


# ── MCP Server setup ──

# Finding 6 (2026-08-23): session-ledger read results are injected
# into the calling agent's context — they pass the shared
# final-serialization egress scan before leaving the process. The
# corpus-packing tools serialize caller-chosen source content, a
# different trust boundary tracked separately in E-6.
SESSION_READ_TOOLS = frozenset({
    "ctx/session_recall", "ctx/session_timeline", "ctx/session_decisions",
    "ctx/why", "ctx/graph_query", "ctx/session_literals", "ctx/resume",
    "ctx/brief",
})


def scanned_session_result(name: str, result: str) -> str:
    """Final egress scan for a session-read tool result; fail-closed —
    a scanner failure returns the stable code, never unscanned bytes.

    The scan reads our own ``token_estimator`` key as a secret's name, so the
    label is put back afterwards. Only a fixed label is ever written, and only
    over the marker on the payload's own line: a JSON string cannot hold the
    raw line break that starts it, so no ledger text can look like that line."""
    from ..agent.egress import EGRESS_SCAN_FAILED, EgressError, scan_out
    line = '\n  "token_estimator": "{}"'
    try:
        safe = scan_out(result)
        for label in map(estimator_label, ("prose", "ctx")):
            if result.startswith("{\n") and line.format(label) in result:
                safe = safe.replace(
                    line.format("[REDACTED:secret-assignment]"),
                    line.format(label))
        return safe
    except EgressError:
        return json.dumps({"error": EGRESS_SCAN_FAILED,
                           "tool": str(name)})


def tool_error_result(name: str, exc: object) -> str:
    """The ONLY error payload the catch-all returns into model context.

    TM-14 (Finding 1, 2026-08-23): this string is injected into the
    calling agent's context, a channel no scanner rescans — so it
    carries the stable code and the shared bounded category only.
    Exception text (which can embed secret bytes) and class names
    (which a caller can mint) never leave the process through it.
    Known error shapes with safe stable codes (e.g. ledger_not_found)
    are handled inside the tool handlers before this catch-all."""
    from ..core.errors import classify_exception
    return json.dumps({"error": "tool_failed", "tool": str(name),
                       "error_class": classify_exception(exc)})


def create_server() -> "Server":
    """Create and configure the MCP server."""
    if not HAS_MCP:
        raise ImportError(MCP_MISSING_MESSAGE)

    server = Server("ctxpack")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return TOOLS

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        handler = _HANDLERS.get(name)
        if not handler:
            return [TextContent(type="text", text=json.dumps({"error": f"Unknown tool: {name}"}))]

        try:
            result = handler(arguments)
        except Exception as e:
            result = tool_error_result(name, e)
        if name in SESSION_READ_TOOLS:
            result = scanned_session_result(name, result)

        return [TextContent(type="text", text=result)]

    return server


async def run_stdio() -> None:
    """Run the MCP server on stdio transport."""
    server = create_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    """Entry point for the MCP server."""
    import asyncio

    if not HAS_MCP:
        print(MCP_MISSING_MESSAGE, file=sys.stderr)
        sys.exit(1)

    asyncio.run(run_stdio())


if __name__ == "__main__":
    main()
