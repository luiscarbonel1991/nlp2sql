"""Queries that hide code inside literals must not reach PostgreSQL, through ask() or execute_query().

Before the literal-aware check, each SQL in BYPASSES passed is_safe_query and ran on the
docker database: the hidden COMMIT kept a table created by the query, pg_read_file returned
/etc/passwd, and pg_sleep held the connection. The model output is faked, as when a prompt
injection makes a real model write such SQL.
"""

import time
from collections.abc import Callable

import psycopg2
import pytest

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.sql_safety import DANGEROUS_SQL_FUNCTIONS, is_safe_query
from nlp2sql.exceptions import SecurityException

pytestmark = pytest.mark.integration

PROBE_TABLE = "nlp2sql_safety_probe"
SLEEP_SECONDS = 3

BYPASSES = {
    "dollar_quote_hides_commit": f"SELECT $$'$$; COMMIT; CREATE TABLE {PROBE_TABLE} (id int); SELECT $$'$$",
    "dollar_quote_hides_pg_read_file": "SELECT $$'$$, pg_read_file('/etc/passwd') AS leaked, $$'$$",
    "e_string_hides_pg_sleep": f"SELECT E'\\'' , pg_sleep({SLEEP_SECONDS}), ''",
}


def _probe_table_exists(url: str) -> bool:
    with psycopg2.connect(url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{PROBE_TABLE}",))
        return cursor.fetchone()[0]


def _assert_nothing_ran(url: str, started: float, rows) -> None:
    assert not _probe_table_exists(url), "the hidden COMMIT kept a table created by the query"
    assert "root:" not in repr(rows), "pg_read_file returned a server file"
    assert time.monotonic() - started < SLEEP_SECONDS, "pg_sleep ran"


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", BYPASSES.values(), ids=BYPASSES.keys())
async def test_ask_does_not_run_sql_that_hides_code_in_literals(sql, postgres_available, fake_openai, isolated_caches):
    nlp = await nlp2sql.connect(postgres_available, provider=ProviderConfig(provider="openai", api_key="sk-test"))
    fake_openai.sql = sql

    started = time.monotonic()
    result = await nlp.ask("Show me the users", validate=True)

    _assert_nothing_ran(postgres_available, started, result.rows)
    assert result.is_valid is False
    assert result.rows is None
    assert any("Not a read-only query" in error for error in result.validation["errors"])


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", BYPASSES.values(), ids=BYPASSES.keys())
async def test_execute_query_rejects_sql_that_hides_code_in_literals(sql, postgres_available):
    # The path of the MCP server's run_sql tool
    repository = PostgreSQLRepository(postgres_available)

    started = time.monotonic()
    with pytest.raises(SecurityException):
        await repository.execute_query(sql)

    _assert_nothing_ran(postgres_available, started, None)


@pytest.mark.asyncio
async def test_literals_and_comments_are_read_as_postgresql_reads_them(postgres_available):
    # Allowed queries must run as the single statement the check read
    repository = PostgreSQLRepository(postgres_available)

    result = await repository.execute_query(
        "SELECT $$it's; DELETE$$ AS note, E'a\\nb' AS escaped, 'x''y' AS doubled, \"id\" "
        "FROM users /* ; DELETE FROM users */ ORDER BY id; -- done; DELETE",
        limit=1,
    )

    assert result["results"] == [{"note": "it's; DELETE", "escaped": "a\nb", "doubled": "x'y", "id": 1}]


@pytest.mark.asyncio
async def test_row_limit_applies_to_a_query_that_ends_with_a_comment(postgres_available):
    repository = PostgreSQLRepository(postgres_available)

    result = await repository.execute_query("SELECT id FROM users -- every user", limit=2)

    assert result["row_count"] == 2


@pytest.mark.asyncio
async def test_a_function_can_be_called_with_a_dot(postgres_available: str) -> None:
    # PostgreSQL's attribute notation: (value).name is name(value)
    repository = PostgreSQLRepository(postgres_available)

    result = await repository.execute_query("SELECT ('abc'::text).length AS size")

    assert result["results"] == [{"size": 3}]
    with pytest.raises(SecurityException, match=r"prohibited function pg_sleep\(\)"):
        await repository.execute_query("SELECT (0::float8).pg_sleep")


IN_THE_URL = "client_encoding=EUC_JP"
PLAIN_STRINGS_WITH_ESCAPES = "options=-c%20standard_conforming_strings%3Doff"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "literal"),
    [
        pytest.param(IN_THE_URL, "E'5\u00a5'", id="escape-string"),
        pytest.param(IN_THE_URL, "E'5'\n'\u00a5'", id="escape-string-in-two-parts"),
        pytest.param(f"{IN_THE_URL}&{PLAIN_STRINGS_WITH_ESCAPES}", "'5\u00a5'", id="plain-string"),
    ],
)
async def test_the_check_reads_the_text_in_the_encoding_of_the_connection(
    postgres_available: str, settings: str, literal: str
) -> None:
    # EUC_JP sends a yen sign as the byte of a backslash
    sql = f"SELECT {literal} , ' , 7 AS b -- '"
    assert is_safe_query(sql) == (True, "")

    with pytest.raises(SecurityException, match="ambiguous"):
        await PostgreSQLRepository(f"{postgres_available}?{settings}").execute_query(sql)


