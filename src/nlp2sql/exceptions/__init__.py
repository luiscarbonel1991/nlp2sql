"""Custom exceptions for nlp2sql library."""

from typing import Any, Dict, Optional


class NLP2SQLException(Exception):
    """Base exception for nlp2sql library."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details = details or {}


class SchemaException(NLP2SQLException):
    """Exception related to schema operations."""

    pass


class ProviderException(NLP2SQLException):
    """Exception related to AI provider operations."""

    pass


class TokenLimitException(ProviderException):
    """Exception when token limit is exceeded."""

    def __init__(self, message: str, tokens_used: int, max_tokens: int):
        super().__init__(message, {"tokens_used": tokens_used, "max_tokens": max_tokens})
        self.tokens_used = tokens_used
        self.max_tokens = max_tokens


class ProviderAuthenticationError(ProviderException):
    """The provider rejected the credentials (HTTP 401/403). Retrying cannot help."""

    pass


class ProviderRequestError(ProviderException):
    """The provider rejected the request itself (other 4xx), e.g. an unknown model."""

    pass


class ProviderRateLimitError(ProviderException):
    """The provider throttled the request (HTTP 429). Transient: retried."""

    pass


class ProviderUnavailableError(ProviderException):
    """Timeout, connection failure or provider-side error (408/409/5xx). Transient: retried."""

    pass


class ProviderResponseFormatError(ProviderException):
    """The model answered, but not with the expected JSON object with a ``sql`` field.

    Retried once, immediately. ``details["tokens_used"]`` holds the tokens of every attempt.
    """

    pass


class QueryGenerationException(NLP2SQLException):
    """Exception during query generation."""

    pass


class SchemaNotFoundException(SchemaException, QueryGenerationException):
    """The schema does not exist, or the user may not open it (MySQL and MariaDB).

    The message names the schemas that do exist, listed in ``details["available_schemas"]``
    when they could be read. It is also a QueryGenerationException: in 0.2.3, ``connect()``
    raised that for a MySQL URL whose database does not exist, and code that catches it
    keeps working.
    """

    pass


class OptimizationException(NLP2SQLException):
    """Exception during query optimization."""

    pass


class CacheException(NLP2SQLException):
    """Exception related to cache operations."""

    pass


class ValidationException(NLP2SQLException):
    """Exception during validation."""

    pass


class ConfigurationException(NLP2SQLException):
    """Exception related to configuration."""

    pass


class SecurityException(NLP2SQLException):
    """Exception for security-related violations (e.g., unsafe SQL queries)."""

    pass
