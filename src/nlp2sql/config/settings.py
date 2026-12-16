"""Configuration settings for nlp2sql."""

from enum import Enum
from typing import Any, Dict, Optional

from pydantic import ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings

from ..core.row_limit import DEFAULT_MAX_ROWS, check_max_rows, parse_max_rows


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
    schema_cache_enabled: bool = Field(default=True, validation_alias="NLP2SQL_SCHEMA_CACHE_ENABLED")
    schema_refresh_interval_hours: int = Field(default=24, validation_alias="NLP2SQL_SCHEMA_REFRESH_HOURS")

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
