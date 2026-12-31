# nlp2sql MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io/) server that enables AI assistants to query databases using natural language.

## Overview

This MCP server provides **5 simple, idiomatic tools** optimized for BI analysts, executives, and developers:

| Tool | Description |
|------|-------------|
| `ask_database` | Ask questions in natural language, get SQL and optional results |
| `explore_schema` | Discover tables and columns in your database |
| `run_sql` | Execute SQL queries directly (read-only) |
| `list_databases` | List available database connections |
| `explain_sql` | Explain what a SQL query does in plain English |

## Features

- **Natural Language Queries**: Convert questions to SQL using AI
- **Direct Execution**: Execute queries and get results (read-only, secure)
- **Schema Discovery**: Explore database structure interactively
- **Multi-Provider Support**: OpenAI, Anthropic, Google Gemini, or an OpenAI-compatible server such as Ollama
- **Performance Optimized**: Service caching for fast subsequent calls (~5s vs ~50s)
- **Security First**: SQL injection protection, read-only enforcement

## Installation

The server is part of the `nlp2sql` package. The `mcp` extra installs the MCP SDK it needs and the `nlp2sql-mcp` command:

```bash
pip install 'nlp2sql[mcp]'
```

With [uv](https://docs.astral.sh/uv/) there is nothing to install first: `uvx` fetches the package and runs the command, which is what the configuration below does. Its `--python ">=3.11"` makes `uvx` run the server on a Python that nlp2sql supports. Without it `uvx` takes uv's default Python, and when that one is older than 3.11 the result depends on the uv version: uv 0.7.12 stops with "No solution found", and uv 0.13.12 starts `0.2.0rc23`, the last release that supports Python 3.10, without a warning.

If the machine has no Python 3.11 or later, uv downloads one and takes the newest it knows: Python 3.13 with uv 0.7.12 and Python 3.15 with uv 0.13.12. CI covers Python 3.11 to 3.15 on Linux. To choose the version, write it in place of `>=3.11`, for example `3.14`.

**Windows:** write `3.14` in place of `>=3.11`, so the arguments are `["--python", "3.14", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"]`. faiss-cpu, a dependency of nlp2sql, has no Windows wheel for Python 3.15 (none up to faiss-cpu 1.16.1), and `--python ">=3.11"` can pick Python 3.15 there. The install would then have to build faiss-cpu from source, which needs a native toolchain. This was not verified on Windows: it follows from the files faiss-cpu publishes on PyPI.

For MySQL or MariaDB, add the driver: `nlp2sql[mcp,mysql]`.

The server uses the 1.x API of the `mcp` SDK, and the extra keeps the SDK below 2.0.

## Configuration

### Claude Desktop / Claude Code

Add to your configuration file:

**macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
**Windows**: `%APPDATA%\Claude\claude_desktop_config.json`
**Claude Code**: `.mcp.json` in your project root

```json
{
  "mcpServers": {
    "nlp2sql": {
      "command": "uvx",
      "args": ["--python", ">=3.11", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"],
      "env": {
        "OPENAI_API_KEY": "${OPENAI_API_KEY}",
        "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY}",
        "GOOGLE_API_KEY": "${GOOGLE_API_KEY}",
        "NLP2SQL_DEFAULT_DB_URL": "postgresql://user:pass@localhost:5432/mydb",
        "NLP2SQL_DEMO_DB_URL": "postgresql://user:pass@localhost:5432/demo",
        "NLP2SQL_PROD_DB_URL": "postgresql://user:pass@prod-server:5432/production",
        "NLP2SQL_EMBEDDINGS_DIR": "/path/to/nlp2sql/embeddings"
      }
    }
  }
}
```

**Note:** set `NLP2SQL_EMBEDDINGS_DIR` to a writable directory, so the schema indexes are kept between restarts. Without it the server writes to `./embeddings`, and to `/tmp/nlp2sql_embeddings` when the directory a client starts it in is read-only, as with Claude Desktop (or to `~/.cache/nlp2sql/embeddings` when the one in `/tmp` is not this user's alone).

`NLP2SQL_MAX_ROWS` in `env` sets the largest `limit` the tools accept: 1000 by default, `all` for no maximum ([Row Limits](#row-limits)).

`NLP2SQL_SCHEMA_TIMEOUT` and `NLP2SQL_CONNECT_TIMEOUT` in `env` bound how long the tools read the schema (60 s per statement by default) and how long a connection attempt takes (10 s), `0` for no limit ([Database Time Limits](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#database-time-limits)).

If you installed the package with `pip` into an environment of your own, point `command` at the command of that environment and leave `args` empty:

```json
"command": "/path/to/venv/bin/nlp2sql-mcp",
"args": []
```

**Provider keys go in the `env` block.** The server reads `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GOOGLE_API_KEY` from its own environment, and a client starts it in a directory of its choosing, so a `.env` file of your project is not a place it looks for them. Claude Code replaces `${OPENAI_API_KEY}` in `.mcp.json` with the variable of your environment. The Claude Desktop documentation does not describe that replacement, so write the key itself there.

**Coming from a clone of the repository?** Until 0.2.0rc22 the configuration pointed at `/path/to/nlp2sql/mcp_server/server.py`. That file still starts the server, and it will be removed in a later release: switch to the `nlp2sql-mcp` command.

### Database Aliases

Configure databases using environment variables for security:

| Alias | Environment Variable | Use Case |
|-------|---------------------|----------|
| `default` | `NLP2SQL_DEFAULT_DB_URL` | Primary database |
| `demo` | `NLP2SQL_DEMO_DB_URL` | Demo/sandbox database |
| `local` | `NLP2SQL_LOCAL_DB_URL` | Local development |
| `test` | `NLP2SQL_TEST_DB_URL` | Test database |
| `prod` / `production` | `NLP2SQL_PROD_DB_URL` | Production database |

### AI Provider

The server uses the first provider that has an API key: `OPENAI_API_KEY`, then `ANTHROPIC_API_KEY`, then `GOOGLE_API_KEY`.

To use a local or self-hosted model instead, point it at a server that speaks the OpenAI API, such as Ollama or vLLM:

| Environment Variable | Meaning |
|---------------------|---------|
| `NLP2SQL_LLM_BASE_URL` | Address of the server, for example `http://localhost:11434/v1`. When it is set, the server uses it instead of the providers above |
| `NLP2SQL_LLM_MODEL` | Model to ask for, for example `llama3.2` |
| `NLP2SQL_LLM_API_KEY` | Key of that server, if it has one |

```json
"env": {
  "NLP2SQL_LLM_BASE_URL": "http://localhost:11434/v1",
  "NLP2SQL_LLM_MODEL": "llama3.2",
  "NLP2SQL_DEFAULT_DB_URL": "postgresql://user:pass@localhost:5432/mydb"
}
```

`OPENAI_API_KEY` is never sent to that server. `NLP2SQL_LLM_MODEL` and `NLP2SQL_LLM_API_KEY` are only read together with `NLP2SQL_LLM_BASE_URL`. See [OpenAI-compatible endpoints](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#openai-compatible-endpoints) for what differs on such a server, and for the context size of local models.

## Tools Reference

### 1. `ask_database` - Main Tool

Ask questions in natural language and get SQL queries with optional execution.

**Parameters:**
| Name | Type | Default | Description |
|------|------|---------|-------------|
| `question` | string | required | Your question in plain English |
| `database` | string | `"default"` | Database alias or connection URL |
| `schema` | string | `"public"` | Database schema to query (for non-public schemas) |
| `execute` | boolean | `false` | Execute the SQL and return results |
| `limit` | integer | `100` | Max rows to return; at most `NLP2SQL_MAX_ROWS` of the server (1000 by default), and a larger one is lowered to it |

**Examples:**

```
# Generate SQL only
ask_database("How many customers do we have?")

# Generate and execute
ask_database("Show top 10 products by revenue", execute=True)

# Use specific schema (non-public)
ask_database("How many chats are there?", schema="alpha_ui", execute=True)

# Use specific database and schema
ask_database("Count active users", database="prod", schema="sales", execute=True)

# With row limit
ask_database("List all orders", execute=True, limit=500)
```

**Response (execute=false):**
```json
{
  "sql": "SELECT COUNT(*) FROM customers",
  "explanation": "Counts total customers in the database",
  "confidence": 0.95
}
```

**Response (execute=true):**
```json
{
  "sql": "SELECT COUNT(*) FROM customers",
  "explanation": "Counts total customers in the database",
  "confidence": 0.95,
  "results": [{"count": 15234}],
  "row_count": 1,
  "execution_time_ms": 45.2,
  "truncated": false,
  "row_limit": 100,
  "executed_sql": "SELECT COUNT(*) FROM customers LIMIT 101"
}
```

`sql` is the SQL the model wrote; `executed_sql`, present only when it differs, is the SQL that ran, with the LIMIT the server added. `truncated` is true when the query had more rows than `row_limit`, which were not read. When `limit` was above the server's maximum, `row_limit_note` says that it was lowered. An execution error comes in `execution_error`, with `executed_sql` next to it when the server added a LIMIT.

**Response when the model wrote no SQL** (an empty answer, or only comments, for example because the schema has no data for the question): `no_query_reason` holds the model's reason, and nothing is executed, also with `execute=true`:
```json
{
  "sql": "",
  "explanation": "The schema has no weather data.",
  "confidence": 0.0,
  "no_query_reason": "The schema has no weather data."
}
```

**Warning when the question asks to change data:** nlp2sql only runs read-only queries. When the question has `delete`, `remove`, `drop`, `truncate`, `update`, `insert` or `alter` as a word, in any case, the response has a `warning` field, with and without `execute`, whatever SQL came back. A SELECT in place of the change still runs with `execute=true`:
```json
{
  "sql": "SELECT * FROM orders WHERE status = 'cancelled'",
  "explanation": "Lists the cancelled orders.",
  "confidence": 0.5,
  "warning": "The question asks to change data (\"delete\"). nlp2sql only runs read-only queries, so nothing was changed."
}
```
The check reads English words only: it misses a paraphrase such as "Give every barista a 10% raise.", and also matches a noun, as in "the biggest drop in revenue".

### 2. `explore_schema` - Schema Discovery

Explore database structure to understand available tables and columns.

**Parameters:**
| Name | Type | Default | Description |
|------|------|---------|-------------|
| `database` | string | `"default"` | Database alias or connection URL |
| `schema` | string | `"public"` | Database schema to explore |
| `table` | string | `null` | Get detailed info for specific table |
| `search` | string | `null` | Search tables by name pattern |

**Examples:**

```
# List all tables in public schema
explore_schema()

# List tables in a specific schema
explore_schema(schema="alpha_ui")

# Get specific table details
explore_schema(table="orders")

# Search for tables in a specific schema
explore_schema(schema="sales", search="customer")

# On specific database
explore_schema(database="prod", schema="analytics", search="user")
```

**Response (list tables):**
```json
{
  "database": "default",
  "total_tables": 25,
  "tables": [
    {"name": "customers", "columns": 12, "description": "Customer records"},
    {"name": "orders", "columns": 8, "description": "Order transactions"},
    {"name": "products", "columns": 15, "description": "Product catalog"}
  ]
}
```

**Response (table details):**
```json
{
  "table": "orders",
  "schema": "public",
  "description": "Order transactions",
  "columns": [
    {"name": "id", "type": "integer", "nullable": false, "description": "Primary key"},
    {"name": "customer_id", "type": "integer", "nullable": false, "description": "FK to customers"},
    {"name": "total_amount", "type": "numeric(10,2)", "nullable": false, "description": "Order total"},
    {"name": "created_at", "type": "timestamp", "nullable": false, "description": "Creation date"}
  ],
  "primary_keys": ["id"],
  "foreign_keys": [
    {"column": "customer_id", "references": "customers.id"}
  ],
  "row_count": 50000
}
```

### 3. `run_sql` - Execute SQL Directly

Execute SQL queries directly with security protections.

**Parameters:**
| Name | Type | Default | Description |
|------|------|---------|-------------|
| `sql` | string | required | SQL query to execute (SELECT only) |
| `database` | string | `"default"` | Database alias or connection URL |
| `schema` | string | `"public"` | Database schema context |
| `limit` | integer | `100` | Max rows to return; at most `NLP2SQL_MAX_ROWS` of the server (1000 by default), and a larger one is lowered to it |

**Examples:**

```
# Simple query
run_sql("SELECT * FROM users WHERE active = true LIMIT 10")

# Query on specific schema
run_sql("SELECT COUNT(*) FROM alpha_ui.chat", schema="alpha_ui")

# Aggregate query
run_sql("SELECT status, COUNT(*) FROM orders GROUP BY status")

# On specific database
run_sql("SELECT name, email FROM customers", database="prod")
```

**Response:**
```json
{
  "results": [
    {"status": "completed", "count": 4521},
    {"status": "pending", "count": 234},
    {"status": "cancelled", "count": 89}
  ],
  "columns": ["status", "count"],
  "row_count": 3,
  "execution_time_ms": 32.1,
  "truncated": false,
  "row_limit": 100,
  "executed_sql": "SELECT status, COUNT(*) FROM orders GROUP BY status LIMIT 101"
}
```

`columns` lists the keys of each row of `results`, in the order of the SQL. Each column has its own key: when two have the same name, the next one gets a number, so on PostgreSQL `SELECT COUNT(*), COUNT(DISTINCT user_id) FROM orders` returns `{"count": 12, "count_2": 7}`. The rows of `ask_database` have the same keys. An alias in the SQL gives a clearer name.

`executed_sql` is present only when the server added a LIMIT to the SQL, also in an error, since the database's message can quote it. `truncated` and `row_limit` are always there, and `row_limit_note` when `limit` was lowered to the server's maximum.

**Security:**
- Only `SELECT`, `WITH`, and `EXPLAIN` queries allowed
- `INSERT`, `UPDATE`, `DELETE`, `DROP`, etc. are blocked
- Multiple statements (SQL injection) are blocked
- Row limit: `limit` rows (100 by default), at most `NLP2SQL_MAX_ROWS` (1000 by default); `truncated` says when rows were cut
- Query timeout: 30 seconds, with no option to change it. A query that runs longer fails with an error that says `cancelled after 30 s (statement timeout)`

### 4. `list_databases` - Show Connections

List all configured database connections.

**Parameters:** None

**Example:**

```
list_databases()
```

**Response:**
```json
{
  "databases": [
    {"alias": "default", "status": "configured", "type": "postgres", "env_var": "NLP2SQL_DEFAULT_DB_URL"},
    {"alias": "demo", "status": "configured", "type": "postgres", "env_var": "NLP2SQL_DEMO_DB_URL"},
    {"alias": "prod", "status": "not_configured", "type": null, "env_var": "NLP2SQL_PROD_DB_URL"}
  ],
  "default": "default",
  "hint": "Use database alias in other tools, e.g., ask_database(..., database='demo')"
}
```

### 5. `explain_sql` - Query Explanation

Get a plain English explanation of what a SQL query does.

**Parameters:**
| Name | Type | Default | Description |
|------|------|---------|-------------|
| `sql` | string | required | SQL query to explain |
| `database` | string | `"default"` | Database context for accurate explanations |
| `schema` | string | `"public"` | Database schema of the query |

**Example:**

```
explain_sql("SELECT u.name, COUNT(o.id) FROM users u LEFT JOIN orders o ON u.id = o.user_id GROUP BY u.name HAVING COUNT(o.id) > 5")
```

**Response:**
```json
{
  "explanation": "This query retrieves user names and their order counts, showing only users with more than 5 orders. It uses a LEFT JOIN to include all users, even those without orders.",
  "sql": "SELECT u.name, COUNT(o.id) FROM users u LEFT JOIN orders o ON u.id = o.user_id GROUP BY u.name HAVING COUNT(o.id) > 5",
  "analysis": {},
  "provider": "anthropic"
}
```

## Usage Workflows

### For BI Analysts

```
1. list_databases()                              # See available databases
2. explore_schema(database="prod")               # Understand the data
3. explore_schema(table="sales")                 # Dive into specific tables
4. ask_database("Monthly revenue trend", execute=True)  # Get insights
```

### For Executives

```
# Single question, immediate answer
ask_database("What's our top selling product this quarter?", execute=True)
ask_database("How many new customers last month?", execute=True)
```

### For Developers

```
1. explore_schema(table="users")                 # Check table structure
2. ask_database("Find users inactive for 30 days")  # Get SQL suggestion
3. run_sql("SELECT ... WITH custom modifications")  # Execute refined query
```

## Performance

The MCP server uses intelligent caching for optimal performance:

| Call | Time | Notes |
|------|------|-------|
| First call | ~50s | Initializes AI service, loads schema, builds embeddings |
| Subsequent calls | ~5s | Uses cached service and schema |

**Why caching matters:**
- Schema embedding index is expensive to build
- AI provider initialization takes time
- Database metadata queries are cached

**Cache invalidation:**
- After a table is added or changed, run `nlp2sql cache clear --tables` with the server's `NLP2SQL_EMBEDDINGS_DIR`, then restart the server. A restart alone reads the table list saved on disk, for up to 24 hours by default
- Each database+provider combination has its own cache

## Security

### SQL Injection Protection

All SQL execution goes through security validation:

```python
# Allowed
"SELECT * FROM users"
"WITH active AS (SELECT ...) SELECT * FROM active"
"EXPLAIN SELECT * FROM orders"

# Blocked
"DELETE FROM users"
"SELECT * FROM users; DROP TABLE users"
"UPDATE users SET admin = true"
"INSERT INTO logs VALUES (...)"
```

### Blocked Operations

- `INSERT`, `UPDATE`, `DELETE`
- `DROP`, `TRUNCATE`, `ALTER`
- `CREATE`, `GRANT`, `REVOKE`
- `COPY`, `EXEC`, `CALL`
- Multiple statements (`;` injection)

### Read-only Transactions

Queries run in read-only transactions (PostgreSQL and Redshift) or on a read-only session (MySQL and MariaDB), so the database refuses a write even if the check above missed it. Configure the server with a database user that can only read; see [SECURITY.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/SECURITY.md#security-best-practices).

### Row Limits

- Default: 100 rows per call (`limit`). A `limit` below 1 is an error.
- Maximum: `NLP2SQL_MAX_ROWS` of the server, 1000 by default, `all` for no maximum. A larger `limit` is lowered to it, and `row_limit_note` in the result says so.
- The cut is done while reading: the server adds `LIMIT limit + 1` when the outer query has none, and stops reading after `limit + 1` rows when it could not, so a query with a large result of its own is not read whole. A LIMIT of the SQL that is smaller is kept.
- `truncated` is true when the query had more rows than `row_limit`; `executed_sql` is the SQL that ran, when the server added a LIMIT.
- On Redshift a query with a LIMIT of its own larger than `limit` is read whole and then cut ([Redshift](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/Redshift.md#reading-at-most-the-row-cap)).

### Connection URLs

Use an alias when you can: the model then never sees the connection URL. When a tool is called with a URL, its result shows the URL with `***` as the password, and an error that quotes the URL shows it the same way.

A `/`, `?`, `#`, `@`, `%`, `[` or `]` in the password must be URL-encoded (`%2F`, `%3F`, `%23`, `%40`, `%25`, `%5B`, `%5D`), for every database. A URL that cannot be read is refused with a message that repeats no part of it.

## Troubleshooting

### "No AI provider configured"

Set at least one API key:
```bash
export OPENAI_API_KEY="sk-..."
# or
export ANTHROPIC_API_KEY="sk-ant-..."
# or
export GOOGLE_API_KEY="..."
```

Or point the server at an OpenAI-compatible server with `NLP2SQL_LLM_BASE_URL` (see [AI Provider](#ai-provider)).

### "Database alias not configured"

Add the database URL to your config:
```json
{
  "env": {
    "NLP2SQL_DEFAULT_DB_URL": "postgresql://..."
  }
}
```

### "Schema '...' does not exist" or "has no tables"

The `schema` argument names a schema that does not exist. `ask_database`, `explain_sql` and `explore_schema` without `table` or `search` return an error with `"error_type": "SchemaNotFoundException"` that lists the schemas that do exist (for MySQL and MariaDB, the databases the user can see), and no provider is called. `run_sql` runs the SQL as it did in 0.2.3: on a PostgreSQL database without the schema, name the schema of each table in the SQL (`SELECT ... FROM sales.orders`). On PostgreSQL, `explore_schema` with `search` or `table` also answers as in 0.2.3: it finds no tables, or does not find the table. In MySQL and MariaDB every connection opens the schema's database, so `run_sql` and `explore_schema` with any arguments return the same error there. A schema that exists but has no tables is listed by `explore_schema` with no tables, and `ask_database` and `explain_sql` return an error for it with `"error_type": "SchemaException"`: there is nothing to ask about. On Redshift the schema is not checked, so a missing one is reported as having no tables.

### "Query rejected: Only SELECT, WITH, or EXPLAIN queries are allowed"

The `run_sql` tool only allows read-only queries for security. Use your database client directly for write operations.

### Slow first call

The first call takes ~50s to initialize. Subsequent calls are ~5s. This is expected behavior due to:
- Loading database schema
- Building embedding index
- Initializing AI provider

## Supported Databases

- **PostgreSQL** - Full support
- **Amazon Redshift** - Full support
- **MySQL and MariaDB** - Supported; install the driver with `pip install 'nlp2sql[mysql]'`
- SQLite, Oracle - Not supported

## Database URL Examples

```bash
# PostgreSQL
postgresql://username:password@localhost:5432/database

# PostgreSQL with schema
postgresql://username:password@localhost:5432/database?options=-csearch_path=myschema

# Amazon Redshift
redshift://username:password@cluster.region.redshift.amazonaws.com:5439/database

# With SSL
postgresql://username:password@localhost:5432/database?sslmode=require

# A password with / ? # @ % [ or ] is URL-encoded: p@ss/word becomes p%40ss%2Fword
postgresql://username:p%40ss%2Fword@localhost:5432/database

# MySQL and MariaDB (the database of the URL is the schema)
mysql://username:password@localhost:3306/database
mariadb://username:password@localhost:3306/database
```

## License

MIT License - same as nlp2sql
