"""The row cap of the MCP tools run_sql and ask_database (#160).

The tools' ``limit`` stays 100 by default. The server's ceiling is NLP2SQL_MAX_ROWS (1000 by
default, ``all`` for none): a larger ``limit`` is lowered to it and ``row_limit_note`` says
so, where before any limit above 1000 was lowered to 1000 without a word. A ``limit`` below 1
is an error, where 0 used to return no rows. Both tools say whether the rows were cut
(``truncated``), the cap (``row_limit``) and, when nlp2sql added a LIMIT, the SQL that ran
(``executed_sql``), also with an error. ``ask_database`` used to return its SQL without the
LIMIT it ran with.

The server runs in a child process with a stand-in for the mcp SDK, which CI does not
install, and because importing the server configures logging for the whole process.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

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

from nlp2sql.exceptions import SchemaException
from nlp2sql.mcp_server import server

URL = "postgresql://reader:secret@db.example.com:5432/shop"
SQL = "SELECT g FROM events"


class Repository:
    # The keys of a built-in repository, or only the four of a repository written before #160
    schema_name = "public"

    def __init__(self):
        self.limits = []
        self.answer = {}
        self.error = None

    async def execute_query(self, sql, limit):
        self.limits.append(limit)
        if self.error is not None:
            raise self.error
        return {"results": [{"g": 1}], "columns": ["g"], "row_count": 1, "execution_time_ms": 1.0, **self.answer}


class Service:
    def __init__(self):
        self.questions = 0

    async def generate_sql(self, question, database_type):
        self.questions += 1
        return {"sql": SQL}


repository = Repository()
service = Service()


async def get_repository(database_url, schema_name="public"):
    return repository


async def get_cached_service(database_url, database_type, provider=None, schema_name="public"):
    return service


server._get_repository = get_repository
server._get_cached_service = get_cached_service
results = {}


async def call(name, tool, answer=None, error=None, **arguments):
    repository.limits.clear()
    repository.answer = answer or {}
    repository.error = error
    questions = service.questions
    output = json.loads(await tool(database=URL, **arguments))
    results[name] = {"output": output, "limits": list(repository.limits), "questions": service.questions - questions}


BUILT_IN = {"truncated": True, "row_limit": 100, "executed_sql": f"{SQL} LIMIT 101"}


async def main():
    if os.environ.get("SCENARIOS") == "environment":
        await call("default limit above the variable", server.run_sql, sql=SQL)
        print(json.dumps(results))
        return
    server.settings.max_rows = 1000
    await call("run_sql default", server.run_sql, answer=BUILT_IN, sql=SQL)
    await call("run_sql above the ceiling", server.run_sql, sql=SQL, limit=5000)
    await call("run_sql at the ceiling", server.run_sql, sql=SQL, limit=1000)
    await call("run_sql as written", server.run_sql, sql=SQL, limit=10,
               answer={"truncated": False, "row_limit": 10, "executed_sql": SQL})
    await call("run_sql zero", server.run_sql, sql=SQL, limit=0)
    await call("run_sql negative", server.run_sql, sql=SQL, limit=-1)
    await call("run_sql error", server.run_sql, sql=SQL,
               error=SchemaException('Query execution failed: syntax error at or near "LIMIT"',
                                     {"executed_sql": f"{SQL} LIMIT 101"}))
    await call("ask_database default", server.ask_database, answer=BUILT_IN, question="Events?", execute=True)
    await call("ask_database above the ceiling", server.ask_database, question="Events?", execute=True, limit=5000)
    await call("ask_database zero", server.ask_database, question="Events?", execute=True, limit=0)
    await call("ask_database error", server.ask_database, question="Events?", execute=True,
               error=SchemaException("Query execution failed: canceled", {"executed_sql": f"{SQL} LIMIT 101"}))
    await call("ask_database not executed", server.ask_database, question="Events?")
    server.settings.max_rows = None
    await call("run_sql no ceiling", server.run_sql, sql=SQL, limit=5000)
    await call("run_sql above a bigint", server.run_sql, sql=SQL, limit=2**63)
    print(json.dumps(results))


asyncio.run(main())
"""


