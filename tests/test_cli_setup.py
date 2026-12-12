"""`nlp2sql setup` prints a DATABASE_URL to complete, and never asks for or prints a password.

Measured on 0.2.3: setup asked for the password with hidden input, then printed it in clear
text after "Connection string:" and in the export line, where it stayed in the terminal's
scrollback. The user name and the password went into the URL as typed: with the password
pa@ss/word the PostgreSQL adapter read host "ss" and password "pa".
"""

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import click
import pytest
from click.testing import CliRunner, Result

from nlp2sql import ProviderConfig
from nlp2sql.adapters.mysql_repository import parse_mysql_url
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.cli import cli

# Answers: skip the API key test, configure a database, then the database prompts
SETUP_ANSWERS = "n\ny\n{db_type}\n{host}\n{port}\n{user}\n{database}\n"
# Where the printed URL has the password, for the user to replace
PLACEHOLDER = "<password>"
CONNECTION_LINE = re.compile(r"^Note: Connection string: (\S+)$", re.MULTILINE)
EXPORT_LINE = re.compile(r"^   export DATABASE_URL='(\S+)'$", re.MULTILINE)
EXPORT_COMMAND = re.compile(r"^   (export DATABASE_URL=.*)$", re.MULTILINE)
# "   @ as %40, / as %2F, ..." under the hint
ENCODING = re.compile(r"(\S) as (%[0-9A-F]{2})")
HINT = "Hint: Percent-encode these characters in the password:\n"

# Each adapter's URL parser, by the scheme setup writes
READERS: dict[str, Callable[[str], dict[str, Any]]] = {
    "postgresql": lambda url: PostgreSQLRepository(url)._connection_params,
    "redshift": lambda url: RedshiftRepository(url)._connection_params,
    "mysql": parse_mysql_url,
    "mariadb": parse_mysql_url,
}
DEFAULT_PORTS = {"postgresql": 5432, "redshift": 5439, "mysql": 3306, "mariadb": 3306}

PASSWORDS = {
    "the issue's example": "pa@ss/word",
    "every printable character": "".join(chr(code) for code in range(33, 127)) + " x",
}
# The user pastes the export line into a shell like this one
POSIX_SHELL = shutil.which("sh")


def _run_setup(
    monkeypatch: pytest.MonkeyPatch,
    db_type: str,
    *,
    host: str = "db.example.com",
    user: str = "analyst",
    database: str = "warehouse",
) -> Result:
    # The database step is offered only when a provider key is set; the key test is declined
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    answers = SETUP_ANSWERS.format(db_type=db_type, host=host, port="", user=user, database=database)
    return CliRunner().invoke(cli, ["setup"], input=answers)


def _hint_encodings(output: str) -> dict[str, str]:
    """The characters the hint says to percent-encode, and how."""
    assert HINT in output, output
    return dict(ENCODING.findall(output.split(HINT, 1)[1].splitlines()[0]))


@pytest.mark.parametrize(
    ("db_type", "expected_url"),
    [
        ("postgresql", "postgresql://analyst:<password>@db.example.com:5432/warehouse"),
        ("redshift", "redshift://analyst:<password>@db.example.com:5439/warehouse"),
        ("mysql", "mysql://analyst:<password>@db.example.com:3306/warehouse"),
        ("mariadb", "mariadb://analyst:<password>@db.example.com:3306/warehouse"),
    ],
)
def test_setup_prints_the_url_with_a_placeholder_for_the_password(
    monkeypatch: pytest.MonkeyPatch, db_type: str, expected_url: str
) -> None:
    result = _run_setup(monkeypatch, db_type)

    assert result.exit_code == 0, result.output
    assert f"Note: Connection string: {expected_url}\n" in result.output
    assert f"   export DATABASE_URL='{expected_url}'\n" in result.output
    # The database name is the prompt after the user name: no password prompt between them
    assert "Username: analyst\nDatabase name: warehouse\n" in result.output
    assert "Password" not in result.output


def test_setup_never_asks_for_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[tuple[str, bool]] = []
    prompt = click.prompt

    def recording_prompt(text: str, *args: object, **kwargs: object) -> object:
        prompts.append((text, bool(kwargs.get("hide_input"))))
        return prompt(text, *args, **kwargs)

    monkeypatch.setattr(click, "prompt", recording_prompt)

    result = _run_setup(monkeypatch, "postgresql")

    assert result.exit_code == 0, result.output
    assert [text for text, _ in prompts] == ["Select database type", "Host", "Port", "Username", "Database name"]
    assert not [text for text, hidden in prompts if hidden]


