# MySQL and MariaDB Support

`nlp2sql` reads and queries MySQL and MariaDB with the same DSL it uses for PostgreSQL. It is tested against MySQL 8.4 and MariaDB 11.4.

## Install

The driver, PyMySQL, is an optional dependency:

```bash
pip install 'nlp2sql[mysql]'
```

The extra also installs `cryptography`. MySQL 8 signs in with `caching_sha2_password`, which needs it when the connection has no TLS.

## Connect

```python
import nlp2sql
from nlp2sql import ProviderConfig

nlp = await nlp2sql.connect(
    "mysql://reader:password@localhost:3306/shop",
    provider=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
)

result = await nlp.ask("How many orders did each store receive last month?", validate=True)
```

These URL schemes are the same adapter:

```bash
mysql://user:password@host:3306/database
mariadb://user:password@host:3306/database
mysql+pymysql://user:password@host:3306/database
```

The server kind is detected on connect, not from the scheme.

From the CLI:

```bash
nlp2sql inspect --database-url mysql://reader:password@localhost:3306/shop
nlp2sql query --database-url mysql://reader:password@localhost:3306/shop --question "How many users are there?"
```

## A schema is a database

MySQL has no schemas inside a database. `nlp2sql` reads the database named in the URL, so the URL must name one. Leave `schema` at its default. A `schema` other than the default names another database of the same server:

```python
nlp = await nlp2sql.connect("mysql://reader:password@localhost:3306/shop", provider=..., schema="analytics")
```

Views are not listed, as with PostgreSQL. The row count of a table is the storage engine's estimate (`information_schema.TABLES.TABLE_ROWS`).

