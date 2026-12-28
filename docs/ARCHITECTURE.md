# Architecture

`nlp2sql` follows a hexagonal architecture: the public DSL and CLI sit at the edge, the core domain stays pure, and adapters implement provider- or infrastructure-specific behavior.

The important shift in the current architecture is that SQL generation is no longer treated as just:

`question -> schema -> SQL`

It is now modeled as:

`question -> semantic resolution -> schema/examples retrieval -> SQL intent plan -> prompt assembly -> SQL -> semantic/execution validation`

## Runtime Overview

```mermaid
flowchart TD
    userCode[User code or CLI] --> dsl["connect() / ask()"]
    dsl --> qgs[QueryGenerationService]
    qgs --> analysis[Query analysis]
    analysis --> semantic[SemanticResolutionService]
    semantic --> schema[Schema retrieval]
    semantic --> examples[Example selection]
    schema --> intent[SqlIntentPlanningService]
    examples --> intent
    intent --> prompt[PromptAssemblyService]
    prompt --> provider[AIProviderPort adapter]
    provider --> semval[SemanticValidationService]
    semval --> exec[Optional execution validation and repair]
    exec --> result[QueryResult metadata]
```

## Public Surfaces

The recommended entry point is the DSL:

- `await nlp2sql.connect(...)`
- `await nlp.ask(...)`

Other entry points still exist for advanced wiring:

- `create_and_initialize_service(...)`
- `create_query_service(...)`
- `generate_sql_from_db(...)`

The CLI maps onto the same runtime concepts through `nlp2sql query`, `inspect`, `benchmark`, and cache commands.

## Layers

### Core Domain

The core layer contains the stable business-agnostic abstractions:

- `ProviderConfig`
- `QueryResult`
- `SemanticContext`
- `SqlIntentPlan`
- `SemanticValidationResult`
- SQL safety and keyword utilities

These objects are designed so a service can pass semantic business meaning without hardcoding any specific private warehouse.

### Ports

Ports define the boundaries between orchestration and infrastructure:

| Port | Purpose |
|------|---------|
| `AIProviderPort` | Generate and validate SQL through a model provider |
| `SchemaRepositoryPort` | Read table and column metadata from PostgreSQL, Redshift, MySQL or MariaDB |
| `EmbeddingProviderPort` | Produce embeddings for schema and example retrieval |
| `ExampleRepositoryPort` | Retrieve few-shot examples |
| `SemanticResolverPort` | Resolve business context for a question |
| `SemanticValidatorPort` | Validate generated SQL against business rules |
| `QueryValidatorPort` | Detect column-level query issues |
| `CachePort` | External cache for reusable results |

The read-only check is not a port. It is `is_safe_query()` in `core/sql_safety.py`, a function with no I/O:

