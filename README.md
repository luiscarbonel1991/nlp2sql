<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/luiscarbonel1991/nlp2sql/main/assets/nlp2sql-hero-dark.svg">
    <img src="https://raw.githubusercontent.com/luiscarbonel1991/nlp2sql/main/assets/nlp2sql-hero-light.svg" alt="nlp2sql: natural language to SQL, with pluggable databases and LLMs" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://pepy.tech/projects/nlp2sql"><img src="https://static.pepy.tech/personalized-badge/nlp2sql?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads" alt="PyPI Downloads"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11+-blue.svg" alt="Python 3.11+"></a>
</p>

# nlp2sql

**Natural language to SQL for Python, with pluggable databases and LLM providers**

`nlp2sql` turns a question in plain language into SQL for your database. It can also run the query read-only and return the rows. It is a Python library with one entry point, `connect()`, and it comes with a CLI and an MCP server.

`0.2.0` is the first stable release. [Public API and Versioning](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#public-api-and-versioning) says which names semantic versioning covers.

## Features

- **One entry point**: `connect()` returns an `NLP2SQL` client with `ask()`, `validate()`, `explain()`, and `suggest()`
- **Business-aware generation**: optional `SemanticContext` adds canonical tables, metrics, dimensions, rules, and mappings
- **SQL, or SQL and rows**: `ask()` returns the SQL; with `validate=True` it also runs the query and returns the rows; with `repair=True` a query that fails goes back to the model to be corrected
- **Read-only execution**: queries pass a safety check and run in read-only transactions; connect with a database user that can only read (see [SECURITY.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/SECURITY.md#security-best-practices))
- **Few-shot examples**: pass example lists directly or use an example repository implementation
- **Large schema support**: FAISS plus TF-IDF hybrid retrieval, schema filters, and disk-backed caches
- **Multiple providers**: OpenAI, Anthropic, and Gemini built in; OpenAI-compatible servers such as Ollama and vLLM through `base_url`; or your own `AIProviderPort` passed to `connect()`
- **Database support**: PostgreSQL, Amazon Redshift, MySQL and MariaDB built in; register a `SchemaRepositoryPort` implementation with `RepositoryFactory.register()` and pass `database_type=` to `connect()` to add another database
- **CLI and MCP server**: the `nlp2sql` command, and `nlp2sql-mcp` for Claude Code, Claude Desktop and other MCP clients
- **Async by default**: built for services, APIs, notebooks, and workers

## Documentation

| Document | Description |
|----------|-------------|
| [Architecture](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ARCHITECTURE.md) | Runtime flow, services, ports, and diagrams |
| [API Reference](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md) | Python API, CLI, hooks, metadata, and which names are public |
| [Configuration](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md) | Environment variables, examples, semantic context, cache behavior |
| [Enterprise Guide](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ENTERPRISE.md) | Governed usage, scale, and deployment patterns |
| [Redshift Support](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/Redshift.md) | Redshift-specific notes using public examples |
| [MySQL and MariaDB Support](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/MySQL.md) | Install, connection URLs, read-only execution and dialect notes |
| [Examples](https://github.com/luiscarbonel1991/nlp2sql/blob/main/examples/README.md) | Safe public examples based on the local e-commerce domain |
| [Security](https://github.com/luiscarbonel1991/nlp2sql/blob/main/SECURITY.md) | How queries are kept read-only, and how to report a vulnerability |
| [Changelog](https://github.com/luiscarbonel1991/nlp2sql/blob/main/CHANGELOG.md) | What changed in each release |
| [Contributing](https://github.com/luiscarbonel1991/nlp2sql/blob/main/CONTRIBUTING.md) | Contribution guidelines |

## Installation

nlp2sql needs Python 3.11 or later.

```bash
# PostgreSQL and Amazon Redshift: the driver comes with the package
pip install nlp2sql            # or: uv add nlp2sql

# MySQL or MariaDB
pip install 'nlp2sql[mysql]'

# MCP server, for Claude Code, Claude Desktop and other MCP clients
pip install 'nlp2sql[mcp]'

# Local embeddings with sentence-transformers
pip install 'nlp2sql[embeddings-local]'

# Few-shot examples stored in PostgreSQL with pgvector
pip install 'nlp2sql[pgvector]'
```

An extra is the same package plus optional dependencies, so one command is enough and extras combine: `pip install 'nlp2sql[mysql,mcp]'`. The OpenAI, Anthropic and Gemini SDKs come with the package; set the key of the provider you use.

## Quick Start

### 1. Set a Provider Key

```bash
export OPENAI_API_KEY="your-openai-key"
# or ANTHROPIC_API_KEY / GOOGLE_API_KEY
```

### 2. Ask a Question

```python
import asyncio

import nlp2sql
from nlp2sql import ProviderConfig


async def main():
    nlp = await nlp2sql.connect(
        "postgresql://testuser:testpass@localhost:5432/testdb",
        provider=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
    )

    result = await nlp.ask("How many active users are there in each region?", validate=True)
    print(result.sql)       # the SQL the model wrote
    print(result.is_valid)  # True when the checks passed and the query ran
    print(result.rows)      # the rows as a list of dicts, at most 1,000 (max_rows=None for every row)


asyncio.run(main())
```

`connect()` loads the schema, initializes retrieval indexes, and returns a reusable `NLP2SQL` client. `ask()` returns a typed `QueryResult`. Without `validate=True` it returns the SQL and does not run it. `result.truncated` says when the query returned more rows than `max_rows` and the rest were not read ([Row cap](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#row-cap)).

A `schema=` that does not exist raises `SchemaNotFoundException`, a `SchemaException`, with the schemas that do exist in the message. With the built-in adapters it is raised before the AI provider is called and before anything is embedded, indexed or cached. A schema with no tables raises `SchemaException`: there is nothing to ask about. Redshift does not check that the schema exists, and reports a missing one as having no tables ([Common Parameters](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#common-parameters)).

The scheme of the URL picks the database: `postgresql://`, `redshift://`, `mysql://` or `mariadb://`.

Without `api_key`, the provider reads its key from the environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GOOGLE_API_KEY`). Pass `api_key=` only when the key comes from somewhere else, such as a secret manager.

### 3. Add Few-Shot Examples

Pass examples directly to `connect()`. The library handles indexing for you.

```python
nlp = await nlp2sql.connect(
    "postgresql://testuser:testpass@localhost:5432/testdb",
    provider=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
    examples=[
        {
            "question": "Show revenue by source category for the flagship store",
            "sql": (
                "SELECT d.metric_date, mc.source_category, SUM(d.revenue) AS revenue "
                "FROM daily_channel_metrics d "
                "JOIN stores s ON d.store_id = s.id "
                "JOIN marketing_channels mc ON d.channel_id = mc.id "
                "WHERE s.code = 'na_flagship' "
                "GROUP BY d.metric_date, mc.source_category"
            ),
            "database_type": "postgres",
        }
    ],
)
```

### 4. Add In-Memory Semantic Context

Use semantic context when the same question could map to multiple plausible tables or dimensions.

```python
from nlp2sql import (
    DimensionDefinition,
    DomainRule,
    MetricDefinition,
    SemanticContext,
    SemanticEntityMapping,
)

semantic_context = SemanticContext(
    domain="ecommerce_channel_performance",
    canonical_tables=["daily_channel_metrics"],
    required_filters=["s.code = 'na_flagship'", "s.region = 'North America'"],
    entity_mappings=[
        SemanticEntityMapping(
            source_term="North America flagship store",
            target="store_scope",
            resolved_value="na_flagship / North America",
            filter_expression="s.code = 'na_flagship' AND s.region = 'North America'",
        )
    ],
    metric_definitions=[
        MetricDefinition(name="revenue", description="Revenue by day and source category."),
        MetricDefinition(name="orders_count", description="Orders by day and source category."),
    ],
    dimension_definitions=[
        DimensionDefinition(name="metric_date", description="Daily grain."),
        DimensionDefinition(name="source_category", description="Channel grouping."),
    ],
    rules=[
        DomainRule(
            name="preserve_source_breakdown",
            description="Keep source_category when the question asks for a source breakdown.",
            required_dimensions=["source_category"],
            preferred_tables=["daily_channel_metrics"],
        )
    ],
)

result = await nlp.ask(
    "Show daily revenue and order count by source category for the North America flagship store",
    semantic_context=semantic_context,
)
```

### 5. Validate and Repair

```python
result = await nlp.ask(
    "Show revenue by source category for the flagship store",
    validate=True,
    repair=True,
)
```

- `validate=True` runs the query in a read-only transaction and fills `rows` and `columns`.
- `repair=True` does the same and, when the query fails or breaks a rule of the semantic context, sends the error back to the model for a corrected query. A query that runs longer than `timeout_seconds` (30 s by default) is repaired once, and the same SQL is not run again.

[Execution Modes](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#execution-modes) has the names of the three modes.

### 6. Check, Explain and Suggest

The client has three more methods:

```python
sql = "SELECT region, COUNT(*) FROM users GROUP BY region"

check = await nlp.validate(sql)       # column and dialect checks, and a review by the model
answer = await nlp.explain(sql)       # answer["explanation"]: what the query does, in plain language
ideas = await nlp.suggest("revenue")  # questions to ask, from the tables that match the text
```

### 7. The CLI

`nlp2sql query` takes the same options as `ask()`:

```bash
nlp2sql query \
  --database-url postgresql://testuser:testpass@localhost:5432/testdb \
  --question "Show daily revenue by source category for the North America flagship store" \
  --examples-file examples/ecommerce_examples.json \
  --semantic-context-file examples/ecommerce_semantic_context.json \
  --validate \
  --repair \
  --show-semantic-context \
  --show-sql-intent-plan \
  --show-selected-examples
```

Both files are in this repository; the paths are relative to its root.

| Command | What it does |
|---------|--------------|
| `nlp2sql setup` | Interactive setup and configuration |
| `nlp2sql inspect` | Tables and columns of a database, with filters |
| `nlp2sql validate` | Test the provider keys and the database connection |
| `nlp2sql benchmark` | Compare providers on the same questions |
| `nlp2sql cache` | Show or clear the caches nlp2sql keeps on disk |

`nlp2sql --help` lists every command, and the [CLI Reference](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#cli-reference) has their options.

## How It Works

At runtime the library:

1. analyzes the question
2. optionally resolves and merges semantic context
3. retrieves relevant schema and examples
4. builds a structured SQL intent plan
5. assembles the prompt
6. generates SQL
7. optionally validates, executes, and repairs
8. returns a `QueryResult` with debug metadata

See [Architecture](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ARCHITECTURE.md) for the diagrams and the full breakdown.

## Public Example Domain

Every example in this repository uses the e-commerce database that ships with it for tests and docs. It has nine tables: `stores`, `marketing_channels`, `users`, `categories`, `products`, `orders`, `order_items`, `reviews` and `daily_channel_metrics`.

To start it locally:

```bash
cd docker
docker compose up -d postgres
```

The default URL is:

```bash
postgresql://testuser:testpass@localhost:5432/testdb
```

## Provider Comparison

| Provider | Default Model | Context Size | Max Output | Best For |
|----------|---------------|--------------|------------|----------|
| OpenAI | `gpt-5.6-luna` | 1.05M (922K input) | 128K | Fast, low-cost general purpose usage |
| Anthropic | `claude-sonnet-5` | 1M | 128K | Larger schemas and long prompts |
| Gemini | `gemini-3.8-flash` | 1M | 64K | High-volume and very large contexts |

Defaults are pinned snapshot IDs, not floating aliases. Override any of them through `ProviderConfig(model=...)`; for example `gpt-5.6-terra` is the higher-quality OpenAI option.

### Local and Self-Hosted Models

The OpenAI provider can use any server that speaks OpenAI's Chat Completions API, such as Ollama, vLLM or a gateway. Pass its address as `base_url`:

```python
nlp = await nlp2sql.connect(
    "postgresql://testuser:testpass@localhost:5432/testdb",
    provider=ProviderConfig(
        provider="openai",
        base_url="http://localhost:11434/v1",  # a local Ollama
        model="llama3.2",
    ),
)
```

No OpenAI key is needed, and the one in your environment is not sent to that server. See [OpenAI-compatible endpoints](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#openai-compatible-endpoints) for keys, request parameters, embeddings and the context size of local models.

## Lower-Level API

`connect()` is the recommended path. Lower-level entry points still exist for advanced wiring:

```python
from nlp2sql import DatabaseType, ProviderConfig, create_and_initialize_service

service = await create_and_initialize_service(
    database_url="postgresql://testuser:testpass@localhost:5432/testdb",
    provider_config=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
    database_type=DatabaseType.POSTGRES,
)

result = await service.generate_sql(
    "Count active users by region",
    database_type=DatabaseType.POSTGRES,
)
print(result["sql"])
```

## Development

```bash
git clone https://github.com/luiscarbonel1991/nlp2sql.git
cd nlp2sql

# The extras bring the MySQL driver, pgvector and the MCP SDK. Without them their tests are skipped
uv sync --extra mysql --extra pgvector --extra mcp

# Start the local test databases
cd docker && docker compose up -d postgres mysql mariadb

# Unit tests: no database and no provider key
cd ..
uv run pytest -m "not integration and not llm"

# Integration tests without llm
uv run pytest -m "integration and not llm"

# Optional llm integration tests
uv run pytest -m "integration and llm"
```

## MCP Server

`nlp2sql` includes a Model Context Protocol server, so an assistant such as Claude Code or Claude Desktop can ask your database questions. It installs with the `mcp` extra (`pip install 'nlp2sql[mcp]'`) and starts with the `nlp2sql-mcp` command. With `uvx` the configuration needs no install step. `--python ">=3.11"` makes `uvx` run the server on a Python that nlp2sql supports. Without it `uvx` takes uv's default Python, and when that one is older than 3.11 it does not run the current release: uv 0.7.12 stops with "No solution found", and uv 0.13.12 starts `0.2.0rc23`, the last release for Python 3.10, without a warning:

```json
{
  "mcpServers": {
    "nlp2sql": {
      "command": "uvx",
      "args": ["--python", ">=3.11", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"],
      "env": {
        "OPENAI_API_KEY": "${OPENAI_API_KEY}",
        "NLP2SQL_DEFAULT_DB_URL": "postgresql://testuser:testpass@localhost:5432/testdb"
      }
    }
  }
}
```

On Windows, write `3.14` in place of `>=3.11`. There the command can pick Python 3.15, and faiss-cpu, a dependency of nlp2sql, has no Windows wheel for Python 3.15 (none up to faiss-cpu 1.16.1), so the install would have to build it from source. This was not verified on Windows; see [mcp_server/README.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/mcp_server/README.md#installation) for details.

The server gives the assistant five tools:

| Tool | What it does |
|------|--------------|
| `ask_database` | Answers a question in natural language with SQL and, when asked, the rows |
| `explore_schema` | Lists the tables and columns of a database |
| `run_sql` | Runs a SQL query, read-only |
| `list_databases` | Lists the configured database connections |
| `explain_sql` | Explains a SQL query in plain language |

See [mcp_server/README.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/mcp_server/README.md) for details.

## Contributing

See [CONTRIBUTING.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/CONTRIBUTING.md).

## License

MIT License. See [LICENSE](https://github.com/luiscarbonel1991/nlp2sql/blob/main/LICENSE).
