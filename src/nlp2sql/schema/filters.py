"""Which tables a schema filter keeps.

Pure function shared by SchemaManager (``schema_filters``) and ``nlp2sql inspect``, so
both apply the same rules.
"""

import json
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Optional

from ..ports.schema_repository import TableInfo

SYSTEM_TABLE_PREFIXES = (
    "pg_",
    "sql_",
    "information_schema",
    "sys_",
    "sqlite_",
    "mysql.",
    "performance_schema",
)


def _schema_of(table: TableInfo) -> Optional[str]:
    if getattr(table, "schema", None):
        return table.schema
    if "." in table.name:
        return table.name.split(".")[0]
    return None


def filter_tables(  # noqa: PLR0913 — one keyword per schema_filters key
    tables: Iterable[TableInfo],
    *,
    include_schemas: Optional[Collection[str]] = None,
    exclude_schemas: Optional[Collection[str]] = None,
    include_tables: Optional[Collection[str]] = None,
    exclude_tables: Optional[Collection[str]] = None,
    exclude_system_tables: bool = False,
) -> list[TableInfo]:
    """Return the tables the filters keep, in their original order.

    ``include_*`` set to None keeps everything; an empty collection keeps nothing.
    System tables are recognized by name prefix (``SYSTEM_TABLE_PREFIXES``).
    """
    exclude_schemas = exclude_schemas or ()
    exclude_tables = exclude_tables or ()
    kept = []
    for table in tables:
        schema_name = _schema_of(table)
        if include_schemas is not None and schema_name not in include_schemas:
            continue
        if schema_name in exclude_schemas:
            continue
        if include_tables is not None and table.name not in include_tables:
            continue
        if table.name in exclude_tables:
            continue
        if exclude_system_tables and table.name.startswith(SYSTEM_TABLE_PREFIXES):
            continue
        kept.append(table)
    return kept


def _names(value: object) -> list[str]:
    """The names of an include or exclude filter, sorted and without repeats."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return sorted({str(name) for name in value})
    # Not a collection of names: applying the filter raises, before anything is indexed
    return [repr(value)]


def schema_filters_key(schema_filters: Mapping[str, Any] | None) -> str:
    """The schema filters as SchemaManager applies them, as one canonical text.

    Two sets of filters that keep the same tables by the same rules give the same text,
    whatever the order of their keys and of the names in their lists. Only the keys
    SchemaManager reads count. The text is empty for no filters and for filters that keep
    what no filters keep: ``exclude_system_tables`` on (its default) and nothing else, or
    empty exclude lists. An empty include list keeps no table, so it counts.
    """
    if not schema_filters:
        return ""
    canonical: dict[str, Any] = {}
    for key in ("include_schemas", "include_tables"):
        if schema_filters.get(key) is not None:
            canonical[key] = _names(schema_filters[key])
    for key in ("exclude_schemas", "exclude_tables"):
        if schema_filters.get(key):
            canonical[key] = _names(schema_filters[key])
    if not schema_filters.get("exclude_system_tables", True):
        canonical["exclude_system_tables"] = False
    if not canonical:
        return ""
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))
