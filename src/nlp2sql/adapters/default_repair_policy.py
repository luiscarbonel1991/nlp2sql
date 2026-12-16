"""Default repair policy for execution-aware query generation."""

from __future__ import annotations

from ..core.entities import DatabaseType, ExecutionErrorInfo, RepairDecision
from ..core.statement_timeout import TIMEOUTS_REPAIRED
from ..ports.repair_policy import RepairPolicyPort

# Each query that times out keeps the database busy for the whole statement timeout
MAX_TIMEOUT_REPAIRS = 1


class DefaultRepairPolicy(RepairPolicyPort):
    """Retry only for errors likely to be fixed by regeneration.

    A timeout is repaired once per question: when ``error.metadata["timeouts_repaired"]``,
    which QueryGenerationService fills in, says that an earlier timeout of the question was
    already repaired, a new one is not. Other errors are repaired until ``max_attempts``.
    """

    def __init__(self, max_attempts: int = 2):
        self.max_attempts = max_attempts

    def decide(
        self,
        error: ExecutionErrorInfo,
        database_type: DatabaseType,
        attempt: int,
    ) -> RepairDecision:
        del database_type

        if attempt >= self.max_attempts:
            return RepairDecision(
                should_retry=False,
                max_attempts=self.max_attempts,
                reason="repair_attempt_limit_reached",
            )

        if not error.retryable:
            return RepairDecision(
                should_retry=False,
                max_attempts=self.max_attempts,
                reason=f"non_retryable:{error.category}",
            )

        if error.category == "timeout" and error.metadata.get(TIMEOUTS_REPAIRED, 0) >= MAX_TIMEOUT_REPAIRS:
            return RepairDecision(
                should_retry=False,
                max_attempts=self.max_attempts,
                reason="timeout_repair_limit_reached",
            )

        return RepairDecision(
            should_retry=True,
            max_attempts=self.max_attempts,
            reason=f"retryable:{error.category}",
        )
