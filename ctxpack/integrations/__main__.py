"""Allow running MCP server as: python -m ctxpack.integrations"""

import sys

try:
    from .mcp_server import main
except ImportError as exc:
    # Without the `mcp` extra the import fails with one clear line; print
    # it instead of a traceback.
    print(exc, file=sys.stderr)
    sys.exit(1)

main()
