"""General-purpose helper utilities."""

from typing import Any, Optional

from ..config.settings import settings


def first_not_none(*values: Any) -> Optional[Any]:
    """Return the first value that is not None.

    Useful for layered config resolution where 0, 0.0, and ""
    are valid values that should not be skipped.
    """
    for v in values:
        if v is not None:
            return v
    return None


def resolve_max_tokens(*, provider: int | None, question: int | None = None) -> tuple[str, int]:
    """The response budget of one LLM call, and where it came from: ``(source, max_tokens)``.

    The value given for the question, then the one the provider was configured with
    (``ProviderConfig``, or the adapter's constructor), then ``NLP2SQL_MAX_TOKENS``. A value
    of 0 counts as not given. The source is "question", "provider" or "settings".

    The query service resolves the budget of a question, and of ``explain()``, with it. The
    built-in adapters resolve the budget of the LLM review with it: the review has no value
    of its own, so it gets the budget of a question asked without one.
    """
    if question:
        return "question", question
    if provider:
        return "provider", provider
    return "settings", settings.default_max_tokens
