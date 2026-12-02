"""Every field of Settings has to change something.

A field nobody reads is a promise the library does not keep: its environment variable can be
set, documented and copied into configurations, and nothing happens. Thirteen such fields
were removed in 0.2.0rc23; these tests stop the next one.
"""

import re
from pathlib import Path

import pytest

from nlp2sql.config.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "nlp2sql"
SETTINGS_FILE = PACKAGE / "config" / "settings.py"
CONFIGURATION = ROOT / "docs" / "CONFIGURATION.md"

# Fields that carry a provider key: documented with the providers, under their usual names
PROVIDER_KEY_FIELDS = {"openai_api_key", "anthropic_api_key", "google_api_key"}
# Read only by Settings.get_provider_config() for providers that have no adapter yet.
# Whether they stay is decided with Azure support, in issue #74
FIELDS_OF_PROVIDERS_WITHOUT_AN_ADAPTER = {
    "azure_openai_api_key",
    "azure_openai_endpoint",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_region",
}


def code_outside_settings() -> str:
    return "\n".join(
        source.read_text(encoding="utf-8") for source in sorted(PACKAGE.rglob("*.py")) if source != SETTINGS_FILE
    )


def environment_variable(field: str) -> str:
    alias = Settings.model_fields[field].validation_alias
    return alias if isinstance(alias, str) else field.upper()


def test_settings_has_fields() -> None:
    assert "max_schema_tokens" in Settings.model_fields


@pytest.mark.parametrize("field", sorted(Settings.model_fields))
def test_a_settings_field_is_read(field: str) -> None:
    read_by_the_package = re.search(rf"\bsettings\.{field}\b", code_outside_settings()) is not None
    read_by_settings = re.search(rf"\bself\.{field}\b", SETTINGS_FILE.read_text(encoding="utf-8")) is not None

    assert read_by_the_package or read_by_settings, (
        f"Settings.{field} ({environment_variable(field)}) is read by no code: setting it changes nothing. "
        "Use it or remove it"
    )


@pytest.mark.parametrize(
    "field", sorted(set(Settings.model_fields) - PROVIDER_KEY_FIELDS - FIELDS_OF_PROVIDERS_WITHOUT_AN_ADAPTER)
)
def test_a_settings_variable_is_documented(field: str) -> None:
    variable = environment_variable(field)

    assert f"`{variable}`" in CONFIGURATION.read_text(encoding="utf-8"), (
        f"{variable} is read by the code and is not in docs/CONFIGURATION.md"
    )


def test_an_unknown_variable_in_a_dotenv_file_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A .env written for an older release may still carry a removed variable: it must not fail."""
    (tmp_path / ".env").write_text("NLP2SQL_CACHE_ENABLED=true\nREDIS_URL=redis://localhost\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    loaded = Settings()

    assert not hasattr(loaded, "cache_enabled")
    assert not hasattr(loaded, "redis_url")
