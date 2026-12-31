# Configuration Reference

This document explains how to configure `nlp2sql` for the DSL, CLI, tests, and production services.

## Core Concepts

Configuration falls into four buckets:

- provider credentials
- database and schema scope
- retrieval and cache behavior
- runtime guidance for semantic context, examples, and execution modes

## Optional Extras

`pip install nlp2sql` brings the PostgreSQL and Redshift driver and the OpenAI, Anthropic and Gemini SDKs. An extra is the same package plus optional dependencies:

| Install | What it adds |
|---------|--------------|
| `pip install 'nlp2sql[mysql]'` | The driver for MySQL and MariaDB |
| `pip install 'nlp2sql[mcp]'` | The MCP server, for Claude Code, Claude Desktop and other MCP clients |
| `pip install 'nlp2sql[embeddings-local]'` | Local embeddings with sentence-transformers |
| `pip install 'nlp2sql[pgvector]'` | Few-shot examples stored in PostgreSQL with pgvector |

Extras combine in one command: `pip install 'nlp2sql[mysql,mcp]'`. With uv, write `uv add` in place of `pip install`.

## Environment Variables

### Provider Credentials

At least one provider key is required, unless the model is served by another [OpenAI-compatible endpoint](#openai-compatible-endpoints).

| Variable | Description |
|----------|-------------|
| `OPENAI_API_KEY` | OpenAI provider key |
| `ANTHROPIC_API_KEY` | Anthropic provider key |
| `GOOGLE_API_KEY` | Gemini provider key |

```bash
export OPENAI_API_KEY="sk-..."
export ANTHROPIC_API_KEY="sk-ant-..."
export GOOGLE_API_KEY="AI..."
```

### Database Connection

| Variable | Description |
|----------|-------------|
| `DATABASE_URL` | Default connection URL used by scripts or tools |

The scheme of the URL picks the database. Supported formats:

```bash
export DATABASE_URL="postgresql://testuser:testpass@localhost:5432/testdb"
export DATABASE_URL="redshift://user:pass@cluster.region.redshift.amazonaws.com:5439/analytics"
export DATABASE_URL="mysql://user:pass@localhost:3306/shop"
export DATABASE_URL="mariadb://user:pass@localhost:3306/shop"
```

`nlp2sql validate` and `nlp2sql config` read it. `connect()` and the other commands take the URL as an argument.

Percent-encode these characters in the user name and the password: `@` as `%40`, `/` as `%2F`, `?` as `%3F`, `#` as `%23`, `%` as `%25`, `[` as `%5B` and `]` as `%5D`, and in the user name `:` as `%3A`. The password `p@ss/word` is written `p%40ss%2Fword`. Every adapter decodes them.

`nlp2sql setup` offers to configure a database connection only when at least one of `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GOOGLE_API_KEY` is set. Without one, it lists them and stops. If you accept, it asks for the database type, host, port, user name and database name, and prints the `export DATABASE_URL=...` line with `<password>` in place of the password, which it does not ask for:

```bash
export DATABASE_URL='postgresql://analyst:<password>@localhost:5432/shop'
```

Put your password in place of `<password>`, encoded as above, with a `'` written `%27`. The single quotes keep `$`, `!`, `` ` ``, `"` and `\` as typed, where double quotes would let the shell change them. Setup encodes the user name itself.

### Database Time Limits

| Variable | Default | Description |
|----------|---------|-------------|
| `NLP2SQL_CONNECT_TIMEOUT` | `10` | Seconds a connection attempt to the database may take, for each address of the host. `0` passes no limit to the driver: libpq (PostgreSQL, Redshift) then waits for the operating system, 75 s on macOS for a host that does not answer, and PyMySQL keeps its own 10 s. On MySQL and MariaDB, a server that accepts the connection and never answers is bounded by `NLP2SQL_SCHEMA_TIMEOUT` instead (see below) |
| `NLP2SQL_SCHEMA_TIMEOUT` | `60` | Seconds each statement that reads the schema (tables, columns, keys, indexes) may run. `0` sets no limit, as in 0.2.5 |

```bash
export NLP2SQL_CONNECT_TIMEOUT=10
export NLP2SQL_SCHEMA_TIMEOUT=60
```

Both are whole numbers of seconds, from 0 to 31536000 (a year). An empty value counts as unset; any other value, such as `-1`, `1.5` or `10s`, is an error when nlp2sql is imported. A repository reads them when it is built, so `connect()`, `create_repository()`, the CLI and the MCP server all follow them; in Python, `nlp2sql.settings.schema_timeout = 120` before `connect()` changes the limit of that connection.

- `NLP2SQL_CONNECT_TIMEOUT` applies to every connection of the built-in repositories, those that run queries included. A `connect_timeout` in the URL comes first, and on PostgreSQL and Redshift so do `PGCONNECT_TIMEOUT` and a libpq service (`service=` in the URL, or `PGSERVICE`), whose file may set one. libpq applies the limit to each address it tries, so a host name with two addresses can take twice as long, and the name lookup is not covered. A connection attempt that the limit stops fails with the driver's words, such as `connection to server at "10.0.0.5", port 5432 failed: timeout expired` or `(2003, "Can't connect to MySQL server on '10.0.0.5' (timed out)")`, which do not name the setting. A server that is slow to accept a session, such as a database that resumes from an automatic pause when it is connected to, may need a larger `NLP2SQL_CONNECT_TIMEOUT`.
- `NLP2SQL_SCHEMA_TIMEOUT` bounds what `connect()`, `nlp2sql inspect`, the MCP tool `explore_schema` and the schema refresh read from the catalog. It does not bound the queries that `ask()`, `run_sql` and `nlp2sql query --validate` run, which have their own limit (`timeout_seconds`, 30 s), nor a repository's `get_table_sample_data()`.
  - PostgreSQL and Redshift: each read runs after `SET LOCAL statement_timeout`, which also replaces, for that read, a `statement_timeout` of the role or the database. When the URL's `options` or `PGOPTIONS` set `statement_timeout`, nlp2sql sets none and theirs applies. nlp2sql sets no `lock_timeout`.
  - MySQL and MariaDB: each read after `initialize()` sets `max_execution_time` (MySQL) or `max_statement_time` (MariaDB) to the limit for its session, which stops a read that waits for a metadata lock too, and `lock_wait_timeout` to 5 seconds more, as a backstop: when `lock_wait_timeout` ends such a wait first, the servers report no error and return wrong details for the locked table (on MySQL 8.4 a row count of 4294967295 and a size of 0, on MariaDB 11.4 no columns). The client stops waiting 5 seconds after the limit (`read_timeout`), which also bounds the handshake of `initialize()`: a server that accepts the connection and never answers is given up after 65 s by default, whatever `NLP2SQL_CONNECT_TIMEOUT` says, with `(2013, 'Lost connection to MySQL server during query (timed out)')` (`(The read operation timed out)` with TLS), and with `NLP2SQL_SCHEMA_TIMEOUT=0` that wait has no limit. A `read_timeout` in the URL replaces the client's limit.
  - Redshift: when a time limit stops the probe of `svv_tables` in `initialize()`, `initialize()` fails with the limit's error. `information_schema`, which 0.2.5 read in its place, lists no table of an external or datashare schema, so tables could go missing with no error. A probe that fails another way still falls back as in 0.2.5. A read of the tables that the limit stops fails with that error: it is not read again from `information_schema`, which could give fewer tables.
- The server applies these limits, so they do not act when it, or a pooler, a proxy or the network in front of it, goes silent after the login. nlp2sql stops waiting 5 seconds after them, closes the connection and fails with `stopped waiting after 65 s, because the server did not finish its answer or stop the statement at the 60 s of NLP2SQL_SCHEMA_TIMEOUT` (`the query at the 30 s statement timeout` for a query), then what to check. This is not repaired with `repair=True`, because other SQL would wait as long.
  - The 5 seconds are not a setting, and the time counts from the start of each statement, not from the last data received. A result whose rows are still arriving over a slow link by then fails too: give the query a larger `timeout_seconds`.
  - A limit of `0` sets none on the client either, except that a query on MySQL and MariaDB is always given up 5 seconds after its `timeout_seconds`.
  - With a `statement_timeout` in the URL's `options` or `PGOPTIONS`, a PostgreSQL or Redshift schema read is given up 5 seconds after that one. If it is `0`, or nlp2sql cannot read its value, or `NLP2SQL_SCHEMA_TIMEOUT` is `0`, the client waits without limit. When the URL has `options`, set `statement_timeout` there: PostgreSQL's client library then ignores `PGOPTIONS`, and a value that is only in `PGOPTIONS` leaves the read with no limit.
  - Not covered: `get_table_sample_data()`, the pgvector example store, and the connection attempt itself, which `NLP2SQL_CONNECT_TIMEOUT` bounds, except for a `SET datestyle` that the PostgreSQL driver sends right after the login when the server's `DateStyle` is not ISO.
- A read that the limit stops fails with an error that names it: `Failed to get tables: reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): canceling statement due to statement timeout. Another session may hold a lock on a table of the schema (such as a migration or an open transaction), or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit.` A limit that nlp2sql did not set is named as such, as in `reading the schema stopped at a lock_timeout of the server, the database, the role or the connection (not set by nlp2sql): canceling statement due to lock timeout`.

The PostgreSQL schema reads take no lock on a table, so a table that a migration, `VACUUM FULL` or an open transaction holds locked is read at once, on every PostgreSQL version. Only a table with a generated column waits for the lock, up to `NLP2SQL_SCHEMA_TIMEOUT`: its expression can only be read from the table. Table sizes are therefore estimates, like row counts (see [`nlp2sql inspect`](API.md#nlp2sql-inspect)).

### Retrieval and Cache Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `NLP2SQL_MAX_SCHEMA_TOKENS` | `8000` | Maximum schema tokens sent to the model |
| `NLP2SQL_MAX_SCHEMA_TABLES` | `20` | Most tables sent when the schema does not fit in `NLP2SQL_MAX_SCHEMA_TOKENS`: up to 10 chosen by relevance, then tables linked to them by a foreign key. At least 10; 10 adds no linked table |
| `NLP2SQL_SCHEMA_CACHE_TTL_HOURS` | `24` | Age at which the cached list of tables, columns and keys of a database stops being used |
| `NLP2SQL_SCHEMA_REFRESH_HOURS` | `24` | Time since the last refresh after which `connect()` drops that cached list and the in-memory schema caches |
| `NLP2SQL_EMBEDDINGS_DIR` | `./embeddings` | Disk location for schema indexes and table caches (another directory if the working directory is read-only, see [Practical Notes](#practical-notes)) |
| `NLP2SQL_EXAMPLES_DIR` | `./examples_index` | Disk location for example indexes (another directory if the working directory is read-only, see [Practical Notes](#practical-notes)) |
| `NLP2SQL_EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | Model of the local embedding provider |
| `NLP2SQL_OPENAI_EMBEDDING_MODEL` | `text-embedding-3-small` | Model of the OpenAI embedding provider |
| `NLP2SQL_SCHEMA_CACHE_ENABLED` | `true` | Use the cache given to `QueryGenerationService(cache=...)` for schema context. `connect()` gives it none, so the variable changes nothing there |

```bash
export NLP2SQL_MAX_SCHEMA_TOKENS=8000
export NLP2SQL_MAX_SCHEMA_TABLES=20
export NLP2SQL_SCHEMA_CACHE_TTL_HOURS=24
export NLP2SQL_SCHEMA_REFRESH_HOURS=24
export NLP2SQL_EMBEDDINGS_DIR=/data/nlp2sql/embeddings
export NLP2SQL_EXAMPLES_DIR=/data/nlp2sql/examples
export NLP2SQL_EMBEDDING_MODEL=all-MiniLM-L6-v2
```

The embedding provider is not set by an environment variable. `connect()` uses OpenAI embeddings when `provider` is a `ProviderConfig` for OpenAI itself (no `base_url`), and otherwise local embeddings when `nlp2sql[embeddings-local]` is installed, or none. To choose, pass `embedding_provider_type="local"` or `"openai"` to `connect()`, or `--embedding-provider` to `nlp2sql query` and `nlp2sql benchmark`:

| `--embedding-provider` | What it does |
|------------------------|--------------|
| `auto` (default) | Local embeddings when `nlp2sql[embeddings-local]` is installed, otherwise none. Then `nlp2sql query` sends few-shot examples to OpenAI's embeddings API with `OPENAI_API_KEY`, and fails without it; `nlp2sql benchmark` ignores them with a warning |
| `local` | Local embeddings. Fails when `nlp2sql[embeddings-local]` is not installed |
| `openai` | OpenAI's embeddings API, with the chat key when chat goes to OpenAI itself, otherwise with `OPENAI_API_KEY` |
| `none` | No embeddings: tables are matched by text, as without `nlp2sql[embeddings-local]`, and few-shot examples are ignored with a warning. Nothing is sent to an embeddings API, and an index already on disk is left in place, unused |

### Practical Notes

- `NLP2SQL_MAX_SCHEMA_TOKENS` controls how much schema detail can fit into the prompt. A schema that fits in it is sent whole, with the tables most relevant to the question first; a larger one is cut by relevance and compressed. Lower it to send fewer tables.
- `NLP2SQL_MAX_SCHEMA_TABLES` limits the tables of a schema that does not fit in `NLP2SQL_MAX_SCHEMA_TOKENS`. Up to 10 are chosen by relevance to the question; then the tables one foreign key away from them are added, within the token budget, until there are this many: first the tables a chosen table references, then those named after a chosen one (`order_items` for `orders`), then those linked to more chosen tables, then by name. Raise it to send more of the tables a join may need, or set it to 10 to add none. An empty value counts as unset; a value under 10, or one that is not a whole number, is an error when nlp2sql is imported. A schema whose foreign keys are not declared, or not loaded (Redshift), gets no linked table.
- `NLP2SQL_SCHEMA_CACHE_TTL_HOURS` and `NLP2SQL_SCHEMA_REFRESH_HOURS` both end with the tables being read from the database again, and the shorter one decides. Lower both to pick up schema changes sooner, or run `nlp2sql cache clear --tables`.
- Each `connect()` brings the schema index in line with the table list it reads: tables and columns that are new, or whose description changed, are embedded in one call to the embedding provider, the stored vectors of the others are kept, and dropped tables leave the index. A start with no change embeds nothing and writes nothing. So a table added to the database is embedded once, at the first connect after the table list is read again (see the two settings above), not at every question. `SchemaManager.refresh_schema()` does the same after `initialize()`.
- `NLP2SQL_EMBEDDINGS_DIR` and `NLP2SQL_EXAMPLES_DIR` should point to persistent writable storage in long-lived deployments. A schema index in a directory that is not writable, or whose disk has less free space than a save needs, is used as it is, with a warning: nothing is embedded for it at connect, and the tables it holds no vector for are matched by their text.
- Bringing the schema index up to date holds a second copy of its vectors in memory while the new index is built (elements × dimension × 4 bytes: about 1.1 GB at 10,000 tables with OpenAI embeddings), and its save needs free space in `NLP2SQL_EMBEDDINGS_DIR` for a copy of the index files, which are written whole before the old ones are replaced. Processes can share the directory: when two save the same index at once, one saves it and the other uses its new index without saving it.
- The index of the few-shot examples is saved whole in the same way. When its files are damaged, or were not saved together, it starts empty, with a warning that names the directory: `connect(examples=[...])` and `nlp2sql query --examples-file` embed the examples they are given again. Examples of earlier runs are nowhere else, so the first save keeps the old files next to the new ones, with `.damaged` added to their names (a later one replaces it). The warning says so when only the vectors are lost: `examples_metadata.json`, or its `.damaged` copy, then holds every question and SQL. Examples that two processes save at the same time are not merged: the next `connect()` that is given the missing ones embeds them.
- When a process is stopped in the middle of a save of either index, the next start uses the files of that save or the earlier ones, never one of each. For up to ten minutes the other processes take that save for one in progress, and do not save.
- Index files that cannot be opened, because of their permissions or because too many files are open, say, are left as they are. For the examples it is an error. For the schema index it is a warning: nothing is embedded, and the tables are matched by their text until a start that can open them.
- Without `NLP2SQL_EMBEDDINGS_DIR` and `NLP2SQL_EXAMPLES_DIR`, a read-only working directory sends the caches to `/tmp/nlp2sql_embeddings` and `/tmp/nlp2sql_examples`, which nlp2sql creates for the current user alone. When such a directory exists already and belongs to another user, or its group or other users can write to it, `~/.cache/nlp2sql/embeddings` and `~/.cache/nlp2sql/examples_index` are used instead, and a warning says so the first time. When they cannot be created either, as in a container whose home directory is read-only, an error names the variable to set.
- The files are, for each database and schema, `tables_cache_<schema>.json` (the table list), `schema_index.faiss`, `schema_metadata.json` and `refresh_state.json` (the schema index), and `examples_index.faiss` and `examples_metadata.json` (the examples). `nlp2sql cache info` lists them.
- Up to 0.2.6 the table lists and the metadata of the indexes were `.pkl` files. The first start after the upgrade writes the metadata again as `.json` and deletes the `.pkl` file: the vectors are kept, so nothing is embedded again, and the table list is read from the database once. Objects in an old file, such as a date in the `metadata` of an example, are not read: they are empty text until the example is given again. 0.2.6 does not read the new files: after a downgrade, or in a process of 0.2.6 that shares the directory, it embeds the schema and the examples again. An `ExampleStore` of your own starts empty there, and the file it saves takes the place of the newer one at the next upgrade. To keep yours, copy `examples_metadata.json` and `examples_index.faiss` before a downgrade. When you upgrade again, put both back and delete `examples_metadata.pkl` before the first start.
- An example whose question and SQL are stored is not embedded again. When it is given with another `metadata` or `database_type`, it replaces the stored copy, which keeps its vector. When two processes give different copies, each uses its own, and the file keeps the one saved last.
- changing the embedding provider or model for an existing cache usually requires `nlp2sql cache clear --embeddings`

### Generation Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `NLP2SQL_TEMPERATURE` | `0.1` | Sampling temperature, for the models that take one, when neither the question nor `ProviderConfig` gives one |
| `NLP2SQL_MAX_TOKENS` | `2000` | Most tokens the model may use for an answer (to a question, to `explain()` or in the LLM review), when neither the question nor `ProviderConfig` gives a limit |
| `NLP2SQL_MAX_EXAMPLES` | `5` | Few-shot examples selected for a question |
| `NLP2SQL_MAX_PROMPT_EXAMPLES` | `3` | How many of the selected examples are written into the prompt |
| `NLP2SQL_RETRY_ATTEMPTS` | `3` | Attempts of the repair loop (`repair=True`). The timeouts of a question get one, within these |

`NLP2SQL_TEMPERATURE` and `NLP2SQL_MAX_TOKENS` are the last of three places these two values come from. A value given for one question comes first, as in `service.generate_sql(..., max_tokens=1000)`; then the `temperature` and `max_tokens` of [`ProviderConfig`](API.md#providerconfig); then these variables. `nlp2sql query` follows the same order: `--temperature` and `--max-tokens` go into its `ProviderConfig`, and without them the variables decide. `nlp2sql --verbose query` prints the two values resolved for the question and where each came from. The temperature is printed for every model, but a model that takes none is not sent it.

`explain()` is asked with the two values of a question asked without its own: those of `ProviderConfig`, else these variables. The LLM review, done by `validate()` and, with LLM validation on, for every question, is sent the same `max_tokens`; a value given for one question does not reach its review, which keeps the provider's. For the review, the models that take a temperature are still sent 0.

Only some models are sent a temperature: OpenAI's older models (`gpt-4`, `gpt-4o`, `gpt-4.1`, `gpt-3.5`, `chatgpt-4o`) and open models behind an [OpenAI-compatible endpoint](#openai-compatible-endpoints). Anthropic, Gemini and OpenAI's reasoning models, which include the default `gpt-5.6-luna`, are never sent one. Thinking tokens count against `max_tokens`: Gemini's, and those of Anthropic's default model, `claude-sonnet-5`, which decides on each request whether to think.

### General Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `NLP2SQL_LLM_VALIDATION` | `false` | Also ask the LLM to review each generated query (a second call per question) |
| `NLP2SQL_LOG_LEVEL` | `WARNING` in the CLI | Level of the CLI logs, written to stderr. The library itself never configures logging: applications set the level of the `nlp2sql` logger |
| `NLP2SQL_MAX_ROWS` | `1000` | Most rows `ask()` and `nlp2sql query --validate` keep when they run a query, and the largest `limit` of the MCP tools; `all` for no cap. An empty value counts as unset. 0, negative numbers and other words are an error when nlp2sql is imported |
| `TOKENIZERS_PARALLELISM` | unset | Set to `false` to reduce tokenizer warnings |

## OpenAI-Compatible Endpoints

The OpenAI provider can use any server that speaks OpenAI's Chat Completions API, such as Ollama, vLLM, LiteLLM or another gateway. Pass the server's address as `base_url`:

```python
import nlp2sql
from nlp2sql import ProviderConfig

nlp = await nlp2sql.connect(
    database_url,
    provider=ProviderConfig(
        provider="openai",
        base_url="http://localhost:11434/v1",  # a local Ollama
        model="llama3.2",
    ),
)
```

If the server needs a key, pass it as `api_key`. `base_url` is only accepted for the `openai` provider.

The notes below were checked against Ollama 0.20.5 with `llama3.2`. Other servers can differ.

### CLI

`query`, `providers test` and `benchmark` take `--base-url`:

```bash
nlp2sql providers test --base-url http://localhost:11434/v1 --model llama3.2

nlp2sql query \
  --database-url "$DATABASE_URL" \
  --question "Count active users by region" \
  --base-url http://localhost:11434/v1 \
  --model llama3.2
```

No key is needed. If the server has one, pass it with `--api-key`: `OPENAI_API_KEY` is not sent there.

### MCP Server

The MCP server reads the endpoint from its environment:

| Variable | Description |
|----------|-------------|
| `NLP2SQL_LLM_BASE_URL` | Address of the server. When it is set, the MCP server uses it instead of a hosted provider |
| `NLP2SQL_LLM_MODEL` | Model to ask for |
| `NLP2SQL_LLM_API_KEY` | Key of that server, if it has one. `OPENAI_API_KEY` is not sent there |

### A Ready Client

For anything `ProviderConfig` has no field for, such as timeouts, custom headers or a reasoning model, build the adapter yourself and pass it as the provider:

```python
from openai import OpenAI

import nlp2sql
from nlp2sql import OpenAIAdapter

client = OpenAI(base_url="https://llm-gateway.example.com/v1", api_key=gateway_key, timeout=120)
nlp = await nlp2sql.connect(database_url, provider=OpenAIAdapter(client=client, model="my-model"))
```

`client` is the SDK's synchronous client, `openai.OpenAI`. An `AsyncOpenAI` client is rejected, because the adapter runs each request in a worker thread.

`connect()` takes any `AIProviderPort` implementation this way, not only `OpenAIAdapter`.

### What Is Different on Another Endpoint

| Topic | Behavior |
|-------|----------|
| API key | Only the `api_key` passed with `base_url` is sent to that server. `OPENAI_API_KEY` is never sent there. Without a key, the request carries a placeholder, which servers that take no key ignore. |
| Request parameters | OpenAI model names keep the parameters they get on OpenAI. Any other name is treated as an open model and is sent `temperature` and `max_tokens`. For a reasoning model with another name, build `OpenAIAdapter(base_url=..., model=..., reasoning_effort="low")`: it is then sent `reasoning_effort` and `max_completion_tokens`. Ollama rejects `reasoning_effort` for a model without thinking, and ignores `max_completion_tokens`. |
| JSON answers | Requests ask for a JSON object through `response_format`, so the server and the model must support JSON mode. |
| Embeddings | `connect()` does not send that key to OpenAI. It uses local embeddings when `nlp2sql[embeddings-local]` is installed, and no embeddings otherwise. For OpenAI embeddings next to a local chat model, pass `embedding_provider_type="openai"`, which reads `OPENAI_API_KEY`. |
| Token counts | Prompts are measured with an OpenAI tokenizer, and a model the library does not know is assumed to have a 128K context window. For other models both are estimates. |

### Context Size of Local Models

Each question sends up to `NLP2SQL_MAX_SCHEMA_TOKENS` schema tokens (8000 by default), plus the question, the examples and the instructions. The model needs a context window that fits them. If its window is smaller, lower `NLP2SQL_MAX_SCHEMA_TOKENS` or raise the window.

A prompt longer than the window is not an error in Ollama. It drops the beginning of the prompt, where the schema is, and answers from the rest. `ollama ps` shows the window a loaded model has.

Ollama's OpenAI-compatible API has no parameter for the context size. Set it in a `Modelfile`:

```text
FROM llama3.2
PARAMETER num_ctx 16384
```

Create a model from it, in the folder that holds the `Modelfile`, and use that name as `model`:

```bash
ollama create llama3.2-16k
```

### `OPENAI_BASE_URL`

The OpenAI SDK also reads `OPENAI_BASE_URL`. It redirects every OpenAI request, chat and embeddings, and `OPENAI_API_KEY` goes with them. Use it for a proxy in front of OpenAI: for `nlp2sql` that is still OpenAI, so models keep OpenAI's request parameters.

It is not a way to reach a local model. A name that is not an OpenAI model is sent `reasoning_effort`, and Ollama answers `400 ... does not support thinking` for a model without thinking. Use `base_url` from Python, `--base-url` in the CLI or `NLP2SQL_LLM_BASE_URL` in the MCP server.

## Semantic Context Guidance

Semantic context is not configured by environment variable. It is passed through the API or CLI and should be chosen intentionally per integration.

### Use In-Memory Semantic Context When

- you are integrating `nlp2sql` into an application or service
- the semantic context is assembled from runtime state
- you want the most idiomatic DSL usage

```python
result = await nlp.ask(
    "Show revenue by source category for the flagship store",
    semantic_context=my_semantic_context,
)
```

### Use File-Based Semantic Context When

- you are testing from the CLI
- you want versioned artifacts for experiments
- you need a quick reproducible benchmark setup

```bash
nlp2sql query \
  --database-url "$DATABASE_URL" \
  --question "Show revenue by source category for the flagship store" \
  --semantic-context-file examples/ecommerce_semantic_context.json
```

[`examples/ecommerce_semantic_context.json`](../examples/ecommerce_semantic_context.json) is a file for the local e-commerce database. Both approaches end up producing the same runtime `SemanticContext`.

### Which Tables Reach the Model

The schema sent with a question depends on the size of the schema.

- A schema that fits in `NLP2SQL_MAX_SCHEMA_TOKENS` is sent whole. Nothing has to be configured for the model to see every table. Semantic context is then for what the schema cannot say: how a metric is computed, which filter always applies, which of two similar tables is the right one.
- A larger schema is cut by relevance to the question, and a question often needs a table it does not name. Up to 10 tables are chosen by relevance, and the tables one foreign key away from them are added up to `NLP2SQL_MAX_SCHEMA_TABLES` (20 by default), so a link table such as `order_items` can come with `orders` without being named; a table further away, or in a schema without declared foreign keys, cannot. A question that matches no table gets the tables that came closest instead, or the tables that other tables reference most, and a warning is logged. The names in `canonical_tables`, and the first three of `supporting_tables`, are added to the search for relevant tables. In a context for one subject, put the tables that subject cannot be answered without in `canonical_tables`. With any context, or none, use `schema_filters` (in `connect()`, or `--schema-filters` in the CLI) to leave out the tables that are never queried; see [Schema Filters](#schema-filters).

A metric with its expression, such as `"expression": "SUM(order_items.line_total)"`, tells the model where the value is. The name of the metric alone does not.

#### `canonical_tables` Is Also a Validation Rule

`canonical_tables` does more than add tables to the search: a query that uses none of them is not valid, also when the question is about another table and the rows are right. `is_valid` is False, and `validation["errors"]` holds an error such as `Expected one of the canonical tables ['orders', 'order_items'], but SQL used ['stores'].`, which `nlp2sql query` prints after `[WARNING] SQL validation issues:`. This happens in every execution mode, and the SQL is still returned; with `--validate`, or `validate=True` in `ask()`, it is still run. With `--repair`, or `repair=True`, the question is asked again once, with the error and a request to use the preferred tables, which are the `canonical_tables`. `supporting_tables` are not checked.

The check reads the table name that follows each `FROM` and `JOIN` in the SQL, drops the schema from it, and compares the result with the names in `canonical_tables` exactly, case included. Write the names as the SQL writes the tables: with `orders` in `canonical_tables`, `FROM public.orders` matches, but `FROM Orders` does not, even on a database that reads it as `orders`. The schema is dropped on the SQL side only, so a name with its schema, such as `public.orders`, never matches: with `canonical_tables=["public.orders"]`, no query is valid. A table is also missed when it is listed after a comma in `FROM` or written in backticks (`` `orders` ``), since those are not read, or written as `"public"."orders"`, which is read as `"orders`. The error shows the names the check read, as in `but SQL used ['Orders']`, or `['none']` when it read none.

Use `canonical_tables` for a context that covers one subject, such as the `daily_channel_metrics` examples in [`examples/ecommerce_semantic_context.json`](../examples/ecommerce_semantic_context.json) and [API.md](API.md#semantic-context), where no question of the context can be answered without one of those tables.

For a context that covers a whole database, leave `canonical_tables` empty:

- When the schema fits in `NLP2SQL_MAX_SCHEMA_TOKENS` (8000 by default), every table is sent anyway, so there is nothing to add to the search.
- When it does not fit, list the tables in `supporting_tables` instead. Only the first three are added to the search, so put the most needed first. Leaving out the tables that are never queried with `schema_filters` helps too: with fewer tables, the schema may fit.

For example, a context for a whole e-commerce database whose schema does not fit:

```json
{
  "supporting_tables": ["orders", "order_items", "products", "stores", "customers"],
  "metric_definitions": [
    {"name": "revenue", "description": "Revenue from order lines.", "expression": "SUM(order_items.line_total)"}
  ]
}
```

## Few-Shot Example Guidance

Examples are also a runtime input, not a global environment setting.

### Python

```python
nlp = await nlp2sql.connect(
    database_url,
    provider=provider_config,
    examples=my_examples,
)
```

### CLI

```bash
nlp2sql query \
  --database-url "$DATABASE_URL" \
  --question "Show revenue by source category for the flagship store" \
  --examples-file examples/ecommerce_examples.json
```

[`examples/ecommerce_examples.json`](../examples/ecommerce_examples.json) shows the format: a list of objects with `question` and `sql`, and optionally `database_type` and `metadata`.

### How Examples Are Loaded

When examples are provided:

1. the library normalizes the payload
2. embeddings are created using the configured embedding provider
3. an example index is created or reused on disk
4. relevant examples are selected at query time

Because example indexes are embedding-provider specific, switching between `openai` and `local` without clearing the old index can produce a dimension mismatch.

## Cache Behavior in Tests and Real Usage

### In Tests

Integration tests often isolate cache directories so runs do not interfere with each other. This is especially useful when:

- mixing mock and real embedding providers
- switching between local and OpenAI embeddings
- running tests in parallel

Typical pattern:

```bash
export NLP2SQL_EMBEDDINGS_DIR=/tmp/test-embeddings
export NLP2SQL_EXAMPLES_DIR=/tmp/test-examples
```

### In Services

Use stable persistent directories so schema and example indexes survive restarts:

```bash
export NLP2SQL_EMBEDDINGS_DIR=/var/lib/nlp2sql/embeddings
export NLP2SQL_EXAMPLES_DIR=/var/lib/nlp2sql/examples
```

### In CI

Use disposable cache directories unless you are explicitly testing warm-cache behavior.

## Execution Mode Guidance

The runtime has three practical execution modes.

| Mode | When to use it |
|------|----------------|
| `generate_only` | fast generation, prompt iteration, or no execution port available |
| `generate_and_validate` | safe validation of generated SQL against a readonly execution target |
| `generate_validate_repair` | production-like usage where repair is worth the extra latency |

Every mode checks column names, dialect rules, semantic rules (among them
[`canonical_tables`](#canonical_tables-is-also-a-validation-rule)) and that the query is
read-only, without extra LLM calls. An additional LLM review of the generated SQL is off
by default: it doubles the latency of each question, and executing the query against the
database gives a stronger signal. Turn it on with `connect(..., llm_validation=True)`,
`NLP2SQL_LLM_VALIDATION=true` or `nlp2sql query --llm-validation`.

A review that cannot be done is not an approval. If the call fails, or the model's answer
cannot be read, the result is not valid, `validation["llm_validation_error"]` says why, and
the question keeps its SQL. An answer cut at `max_tokens` cannot be read: the review is sent
the `max_tokens` of a question (see [Generation Settings](#generation-settings)), so raise
that one.

### Python

```python
await nlp.ask("Count active users by region")
await nlp.ask("Count active users by region", validate=True)
await nlp.ask("Count active users by region", validate=True, repair=True)
```

### CLI

```bash
nlp2sql query --database-url "$DATABASE_URL" --question "Count active users by region"
nlp2sql query --database-url "$DATABASE_URL" --question "Count active users by region" --validate
nlp2sql query --database-url "$DATABASE_URL" --question "Count active users by region" --validate --repair
```

### What Changes Between Modes

- `generate_only` returns the first generated SQL
- `generate_and_validate` can surface execution validation metadata
- `generate_validate_repair` can retry after semantic or runtime failures

### How Many Rows an Executed Question Keeps

The two modes that run the query keep at most 1,000 rows by default: nlp2sql adds `LIMIT 1001` when the
outer query has no LIMIT of its own and stops reading after the cap, and
`QueryResult.truncated` says when rows were left out ([Row cap](API.md#row-cap)). Set the cap per
client with `connect(..., max_rows=...)`, per question with `ask(..., max_rows=...)`, on the CLI
with `--max-rows`, or for all of them with `NLP2SQL_MAX_ROWS`. `None` (`all` in the CLI and the
variable) runs the SQL as written and keeps every row in memory:

```python
await nlp.ask("Every order of 2024", validate=True, max_rows=None)
```

```bash
nlp2sql query --database-url "$DATABASE_URL" --question "Every order of 2024" --validate --max-rows all
```

The MCP tools keep 100 rows by default; `NLP2SQL_MAX_ROWS` is the largest `limit` they accept.

## Schema Filters

Schema filters reduce retrieval scope before indexing and prompting.

| Filter | Type | Description |
|--------|------|-------------|
| `include_schemas` | `list[str]` | Include only these schemas |
| `exclude_schemas` | `list[str]` | Exclude these schemas |
| `include_tables` | `list[str]` | Include only these tables |
| `exclude_tables` | `list[str]` | Exclude these tables |
| `exclude_system_tables` | `bool` | Exclude system relations |

### Example

```python
schema_filters = {
    "include_tables": ["stores", "marketing_channels", "daily_channel_metrics"],
    "exclude_system_tables": True,
}
```

Filters are applied before indexing, which keeps retrieval focused and lowers token usage.

A table the filters exclude is not described to the model: its columns and keys are not in
the schema context, nlp2sql does not name it in the `Fact table` or `Supporting tables` lines
of the prompt or in the result's `metadata["relevant_tables"]`, and it is not read from the
database one table at a time. Its name can still reach the model in a foreign key of a table
the filters keep (`customer_id -> customers.customer_id`), and in what you give: few-shot
examples (their SQL, and the tables of their metadata, which also go in the
`Supporting tables` line) and a `SemanticContext`.

Filters other than the defaults have a schema index of their own under
`NLP2SQL_EMBEDDINGS_DIR`, built on the first connect with them: changing the filters builds
another one. Filters are told apart by what they say, not by the tables they keep: the order
of the keys and of the names in the lists does not count, but `"include_schemas": ["public"]`
has its own index even when `public` is the only schema. Without filters, or with only the
defaults (`"exclude_system_tables": True`, empty exclude lists, include lists set to `None`),
the index is the one nlp2sql 0.2.4 and earlier built, so it is not built again. An index built by 0.2.4 with filters is under that same name: a connect
with the same filters builds its own index once, a connect without filters keeps using it
and, since 0.2.6, embeds once the tables and columns those filters left out, and
`nlp2sql cache clear --embeddings --database-url ...` removes both. The few-shot example
index and the table cache do not depend on the filters.

## Local Public Example Domain

The repository ships a public e-commerce domain for documentation and integration tests.

Start it with:

```bash
cd docker
docker compose up -d postgres
```

Connection URL:

```bash
postgresql://testuser:testpass@localhost:5432/testdb
```

This is the recommended baseline for public experimentation.

## Example Production Baseline

```bash
export NLP2SQL_LOG_LEVEL=INFO
export NLP2SQL_MAX_SCHEMA_TOKENS=8000
export NLP2SQL_MAX_SCHEMA_TABLES=20
export NLP2SQL_SCHEMA_CACHE_TTL_HOURS=24
export NLP2SQL_SCHEMA_REFRESH_HOURS=24
export NLP2SQL_EMBEDDINGS_DIR=/data/nlp2sql/embeddings
export NLP2SQL_EXAMPLES_DIR=/data/nlp2sql/examples
export NLP2SQL_CONNECT_TIMEOUT=10
export NLP2SQL_SCHEMA_TIMEOUT=60
export OPENAI_API_KEY="sk-prod-..."
export DATABASE_URL="postgresql://readonly-user:readonly-pass@warehouse-host:5432/analytics"
```

## Related Docs

- [README](../README.md)
- [API Reference](API.md)
- [Architecture](ARCHITECTURE.md)
