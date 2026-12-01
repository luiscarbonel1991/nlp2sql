"""The nlp2sql MCP server: nlp2sql as tools for an AI assistant.

Installed with ``pip install 'nlp2sql[mcp]'`` and started with the ``nlp2sql-mcp``
command or ``python -m nlp2sql.mcp_server``.

Importing this package does not import the server: ``server.py`` needs the MCP SDK,
an optional dependency, and configures logging for the whole process.
"""

import sys

INSTALL_HINT = "pip install 'nlp2sql[mcp]'"


def main() -> None:
    """Start the server over stdio, or say what to install when the MCP SDK is missing."""
    try:
        from .server import run
    except ImportError as error:
        # ``name`` is the module that failed: "mcp" when the SDK is not installed,
        # "mcp.server.fastmcp" when it is a 2.x release, which dropped FastMCP
        if (error.name or "").split(".")[0] != "mcp":
            raise
        sys.exit(f"nlp2sql-mcp needs the MCP SDK, version 1.x ({error}). Install it with: {INSTALL_HINT}")

    run()