A database that does not exist raises `SchemaNotFoundException`, with the databases the user can see (the server's own `information_schema`, `mysql`, `performance_schema` and `sys` left out). Every connection opens the schema's database, so this happens as soon as the repository connects, for `nlp2sql validate`, `create_repository()` and the MCP tool `run_sql` too:

```text
Schema 'nope' does not exist, or user 'reader' has no access to it (in MySQL and MariaDB a schema is a database). Available schemas: analytics, shop
```

A user whose privileges cover some databases only gets this "or has no access" form: the server answers that user with error 1044 (access denied) whether or not the database exists. A user with privileges on every database gets error 1049 (unknown database) and the message `Schema 'nope' does not exist on this server`. The same goes for a misspelled database name in the URL. `SchemaNotFoundException` is a `SchemaException`, and also the `QueryGenerationException` that `connect()` raised for it in 0.2.3, so code that catches either keeps working. A database with no tables is an error for `connect()` and `nlp2sql query`, as in PostgreSQL.

## URL parameters

Only these query parameters are accepted. They are passed to PyMySQL by the same names:

| Parameter | Meaning |
|---|---|
| `charset` | Connection character set. Default `utf8mb4` |
| `connect_timeout`, `read_timeout`, `write_timeout` | Seconds. Without `connect_timeout`, `NLP2SQL_CONNECT_TIMEOUT` (10 s) applies. Without `read_timeout`, the connections that read the schema stop waiting 5 seconds after `NLP2SQL_SCHEMA_TIMEOUT` (60 s) ([Database Time Limits](CONFIGURATION.md#database-time-limits)); those of queries always stop 5 seconds after their statement timeout |
| `unix_socket` | Path of a local socket to use instead of the host |
| `ssl_ca`, `ssl_cert`, `ssl_key`, `ssl_key_password` | TLS certificate files |
| `ssl_verify_cert`, `ssl_verify_identity` | `true` or `false` |
| `ssl_disabled` | `true` turns TLS off |

```bash
mysql://reader:password@db.example.com:3306/shop?ssl_ca=/etc/ssl/certs/ca.pem&ssl_verify_identity=true
```

Any other parameter raises `ConfigurationException`. Some PyMySQL options are dangerous in a URL that a caller supplies: `local_infile` lets the server ask for files of the client machine, `init_command` runs SQL on connect, and `read_default_file` reads a local file.

## What protects the database

1. **The safety check** reads the query the way MySQL and MariaDB do. It rejects anything that is not a single `SELECT`, `WITH` or `EXPLAIN`, comments that the server runs (`/*! ... */`, `/*+ ... */`), `INTO OUTFILE`, and functions such as `load_file`, `sleep` and `benchmark`.
2. **Every connection is read-only** for its whole session (`SET SESSION TRANSACTION READ ONLY`). The server refuses a write with error 1792.
3. **One statement per query.** The driver does not ask the server for multiple statements, so a second statement after `;` is a syntax error.
4. **A statement timeout**: `max_execution_time` on MySQL, `max_statement_time` on MariaDB. MySQL's does not interrupt every statement, so the client also stops waiting 5 seconds after the limit. The error names the limit: `cancelled after 30 s (statement timeout)`, then the server's words, or `stopped waiting after 35 s, because the server did not finish its answer or stop the query at the 30 s statement timeout` when the client stopped waiting.

The database user's own permissions are the guard that still holds if one of these is bypassed. Create a user that can only read:

```sql
CREATE USER 'nlp2sql_reader'@'%' IDENTIFIED BY '...';
GRANT SELECT ON shop.* TO 'nlp2sql_reader'@'%';
```

This user cannot write, create tables (temporary ones included), write files with `INTO OUTFILE`, or read the `mysql` system database. Do not grant `FILE`: it lets a query read and write files on the database server.

The safety check rejects a string literal that contains a backslash before a quote (`'it\'s'`), because its end depends on the server's SQL mode. Write a quote inside a string as `''`. It also rejects a `\` or a `[` outside a string or a quoted name, a number with a point and an exponent without digits (`1.0e`), and a `--` right before a character that is not ASCII.

## Reading at most the row cap

An executed query keeps at most the row cap: 1,000 rows by default, `max_rows` in Python, `--max-rows` in the CLI, `limit` in the MCP tools ([Row cap](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#row-cap)). The query runs on an unbuffered cursor, so the driver reads rows as the server sends them, and stops after the cap plus one row.

- When the outer query has no LIMIT, nlp2sql adds `LIMIT cap + 1`: the server sends at most that many rows, and the connection ends normally.
- When it could not add one (the query has a larger LIMIT of its own, such as `LIMIT 5000000` or `LIMIT 10, 5000000`), the rest of the result is not read: nlp2sql closes the connection while the server is still sending, and the server stops the query at its next write. A result of 312.5 million rows is cut in under 5 seconds, and the query is gone from `SHOW PROCESSLIST` a second later. A server busy computing before it sends a row (a large sort, for example) stops at its next write or at the statement timeout.
- Each query cut this way counts in the server's `Aborted_clients` status variable, and MariaDB logs one `Aborted connection ... (Got an error writing communication packets)` warning for it; MySQL logs nothing at its default log verbosity. Expect them in a monitor of aborted connections.
- The read-only session and the statement timeout apply to the unbuffered cursor as before.

## SQL dialect

The prompt tells the model the rules that differ from PostgreSQL. Two PostgreSQL habits do not fail on MySQL; they return a wrong answer:

| PostgreSQL | What MySQL and MariaDB do | Write instead |
|---|---|---|
| `"order_date"` | A string literal: returns the text `order_date` | `` `order_date` `` |
| `first_name \|\| ' ' \|\| last_name` | Logical OR: returns `0` or `1` | `CONCAT(first_name, ' ', last_name)` |

The others fail with a syntax error, and `validate()` and `ask()` report them as warnings before the query runs:

| PostgreSQL | MySQL and MariaDB |
|---|---|
| `value::int` | `CAST(value AS SIGNED)` |
| `ILIKE` | `LIKE`, which ignores case with the default collations |
| `DATE_TRUNC('month', d)` | `DATE_FORMAT(d, '%Y-%m-01')`, `YEAR(d)`, `MONTH(d)` |
| `d - INTERVAL '1 month'` | `d - INTERVAL 1 MONTH` |
| `STRING_AGG(col, ', ')` | `GROUP_CONCAT(col SEPARATOR ', ')` |
| `FULL OUTER JOIN` | `LEFT JOIN ... UNION ... RIGHT JOIN` |
| `DISTINCT ON (...)` | `ROW_NUMBER() OVER (...)` in a subquery |
| `ORDER BY col NULLS LAST` | `ORDER BY col IS NULL, col` |
| `COUNT(*) FILTER (WHERE ...)` | `SUM(CASE WHEN ... THEN 1 ELSE 0 END)` |
| `generate_series()` | Not available |

MySQL also requires every selected column that is not inside an aggregate to be in `GROUP BY` (`ONLY_FULL_GROUP_BY`, on by default). MariaDB does not by default.

With `repair=True`, a failed query is classified by the server's error number. An unknown column, an unknown table, a syntax error or a timeout goes back to the model with a hint. A refused write, a permission error or a query that the client stopped waiting for does not: the server may have stopped answering, and other SQL would wait as long. A timeout is also recognized by its text without the number (`maximum statement execution time exceeded` or `max_statement_time exceeded`). The timeouts of a question are repaired once, and the SQL that timed out is not run again, as on PostgreSQL ([Error Handling](API.md#error-handling)).

## Not supported

- A server with `ANSI_QUOTES` or `NO_BACKSLASH_ESCAPES` in its SQL mode: only the safety check is tested in both modes. With `ANSI_QUOTES`, double quotes are names, not strings, and validation may not report a misspelt column in them.
- MySQL 5.7 and MariaDB before 10.11 have not been tested.
- The pgvector example repository is PostgreSQL only.

## Local test servers

```bash
cd docker
docker compose up -d mysql mariadb
```

MySQL listens on 3306 and MariaDB on 3307, both with the e-commerce schema of the PostgreSQL test database:

```bash
mysql://testuser:testpass@127.0.0.1:3306/testdb
mariadb://testuser:testpass@127.0.0.1:3307/testdb
```
