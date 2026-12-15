"""Anthropic Claude adapter for query generation."""

import asyncio
import json
from typing import Any, Dict, Optional

import anthropic
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from ..config.settings import settings
from ..core.provider_config import ProviderConfig
from ..exceptions import ProviderException, ProviderRequestError, ProviderResponseFormatError, TokenLimitException
from ..ports.ai_provider import AIProviderPort, AIProviderType, QueryContext, QueryResponse, validation_unavailable
from ..utils.helpers import first_not_none, resolve_max_tokens
from ..utils.logger import get_logger
from ..utils.semantic_prompt import format_semantic_context_lines, format_sql_intent_plan_lines
from ._provider_errors import (
    RAISE_MAX_TOKENS,
    TRANSIENT_PROVIDER_ERRORS,
    call_with_format_retry,
    classify_provider_error,
)
from ._provider_validation import validation_from_json

logger = get_logger(__name__)

# Maximum input tokens per model. A dated snapshot id resolves through the
# longest key that is a prefix of it, so no key may be a prefix of another key
# with a different window (a family key such as "claude-opus-4" would be wrong).
CONTEXT_LIMITS: Dict[str, int] = {
    # Every model Anthropic's deprecations page lists as active or deprecated on
    # the Claude API, with its window from the context windows page (both read
    # on 2026-12-13). 1M is the default on these models: no beta header.
    "claude-fable-5-2": 1_000_000,
    "claude-fable-5-1": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-mythos-5-2": 1_000_000,
    "claude-mythos-5-1": 1_000_000,
    "claude-mythos-5": 1_000_000,
    "claude-mythos-preview": 1_000_000,  # deprecated
    "claude-opus-5-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    # 200K; their dated snapshot ids resolve by prefix.
    "claude-haiku-4-5": 200_000,
    "claude-opus-4-5": 200_000,  # deprecated, retires 2027-01-22
    # Retired models, kept so users who pin one keep an accurate budget.
    "claude-sonnet-4-20250514": 200_000,
    "claude-opus-4-20250514": 200_000,
    "claude-3-7-sonnet-20250219": 200_000,
    "claude-3-5-sonnet-20241022": 200_000,
    "claude-3-5-haiku-20241022": 200_000,
    "claude-3-opus-20240229": 200_000,
    "claude-3-sonnet-20240229": 200_000,
    "claude-3-haiku-20240307": 200_000,
    "claude-2.1": 200_000,
    "claude-2.0": 100_000,
}
# Assumed for a model not in CONTEXT_LIMITS: every Claude model since 2.1 has at
# least a 200K window.
DEFAULT_CONTEXT_LIMIT = 200_000

# Stop reasons that nlp2sql's requests cannot get back: they carry no tools and no stop
# sequences. Such a turn is not an answer, and the same request would not change it.
_UNEXPECTED_STOP_REASONS = frozenset({"pause_turn", "tool_use", "stop_sequence"})


