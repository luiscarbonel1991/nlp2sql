"""The foreign keys the MySQL repository reads bring in the tables a join needs, on MySQL and MariaDB (#159).

The checks of tests/test_schema_selection_fk_fill_against_postgres.py, against the
e-commerce schema of testdb on each server. MariaDB's catalog lists orders before
order_items and MySQL's after it, as Python sorts them.
"""

from pathlib import Path

import pytest
from test_schema_selection_fk_fill_against_postgres import check_the_linked_tables

from nlp2sql.adapters.mysql_repository import MySQLRepository
from nlp2sql.core.entities import DatabaseType

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_the_tables_linked_to_the_chosen_ones_are_read_from_the_catalog(
    mysql_available: str, isolated_caches: Path
) -> None:
    await check_the_linked_tables(MySQLRepository(mysql_available), DatabaseType.MYSQL)
