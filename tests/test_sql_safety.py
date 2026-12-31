"""Read-only checks must look at SQL structure, not at the data inside string literals."""

import pytest

from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import apply_row_limit, has_statement, has_write_keyword, is_safe_query
from nlp2sql.exceptions import SecurityException


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM orders WHERE notes = 'customer asked to DELETE the account'",
        "SELECT name FROM products WHERE name = 'Gift Set'",
        "SELECT 'it''s an UPDATE' AS label",
        'SELECT "create" FROM audit_log',
    ],
)
def test_keywords_inside_literals_are_allowed(sql):
    assert is_safe_query(sql) == (True, "")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT dblink_exec('dbname=prod', 'DELETE FROM users')",
        "SELECT * FROM dblink('dbname=prod', 'SELECT 1') AS t(x int)",
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity",
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT nextval('orders_id_seq')",
        "SELECT pg_sleep(600)",
        "SELECT pg_sleep_for('10 minutes')",
        "SELECT pg_sleep_until('tomorrow')",
        # PostgreSQL's attribute notation: (value).name is name(value)
        "SELECT (600::float8).pg_sleep",
        'SELECT (600::float8) . /* s */ "pg_sleep"',
        "SELECT s.pg_sleep FROM CAST(600 AS float8) AS s",
    ],
)
def test_side_effecting_functions_are_rejected(sql):
    is_safe, error = is_safe_query(sql)
    assert is_safe is False
    assert "prohibited function" in error


@pytest.mark.parametrize(
    "call",
    [
        "dblink_connect('dbname=prod')",
        "pg_log_backend_memory_contexts(pid)",
        "pg_ls_dir('.')",
        "pg_stat_file('postgresql.conf')",
        "pg_rotate_logfile()",
        "lo_unlink(4242)",
        "pg_advisory_lock(1)",
        "pg_try_advisory_xact_lock(1, 2)",
        "pg_logical_emit_message(false, 'a', 'b')",
        "pg_switch_wal()",
        "pg_backup_start('nightly')",
        "pg_drop_replication_slot('standby')",
        "pg_replication_origin_advance('a', '0/1')",
        "pg_stat_reset()",
        "gin_clean_pending_list('posts_body_idx')",
    ],
)
def test_functions_that_act_outside_the_query_are_rejected(call: str) -> None:
    assert is_safe_query(f"SELECT {call}") == (False, f"Query calls prohibited function {call.split('(')[0]}()")


@pytest.mark.parametrize(
    "call",
    [
        "pg_size_pretty(pg_total_relation_size('orders'))",
        "pg_get_viewdef('monthly_sales')",
        "txid_current()",
        "currval('orders_id_seq')",
        "pg_current_wal_lsn()",
        "random()",
        "clock_timestamp()",
        "lo_get(4242)",
        # Sent at the COMMIT, and execute_query() ends with a ROLLBACK
        "pg_notify('orders', 'read')",
    ],
)
def test_functions_that_only_read_or_compute_are_allowed(call: str) -> None:
    assert is_safe_query(f"SELECT {call}") == (True, "")


@pytest.mark.parametrize("dialect", [None, DatabaseType.MYSQL])
@pytest.mark.parametrize("character", ["\0", "\ud800", "\udca0", "\udfff"], ids=["nul", "first", "raw-byte", "last"])
def test_text_with_a_character_no_server_reads_as_one_is_rejected(character: str, dialect: object) -> None:
    is_safe, error = is_safe_query(f"SELECT 'a{character}b' AS a", dialect=dialect)

    assert is_safe is False
    assert "NUL or half a surrogate pair" in error


def test_statement_hidden_after_a_literal_is_still_rejected():
    is_safe, _ = is_safe_query("SELECT 1 FROM t WHERE x = ''; DELETE FROM t; --'")
    assert is_safe is False


