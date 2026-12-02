#!/usr/bin/env python3
"""Launcher for MCP configurations that still point at this file.

The server moved into the package (``nlp2sql.mcp_server``). New configurations use the
``nlp2sql-mcp`` command, installed with ``pip install 'nlp2sql[mcp]'``. This file will be
removed in a later release.
"""

import sys
from pathlib import Path

# Run the server of this checkout, whichever nlp2sql is installed in the environment
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nlp2sql.mcp_server import main

if __name__ == "__main__":
    main()
