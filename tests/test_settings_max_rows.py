"""NLP2SQL_MAX_ROWS, the row cap of executed questions and the ceiling of the MCP tools (#160).

A whole number of 1 or more, or ``all`` for no cap. An empty value counts as unset, as for
the API keys. Any other value is a ValidationError that names the variable, which stops
``import nlp2sql`` like every other numeric setting.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from nlp2sql.config.settings import Settings

VARIABLE = "NLP2SQL_MAX_ROWS"


def _settings(monkeypatch: pytest.MonkeyPatch, value: str | None) -> Settings:
    if value is None:
        monkeypatch.delenv(VARIABLE, raising=False)
    else:
        monkeypatch.setenv(VARIABLE, value)
    return Settings(_env_file=None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 1000),
        ("", 1000),
        ("   ", 1000),
        ("all", None),
        ("ALL", None),
        (" All ", None),
        ("250", 250),
        ("1", 1),
        ("0001000", 1000),
    ],
    ids=["unset", "empty", "spaces", "all", "upper", "padded", "number", "one", "leading-zeros"],
)
def test_the_values_it_takes(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: int | None) -> None:
    assert _settings(monkeypatch, value).max_rows == expected


@pytest.mark.parametrize(
    "value", ["0", "-5", "1.5", "1e3", "1,000", "1_000", "none", "unlimited", "abc", str(2**63 - 1)]
)
def test_another_value_is_an_error_that_names_the_variable(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    with pytest.raises(ValidationError, match=VARIABLE):
        _settings(monkeypatch, value)


def test_the_cli_can_tell_a_value_of_the_environment_from_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "max_rows" not in _settings(monkeypatch, None).model_fields_set
    assert "max_rows" in _settings(monkeypatch, "1000").model_fields_set


@pytest.mark.parametrize(("value", "expected"), [(500, 500), (None, None)])
def test_a_value_given_in_code_goes_by_the_variable_name(value: int | None, expected: int | None) -> None:
    assert Settings(_env_file=None, NLP2SQL_MAX_ROWS=value).max_rows == expected


@pytest.mark.parametrize("value", [True, 1.5, 0])
def test_a_bad_value_in_code_is_a_validation_error_too(value: object) -> None:
    # pydantic lets a TypeError of a validator escape as it is: True must not
    with pytest.raises(ValidationError, match=VARIABLE):
        Settings(_env_file=None, NLP2SQL_MAX_ROWS=value)


def test_a_dotenv_file_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("NLP2SQL_MAX_ROWS=all\n", encoding="utf-8")
    monkeypatch.delenv(VARIABLE, raising=False)
    monkeypatch.chdir(tmp_path)

    assert Settings().max_rows is None
