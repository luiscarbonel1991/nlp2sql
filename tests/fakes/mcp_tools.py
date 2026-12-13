"""Call the MCP server's tools in a child process, with a stand-in for the mcp SDK.

Importing the server configures logging for the whole process, and the integration jobs
of CI do not install the SDK. Once FastMCP's decorator is replaced by one that returns
the function, as the SDK's own does, a tool is a plain async function: the child calls
it and prints what it returned. tests/mcp/test_database_url_in_tool_results.py runs the
server the same way.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

CHILD = r"""
import asyncio
import json
import os
import sys
import types


class FastMCP:
    def __init__(self, name):
        self.name = name

    def tool(self):
        return lambda function: function


sys.modules["mcp.server.fastmcp"] = types.SimpleNamespace(FastMCP=FastMCP)
exec(os.environ["TEST_MCP_SETUP"])

from nlp2sql.mcp_server import server


async def main():
    results = {}
    for name, (tool, arguments) in json.loads(os.environ["TEST_MCP_CALLS"]).items():
        results[name] = json.loads(await getattr(server, tool)(**arguments))
    print(json.dumps(results))


asyncio.run(main())
"""


def call_tools(
    calls: dict[str, tuple[str, dict[str, Any]]], *, cwd: Path, env: dict[str, str], setup: str = ""
) -> dict[str, Any]:
    """Run each tool with its arguments; each result parsed from its JSON.

    ``calls`` maps a name to (tool, keyword arguments). The child sees no provider key and
    no NLP2SQL_ variable of this process: only ``env`` configures it. ``setup`` is Python
    run in the child before the server is imported, such as
    ``from fakes.fake_postgres import FakePostgres; FakePostgres().install()``.
    """
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("NLP2SQL_") and not name.endswith("_API_KEY")
    }
    environment.update(env)
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])
    environment["TEST_MCP_CALLS"] = json.dumps(calls)
    environment["TEST_MCP_SETUP"] = setup
    child = subprocess.run(  # noqa: S603 (this module's own script)
        [sys.executable, "-c", CHILD],
        capture_output=True,
        text=True,
        env=environment,
        cwd=cwd,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-2000:]
    return json.loads(child.stdout.strip().splitlines()[-1])