class AnthropicAdapter(AIProviderPort):
    """Anthropic Claude adapter for natural language to SQL generation.

    Sampling parameters (``temperature``, ``top_p``, ``top_k``) are never sent:
    Claude 4.7+ models reject non-default values with HTTP 400 and the
    ``anthropic`` SDK removes the keywords in 1.0. A ``temperature`` passed to
    the constructor is kept for backward compatibility but not forwarded.
    """

    DEFAULT_MODEL = ProviderConfig.DEFAULT_MODELS["anthropic"]
    DEFAULT_MAX_TOKENS = 2000
    DEFAULT_TEMPERATURE = 0.1

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ):
        self.api_key = api_key or settings.anthropic_api_key
        if not self.api_key:
            raise ProviderException("Anthropic API key is required")

        self.model = model or self.DEFAULT_MODEL
        self.max_tokens = first_not_none(max_tokens, self.DEFAULT_MAX_TOKENS)
        self.temperature = first_not_none(temperature, self.DEFAULT_TEMPERATURE)
        # What the caller configured, apart from the defaults: the query service asks for it
        self._given_max_tokens = max_tokens
        self._given_temperature = temperature
        self._max_context_size = self._resolve_context_limit(self.model)
        # Named in the TokenLimitExceptions, the places where the assumed window changes a result
        self._context_limit_assumed = not self._in_context_table(self.model)

        if temperature is not None:
            # INFO, not WARNING: one temperature may be set for every provider (--temperature).
            logger.info(
                "Anthropic adapter does not forward temperature (rejected by Claude 4.7+ models)",
                model=self.model,
                temperature=temperature,
            )

        # The SDK's sync client, called in a worker thread: the async client keeps keep-alive
        # connections bound to the event loop that opened them, so one adapter used from a
        # second event loop failed with "Event loop is closed" (issue #66).
        self.client = anthropic.Anthropic(api_key=self.api_key)

        logger.debug(
            "Provider configured",
            provider="anthropic",
            model=self.model,
            max_tokens=self.max_tokens,
            context_limit=self._max_context_size,
        )

    @property
    def provider_type(self) -> AIProviderType:
        return AIProviderType.ANTHROPIC

    @property
    def default_max_tokens(self) -> int | None:
        """The ``max_tokens`` given to the constructor; None when the default was taken."""
        return self._given_max_tokens

    @property
    def default_temperature(self) -> float | None:
        """The ``temperature`` given to the constructor; None when the default was taken."""
        return self._given_temperature

    @staticmethod
    def _in_context_table(model: str) -> bool:
        """Whether CONTEXT_LIMITS gives ``model`` its window, by exact match or by prefix."""
        return any(model.startswith(key) for key in CONTEXT_LIMITS)

    @staticmethod
    def _resolve_context_limit(model: str) -> int:
        """Exact match, then longest model-family prefix, then the assumed DEFAULT_CONTEXT_LIMIT."""
        if model in CONTEXT_LIMITS:
            return CONTEXT_LIMITS[model]
        matches = [key for key in CONTEXT_LIMITS if model.startswith(key)]
        if matches:
            family = max(matches, key=len)
            logger.debug(
                "Resolved context limit by model family",
                model=model,
                family=family,
                context_limit=CONTEXT_LIMITS[family],
            )
            return CONTEXT_LIMITS[family]
        # INFO, not WARNING: a model missing from the table usually works, and the limit
        # only matters when it refuses a prompt, whose TokenLimitException names the assumption.
        logger.info(
            f"Anthropic model is not in nlp2sql's context table; assuming a {DEFAULT_CONTEXT_LIMIT}-token "
            "context window for the prompt size check",
            model=model,
            context_limit=DEFAULT_CONTEXT_LIMIT,
        )
        return DEFAULT_CONTEXT_LIMIT

    def get_token_count(self, text: str) -> int:
        """Estimate token count for Claude models."""
        # Claude uses similar tokenization to GPT models
        # Rough estimation: ~4 characters per token
        return len(text) // 4

    def get_max_context_size(self) -> int:
        """Get maximum input context size for the model."""
        return self._max_context_size

    async def _create_message(
        self, *, system: str, messages: list[dict[str, str]], max_tokens: int
    ) -> anthropic.types.Message:
        return await asyncio.to_thread(
            self.client.messages.create, model=self.model, max_tokens=max_tokens, system=system, messages=messages
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry=retry_if_exception_type(TRANSIENT_PROVIDER_ERRORS),
        reraise=True,
    )
    async def generate_query(self, context: QueryContext) -> QueryResponse:
        """Generate SQL query using Claude."""
        try:
            # Validate token count
            await self._validate_token_count(context)

            # Build prompt
            prompt = self._build_prompt(context)
            system_prompt = self._get_system_prompt(context.database_type)

            # Create messages
            messages = [{"role": "user", "content": prompt}]

            # Call Claude API (no sampling parameters: see class docstring); malformed
            # output is asked for again once
            generation = await call_with_format_retry(
                lambda: self._create_message(
                    max_tokens=context.max_tokens,
                    system=system_prompt,
                    messages=messages,
                ),
                lambda response: self._parse_response(response, max_tokens=context.max_tokens),
                self._total_tokens,
                provider=self.provider_type.value,
            )
            response, result = generation.response, generation.result

            # Create QueryResponse
            metadata = {
                "model": self.model,
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "stop_reason": getattr(response, "stop_reason", None),
                "format_retries": generation.format_retries,
            }

            # Include raw response if available
            if "_raw_response" in result:
                metadata["raw_response"] = result.pop("_raw_response")

            return QueryResponse(
                sql=result["sql"],
                explanation=result.get("explanation", ""),
                confidence=result.get("confidence", 0.8),
                tokens_used=generation.tokens_used,
                provider=self.provider_type.value,
                metadata=metadata,
            )

        except Exception as e:
            logger.error("Anthropic query generation failed", error=str(e), error_type=type(e).__name__)
            error = classify_provider_error(e, f"Anthropic query generation failed: {e!s}")
            if error is e:
                raise
            raise error from e

    def _build_prompt(self, context: QueryContext) -> str:
        """Build prompt for query generation."""
        prompt_parts = []
        metadata = context.metadata or {}

        # Add context
        prompt_parts.append(f"Database Type: {context.database_type}")
        prompt_parts.append(f"Question: {context.question}")

        intent_context = metadata.get("intent_context")
        if isinstance(intent_context, dict):
            prompt_parts.append("Intent Context:")
            prompt_parts.append(f"- Intent: {intent_context.get('intent', 'unknown')}")
            if intent_context.get("metrics"):
                prompt_parts.append(f"- Metrics: {', '.join(intent_context['metrics'])}")
            if intent_context.get("dimensions"):
                prompt_parts.append(f"- Dimensions: {', '.join(intent_context['dimensions'])}")
            if intent_context.get("time_grains"):
                prompt_parts.append(f"- Time grains: {', '.join(intent_context['time_grains'])}")
            if intent_context.get("filters"):
                prompt_parts.append(f"- Filters: {', '.join(intent_context['filters'])}")
            if intent_context.get("expected_operations"):
                prompt_parts.append(f"- Expected operations: {', '.join(intent_context['expected_operations'])}")

        semantic_context = metadata.get("semantic_context")
        if isinstance(semantic_context, dict) and semantic_context:
            prompt_parts.extend(format_semantic_context_lines(semantic_context))

        sql_intent_plan = metadata.get("sql_intent_plan")
        if isinstance(sql_intent_plan, dict) and sql_intent_plan:
            prompt_parts.extend(format_sql_intent_plan_lines(sql_intent_plan))

        # Add schema context
        if context.schema_context:
            prompt_parts.append(f"Database Schema:\n{context.schema_context}")

        # Add examples
        if context.examples:
            prompt_parts.append("Examples:")
            for i, example in enumerate(context.examples[: settings.max_prompt_examples], 1):
                prompt_parts.append(f"Example {i}:")
                prompt_parts.append(f"Question: {example['question']}")
                prompt_parts.append(f"SQL: {example['sql']}")
                example_metadata = example.get("metadata", {})
                if isinstance(example_metadata, dict):
                    tables = example_metadata.get("tables")
                    if tables:
                        prompt_parts.append(f"Tables: {', '.join(tables)}")
                prompt_parts.append("")

        # Add instructions
        prompt_parts.append("Instructions:")
        prompt_parts.append(f"1. Generate a {context.database_type} SQL query that answers the question")
        prompt_parts.append(
            "2. Use EXACT column names as listed in the schema above. "
            "NEVER abbreviate, shorten, or infer column names. "
            "If a column is not explicitly listed in the schema, DO NOT use it."
        )
        prompt_parts.append("3. Follow SQL best practices and optimize for performance")
        prompt_parts.append("4. Include appropriate JOINs, WHERE clauses, and ORDER BY if needed")
        prompt_parts.append("5. Return the response in JSON format with 'sql', 'explanation', and 'confidence' fields")

        return "\n".join(prompt_parts)

    def _get_system_prompt(self, database_type: str) -> str:
        """Get system prompt for the database type."""
        base_prompt = """You are an expert SQL query generator specializing in converting natural language questions into accurate, optimized SQL queries.

You MUST respond with valid JSON only. No additional text, no markdown, no explanations outside the JSON.

Your response must be a valid JSON object with exactly these fields:
{
  "sql": "your SQL query here",
  "explanation": "brief explanation of the query",
  "confidence": 0.8
}

Ensure the JSON is properly formatted with no syntax errors. Escape any quotes inside strings properly."""

        from ..core.database_prompts import get_database_hint

        specific_prompt = get_database_hint(database_type)

        return f"{base_prompt} {specific_prompt}"

    def _check_stop_reason(self, response: anthropic.types.Message, max_tokens: int) -> None:
        """Raise the final error of a turn that did not end with a complete answer.

        None of these is asked for again: the same request would stop the same way. Stop
        reasons are compared as strings, as old SDKs do not list the newer ones.
        ``max_tokens`` is the request's.
        """
        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "max_tokens":
            # An answer cut at max_tokens would be cut again, so it is not retried.
            raise ProviderException(f"Response truncated at max_tokens (stop_reason=max_tokens); {RAISE_MAX_TOKENS}")
        if stop_reason == "model_context_window_exceeded":
            # Claude 4.5+: the prompt and the answer filled the window (for generation, Anthropic
            # counted more prompt tokens than _validate_token_count estimated). The same prompt
            # leaves the same room, and raising max_tokens does not help. The numbers mean what
            # they mean in the estimate's error: the prompt's tokens, and the window minus the
            # answer's budget.
            input_tokens = getattr(getattr(response, "usage", None), "input_tokens", 0) or 0
            raise TokenLimitException(
                "Claude reached the model's context window before finishing the answer "
                f"(stop_reason=model_context_window_exceeded, {input_tokens} input tokens); "
                "send a smaller prompt, for example with a lower NLP2SQL_MAX_SCHEMA_TOKENS, "
                f"or use a model with a larger context window{self._assumed_window_note()}",
                tokens_used=input_tokens,
                max_tokens=self.get_max_context_size() - max_tokens,
            )
        if stop_reason == "refusal":
            raise ProviderRequestError("Claude declined to answer (stop_reason=refusal)")
        if stop_reason in _UNEXPECTED_STOP_REASONS:
            raise ProviderException(
                f"Claude stopped with stop_reason={stop_reason}, which nlp2sql does not expect: "
                "it sends no tools and no stop sequences"
            )

    def _assumed_window_note(self) -> str:
        """Say, after a TokenLimitException's text, that the window was assumed, if it was.

        Both TokenLimitExceptions (the estimate before the call and the context-window stop)
        compute their limit from the window, so both name the assumption for a model that is
        not in CONTEXT_LIMITS. Empty for a listed model.
        """
        if not getattr(self, "_context_limit_assumed", False):
            return ""
        window = self.get_max_context_size()
        return f" ({self.model} is not in nlp2sql's context table; a {window}-token window was assumed)"

    @staticmethod
    def _stop_reason_note(response: anthropic.types.Message) -> str:
        """`` (stop_reason=...)`` for a format error on a turn that did not end with end_turn."""
        stop_reason = getattr(response, "stop_reason", None)
        return "" if stop_reason in (None, "end_turn") else f" (stop_reason={stop_reason})"

    def _extract_text(self, response: anthropic.types.Message, max_tokens: int | None = None) -> str:
        """Return the answer text of a Messages API response, or raise an actionable error.

        Only ``text`` blocks are read, joined in order. A model that thinks when the request
        has no ``thinking`` field (claude-sonnet-5, the default) can put a ``thinking`` or
        ``redacted_thinking`` block before the answer; those and any other block type are
        skipped. Types are compared as strings: old SDKs lack the thinking block classes.

        The stop reason is checked first, so a turn cut while thinking gets its own error.
        ``max_tokens`` is the request's (the adapter's when not given); with the context
        limit, it fills in the error of a turn cut at the context window.
        """
        self._check_stop_reason(response, first_not_none(max_tokens, self.max_tokens))
        stop_reason = getattr(response, "stop_reason", None)
        blocks = getattr(response, "content", None) or []
        if not blocks:
            raise ProviderResponseFormatError(f"Empty response (stop_reason={stop_reason})")
        text = "".join(getattr(block, "text", None) or "" for block in blocks if getattr(block, "type", None) == "text")
        if not text.strip():
            block_types = ", ".join(str(getattr(block, "type", type(block).__name__)) for block in blocks)
            raise ProviderResponseFormatError(
                f"Response has no text (stop_reason={stop_reason}, block types: {block_types})"
            )
        return text.strip()

    def _parse_response(self, response, max_tokens: int | None = None) -> Dict[str, Any]:
        """Parse Anthropic response. ``max_tokens`` is the request's (the adapter's when not given)."""
        try:
            raw_content = self._extract_text(response, max_tokens)
            content = raw_content

            # Log the raw response for debugging
            logger.debug("Raw Anthropic response", content=content)

            # Try to extract JSON if wrapped in markdown
            if content.startswith("```json"):
                content = content.replace("```json", "").replace("```", "").strip()
            elif content.startswith("```"):
                content = content.replace("```", "").strip()

            # Clean up control characters that can break JSON parsing
            # Replace newlines and tabs in SQL strings to avoid JSON parsing errors
            import re

            # Drop the indentation after an escaped \n but keep the line break: a -- comment
            # ends there, and a space would make the SQL after it part of the comment
            content = re.sub(r"\\n\s+", r"\\n", content)
            content = re.sub(r"\n\s+", " ", content)  # Replace actual newlines with spaces
            content = re.sub(r"\s+", " ", content)  # Normalize multiple spaces to single space

            result = json.loads(content)

            # Validate required fields
            if not isinstance(result, dict) or "sql" not in result:
                raise ProviderResponseFormatError(
                    f"Response missing required 'sql' field{self._stop_reason_note(response)}"
                )
            # "sql": null is no SQL, like "": the service reports it as no query
            if result["sql"] is None:
                result["sql"] = ""

            # Set defaults
            result.setdefault("explanation", "")
            result.setdefault("confidence", 0.8)

            # Store raw response for debugging/display
            result["_raw_response"] = raw_content

            return result

        except ProviderException:
            raise
        except json.JSONDecodeError as e:
            # Log the problematic content
            # The model output can quote user data: DEBUG only
            logger.debug("JSON parsing failed", content=content, error=str(e))
            raise ProviderResponseFormatError(f"Invalid JSON response{self._stop_reason_note(response)}: {e!s}") from e
        except Exception as e:
            logger.error("Response parsing failed", error=str(e))
            raise ProviderException(f"Failed to parse response: {e!s}")

    @staticmethod
    def _total_tokens(response) -> int:
        usage = response.usage
        return (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "output_tokens", 0) or 0)

    async def _validate_token_count(self, context: QueryContext) -> None:
        """Validate that context doesn't exceed token limits."""
        # Build prompt to count tokens
        prompt = self._build_prompt(context)
        system_prompt = self._get_system_prompt(context.database_type)

        # Count tokens
        prompt_tokens = self.get_token_count(prompt)
        system_tokens = self.get_token_count(system_prompt)
        total_tokens = prompt_tokens + system_tokens

        # Check against limits
        max_context = self.get_max_context_size()
        available_tokens = max_context - context.max_tokens  # Reserve space for response

        if total_tokens > available_tokens:
            message = f"Context too large: {total_tokens} tokens exceeds limit of {available_tokens}"
            raise TokenLimitException(
                message + self._assumed_window_note(), tokens_used=total_tokens, max_tokens=available_tokens
            )

        logger.debug(
            "Token validation passed",
            prompt_tokens=prompt_tokens,
            system_tokens=system_tokens,
            total_tokens=total_tokens,
            available_tokens=available_tokens,
        )

    async def validate_query(self, sql: str, schema_context: str) -> Dict[str, Any]:
        """Validate generated SQL query using Claude."""
        tokens_used = 0
        try:
            validation_prompt = f"""Validate this SQL query against the provided schema.

SQL Query:
{sql}

Database Schema:
{schema_context}

Analyze the query and return a JSON response with:
{{
  "is_valid": true/false,
  "issues": ["list of any issues found"],
  "suggestions": ["list of improvement suggestions"],
  "complexity": "simple/moderate/complex"
}}

Check for:
1. Table and column existence
2. Correct JOIN conditions
3. Valid WHERE clause syntax
4. Appropriate GROUP BY usage
5. Proper aggregate function usage"""

            # The budget of a question asked without one of its own: ProviderConfig, else NLP2SQL_MAX_TOKENS
            _, max_tokens = resolve_max_tokens(provider=self.default_max_tokens)
            message = await self._create_message(
                max_tokens=max_tokens,
                system="You are a SQL validation expert. Analyze the given SQL query and provide validation results in JSON format only.",
                messages=[{"role": "user", "content": validation_prompt}],
            )

            # The tokens are reported so the service can account for every LLM call of a question,
            # also when the answer cannot be read
            usage = getattr(message, "usage", None)
            tokens_used = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "output_tokens", 0) or 0)

            # Parse response
            content = self._extract_text(message, max_tokens)
            if content.startswith("```json"):
                content = content.replace("```json", "").replace("```", "").strip()
            elif content.startswith("```"):
                content = content.replace("```", "").strip()

            # Clean up control characters that can break JSON parsing (same fix as main parsing)
            import re

            content = re.sub(r"\\n\s+", " ", content)  # Replace \n followed by spaces
            content = re.sub(r"\n\s+", " ", content)  # Replace actual newlines
            content = re.sub(r"\s+", " ", content)  # Normalize multiple spaces

            return validation_from_json(content, tokens_used)

        except Exception as e:
            logger.error("Query validation failed", error=str(e))
            result = validation_unavailable(str(e))
            if tokens_used:
                result["_tokens_used"] = tokens_used
            return result