# Literals are found the way PostgreSQL finds them, so none of these can hide code
@pytest.mark.parametrize(
    "sql, reason",
    [
        ("SELECT $$'$$; COMMIT; CREATE TABLE probe (id int); SELECT $$'$$", "prohibited operation"),
        ("SELECT $$'$$; COMMIT; SELECT $$'$$", "Multiple SQL statements"),
        ("SELECT $tag$'$tag$; COMMIT; SELECT $tag$'$tag$", "Multiple SQL statements"),
        ("SELECT $$'$$, pg_read_file('/etc/passwd'), $$'$$", "prohibited function pg_read_file()"),
        (r"SELECT E'\'' , pg_sleep(600), ''", "ambiguous"),
        (r"SELECT 'a\'' , pg_sleep(600), ''", "ambiguous"),
        ("SELECT * INTO probe FROM users", "prohibited operation"),
        ("SELECT 1INTO probe FROM users", "prohibited operation"),
        ("SELECT 1; -- note\nDELETE FROM users", "prohibited operation"),
        ("SELECT 1 /* /* */ ; DELETE FROM users; /* */ */", "Nested comments"),
    ],
)
def test_literals_and_comments_cannot_hide_code(sql, reason):
    is_safe, error = is_safe_query(sql)
    assert is_safe is False
    assert reason in error


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "pg_sleep"(5)',
        "SELECT pg_catalog.pg_sleep(5)",
        "SELECT pg_sleep/**/(5)",
        "SELECT query_to_xml('select pg_read_file(''/etc/passwd'')', true, true, '')",
        "SELECT * FROM ts_stat('select to_tsvector(body) from posts')",
        "SELECT ts_rewrite('a'::tsquery, 'SELECT t, s FROM aliases')",
        "SELECT * FROM crosstab('SELECT region, month, total FROM sales') AS t(region text, jan int, feb int)",
        "SELECT * FROM connectby('staff', 'id', 'boss_id', '1', 3) AS t(id int, boss_id int, level int)",
        "SELECT * FROM xpath_table('id', 'body', 'posts', '/a', 'true') AS t(id int, a text)",
    ],
)
def test_prohibited_functions_are_found_however_they_are_written(sql):
    is_safe, error = is_safe_query(sql)
    assert is_safe is False
    assert "prohibited function" in error


