"""The text embedded for a table does not depend on the hash seed of the process (#163).

The foreign key targets of a table were listed in the order of a set, which changes with
PYTHONHASHSEED: one table got 4 different texts with the seeds 0 to 5.
"""

import pytest

from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager

URL = "postgresql://analyst:s3cret@db.example.com:5432/cafe"


@pytest.mark.usefixtures("isolated_caches")
def test_the_foreign_key_targets_of_a_table_are_in_alphabetical_order() -> None:
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=None)
    element = {
        "type": "table",
        "name": "orders",
        "foreign_keys": [{"ref_table": name} for name in ("stores", "customers", "employees", "channels", "coupons")],
    }

    assert index._create_element_description(element) == (
        "Table orders | Related to: channels, coupons, customers, employees, stores"
    )
