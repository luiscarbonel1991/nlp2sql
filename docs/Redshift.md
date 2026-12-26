# Amazon Redshift Support

`nlp2sql` supports Redshift as a first-class warehouse target while keeping the same DSL and semantic model used for PostgreSQL.

The public examples here stay generic and use the repository's own e-commerce-style concepts rather than any private warehouse naming.

## What Changes for Redshift

At the API level, very little changes:

- use a `redshift://` URL or a compatible PostgreSQL-style Redshift URL
- keep using `connect()` and `ask()`
- use schema filters aggressively on large warehouses
- use semantic context when questions could map to multiple fact tables

## Recommended Python Usage

```python
import os

import nlp2sql
from nlp2sql import ProviderConfig, SemanticContext


nlp = await nlp2sql.connect(
    "redshift://user:password@cluster.region.redshift.amazonaws.com:5439/analytics",
    provider=ProviderConfig(provider="anthropic", api_key=os.environ["ANTHROPIC_API_KEY"]),
    schema="analytics",
    schema_filters={
        "include_tables": [
            "stores",
            "marketing_channels",
            "daily_channel_metrics",
        ],
        "exclude_system_tables": True,
    },
    semantic_context=SemanticContext(
        domain="ecommerce_channel_performance",
        canonical_tables=["daily_channel_metrics"],
    ),
)

result = await nlp.ask(
    "Show daily revenue by source category for the flagship store",
    validate=True,
    repair=True,
)
```

## Recommended CLI Usage

```bash
nlp2sql query \
  --database-url redshift://user:password@cluster.region.redshift.amazonaws.com:5439/analytics \
  --schema analytics \
  --provider anthropic \
  --question "Show daily revenue by source category for the flagship store" \
  --semantic-context-file semantic-context.json \
  --examples-file examples.json \
  --validate \
  --repair \
  --show-semantic-context \
  --show-sql-intent-plan
```

## Connection Formats

Standard Redshift cluster:

```bash
redshift://username:password@cluster-id.region.redshift.amazonaws.com:5439/database
```

Redshift Serverless:

```bash
redshift://username:password@workgroup.account.region.redshift-serverless.amazonaws.com:5439/database
```

Compatible PostgreSQL-style URL:

```bash
postgresql://username:password@cluster-id.region.redshift.amazonaws.com:5439/database
```

The user name and the password are percent-decoded, as in PostgreSQL and MySQL URLs. A `%` in either is written `%25`, and a federated user such as `IAM:alice` is written `IAM%3Aalice`. The [Configuration](CONFIGURATION.md#database-connection) guide lists the characters to encode.

Query parameters go to libpq, as for PostgreSQL, such as `?sslmode=require&connect_timeout=5` or `?sslmode=verify-full&sslrootcert=/path/to/root.pem`. A value cannot hold an `@`: write it `%40`.

Each statement that reads the schema stops after `NLP2SQL_SCHEMA_TIMEOUT` seconds (60 by default), and each connection attempt after `NLP2SQL_CONNECT_TIMEOUT` seconds (10 by default), unless the URL sets `connect_timeout`. A catalog that takes longer to read, such as one with large external schemas, needs a larger `NLP2SQL_SCHEMA_TIMEOUT`, or `0` for no limit. If the cluster stops answering after the login, nlp2sql stops waiting 5 seconds after the limit of the statement. See [Database Time Limits](CONFIGURATION.md#database-time-limits).

## Redshift Guidance

### 1. Keep Scope Small

Warehouse schemas often contain staging, helper, and legacy tables. Prefer:

- `include_schemas`
- `include_tables`
- `exclude_tables`
- `exclude_system_tables`

This improves both retrieval quality and performance.

### 2. Use Semantic Context for Canonical Facts

If multiple Redshift tables could satisfy the same question, use semantic context to define:

- the canonical fact table
- required dimensions
- required filters
- disallowed tables

This is usually more reliable than relying on examples alone.

### 3. Use Examples to Reinforce Approved Patterns

Few-shot examples are still useful, especially when you need:

- preferred join patterns
- preferred date logic
- preferred naming of derived metrics

But examples work best when the semantic layer has already narrowed the solution space.

## Redshift-Specific Implementation Notes

- metadata discovery uses Redshift-appropriate system views
- disk caching is especially helpful because warehouse catalog scans are relatively expensive
- Redshift benefits more than small PostgreSQL databases from warm retrieval caches and strong schema filters
- foreign keys are not loaded, so a schema that does not fit in `NLP2SQL_MAX_SCHEMA_TOKENS` is sent with the tables chosen by relevance only, without the tables linked to them that PostgreSQL and MySQL get (`NLP2SQL_MAX_SCHEMA_TABLES`); name the tables a question needs in the `supporting_tables` of a semantic context, or narrow the schema with schema filters

### Reading at most the row cap

An executed query keeps at most the row cap: 1,000 rows by default, `max_rows` in Python, `--max-rows` in the CLI, `limit` in the MCP tools ([Row cap](https://github.com/luiscarbonel1991/nlp2sql/blob/main/docs/API.md#row-cap)). On Redshift the appended LIMIT is what keeps a result small:

- When the outer query has no LIMIT, nlp2sql adds `LIMIT cap + 1`, so the cluster returns at most that many rows.
- When it could not add one (a query with a larger LIMIT of its own, or Redshift's `SELECT TOP`), the whole result comes to the client and is cut there, as every result did before 0.2.5: it takes that memory and time. Write such a query with a LIMIT no larger than you need.
- Unlike PostgreSQL, the Redshift repository never reads through a server-side cursor. Redshift materializes a cursor's result on the leader node, limits the size of cursor results per node type, and on a single-node cluster fetches at most 1,000 rows at a time. None of that has been tested on a cluster, so the cursor is left out until it is.

## Troubleshooting

### Connection Errors

Check:

- network access and allowlists
- SSL requirements
- schema permissions
- readonly access for validation flows

### "Schema ... has no tables that this user can see, or does not exist"

`connect()` and `nlp2sql query` refuse a schema with no tables with `SchemaException`: there is nothing to ask about. Few-shot examples are embedded before the tables are read, as in 0.2.3. On Redshift the schema is not checked for existence, because a datashare schema need not be listed in `pg_namespace`, so a misspelled schema gets this message too, not the `SchemaNotFoundException` that PostgreSQL raises. Check the name, and that the user may read the schema's tables. `nlp2sql inspect` lists such a schema as empty, with a warning on stderr.

### Empty or Wrong Results

If SQL executes but the answer is semantically wrong:

- inspect `semantic_context`
- inspect `sql_intent_plan`
- verify your schema filters are narrow enough
- add or improve semantic context before adding more examples

### Embedding Dimension Mismatch

If you see a message about index dimensions not matching the current embedding provider:

```bash
nlp2sql cache clear --embeddings
```

Then rerun with the intended embedding provider.

## Local Testing

There is no local Redshift to test against. `docker/docker-compose.yml` has a `localstack` service, and the tests in `tests/test_redshift_integration.py` connect to port 5439 of it, but they are skipped when nothing answers there, and CI does not start it. What runs on every change are the unit tests of the Redshift adapter, which use a mocked connection.

`semantic-context.json` and `examples.json` in the command above stand for your own files; [`examples/`](../examples/) has two for the local e-commerce database that show the format.

## Related Docs

- [README](../README.md)
- [Architecture](ARCHITECTURE.md)
- [API Reference](API.md)
- [Configuration](CONFIGURATION.md)

