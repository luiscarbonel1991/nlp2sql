"""The URL `nlp2sql setup` prints connects to MySQL 8.4 and MariaDB 11.4 once the password is put in.

Setup prints the URL with <password> in place of the password (#130). The test user cannot
create accounts on these servers, so its password has nothing to encode here;
tests/test_cli_setup.py reads a user name with @ and a password with every character the
setup hint lists through the MySQL URL parser.
"""

import re
from urllib.parse import quote, urlsplit

import pytest
from click.testing import CliRunner, Result

from nlp2sql import ProviderConfig
from nlp2sql.cli import cli

pytestmark = pytest.mark.integration

EXPORT_LINE = re.compile(r"^   export DATABASE_URL='(\S+)'$", re.MULTILINE)


def _validate(monkeypatch: pytest.MonkeyPatch, database_url: str) -> Result:
    """`nlp2sql validate` with DATABASE_URL set and no provider key, so no provider is called."""
    for variable in ProviderConfig.API_KEY_ENV_VARS.values():
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("DATABASE_URL", database_url)
    return CliRunner().invoke(cli, ["validate"])


@pytest.mark.usefixtures("isolated_caches")
def test_the_url_setup_prints_connects_once_the_password_is_put_in(
    mysql_available: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = urlsplit(mysql_available)
    # setup offers the database step only when a provider key is set; the key test is declined
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    answers = f"n\ny\n{server.scheme}\n{server.hostname}\n{server.port}\n{server.username}\n{server.path[1:]}\n"
    setup = CliRunner().invoke(cli, ["setup"], input=answers)
    assert setup.exit_code == 0, setup.output
    printed_url = EXPORT_LINE.search(setup.output).group(1)
    assert printed_url.startswith(f"{server.scheme}://{server.username}:<password>@")

    signed_in = _validate(monkeypatch, printed_url.replace("<password>", quote(server.password, safe="")))
    # The server checks the password: the same URL with another one is refused
    refused = _validate(monkeypatch, printed_url.replace("<password>", "not-the-password"))

    assert signed_in.exit_code == 0, signed_in.output
    assert "[OK] Database connection: Success" in signed_in.output
    assert refused.exit_code == 1, refused.output
    assert "[ERROR] Database connection" in refused.output
