"""
Circuit Breaker Pattern for External API Resilience.
Phase 3: Prevents cascading failures, protects downstream services, and enables instant local fallback.
"""
import time
import logging
from enum import Enum
from typing import Optional

logger = logging.getLogger("citylinc.circuit_breaker")


class CircuitState(str, Enum):
    CLOSED = "CLOSED"       # Normal operation, traffic allowed
    OPEN = "OPEN"           # Failed, traffic blocked, immediate fallback
    HALF_OPEN = "HALF_OPEN" # Testing recovery with a single probe request


class CircuitBreaker:
    """
    State machine for circuit breaking external APIs (Sarvam, Groq, OpenAI).
    Trips to OPEN on quota exhaustion (402) or repeated server errors (5xx/timeout).
    """

    def __init__(
        self,
        name: str = "external_api",
        failure_threshold: int = 2,
        recovery_timeout: float = 60.0
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.state: CircuitState = CircuitState.CLOSED
        self.failure_count: int = 0
        self.last_failure_time: float = 0.0
        self.last_state_change: float = time.time()
        self.is_quota_exhausted: bool = False
        self.last_status_code: Optional[int] = None
        self.last_error_message: str = ""

    def can_execute(self) -> bool:
        """
        Determines whether an external call should be attempted.
        If OPEN and recovery_timeout has elapsed, transitions to HALF_OPEN.
        """
        now = time.time()
        if self.state == CircuitState.CLOSED:
            return True

        if self.state == CircuitState.OPEN:
            if now - self.last_failure_time >= self.recovery_timeout:
                logger.info(
                    f"[{self.name}] Circuit recovery timeout ({self.recovery_timeout}s) elapsed. "
                    "Transitioning from OPEN to HALF_OPEN probe."
                )
                self.state = CircuitState.HALF_OPEN
                self.last_state_change = now
                return True
            return False

        if self.state == CircuitState.HALF_OPEN:
            # In HALF_OPEN, we allow the probe
            return True

        return True

    def record_success(self) -> None:
        """Records a successful call, resetting circuit to CLOSED."""
        if self.state != CircuitState.CLOSED:
            logger.info(f"[{self.name}] Probe succeeded! Circuit recovered from {self.state} to CLOSED.")
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_state_change = time.time()
        self.is_quota_exhausted = False
        self.last_status_code = None
        self.last_error_message = ""

    def record_failure(self, status_code: Optional[int] = None, error_message: str = "") -> None:
        """
        Records a failed call.
        If status_code is 402 (Payment Required/Quota) or 429/5xx, or failures reach threshold,
        instantly trips circuit to OPEN.
        """
        now = time.time()
        self.failure_count += 1
        self.last_failure_time = now
        self.last_status_code = status_code
        self.last_error_message = error_message or f"HTTP {status_code}"

        # Quota exhaustion (402) trips instantly on 1st occurrence and sets quota flag
        if status_code in (402, 429):
            if status_code == 402:
                self.is_quota_exhausted = True
            instant_trip = True
        else:
            instant_trip = status_code in (503,)

        if instant_trip or self.failure_count >= self.failure_threshold:
            prev_state = self.state
            self.state = CircuitState.OPEN
            self.last_state_change = now
            logger.warning(
                f"[{self.name}] Circuit breaker TRIPPED to OPEN! "
                f"(Reason: status={status_code}, quota_exhausted={self.is_quota_exhausted}, "
                f"failures={self.failure_count}/{self.failure_threshold}, "
                f"err='{error_message}'). Fallback active for {self.recovery_timeout}s."
            )

    def reset(self) -> None:
        """Manually forces the circuit back to CLOSED state."""
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.last_state_change = time.time()
        self.is_quota_exhausted = False
        self.last_status_code = None
        self.last_error_message = ""

    def get_quota_status(self) -> dict:
        """Returns quota & health dictionary for diagnostics and UI."""
        return {
            "name": self.name,
            "state": self.state.value,
            "is_quota_exhausted": self.is_quota_exhausted,
            "last_status_code": self.last_status_code,
            "last_error": self.last_error_message,
            "can_execute": self.can_execute()
        }


# Global circuit breakers for external integrations
sarvam_circuit_breaker = CircuitBreaker("sarvam_api", failure_threshold=2, recovery_timeout=60.0)
groq_circuit_breaker = CircuitBreaker("groq_api", failure_threshold=2, recovery_timeout=30.0)
openai_circuit_breaker = CircuitBreaker("openai_api", failure_threshold=2, recovery_timeout=30.0)
