"""Ports (interfaces) for nlp2sql."""

from .ai_provider import (
    AIProviderPort,
    AIProviderType,
    QueryContext,
    QueryResponse,
    checked_validation,
    validation_unavailable,
)
from .cache import CachePort
from .embedding_provider import EmbeddingProviderPort
from .error_classifier import ErrorClassifierPort
from .example_repository import ExampleRepositoryPort
from .query_execution import QueryExecutionPort
from .query_optimizer import OptimizationLevel, OptimizationResult, QueryAnalysis, QueryOptimizerPort
from .query_validator import QueryValidatorPort
from .repair_policy import RepairPolicyPort
from .schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from .schema_strategy import SchemaChunk, SchemaContext, SchemaStrategyPort
from .semantic_resolver import SemanticResolverPort
from .semantic_validator import SemanticValidatorPort

__all__ = [
    # AI Provider
    "AIProviderPort",
    "AIProviderType",
    "QueryContext",
    "QueryResponse",
    "checked_validation",
    "validation_unavailable",
    # Cache
    "CachePort",
    # Embedding Provider
    "EmbeddingProviderPort",
    # Examples
    "ExampleRepositoryPort",
    # Execution and repair
    "QueryExecutionPort",
    "ErrorClassifierPort",
    "RepairPolicyPort",
    # Query Validator
    "QueryValidatorPort",
    # Query Optimizer
    "QueryOptimizerPort",
    "OptimizationLevel",
    "OptimizationResult",
    "QueryAnalysis",
    # Schema Repository
    "SchemaRepositoryPort",
    "TableInfo",
    "SchemaMetadata",
    # Schema Strategy
    "SchemaStrategyPort",
    "SchemaChunk",
    "SchemaContext",
    # Semantic layer
    "SemanticResolverPort",
    "SemanticValidatorPort",
]
