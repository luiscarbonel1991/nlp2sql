"""Configuration settings for nlp2sql."""

from enum import Enum
from typing import Any, Dict, Optional

from pydantic import ConfigDict, Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings

from ..core.row_limit import DEFAULT_MAX_ROWS, check_max_rows, parse_max_rows
from ..core.statement_timeout import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_SCHEMA_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    check_timeout_seconds,
)


class LogLevel(str, Enum):  # noqa: UP042 — StrEnum would change what str() returns
    """Log levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Settings(BaseSettings):
    """Application settings."""

    model_config = ConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Every field here is read somewhere: tests/test_settings_fields_are_read.py fails for one
    # that is not, and for one that docs/CONFIGURATION.md does not list.

    # General settings
    log_level: LogLevel = Field(default=LogLevel.INFO, validation_alias="NLP2SQL_LOG_LEVEL")
    # Most rows of an executed question, and the largest limit of the MCP tools; None (all) for no cap
    max_rows: int | None = Field(default=DEFAULT_MAX_ROWS, validation_alias="NLP2SQL_MAX_ROWS")

    # AI Provider settings
    openai_api_key: Optional[str] = Field(default=None)
    anthropic_api_key: Optional[str] = Field(default=None)
    google_api_key: Optional[str] = Field(default=None)
    azure_openai_api_key: Optional[str] = Field(default=None)
    azure_openai_endpoint: Optional[str] = Field(default=None)
    aws_access_key_id: Optional[str] = Field(default=None)
    aws_secret_access_key: Optional[str] = Field(default=None)
    aws_region: str = Field(default="us-east-1", validation_alias="AWS_DEFAULT_REGION")

    # Schema settings
    max_schema_tokens: int = Field(default=8000, validation_alias="NLP2SQL_MAX_SCHEMA_TOKENS")
    # Most tables of a schema that does not fit whole: up to 10 relevant ones, then tables
    # linked to them by a foreign key; 10 turns that fill off
    max_schema_tables: int = Field(default=20, ge=10, validation_alias="NLP2SQL_MAX_SCHEMA_TABLES")
    schema_cache_enabled: bool = Field(default=True, validation_alias="NLP2SQL_SCHEMA_CACHE_ENABLED")
    schema_refresh_interval_hours: int = Field(default=24, validation_alias="NLP2SQL_SCHEMA_REFRESH_HOURS")

    # Database time limits, in seconds; 0 sets none. Read when a repository is built
    # Of each connection attempt, per address, unless the URL sets one
    connect_timeout: int = Field(default=DEFAULT_CONNECT_TIMEOUT_SECONDS, validation_alias="NLP2SQL_CONNECT_TIMEOUT")
    # Of each statement that reads the schema (tables, columns, keys)
    schema_timeout: int = Field(default=DEFAULT_SCHEMA_TIMEOUT_SECONDS, validation_alias="NLP2SQL_SCHEMA_TIMEOUT")

    # Query generation settings
    default_temperature: float = Field(default=0.1, validation_alias="NLP2SQL_TEMPERATURE")
    default_max_tokens: int = Field(default=2000, validation_alias="NLP2SQL_MAX_TOKENS")
    max_examples: int = Field(default=5, validation_alias="NLP2SQL_MAX_EXAMPLES")
    max_prompt_examples: int = Field(default=3, validation_alias="NLP2SQL_MAX_PROMPT_EXAMPLES")
    # A second LLM call that reviews the generated SQL; deterministic checks always run
    llm_validation: bool = Field(default=False, validation_alias="NLP2SQL_LLM_VALIDATION")
    retry_attempts: int = Field(default=3, validation_alias="NLP2SQL_RETRY_ATTEMPTS")

    # Embedding settings
    # The provider itself is chosen in connect() (embedding_provider_type), not here
    embedding_model: str = Field(default="all-MiniLM-L6-v2", validation_alias="NLP2SQL_EMBEDDING_MODEL")
    openai_embedding_model: str = Field(
        default="text-embedding-3-small", validation_alias="NLP2SQL_OPENAI_EMBEDDING_MODEL"
    )

    @field_validator("openai_api_key", "anthropic_api_key", "google_api_key", mode="before")
    @classmethod
    def validate_api_keys(cls, v: Optional[str]) -> Optional[str]:
        """Validate API keys are not empty strings."""
        if v == "":
            return None
        return v

    @field_validator("max_rows", mode="before")
    @classmethod
    def validate_max_rows(cls, v: object) -> int | None:
        """NLP2SQL_MAX_ROWS: a whole number of 1 or more, or ``all`` for no cap.

        An empty value counts as unset, as for the API keys: an MCP client that expands an
        unset ``${NLP2SQL_MAX_ROWS}`` to nothing still starts the server. Every other value is
        a ValueError, so a bad one stops ``import nlp2sql`` with a ValidationError that names
        the variable (pydantic lets a TypeError of a validator escape as it is).
        """
        if isinstance(v, str):
            return DEFAULT_MAX_ROWS if not v.strip() else parse_max_rows(v)
        try:
            return check_max_rows(v, name="NLP2SQL_MAX_ROWS")
        except TypeError as error:
            raise ValueError(str(error)) from error

    @field_validator("max_schema_tables", mode="before")
    @classmethod
    def validate_max_schema_tables(cls, v: object) -> object:
        """An empty NLP2SQL_MAX_SCHEMA_TABLES counts as unset, as for NLP2SQL_MAX_ROWS.

        Every other value goes to the field as it is, which takes a whole number of 10 or more.
        """
        if isinstance(v, str) and not v.strip():
            return cls.model_fields["max_schema_tables"].default
        return v

    @field_validator("connect_timeout", "schema_timeout", mode="before")
    @classmethod
    def validate_timeouts(cls, v: object, info: ValidationInfo) -> int:
        """NLP2SQL_CONNECT_TIMEOUT and NLP2SQL_SCHEMA_TIMEOUT: whole seconds from 0 to one year.

        0 sets no limit. An empty value counts as unset, as for NLP2SQL_MAX_ROWS. Every other
        value, such as -1, 1.5 or 10s, is a ValueError, so a bad one stops ``import nlp2sql``
        with a ValidationError that names the variable.
        """
        field = cls.model_fields[info.field_name]
        name = str(field.validation_alias)
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return field.default
            if not (text.isascii() and text.isdigit()):
                raise ValueError(f"{name} must be a whole number of seconds from 0 to {MAX_TIMEOUT_SECONDS}; got {v!r}")
            v = int(text)
        try:
            return check_timeout_seconds(v, name=name)
        except TypeError as error:
            raise ValueError(str(error)) from error

    def get_provider_config(self, provider: str) -> Dict[str, Any]:
        """Get configuration for specific provider."""
        from ..core.provider_config import ProviderConfig

        default_models = ProviderConfig.DEFAULT_MODELS
        configs = {
            "openai": {
                "api_key": self.openai_api_key,
                "model": default_models["openai"],
                "max_tokens": self.default_max_tokens,
                "temperature": self.default_temperature,
            },
            "anthropic": {
                "api_key": self.anthropic_api_key,
                "model": default_models["anthropic"],
                "max_tokens": self.default_max_tokens,
                "temperature": self.default_temperature,
            },
            "gemini": {
                "api_key": self.google_api_key,
                "model": default_models["gemini"],
                "max_tokens": self.default_max_tokens,
                "temperature": self.default_temperature,
            },
            "bedrock": {
                "access_key_id": self.aws_access_key_id,
                "secret_access_key": self.aws_secret_access_key,
                "region": self.aws_region,
                "model": "anthropic.claude-v2",
                "max_tokens": self.default_max_tokens,
                "temperature": self.default_temperature,
            },
            "azure_openai": {
                "api_key": self.azure_openai_api_key,
                "endpoint": self.azure_openai_endpoint,
                "model": "gpt-4o",
                "max_tokens": self.default_max_tokens,
                "temperature": self.default_temperature,
            },
        }
        return configs.get(provider, {})

    def build_provider_config(self, provider: str) -> "ProviderConfig":
        """Build a ProviderConfig from settings for a specific provider.

        This bridges the settings layer with the core ProviderConfig entity,
        enabling the factory functions to use settings as the default config source.
        """
        from ..core.provider_config import ProviderConfig

        raw = self.get_provider_config(provider)
        if not raw:
            return ProviderConfig(provider=provider)

        return ProviderConfig(
            provider=provider,
            api_key=raw.get("api_key"),
            model=raw.get("model"),
            max_tokens=raw.get("max_tokens"),
            temperature=raw.get("temperature"),
        )


# Global settings instance
settings = Settings()