def test_setup_hint_lists_the_characters_to_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_setup(monkeypatch, "postgresql")

    assert result.exit_code == 0, result.output
    encodings = _hint_encodings(result.output)
    assert set(encodings) == set("@/?#%[]'")
    assert all(encoded == quote(character, safe="") for character, encoded in encodings.items())


@pytest.mark.skipif(POSIX_SHELL is None, reason="needs a POSIX shell")
@pytest.mark.parametrize("db_type", READERS)
def test_the_export_line_keeps_the_password_through_the_shell(monkeypatch: pytest.MonkeyPatch, db_type: str) -> None:
    # In double quotes the shell turned the password Summer$2024 into Summer024
    password = PASSWORDS["every printable character"]
    result = _run_setup(monkeypatch, db_type, user="ana@corp", database="shop")
    assert result.exit_code == 0, result.output
    encodings = _hint_encodings(result.output)
    encoded = "".join(encodings.get(character, character) for character in password)
    export = EXPORT_COMMAND.search(result.output).group(1).replace(PLACEHOLDER, encoded)

    shell = subprocess.run(  # noqa: S603 (runs the line setup prints)
        [POSIX_SHELL, "-c", f'{export}\nprintf %s "$DATABASE_URL"'],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "")},
        check=False,
    )
    assert shell.returncode == 0, shell.stderr
    params = READERS[db_type](shell.stdout)

    assert (params["user"], params["password"], params["database"]) == ("ana@corp", password, "shop")


@pytest.mark.parametrize("encoding", ["whole password", "only what the hint lists"])
@pytest.mark.parametrize("password", list(PASSWORDS.values()), ids=list(PASSWORDS))
@pytest.mark.parametrize("db_type", READERS)
def test_each_adapter_reads_back_the_url_setup_prints(
    monkeypatch: pytest.MonkeyPatch, db_type: str, password: str, encoding: str
) -> None:
    result = _run_setup(monkeypatch, db_type, host="db.example.com", user="ana@corp", database="shop")
    assert result.exit_code == 0, result.output
    printed_url = EXPORT_LINE.search(result.output).group(1)
    assert CONNECTION_LINE.search(result.output).group(1) == printed_url
    assert printed_url.startswith(f"{db_type}://ana%40corp:{PLACEHOLDER}@")

    if encoding == "whole password":
        encoded = quote(password, safe="")
    else:
        encodings = _hint_encodings(result.output)
        encoded = "".join(encodings.get(character, character) for character in password)
    params = READERS[db_type](printed_url.replace(PLACEHOLDER, encoded))

    assert params["host"] == "db.example.com"
    assert params["port"] == DEFAULT_PORTS[db_type]
    assert params["user"] == "ana@corp"
    assert params["password"] == password
    assert params["database"] == "shop"


def test_setup_encodes_a_user_name_with_a_colon(monkeypatch: pytest.MonkeyPatch) -> None:
    # Federated Redshift users look like IAM:alice; the first : ends the user name in a URL
    result = _run_setup(monkeypatch, "redshift", user="IAM:alice")

    assert result.exit_code == 0, result.output
    printed_url = EXPORT_LINE.search(result.output).group(1)
    assert printed_url == "redshift://IAM%3Aalice:<password>@db.example.com:5439/warehouse"
    params = READERS["redshift"](printed_url.replace(PLACEHOLDER, "secret"))
    assert (params["user"], params["password"]) == ("IAM:alice", "secret")


def test_setup_rejects_databases_without_an_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")

    result = CliRunner().invoke(cli, ["setup"], input="n\ny\nsqlite\npostgresql\n\n\nu\nd\n")

    assert result.exit_code == 0, result.output
    assert "sqlite" not in result.output.split("Connection string:")[-1]
    assert "postgresql://u:<password>@localhost:5432/d" in result.output


def test_setup_without_a_provider_key_stops_before_the_database_step(monkeypatch: pytest.MonkeyPatch) -> None:
    # docs/CONFIGURATION.md says so, and names these variables
    for variable in ProviderConfig.API_KEY_ENV_VARS.values():
        monkeypatch.delenv(variable, raising=False)

    result = CliRunner().invoke(cli, ["setup"], input="n\ny\n")

    assert result.exit_code == 0, result.output
    assert sorted(ProviderConfig.API_KEY_ENV_VARS.values()) == ["ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"]
    assert all(f"   export {variable}=" in result.output for variable in ProviderConfig.API_KEY_ENV_VARS.values())
    assert "database connection" not in result.output
    assert "Database Configuration" not in result.output
