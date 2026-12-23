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

`nlp2sql` is a Python library, a CLI and an MCP server that turn a question in plain language into SQL for your database, and can run it read-only to return the rows.

<p align="center"><img src="https://raw.githubusercontent.com/luiscarbonel1991/nlp2sql/main/assets/nlp2sql-demo.gif" alt="A terminal asks for the top 5 products by revenue in completed orders. nlp2sql prints the SQL, which joins four tables, and the five rows, from Laptop Pro 15 at 1299.99 to Running Shoes at 259.98." width="800"></p>

## Quick start

You need Python 3.11 or later, Docker, and an API key from Anthropic, OpenAI or Google. This installs nlp2sql, sets your key and starts the sample database, a PostgreSQL with the data of a small online store:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install nlp2sql
export ANTHROPIC_API_KEY="your-anthropic-key"
git clone --depth 1 https://github.com/luiscarbonel1991/nlp2sql.git
docker compose -f nlp2sql/docker/docker-compose.yml up -d --wait postgres
```

Save this as `ask.py` and run `python ask.py`:

```python
import asyncio

import nlp2sql

async def main():
    nlp = await nlp2sql.connect(
        "postgresql://testuser:testpass@localhost:5432/testdb",
        provider=nlp2sql.ProviderConfig(provider="anthropic"),
    )
    result = await nlp.ask("How many active users are there in each region?", validate=True)
    print(result.sql)
    print(result.rows)

asyncio.run(main())
```

It prints the SQL and the rows:

```text
SELECT region, COUNT(*) AS active_users FROM users WHERE is_active = TRUE GROUP BY region ORDER BY active_users DESC
[{'region': 'North America', 'active_users': 4}, {'region': 'Europe', 'active_users': 3}]
```

For another provider, set `OPENAI_API_KEY` or `GOOGLE_API_KEY` and write `provider="openai"` or `provider="gemini"`. Without `validate=True`, `ask()` returns the SQL and does not run it. From a terminal, [`nlp2sql query`](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#cli-reference) writes the SQL for a question.

## Use it from Claude Code or Claude Desktop

With [uv](https://docs.astral.sh/uv/) there is nothing to install first. Add this to `.mcp.json` in your project for Claude Code, or to `claude_desktop_config.json` for Claude Desktop:

```json
{
  "mcpServers": {
    "nlp2sql": {
      "command": "uvx",
      "args": ["--python", ">=3.11", "--from", "nlp2sql[mcp]", "nlp2sql-mcp"],
      "env": {
        "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY}",
        "NLP2SQL_DEFAULT_DB_URL": "postgresql://testuser:testpass@localhost:5432/testdb"
      }
    }
  }
}
```

Claude Code reads `${ANTHROPIC_API_KEY}` from your environment. In Claude Desktop, write the key itself. On Windows, write `3.14` in place of `>=3.11` ([why](https://github.com/luiscarbonel1991/nlp2sql/blob/main/mcp_server/README.md#installation)). The assistant gets five tools:

- `ask_database` answers a question with SQL and, when asked, the rows
- `explore_schema` lists the tables and columns of a database
- `run_sql` runs a SQL query, read-only
- `list_databases` lists the databases you configured
- `explain_sql` explains a SQL query in plain language

## Why nlp2sql

- **Your data stays as it is.** Every query passes a read-only check, and the database runs it read-only too.
- **A query that fails gets another try.** With `repair=True` the error goes back to the model, which writes the query again.
- **Large schemas fit.** When a schema is too large for the prompt, the model gets the tables related to the question.
- **Answers use your definitions.** Say once what "revenue" means, and the model gets that definition with every question.
- **You choose the model.** OpenAI, Anthropic, Gemini or a model on your own server: only `ProviderConfig` changes.
- **The same code for several databases.** PostgreSQL, Amazon Redshift, MySQL and MariaDB: the URL picks the database.

## Databases and providers

| Database | URL starts with | Install |
|----------|-----------------|---------|
| PostgreSQL | `postgresql://` | `pip install nlp2sql` |
| [Amazon Redshift](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/Redshift.md) | `redshift://` | `pip install nlp2sql` |
| [MySQL and MariaDB](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/MySQL.md) | `mysql://` or `mariadb://` | `pip install 'nlp2sql[mysql]'` |

| Provider | Default model | Key |
|----------|---------------|-----|
| OpenAI | `gpt-5.6-luna` | `OPENAI_API_KEY` |
| Anthropic | `claude-sonnet-5` | `ANTHROPIC_API_KEY` |
| Gemini | `gemini-3.8-flash` | `GOOGLE_API_KEY` |

`ProviderConfig(model=...)` picks another model. For a local model, or any server that speaks OpenAI's Chat Completions API, pass its address as `base_url`. No OpenAI key is needed:

```python
provider = nlp2sql.ProviderConfig(
    provider="openai",
    base_url="http://localhost:11434/v1",  # a local Ollama
    model="llama3.2",
)
```

See [OpenAI-compatible endpoints](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#openai-compatible-endpoints), the [optional extras](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#optional-extras) and [how to add a database](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ARCHITECTURE.md#adding-a-database).

## Teach it your business

The sample database has revenue in two tables, and some of its orders are not completed. The schema does not say which revenue you mean. A `SemanticContext` does:

```python
from nlp2sql import MetricDefinition, SemanticContext

revenue = MetricDefinition(
    name="revenue",
    description="Total of the completed orders. Do not use daily_channel_metrics.",
    expression="SUM(orders.total_amount) FILTER (WHERE orders.status = 'completed')",
)
result = await nlp.ask(
    "What is the revenue of each store?",
    semantic_context=SemanticContext(metric_definitions=[revenue]),
    validate=True,
)
```

Pass it to `connect()` to use it for every question. It also takes dimensions, rules, required filters and the terms your team uses: see [Semantic Context](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#semantic-context). You can add [few-shot examples](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#few-shot-examples) too.

## Safety

- SQL that writes is refused before it reaches the database.
- A query runs in a read-only transaction (a read-only session on MySQL and MariaDB). By default it stops after 30 seconds, and `ask()` keeps at most 1,000 rows.
- **Connect with a database user that can only read.** Its permissions still hold if a check is ever bypassed. [SECURITY.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/SECURITY.md#security-best-practices) has the SQL to create one, and how to report a vulnerability.

## Documentation

- [API and CLI reference](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md), and [which names are stable](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#public-api-and-versioning)
- [Configuration](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md) and [MCP server](https://github.com/luiscarbonel1991/nlp2sql/blob/main/mcp_server/README.md)
- [Architecture](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ARCHITECTURE.md) and [enterprise guide](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/ENTERPRISE.md)
- [Examples](https://github.com/luiscarbonel1991/nlp2sql/blob/main/examples/README.md) and [changelog](https://github.com/luiscarbonel1991/nlp2sql/blob/main/CHANGELOG.md)

To contribute, read [CONTRIBUTING.md](https://github.com/luiscarbonel1991/nlp2sql/blob/main/CONTRIBUTING.md). nlp2sql has an [MIT license](https://github.com/luiscarbonel1991/nlp2sql/blob/main/LICENSE).