def _run(tmp_path: Path, extra: dict[str, str]) -> dict[str, Any]:
    # No provider key, no NLP2SQL_ variable of the shell and no .env in the working directory
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("NLP2SQL_") and not name.endswith("_API_KEY")
    }
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment.update(extra)
    child = subprocess.run(  # noqa: S603 (this file's own script)
        [sys.executable, "-c", CHILD],
        capture_output=True,
        text=True,
        env=environment,
        cwd=tmp_path,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-2000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return _run(tmp_path_factory.mktemp("mcp_row_cap"), {})


def test_run_sql_passes_the_cut_and_the_sql_that_ran(results: dict[str, Any]) -> None:
    run = results["run_sql default"]

    assert run["limits"] == [100]
    assert run["output"]["truncated"] is True
    assert run["output"]["row_limit"] == 100  # noqa: PLR2004
    assert run["output"]["executed_sql"] == "SELECT g FROM events LIMIT 101"
    assert "row_limit_note" not in run["output"]


def test_a_limit_above_the_ceiling_is_lowered_with_a_note(results: dict[str, Any]) -> None:
    for name in ("run_sql above the ceiling", "ask_database above the ceiling"):
        run = results[name]
        assert run["limits"] == [1000], name
        # A repository written before #160 returns no row_limit: the tool's own
        assert run["output"]["row_limit"] == 1000, name  # noqa: PLR2004
        assert run["output"]["truncated"] is False, name
        assert run["output"]["row_limit_note"] == (
            "limit 5000 is above this server's maximum of 1000 rows (NLP2SQL_MAX_ROWS): at most 1000 rows were read"
        ), name
    # A limit at the ceiling is not lowered: no note
    assert results["run_sql at the ceiling"]["limits"] == [1000]
    assert "row_limit_note" not in results["run_sql at the ceiling"]["output"]


def test_with_no_ceiling_the_limit_is_kept(results: dict[str, Any]) -> None:
    # NLP2SQL_MAX_ROWS=all; before, any limit above 1000 was lowered to 1000
    run = results["run_sql no ceiling"]

    assert run["limits"] == [5000]
    assert run["output"]["row_limit"] == 5000  # noqa: PLR2004
    assert "row_limit_note" not in run["output"]


def test_a_limit_too_large_for_the_database_names_no_value_the_tool_refuses(results: dict[str, Any]) -> None:
    # With no ceiling, LIMIT limit + 1 must still be a bigint. The tool's limit is an
    # integer: the error must not ask for None, which the tool's schema refuses
    run = results["run_sql above a bigint"]

    assert run["limits"] == []
    assert run["output"]["error_type"] == "ValueError"
    assert run["output"]["error"] == ("limit must be at most 9223372036854775806; got 9223372036854775808")


def test_executed_sql_only_when_nlp2sql_changed_it(results: dict[str, Any]) -> None:
    run = results["run_sql as written"]

    assert run["output"]["row_limit"] == 10  # noqa: PLR2004
    assert "executed_sql" not in run["output"]
    assert "executed_sql" not in results["run_sql above the ceiling"]["output"]


@pytest.mark.parametrize("name", ["run_sql zero", "run_sql negative", "ask_database zero"])
def test_a_limit_below_1_is_an_error_and_nothing_runs(results: dict[str, Any], name: str) -> None:
    run = results[name]

    assert run["output"]["error_type"] == "ValueError"
    assert run["output"]["error"].startswith("limit must be a whole number of 1 or more; got ")
    assert run["limits"] == []
    # ask_database does not ask the model either
    assert run["questions"] == 0


def test_an_error_of_run_sql_carries_the_sql_that_ran(results: dict[str, Any]) -> None:
    output = results["run_sql error"]["output"]

    assert output["error"] == 'Query execution failed: syntax error at or near "LIMIT"'
    assert output["executed_sql"] == "SELECT g FROM events LIMIT 101"


def test_ask_database_returns_the_sql_it_ran(results: dict[str, Any]) -> None:
    output = results["ask_database default"]["output"]

    assert output["sql"] == "SELECT g FROM events"
    assert output["executed_sql"] == "SELECT g FROM events LIMIT 101"
    assert (output["truncated"], output["row_limit"]) == (True, 100)
    assert results["ask_database default"]["limits"] == [100]


def test_an_execution_error_of_ask_database_carries_the_sql_that_ran(results: dict[str, Any]) -> None:
    output = results["ask_database error"]["output"]

    assert output["execution_error"] == "Failed to execute: Query execution failed: canceled"
    assert output["executed_sql"] == "SELECT g FROM events LIMIT 101"
    assert output["results"] is None
    assert "truncated" not in output


def test_ask_database_without_execute_has_no_row_cap(results: dict[str, Any]) -> None:
    output = results["ask_database not executed"]["output"]

    assert results["ask_database not executed"]["limits"] == []
    assert not {"results", "truncated", "row_limit", "executed_sql", "row_limit_note"} & set(output)
    # The same output as before #160, next to the run above that executed
    assert results["ask_database default"]["output"]["truncated"] is True


def test_the_ceiling_comes_from_the_environment(tmp_path: Path) -> None:
    # A server with NLP2SQL_MAX_ROWS below 100 lowers the tools' default limit on every call
    run = _run(tmp_path, {"NLP2SQL_MAX_ROWS": "50", "SCENARIOS": "environment"})["default limit above the variable"]

    assert run["limits"] == [50]
    assert run["output"]["row_limit_note"] == (
        "limit 100 is above this server's maximum of 50 rows (NLP2SQL_MAX_ROWS): at most 50 rows were read"
    )
