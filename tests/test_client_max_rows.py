"""max_rows in connect() and ask(): the row cap of a question that runs its SQL (#160).

ask(max_rows=) wins over connect(max_rows=), which wins over NLP2SQL_MAX_ROWS (read by the
service when neither gives one). None is a value, not "not given": it keeps every row. A bad
value raises before the database or the model is reached.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nlp2sql.client import NLP2SQL, connect
from nlp2sql.core.entities import DatabaseType

PG = DatabaseType.POSTGRES


def _service() -> MagicMock:
    service = MagicMock()
    service.generate_sql = AsyncMock(
        return_value={
            "sql": "SELECT g FROM t",
            "confidence": 1.0,
            "validation": {"is_valid": True},
            "rows": [{"g": 1}, {"g": 2}],
            "columns": ["g"],
            "truncated": True,
            "row_limit": 2,
            "metadata": {},
        }
    )
    return service


def _sent(service: MagicMock) -> dict[str, Any]:
    return service.generate_sql.await_args.kwargs


@pytest.mark.asyncio
async def test_connect_s_value_goes_to_each_question() -> None:
    capped, not_capped = _service(), _service()

    await NLP2SQL(capped, PG, max_rows=50).ask("q", validate=True)
    await NLP2SQL(not_capped, PG).ask("q", validate=True)

    assert _sent(capped)["max_rows"] == 50  # noqa: PLR2004
    # Given nowhere: the service takes NLP2SQL_MAX_ROWS, else 1000
    assert "max_rows" not in _sent(not_capped)


@pytest.mark.asyncio
async def test_ask_s_value_wins_over_connect_s() -> None:
    service = _service()

    await NLP2SQL(service, PG, max_rows=None).ask("q", max_rows=5)

    assert _sent(service)["max_rows"] == 5  # noqa: PLR2004


@pytest.mark.asyncio
async def test_none_in_ask_keeps_every_row_whatever_connect_said() -> None:
    service = _service()

    await NLP2SQL(service, PG, max_rows=50).ask("q", max_rows=None)

    assert _sent(service)["max_rows"] is None


@pytest.mark.asyncio
async def test_the_result_says_it_was_cut() -> None:
    result = await NLP2SQL(_service(), PG).ask("q", validate=True)

    assert (result.truncated, result.row_limit, len(result.rows)) == (True, 2, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "error"),
    [
        (0, ValueError),
        (-1, ValueError),
        (2**63 - 1, ValueError),
        (True, TypeError),
        (1.5, TypeError),
        ("all", TypeError),
    ],
    ids=["zero", "negative", "above-the-ceiling", "bool", "float", "text"],
)
async def test_ask_refuses_a_bad_value_before_the_model_is_called(value: object, error: type[Exception]) -> None:
    service = _service()

    with pytest.raises(error, match="max_rows must be"):
        await NLP2SQL(service, PG).ask("q", max_rows=value)

    service.generate_sql.assert_not_awaited()


def test_the_client_refuses_a_bad_value_when_it_is_built() -> None:
    with pytest.raises(ValueError, match="max_rows must be"):
        NLP2SQL(_service(), PG, max_rows=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "error"), [(0, ValueError), (True, TypeError)], ids=["zero", "bool"])
async def test_connect_refuses_a_bad_max_rows_before_connecting(value: object, error: type[Exception]) -> None:
    with (
        patch("nlp2sql.create_and_initialize_service", new_callable=AsyncMock) as create_service,
        pytest.raises(error, match="max_rows must be"),
    ):
        await connect("postgresql://user:pass@localhost/db", max_rows=value)

    create_service.assert_not_awaited()


@pytest.mark.asyncio
async def test_connect_gives_its_value_to_the_client() -> None:
    service = _service()
    with patch("nlp2sql.create_and_initialize_service", new_callable=AsyncMock, return_value=service):
        client = await connect("postgresql://user:pass@localhost/db", max_rows=None)

    await client.ask("q", validate=True)

    assert _sent(service)["max_rows"] is None
