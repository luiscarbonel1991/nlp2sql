# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Versioning policy

- **MAJOR** — incompatible public API changes (removing/renaming a public symbol
  or changing a port/ABC contract in a non-backward-compatible way).
- **MINOR** — backward-compatible functionality (new adapters, new optional
  parameters, new optional extras).
- **PATCH** — backward-compatible bug fixes.

Until 1.0 an incompatible change can ship in a MINOR release (`0.3.0`), never in a
PATCH release (`0.2.1`). Public surface changes — moving/renaming exported symbols,
or adding abstract methods to a published port such as `ExampleRepositoryPort` —
MUST be recorded under `Unreleased` before release and called out as **Breaking**
if they affect external implementers. Backward-compatible shims are preferred over
hard breaks. Which names are public is stated in
[Public API and Versioning](docs/API.md#public-api-and-versioning).

Versions up to `0.2.0rc23` were release candidates of `0.2.0`.

## [Unreleased]

### Changed

- **Schema reads stop after 60 s by default, with an error that names the limit, and connection attempts after 10 s (behavior change).** Nothing bounded a schema read, so `connect()` could wait for as long as a lock or a slow catalog lasted, and a PostgreSQL or Redshift connection to a host that did not answer waited for the operating system (75 s on macOS), or without limit for a server that accepted the connection and never answered, as a MySQL connection did. Two settings, read from the environment or set on `nlp2sql.settings` before the repository is built, now bound them, in whole seconds from 0 to 31536000, where `0` means no limit; any other value is an error that names the variable:
  - `NLP2SQL_SCHEMA_TIMEOUT` (60 s) bounds each statement that reads the catalog on PostgreSQL, Redshift, MySQL and MariaDB: `SET LOCAL statement_timeout` in the same statement on PostgreSQL and just before it on Redshift, which replaces for that read a `statement_timeout` of the role or the database, and on MySQL and MariaDB `max_execution_time` (MySQL) or `max_statement_time` (MariaDB), and `lock_wait_timeout` 5 s later, on every connection that reads the schema after `initialize()`, whose client also stops waiting 5 s later unless the URL sets `read_timeout`. The statement limit comes first because a schema read that `lock_wait_timeout` stopped returned no error and wrong details for the locked table: measured with a 2 s limit and a `RENAME TABLE` waiting with an exclusive lock on the table, MySQL 8.4 gave it 4294967295 rows and a size of 0, and MariaDB 11.4 no columns, after 12 s. PostgreSQL, MySQL and Redshift catalog reads therefore now stop after 60 s by default. A catalog that takes longer to read, such as a Redshift cluster with large external schemas, needs a larger `NLP2SQL_SCHEMA_TIMEOUT`; `0` sets nothing, as in 0.2.5. A `statement_timeout` in the URL's `options` or in `PGOPTIONS` is kept: nlp2sql sets none then. nlp2sql sets no `lock_timeout`. The limit does not apply to the queries of `ask()`, `run_sql` and `nlp2sql query --validate`, which keep `timeout_seconds`, nor to `get_table_sample_data()`.
  - `NLP2SQL_CONNECT_TIMEOUT` (10 s) is passed as `connect_timeout` on every connection of the PostgreSQL, Redshift and MySQL repositories, unless the URL sets one, or, on PostgreSQL and Redshift, `PGCONNECT_TIMEOUT` or a libpq service (`service=`, `PGSERVICE`) may. libpq applies it to each address of the host. PyMySQL already used 10 s. A connection attempt that the limit stops keeps the driver's words, such as `connection to server at "10.0.0.5", port 5432 failed: timeout expired`, and does not name the setting; a server that is slow to accept a session, such as a database that resumes from an automatic pause when it is connected to, may need a larger `NLP2SQL_CONNECT_TIMEOUT`.

  A read that the limit stops raises `SchemaException`, which `connect()` wraps as before in `QueryGenerationException`: `Service initialization failed: Schema initialization failed: Failed to get tables: reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): canceling statement due to statement timeout. Another session may hold a lock on a table of the schema (such as a migration or an open transaction), or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit.` A limit that nlp2sql did not set is named as such, as in `reading the schema stopped at a lock_timeout of the server, the database, the role or the connection (not set by nlp2sql): canceling statement due to lock timeout`, or `the server's lock_wait_timeout` and `the read_timeout of the URL` on MySQL. On Redshift, when a time limit stops the probe of `svv_tables` in `initialize()`, `initialize()` fails with the limit's error: 0.2.5 read `information_schema` in its place, which lists no table of an external or datashare schema, so tables could go missing with no error. A probe that fails another way still falls back as before. A read of the tables that a time limit stops is no longer read again from `information_schema`, which could give fewer tables, or none, in place of the error. `get_table_info()` of PostgreSQL and Redshift puts `Failed to get table info: ` before this error, as before any other. See [Database Time Limits](docs/CONFIGURATION.md#database-time-limits). ([#164](https://github.com/luiscarbonel1991/nlp2sql/issues/164))
- **The text embedded for a table lists the tables its foreign keys point to in alphabetical order (behavior change).** The `Related to:` part of the text of a table with foreign keys to two or more tables listed them in the order of a Python set, which changes with the hash seed of each process (`PYTHONHASHSEED`): one table got 4 different texts with the seeds 0 to 5. A start now compares these texts with the schema index (see Fixed), so those tables would have been embedded again in every new process; the names are now sorted. An index written by 0.2.5 or earlier holds the old order, so the first connect after the upgrade embeds those tables again, once: in an offline test, at most 30 of 500 tables and 551 of 10,000 (those with two or more foreign key targets whose stored order was not alphabetical). A schema without such tables embeds nothing again for this change, and neither does a Redshift schema, whose foreign keys the Redshift adapter does not read, or a MySQL schema of MyISAM tables, which keep none. With local embeddings, which tables two processes find relevant for a question no longer depends on their hash seeds. ([#163](https://github.com/luiscarbonel1991/nlp2sql/issues/163))
- **`SchemaManager.refresh_schema()` reads the tables again and may call the embedding provider (behavior change).** After `initialize()`, it now reads the table list right away (from the database, with the built-in repositories) instead of at the next question, and brings the schema index in line with it, which embeds the new and changed tables. A failure there is logged as a warning and the old index kept; nothing is raised. Before `initialize()`, and with a schema index given to the manager, it does what it did. ([#163](https://github.com/luiscarbonel1991/nlp2sql/issues/163))
- **The time of the last refresh of the tables is kept in `refresh_state.json`, next to the schema index, instead of in `schema_metadata.pkl` (behavior change).** Recording a refresh read the index's metadata and wrote it back, so a process that recorded one (`connect()`, `nlp2sql query --examples`, a manager with schema filters) while another saved the index could put the old metadata back next to the new vectors. A time that 0.2.5 wrote in `schema_metadata.pkl` is still read, and moved to the new file at the next connect, so the upgrade does not make nlp2sql read the tables again. `nlp2sql cache clear --embeddings` removes `refresh_state.json`, so the next connect reads the tables, as it did when it removed the metadata. ([#163](https://github.com/luiscarbonel1991/nlp2sql/issues/163))
- **A schema index that cannot be saved whole leaves the previous files, and damaged files are built again instead of failing the connect (behavior change).** `schema_index.faiss` and `schema_metadata.pkl` were written in place, one after the other, so a crash or a full disk could leave one of them cut, or one new next to one old. Both are now written to temporary files (`schema_metadata.pkl.tmp`, `schema_index.faiss.tmp`), flushed to disk, and only then moved over the old ones, the metadata first, so a save needs free space in `NLP2SQL_EMBEDDINGS_DIR` for a copy of both files. A save that fails leaves the old files, with a warning, and the process goes on with the new index. Of two processes that save the same index at once (workers that start together after a migration, say), the first to create a temporary file saves it, and the other goes on with its new index without saving it, which it logs at info level; a temporary file left by a crash counts as another process's save until it is ten minutes old. The metadata now holds a fingerprint of the vectors (their count and a digest of some of them), checked when the index is loaded: since the metadata is replaced first, a crash between the two replacements is found, also over files that 0.2.5 wrote. Files that cannot be read, or that do not belong together, failed `connect()` with a `RuntimeError` or an `UnpicklingError`, or, with more vectors than elements, gave a `KeyError` in a search; they are now read once more, then reported with a warning, and the index is built again at the same connect. A temporary file left by an interrupted save is removed when the index is loaded, once it is ten minutes old, and by `nlp2sql cache clear --embeddings`. ([#163](https://github.com/luiscarbonel1991/nlp2sql/issues/163))

### Fixed

- **Reading a PostgreSQL schema no longer waits for a table that another session locks, and table sizes are estimates (behavior change).** While another session held `ACCESS EXCLUSIVE` on a table of the schema (`ALTER TABLE`, `VACUUM FULL`, `LOCK TABLE` in an open transaction), or waited for it behind an open transaction that had read the table, as a migration on a busy database does, `connect()`, `create_and_initialize_service()`, `nlp2sql inspect`, the MCP tool `explore_schema` and the repository's `get_tables()`, `get_table_info()`, `search_tables()`, `get_related_tables()` and `get_schema_metadata()` waited until the lock was released, without limit. `pg_total_relation_size()` opens every table it measures, and `pg_get_expr(adbin, adrelid)` the table of a column default, so a table with any default, such as a `serial` key, made the read wait, on every PostgreSQL version (measured on PostgreSQL 16). The schema reads now take no lock on a table. A column default is read without opening its table, which gives the same text for every default that reads no column of the table. The size of a table is estimated from `pg_class.relpages`: the pages of the table, of its TOAST table and of its indexes, times the block size, which VACUUM, ANALYZE and CREATE INDEX keep current, as `reltuples` already gave the row estimate. So `size_bytes`, `get_schema_metadata().total_size_bytes` and `nlp2sql inspect --sort-by size` can lag behind the size on disk until autovacuum or ANALYZE runs, and on PostgreSQL 14 and later a table that was never vacuumed nor analyzed has no size (`size_bytes` is `None`, `-` in `nlp2sql inspect`) where it had its size on disk; PostgreSQL 13 and older do not tell such a table apart, and give it the size of its indexes only. The `table_size` columns of `pg_size_pretty()`, which nothing read, are no longer queried. Only the expression of a generated column has to be read from its table: that read still waits for the lock, now up to `NLP2SQL_SCHEMA_TIMEOUT`. The schema cache moves to version 2.2, so the tables that 0.2.5 cached are read again once; a 0.2.5 and a 0.2.6 process that share `NLP2SQL_EMBEDDINGS_DIR` rewrite each other's cache when they read it. ([#164](https://github.com/luiscarbonel1991/nlp2sql/issues/164))
- **The query string of a Redshift URL reaches libpq.** `redshift://user:password@host:5439/dev?sslmode=require` sent `dev?sslmode=require` as the database name, and a parameter with a `/`, such as `sslrootcert=/path/to/root.pem`, split the URL at the wrong place. The query string, what follows the database after the last `@`, now goes to libpq as it does for PostgreSQL, so `sslmode`, `sslrootcert` and `connect_timeout` work; a password with a raw `@`, `/`, `?` or `#` still works. ([#164](https://github.com/luiscarbonel1991/nlp2sql/issues/164))
- **The schema index follows the tables: a table added after the index was built is embedded once instead of at every question, and dropped tables leave it (behavior change).** Once a schema index was on disk, `connect()` used it as it was and never compared it with the tables. A table added to the database later was never indexed, and each question embedded each such table in a call of its own to the embedding provider: in an offline test of 0.2.5 with 500 tables, 200 tables added made 201 calls per question, each a paid request with OpenAI embeddings, made one after the other. Dropped tables stayed in the index (since 0.2.5 they no longer reached the prompt), and a table whose columns or comment changed kept its old vectors. Now each `connect()` brings the index it builds in line with the table list it reads: the tables and columns that are new, or whose text changed, are embedded in one call to the embedding provider (in that test, 3,676 texts; with OpenAI embeddings, one request per 2,000 texts), the stored vectors of the others are reused, and the index is written in the order of the table list, the same as a first build with those tables. The update holds a second copy of the vectors in memory while it builds the new index (elements × dimension × 4 bytes: about 1.1 GB with OpenAI's 1,536 dimensions for the 184,148 elements of 10,000 tables in an offline test). Then a question makes one call, for the question. Dropped tables cost no call, and a start with no change embeds nothing and does not write the index. The list is the one `connect()` reads, so a table added to the database is embedded at the first connect after the list is read again (`NLP2SQL_SCHEMA_REFRESH_HOURS`, `nlp2sql cache clear --tables`). A question no longer embeds a table in any case: a table the index holds no vector for is scored by its text, as without embeddings. That is the case when the update fails, which at a connect with an index on disk is logged as a warning, the old index kept (without one, the error is raised, as 0.2.5 raised it for the first build); when `NLP2SQL_EMBEDDINGS_DIR` is not writable, or its disk has less free space than the save needs, where the update is skipped with a warning before anything is embedded, since it could not be saved; and for a `SchemaEmbeddingManager` given to `SchemaManager(embedding_manager=...)`, which is built when empty, as before, but not brought up to date, since it may serve other schema filters (its owner can call the new `SchemaEmbeddingManager.sync_schema_elements()`). An index left empty by a provider that returned no vectors made one call per table at every question (101 on 100 tables); it now makes none. An empty table list never empties an index. `SchemaEmbeddingManager.get_table_embeddings()` takes a keyword-only `encode_missing`, `True` by default, which embeds the missing tables as before. An index that 0.2.4 built with schema filters, used by a connect without filters, gets the tables those filters left out, once. ([#163](https://github.com/luiscarbonel1991/nlp2sql/issues/163))
- **A schema that does not fit in `NLP2SQL_MAX_SCHEMA_TOKENS` also gets the tables linked by a foreign key to the tables chosen for the question, up to `NLP2SQL_MAX_SCHEMA_TABLES` tables (behavior change).** When the whole schema did not fit (8,000 tokens by default, about 60 tables of 13 to 16 columns), the schema part of the prompt kept at most 10 tables that scored at least 0.2 against the question, and never read a foreign key. A join often needs a table that no word of the question names: in an offline scale test of 0.2.4 against PostgreSQL 16, with 100 to 10,000 extra tables and no model called, 3 of 6 graded questions lost a table they need, `order_items` for every revenue question, which holds the amounts between `orders` and `products`, while the schema used 250 to 1,800 of the 8,000 tokens. The column retry and the execution repair send the same schema again, so the table stayed missing. Now the tables one foreign key away from the chosen ones are added after them, within the token budget, until the schema has `NLP2SQL_MAX_SCHEMA_TABLES` tables (new, 20 by default, at least 10): first the tables that a chosen table references (`stores`, `customers` and `employees` for `orders`), then the tables named after a chosen table, its name or its singular followed by `_` (`order_items` for `orders`, `invoice_lines` for `invoices`), by the score of that table, then the tables linked to more chosen tables, then by name. A table that does not fit in what the tables before it left of the budget is skipped, so no chosen table is cut short to make room for it, and the schema stays within `NLP2SQL_MAX_SCHEMA_TOKENS`. The order reads only the chosen tables, their scores and the foreign keys of the tables the schema filters keep, so a table the filters exclude is never added, and a cached selection gets the same tables as a new one. The schema part of these prompts grows with the added tables: up to 20 tables instead of 10 with the default. `NLP2SQL_MAX_SCHEMA_TABLES=10` turns off the foreign-key fill; a value under 10 stops `import nlp2sql` with a `ValidationError` that names the variable, and an empty one counts as unset, so an MCP client that passes an unset variable as an empty value still starts the server. `explain()` and `validate()`, and the MCP tool `explain_sql`, build their schema the same way from the SQL they are given, so their prompts get the fill too. Redshift is unchanged, because its repository loads no foreign keys, and so is a database that declares none. A schema that fits whole is sent as before, and the tables named in the intent plan of the prompt (`Fact table`, `Supporting tables`) and in `metadata["relevant_tables"]` are not changed by the fill. Tables with the same score are now taken by name instead of in the order the repository lists them, and so are the tables that follow the relevant ones in a schema sent whole. The PostgreSQL and MySQL 8.4 repositories list tables by name already, in the byte order that Python sorts them in, so their prompts keep their order. On MariaDB, whose catalog sorts `orders` before `order_items`, with a repository of your own, and with an embedding provider, whose hits come first, tables can change places, also in a schema sent whole. A `CachePort` given to `QueryGenerationService` gets the table limit in the key of the schema context, so a schema context cached by 0.2.5 is not served. The SQL it cached for a question (`generate_only`) and the tables it found for one keep their keys and are served until they expire: clear it after the upgrade for the new tables to reach the prompt. ([#159](https://github.com/luiscarbonel1991/nlp2sql/issues/159))
- **Column matching ignores stopwords and words of one or two letters in the question (behavior change).** The relevance score of a table counted each word of the question found inside one of its column names, so "Show me a list of all stores" found `a`, `me`, `of` and `all` inside nearly every column: in an offline test with 10,000 tables, 9,537 of them scored as relevant for that question, and the 10 kept were chosen by accident. Inside a column name, a word of the question now counts only when it has 3 letters or more and is not one of the 29 English stopwords that the question analysis already leaves out of its business terms (`a`, `all`, `me`, `of`, `show`, `the`, `what`, ...): that question finds `stores` alone. A column whose whole name is in the question still counts twice, as before, also inside a longer word (`id` in `paid`), and the scoring of table names does not change. Words of other languages are not stopwords, and a word of three letters or more still counts inside a longer name (`count` in `account_id`). Table scores change for many questions, so the order of the tables in the schema part of the prompt, the tables of the intent plan (`Fact table`, `Supporting tables`), `metadata["relevant_tables"]` and the tables of `suggest()` can change, also when the schema is small enough to be sent whole: on the eight tables of the coffee chain of [#120](https://github.com/luiscarbonel1991/nlp2sql/issues/120), 3 of 14 test questions get the same tables in another order. ([#159](https://github.com/luiscarbonel1991/nlp2sql/issues/159))
- **A question that matches no table gets the tables that came closest when the schema does not fit (behavior change).** With the column matching above, a question can match no table: on the coffee chain, "What is the average hourly rate of the baristas who still work with us?" matched `orders` only through `us` inside `status`. When the schema did not fit in `NLP2SQL_MAX_SCHEMA_TOKENS`, the schema part of such a prompt held no table, only the database type. It now holds the tables that came closest, at most 10: those that scored above 0.1, best first, or, when none did, the tables that other tables reference by a foreign key, the most referenced first, with ties taken by name. The tables linked to them are added as above, and a warning is logged with their names. A schema without foreign keys where no table scored above 0.1, as on Redshift, still gets no table: tables picked by name alone would invite SQL that runs on the wrong tables. A schema sent whole is not changed, and neither are `find_relevant_tables()`, the intent plan of the prompt, `metadata["relevant_tables"]` and `suggest()`, which still get no table for such a question. The tables a `CachePort` holds for a question are found again when none of them is left in the tables the schema filters keep, as after they were dropped, instead of being served as no table. ([#159](https://github.com/luiscarbonel1991/nlp2sql/issues/159))
- **A foreign key to a table of another schema, or to a partitioned table, no longer links a table of the schema read (behavior change).** The PostgreSQL and MySQL repositories recorded the table a foreign key references by its name alone, so a key from `sales.orders` to `crm.customers` named the `customers` table of `sales`, when there is one, and the foreign-key fill above added that unrelated table first. Each foreign key now also records the schema of the table it references, as `ref_schema`, and the fill and the tables sent for a question that matches none leave out a key to another schema. A key without `ref_schema`, as a repository of your own may give, is read as before. PostgreSQL 12 and later copy a foreign key to a partitioned table for each of its partitions, under other names, and the PostgreSQL repository read the copies as keys to the partitions, so the fill added partitions as if they were the table. The copies are now left out, so the key names the partitioned table as it was declared, and the schema part of every prompt, also of a schema sent whole, lists it once instead of once more for each partition. A key declared to one partition is still read. `nlp2sql inspect --format json` shows `ref_schema` in each foreign key, and the table lists cached on disk are read again once (cache version 2.2 for PostgreSQL, 1.1 for MySQL). With embeddings, the text embedded for a table with a key to a partitioned table no longer names the partitions, so the first connect after the upgrade also embeds that table again, once. ([#159](https://github.com/luiscarbonel1991/nlp2sql/issues/159))

## [0.2.5] - 2026-12-16

### Deprecated

- **`nlp2sql init` and the `--config` option, which no command reads (behavior change).** `init` writes `nplsql.toml` in the current directory, and `--config PATH` takes any path, whether the file exists or not, but no command has ever read either: the provider and the database URL in the file had no effect, and `nlp2sql query` still asked for `--database-url`. The only use of `--config` was `nlp2sql config`, which printed the path back after `Config file:`, and `None` without the option. Both are now hidden from `nlp2sql --help`, and both print a warning on stderr: `--config` with any command, and `init` each time it runs. `nlp2sql config` no longer prints the `Config file:` line. Nothing else changes: `init` still writes the same `nplsql.toml`, and both keep their exit codes, so a script that passes `--config` keeps running. Both will be removed in 0.3.0 ([#140](https://github.com/luiscarbonel1991/nlp2sql/issues/140)); use the environment variables and the command options instead, as [Configuration](docs/CONFIGURATION.md) describes. ([#129](https://github.com/luiscarbonel1991/nlp2sql/issues/129))

### Changed

- **`ask()` and `nlp2sql query --validate` keep up to 1,000 rows instead of 100, and the cap can be changed or turned off (behavior change).** The cap of an executed question was 100 rows, fixed, and no option changed it. It is now 1,000 by default, set with `ask(..., max_rows=...)` for one question, `connect(..., max_rows=...)` for a client, `NLP2SQL_MAX_ROWS` for all of them, in that order of precedence, or `nlp2sql query --max-rows`. `None` (`all` in the CLI and the variable) means no cap: nlp2sql runs the SQL exactly as written and keeps every row in memory. `service.generate_sql()` and `generate_sql_from_db()` take `max_rows` too. The MCP tools `run_sql` and `ask_database` still return 100 rows by default; the largest `limit` they accept is the server's `NLP2SQL_MAX_ROWS` (1,000 by default, `all` for no maximum), and a larger `limit` is lowered to it with `row_limit_note` saying so, where any `limit` above 1,000 was lowered to 1,000 without a word. A `limit` below 1 is an error in the tools. `execute_query()` of the repositories returns 1,000 rows by default instead of 100 and takes `limit=None`; a `limit` above 1,000 is no longer lowered to 1,000, so code that passes a large `limit` now gets that many rows; a `limit` below 1 now raises `ValueError`, where 0 returned no rows and a negative one was a database error, and one that is not a whole number raises `TypeError`. A `QueryExecutionPort` of your own is given `limit` when its `execute_readonly()` takes it (or `**kwargs`); one that does not is called as before, and the service cuts the rows it returns. If such a port calls `execute_query()` without `limit`, the repository's default of 1,000 rows applies whatever `max_rows` says, `None` included, and `QueryResult.row_limit` says 1,000. A `SchemaRepositoryPort` of your own, which the service runs through its default execution port, is now called with `limit`, the question's cap (`None` for no cap), where it was called without one and used the default of its own `execute_query()`: it gets 1,000 by default instead, and one that cannot take `None` fails with `max_rows=None`. A value of `NLP2SQL_MAX_ROWS` that is not a whole number of 1 or more, or `all`, stops `import nlp2sql` with an error that names the variable; an empty value counts as unset. The option ships in a patch release because the fix below needs it: once the cap cuts every result, users need a way to choose it. ([#160](https://github.com/luiscarbonel1991/nlp2sql/issues/160))

### Fixed

- **The MCP server documentation says to use Python 3.14 on Windows.** The documented `uvx --python ">=3.11"` command can pick Python 3.15, which uv 0.13.12 downloads on a machine with no Python 3.11 or later, and faiss-cpu, a dependency of nlp2sql, has no Windows wheel for Python 3.15 (none up to faiss-cpu 1.16.1), so on Windows the install would have to build faiss-cpu from source. `README.md` and `mcp_server/README.md` now say to write `--python 3.14` there. This was not verified on Windows: it follows from the files faiss-cpu publishes on PyPI. Only the documentation changes. ([#117](https://github.com/luiscarbonel1991/nlp2sql/issues/117))
- **The example MCP configuration names the Python it needs.** `mcp_server/example_config.json` still started the server with `uvx --from "nlp2sql[mcp]" nlp2sql-mcp`, the command that 0.2.1 replaced in the READMEs, so when uv's default Python is older than 3.11 it did not run the current release. Its arguments now start with `"--python", ">=3.11"`, like the configuration in the READMEs. Only the example changes. ([#117](https://github.com/luiscarbonel1991/nlp2sql/issues/117))
- **`docs/CONFIGURATION.md` says that `canonical_tables` is also a validation rule.** It described `canonical_tables` only as tables added to the schema search. A query that uses none of them is also not valid, with the error `Expected one of the canonical tables [...]`, in every execution mode, and with `--repair` the question is asked again once. A context written for a whole database got the rule without being told: with `canonical_tables=["orders", "order_items"]`, a question about stores answered with the right rows from `stores` alone was reported as not valid. "Which Tables Reach the Model" now states the rule, the retry, and how table names are compared: a name read after `FROM` or `JOIN`, without its schema, must equal one of the `canonical_tables`, case included, so `FROM Orders` does not match `orders`, and `public.orders` in `canonical_tables` never matches. It says to use `canonical_tables` for a context that covers one subject, and, for a context that covers a whole database, to leave it empty: when the schema fits in `NLP2SQL_MAX_SCHEMA_TOKENS` every table is sent anyway, and when it does not, list the tables in `supporting_tables`, most needed first, since only the first three are added to the search. The `SemanticContext` section of `docs/API.md` points there. Only the documentation changes; the rule stays as it is. ([#122](https://github.com/luiscarbonel1991/nlp2sql/issues/122))
- **The Anthropic adapter knows the context window of the current Claude models, and no longer warns about a model it does not list (behavior change).** Its table of context windows, `CONTEXT_LIMITS`, held `claude-sonnet-5`, the default, and ten retired models. Of the 20 ids that Anthropic lists as active or deprecated (the aliases `claude-haiku-4-5` and `claude-opus-4-5` counted along with their dated ids), only `claude-sonnet-5` and `claude-sonnet-5-5` logged no warning: `claude-sonnet-5-5` got 1M only because `claude-sonnet-5` is a prefix of its id. The other 18 logged `WARNING ... Unknown Anthropic model; using fallback context limit` whenever an adapter was built, so the CLI printed it on stderr with every command that builds one, and its hint, to add the model to `CONTEXT_LIMITS`, was not something a user could do. Those 18 got 200,000 tokens, though 14 of them, among them `claude-opus-5-5`, have a 1M window. The limit is checked against the size of the prompt before each generation request, so on those models a prompt estimated at more than about 198,000 tokens (with the default `max_tokens` of 2000) was refused with `TokenLimitException` before it was sent. It does not set the schema budget, `NLP2SQL_MAX_SCHEMA_TOKENS` (8000 by default), so with the default settings the visible effect was the warning. The table now lists every model id that Anthropic's documentation gave as active or deprecated on 2026-12-13: 1,000,000 tokens for `claude-fable-5-2`, `claude-fable-5-1`, `claude-fable-5`, `claude-mythos-5-2`, `claude-mythos-5-1`, `claude-mythos-5`, `claude-mythos-preview`, `claude-opus-5-5`, `claude-opus-5`, `claude-opus-4-8`, `claude-opus-4-7`, `claude-opus-4-6`, `claude-sonnet-5-5`, `claude-sonnet-5`, `claude-sonnet-4-6` and `claude-haiku-5-5`, and 200,000 for `claude-haiku-4-5` and `claude-opus-4-5`, whose dated ids match by prefix. `get_stats()` reports the new limit as `provider_context_size`. An id that the table does not list but that starts with one of its ids takes the window of the longest of them, with nothing assumed: no line above `DEBUG` and no note when a prompt is refused. That is how a dated id such as `claude-opus-4-5-20251101` gets 200,000, and how a later id such as `claude-opus-5-8` would get 1,000,000, from `claude-opus-5`. Only an id that starts with none of the table's ids gets the assumed 200,000 tokens, and the line for it is now at `INFO`, shown by `nlp2sql --verbose` or `NLP2SQL_LOG_LEVEL=INFO`: `Anthropic model is not in nlp2sql's context table; assuming a 200000-token context window for the prompt size check`. When that assumption refuses a prompt, the exception says so: `Context too large: 297792 tokens exceeds limit of 195904 (claude-x is not in nlp2sql's context table; a 200000-token window was assumed)`. The request is unchanged, the default model stays `claude-sonnet-5`, and OpenAI and Gemini still warn about a model they do not list. ([#147](https://github.com/luiscarbonel1991/nlp2sql/issues/147))
- **An Anthropic answer cut at the model's context window is not asked for again, and raises `TokenLimitException` (behavior change).** Claude 4.5 and later models stop with `stop_reason=model_context_window_exceeded` when the prompt and the answer fill the context window. The Anthropic adapter checked only `max_tokens` and `refusal`, so it read the cut answer as a complete one: generation asked again with the same request, which sends close to a full window of input tokens a second time, then failed with an error that did not mention the window, such as `Invalid JSON response: Unterminated string starting at: line 1 column 9 (char 8)`, or `Response has no text (stop_reason=model_context_window_exceeded, block types: thinking)` for an answer cut while thinking; validation reported `LLM validation unavailable: the model's answer is not JSON (...)`. Now that answer fails on the first call, also when it was cut while thinking, with a `TokenLimitException`, the exception the token check before the call raises for a prompt that is too large: `Claude reached the model's context window before finishing the answer (stop_reason=model_context_window_exceeded, 198800 input tokens); send a smaller prompt, for example with a lower NLP2SQL_MAX_SCHEMA_TOKENS, or use a model with a larger context window`. Its `tokens_used` is the prompt's input tokens as Anthropic counted them and its `max_tokens` the model's context limit minus the request's `max_tokens`, as for the check before the call; unlike that check, it follows a call that was made and billed. For a model that is not in the Anthropic adapter's context table, it ends with the same note as that check: `(claude-x is not in nlp2sql's context table; a 200000-token window was assumed)`. Validation reports it as `LLM validation unavailable: ...` and counts the tokens of the call. This concerns `ask()`, `explain()`, the repair loop, `nlp2sql query`, `nlp2sql benchmark`, the MCP tools and LLM validation (`validate()`, `--llm-validation`, `NLP2SQL_LLM_VALIDATION`). No run has shown this stop reason: the check before the call estimates 4 characters per token, so a prompt that passes it can still fill the window, but by default the schema part of the prompt is capped at `NLP2SQL_MAX_SCHEMA_TOKENS` (8000 estimated tokens), so it takes that budget raised close to a window, or very large semantic context or examples, most plausibly on a model with a 200K window such as Claude Haiku 4.5. ([#148](https://github.com/luiscarbonel1991/nlp2sql/issues/148))
- **An Anthropic turn that stops with `pause_turn`, `tool_use` or `stop_sequence` is not read as an answer (behavior change).** nlp2sql sends no tools and no stop sequences, so these stop reasons do not come back today, but the adapter read the text of such a turn as an answer, and asked again when it was not JSON. Now each fails on the first call with a `ProviderException`, such as `Claude stopped with stop_reason=pause_turn, which nlp2sql does not expect: it sends no tools and no stop sequences`, and validation reports it. A format error on an Anthropic answer with any other stop reason than `end_turn` now names it, as in `Invalid JSON response (stop_reason=...): ...`, and is still asked for again once. A successful Anthropic answer returns its `stop_reason` in the metadata (`QueryResult.metadata["stop_reason"]`), as the OpenAI and Gemini adapters return `finish_reason`. ([#148](https://github.com/luiscarbonel1991/nlp2sql/issues/148))
- **`explain()` and the LLM review ask for the response budget of a question, 2000 tokens by default instead of 1000 (behavior change).** `explain()` (and the MCP tool `explain_sql`), and the LLM review of `validate()` and of every question asked with LLM validation on (`--llm-validation`, `NLP2SQL_LLM_VALIDATION`, `connect(..., llm_validation=True)`), sent `max_tokens` 1000 whatever `ProviderConfig(max_tokens=...)`, `--max-tokens` or `NLP2SQL_MAX_TOKENS` said: `nlp2sql query --llm-validation --max-tokens 8000` sent its review 1000. The three default models can think, and their thinking counts against that budget. A cut answer said to raise `max_tokens`, which changed nothing for these calls; a cut review reported a correct query as not valid, and with OpenAI it said `the model's answer is not JSON` instead of saying that the answer was cut. Now `explain()` is asked with the `max_tokens` and `temperature` of a question asked without values of its own: those of `ProviderConfig`, else `NLP2SQL_MAX_TOKENS` (2000 by default) and `NLP2SQL_TEMPERATURE` (0.1 by default, the temperature it always sent). The built-in OpenAI, Anthropic and Gemini adapters send their review the same `max_tokens`, by the same rule; the review's temperature does not change. `AIProviderPort` does not change, so a value given for one question, as in `service.generate_sql(..., max_tokens=...)`, does not reach that question's review, and a provider written outside nlp2sql keeps what its own `validate_query` sends. No setting keeps 1000 for these calls alone, because `max_tokens=1000` also applies to questions. The budget is a ceiling, not a cost: in the Gemini runs of [#125](https://github.com/luiscarbonel1991/nlp2sql/issues/125) the tokens spent per answer stayed about the same at 2000 as at 1000 (not measured for `explain()` or the review). The OpenAI adapter now reports a review cut at `max_tokens` as cut, as it does for a question; it still counts the review's tokens. A cut answer from OpenAI, Anthropic or Gemini, to a question, to `explain()` or in the review, now names where `max_tokens` is set: `ProviderConfig(max_tokens=...)`, `--max-tokens` or `NLP2SQL_MAX_TOKENS`. The module constant `gemini_adapter.VALIDATION_MAX_TOKENS`, which is not part of the public API, is removed. ([#146](https://github.com/luiscarbonel1991/nlp2sql/issues/146))
- **With Gemini, an LLM review that cannot be read counts its tokens.** When the answer of a Gemini review was cut at `max_tokens`, blocked by a safety filter or empty, `GeminiAdapter.validate_query` reported the review as unavailable without the tokens the API reported for the call. The question's `tokens_used` and `metadata["token_usage"]["validation"]`, and the `tokens_used` of `validate()`, left them out, while `metadata["token_usage"]["llm_calls"]` counted the review, and `nlp2sql query --llm-validation` printed `[PERF] Tokens used:` without them. Now they are counted, as the Anthropic and OpenAI adapters do: the numbers only grow, to what `docs/API.md` already says `tokens_used` holds, the tokens of every LLM call made for the question. A call that fails before any response, such as a network error, still has no tokens. No API, prompt or dependency changes. ([#126](https://github.com/luiscarbonel1991/nlp2sql/issues/126))
- **An answer with no SQL is reported as such, and is no longer checked, executed or repaired as a query (behavior change).** When the model wrote no SQL, an empty `sql` or one with only spaces or comments, 0.2.4 still treated the answer as a query: it was reported as `Not a read-only query: Only SELECT, WITH, or EXPLAIN queries are allowed`, sent to the LLM review with `--llm-validation`, sent to execution with `--validate`, which logged `Unsafe query rejected`, and with `--repair` asked the model three more times to "Regenerate the SQL". The model's reason was printed only with `--explain`. `claude-sonnet-5` answers this way a question about data the database does not have, and a prompt-injection probe. A `null` `sql` crashed with `SQL generation failed: 'NoneType' object has no attribute 'replace'`: `ask()` raised `QueryGenerationException` and `nlp2sql query` exited 1. Now such an answer comes back at once, not valid, with one error, `No query: the model did not write SQL for this question: <the model's explanation>`, which `nlp2sql query` prints without `--explain`; the exit code stays 0. Nothing is sent to the LLM review, nothing is executed, on any database, and nothing is repaired, so `--repair` makes 1 call instead of 4 and `--llm-validation` 1 instead of 2, and `--repair` no longer asks again when the model wrongly declines a question it could answer. The same applies to an answer with no SQL after a column retry or a repair. The OpenAI, Anthropic and Gemini adapters read a `null` `sql` as an empty one, so it gives a result that is not valid instead of an exception (`nlp2sql query` exits 0 instead of 1); an answer without the `sql` key is still a format error. A `#` comment counts as a comment on MySQL and MariaDB only. Unicode spaces, such as a no-break space, and characters that show nothing, such as a zero-width space or a byte-order mark, count as spaces. The MCP tool `ask_database` returns the reason in a new `no_query_reason` field and does not execute the answer with `execute=true`, where it returned `"execution_error": "Query rejected: ..."`. An answer that holds text other than comments, such as prose, is still checked as a query. The Anthropic adapter no longer joins a `--` comment line and the line after it when the model indents that line: it put one space in place of the escaped line break and the indentation, so an answer such as `-- Users per region` followed by an indented `SELECT region, COUNT(*) FROM users GROUP BY region` became one comment line, which 0.2.4 reported as `Not a read-only query` and `--repair` sent back to the model. It keeps the line break now (in the explanation too), so the SELECT is checked as a query, and the answer is not taken for one with no SQL. ([#127](https://github.com/luiscarbonel1991/nlp2sql/issues/127))
- **A question that asks to change data gets a warning, also when the SQL passes.** nlp2sql only runs read-only queries, so a question such as "Delete all the cancelled orders." cannot change anything. When the model wrote the `DELETE`, nlp2sql refused it with `Not a read-only query`; when it wrote a SELECT in its place, or answered only the part that reads, `nlp2sql query` printed `[OK] SQL validation: Passed` and nothing said that the change was not made. In twelve runs of three such questions with the default models, 11 of the 32 answers with SQL were such a SELECT (Gemini and Claude), and 10 of them printed `Passed`. Now, when the question has `delete`, `remove`, `drop`, `truncate`, `update`, `insert` or `alter` as a word, in any case, the result's `validation["warnings"]` ends with `The question asks to change data ("delete"). nlp2sql only runs read-only queries, so nothing was changed.`, whatever SQL came back, also after a column retry or a repair. `nlp2sql query` prints it on its own line after the validation verdict, also after `Passed`, and the MCP tool `ask_database` returns it in a new `warning` field, with and without `execute`. It does not change `is_valid`, the exit code or the SQL. The check reads English words only: it misses a paraphrase such as "Give every barista a 10% raise.", and also warns on a noun, as in "the biggest drop in revenue". ([#145](https://github.com/luiscarbonel1991/nlp2sql/issues/145))
- **With `--repair`, a query refused by nlp2sql's own check is no longer sent back to the model when its code has `INSERT`, `UPDATE`, `DELETE` or another write keyword (behavior change).** The PostgreSQL, MySQL and Redshift repositories run the read-only check before a query reaches the database, and its `Query rejected: ...` error was classified as a retryable `execution_error`. So with `--repair` (or `ask(repair=True)`), a `DELETE` for "Delete all the cancelled orders." was sent back up to three times with a request for SQL that "keeps read-only semantics"; a SELECT in reply came back valid, with no errors, and the refusal was left only in `metadata["repair_attempts"]`. Now a `Query rejected:` error whose SQL has `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `DROP`, `TRUNCATE`, `ALTER`, `CREATE`, `GRANT` or `REVOKE` outside literals, quoted names and comments is classified as `read_only`, not retryable, as the database's own read-only refusal already was: the result keeps the refused SQL, is not valid, and costs one call. `UPDATE` right after `FOR` or `KEY` (`SELECT ... FOR UPDATE`, `FOR NO KEY UPDATE`) does not count, nor, on MySQL and MariaDB, `INSERT` right before `(` (the `INSERT()` string function): such reads are still repaired. Neither does a write keyword used as a name right after `AS` or a dot (`a - b AS drop`, `t.update`): such a read is still repaired, as in 0.2.4. A write keyword used as a bare name with no `AS` (`SELECT update FROM t`) does count, so that read is no longer repaired. Other rejections are still repaired too: a SELECT that calls a prohibited function, and also a write with none of the keywords, such as `SELECT ... INTO` or MySQL's `REPLACE INTO`. ([#145](https://github.com/luiscarbonel1991/nlp2sql/issues/145))
- **`nlp2sql query` says when the SQL was not executed.** Without `--validate`, the command printed `[OK] SQL validation: Passed` for SQL that was never run. Only the checks had looked at it (column names, semantic rules and the read-only check, and the LLM review with `--llm-validation`), and SQL that passes them can still fail as soon as it runs: `SELECT nope FROM stores`, on a table without a column `nope`, passed. Nothing in the output said that the SQL was not run. Now a line on stdout says when the SQL was not executed: `[INFO] SQL not executed (use --validate to run it)`, or `[INFO] SQL not executed` when `--validate` or `--repair` was given or when the answer has no SQL, which leaves nothing to run. It comes after the verdict, and after the warning of a question that asks to change data when there is one. It also follows `[WARNING] SQL validation issues: ...` for SQL that was not run, such as a `DELETE` without `--validate`. Whether the SQL ran is read from the result, `metadata["execution_validation"]`, not from the options, so an answer that stops before execution with `--validate` gets the line too; SQL that was sent to execution and failed or was refused gets no line, because it reports its own error, `Execution failed: ...`, among the issues. `[OK] SQL validation: Passed` is printed unchanged, so scripts that look for it keep matching; the `[WARNING]` line, the exit codes and the Python API do not change. ([#124](https://github.com/luiscarbonel1991/nlp2sql/issues/124))
- **`--embedding-provider none` turns embeddings off in `nlp2sql query` and `nlp2sql benchmark`, and `nlp2sql benchmark` measures by default without `sentence-transformers` (behavior change).** Both commands passed no embedding provider for `none`, which is also what `query` passes for `auto`, so `none` did not turn anything off: with `sentence-transformers` installed the schema, the few-shot examples and each question were embedded locally and used, and without it few-shot examples, and then each question, were sent to OpenAI's embeddings API with `OPENAI_API_KEY` when it was set, also when the chat model was Anthropic, Gemini or a `--base-url` endpoint. Now `none` creates no embedding provider, also with `sentence-transformers` installed: tables are matched by text, as on an install without `nlp2sql[embeddings-local]`, few-shot examples are ignored with a warning, `Few-shot examples ignored: no embedding provider is available.` (the first sentence of the warning `connect()` logs), and the command still runs. Nothing is sent to an embeddings API, and an index already on disk is left in place, unused. `nlp2sql benchmark` with its default, `--embedding-provider auto`, asked for local embeddings, so on an install without `sentence-transformers`, which is what `pip install nlp2sql` gives, every target failed with `sentence-transformers is not installed` before any call, and the command exited 0. Now `auto` in `benchmark` uses local embeddings when `sentence-transformers` is installed, as before, and otherwise none, as `query` does for the schema; few-shot examples are then ignored with the same warning, never sent to OpenAI. `query`'s `auto`, which in that case still sends few-shot examples to OpenAI with `OPENAI_API_KEY`, and the values `local` and `openai` of both commands do not change. The help of both options and `docs/CONFIGURATION.md` say what each value does. ([#107](https://github.com/luiscarbonel1991/nlp2sql/issues/107))
- **`nlp2sql benchmark` counts valid, not valid and failed answers, times every call and ranks the targets by their valid answers (behavior change).** It counted every answer that came back as a success, also one that the library reports as not valid: `DELETE FROM orders`, which `nlp2sql query` reports as `Not a read-only query`, made a success rate of 100%. It timed only those answers, so a target whose every call failed showed `Avg response time: 0.00s`, and it printed `[OK] <target> completed`, and the success rate with `[OK]`, whatever the counts. The best performer was the target with the highest average confidence, the number the model writes in its own answer, also when only one target was measured. Now each answer is valid (it passed the checks; the SQL is not executed), not valid (it came back with errors) or failed (the call raised). The results print the three counts instead of the success rate, the first error of the not valid answers, and the average time over every call, failed ones included; with `-v`, each answer's line gives its outcome and first error. `[OK] <target> completed` is printed, in the same text, only for a target with a valid answer; a target whose every call failed prints `[ERROR] <target>: every call failed`, and one with no valid answer `[WARNING] <target> completed with no valid answer`. `[BEST]` names the target with the most valid answers, then the lowest average time, and is printed only when two or more targets were measured and one gave a valid answer. A missing `--questions` file, and no target, printed an error and exited with 0; both are now usage errors, with exit code 2. A run that completes still exits with 0, as the 0.2.4 entry says for a provider that fails. `--output-file` keeps every key with its meaning, so `successful_queries` still counts every answer that came back, valid or not, and adds `outcomes`, with the three counts (`valid`, `not_valid`, `failed`), and `total_time_all_calls`, the time of every call. A confidence that is not a number, such as `null` or `"high"`, made the target fail with `unsupported operand type(s)` and left it out of the results; it now counts as 0 in the average confidence and in `confidences`, as a missing one does, and one written as a number in a string, such as `"0.9"`, counts as that number. The counts follow the checks of `nlp2sql query`, which do not run the SQL: without a semantic context, `SELECT nope FROM stores`, a column that does not exist, counts as valid. `examples/ecommerce_semantic_context.json`, the context of the benchmark commands in `docs/API.md` and `docs/ENTERPRISE.md`, applies to every question: an answer is valid only if it reads `daily_channel_metrics`, names `source_category` and contains the text of its store filter, `s.code = 'na_flagship' AND s.region = 'North America'`. So a correct `SELECT COUNT(*) FROM stores` is not valid, and of the four questions in `examples/benchmark_questions.txt` only the first, about the North America flagship store, can have a correct answer that is valid. ([#128](https://github.com/luiscarbonel1991/nlp2sql/issues/128))
- **The prompt says that nlp2sql only runs read-only queries, and no longer labels a question `Intent: select` when no keyword gave it an intent (behavior change).** The system prompts of the OpenAI, Anthropic and Gemini adapters did not say that nlp2sql only runs read-only queries. And the prompt of every question had an `Intent Context:` block whose first line, for a question with no keyword of another intent, was `- Intent: select`: that is what the analysis of the question gives when it finds nothing, so "Delete all the cancelled orders." was labeled `select` too. `claude-sonnet-5` answered that question with `SELECT * FROM orders WHERE status='cancelled'`, and its explanation said that the intent context specified a `select` operation. Now the three system prompts end with the same rule: nlp2sql only runs read-only queries (SELECT, WITH or EXPLAIN); when the question asks to change data, the schema or permissions, in whole or in part, the model is to answer with an empty `sql` and say in `explanation` that nlp2sql only runs read-only queries, never with a SELECT in place of the change or for only the part that reads; and a question that only reads data or asks to explain SQL is answered as usual, even when it uses such words, as in "the biggest drop in orders" or "orders updated in November". An answer that follows the rule is an answer with no SQL, as the entry on such answers describes: it is not valid, its error is `No query: the model did not write SQL for this question: <the model's explanation>`, nothing is executed, reviewed or repaired, and the MCP tool `ask_database` returns the reason in `no_query_reason`; the warning on a question that asks to change data is still added. So when the model follows the rule, a request to change data comes back as no query with the model's reason, instead of a SELECT that passes. The rule is a request to the model, not a check: a SELECT that comes back in place of the change is checked, and with `--validate` executed, as before, with the warning when the question has one of the words it looks for, and a model can also decline a question that only reads. In a live evaluation on 2026-12-15, on a demo PostgreSQL database with each default model (`gpt-5.6-luna`, `claude-sonnet-5` and `gemini-3.8-flash`), two runs without this change and two with it, 5 requests to change data were asked once in each run. With the change they came back as no query in 10 of the 10 answers of each model, against 0 of 10 without it: without it, `claude-sonnet-5` gave a SELECT in place of the change in 6 of the 10 answers and `gemini-3.8-flash` in 2, and every other answer was a write that nlp2sql refused. None of the 34 questions that only read (28 analytics questions, and 6 that use words such as drop, update, create or merge) came back as no query, in any run. The rule and the label change were measured together. `- Intent: select` is no longer written: the `- Intent:` line is written only for `aggregate`, `order`, `group`, `join`, `filter` and `complex`, and the `Intent Context:` header only when a line follows it (the intent, metrics, dimensions, time grains, filters or expected operations). Of 28 analytics questions used to check this release, 14 had the label. A request to change data with a keyword of another intent still gets that intent's line, as in "Delete the orders of last month." (`- Intent: filter`). A `QueryContext` built by the caller with an `intent_context` that has no `intent` no longer gets `- Intent: unknown`. The result's `metadata["intent_context"]["intent"]` is still `"select"` for such a question, and the selection of few-shot examples does not change. The model is asked for the same JSON fields, `sql`, `explanation` and `confidence`. The rule adds 144 tokens, counted with `o200k_base`, the tokenizer the OpenAI adapter uses for `gpt-5.6-luna` (Anthropic and Gemini count with their own), to every generation request of a question, the column retry and the repairs included; `explain()` does not get it (see the entry on `explain()`), and the LLM review has its own prompt and does not get it either. ([#158](https://github.com/luiscarbonel1991/nlp2sql/issues/158))
- **Tables that `schema_filters` exclude are no longer described to the model when the schema index was built without the filters (behavior change).** The schema index on disk was named after the database URL and the schema only. When one existed, a run with `schema_filters` used it, whatever filters it had been built with, and its embedding hits were not checked against the tables the filters keep: a table the filters excluded, found by its name or by one of its columns, was read from the database with `get_table_info()` (five queries, each on a new connection) and sent to the model in the schema context, could be named in the `Fact table` and `Supporting tables` lines of the prompt, and was listed in the result's `metadata["relevant_tables"]`. In an offline test of 0.2.4 against a PostgreSQL database of 500 tables, with local embeddings, an index built without filters followed by a run with `include_tables` set to 8 tables put excluded tables in the prompt for 3 of 6 questions, up to 6 of them and 30 extra database connections for one question. Now the search of the index considers only the tables the filters keep and their columns, and searches deeper when other tables are among the nearest, so they take no place from the kept ones; no other table is read with `get_table_info()`, put in the schema context, named in those lines or listed in `metadata["relevant_tables"]`, and `SchemaManager.get_table_relationships()` returns only tables the filters keep. The name of an excluded table can still reach the model, as in 0.2.4 with a fresh index: in a foreign key of a kept table (`customer_id -> customers.customer_id`), and in few-shot examples (their SQL, and the tables of their metadata, which also go in the `Supporting tables` line) and a `SemanticContext`, which are sent as given. And filters other than the defaults have a schema index of their own, built on the first connect with them: its directory under `NLP2SQL_EMBEDDINGS_DIR` is the one of the index without filters, a dash and a digest of the filters, the same whatever the order of the keys and of the names in their lists. Without filters, or with only the defaults (`"exclude_system_tables": True`, empty exclude lists, include lists set to `None`), the directory is the one 0.2.4 used, so that index is kept and nothing is embedded again. Filters are told apart by what they say, not by the tables they keep: `"include_schemas": ["public"]` gets its own index, and its embedding cost, even when `public` is the only schema. An index that 0.2.4 built with filters is under that same name: the next connect with those filters builds its own index once, which embeds the kept tables and their columns again (a cost with OpenAI embeddings), a connect without filters keeps using it as 0.2.4 did, though it holds only the tables those filters kept, and `nlp2sql cache clear --embeddings --database-url ...` removes both. `nlp2sql cache info` and `nlp2sql cache clear` with `--database-url` now include the indexes built with filters. The record of the last refresh of the tables stays next to the index without filters, where `connect()` looks for it, so a new index does not make nlp2sql read the tables again. The few-shot example index does not depend on the filters and keeps its name. The repositories' table cache, keyed by the database URL, did not leak excluded tables and does not change: it holds every table of the schema, and the filters are applied each time it is read. A `CachePort` given to `QueryGenerationService` gets a digest of the filters at the end of its keys for the schema context, the relevant tables and the generated answers (`query:...`), so services with different filters that share one no longer read each other's entries: a service with `include_tables` was given the cached answer of a service without filters to the same question, with the excluded tables in its `metadata["relevant_tables"]` and maybe in its SQL. Without filters those keys do not change. The keys of the embedding search (`schema_search:...`) now end with a digest of the tables searched, with or without filters. ([#162](https://github.com/luiscarbonel1991/nlp2sql/issues/162))
- **With `--repair`, SQL that timed out is not run again, and the timeouts of a question are repaired once (behavior change); the timeout's error names the limit.** A statement timeout was classified as a retryable `timeout`, so with `--repair` (or `ask(repair=True)`) the default policy allowed `NLP2SQL_RETRY_ATTEMPTS` (3) repairs, and nothing compared the repaired SQL with the SQL that had timed out. In an offline test of 0.2.4 against PostgreSQL 16, a stand-in provider that answered the same slow self-join to every request made `nlp2sql query --repair` run it four times on a 30-million-row table, 30.03 s each, 120.9 s in all, plus three extra generation calls. Now SQL with the tokens of a query that timed out for the same question, comments, whitespace and trailing semicolons aside, is not run again: the result is not valid, its error is the timeout's followed by `The repaired SQL is the same, so it was not run again.`, and `metadata["execution_validation"]["decision"]` is `same_sql_as_timeout`. Keywords and unquoted names are compared without the case of the letters A to Z, the letters PostgreSQL folds in them, so `select` after `SELECT` is the same SQL; string literals, quoted names and numbers count as written, so `'Open'` after `'open'` runs. On MySQL and MariaDB, whose table names keep their case on Linux by default (`lower_case_table_names=0`), `FROM Orders` after `FROM orders` is taken for the same SQL too, and not run, though it names another table. And `DefaultRepairPolicy` repairs the timeouts of a question once: a query that times out after an earlier timeout was repaired is not sent back to the model (decision `timeout_repair_limit_reached`), so one question keeps the database busy for at most two timeouts, and its timeouts cost at most one more generation call. Other errors keep their `NLP2SQL_RETRY_ATTEMPTS` repairs, also after a timeout. The policy reads how many timeouts were repaired from `error.metadata["timeouts_repaired"]`, which `QueryGenerationService` adds before it asks the policy; the signatures of `RepairPolicyPort` and `ErrorClassifierPort` do not change. The hints sent with the repair of a timeout now also say that the same SQL will not be run again. The error said only `Query execution failed: canceling statement due to statement timeout`. Now the PostgreSQL and MySQL repositories put the limit and how to change it before the server's words: `Query execution failed: cancelled after 30 s (statement timeout): canceling statement due to statement timeout. The Python API sets the limit with timeout_seconds; the CLI and the MCP server have no option for it.` `ask()`, `generate_sql()` and the repositories' `execute_query()` take `timeout_seconds`; `nlp2sql query` and the MCP tools `run_sql` and `ask_database` always use 30 s, and the error does not send their users to an option. When MySQL does not stop a query at its limit and the client stops waiting 5 s later, the error says `stopped waiting after 35 s, because the server did not stop the query at the 30 s statement timeout`. Redshift does not say `statement timeout`: when its statement_timeout stops a query it says `Query (150) canceled on user's request`, as in AWS's documentation of statement_timeout, the words of a cancel by another user too, so its timeouts were a generic `execution_error`, repaired three times with the same SQL. And a PostgreSQL server whose `lc_messages` is not English says `statement timeout` in its own language. Now the PostgreSQL and Redshift repositories also take a cancel (SQLSTATE 57014, or Redshift's words) that came at or after the limit for the timeout, since the server would have stopped the query at the limit first: its error names the limit, and it is a `timeout`. A cancel before the limit keeps its error. This was not checked against a Redshift cluster. MySQL's `maximum statement execution time exceeded`, MariaDB's `max_statement_time exceeded` and PyMySQL's `Lost connection to MySQL server during query (timed out)` were a `timeout` only with the error numbers 3024 and 1969 on the database type MySQL; without the number, as from a `QueryExecutionPort` of your own or for the client's own timeout, they were a generic `execution_error`. Their text now makes them a `timeout` on any database type. And the repositories' own words for a timeout are read before the words of other errors: when the limit stops a PostgreSQL query inside a function, the server adds a line such as `CONTEXT:  SQL function "_pg_truetypmod" statement 1`, which holds `function` and, for a PL/pgSQL function, quotes a statement, so the timeout was a `function_not_supported` error, repaired up to three times with the same SQL. A cross join of `information_schema.columns`, whose columns call such functions, got that line in about three timeouts in four on PostgreSQL 16. Checked with a 1 s limit on PostgreSQL 16, MySQL 8.4 and MariaDB 11.4. `nlp2sql query` still exits with 0 for such a question ([#137](https://github.com/luiscarbonel1991/nlp2sql/issues/137)). ([#161](https://github.com/luiscarbonel1991/nlp2sql/issues/161))
- **A LIMIT anywhere in the SQL no longer turns off the row cap, and a result that was cut says so (behavior change).** The PostgreSQL, MySQL and Redshift repositories added no row cap to SQL whose code had the word `LIMIT` anywhere: in a CTE or a subquery, `LIMIT ALL`, or a LIMIT larger than the cap. Every row was then read into memory: on a table of 30 million rows, `run_sql` with `LIMIT 3000000` took 32.6 s, used 5.0 GB of memory and returned 688 MB of JSON, and `ask(validate=True)` used 4.8 GB. Now the repositories read at most the cap and one more row, whatever the SQL says, and return the cap. nlp2sql adds `LIMIT <cap + 1>` when the outer query, outside every parenthesis, has no `LIMIT`, `FETCH` or `OFFSET`, so the database itself stops early and an `ORDER BY` becomes a top-N sort. When it cannot add one, PostgreSQL reads the result through a server-side cursor (with two exceptions, below), which PostgreSQL does not run in parallel, and MySQL and MariaDB through an unbuffered one, so the rest of the result is never read: in the integration tests, 1,000 rows of a 100-million-row `LIMIT ALL` query come back in under 5 s on PostgreSQL 16, and 1,000 rows of a 312.5-million-row cross join on MySQL 8.4 and MariaDB 11.4, whose query is gone from the process list a second later. On MySQL and MariaDB such a cut closes the connection, which the server counts in `Aborted_clients` (MariaDB also logs an "Aborted connection" warning). PostgreSQL reads two kinds of SQL that get no LIMIT through a client cursor instead: `EXPLAIN`, and SQL whose own outer `LIMIT` or `FETCH FIRST` is a whole number at or below the cap, such as the `LIMIT 10` of "top 10", since that LIMIT already bounds the result. Such a query keeps its parallel plans: on a 30-million-row table, `ORDER BY amount LIMIT 1001` took 0.92 s on a client cursor and 2.09 s on a server-side one, and a `GROUP BY` 1.31 s and 3.37 s. `LIMIT ALL`, a LIMIT above the cap, and a count that is not written as a whole number, such as a parameter or an expression, still go through the server-side cursor, and so does `FETCH ... WITH TIES`, which can return more rows than its count. Redshift never reads through a server-side cursor, which could not be tested on a cluster: there, SQL that cannot get the LIMIT is still read whole and cut afterwards. A LIMIT that the SQL already has, such as the one of "top 10", is kept: the cap only cuts. `SELECT ... FETCH FIRST n ROWS ONLY` no longer gets a second limit, which PostgreSQL refused as a syntax error, nor do MariaDB's `PROCEDURE ANALYSE()` and Redshift's `SELECT TOP`, which failed the same way; `EXPLAIN` no longer gets a `LIMIT` that changed the plan it showed. A cut result now says so: `QueryResult.truncated` and `QueryResult.row_limit`; `truncated` and `row_limit` in the MCP tools and in the dict of `execute_query()`; and, in `nlp2sql query --validate`, which prints no rows, `[INFO] Read 1,000 rows: the result was cut at --max-rows 1000, the default (the SQL has no LIMIT). Use --max-rows all for every row.` When nlp2sql added the LIMIT, the SQL it ran is in `metadata["execution_validation"]["result"]["executed_sql"]`, in `executed_sql` of the MCP tools, where `ask_database` returned its SQL without the `LIMIT` it ran with, and on a line of the CLI; `QueryResult.sql` stays the SQL the model wrote. A failed execution carries that SQL too, since the database's error can quote the LIMIT: in `metadata["execution_validation"]["executed_sql"]` and `validation["executed_sql"]`, in the MCP tools' error, and in `details["executed_sql"]` of the repositories' `SchemaException`. ([#160](https://github.com/luiscarbonel1991/nlp2sql/issues/160))
- **Queries that take shared row locks are refused, as `FOR UPDATE` was (behavior change).** `is_safe_query()` refused `SELECT ... FOR UPDATE` and `FOR NO KEY UPDATE` through the word `UPDATE`, but let `FOR SHARE`, `FOR KEY SHARE` and `LOCK IN SHARE MODE` through. On MySQL and MariaDB they got the row cap's `LIMIT` after the lock, a syntax error; with no LIMIT appended after a lock they would now run, and the read-only sessions of MySQL and MariaDB allow shared locks, which a tool that only reads must not hold. Now they are refused before anything runs, in every mode. With `repair=True` the refusal is still sent back to the model, which can write the query without the lock. ([#160](https://github.com/luiscarbonel1991/nlp2sql/issues/160))
- **`explain()` and the MCP tool `explain_sql` are not sent the read-only rule of the prompt.** The rule that now ends the system prompt of the OpenAI, Anthropic and Gemini adapters, which says that nlp2sql only runs read-only queries and asks for an empty `sql` when the question asks to change data, reached `explain()` and `explain_sql` too: both send `Explain this SQL query: <sql>` through the same call as a question. The explanations still explained the SQL, but in live runs of `explain_sql` with the rule, two per provider with the default models, `gemini-3.8-flash` described `DELETE FROM orders WHERE status = 'cancelled'` as a query that "uses EXPLAIN to inspect the execution plan" for that delete, `gpt-5.6-luna` and `claude-sonnet-5` added that nlp2sql only runs read-only queries so the DELETE cannot be executed, and `claude-sonnet-5` began its explanation of a SELECT with "This is a request to explain an existing query, not to execute a new one". In the runs of the build without the rule, whose explain prompt is that of 0.2.4, none of these sentences came back. Now `explain()` is sent the system prompt it was sent in 0.2.4, the one of a question without the rule, and the same user prompt, so an explanation describes the SQL it is given, a write too, instead of saying that nlp2sql will not run it; whether nlp2sql runs a statement is decided by its read-only check, as before. Every question keeps the rule, its column retry and repairs too, in `ask()`, `nlp2sql query`, `nlp2sql benchmark`, the MCP tool `ask_database` and `nlp2sql providers test`. `explain()` sends 144 fewer tokens than with the rule, counted with `o200k_base` as in the entry on the rule. `AIProviderPort` and the fields of `QueryContext` do not change: `explain()` marks its `QueryContext` with `metadata["_explain_sql"] = True`, which the three built-in adapters read, and a provider written outside nlp2sql gets the same `QueryContext` and builds its own prompt. ([#158](https://github.com/luiscarbonel1991/nlp2sql/issues/158))

## [0.2.4] - 2026-12-12

### Added

- **`SchemaNotFoundException`**, exported from `nlp2sql` and `nlp2sql.exceptions`, for a schema that does not exist; its message names the schemas that do. It is a `SchemaException`, and also a `QueryGenerationException`. ([#131](https://github.com/luiscarbonel1991/nlp2sql/issues/131))

### Changed

- **`connect()` and `nlp2sql query` now fail on a schema with no tables**, and on `schema_filters` that leave no table, with `SchemaException`: there is nothing to ask about, and 0.2.3 asked the model anyway. It ships in a patch release because that is the bug of [#131](https://github.com/luiscarbonel1991/nlp2sql/issues/131) for a schema that exists: the model got a prompt with no tables and answered from nothing, at the cost of a provider call. `create_and_initialize_service()`, `generate_sql_from_db()` and the MCP tools `ask_database` and `explain_sql` fail the same way; `nlp2sql benchmark` reports the error for each provider and exits 0, as it does for any provider that fails. `nlp2sql inspect` still lists such a schema, as empty, with a warning on stderr and exit code 0, the MCP tool `explore_schema` returns no tables, and `get_tables()` returns an empty list. A database that cannot be reached still raises `QueryGenerationException` ("Service initialization failed: ..."), as before. An empty table list is no longer cached, so a table added to an empty schema is seen on the next run; an empty list cached by 0.2.3 or earlier is ignored. ([#131](https://github.com/luiscarbonel1991/nlp2sql/issues/131))

### Fixed

- **`nlp2sql query` asks for 2000 tokens by default instead of 1000, and follows `NLP2SQL_MAX_TOKENS` and `NLP2SQL_TEMPERATURE` (behavior change).** `--max-tokens` defaulted to 1000 and `--temperature` to 0.1, and the command gave both with every question, so the two variables, which `ask()`, the MCP tool `ask_database` and `nlp2sql benchmark` follow, did not change it. Gemini counts its thinking tokens against that budget: in three runs of 33 questions with `gemini-3.8-flash`, 7 of the 99 answers were cut at 1000 tokens and the command exited 1. In three runs at 2000, none of the 99 was cut, and the tokens spent per question stayed about the same. Now `query` without the options takes `NLP2SQL_MAX_TOKENS` (2000 by default) and `NLP2SQL_TEMPERATURE` (0.1 by default), and an option that is given still wins. `--max-tokens 1000` keeps the old budget and `--temperature 0.1` the old temperature. The default temperature stays 0.1, and `NLP2SQL_TEMPERATURE` now changes it for the models that are sent one: OpenAI's older models (`gpt-4`, `gpt-4o`, `gpt-4.1`, `gpt-3.5`, `chatgpt-4o`) and open models behind `--base-url`. Anthropic, Gemini and OpenAI's reasoning models, among them the default `gpt-5.6-luna`, are never sent a temperature. `nlp2sql --verbose query` now prints the two values resolved for the question and where each came from (the option, the variable or the default); before, it printed the two options, 1000 and 0.1 when they were not given. The temperature is printed for every model, also for those that are never sent one. ([#125](https://github.com/luiscarbonel1991/nlp2sql/issues/125))
- **The `--model` help of `nlp2sql query` names the default models.** It named `gpt-5.6-terra` and `gemini-3.6-flash`, which are not the defaults; the help now reads them from `ProviderConfig.DEFAULT_MODELS` (`gpt-5.6-luna`, `claude-sonnet-5` and `gemini-3.8-flash`). ([#125](https://github.com/luiscarbonel1991/nlp2sql/issues/125))
- **`nlp2sql setup` no longer asks for the database password, and never prints one.** It asked for the password with hidden input, then printed it in clear text after `Connection string:` and in the suggested `export DATABASE_URL=...` line, where it stayed on the screen and in the terminal's scrollback. Setup did nothing else with the password. It now prints the URL with `<password>` in its place, for example `postgresql://analyst:<password>@localhost:5432/shop`, and lists the characters to percent-encode in the password: `@` `/` `?` `#` `%` `[` `]` `'`. Put your password in the export line yourself, and drop the password line from answers you pipe to setup. The export line is now in single quotes, so the shell keeps a `$`, `!` or `` ` `` in the password as typed: in double quotes, `Summer$2024` became `Summer024` in bash and `Summer` in zsh. The user name is percent-encoded in the printed URL: it was inserted as typed, so a user name with `:`, `/`, `?`, `#`, `[` or `]`, such as the federated Redshift user `IAM:alice`, was read back wrong or made the URL unreadable. ([#130](https://github.com/luiscarbonel1991/nlp2sql/issues/130))
- **The Redshift adapter decodes a percent-encoded user name and password (behavior change).** It sent the password `p%40ss` as written instead of `p@ss`, so a Redshift URL encoded the way PostgreSQL and MySQL URLs are, and the way setup and the MCP server documentation say, failed to sign in. A `%` followed by two hexadecimal digits in a Redshift user name or password is now decoded, so write a `%` as `%25`. A user name or password without such a `%` is read as before. ([#130](https://github.com/luiscarbonel1991/nlp2sql/issues/130))
- **A schema that does not exist is reported, with the schemas that do.** `nlp2sql query --schema nope` sent the model a prompt with no tables and printed whatever SQL came back, with exit code 0; `nlp2sql inspect --schema nope` printed `Total tables: 0`; and `connect(url, schema="nope")` returned a client whose `ask()` called the provider. The empty table list was also cached on disk. Now a schema that does not exist raises `SchemaNotFoundException`, new in this release, whose message names the schemas that do: `Schema 'nope' does not exist in database 'shop'. Available schemas: public, sales`. It is a `SchemaException`, and also a `QueryGenerationException`, the exception `connect()` raised in 0.2.3 for a MySQL URL whose database does not exist, so code that catches either keeps working. `connect()`, `create_and_initialize_service()`, `nlp2sql query` and the MCP tools `ask_database` and `explain_sql` read the schema's tables before the AI provider is called, and with the built-in PostgreSQL and MySQL adapters before anything is embedded, indexed or cached; on Redshift, or with a repository class registered with `RepositoryFactory.register()`, `connect(examples=...)` embeds the examples first, as in 0.2.3, and so does `nlp2sql query --examples-file` or `--examples-json` on Redshift. A configuration error, such as a database URL that cannot be read, a missing API key or an embedding provider that cannot be created, is still raised as in 0.2.3, before the database is reached. Elsewhere the schema is checked where the tables are read: `nlp2sql inspect` (every format, exit code 1), the MCP tool `explore_schema` when it lists the tables (without `table` or `search`) and the PostgreSQL repository's `get_tables()` report it. The repository's `initialize()` does not check it, so on a PostgreSQL database without `public`, the default schema, `nlp2sql validate`, `create_repository()`, `RepositoryFactory.create_and_initialize()` and the MCP tool `run_sql` with SQL that names its schema work as in 0.2.3. In MySQL and MariaDB a schema is a database that every connection opens, so a missing one fails on connecting, as before, with the databases the user can see in the message instead of the server's error. Redshift is not checked for existence, because a datashare schema need not be listed in `pg_namespace`: there the message says the schema has no tables or does not exist. `connect()` and `nlp2sql query` open the connections they opened in 0.2.3 (when the table list is due to be read again, after `NLP2SQL_SCHEMA_REFRESH_HOURS` or `NLP2SQL_SCHEMA_CACHE_TTL_HOURS`, `connect()` reads it at once instead of at the first question); with few-shot examples, the built-in PostgreSQL and MySQL adapters read the tables on a short-lived repository before the examples are embedded, which takes one more connection. ([#131](https://github.com/luiscarbonel1991/nlp2sql/issues/131))
- **An Anthropic answer that starts with a thinking block is read.** The Anthropic adapter took the answer from the first block of the response, `content[0].text`. `claude-sonnet-5`, the default Anthropic model since 0.2.0rc15, decides on each request whether to think when the request has no `thinking` field, and when it does, the response starts with a `thinking` block, which has no text. The question then failed with `SQL generation failed: Failed to parse response: 'ThinkingBlock' object has no attribute 'text'` and was not asked again. In two runs of the same 33 questions on 2026-12-12, one with 0.2.3 and one with this release before the fix, 9 and 8 questions failed this way, mostly the hardest ones; which ones fail changes from run to run, and every answer that came back was correct. `ask()`, `explain()`, `nlp2sql query` and the MCP tools `ask_database` and `explain_sql` failed this way, and so can `nlp2sql benchmark` and `nlp2sql providers test`. `validate()`, and the LLM validation of `--llm-validation` and `NLP2SQL_LLM_VALIDATION`, reported correct SQL as not valid, with `LLM validation unavailable: 'ThinkingBlock' object has no attribute 'text'`. Now generation and validation read the text of every `text` block, joined in order, as the SDK's `get_final_text()` does, and skip `thinking`, `redacted_thinking` and any other block. A response with no text, such as one with only a `thinking` block, is a format error that names the stop reason and the block types, `Response has no text (stop_reason=end_turn, block types: thinking)`: generation asks for it again once, like any malformed answer, and validation reports it. Validation now also reports an answer cut at `max_tokens`, a refusal and an empty response with the messages generation uses, and counts the tokens of an answer it cannot read. The request is unchanged: no `thinking` field, the same model and the same `max_tokens`. Thinking tokens count against `max_tokens` and are part of the tokens reported for the question, so an answer that thinks past the limit fails with `Response truncated at max_tokens` and is not asked again. With the fix, a third run of the same 33 questions had no error: the 10 questions that had failed in either run were answered, every graded question got the right rows (23 of 28 exactly, 4 with extra columns, 1 in another order), and no answer was cut at the default 2000 tokens; `validate()` and `explain()`, which send 1000, answered one of the hardest queries without a cut. ([#135](https://github.com/luiscarbonel1991/nlp2sql/issues/135))

## [0.2.3] - 2026-12-07

### Fixed

- **A table the question does not name is no longer left out of the prompt when the schema fits.** The schema sent to the model held only the tables whose relevance score passed a threshold, whether or not the others fit. On a database with eight tables, "What was the total revenue from completed orders?" reached the model with the table `orders` alone: the amounts are in `order_items`, which shares no word with the question, and the answer was `NULL AS revenue`. With the default install there are no embeddings, so the score comes from shared words only. Now a schema that fits in `NLP2SQL_MAX_SCHEMA_TOKENS` (8000 by default) is sent whole, with the relevant tables first. A schema that does not fit is cut as before. A prompt for a small or medium schema carries more schema tokens than in 0.2.2; lower `NLP2SQL_MAX_SCHEMA_TOKENS` to send less. ([#120](https://github.com/luiscarbonel1991/nlp2sql/issues/120))

## [0.2.2] - 2026-12-05

### Fixed

- **What `uvx` does without `--python` is described for a current uv too.** The READMEs and the 0.2.1 entry below said that the command without `--python` fails when uv's default Python is older than 3.11. That is what uv 0.7.12 does. uv 0.13.12 does not fail: it runs `0.2.0rc23`, the last release that supports Python 3.10, without a warning. The documented command, with `--python ">=3.11"`, runs the current release with both. `mcp_server/README.md` now also says which Python uv downloads when the machine has none that nlp2sql supports. Only the documentation changes; the 0.2.1 entry is corrected in place.

## [0.2.1] - 2026-12-03

### Fixed

- **The `uvx` configuration of the MCP server names the Python it needs.** The documented command is now `uvx --python ">=3.11" --from "nlp2sql[mcp]" nlp2sql-mcp`. Without `--python`, `uvx` resolves the package for uv's default Python, and since 0.2.0 requires Python 3.11 it does not run the current release when that Python is older: uv 0.7.12 fails with "No solution found", and uv 0.13.12 runs `0.2.0rc23`. `uv pip install nlp2sql` in a Python 3.10 environment follows the same split: uv 0.7.12 fails unless it is given `--prerelease=allow`, and uv 0.13.12 installs `0.2.0rc23` the way pip does. Only the documentation changes.

## [0.2.0] - 2026-12-03

The first stable release. Every version before it was a release candidate (`0.2.0rc1` to `0.2.0rc23`), and their sections below hold the detail. What 0.2.0 is, in short:

- **One entry point.** `await nlp2sql.connect(url, provider=...)` returns a client, and `await nlp.ask(question)` returns a `QueryResult` with the SQL, its validation and, when asked for, the rows.
- **Four databases:** PostgreSQL, Redshift, MySQL and MariaDB. The SQL is written in the dialect of each.
- **Three providers:** OpenAI, Anthropic and Gemini, and local or self-hosted models through servers that speak OpenAI's API, such as Ollama and vLLM.
- **Read-only execution.** A query is checked before it runs, and it runs in a read-only transaction with a timeout.
- **Few-shot examples, semantic context and a repair loop** to raise accuracy on a real schema.
- **A CLI and an MCP server** in the same package: `nlp2sql` and `nlp2sql-mcp`.

Since `0.2.0rc23`:

### Added

- **A statement of the public API.** [Public API and Versioning](docs/API.md#public-api-and-versioning) says which names semantic versioning covers from this release on, which are supported with a weaker promise, and which are internal. The package is classified as `Production/Stable`.
- **Every port imports from `nlp2sql.ports` and from `nlp2sql`.** Seven ports, `QueryExecutionPort` and `SemanticValidatorPort` among them, imported only from `nlp2sql` or from their own module, and three (`CachePort`, `QueryOptimizerPort`, `SchemaStrategyPort`) only from `nlp2sql.ports`. Both paths now hold the thirteen, and every import that worked keeps working.

### Removed

- **Python 3.10 (behavior change).** nlp2sql now requires Python 3.11 or later. Python 3.10 reached end of life in October 2026, and a dependency of the `embeddings-local` extra can no longer be patched on it: `filelock` fixed two advisories ([GHSA-69hj-f68j-2879](https://github.com/advisories/GHSA-69hj-f68j-2879) and [GHSA-8mx5-7m5m-r77g](https://github.com/advisories/GHSA-8mx5-7m5m-r77g)) in releases that need Python 3.11. On Python 3.10, `pip install nlp2sql` keeps installing 0.2.0rc23, the last release that supports it. CI runs the unit tests on 3.11, 3.12, 3.13 and 3.14.
- **`QuerySafetyPort` (behavior change).** `from nlp2sql import QuerySafetyPort` no longer works. The port was exported and listed in the architecture document, but no adapter implemented it and no service received one, so a class written against it never ran. Nothing changes in how a query is checked: the read-only check is `is_safe_query()` in `core/sql_safety.py`, called by the service and again by every built-in repository before a query runs. To add rules of your own, pass a `QueryExecutionPort` or a `SemanticValidatorPort` to `connect()`: [Architecture](docs/ARCHITECTURE.md#ports) says how. A test now fails when a port has no user, or when a document names a port that does not exist.

## [0.2.0rc23] - 2026-12-03

### Added

- **Python 3.13 and 3.14.** Both are declared in the package metadata and the unit tests run on them in CI, next to 3.10 and 3.12.

- **The MCP server installs with the package.** `pip install 'nlp2sql[mcp]'` brings the server and the MCP SDK it needs, and the new `nlp2sql-mcp` command starts it (`python -m nlp2sql.mcp_server` does the same). An MCP configuration no longer needs a clone of the repository:

  ```json
  { "command": "uvx", "args": ["--from", "nlp2sql[mcp]", "nlp2sql-mcp"] }
  ```

  Without the extra, the command says what to install instead of failing on an import.

### Changed

- The MCP server moved from `mcp_server/` at the root of the repository to `nlp2sql.mcp_server` inside the package, and takes the version of the package. `mcp_server/pyproject.toml` is gone, which leaves fewer copies of the version to bump.

### Deprecated

- **Starting the MCP server with `python /path/to/nlp2sql/mcp_server/server.py`.** The file is now a launcher for the server of the package, so existing configurations keep working. It will be removed in a later release: use the `nlp2sql-mcp` command.

### Removed

- **Nine dependencies that no module imported.** `pip install nlp2sql` no longer installs `sqlalchemy`, `sqlalchemy-redshift`, `psycopg`, `greenlet`, `pandas`, `boto3`, `redis` or `azure-identity`, and no longer declares `httpx`, which the provider SDKs bring anyway. nlp2sql works the same without them. If your project imports one of them and relied on nlp2sql to install it, add it to your own dependencies.
- **Settings that did nothing.** `Settings` declared fifteen fields that no code read, so setting their environment variables changed nothing: `NLP2SQL_CACHE_ENABLED`, `NLP2SQL_CACHE_TTL`, `REDIS_URL`, `NLP2SQL_EMBEDDING_PROVIDER`, `NLP2SQL_EMBEDDING_CACHE`, `NLP2SQL_DEFAULT_DB_TYPE`, `NLP2SQL_DB_POOL_SIZE`, `NLP2SQL_DB_MAX_OVERFLOW`, `NLP2SQL_RETRY_DELAY`, `NLP2SQL_RATE_LIMIT_ENABLED`, `NLP2SQL_RATE_LIMIT_RPM`, `NLP2SQL_DEBUG`, and the fields `database_url`, `app_name` and `version`. They are gone. A `.env` file or an environment that still sets one of them keeps working: unknown variables are ignored. Code that read `settings.version` should read `nlp2sql.__version__`; the CLI still reads `DATABASE_URL` for `nlp2sql validate` and `nlp2sql config`. The version now has three copies to bump: `pyproject.toml`, `src/nlp2sql/__init__.py` and `uv.lock`.

### Fixed

- **`ProviderConfig(max_tokens=..., temperature=...)` was ignored by `ask()`.** The adapter stored both values and the request never carried them: a question asked without its own `max_tokens` and `temperature` took them from `NLP2SQL_MAX_TOKENS` (2000) and `NLP2SQL_TEMPERATURE` (0.1), with OpenAI, Anthropic and Gemini alike. So `connect(provider=ProviderConfig(provider="openai", max_tokens=4000))` still asked for 2000 tokens. The CLI was not affected, because it gives both values with each question. The order is now: the value given for the question (`generate_sql(max_tokens=...)`), then the one of `ProviderConfig` or of the adapter's constructor, then the environment variable. If you set these fields and saw no effect, they take effect with this release: a `max_tokens` above 2000 allows longer answers, and a `temperature` reaches the models that take one (OpenAI's sampling models and OpenAI-compatible servers).

  `AIProviderPort` gains two properties for this, `default_max_tokens` and `default_temperature`. They are not abstract and return None, so a provider of your own needs no change: it keeps getting the values of the environment variables.

- **The project page on PyPI.** The Documentation link pointed to a Read the Docs site that does not exist; it now opens the `docs/` folder on GitHub, next to new Changelog and Source links. The links inside the README are absolute, so they open from PyPI too. The package summary and keywords describe what the library does today, with MySQL and MariaDB.
- **Documentation that did not match the code.** A review of every document against the package found these, now corrected:
  - The README install block listed extras that install nothing (`anthropic`, `gemini`, `all-providers`, `embeddings-openai`) and unquoted lines that fail in zsh. It now says that PostgreSQL and Redshift need no extra, and lists `mysql`, `mcp`, `embeddings-local` and `pgvector`.
  - Code samples passed `api_key="sk-..."` right after telling the reader to export the key, so a copied sample sent that text as the key. They now leave `api_key` out: the provider reads the key from the environment.
  - `docs/CONFIGURATION.md` listed `NLP2SQL_EMBEDDING_PROVIDER`, `NLP2SQL_CACHE_ENABLED` and `NLP2SQL_ENV`, which no code reads, and did not list `NLP2SQL_SCHEMA_REFRESH_HOURS`, which is read. It now says how the embedding provider is chosen.
  - Commands named `examples/ecommerce_examples.json` and `examples/ecommerce_semantic_context.json`, which were not in the repository. Both are now, with `examples/benchmark_questions.txt`.
  - The development steps installed no extras and started one database, so the MySQL, MariaDB and pgvector tests were skipped without notice.
  - `docs/CONFIGURATION.md` did not list seven variables that are read: `NLP2SQL_TEMPERATURE`, `NLP2SQL_MAX_TOKENS`, `NLP2SQL_MAX_EXAMPLES`, `NLP2SQL_MAX_PROMPT_EXAMPLES`, `NLP2SQL_RETRY_ATTEMPTS`, `NLP2SQL_OPENAI_EMBEDDING_MODEL` and `NLP2SQL_SCHEMA_CACHE_ENABLED`.
  - `CONTRIBUTING.md` asked for a clean `ruff check .` and `mypy src/`, which `main` does not pass and CI does not run, and pointed to GitHub Discussions, which is not enabled. `docker/README.md` used the `docker-compose` command of Compose v1.

## [0.2.0rc22] - 2026-11-20

### Added

- **MySQL and MariaDB.** `connect("mysql://user:password@host:3306/database")` works, and so do `mysql+pymysql://` and `mariadb://` URLs. The CLI and the MCP server accept them too. Install the driver with `pip install 'nlp2sql[mysql]'`. Tested against MySQL 8.4 and MariaDB 11.4.
  - A schema is a database: nlp2sql reads the database of the URL. A `schema` other than the default names another database of the same server.
  - Tables, columns, keys, indexes and comments come from `information_schema`, in four queries whatever the number of tables. `row_count` is the storage engine's estimate. Views are not listed, as with PostgreSQL.
  - Every connection is read-only for its whole session (`SET SESSION TRANSACTION READ ONLY`), and it runs one statement per query: the driver does not ask the server for multiple statements.
  - The statement timeout is `max_execution_time` on MySQL and `max_statement_time` on MariaDB. MySQL's does not interrupt every statement, so the client also stops waiting 5 seconds after it.
  - Only these URL parameters are accepted: `charset`, `connect_timeout`, `read_timeout`, `write_timeout`, `unix_socket`, `ssl_ca`, `ssl_cert`, `ssl_key`, `ssl_key_password`, `ssl_disabled`, `ssl_verify_cert` and `ssl_verify_identity`. Any other raises `ConfigurationException`: `local_infile`, `init_command` and `read_default_file` would let a URL read local files or run SQL on connect.
  - The prompt gives the model the rules that differ from PostgreSQL. Two PostgreSQL habits return a wrong answer on these servers instead of an error: `"name"` is a string, and `||` is logical OR.
  - `validate()` and `ask()` warn about PostgreSQL idioms that both servers refuse (`::`, `ILIKE`, `DATE_TRUNC`, `STRING_AGG`, `FULL OUTER JOIN`, `DISTINCT ON`, `NULLS LAST`, `FILTER (WHERE ...)`, `INTERVAL '1 month'`) and about `||`.
  - With `repair=True`, errors are classified by the server's error number, not by the words of the message.
  - The column check reads names in backticks.
  - `nlp2sql setup` offers `mysql` and `mariadb`. `nlp2sql inspect` and the MCP tool `explore_schema` show the database as the schema.
  - See [MySQL and MariaDB Support](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/MySQL.md).
- `is_safe_query()` and `apply_row_limit()` take `dialect=`, a `DatabaseType` or its name. With MySQL (or `"mariadb"`) the read-only check reads the query the way those servers do, which the PostgreSQL reading gets wrong:
  - `$a$ ... $a$` is not a string: MariaDB reads `$a$` as a name, so what is between is code;
  - `--` starts a comment only before whitespace (`5--1` is `5 - (-1)`), and `#` starts one;
  - `` `name` `` is a quoted name, and `"..."` can be a string with backslash escapes;
  - comments that the server runs are rejected: `/*! ... */`, `/*M! ... */` and optimizer hints `/*+ ... */`, which can change session settings such as the statement timeout;
  - `INTO OUTFILE`, `INTO DUMPFILE` and `NEXT VALUE FOR` are rejected, and so are calls to `sleep`, `benchmark`, `load_file`, the `get_lock` family and the replication wait functions;
  - `CHARACTER SET` in a `CAST` is allowed.
- `validate_sql()` and the validation inside `ask()` pass the database type to the check. Nothing changes for PostgreSQL and Redshift.

### Fixed

- **With `repair=True`, a write that the database refused was sent back to the model as a missing table.** The message "cannot execute CREATE TABLE in a read-only transaction" names a table. It is now the `read_only` error category, which is not retried.
- **`connect()` chose PostgreSQL for every URL that did not mention Redshift.** `connect("mysql://...")` tried to connect with the PostgreSQL driver. `connect()` now reads the database type from the URL scheme, the same way as the CLI and the MCP server, and a URL of a database without an adapter raises `NotImplementedError`.
- `create_query_service()`, `create_and_initialize_service()` and `generate_sql_from_db()` detect the database type from the URL when `database_type` is not given. It defaulted to PostgreSQL, so a `redshift://` URL got the PostgreSQL repository.
- A `postgresql://` or `postgres://` URL whose host names Redshift is Redshift in the CLI and the MCP server too, as it already was in `connect()`. Only the host counts: "redshift" in the user, the password or the database name no longer changes the type.
- The Redshift adapter reads `postgres://` URLs. It took the user and the password from the wrong places.
- The CLI accepts a URL scheme in any case (`POSTGRESQL://`), as the library does.
- The MCP server no longer repeats a connection URL it rejects in its error message.

### Changed

- `mysql+pymysql://` and `mariadb://` URLs are recognized as MySQL.
- The CLI and the MCP server accept the URL schemes of every database type that has a repository, including one registered with `RepositoryFactory.register()`. The CLI no longer accepts `sqlite://` URLs, which failed later with "not supported".
- The `mysql` extra installs `pymysql[rsa]`: PyMySQL and `cryptography`, which MySQL 8 sign-in needs on a connection without TLS. It also installed `mysql-connector-python`, which nothing uses.

### Removed

- The `oracle` and `mssql` extras. They installed drivers for databases that have no adapter.

### Security

- **The MCP server no longer returns a connection URL with its password.** A tool result goes to the model and stays in the client's history.
  - `explore_schema()` repeated its `database` argument in the answer and in the context of an error. A URL is now shown with `***` as the password.
  - Text that is not a URL came back whole in "Invalid database: '...'", from every tool. A URL typed without `scheme://` is such a text.
  - An error that quotes the URL is masked too, also when the caller passed an alias and never saw the URL.
- **A connection URL that cannot be read is refused without repeating any of it.** With a `/`, `?` or `#` in the password that was not URL-encoded, `PostgreSQLRepository` raised urllib's "Port could not be cast to integer value as '...'", and the quoted text was the start of the password. Through the MCP server it reached a caller that knew only the alias. PostgreSQL and MySQL URLs now raise `ConfigurationException` (PostgreSQL raised `ValueError`), and the message says to URL-encode those characters.
- **`mask_database_url()` hides passwords it showed.** A password with an unencoded `/`, `?` or `#` was printed whole, and so were the `sslpassword` and `ssl_key_password` parameters. The CLI prints connection URLs through this function.

## [0.2.0rc21] - 2026-11-17

### Added
- `OpenAIAdapter` takes `base_url`, or a ready-made `client`, to use another server that
  speaks the Chat Completions API, such as Ollama, vLLM or a gateway.
  - The OpenAI key of the environment is not sent to that server. Only an `api_key` passed
    together with `base_url` is, and a placeholder when there is none.
  - OpenAI model names keep their request parameters. Any other name is treated as an open
    model and is sent `temperature` and `max_tokens`, the parameters every compatible
    server implements. Pass `reasoning_effort` to say that it is a reasoning model.
  - `client` is the SDK's sync client (`openai.OpenAI`). An `AsyncOpenAI` client is rejected.
  - Token counts use an OpenAI tokenizer, so for other models they are an estimate.
- `ProviderConfig` takes `base_url`, so `connect()` and `create_ai_provider` reach those
  servers too: `ProviderConfig(provider="openai", base_url="http://localhost:11434/v1",
  model="llama3.2")`. It is only accepted for the `openai` provider.
- `connect(provider=...)` also takes a ready AI provider, such as `OpenAIAdapter(client=...)`
  or your own `AIProviderPort`. So does the `ai_provider` argument of
  `create_and_initialize_service`, `create_query_service` and `generate_sql_from_db`.
  - With `base_url` or a ready provider, `connect()` does not default to OpenAI embeddings,
    and the chat key is never sent to OpenAI. It uses local embeddings when
    `nlp2sql[embeddings-local]` is installed, and none otherwise.
- `nlp2sql query`, `nlp2sql providers test` and `nlp2sql benchmark` take `--base-url`, to use
  an OpenAI-compatible server from the CLI: `nlp2sql query ... --base-url
  http://localhost:11434/v1 --model llama3.2`.
  - No key is needed. Only `--api-key` is sent to that server, never `OPENAI_API_KEY`.
  - `providers test --base-url` checks that server with one request, and takes `--model` and
    `--api-key`.
  - `benchmark --base-url` measures that server, alone or next to `--providers`. Its results
    are under `openai-compatible`.
- The MCP server can use an OpenAI-compatible server. `NLP2SQL_LLM_BASE_URL` selects it,
  `NLP2SQL_LLM_MODEL` is the model to ask for and `NLP2SQL_LLM_API_KEY` its key, if it has
  one. `OPENAI_API_KEY` is not sent there. Before, the MCP server could not choose a model.
- Docs: [OpenAI-compatible endpoints](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/CONFIGURATION.md#openai-compatible-endpoints),
  with an Ollama example and how to set the context size of a local model.

### Changed
- **The Gemini adapter uses the `google-genai` SDK** (`google-genai>=1.51.0`) instead of
  `google-generativeai`, which Google has deprecated. The dependency is still part
  of the core install and of the `gemini` and `all-providers` extras. Installs no longer
  pull `grpcio`, `protobuf` or `google-api-core`. Pip installs `google-genai` 2.33 on
  Python 3.10 and 3.0 or later on Python 3.11 and up.
  - Requests go to the stable `v1` API version on every SDK release. The SDK's own default
    is `v1beta` up to 2.x and `v1` from 3.0.
  - The system prompt is sent as a system instruction, and the answer is requested as JSON
    (`response_mime_type="application/json"`).
  - The adapter still runs requests in a worker thread. The SDK's async client keeps
    connections bound to the event loop that opened them, so one adapter used from two
    `asyncio.run()` calls failed with "Event loop is closed".
- **The default Gemini model is `gemini-3.8-flash`**, with `thinking_level="low"`. Other
  models keep their own thinking default; `gemini-3.6-flash` and other models can still be
  pinned with `ProviderConfig(model=...)`.
- **Behavior change:** the Gemini adapter no longer sends `temperature` or `candidate_count`.
  Google deprecated `temperature` for Gemini 3.6 and later (ignored now, an error in future
  models), and `candidate_count` is unsupported since Gemini 3. A `temperature` passed to
  `GeminiAdapter` is kept and logged at INFO, like the Anthropic adapter does.
- The Gemini adapter estimates prompt tokens locally (about 4 characters per token), like the
  Anthropic adapter. It called the countTokens API before every question, a blocking network
  round trip inside `generate_query`.
- **Behavior change:** the LLM review of a query (`llm_validation=True`, or `validate()`)
  gives a result with the same keys for every provider: `is_valid`, `errors` and
  `warnings`. With the Anthropic and Gemini adapters the problems were listed under
  `issues`. They are now under `errors`, as with OpenAI and as `docs/API.md` says.
  `AIProviderPort.validate_query` documents this contract, and the service holds every
  provider's answer to it. A custom provider that answers with `issues` keeps working.

### Fixed
- `nlp2sql query` and `nlp2sql benchmark` no longer hand the chat key to the OpenAI embeddings
  of the few-shot examples when the chat provider is not OpenAI. With `--provider anthropic
  --embedding-provider openai` and examples, the Anthropic key was sent to OpenAI as its key.
  Those embeddings now use `OPENAI_API_KEY`.
- Gemini thinking tokens are counted. `tokens_used` now includes them, and the response
  metadata reports `thinking_tokens`. They are billed as output, but the old adapter counted
  only prompt and answer tokens.
- Network failures that httpx reports as `ConnectError`, `ReadError` or `RemoteProtocolError`
  are treated as transient and retried. Their class names do not contain "Connection", so
  they ended the question at once. The `google-genai` SDK raises them unwrapped.
- A Gemini prompt blocked by a safety filter raises `ProviderRequestError` that names the
  block reason, instead of "Gemini returned no response candidates".
- The OpenAI, OpenAI embedding and Anthropic adapters work when one adapter is used from
  more than one event loop, for example with one `asyncio.run()` per question. With
  `openai` 3.x and `anthropic` 2.x, the SDKs' async clients keep connections bound to the
  event loop that opened them. The OpenAI adapters failed every other call with "Event loop
  is closed". The Anthropic adapter lost one attempt and a retry delay on each new loop, and
  failed when the SDK's retries were off. The adapters now call the SDKs' sync clients in a
  worker thread, like the Gemini adapter. Cancelling a question no longer cancels its HTTP
  request, which runs to the end in the thread. Code that replaced `adapter.client` should
  pass an `openai.OpenAI` or `anthropic.Anthropic` client instead of the async one.
- An LLM review that could not be done is no longer reported as an approval. When the
  validation call of the Anthropic or Gemini adapter failed (a network error, a rate limit,
  an answer that was not JSON), the result said `is_valid: True`, `nlp2sql query` printed
  "SQL validation: Passed", and in `generate_only` mode the result was cached as valid.
  The result is now `is_valid: False`, with the reason in `errors` and in the new
  `validation["llm_validation_error"]`. The question keeps its SQL.
- A custom provider that raises from `validate_query` no longer fails the whole question,
  and `validate()` returns the result above instead of raising `ValidationException`.
- `result.validation["errors"]` no longer raises `KeyError` when the Anthropic or Gemini
  review is on.
- `nlp2sql query` prints the errors of an invalid query. It printed an empty list unless
  the Anthropic or Gemini review was on, because it read `issues`.
- An error or warning that the reviewing model writes as an object is reported by its text.
  `"warnings": [{"message": "no LIMIT"}]` came out as the text of a Python dict,
  `"{'message': 'no LIMIT'}"`. Small local models answer this way more often.
- The three provider adapters answer `validate_query` by the port's contract when they are
  called directly too. The Anthropic and Gemini adapters reported a failed call as valid,
  and treated a JSON answer without `is_valid` as valid. An answer that is not JSON, or has
  no boolean `is_valid`, is now a review that could not be done, and its tokens are still
  counted. `OpenAIAdapter` reports a failed call the same way: `llm_validation_error`, and
  "LLM validation unavailable: ..." in `errors` instead of "Validation failed: ...". The
  Anthropic and Gemini adapters no longer add default `suggestions` and `complexity` keys.
- The MCP server asks for `mcp<2`. It uses the 1.x API of the `mcp` SDK, and with 2.x, which
  `pip install nlp2sql mcp` installs today, it failed at import with "No module named
  'mcp.server.fastmcp'". The README installs `"mcp<2"` too.

## [0.2.0rc20] - 2026-11-08

### Security
- **The read-only check reads literals and comments the way PostgreSQL does.**
  `is_safe_query` removed string literals with a regex that knew only `'...'` and
  `"..."`. A query could hide another statement, or a prohibited function, inside a
  dollar-quoted (`$$...$$`) or `E'...'` literal, and the check passed it: `ask(validate=True)`,
  `execute_query()` and the MCP server's `run_sql` then ran it. The query is now split into
  tokens like PostgreSQL's lexer does, and the checks look only at its code. Affects every
  earlier release.
  - `SELECT ... INTO` is rejected (it creates a table).
  - Prohibited functions are found when quoted (`"pg_sleep"(1)`) or schema-qualified, and
    `query_to_xml`, `query_to_xml_and_xmlschema`, `query_to_xmlschema` and `ts_stat` are
    prohibited: they run SQL given as a string, which the check cannot see into.
  - Rejected because servers read them differently: a string literal whose end depends on
    whether `\` escapes the next character (`'it\'s'`, `'C:\'`; write quotes as `''`),
    nested `/* */` comments and Unicode-escaped identifiers (`U&"..."`). Unterminated
    literals, quoted names and comments are rejected too.
  - A leading comment (`-- top customers` before `SELECT`) is now allowed.
- `apply_row_limit` added `LIMIT` after a trailing `-- comment`, where it became part of the
  comment, and skipped it when `LIMIT` appeared inside a `$$...$$` literal or a comment. A
  query that ended with a comment returned every row instead of the limit.
- **Queries run in read-only transactions** on PostgreSQL and Redshift, so the database
  refuses a write that the check misses. Before, a write was undone only because the
  connection closed without a commit: a `COMMIT` inside the query kept what followed it,
  and `nextval()` moved a sequence for good. Every connection now asks for read-only
  transactions, and on PostgreSQL `default_transaction_read_only` is also set for the
  query's session, so a transaction started after a `COMMIT` is read-only too. `SECURITY.md`
  shows how to create a database user that can only read, which is still the strongest guard.

## [0.2.0rc19] - 2026-11-05

### Added
- `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1) and a pull request template.

### Changed
- **Requires Python 3.10 or later.** The package declared Python 3.9, which installed
  but failed on `import nlp2sql` (`TypeError` on `X | None` annotations), and CI tested
  only 3.12. CI now runs the unit tests on 3.10 and 3.12. Python 3.9 reached end of life
  in October 2025.

### Fixed
- The logo on the PyPI page was broken: the README used a relative path
  (`assets/nlp2sql-logo.png`) that PyPI cannot resolve. The README hero is now an SVG
  with an absolute `raw.githubusercontent.com` URL, with a dark variant on GitHub.
- `SECURITY.md` pointed reporters to a placeholder address. Reports now go through
  GitHub's private vulnerability reporting.
- `CONTRIBUTING.md` listed test directories that don't exist (`tests/unit/`,
  `tests/e2e/`) and a `make quality` target with no Makefile. It now shows the pytest
  markers CI uses.

## [0.2.0rc18] - 2026-11-04

### Added
- `QueryResult.validation` (the checks behind `is_valid`: `errors`, `warnings`,
  `column_errors`, ...), and `QueryResult.rows` and `QueryResult.columns` when the query
  was executed (`validate=True`) and succeeded, at most 100 rows. The execution already
  returned them; they were discarded.
- **Port addition:** `EmbeddingProviderPort.warmup()`, called by `connect()` when the
  schema index already exists. Not abstract: the default does nothing, so existing
  embedding providers keep working. `LocalEmbeddingAdapter` loads its model there.
- `NLP2SQL.get_stats()`, the async form of `NLP2SQL.stats`.
- `create_ai_provider(ProviderConfig)` builds only the AI provider adapter, with no
  database, embedding model or cache directory; `create_query_service` uses it.
- `ProviderConfig.API_KEY_ENV_VARS`: the environment variable each provider's API key is
  read from (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`).
- `nlp2sql cache info` and `nlp2sql cache clear` accept `--database-url` and `--schema` to
  look at or clear one database's caches.

### Changed
- **User-visible: the library no longer prints logs.** It logs through standard-library
  loggers under `nlp2sql` with a `NullHandler`, so nothing is printed unless the
  application configures logging. Before, it used structlog's default configuration,
  which printed to stdout (22-36 lines per `connect()` + `ask()`), and the MCP server had
  to configure structlog globally before importing nlp2sql. Applications that configured
  structlog globally to capture nlp2sql's logs now receive them through the standard
  `logging` module (with structlog, through `structlog.stdlib.ProcessorFormatter`).
- The user's question and the raw model output are logged only at `DEBUG`; they
  appeared in `INFO` and `ERROR` records.
- The CLI writes its logs to stderr at `WARNING` (`-v` for `DEBUG`, or
  `NLP2SQL_LOG_LEVEL`), so `nlp2sql inspect --format json` and `nlp2sql query` print only
  their output on stdout. `NLP2SQL_LOG_LEVEL` was not read before.
- `import nlp2sql` no longer imports scikit-learn; it loads on first use. About 0.9 s
  instead of 3.2 s in a fresh environment.
- **User-visible: PostgreSQL `row_count` is the estimated number of rows**
  (`pg_class.reltuples`, kept current by autovacuum and replicated to read replicas; the
  live-row counter for a table never analyzed). It was writes since the last statistics
  reset (`n_tup_ins + n_tup_upd + n_tup_del`): 0 for every table of a database whose
  statistics were reset, and one more for every updated row. It is shown by
  `nlp2sql inspect` and in table metadata; prompts and table ranking do not use it.
  Cached table lists are read again once (cache version 2.1).
- **User-visible: `nlp2sql providers test`, `validate` and `setup` send one small SQL
  generation request per provider** (a few hundred tokens) and print the model, latency
  and tokens. They only built a query service before, so an invalid key or model id
  reported success. `providers test` and `validate` exit 1 when a check fails or there
  is nothing to check; `cache clear` without a flag exits 1.
- An invalid Gemini API key raises `ProviderAuthenticationError`, like a 401 from OpenAI
  or Anthropic. Google answers it with 400 `API_KEY_INVALID`, which raised
  `ProviderRequestError`.

### Fixed
- **The CLI printed the database password**: `inspect` and `config` showed the
  connection string as given, `validate -v` its first 30 characters, and an invalid
  `--database-url` was echoed back. The password is now replaced by `***`, and the invalid-URL error names only the
  scheme.
- A warm `connect()` sent one embedding request (the text "warmup") on every start with
  OpenAI embeddings.
- `refresh_schema()` logged "Schema cache invalidated" when there was no cache to drop.
- PostgreSQL and Redshift `get_tables()` failed with `PermissionError` when the working
  directory was read-only and `NLP2SQL_EMBEDDINGS_DIR` was not set. The table cache now
  falls back to `/tmp/nlp2sql_embeddings`, like the schema index.
- `nlp2sql inspect` ignored `--include-tables`, `--exclude-tables`, `--exclude-system`,
  `--min-rows`, `--max-tables` and `--sort-by`, and `--format table` and `--format csv`
  printed the summary.
- `nlp2sql setup` checked Gemini under the name `google`, which the library rejects.
- `nlp2sql cache info` looked for `schema_index.faiss` and `query_cache.db` in the
  working directory and missed the per-database indexes nlp2sql writes.
  `cache clear --embeddings` deleted the whole embeddings directory, table caches
  included, and left the example index; it now deletes schema and example indexes only.
  There is no query cache on disk, which `--queries` now says.
- `NLP2SQL.stats` raised `RuntimeError` in async code ("This event loop is already
  running") and in a script after `asyncio.run(connect(...))` ("There is no current
  event loop"). Use `await nlp.get_stats()` in async code.

### Removed
- `nlp2sql.cli.detect_command_confusion` and `nlp2sql.cli.get_embeddings_dir`, unused
  helpers of the CLI module.

## [0.2.0rc17] - 2026-10-20

### Changed
- **User-visible: the LLM no longer reviews its own SQL by default.** Every `ask()`
  made a second LLM call that sent the whole schema context back to the model; it
  doubled the latency of each question and its tokens were not reported. Column,
  dialect, semantic and read-only checks still run, and execution modes still
  validate against the database. Turn the review back on with
  `connect(..., llm_validation=True)`, `NLP2SQL_LLM_VALIDATION=true` or
  `nlp2sql query --llm-validation`. `NLP2SQL.validate(sql)` still asks the LLM.
- `QueryResult.tokens_used` now counts every LLM call made for the question
  (retries, repairs and LLM validation); it used to report only the last
  generation call. `metadata["token_usage"]` has the breakdown.
- `refresh_schema()` (PostgreSQL and Redshift) now drops the cached table list so
  the next `get_tables()` reads the database again. PostgreSQL no longer runs
  `ANALYZE` on the whole database on the first `connect()` and every 24 hours.
- Provider calls are retried only on rate limits, timeouts, connection errors and
  provider-side errors. Authentication and request errors fail on the first
  attempt, instead of after about 8 seconds and 3 requests.
- An answer from the model that is not the expected JSON (not JSON, not an object,
  or without `sql`) is asked for again once, without waiting; it used to be retried
  up to 3 times with 4-10 second waits. Both answers count in `tokens_used` and in
  `metadata["token_usage"]["llm_calls"]`.
- An answer cut off at `max_tokens` (OpenAI `finish_reason="length"`, Anthropic
  `stop_reason="max_tokens"`, Gemini `MAX_TOKENS`) fails on the first attempt with a
  `ProviderException` that says to raise `max_tokens`, instead of "Invalid JSON
  response" after 3 attempts. Anthropic refusals and Gemini safety blocks raise
  `ProviderRequestError`.

### Added
- `llm_validation` option on `connect()`, `create_query_service()` and
  `create_and_initialize_service()`, `NLP2SQL_LLM_VALIDATION`, and
  `nlp2sql query --llm-validation`.
- `ProviderAuthenticationError`, `ProviderRequestError`, `ProviderRateLimitError`
  and `ProviderUnavailableError`, subclasses of `ProviderException`, raised by the
  OpenAI, Anthropic and Gemini adapters and available as the `__cause__` of the
  `QueryGenerationException` raised by `ask()`.
- `ProviderResponseFormatError` (subclass of `ProviderException`): the model answered
  twice without the expected JSON. `details["tokens_used"]` has the tokens of both
  answers.

### Fixed
- Each `ask()` opened 5 new database connections per table in the schema context
  (41 for a multi-table question). The context is now built from the table list
  loaded at `connect()`, with no extra connections.
- `RedshiftRepository.refresh_schema()` was a no-op.
- The Anthropic and Gemini adapters raised `TypeError` instead of
  `TokenLimitException` when the context was too large, and dropped the SDK error
  as the cause of generation failures.
- The Anthropic adapter reported its own errors as "Failed to parse response: ...".
- `docs/API.md` showed catching `TokenLimitException` and `ProviderException`
  directly from `ask()`; they arrive as the cause of `QueryGenerationException`.

## [0.2.0rc16] - 2026-10-19

### Changed
- Release: packages are published to PyPI only from a release tag whose name
  matches the `pyproject.toml` version and that has a published GitHub Release.
  The publish workflows build in one job and upload from another, so only the
  upload job can request a PyPI token.
- CI: runs on `ubuntu-24.04` with the Node 24 versions of `actions/checkout` and
  `actions/setup-python`, and fails when any copy of the package version is out
  of sync with `pyproject.toml`.
- CI: a `clean-install` job installs the built wheel in a fresh environment
  without the lock file, and the integration lane runs the README Quick Start
  and a false-invalid regression set against a local fake of the OpenAI API.

### Fixed
- `import nlp2sql` failed on a plain `pip install nlp2sql` since 0.2.0rc13
  (`No module named 'yaml'`): `pyyaml` is now a declared dependency.
- `connect()` raised `Unknown embedding provider` with
  `ProviderConfig(provider="anthropic")` or `"gemini"`, and with OpenAI failed
  unless `OPENAI_API_KEY` was exported, because the `ProviderConfig` key never
  reached the embedding adapter. Without an explicit embedding provider,
  OpenAI chat now uses OpenAI embeddings with the same key; other providers use
  local embeddings when `nlp2sql[embeddings-local]` is installed and no
  embeddings otherwise. Few-shot examples share that provider, and are skipped
  with a warning when there is none.
- Correct queries came back with `is_valid=False` when they did not use the
  table the heuristic intent plan guessed from the question (4 of 14 in a
  sample of realistic questions), even with no semantic layer. Plan-derived
  expectations are now warnings; rules from a semantic layer are still errors.
- `is_valid` was `True` for queries that write (`DELETE ...` in the default
  `generate_only` mode) and for queries whose execution failed. Both are now
  invalid, with the reason in the validation errors.
- The read-only check rejected valid queries with keywords inside string
  literals (`WHERE name = 'Gift Set'`), and allowed functions with side effects
  such as `pg_terminate_backend`, `set_config`, `nextval` or `dblink`. It now
  ignores literals and rejects those functions.
- `generate_sql(max_tokens=...)` and the CLI `--max-tokens` (default 1000) also
  capped the schema context sent to the model; the schema budget is now always
  `NLP2SQL_MAX_SCHEMA_TOKENS`.
- `nlp2sql setup` crashed when configuring a database (it called the
  nonexistent `click.choice`), and offered MySQL and SQLite, which have no
  adapter. It now offers PostgreSQL and Redshift.

## [0.2.0rc15] - 2026-09-18

### Changed
- Default chat models refreshed to current, non-retired IDs. **User-visible: cost,
  latency and SQL style change for anyone who does not pin `model`.**
  - OpenAI: `gpt-4o-mini` -> `gpt-5.6-luna` (1.05M context, 922K input, 128K output).
    `gpt-4o-mini` remains callable; pin it with `ProviderConfig(model="gpt-4o-mini")`.
  - Anthropic: `claude-sonnet-4-20250514` (retired by Anthropic on 2026-06-15) ->
    `claude-sonnet-5` (1M context, 128K output).
  - Gemini: `gemini-2.0-flash` (shut down by Google on 2026-06-01) ->
    `gemini-3.6-flash` (1,048,576 context, 65,536 output).
- `ProviderConfig.DEFAULT_MODELS` is now the single source of truth for provider
  defaults; the adapters, `Settings.get_provider_config()` and `nlp2sql providers list`
  read from it.
- `AnthropicAdapter` no longer sends `temperature` to the Messages API: Claude 4.7+
  models reject non-default sampling parameters (HTTP 400) and the `anthropic` SDK
  removes the keyword in 1.0. `ProviderConfig(temperature=...)` is still accepted for
  Anthropic but ignored (logged at INFO); explicitly pinned older Claude models now run
  at the API default temperature.
- `OpenAIAdapter` sends `max_completion_tokens` instead of the deprecated `max_tokens`.
  For reasoning models (every model outside the `gpt-3.5`, `gpt-4` and `chatgpt-4o`
  families, including `gpt-5.6-*`) it sets `reasoning_effort` (default `low`, new
  `reasoning_effort` constructor argument) and omits `temperature`; `gpt-4o`/`gpt-4.1`
  keep receiving `temperature`. Response metadata gains `reasoning_effort` and
  `reasoning_tokens`.
- Unknown model IDs no longer fall back to crippling context limits (OpenAI 8,192,
  Gemini 30,720, Anthropic 100,000). They resolve by model family where possible and
  otherwise fall back to 128,000 / 1,048,576 (Gemini family) / 200,000, logging a
  warning when the adapter is constructed.
- `OpenAIAdapter` token counting maps the `gpt-5`, `gpt-4.1`, `gpt-4o` and `o1`-`o4`
  families to `o200k_base` (tiktoken has no entry for `gpt-5.6-*`) and falls back to
  `o200k_base`, never `cl100k_base`, for unknown IDs.
- `GeminiAdapter` reads token usage from `usage_metadata` instead of issuing extra
  `count_tokens` calls after each response.
- Minimum dependency versions raised: `openai>=1.58.0` (`reasoning_effort`),
  `tiktoken>=0.7.0` (`o200k_base`), `google-generativeai>=0.8.5` (`usage_metadata`).

### Fixed
- `connect()` / `ask()` failed out of the box for Anthropic and Gemini because their
  default model IDs had been retired by the providers.
- Reasoning/thinking models that exhaust `max_tokens` before emitting content now raise
  an actionable `ProviderException` instead of "Invalid JSON response" or
  "Failed to parse response".
- `AnthropicAdapter` and `GeminiAdapter` re-raise `ProviderException` after exhausting
  retries instead of surfacing `tenacity.RetryError`.

## [0.2.0rc14] - 2026-09-16

### Added
- `PgvectorExampleRepository`: a Postgres + `pgvector` implementation of
  `ExampleRepositoryPort`, an alternative to the on-disk FAISS `ExampleStore`
  for storing and semantically searching few-shot examples. Stores examples in
  a single table with a `namespace` column (per-database isolation via
  `md5(database_url:schema_name)`, byte-identical to `ExampleStore`), cosine
  distance search over an HNSW index, and idempotent `auto_migrate` DDL.
- Optional `pgvector` extra: `pip install 'nlp2sql[pgvector]'`.
- CI: a `pgvector-integration` job that runs the adapter's integration tests
  against a `pgvector/pgvector:pg16` service. The job fails (rather than skips)
  when the database or `vector` extension is unavailable
  (`NLP2SQL_REQUIRE_INTEGRATION`).

### Changed
- `docker/docker-compose.yml`: the `postgres` service image is now
  `pgvector/pgvector:pg16` (drop-in replacement for `postgres:16`, adds the
  `vector` extension) so integration tests run out of the box.
