# API Reference

This document covers the public Python API and the CLI surface. Which names are covered by the versioning promise is in [Public API and Versioning](#public-api-and-versioning). The recommended path is the DSL:

- `await connect(...)`
- `await nlp.ask(...)`

## Python API

### Entry Points

```text
nlp2sql.connect(url, provider=...)         # recommended DSL entry point
  -> NLP2SQL.ask(question, ...)
  -> NLP2SQL.validate(sql)
  -> NLP2SQL.explain(sql)
  -> NLP2SQL.suggest(partial)
  -> NLP2SQL.get_stats()                    # or nlp.stats from synchronous code

create_and_initialize_service(url, ...)    # lower-level service factory
create_query_service(...)                   # manual wiring + manual initialize
create_ai_provider(ProviderConfig(...))     # just the provider adapter, no database
generate_sql_from_db(url, question, ...)   # one-shot helper
```


| Function                          | Best for                              |
| --------------------------------- | ------------------------------------- |
| `connect()`                       | services, APIs, notebooks, workers    |
| `create_and_initialize_service()` | advanced integration and custom ports |
| `generate_sql_from_db()`          | quick scripts and experiments         |


## `connect(...)`

```python
import nlp2sql
from nlp2sql import ProviderConfig

nlp = await nlp2sql.connect(
    "postgresql://testuser:testpass@localhost:5432/testdb",
    provider=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
)
```

### Common Parameters


| Parameter                 | Type                                        | Description                                                         |
| ------------------------- | ------------------------------------------- | ------------------------------------------------------------------- |
| `database_url`            | `str`                                       | Database connection URL                                             |
| `provider`                | `ProviderConfig | AIProviderPort | None`    | Provider config or a ready provider. Without it, OpenAI with the key in `OPENAI_API_KEY` |
| `schema`                  | `str`                                       | Schema name. Default `public`; for MySQL and MariaDB the default means the database of the URL |
| `database_type`           | `DatabaseType | None`                       | Optional explicit override                                          |
| `schema_filters`          | `dict | None`                               | Include or exclude schemas and tables                               |
| `examples`                | `list[dict] | ExampleRepositoryPort | None` | Few-shot examples or custom repository                              |
| `embedding_provider`      | `EmbeddingProviderPort | None`              | Custom embedding provider instance                                  |
| `embedding_provider_type` | `str | None`                                | Auto-create embedding provider, typically `local` or `openai`. Default: OpenAI embeddings for chat on OpenAI itself, otherwise local embeddings when installed |
| `hooks`                   | `ExecutionHooks | None`                     | Execution, classification, and repair hooks                         |
| `semantic_hooks`          | `SemanticHooks | None`                      | Semantic resolver, validator, and optional default semantic context |
| `semantic_context`        | `SemanticContext | None`                    | Default semantic context applied to future `ask()` calls            |
| `llm_validation`          | `bool | None`                               | Also ask the LLM to review each query (a second call). Default: `NLP2SQL_LLM_VALIDATION`, off |
| `max_rows`                | `int | None`                                | Most rows `ask()` keeps when it runs a query (`validate=True`). Default: `NLP2SQL_MAX_ROWS`, else 1000. `None` keeps every row. See [Row cap](#row-cap) |


`connect()` checks the schema before it calls a provider:

- A schema that does not exist raises `SchemaNotFoundException`, and the message names the schemas that do, for example `Schema 'nope' does not exist in database 'shop'. Available schemas: public, sales`. For MySQL and MariaDB they are the databases the user can see. With the built-in adapters it is raised before anything is embedded, indexed or cached. `SchemaNotFoundException` is a `SchemaException`, and also a `QueryGenerationException`: 0.2.3 raised that for a MySQL URL whose database does not exist.
- A schema with no tables raises `SchemaException`, and so do `schema_filters` that leave no table: there is nothing to ask about. With the built-in PostgreSQL and MySQL adapters a schema with no tables is found before few-shot `examples` are embedded (on Redshift the examples are embedded first); filters that leave no table are found after that, before the schema index is written. `create_and_initialize_service()` and `generate_sql_from_db()` do the same.
- The schema is checked where its tables are read: `connect()` reads them with the repository's `get_tables()`, after its `initialize()` and before the service is built. The repository's `initialize()` does not check it, so on PostgreSQL `create_repository()` and `nlp2sql validate` work on a database that does not have the schema (by default `public`), and so does SQL that names the schema of each table, as the MCP tool `run_sql` may run. PostgreSQL's `get_tables()` raises `SchemaNotFoundException` for a schema that does not exist, and returns an empty list for one with no tables. In MySQL and MariaDB every connection opens the schema's database, so a missing one fails as soon as the repository connects, as in 0.2.3.
- A repository class registered with `RepositoryFactory.register()`, a subclass of a built-in one included, is checked the same way, through its `get_tables()`: a schema for which it raises `SchemaNotFoundException` is reported as missing, and one for which it returns an empty list as a schema with no tables. Only the methods of the port are called, and its `initialize()`, if it has one, which runs once. With few-shot `examples` the examples are embedded before its tables are read, as in 0.2.3.
- Redshift is not checked for existence, because a datashare schema need not be listed in `pg_namespace`: a schema that does not exist is reported there as one with no tables.
- Each statement that reads the schema may run for `NLP2SQL_SCHEMA_TIMEOUT` seconds (60 by default), and each connection attempt may take `NLP2SQL_CONNECT_TIMEOUT` seconds (10 by default; on MySQL and MariaDB, a server that accepts the connection and never answers is given up 5 seconds after the schema limit instead); see [Database Time Limits](CONFIGURATION.md#database-time-limits). A read that the limit stops raises `QueryGenerationException`, `Service initialization failed: Schema initialization failed: Failed to get tables: reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): ...`, whose cause is the `SchemaException`. A connection that the limit stops keeps the driver's words, such as `Service initialization failed: Database initialization failed: connection to server at "10.0.0.5", port 5432 failed: timeout expired`.
- A configuration error, such as a database URL that cannot be read, a missing API key or provider SDK, or an embedding provider that cannot be created, is raised as in 0.2.3, before the database is reached. `connect()` opens the connections it opened in 0.2.3 (when the table list is due to be read again, after `NLP2SQL_SCHEMA_REFRESH_HOURS` or `NLP2SQL_SCHEMA_CACHE_TTL_HOURS`, it reads it at once instead of at the first question); with few-shot `examples`, the built-in PostgreSQL and MySQL adapters read the tables on a short-lived repository first, which takes one more connection.

### `hooks`

`hooks` is where execution-related behavior lives. Typical uses:

- plugging in a query execution port
- classifying runtime failures
- defining repair behavior

This is what enables `validate=True` and `repair=True` to do more than prompt-only validation.

### `semantic_hooks`

`semantic_hooks` is the semantic counterpart:

- `semantic_resolver`
- `semantic_validator`
- `semantic_context`

Use it when your service wants shared business semantics for every call from that client instance.

### `semantic_context`

You can also pass semantic context directly into `connect()`. That context becomes the default for the client and may later be overridden per request in `ask(...)`.

## `ProviderConfig`

```python
import os

from nlp2sql import ProviderConfig

config = ProviderConfig(
    provider="openai",
    api_key=os.environ["OPENAI_API_KEY"],  # optional: without it, the provider reads this same variable
    model="gpt-5.6-terra",
    temperature=0.0,
    max_tokens=4000,
)
```


| Field         | Meaning                            |
| ------------- | ---------------------------------- |
| `provider`    | `openai`, `anthropic`, or `gemini` |
| `api_key`     | provider credential; without it, the key of the environment (see below) |
| `model`       | optional explicit model            |
| `temperature` | generation temperature             |
| `max_tokens`  | response budget                    |
| `base_url`    | another server that speaks OpenAI's API, such as Ollama or vLLM; `openai` only |

`max_tokens` and `temperature` apply to every question asked through that provider, and to
`explain()`. `max_tokens` is also the budget of the LLM review, done by `validate()` and, with
`llm_validation`, for every question. A value given for one question, as in
`service.generate_sql(..., max_tokens=1000)`, comes before them for that question, but not for
its review. When neither gives a value, `NLP2SQL_MAX_TOKENS` (2000) and `NLP2SQL_TEMPERATURE`
(0.1) decide.

With `base_url`, `api_key` is the key of that server, and the OpenAI key of the environment is
not sent there. `provider` in `connect()` also takes a ready provider, such as
`OpenAIAdapter(client=...)`. See
[OpenAI-compatible endpoints](CONFIGURATION.md#openai-compatible-endpoints).

`ProviderConfig.API_KEY_ENV_VARS` maps each provider to the environment variable its key is
read from when `api_key` is not given: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GOOGLE_API_KEY`.

### Default Models

Without `model`, each provider uses its default:

| Provider | Default model | Context size | Max output | Best for |
| -------- | ------------- | ------------ | ---------- | -------- |
| OpenAI | `gpt-5.6-luna` | 1.05M (922K input) | 128K | Fast, low-cost general purpose usage |
| Anthropic | `claude-sonnet-5` | 1M | 128K | Larger schemas and long prompts |
| Gemini | `gemini-3.8-flash` | 1M | 64K | High-volume and very large contexts |

Defaults are pinned snapshot IDs, not floating aliases. `ProviderConfig(model=...)` overrides any of
them; for example `gpt-5.6-terra` is the higher-quality OpenAI option.


## `NLP2SQL.ask(...)`

```python
result = await nlp.ask(
    "Show revenue and order count by source category for the North America flagship store",
    validate=True,
    repair=True,
)
```

### Common Parameters


| Parameter          | Type                            | Description                                            |
| ------------------ | ------------------------------- | ------------------------------------------------------ |
| `question`         | `str`                           | Natural language request                               |
| `validate`         | `bool`                          | Run validation behavior if execution is available      |
| `repair`           | `bool`                          | Allow repair attempts on semantic or execution failure |
| `execution_mode`   | `ExecutionMode | str | None`    | Explicit mode override                                 |
| `timeout_seconds`  | `int`                           | Statement timeout of the query when it is executed, in seconds. Default `30` |
| `semantic_context` | `SemanticContext | None`        | Per-request semantic override                          |
| `max_rows`         | `int | None`                    | Overrides `connect()`'s for this question. `None` keeps every row |


### Execution Modes

`ask()` supports three practical modes:


| Mode                       | Meaning                                       |
| -------------------------- | --------------------------------------------- |
| `generate_only`            | Generate SQL and stop                         |
| `generate_and_validate`    | Generate and validate execution when possible |
| `generate_validate_repair` | Generate, validate, and attempt repair        |


If you do not pass `execution_mode`, the library infers it from `validate` and `repair`:

- Without either, the SQL is checked and returned, and it is not run.
- `validate=True` runs the query in a read-only transaction and fills `rows` and `columns`.
- `repair=True` does the same and, when the query fails or breaks a rule of the semantic context, sends the error back to the model for a corrected query. A query that runs longer than `timeout_seconds` is repaired once, and the same SQL is not run again ([Error Handling](#error-handling)).

### Row cap

A question that runs its SQL keeps at most `max_rows` rows: `ask(max_rows=...)` for one
question, else `connect(max_rows=...)`, else `NLP2SQL_MAX_ROWS`, else 1000. `None` (`all` in
the CLI and the variable) is a value, not "not given": `ask(max_rows=None)` wins over
`connect(max_rows=500)`.

```python
result = await nlp.ask("Every order of 2024", validate=True)               # at most 1,000 rows
if result.truncated:
    print(f"the query has more than {result.row_limit} rows; the rest were not read")
result = await nlp.ask("Every order of 2024", validate=True, max_rows=None)  # every row
```

- **`LIMIT cap + 1` is added** to SQL whose outer query (outside every parenthesis) has no
  `LIMIT`, `FETCH` or `OFFSET`, so the database itself stops early: an `ORDER BY` becomes a
  top-N sort. It is never added to `EXPLAIN`, to SQL whose body is one query in parentheses
  (`WITH x AS (...) (SELECT ... LIMIT 5) ORDER BY a`, where PostgreSQL would put it inside), after
  Redshift's `SELECT TOP`, MariaDB's `FOR SYSTEM_TIME` or `PROCEDURE ANALYSE()`, nor to SQL the
  check cannot read.
- **Reading stops at the cap.** The built-in repositories read at most the cap plus one row
  and return the cap; the extra row only says that there were more (`truncated`). When no
  LIMIT could be added, the rest of the result is left unread: MySQL and MariaDB read it through
  an unbuffered cursor, PostgreSQL through a server-side one unless the SQL is `EXPLAIN` or its
  own LIMIT already bounds the result (see below). Redshift reads such a result whole and cuts
  it afterwards ([Redshift](Redshift.md#reading-at-most-the-row-cap)).
- **A LIMIT the SQL already has is kept**, such as the `LIMIT 10` of a "top 10" question: the
  cap only cuts, it never adds rows. A LIMIT inside a CTE or a subquery does not turn the cap off.
- **The result says what happened.** `QueryResult.truncated` is True when the query had more
  rows than `QueryResult.row_limit`. `QueryResult.sql` stays the SQL the model wrote; the SQL
  that ran is `metadata["execution_validation"]["result"]["executed_sql"]`. When the execution
  fails, the SQL that ran is `metadata["execution_validation"]["executed_sql"]` and
  `validation["executed_sql"]`, if nlp2sql added a LIMIT to it: the database error can quote it.
- **`max_rows=None`** runs the SQL as written and keeps every row in memory. Writing large
  results to a file in batches is planned for 0.3.0.
- **The statement timeout is separate:** `timeout_seconds` (30 s by default) stops a query that
  runs too long, whatever its rows.
- On PostgreSQL, SQL that gets the LIMIT runs on a client cursor and keeps its parallel plans.
  So does SQL whose own outer `LIMIT` or `FETCH FIRST` is a whole number at or below the cap,
  such as the `LIMIT 10` of a "top 10" question: that LIMIT already bounds the result, and the
  SQL runs as written. Other SQL that cannot get it (such as `LIMIT ALL`, a LIMIT above the cap,
  a parameter or `FETCH ... WITH TIES`), except `EXPLAIN`, runs on a server-side cursor
  (`DECLARE ... CURSOR`), which PostgreSQL never gives a parallel plan; the rows after the cap
  are never sent.
- Row locks (`FOR UPDATE`, `FOR SHARE`, `FOR KEY SHARE`, `FOR NO KEY UPDATE`,
  `LOCK IN SHARE MODE`) are refused before anything runs: a read-only tool must not hold them.
- On MySQL and MariaDB a query cut before the end of its result closes its connection, which the
  server counts in `Aborted_clients` ([MySQL](MySQL.md#reading-at-most-the-row-cap)).

A repository's `execute_query(sql, limit=1000)` takes the same values as `max_rows` and returns
`truncated`, `row_limit` and `executed_sql` next to `results`. A `limit` below 1 is an error, and
a large one is no longer lowered to 1000. A custom `QueryExecutionPort` should take `limit` and
pass it on ([Architecture](ARCHITECTURE.md)); one that does not still works, and the service cuts
its rows in memory. The MCP tools have their own default of 100 rows, at most `NLP2SQL_MAX_ROWS`
([MCP server](../mcp_server/README.md#row-limits)).

## `QueryResult`

`ask()` returns a typed `QueryResult`.


| Field                | Type                | Description                                    |
| -------------------- | ------------------- | ---------------------------------------------- |
| `sql`                | `str`               | Generated SQL                                  |
| `confidence`         | `float`             | Confidence score                               |
| `is_valid`           | `bool`              | Final validation state                         |
| `explanation`        | `str | None`        | Optional natural-language explanation          |
| `provider`           | `str`               | Provider that generated the SQL                |
| `database_type`      | `str`               | Postgres, Redshift or MySQL                    |
| `tokens_used`        | `int`               | Tokens of every LLM call made for the question |
| `generation_time_ms` | `float`             | End-to-end generation time                     |
| `examples_used`      | `int`               | Count of selected examples                     |
| `metadata`           | `dict[str, object]` | Runtime metadata for debugging and integration |
| `validation`         | `dict[str, object]` | The checks behind `is_valid`: `errors`, `warnings`, `column_errors`, `dialect_issues`, `semantic_validation`, `llm_validation`, and `llm_validation_error` when the LLM review could not be done |
| `rows`               | `list[dict] | None`  | Result rows when the query was executed (`validate=True`) and succeeded; at most `row_limit`, 1000 by default, values as returned by the database driver. Each row is a dict whose keys are `columns` |
| `columns`            | `list[str] | None`  | Column names of `rows`, in the order of the SQL. Each column has a name of its own: when the database gives two of them the same one, the next one gets a number. On PostgreSQL, `SELECT COUNT(*), COUNT(DISTINCT user_id) ...` has `count` and `count_2` |
| `truncated`          | `bool`              | True when the query returned more rows than `row_limit`; those were not read ([Row cap](#row-cap)) |
| `row_limit`          | `int | None`        | The cap the query ran with; None when it ran with no cap or did not run |

```python
result = await nlp.ask("How many users have placed orders?", validate=True)
if result.is_valid:
    print(result.columns, result.rows)
else:
    print(result.validation["errors"])
```

nlp2sql only runs read-only queries. When the question asks to change data, with `delete`,
`remove`, `drop`, `truncate`, `update`, `insert` or `alter` as a word, in any case,
`validation["warnings"]` ends with this warning, whatever SQL came back:
`The question asks to change data ("delete"). nlp2sql only runs read-only queries, so nothing was changed.`
It does not change `is_valid`: a SELECT that came back in place of the change, or for only
the part of the question that reads, is still valid. The check reads English words only, so
it misses a paraphrase such as "Give every barista a 10% raise.", and it also matches a noun,
as in "the biggest drop in revenue". `nlp2sql query` prints the warning on its own line after
the validation verdict, and the MCP tool `ask_database` returns it in a `warning` field.


### `QueryResult.metadata`

The metadata payload is intentionally rich. Common fields include:


| Key                    | Description                                   |
| ---------------------- | --------------------------------------------- |
| `semantic_context`     | Resolved semantic context used for the call   |
| `sql_intent_plan`      | Structured intent plan built before prompting |
| `selected_examples`    | Few-shot examples selected for prompting      |
| `repair_attempts`      | Repair loop details when repair is enabled    |
| `execution_validation` | Execution-time validation outcome. Its `result` has `row_count`, `execution_time_ms`, `truncated`, `row_limit` and `executed_sql`, the SQL that ran, with the LIMIT nlp2sql added |
| `token_usage`          | `total`, `generation`, `validation` and `llm_calls` for the question |
| `analysis`             | Query analysis hints                          |


Exact contents may vary by runtime path and enabled hooks.

## `NLP2SQL.validate(...)`, `explain(...)` and `suggest(...)`

The client has three more methods. None of them runs the SQL:

```python
sql = "SELECT region, COUNT(*) FROM users GROUP BY region"

check = await nlp.validate(sql)       # column and dialect checks, and a review by the model
answer = await nlp.explain(sql)       # answer["explanation"]: what the query does, in plain language
ideas = await nlp.suggest("revenue")  # questions to ask, from the tables that match the text
```

| Method | Returns |
| ------ | ------- |
| `validate(sql)` | A dict with the model's review in `is_valid`, `errors` and `warnings`, the checks of nlp2sql in `column_errors` and `dialect_issues`, and `tokens_used`. `is_valid` is the model's verdict: read `column_errors` too. It always asks the model, whatever `llm_validation` says |
| `explain(sql)` | A dict with `explanation`, `sql`, `analysis` and `provider` |
| `suggest(partial, limit=5)` | A list of dicts, the most relevant first, with the question in `text`, and `type`, `table`, `relevance` and `description`. The questions are built from the names of tables and columns, without asking the chat model |

## Few-Shot Examples

Pass examples as plain dictionaries and the library will build or reuse the retrieval index automatically:

```python
examples = [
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
]

nlp = await nlp2sql.connect(
    "postgresql://testuser:testpass@localhost:5432/testdb",
    provider=ProviderConfig(provider="openai"),  # the key comes from OPENAI_API_KEY
    examples=examples,
)
```

If you need more control, provide an `ExampleRepositoryPort` implementation instead.

## Semantic Context

Use semantic context when the same question could map to more than one table or dimension. It may be passed either through `connect()` or per call via `ask()`.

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
    required_filters=["s.code = 'na_flagship'"],
    entity_mappings=[
        SemanticEntityMapping(
            source_term="North America flagship store",
            target="store_scope",
            resolved_value="na_flagship / North America",
            filter_expression="s.code = 'na_flagship' AND s.region = 'North America'",
        )
    ],
    metric_definitions=[
        MetricDefinition(name="revenue", description="Channel revenue by day."),
        MetricDefinition(name="orders_count", description="Order count by day."),
    ],
    dimension_definitions=[
        DimensionDefinition(name="metric_date", description="Daily grain."),
        DimensionDefinition(name="source_category", description="Channel grouping."),
    ],
    rules=[
        DomainRule(
            name="keep_source_category",
            description="Use source_category when the question asks for channel or source breakdown.",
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

`SemanticEntityMapping` ties a term your team uses to the data:

| Field | Meaning |
| ----- | ------- |
| `source_term` | The term as people write it in a question |
| `target` | What the term selects, such as a column or a scope |
| `resolved_value` | The value it stands for |
| `filter_expression` | Optional: the SQL condition that selects it |

The model reads it as `source_term -> filter_expression`, or as `source_term -> target = resolved_value` when there is no `filter_expression`. The first five mappings of a context are written into the prompt.

`filter_expression` is also a validation rule, like `required_filters`: a query that does not contain that text is not valid, with the error `SQL is missing required business filters: ...`. Case and repeated spaces do not count, but the alias does: with `s.code`, the SQL has to call the table `s`. The rule applies to every question the context is used for, also to one that does not name the term.

This context covers one subject: no question it is used for can be answered without `daily_channel_metrics`. That matters, because `canonical_tables` is also a validation rule: a query that uses none of them is not valid, with the error `Expected one of the canonical tables [...]`, in every execution mode, and with `repair=True` the question is asked again once. For a context that covers a whole database, leave `canonical_tables` empty; [Which Tables Reach the Model](CONFIGURATION.md#which-tables-reach-the-model) says when to use `supporting_tables` instead.

## Lower-Level Service API

Use the service layer only when you need full control over dependency injection.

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
print(result["validation"]["is_valid"])
```

To call a provider without a database (for example, to check a key), build only the
adapter:

```python
from nlp2sql import ProviderConfig, create_ai_provider

provider = create_ai_provider(ProviderConfig(provider="anthropic"))  # the key comes from ANTHROPIC_API_KEY
```

The `ai_provider` argument of `create_and_initialize_service()`, `create_query_service()` and
`generate_sql_from_db()` takes a provider name or a ready provider. A ready provider has its
own key and model, so it cannot be combined with `api_key`, `model` or `provider_config`.

`service.generate_sql()` takes `max_rows` like `ask()`: without it, `NLP2SQL_MAX_ROWS`, else
1000. The dict it returns has `truncated` and `row_limit` next to `sql`. `generate_sql_from_db()`
passes `execution_mode` and `max_rows` on to it.

`NLP2SQL.get_stats()` returns the provider, its context size and which components are
enabled. From synchronous code, `nlp.stats` runs it; inside an event loop it raises
`RuntimeError`, so use `await nlp.get_stats()` there.

## Logging

nlp2sql prints nothing by default. It logs through the standard `logging` module, under
the `nlp2sql` logger and one child logger per module (`nlp2sql.services.query_service`, ...),
with a `NullHandler` attached, so your application decides where the records go and at
which level:

```python
import logging

logging.basicConfig(level=logging.WARNING)
logging.getLogger("nlp2sql").setLevel(logging.INFO)
```

The user's question and the raw model output are logged only at `DEBUG`; a rejected or
failing query logs the first 100 characters of its SQL at `WARNING`/`ERROR`. The CLI logs to stderr at `WARNING` (`-v` for `DEBUG`, or `NLP2SQL_LOG_LEVEL`).

## Error Handling

`ask()` raises `QueryGenerationException` when SQL cannot be generated. The underlying error is
its `__cause__`, typed so callers can react to each case:

```python
from nlp2sql.exceptions import (
    ProviderAuthenticationError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderResponseFormatError,
    ProviderUnavailableError,
    QueryGenerationException,
    SchemaException,
    SchemaNotFoundException,
    TokenLimitException,
)

try:
    result = await nlp.ask("Show revenue by month")
except QueryGenerationException as error:
    cause = error.__cause__
    if isinstance(cause, ProviderAuthenticationError):
        print("Invalid or unauthorized API key (HTTP 401/403).")
    elif isinstance(cause, TokenLimitException):
        print("The schema context is too large. Add schema filters.")
    elif isinstance(cause, (ProviderRateLimitError, ProviderUnavailableError)):
        print("Transient provider error; already retried three times.")
    elif isinstance(cause, ProviderRequestError):
        print("The provider rejected the request, e.g. an unknown model.")
    elif isinstance(cause, ProviderResponseFormatError):
        print("The model answered twice without the expected JSON.")
    else:
        print("The provider could not generate SQL.")
except SchemaException:
    print("Database connection or schema discovery failed.")
```

`connect()` raises `SchemaNotFoundException` when the schema does not exist, and
`SchemaException` when it has no tables (see [Common Parameters](#common-parameters)).
`SchemaNotFoundException` is both a `SchemaException` and a `QueryGenerationException`, so
`except SchemaException` catches it, and so does code written for 0.2.3 that catches
`QueryGenerationException` around `connect()`:

```python
try:
    nlp = await nlp2sql.connect(database_url, schema="sales")
except SchemaNotFoundException as error:
    print(error)  # Schema 'sales' does not exist in database 'shop'. Available schemas: public
```

When the database cannot be reached, `connect()` raises `QueryGenerationException`
("Service initialization failed: ..."). Its `__cause__` is the repository's `SchemaException`,
such as "Database initialization failed: ..." followed by the driver's message.

Only rate-limit and unavailable errors are retried with backoff; authentication and request
errors fail on the first attempt. An answer that is not the expected JSON is asked for again
once, without waiting, and `tokens_used` counts both answers. An answer cut off at `max_tokens`
is not asked for again: it fails with a `ProviderException` that says to raise `max_tokens`.
`explain()` and the LLM review are sent the `max_tokens` of a question, so
`ProviderConfig(max_tokens=...)`, `--max-tokens` and `NLP2SQL_MAX_TOKENS` raise theirs too. A
review cut off at `max_tokens` does not raise: the query is not valid, and
`validation["llm_validation_error"]` says that the answer was cut.
An Anthropic answer cut off at the model's context window
(`stop_reason=model_context_window_exceeded`, Claude 4.5 and later) is not asked for again
either, since the same prompt would leave the same room: it fails with a `TokenLimitException`,
the exception raised before the call for a prompt that is too large, but after a call that was
made and billed. Its `tokens_used` is the prompt's input tokens as Anthropic counted them, and
its `max_tokens` the model's context limit minus the request's `max_tokens`. The check before
the call estimates 4 characters per token, so a prompt that passes it can still fill the window.
Raising `max_tokens` does not help: send a smaller prompt, for example with a lower
`NLP2SQL_MAX_SCHEMA_TOKENS` or schema filters, or use a model with a larger context window. An
Anthropic answer that stops with `pause_turn`, `tool_use` or `stop_sequence`, which nlp2sql does
not expect because it sends no tools and no stop sequences, fails with a `ProviderException` and
is not asked for again. `validate()` reports both cases as `LLM validation unavailable: ...`.
Queries that are not read-only come back with `is_valid=False` and are never executed. With
`repair=True`, a query that nlp2sql's read-only check refused is not sent back to the model
when its code, outside literals, quoted names and comments, has `INSERT`, `UPDATE`, `DELETE`,
`MERGE`, `DROP`, `TRUNCATE`, `ALTER`, `CREATE`, `GRANT` or `REVOKE`. `UPDATE` right after
`FOR` or `KEY` (`SELECT ... FOR UPDATE`, `FOR NO KEY UPDATE`) does not count, nor, on MySQL
and MariaDB, `INSERT` right before `(` (the `INSERT()` string function). Other refused
queries are still repaired: a SELECT that calls a prohibited function, and also a write with
none of these keywords, such as `SELECT ... INTO` or MySQL's `REPLACE INTO`.

A query that runs longer than `timeout_seconds` is cancelled, and its error names the limit:
`Query execution failed: cancelled after 30 s (statement timeout): canceling statement due to
statement timeout. The Python API sets the limit with timeout_seconds; the CLI and the MCP
server have no option for it.` The server's own words come after the limit: on MySQL
`(3024, 'Query execution was interrupted, maximum statement execution time exceeded')`, on
MariaDB `(1969, 'Query execution was interrupted (max_statement_time exceeded)')`, on Redshift
`Query (150) canceled on user's request`. Those words of Redshift, and a PostgreSQL server's
in a language other than English, do not say that the limit stopped the query, and a cancel by
another user says the same, so the PostgreSQL and Redshift repositories take a cancel that came
at or after the limit for the timeout; one before the limit keeps its error. The Redshift
wording comes from AWS's documentation of `statement_timeout` and has not been checked against
a cluster.

When the server neither answers nor stops the query, as when it or a pooler goes silent after
the login, the client stops waiting 5 s after the limit and closes the connection: `Query
execution failed: stopped waiting after 35 s, because the server did not finish its answer or
stop the query at the 30 s statement timeout. The server, or a pooler or proxy in front of it,
may have stopped answering. ...`. `repair=True` does not send it to the model, and sets
`execution_validation["error_category"]` to `server_not_answering`. `timeout_seconds=0`
sets no limit on PostgreSQL and Redshift, on the server or the client
([Database Time Limits](CONFIGURATION.md#database-time-limits)).

`ask()`, `generate_sql()` and the repositories' `execute_query()` take `timeout_seconds`;
`nlp2sql query` and the MCP tools `run_sql` and `ask_database` always use 30 s. With `repair=True`, the
timeouts of a question are repaired once: a query that times out after an earlier timeout was
repaired is not sent back to the model (`execution_validation["decision"]` is
`timeout_repair_limit_reached`), while other errors keep the `NLP2SQL_RETRY_ATTEMPTS` repairs.
And SQL that timed out is never run again for the same question: when a repair returns it, with
nothing changed but comments, whitespace, a trailing semicolon or the case of keywords and
unquoted names (`select` for `SELECT`), the result is not valid, its error is the timeout's
followed by `The repaired SQL is the same, so it was not run again.`, and the decision is
`same_sql_as_timeout`. String literals, quoted names and numbers count as written. So one
question keeps the database busy for at most two timeouts. `DefaultRepairPolicy` reads how many
timeouts of the question were already repaired from `error.metadata["timeouts_repaired"]`, which
`QueryGenerationService` adds before it asks the policy; a policy of your own can use it too.

## CLI Reference

`nlp2sql --help` lists every command. `nlp2sql setup`, the interactive setup, is described in [Database Connection](CONFIGURATION.md#database-connection).

### `nlp2sql query`

Generate SQL from natural language.

```bash
nlp2sql query \
  --database-url postgresql://testuser:testpass@localhost:5432/testdb \
  --provider openai \
  --question "Show daily revenue by source category for the North America flagship store" \
  --examples-file examples/ecommerce_examples.json \
  --semantic-context-file examples/ecommerce_semantic_context.json \
  --validate \
  --repair \
  --show-semantic-context \
  --show-sql-intent-plan \
  --show-selected-examples
```

The two files are in the repository, for the local e-commerce database; the paths are relative to its root.

### Important Query Options


| Option                     | Meaning                                  |
| -------------------------- | ---------------------------------------- |
| `--database-url`           | Database connection URL                  |
| `--schema`                 | Schema name. One that does not exist, or has no tables, is an error (exit 1) |
| `--provider`               | `openai`, `anthropic`, or `gemini`       |
| `--api-key`                | Explicit provider key                    |
| `--model`                  | Model name; the provider's default if omitted |
| `--base-url`               | Another server that speaks the OpenAI API, such as Ollama or vLLM. With it, only `--api-key` is sent as the key |
| `--max-tokens`             | Response budget of the question and of its LLM review (`--llm-validation`); without it, `NLP2SQL_MAX_TOKENS` (2000) |
| `--temperature`            | Temperature, for the models that take one; without it, `NLP2SQL_TEMPERATURE` (0.1) |
| `--embedding-provider`     | Example and schema embedding provider    |
| `--schema-filters`         | JSON schema filters                      |
| `--examples-file`          | Load few-shot examples from JSON or YAML |
| `--examples-json`          | Inline example payload                   |
| `--semantic-context-file`  | Load semantic context from JSON or YAML  |
| `--semantic-context-json`  | Inline semantic context payload          |
| `--validate`               | Enable execution validation              |
| `--repair`                 | Enable repair loop                       |
| `--max-rows`               | Most rows read when the SQL runs (`--validate`, `--repair`), or `all`; without it, `NLP2SQL_MAX_ROWS` (1000) |
| `--show-semantic-context`  | Print resolved semantic context          |
| `--show-sql-intent-plan`   | Print generated SQL intent plan          |
| `--show-selected-examples` | Print selected few-shot examples         |


These flags are the CLI equivalents of the Python DSL features. `--max-tokens` and
`--temperature` are the `ProviderConfig` fields of the same name. `nlp2sql --verbose query`
prints the two values resolved for the question and where each came from. The temperature is
printed for every model, but a model that takes none is not sent it; the models that take one
are listed under [Generation Settings](CONFIGURATION.md#generation-settings).

Without `--validate` or `--repair` the SQL is checked but not run: `[OK] SQL validation: Passed`
means that the checks passed, and a line after it,
`[INFO] SQL not executed (use --validate to run it)`, says that the SQL was not run. SQL that
passes the checks can still fail when it runs. With either option, `[INFO] SQL not executed` is
printed only for an answer that did not run. SQL that was refused when it was about to run gets no
such line: its error, `Execution failed: ...`, is among the validation issues. An answer with no
SQL is never run, so its line has no hint, with or without the options.

`nlp2sql query` has no option for the statement timeout: with `--validate` or `--repair`, a
query that runs longer than 30 s is cancelled, and its error, among the validation errors, says
`cancelled after 30 s (statement timeout)`. With `--repair` it is repaired once, and the same
SQL is not run again, as [Error Handling](#error-handling) says for `ask()`.

`query` prints no rows. With `--validate` or `--repair` it reads at most `--max-rows` rows (see
[Row cap](#row-cap)) and says when it changed the SQL or cut the result:

```text
[INFO] Executed SQL (LIMIT 1001 added by nlp2sql to read at most 1,000 rows): SELECT region, count(*) FROM users GROUP BY region LIMIT 1001
[INFO] Read 1,000 rows: the result was cut at --max-rows 1000, the default (the SQL has no LIMIT). Use --max-rows all for every row.
```

The first line is printed only when nlp2sql added a LIMIT, also when the query then failed,
since the database error can quote it. The second is printed only when the result was cut. It
names where the cap came from (`--max-rows N`, `NLP2SQL_MAX_ROWS=N`, or `--max-rows N, the
default`) and why the database had more rows: `(the SQL has no LIMIT)`, `(the SQL has no outer
LIMIT)` when a LIMIT is only inside a CTE or a subquery, or `(the SQL returns more rows)` when
nlp2sql did not change the SQL, as when its own LIMIT is larger than the cap.

The validation lines come in this order: the verdict (`[OK] SQL validation: Passed` or
`[WARNING] SQL validation issues: [...]`), then the warning for a question that asks to change
data (`[WARNING] The question asks to change data ...`), if there is one, then
`[INFO] SQL not executed`, if the SQL was not run nor refused, then the executed SQL and the cut,
if any.

### `nlp2sql benchmark`

Benchmark one or more providers against the same workload.

```bash
nlp2sql benchmark \
  --database-url postgresql://testuser:testpass@localhost:5432/testdb \
  --providers openai,anthropic \
  --questions examples/benchmark_questions.txt \
  --examples-file examples/ecommerce_examples.json \
  --semantic-context-file examples/ecommerce_semantic_context.json \
  --iterations 2
```

The benchmark command also accepts examples and semantic context so provider comparisons stay fair.

`--base-url`, with `--model` and an optional `--api-key`, measures an OpenAI-compatible
server. Given alone, that server is the only target, so no hosted provider is called without
being asked for. With `--providers` it is measured next to them, and its results are under
`openai-compatible`:

```bash
nlp2sql benchmark \
  --database-url postgresql://testuser:testpass@localhost:5432/testdb \
  --providers openai \
  --base-url http://localhost:11434/v1 --model llama3.2
```

Each answer has one of three outcomes. It is **valid** when it passes the checks behind
`is_valid`: the read-only check, the column and semantic context checks, and the LLM review
when `NLP2SQL_LLM_VALIDATION` is on. The SQL is not executed, so a valid answer can still fail
on the database, for example one that names a column that does not exist, or return the wrong
rows. It is **not valid** when it comes back with errors, and **failed** when the call raises.
For each target the results print the three counts, the first error of the not valid answers,
the average time over every call, failed ones included, the average confidence the model wrote
in its answers (0 for a confidence that is missing or not a number), and the tokens of the
answers that came back. With `-v`, each answer's line gives its outcome, its time and its first
error. `[OK] <target> completed` is printed only for a target with a valid answer. When two or
more targets were measured and one gave a valid answer, `[BEST]` names the one with the most
valid answers, then the lowest average time; the confidence is not used. With the example
semantic context above, as in `nlp2sql query`, an answer is valid only if it reads
`daily_channel_metrics`, the canonical table, names `source_category`, the dimension a rule
requires, and contains the text of the store filter,
`s.code = 'na_flagship' AND s.region = 'North America'` (case and spacing aside, so with the
alias `s`). These checks apply to every question, so of the four questions in
`examples/benchmark_questions.txt` only the first, about the North America flagship store, can
have a correct answer that is valid. A missing `--questions` file and no target (no
`--providers`, no `--base-url` and no API key in the environment) are usage errors, with exit
code 2. A run that completes exits with 0, whatever the outcomes.

`--output-file` writes the results to a JSON file instead of printing them. For each target it
keeps the keys of earlier releases with their meaning: `successful_queries` still counts every
answer that came back, valid or not, `failed_queries` counts the calls that raised, and
`total_time`, `total_tokens`, `confidences` and `avg_confidence` are those of the answers that
came back. A confidence that is missing or not a number counts as 0, and one written as a
number in a string, such as `"0.9"`, as that number. `outcomes` holds the three counts,
`valid`, `not_valid` and `failed`, and `total_time_all_calls` the time of every call.

### `nlp2sql inspect`

Inspect the schema available to the library:

```bash
nlp2sql inspect \
  --database-url postgresql://testuser:testpass@localhost:5432/testdb \
  --include-tables stores,marketing_channels,daily_channel_metrics \
  --format table
```


| Option                                 | Meaning                                                   |
| -------------------------------------- | --------------------------------------------------------- |
| `--format`                             | `summary` (default), `table`, `json` or `csv`             |
| `--include-tables`, `--exclude-tables` | Comma-separated table names                               |
| `--exclude-system`                     | Skip tables named like `pg_*`, `sql_*`, `information_schema` |
| `--min-rows`                           | Keep tables with at least N rows                          |
| `--sort-by`                            | `name`, or `rows`, `size`, `columns` (largest first)      |
| `--max-tables`                         | Show at most N tables, after sorting                      |
| `--output`                             | Write to a file instead of stdout                         |


Rows are PostgreSQL's estimate (`pg_class.reltuples`, kept current by autovacuum); Redshift
reports 0 rows, so `--min-rows` leaves no Redshift tables. Sizes are PostgreSQL's estimate too:
the pages of the table, of its TOAST table and of its indexes (`pg_class.relpages`), which
VACUUM, ANALYZE and CREATE INDEX update. Reading them takes no lock on the table. On
PostgreSQL 14 and later a table never vacuumed nor analyzed has no size (`-`); older versions
give it the size of its indexes only. The free space and visibility maps that VACUUM creates,
25 to 50 KB per table, are left out, so a small table can show half of its size on disk or less.
The summary shows the connection string with the password replaced by `***`.

A `--schema` that does not exist is an error (exit 1) that names the schemas that do, in
every format. A schema with no tables is listed as empty, with a warning on stderr, and the
command exits 0. On Redshift, which is not checked for existence, the warning says the schema
has no tables or does not exist.

### `nlp2sql providers test` and `nlp2sql validate`

Check each provider that has an API key set with one small SQL generation request (a few
hundred tokens), and print the model, latency and tokens:

```bash
nlp2sql providers test                     # every provider with a key set
nlp2sql providers test --provider gemini
nlp2sql providers test --base-url http://localhost:11434/v1 --model llama3.2
nlp2sql validate                           # providers, plus DATABASE_URL when set
```

With `--base-url`, the check goes to that server only. `--model` and `--api-key` belong to it,
and `OPENAI_API_KEY` is not sent there.

A failure says what to fix (rejected key, unknown model id, rate limit, unreachable
provider, SDK not installed), and the command exits 1.

### `nlp2sql cache`

Inspect or clear the caches nlp2sql keeps on disk: schema indexes and table caches under
`NLP2SQL_EMBEDDINGS_DIR` (default `./embeddings`), example indexes under
`NLP2SQL_EXAMPLES_DIR` (default `./examples_index`), with a fallback when the working
directory is read-only (see [Practical Notes](CONFIGURATION.md#practical-notes)). The files
of older versions are included.

```bash
nlp2sql cache info
nlp2sql cache info --database-url postgresql://testuser:testpass@localhost:5432/testdb
nlp2sql cache clear --embeddings     # schema and example indexes
nlp2sql cache clear --tables         # table lists, re-read on the next connect
nlp2sql cache clear --all --database-url postgresql://...   # one database only
```

With `--database-url`, both commands act on the caches of one schema: the one `--schema` names,
`public` by default. For MySQL and MariaDB the default means the database of the URL, as in
`connect()`: leave `--schema` out or give the name of that database, and the same caches are
found. Give the URL exactly as `connect()` got it: the caches are kept by its text, so
`localhost` and `127.0.0.1` count as two databases.

The schema indexes built with schema filters are included: each set of filters other than the
defaults has its own index (see [Schema Filters](CONFIGURATION.md#schema-filters)).

Clearing embeddings is required when switching embedding models or providers for an existing on-disk index.
It is not needed when tables change: each connect brings the schema index in line with the
table list it reads, and embeds only the new or changed tables (see
[Practical Notes](CONFIGURATION.md#practical-notes)).
There is no query cache on disk; `--queries` is kept for compatibility.

## Integration Example

### FastAPI

```python
import os
from contextlib import asynccontextmanager

import nlp2sql
from fastapi import FastAPI
from nlp2sql import ProviderConfig, SemanticContext


client = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    client = await nlp2sql.connect(
        os.getenv("DATABASE_URL"),
        provider=ProviderConfig(provider="openai", api_key=os.getenv("OPENAI_API_KEY")),
        semantic_context=SemanticContext(
            domain="ecommerce_channel_performance",
            canonical_tables=["daily_channel_metrics"],
        ),
    )
    yield


app = FastAPI(lifespan=lifespan)


@app.post("/query")
async def query(payload: dict[str, str]):
    result = await client.ask(payload["question"], validate=True, repair=True)
    return {"sql": result.sql, "metadata": result.metadata}
```

## Public API and Versioning

From 0.2.0, nlp2sql follows [Semantic Versioning](https://semver.org/). This section says which names that promise covers.

### Covered

A change that breaks one of these is listed as **Breaking** in the [CHANGELOG](../CHANGELOG.md) and never ships in a patch release:

- `connect()` and `NLP2SQL`: `ask()`, `validate()`, `explain()`, `suggest()`, `get_stats()` and `stats`, with the parameters documented in this file.
- `QueryResult` and its fields, `ProviderConfig`, `ExecutionMode`, `ExecutionHooks`, `SemanticHooks`, `DatabaseType`, and `SemanticContext` with the classes it is built from.
- The ports in `nlp2sql.ports`, for code that implements one. Each of them imports from `nlp2sql.ports` and from `nlp2sql`. A new abstract method is a breaking change; a new method with a default implementation is not.
- The exceptions exported from `nlp2sql`.
- The `nlp2sql` commands and options documented in this file, and the tools of the MCP server (`nlp2sql-mcp`) with their parameters.
- The environment variables in [Configuration](CONFIGURATION.md) and the names of the extras.

### Supported, with a weaker promise

`QueryGenerationService`, the helper functions (`create_and_initialize_service`, `create_query_service`, `create_ai_provider`, `create_embedding_provider`, `create_repository`, `generate_sql_from_db`), `RepositoryFactory` and the adapter classes exported from `nlp2sql`.

They keep their signatures within a minor series (0.2.x). A minor release (0.3.0) can change them, and the CHANGELOG says so when it does.

### Not public

Everything else can change in any release. In particular:

- names that start with an underscore, and anything imported from a submodule that `nlp2sql` does not export;
- the text of the prompts and the exact SQL a model returns for a question;
- the format of the cache files;
- the text of log messages and error messages.

### While the version is 0.x

- A patch release (0.2.1) holds fixes. It can add an option when a fix needs one, such as
  `max_rows` in 0.2.5, which the fix of a silent row cap needed to let users choose the cap; a
  change of behavior is listed as **behavior change** in the CHANGELOG.
- A minor release (0.3.0) adds features. It can also hold a breaking change to the covered API, listed as **Breaking** in the CHANGELOG.
- A Python version is dropped in a minor release, after it reaches end of life.

## Related Docs

- [README](../README.md)
- [Architecture](ARCHITECTURE.md)
- [Configuration](CONFIGURATION.md)

