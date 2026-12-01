"""The MCP server is part of the package and starts with the ``nlp2sql-mcp`` command.

Until 0.2.0rc22 the server lived outside the package: using it took a clone of the
repository and the path to ``mcp_server/server.py`` in the MCP configuration.

Every case runs in a child process: importing the server configures logging for the
whole process, and the cases without the SDK replace it in ``sys.modules``.
"""

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS = {"ask_database", "explore_schema", "run_sql", "list_databases", "explain_sql"}

# What an MCP client sends first: the handshake, then a request for the tools
HANDSHAKE = "\n".join(
    json.dumps(message)
    for message in (
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "nlp2sql-tests", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
)


def _run(command: list[str], tmp_path: Path, stdin: str = "") -> subprocess.CompletedProcess:
    # No provider key and no database alias: nothing here may reach a provider or a database
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("NLP2SQL_") and not name.endswith("_API_KEY")
    }
    environment["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(  # noqa: S603 (commands built in this file)
        command, input=stdin, capture_output=True, text=True, env=environment, cwd=tmp_path, timeout=120, check=False
    )


def _python(code: str, tmp_path: Path) -> subprocess.CompletedProcess:
    return _run([sys.executable, "-c", code], tmp_path)


def test_the_command_is_declared() -> None:
    tomllib = pytest.importorskip("tomllib")  # Python 3.11 and later
    with (ROOT / "pyproject.toml").open("rb") as file:
        scripts = tomllib.load(file)["project"]["scripts"]

    assert scripts["nlp2sql-mcp"] == "nlp2sql.mcp_server:main"


def test_importing_the_package_loads_neither_the_server_nor_the_sdk(tmp_path: Path) -> None:
    child = _python(
        "import sys, nlp2sql.mcp_server\n"
        "print(sorted(name for name in sys.modules if name == 'mcp' or name == 'nlp2sql.mcp_server.server'))",
        tmp_path,
    )

    assert child.returncode == 0, child.stderr[-2000:]
    assert child.stdout.strip() == "[]"


@pytest.mark.parametrize(
    "stand_in",
    [
        pytest.param("None", id="sdk not installed"),
        # mcp 2.x: the package is there, FastMCP is not
        pytest.param("types.ModuleType('mcp')", id="sdk without FastMCP"),
    ],
)
def test_without_a_usable_sdk_the_command_says_what_to_install(tmp_path: Path, stand_in: str) -> None:
    child = _python(
        f"import sys, types\nsys.modules['mcp'] = {stand_in}\nfrom nlp2sql.mcp_server import main\nmain()",
        tmp_path,
    )

    assert child.returncode == 1
    assert "pip install 'nlp2sql[mcp]'" in child.stderr
    assert "Traceback" not in child.stderr


def test_another_missing_module_is_not_reported_as_a_missing_sdk(tmp_path: Path) -> None:
    child = _python(
        "import sys\nsys.modules['structlog'] = None\nfrom nlp2sql.mcp_server import main\nmain()",
        tmp_path,
    )

    assert child.returncode == 1
    assert "structlog" in child.stderr
    assert "nlp2sql[mcp]" not in child.stderr


def _sdk_installed() -> bool:
    # Asked of the installed distributions: in this test run ``import mcp`` finds the
    # tests/mcp package, not the SDK
    try:
        importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def _launchers() -> list:
    console_script = Path(sys.executable).parent / "nlp2sql-mcp"
    return [
        pytest.param([sys.executable, "-m", "nlp2sql.mcp_server"], id="python -m nlp2sql.mcp_server"),
        # Configurations written before the move point at this file
        pytest.param([sys.executable, str(ROOT / "mcp_server" / "server.py")], id="mcp_server/server.py"),
        pytest.param(
            [str(console_script)],
            id="nlp2sql-mcp",
            marks=pytest.mark.skipif(not console_script.exists(), reason="nlp2sql is not installed with its commands"),
        ),
    ]


@pytest.mark.parametrize("command", _launchers())
def test_the_server_answers_a_client_and_lists_its_tools(tmp_path: Path, command: list[str]) -> None:
    if not _sdk_installed():
        pytest.skip("needs the mcp extra")

    child = _run(command, tmp_path, stdin=HANDSHAKE + "\n")

    assert child.returncode == 0, child.stderr[-2000:]
    # stdout carries the protocol and nothing else: one JSON message per line
    answers = {message["id"]: message["result"] for message in map(json.loads, child.stdout.splitlines())}
    assert answers[1]["serverInfo"]["name"] == "nlp2sql"
    assert {tool["name"] for tool in answers[2]["tools"]} == TOOLS