@pytest.mark.parametrize(
    "sql, reason",
    [
        ("SELECT 'abc", "unterminated string"),
        ("SELECT 1 /* note", "unterminated comment"),
        ('SELECT "abc', "unterminated quoted identifier"),
        ("SELECT $$abc", "unterminated dollar-quoted"),
        ("SELECT 'C:\\' AS path", "ambiguous"),
        ('SELECT U&"pg\\005fsleep"(5)', "Unicode-escaped identifiers"),
    ],
)
def test_queries_the_check_cannot_read_reliably_are_rejected(sql, reason):
    is_safe, error = is_safe_query(sql)
    assert is_safe is False
    assert reason in error


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT $$it's a DELETE; really$$ AS note",
        "SELECT $q$-- not a comment$q$ AS note",
        "SELECT E'it''s' AS s, E'line\\nbreak' AS t, E'back\\\\slash' AS u",
        "SELECT name FROM users WHERE name LIKE '%\\_%'",
        "-- most active customers\nSELECT id FROM users",
        "/* DELETE later; */ SELECT id FROM users",
        "SELECT id FROM users; -- done",
        "SELECT id FROM users /* ; DELETE FROM users */",
        'SELECT "into", "set" FROM audit_log',
        "SELECT price$usd FROM products WHERE id = $1",
    ],
)
def test_literals_comments_and_quoted_names_are_still_allowed(sql):
    assert is_safe_query(sql) == (True, "")


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("SELECT * FROM users -- top users", "SELECT * FROM users LIMIT 100"),
        ("SELECT * FROM users; -- done", "SELECT * FROM users LIMIT 100"),
        ("SELECT * FROM users /* LIMIT 5 */", "SELECT * FROM users LIMIT 100"),
        ("SELECT $$LIMIT$$ AS word FROM users", "SELECT $$LIMIT$$ AS word FROM users LIMIT 100"),
        ("SELECT * FROM users LIMIT 5 -- five", "SELECT * FROM users LIMIT 5 -- five"),
    ],
)
def test_row_limit_is_not_hidden_by_comments_or_literals(sql, expected):
    assert apply_row_limit(sql, 100) == expected


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("", None),
        ("  \n\t ", None),
        ("-- The schema has no weather data", None),
        ("/* nothing to select */", None),
        ("-- no weather data\n/* none */\n", None),
        ("# The schema has no weather data", DatabaseType.MYSQL),
        ("# no weather data\n-- none", "mariadb"),
        # Characters that show nothing: PostgreSQL reads them as a name, but they are no SQL
        ("\u00a0", None),
        ("\u3000\u2028 \u00a0", None),
        ("\u200b", None),
        ("\ufeff-- The schema has no weather data", None),
        ("\u00a0# no weather data", DatabaseType.MYSQL),
    ],
    ids=[
        "empty",
        "blank",
        "dash-comment",
        "block-comment",
        "comments",
        "hash-comment-mysql",
        "hash-comment-mariadb",
        "no-break-space",
        "unicode-spaces",
        "zero-width-space",
        "byte-order-mark-and-comment",
        "no-break-space-and-hash-comment-mysql",
    ],
)
def test_text_with_only_comments_has_no_statement(sql: str, dialect: object) -> None:
    assert has_statement(sql, dialect=dialect) is False


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        # Under PostgreSQL rules # is an operator, not a comment
        ("# The schema has no weather data", None),
        ("I cannot answer this: the schema has no weather data.", None),
        # Read as an unterminated string literal: it keeps the path of a query
        ("I can't answer", None),
        ("DELETE FROM orders WHERE status = 'cancelled'", None),
        ("SELECT COUNT(*) FROM users", None),
        ("-- active users\nSELECT id FROM users", None),
        ("SELECT 1 # one", DatabaseType.MYSQL),
        # A byte-order mark joined to a word, and a quoted name, still show something
        ("\ufeffSELECT 1", None),
        ('" "', None),
    ],
    ids=[
        "hash-postgres",
        "prose",
        "unterminated-quote",
        "delete",
        "select",
        "comment-then-select",
        "select-mysql",
        "byte-order-mark-and-select",
        "quoted-blank-name",
    ],
)
def test_text_with_code_has_a_statement(sql: str, dialect: object) -> None:
    assert has_statement(sql, dialect=dialect) is True


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO orders (id) VALUES (1)",
        "update stores SET name = 'x'",
        "DELETE FROM orders WHERE status = 'cancelled'",
        "MERGE INTO orders USING staged ON orders.id = staged.id WHEN MATCHED THEN DELETE",
        "DROP TABLE reviews",
        "TRUNCATE reviews",
        "ALTER TABLE orders ADD COLUMN note text",
        "CREATE TABLE copy AS SELECT * FROM orders",
        "GRANT SELECT ON orders TO public",
        "REVOKE SELECT ON orders FROM public",
        "SELECT * FROM reviews ORDER BY created_at DESC LIMIT 5; DROP TABLE reviews",
        "WITH gone AS (DELETE FROM orders RETURNING id) SELECT count(*) FROM gone",
    ],
)
def test_statements_that_write_have_a_write_keyword(sql: str) -> None:
    assert has_write_keyword(sql) is True


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT pg_sleep(1)", None),
        ("SELECT id FROM orders WHERE note = 'please DELETE my account'", None),
        ('SELECT "update", "drop" FROM audit_log', None),
        ("SELECT id FROM orders -- DELETE later", None),
        ("SELECT id FROM orders /* DROP TABLE orders */", None),
        ("SELECT deleted_at, updated_by FROM orders", None),
        ("SELECT id FROM orders # DELETE later", DatabaseType.MYSQL),
        ("SELECT id INTO copy FROM orders", None),
        # Unterminated: what is code and what is a literal cannot be told
        ("DELETE FROM orders WHERE note = 'open", None),
        ("There is no column for the last update, so I can't answer", None),
        ("--\u00faltimo update\nSELECT id FROM [orders]", DatabaseType.MYSQL),
        ("", None),
    ],
    ids=[
        "prohibited-function",
        "literal",
        "quoted-names",
        "dash-comment",
        "block-comment",
        "longer-words",
        "hash-comment-mysql",
        "select-into",
        "unreadable",
        "words",
        "comment-without-a-space-mysql",
        "empty",
    ],
)
def test_reads_and_unreadable_text_have_no_write_keyword(sql: str, dialect: object) -> None:
    assert has_write_keyword(sql, dialect=dialect) is False


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("DELETE FROM orders WHERE note = 'a\0b'", None),
        ("DELETE FROM orders WHERE note = '\ud83d'", None),
        ("UPDATE [orders] SET status = 'done'", DatabaseType.MYSQL),
        ("WITH old AS (SELECT [id] FROM [orders]) DELETE FROM orders", DatabaseType.MYSQL),
        ("SELECT id FROM [orders]; DELETE FROM [orders]", DatabaseType.MYSQL),
        (r"DELETE FROM order\_items WHERE id = 1", DatabaseType.MYSQL),
        (r"\ DELETE FROM orders", DatabaseType.MYSQL),
        ("SELECT 1.e; UPDATE orders SET discount = 1.e", DatabaseType.MYSQL),
        ("--\u00e9limine\nDELETE FROM orders WHERE id < 10", DatabaseType.MYSQL),
        ("DELETE FROM orders --\u00a0all of them", DatabaseType.MYSQL),
        ("SELECT 5--1; DELETE FROM orders", DatabaseType.MYSQL),
    ],
    ids=[
        "nul",
        "half-a-surrogate-pair",
        "bracket-mysql",
        "after-a-cte-with-brackets-mysql",
        "second-statement-mysql",
        "backslash-mysql",
        "after-a-backslash-mysql",
        "empty-exponent-mysql",
        "after-dashes-without-a-space-mysql",
        "no-break-space-mysql",
        "two-minus-signs-mysql",
    ],
)
def test_a_write_in_a_text_that_servers_read_differently_has_a_write_keyword(sql: str, dialect: object) -> None:
    assert is_safe_query(sql, dialect=dialect)[0] is False
    assert has_write_keyword(sql, dialect=dialect) is True


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        # Row locks: UPDATE after FOR or KEY
        ("SELECT * FROM orders FOR UPDATE", None),
        ("SELECT * FROM orders WHERE id = 1 for no key update", None),
        ("SELECT id FROM orders FOR /* lock */ UPDATE OF orders NOWAIT", None),
        ("SELECT * FROM orders FOR UPDATE", DatabaseType.MYSQL),
        # MySQL's INSERT(str, pos, len, newstr) string function
        ("SELECT INSERT(name, 1, 0, 'x') FROM products", DatabaseType.MYSQL),
        ("SELECT insert /* at 1 */ (name, 1, 0, 'x') FROM products", "mariadb"),
    ],
    ids=[
        "for-update",
        "for-no-key-update",
        "for-update-after-a-comment",
        "for-update-mysql",
        "insert-function-mysql",
        "insert-function-mariadb",
    ],
)
def test_reads_with_update_or_insert_have_no_write_keyword(sql: str, dialect: object) -> None:
    assert has_write_keyword(sql, dialect=dialect) is False


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT id FROM orders FOR UPDATE; UPDATE orders SET status = 'done'", None),
        ("UPDATE orders SET status = 'done' WHERE id IN (SELECT id FROM orders FOR UPDATE)", None),
        # KEY UPDATE, but the INSERT counts
        ("INSERT INTO orders (id) VALUES (1) ON DUPLICATE KEY UPDATE id = 1", DatabaseType.MYSQL),
        ("INSERT stores (name) VALUES ('Madrid')", DatabaseType.MYSQL),
        ("INSERT INTO products (name) SELECT INSERT(name, 1, 0, 'x') FROM products", DatabaseType.MYSQL),
        # PostgreSQL has no INSERT() function
        ("SELECT INSERT(name, 1, 0, 'x') FROM products", None),
    ],
    ids=[
        "update-after-a-row-lock",
        "update-with-a-row-lock",
        "insert-on-duplicate-key-update-mysql",
        "insert-without-into-mysql",
        "insert-of-the-insert-function-mysql",
        "insert-call-postgres",
    ],
)
def test_a_real_update_or_insert_still_has_a_write_keyword(sql: str, dialect: object) -> None:
    assert has_write_keyword(sql, dialect=dialect) is True


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        # A model answering "which store had the biggest drop?"
        ("SELECT s.name, a - b AS drop FROM s ORDER BY drop DESC", None),
        ("SELECT 5 AS update", None),
        ("SELECT t.update FROM t", None),
        ("SELECT drop.col FROM t AS drop", None),
        ("SELECT name FROM drop.stores", None),
        ("SELECT store, a - b AS drop FROM s ORDER BY store, drop DESC", None),
        ("SELECT a - b AS Delete FROM s ORDER BY DELETE", None),
        ('SELECT a - b AS "drop" FROM s ORDER BY drop DESC', None),
        ("SELECT a - b AS `drop` FROM s ORDER BY drop DESC", DatabaseType.MYSQL),
        # An alias from a subquery or a CTE, inside a function call
        ("SELECT store, MAX(drop) FROM (SELECT store, a - b AS drop FROM s) x GROUP BY store", None),
        ("WITH c AS (SELECT store, a - b AS drop FROM s) SELECT store, ROUND(drop, 2) FROM c ORDER BY drop DESC", None),
        ("SELECT a AS update FROM t FOR UPDATE", None),
    ],
    ids=[
        "alias-used-in-order-by",
        "alias",
        "qualified-column",
        "qualified-by-a-table-alias",
        "qualified-by-a-schema",
        "alias-after-a-comma",
        "alias-in-other-cases",
        "quoted-alias",
        "backtick-alias-mysql",
        "alias-of-a-subquery-in-a-call",
        "alias-of-a-cte-in-a-call",
        "alias-and-a-row-lock",
    ],
)
def test_a_write_word_used_as_a_name_is_not_a_write_keyword(sql: str, dialect: object) -> None:
    assert has_write_keyword(sql, dialect=dialect) is False
    # The read-only check still refuses it: a new query can use another name
    assert is_safe_query(sql, dialect=dialect)[0] is False


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("DELETE FROM orders WHERE status = 'cancelled'", None),
        ("WITH gone AS (DELETE FROM orders RETURNING id) SELECT count(*) FROM gone", None),
        ("SELECT 1; DROP TABLE reviews", None),
        ("INSERT INTO t SELECT 1 AS update", None),
        ("MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET x = s.x", None),
        ("INSERT INTO t (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET id = 1", None),
        ("CREATE TABLE x AS SELECT 1", None),
        ("EXPLAIN ANALYZE DELETE FROM t", None),
        ("UPDATE t SET x = 1", None),
        ("UPDATE s.t SET x = 1", None),
        ("DELETE FROM drop.t", None),
        # The word is an alias too, and a statement starts with it
        ("DELETE FROM t WHERE id IN (SELECT id AS delete FROM s)", None),
        ("SELECT 1 AS delete; DELETE FROM t", None),
        ("SELECT 1 AS update; UPDATE t SET x = 1", DatabaseType.MYSQL),
        ("SELECT 1 AS delete; EXPLAIN DELETE FROM t", None),
        ("SELECT 1 AS delete; EXPLAIN ANALYZE DELETE FROM t", None),
        ("SELECT 1 AS delete; EXPLAIN ANALYSE DELETE FROM t", None),
        ("SELECT 1 AS delete; EXPLAIN VERBOSE DELETE FROM t", None),
        ("SELECT 1 AS delete; EXPLAIN (ANALYZE) DELETE FROM t", None),
        ("SELECT 1 AS delete; WITH d AS (DELETE FROM t RETURNING *) SELECT 1", None),
        ("WITH d AS MATERIALIZED (DELETE FROM t RETURNING *) SELECT 1 AS delete FROM d", None),
        ("WITH x AS (SELECT id AS delete FROM t) DELETE FROM t WHERE id IN (SELECT delete FROM x)", None),
    ],
    ids=[
        "delete",
        "delete-in-a-cte",
        "second-statement",
        "insert-of-an-alias",
        "merge-then-update",
        "insert-on-conflict-do-update",
        "create-table-as",
        "explain-analyze-delete",
        "update",
        "update-of-a-qualified-table",
        "delete-from-a-qualified-table",
        "delete-with-an-alias-named-delete",
        "alias-then-delete",
        "alias-then-update-mysql",
        "alias-then-explain-delete",
        "alias-then-explain-analyze-delete",
        "alias-then-explain-analyse-delete",
        "alias-then-explain-verbose-delete",
        "alias-then-explain-options-delete",
        "alias-then-delete-in-a-cte",
        "delete-in-a-materialized-cte-then-alias",
        "alias-in-a-cte-then-delete",
    ],
)
def test_a_write_still_has_a_write_keyword_when_its_word_is_also_a_name(sql: str, dialect: object) -> None:
    assert has_write_keyword(sql, dialect=dialect) is True