- `QueryGenerationService` calls it in every mode, so a result that writes is never marked as valid.
- Every built-in repository calls it again in `execute_query()` and raises `SecurityException` before anything runs. This is the call that blocks.
- The query then runs in a read-only transaction with a statement timeout, `timeout_seconds` (30 s by default), whose error names the limit, and nlp2sql reads at most the row cap of its result ([Row cap](API.md#row-cap)).

To add rules of your own:

- Pass a `QueryExecutionPort` to `connect(execution_port=...)` that checks the SQL and then hands it to the repository. The built-in check still applies, so rules can be added and not removed. Its `execute_readonly()` should take `limit` and pass `limit=limit` to `execute_query()`. A port without it gets the repository's default of 1000 rows whatever `max_rows` says (`max_rows=None` then still stops at 1000, and `QueryResult.row_limit` says 1000), and the service cuts the rest in memory.
- Pass a `SemanticValidatorPort` to `connect(semantic_validator=...)` to mark SQL that breaks a business rule as invalid.

A `QueryExecutionPort` that runs the SQL on a connection of its own does not go through a repository: the read-only check is then its responsibility.

### Adapters

Adapters implement those ports:

| Area | Adapters |
|------|----------|
| AI providers | OpenAI, Anthropic, Gemini |
| Databases | PostgreSQL, Redshift, MySQL, MariaDB |
| Embeddings | local sentence-transformers, OpenAI embeddings |
| Examples | `ExampleStore` and any custom repository implementation |
| Semantic resolution | no-op, dictionary-backed, file-backed |
| Semantic validation | no-op and custom validator implementations |
| Query validation | built-in check of the column names today, swappable later |

#### Adding a Database

To use a database that is not built in, implement `SchemaRepositoryPort`, register the class with `RepositoryFactory.register(database_type, repository_class)`, and pass the same `database_type=` to `connect()`. [Common Parameters](API.md#common-parameters) says how `connect()` checks the schema of a registered class.

### Application Services

The orchestration layer is centered on `QueryGenerationService`, which now composes several focused services:

| Service | Responsibility |
|---------|----------------|
| `QueryGenerationService` | End-to-end orchestration |
| `SemanticResolutionService` | Resolve and merge semantic context |
| `SchemaManager` | Retrieve and compress schema context |
| `ExampleSelectionService` | Find and rerank few-shot examples |
| `SqlIntentPlanningService` | Build a structured plan before prompting |
| `PromptAssemblyService` | Assemble the final `QueryContext` |
| `SemanticValidationService` | Detect semantically wrong but syntactically valid SQL |

## End-to-End Query Flow

```mermaid
sequenceDiagram
    participant U as User or CLI
    participant D as DSL Client
    participant Q as QueryGenerationService
    participant SR as SemanticResolutionService
    participant SM as SchemaManager
    participant ES as ExampleSelectionService
    participant IP as SqlIntentPlanningService
    participant PA as PromptAssemblyService
    participant AI as AI Adapter
    participant SV as SemanticValidationService
    participant EV as Execution/Repair

    U->>D: ask(question, semantic_context=?, validate=?, repair=?)
    D->>Q: generate_sql(...)
    Q->>Q: query analysis
    Q->>SR: resolve semantic context
    SR-->>Q: SemanticContext
    Q->>SM: retrieve schema context
    Q->>ES: select examples
    SM-->>Q: relevant schema
    ES-->>Q: selected examples
    Q->>IP: build SqlIntentPlan
    IP-->>Q: structured plan
    Q->>PA: assemble prompt context
    PA-->>Q: QueryContext
    Q->>AI: generate_query(QueryContext)
    AI-->>Q: SQL response
    Q->>SV: validate semantic correctness
    SV-->>Q: semantic issues or pass
    Q->>EV: optional execution validation and repair
    EV-->>Q: final SQL and validation state
    Q-->>D: QueryResult
    D-->>U: SQL + metadata
```

## Detailed Pipeline

### 1. Query Analysis

The pipeline begins by extracting lightweight intent hints from the question, such as candidate metrics, dimensions, filters, or time expressions. This step gives later services a normalized starting point even when no examples or semantic context are provided.

### 2. Semantic Resolution

Semantic resolution is optional but first-class.

Possible inputs:

- no semantic context at all
- a per-client `semantic_context`
- a per-request `semantic_context`
- a `semantic_resolver` hook
- a file- or dict-backed semantic resolver used by the CLI

The output is a `SemanticContext` that may contain:

- canonical tables
- supporting tables
- required filters
- entity mappings
- metric definitions
- dimension definitions
- rules
- canonical query patterns

This step is what lets business meaning steer the rest of the pipeline without baking private conventions into the library.

### 3. Schema Retrieval

`SchemaManager` retrieves relevant schema using:

- schema filters
- disk-backed schema metadata
- dense retrieval with embeddings, kept in a FAISS index
- sparse retrieval with TF-IDF
- score reuse during context compression

A schema that fits in `NLP2SQL_MAX_SCHEMA_TOKENS` is sent whole, with the relevant tables first: a question often needs a table it does not name, and leaving it out only hides it from the model. Retrieval decides what to leave out when the schema does not fit, so it is the main defense against very large schemas. It chooses up to 10 tables, and the tables one foreign key away from them are added, within the token budget, up to `NLP2SQL_MAX_SCHEMA_TABLES` tables in all (20 by default): a join often needs a table that no word of the question names, such as the `order_items` between `orders` and `products`. When no table scores high enough, the tables that came closest take the place of the chosen ones, or, if none came close, the tables that other tables reference most, and a warning is logged.

### 4. Example Selection

Few-shot examples are optional. If present, they are treated as a separate retrieval artifact, not as a replacement for schema retrieval.

Selection can be influenced by:

- question similarity
- semantic context
- canonical table overlap
- filter overlap

This keeps examples aligned with the resolved business intent instead of only the raw question text.

### 5. SQL Intent Planning

Before building the final prompt, the system creates a `SqlIntentPlan`.

The plan captures:

- domain
- fact table
- supporting tables
- dimensions
- metrics
- filters
- time range hints
- grouping hints
- ordering hints

This is the bridge between semantic meaning and SQL generation. It narrows the solution space for the model and makes the resulting metadata easier to inspect.

### 6. Prompt Assembly

`PromptAssemblyService` creates a `QueryContext` for the AI provider. That context includes:

- question
- compressed schema context
- selected examples
- semantic context metadata
- SQL intent plan metadata

The provider adapters then render this information into provider-specific prompts.

### 7. Generation

The AI provider generates SQL using the assembled context. Providers are interchangeable because they all sit behind `AIProviderPort`.

### 8. Semantic Validation

After generation, the system can validate the SQL against business rules. This catches failures that would otherwise slip through syntax-only validation, for example:

- missing required filters
- missing required dimensions
- use of disallowed tables
- failure to honor a canonical table choice

### 9. Optional Execution and Repair

If execution is enabled:

- the query may be executed in readonly mode
- execution failures can trigger repair; a timeout only once per question, SQL that timed out is not run again, and a server that stopped answering is not repaired
- semantic failures can also trigger repair

This is how the library supports `generate_only`, `generate_and_validate`, and `generate_validate_repair`.

## Component Map

```mermaid
graph TB
    subgraph Public
        DSL[NLP2SQL DSL]
        CLI[CLI]
    end

    subgraph Application
        QGS[QueryGenerationService]
        SRSem[SemanticResolutionService]
        SMSchema[SchemaManager]
        EX[ExampleSelectionService]
        IP[SqlIntentPlanningService]
        PA[PromptAssemblyService]
        SV[SemanticValidationService]
    end

    subgraph Ports
        AIP[AIProviderPort]
        SRP[SchemaRepositoryPort]
        ERP[ExampleRepositoryPort]
        EMB[EmbeddingProviderPort]
        SEMR[SemanticResolverPort]
        SEMV[SemanticValidatorPort]
        QVP[QueryValidatorPort]
    end

    subgraph Adapters
        OA[OpenAI]
        AA[Anthropic]
        GA[Gemini]
        PG[PostgreSQL]
        RS[Redshift]
        ES[ExampleStore]
        DSR[Dict/File Semantic Resolver]
        NSV[NoOp or Custom Semantic Validator]
    end

    DSL --> QGS
    CLI --> QGS
    QGS --> SRSem
    QGS --> SMSchema
    QGS --> EX
    QGS --> IP
    QGS --> PA
    QGS --> SV
    QGS --> AIP
    QGS --> QVP
    SRSem --> SEMR
    SV --> SEMV
    SMSchema --> SRP
    SMSchema --> EMB
    EX --> ERP
    EX --> EMB
    AIP --> OA
    AIP --> AA
    AIP --> GA
    SRP --> PG
    SRP --> RS
    ERP --> ES
    SEMR --> DSR
    SEMV --> NSV
```

## Caching and Persistence

The architecture uses several cache layers:

| Layer | Purpose | Typical Storage |
|-------|---------|-----------------|
| schema embedding cache | reuse schema retrieval indexes | disk |
| example embedding cache | reuse example search indexes | disk |
| repository schema cache | avoid repeated catalog scans | disk or memory |
| query result cache | reuse final query results | external cache port |
| in-process relevance caches | avoid repeated scoring inside a run | memory |

The key architectural rule is that caches accelerate the pipeline but do not redefine it. Semantic context, example retrieval, and SQL planning remain explicit steps whether caches are warm or cold.

## Design Decisions

| Decision | Why it matters |
|----------|----------------|
| DSL-first public API | Most users want `connect()` and `ask()`, not low-level service construction |
| Semantic context as a first-class entity | Business meaning can be injected without forking the library |
| Intent planning before prompting | Keeps SQL generation structured and inspectable |
| Examples behind a port | Examples can come from files, memory, databases, or external systems |
| Semantic validation after generation | Catches wrong SQL that still parses and executes |
| Ports and adapters | Lets teams swap providers and infrastructure without rewriting orchestration |
| Public examples tied to local e-commerce schema | Keeps docs safe, portable, and reproducible |

## Public Example Domain

When the docs or tests refer to business concepts, they refer to the repository's local e-commerce schema, such as:

- `stores`
- `marketing_channels`
- `daily_channel_metrics`
- `orders`
- `order_items`

This keeps the public architecture documentation grounded in a real domain without relying on private warehouse names.

## Related Docs

- [README](../README.md)
- [API Reference](API.md)
- [Configuration](CONFIGURATION.md)
- [Enterprise Guide](ENTERPRISE.md)
- [Redshift Support](Redshift.md)
- [MySQL and MariaDB Support](MySQL.md)