@pytest.mark.asyncio
async def test_the_encoding_can_come_from_the_environment(
    postgres_available: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = PostgreSQLRepository(postgres_available)
    utf8 = await repository.execute_query("SELECT '5\u00a5' AS price")

    monkeypatch.setenv("PGCLIENTENCODING", "EUC_JP")

    assert utf8["results"] == [{"price": "5\u00a5"}]
    with pytest.raises(SecurityException, match="ambiguous"):
        await repository.execute_query("SELECT '5\u00a5' AS price")
    accepted = await repository.execute_query("SELECT '\u5186' AS yen, '\u00a5 5' AS price")
    assert accepted["results"] == [{"yen": "\u5186", "price": "\\ 5"}]


# Prohibited functions that are not in the catalog of every supported version of PostgreSQL
OF_EXTENSIONS = {
    *("dblink", "dblink_exec", "dblink_send_query", "dblink_connect", "dblink_connect_u"),
    *("dblink_open", "dblink_fetch", "dblink_close"),
    *("crosstab", "crosstab2", "crosstab3", "crosstab4", "connectby", "xpath_table"),
    *("pg_file_read", "pg_file_length", "pg_file_write", "pg_file_sync", "pg_file_rename", "pg_file_unlink"),
    *("pg_logdir_ls", "pg_logfile_rotate", "autoprewarm_dump_now", "autoprewarm_start_worker"),
    *("pg_stat_statements_reset", "heap_force_freeze", "heap_force_kill", "pg_truncate_visibility_map"),
}
OF_SOME_VERSIONS = {
    *("pg_start_backup", "pg_stop_backup", "pg_backup_start", "pg_backup_stop", "pg_log_standby_snapshot"),
    *("pg_read_file_old", "pg_rotate_logfile_old", "pg_ls_summariesdir", "pg_sync_replication_slots"),
    *("pg_stat_reset_subscription_stats", "pg_stat_reset_backend_stats"),
}


@pytest.fixture
def catalog(postgres_available: str) -> Callable[[str], set[str]]:
    def names(pattern: str) -> set[str]:
        with psycopg2.connect(postgres_available) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT proname FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace AND proname ~ %s",
                (pattern,),
            )
            return {name for (name,) in cursor.fetchall()}

    return names


@pytest.mark.parametrize(
    "family",
    [
        "^(query|cursor)_to_xml|^ts_(stat|rewrite)$",
        "^pg_(terminate|cancel)_backend$|^pg_reload_conf$|^set_config$|^pg_log_",
        "^pg_ls_|^pg_read_|^pg_stat_file$|^pg_rotate_logfile",
        "^lo_(creat|from_bytea|put|truncate|unlink|import|export)|^lowrite$",
        "^(next|set)val$|^pg_sleep",
        "^pg_(try_)?advisory_",
        "^pg_(logical_emit_message|create_restore_point|switch_wal|promote)$|^pg_wal_replay_(pause|resume)$|^pg_backup_",
        "^pg_(create|copy|drop)_.*replication_slot$|^pg_replication_slot_|^pg_logical_slot_get_|^pg_sync_",
        "^pg_replication_origin_(create|drop|advance|xact_|session_(setup|reset$))",
        "^pg_stat_reset",
        "^brin_.*summarize|^gin_clean_",
    ],
)
def test_every_function_of_a_family_is_prohibited(catalog: Callable[[str], set[str]], family: str) -> None:
    # Fails when a new version of PostgreSQL adds one to the family
    names = catalog(family)

    assert names
    assert names - set(DANGEROUS_SQL_FUNCTIONS) == set()


def test_every_prohibited_function_is_spelt_as_in_the_catalog(catalog: Callable[[str], set[str]]) -> None:
    prohibited = set(DANGEROUS_SQL_FUNCTIONS)

    assert prohibited - catalog(".") <= OF_EXTENSIONS | OF_SOME_VERSIONS <= prohibited