# Shared row locks are refused like FOR UPDATE: a query that only reads must not lock rows,
# and the read-only sessions of MySQL and MariaDB take them (#160)
@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT * FROM orders FOR SHARE", None),
        ("SELECT * FROM orders for key share", None),
        ("SELECT id FROM orders FOR /* lock */ SHARE OF orders NOWAIT", None),
        ("SELECT * FROM (SELECT * FROM orders FOR SHARE) AS locked", None),
        ("SELECT * FROM orders FOR SHARE SKIP LOCKED", DatabaseType.MYSQL),
        ("SELECT * FROM orders LOCK IN SHARE MODE", DatabaseType.MYSQL),
        ("select * from orders lock in share mode", "mariadb"),
    ],
    ids=[
        "for-share",
        "for-key-share",
        "for-share-after-a-comment",
        "for-share-in-a-subquery",
        "for-share-mysql",
        "lock-in-share-mode-mysql",
        "lock-in-share-mode-mariadb",
    ],
)
def test_shared_row_locks_are_refused(sql: str, dialect: object) -> None:
    assert is_safe_query(sql, dialect=dialect) == (False, "Query contains prohibited operation")


def test_a_shared_lock_only_counts_in_the_code() -> None:
    assert is_safe_query("SELECT 'FOR SHARE' AS note FROM orders -- FOR SHARE") == (True, "")
    assert is_safe_query("SELECT 'FOR SHARE' AS note FROM orders FOR SHARE")[0] is False


@pytest.mark.asyncio
async def test_the_repository_refuses_a_shared_lock_and_a_new_query_can_do_without_it() -> None:
    sql = "SELECT * FROM orders FOR SHARE"
    repository = PostgreSQLRepository("postgresql://reader:s3cret@127.0.0.1:1/shop")
    # Refused before any connection: nothing is reached
    repository._initialized = True

    with pytest.raises(SecurityException, match=r"^Query rejected: Query contains prohibited operation$") as raised:
        await repository.execute_query(sql)

    info = DefaultErrorClassifier().classify(str(raised.value), DatabaseType.POSTGRES, sql)
    assert info.category != "read_only"
    assert info.retryable is True
