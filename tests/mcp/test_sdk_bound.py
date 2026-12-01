"""The MCP server and the version of the mcp SDK it asks for.

server.py imports FastMCP, which exists only in mcp 1.x: 2.x renamed it to MCPServer, and
the import fails. The bound lives in the ``mcp`` extra of the package, and the README tells
people to install that extra instead of the SDK by hand.
"""

import re
from pathlib import Path

import pytest

tomllib = pytest.importorskip("tomllib")

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "src" / "nlp2sql" / "mcp_server" / "server.py"
README = ROOT / "mcp_server" / "README.md"


def _uses_the_1x_api() -> bool:
    return "from mcp.server.fastmcp import FastMCP" in SERVER.read_text()


def _mcp_requirement() -> str:
    with (ROOT / "pyproject.toml").open("rb") as file:
        extra = tomllib.load(file)["project"]["optional-dependencies"]["mcp"]
    return next(dependency for dependency in extra if re.match(r"mcp\b", dependency))


def test_a_server_on_the_1x_api_does_not_accept_mcp_2() -> None:
    if not _uses_the_1x_api():
        pytest.skip("server.py no longer imports FastMCP: the bound can be lifted")

    assert "<2" in _mcp_requirement()


def test_the_readme_installs_the_extra() -> None:
    """The extra carries the bound, so no install line names the SDK itself."""
    install_lines = [line for line in README.read_text().splitlines() if re.match(r"(pip install|uv add) ", line)]

    assert install_lines
    assert all("nlp2sql[mcp]" in line for line in install_lines)
