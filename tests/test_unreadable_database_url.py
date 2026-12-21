"""A connection URL that cannot be read is refused without repeating any of it.

Measured on main: PostgreSQLRepository("postgresql://user:pa/ss@host/db") raised urllib's
"Port could not be cast to integer value as 'pa'". A password with an unencoded / ? or #
is a common mistake, and that message showed the start of it wherever the error went: a
log, the terminal, an MCP tool result.
"""

import traceback
from collections.abc import Callable

import pytest

from nlp2sql.adapters.mysql_repository import parse_mysql_url
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.exceptions import ConfigurationException

# Stands for the password: no error may hold it
MARKER = "S3cretMarker"
UNREADABLE = [
    f"reader:{MARKER}/x@db.example.com:5432/shop",
    f"reader:{MARKER}?x@db.example.com:5432/shop",
    f"reader:{MARKER}#x@db.example.com:5432/shop",
    f"reader:{MARKER}@db.example.com:port/shop",
    f"reader:{MARKER}@db.example.com:99999999/shop",
    f"reader:{MARKER}@[db.example.com/shop",
]
READERS: list[tuple[str, Callable[[str], object]]] = [
    ("postgresql", PostgreSQLRepository),
    ("postgres", PostgreSQLRepository),
    ("mysql", parse_mysql_url),
    ("mariadb", parse_mysql_url),
]


@pytest.mark.parametrize(("scheme", "read"), READERS)
@pytest.mark.parametrize("rest", UNREADABLE)
def test_the_error_names_no_part_of_the_url(scheme: str, read: Callable[[str], object], rest: str) -> None:
    with pytest.raises(ConfigurationException) as raised:
        read(f"{scheme}://{rest}")

    assert "URL-encoded" in str(raised.value)
    # The traceback too: a chained ValueError would show what the message hides
    assert MARKER not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(("scheme", "read"), READERS)
def test_an_encoded_password_is_read(scheme: str, read: Callable[[str], object]) -> None:
    built = read(f"{scheme}://reader:pa%2Fss%3Fw%23rd@db.example.com/shop")

    params = built if isinstance(built, dict) else built._connection_params
    assert params["password"] == "pa/ss?w#rd"  # noqa: S105 (the test value)
    assert params["host"] == "db.example.com"


@pytest.mark.parametrize("scheme", ["redshift", "postgresql"])
def test_redshift_decodes_an_encoded_user_and_password(scheme: str) -> None:
    # Measured on 0.2.3: the Redshift adapter signed in with the password "pa%40ss%2Fw%25rd"
    url = f"{scheme}://ana%40corp:pa%40ss%2Fw%25rd@cluster.example.com:5439/dev"
    params = RedshiftRepository(url)._connection_params

    assert params["user"] == "ana@corp"
    assert params["password"] == "pa@ss/w%rd"  # noqa: S105 (the test value)
    assert (params["host"], params["port"], params["database"]) == ("cluster.example.com", 5439, "dev")


def test_redshift_still_reads_an_unencoded_at_and_slash() -> None:
    params = RedshiftRepository("redshift://reader:pa@ss/word@cluster.example.com:5439/dev")._connection_params

    assert params["password"] == "pa@ss/word"  # noqa: S105 (the test value)
    assert (params["host"], params["port"], params["database"]) == ("cluster.example.com", 5439, "dev")


@pytest.mark.parametrize(
    ("password", "query", "parameters"),
    [
        ("pa@ss/word", "?sslmode=require&connect_timeout=5", {"sslmode": "require", "connect_timeout": "5"}),
        (
            "pa?ss#word",
            "?sslmode=verify-full&sslrootcert=/etc/ssl/redshift-ca.pem",
            {"sslmode": "verify-full", "sslrootcert": "/etc/ssl/redshift-ca.pem"},
        ),
        ("pa?ss#w@rd", "?connect_timeout=7", {"connect_timeout": "7"}),
    ],
    ids=["tls-and-timeout", "root-certificate", "timeout"],
)
def test_redshift_passes_the_query_string_to_libpq(password: str, query: str, parameters: dict[str, str]) -> None:
    # 0.2.5 read "?sslmode=require&connect_timeout=5" as part of the database name (#164).
    # The query string is what follows the host, so a raw @ / ? or # in the password still works
    params = RedshiftRepository(f"redshift://reader:{password}@cluster.example.com:5439/dev{query}")._connection_params

    assert params["password"] == password
    assert (params["host"], params["port"], params["database"]) == ("cluster.example.com", 5439, "dev")
    assert params.items() >= parameters.items()
