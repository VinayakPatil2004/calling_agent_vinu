"""
Circuit Breaker Pattern for External API Resilience.
Phase 3: Prevents cascading failures, protects downstream services, and enables instant local fallback.
Tracks confirmed quota exhaustion distinctly from transient outages or auth errors.
"""
import time
import logging
from enum import Enum
from typing import Any, Optional, Tuple

logger = logging.getLogger("citylinc.circuit_breaker")


class CircuitState(str, Enum):
    CLOSED = "CLOSED"       # Normal operation, traffic allowed
    OPEN = "OPEN"           # Failed, traffic blocked, immediate fallback
    HALF_OPEN = "HALF_OPEN" # Testing recovery with a single probe request


_HTTP_402_QUOTA_MARKERS = (
    "quota",
    "credit",
    "credits",
    "insufficient",
    "exhausted",
    "payment required",
    "payment_required",
    "billing",
    "balance",
    "subscription",
    "out of credit",
    "plan limit",
    "limit reached",
    "quota_exceeded",
    "insufficient_balance",
)

_HTTP_429_EXHAUSTED_CREDITS_MARKERS = (
    "insufficient_quota",
    "insufficient quota",
    "insufficient_credit",
    "insufficient credit",
    "insufficient credits",
    "insufficient_balance",
    "insufficient balance",
    "quota_exhausted",
    "quota exhausted",
    "credit_exhausted",
    "credit exhausted",
    "credits exhausted",
    "credits_exhausted",
    "out of credits",
    "out_of_credits",
    "no credits",
    "no_credits",
    "exhausted credits",
    "zero balance",
    "balance exhausted",
    "billing_hard_limit",
    "credits depleted",
)


def _extract_error_text(value: Any, depth: int = 0) -> str:
    """Safely extracts lowercased text fragments from JSON dicts/lists/strings."""
    if depth > 4 or value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            if isinstance(k, str):
                parts.append(k)
            extracted = _extract_error_text(v, depth + 1)
            if extracted:
                parts.append(extracted)
        return " ".join(parts)
    if isinstance(value, (list, tuple)):
        parts = [_extract_error_text(item, depth + 1) for item in value[:20]]
        return " ".join(p for p in parts if p)
    return ""


def _classify_non_quota_reason(status_code: Optional[int]) -> str:
    """Maps non-quota failure status codes to an explicit open_reason."""
    if status_code in (401, 403):
        return "auth_error"
    if status_code in (400, 404, 422):
        return "invalid_request"
    if status_code == 429:
        return "rate_limited"
    if status_code == 402:
        return "unverified_402"
    if status_code == 504:
        return "timeout"
    if status_code in (500, 502, 503):
        return "server_error"
    if status_code == 200:
        return "malformed_response"
    return "network_error"


def is_confirmed_sarvam_quota_exhaustion(
    status_code: Optional[int],
    response_body: str = "",
    error_message: str = "",
    response_json: Any = None,
) -> Tuple[bool, str]:
    """
    Strictly verifies whether a Sarvam failure response explicitly confirms
    credit/quota exhaustion (never true for 401/403, 5xx, timeouts, network errors,
    generic rate-limit 429, or unverified non-quota responses).
    """
    if status_code not in (402, 429):
        return False, _classify_non_quota_reason(status_code)

    text_parts = []
    json_text = _extract_error_text(response_json)
    if json_text:
        text_parts.append(json_text)
    if isinstance(response_body, str) and response_body.strip():
        text_parts.append(response_body)
    if isinstance(error_message, str) and error_message.strip():
        text_parts.append(error_message)
    haystack = " ".join(text_parts).lower()

    if status_code == 402:
        if any(marker in haystack for marker in _HTTP_402_QUOTA_MARKERS):
            return True, "quota_exhausted"
        return False, "unverified_402"

    # HTTP 429 activates quota_exhausted ONLY when exhausted credits are explicitly confirmed
    if any(marker in haystack for marker in _HTTP_429_EXHAUSTED_CREDITS_MARKERS):
        return True, "quota_exhausted"
    return False, "rate_limited"


class CircuitBreaker:
    """
    State machine for circuit breaking external APIs (Sarvam, Groq, OpenAI).
    Distinguishes confirmed quota exhaustion from transient outages, rate limits, and auth errors.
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
        self.open_reason: Optional[str] = None
        self.quota_exhausted_reason: Optional[str] = None
        self.quota_exhausted_at: Optional[float] = None
        self.last_status_code: Optional[int] = None
        self.last_error_message: str = ""

    @property
    def quota_exhausted(self) -> bool:
        """Explicit quota-exhausted flag alias kept in sync with is_quota_exhausted."""
        return bool(self.is_quota_exhausted)

    @quota_exhausted.setter
    def quota_exhausted(self, value: bool) -> None:
        self.is_quota_exhausted = bool(value)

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
        """Records a successful call, resetting circuit and any quota-exhausted state to CLOSED."""
        if self.state != CircuitState.CLOSED or self.is_quota_exhausted:
            logger.info(f"[{self.name}] Probe succeeded! Circuit recovered from {self.state} to CLOSED.")
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_state_change = time.time()
        self.is_quota_exhausted = False
        self.open_reason = None
        self.quota_exhausted_reason = None
        self.quota_exhausted_at = None
        self.last_status_code = None
        self.last_error_message = ""

    def mark_quota_exhausted(
        self,
        reason: str = "Sarvam quota exhausted",
        status_code: int = 402,
    ) -> None:
        """Explicitly activates confirmed quota-exhausted state and trips the breaker OPEN."""
        now = time.time()
        self.is_quota_exhausted = True
        self.open_reason = "quota_exhausted"
        self.quota_exhausted_reason = reason
        self.quota_exhausted_at = now
        self.last_status_code = status_code
        self.last_error_message = reason
        self.last_failure_time = now
        self.last_state_change = now
        self.failure_count = max(self.failure_count + 1, self.failure_threshold)
        self.state = CircuitState.OPEN
        logger.warning(
            "[%s] Confirmed quota exhaustion active (status=%s reason='%s').",
            self.name,
            status_code,
            reason,
        )

    def reset_quota_exhausted(self, reason: str = "manual_reset", reset_circuit: bool = True) -> None:
        """
        Controlled reset/recovery mechanism when Sarvam credits are replenished
        or configuration is explicitly reset.
        """
        self.is_quota_exhausted = False
        self.quota_exhausted_reason = None
        self.quota_exhausted_at = None
        if reset_circuit:
            self.state = CircuitState.CLOSED
            self.failure_count = 0
            self.last_failure_time = 0.0
            self.open_reason = None
            self.last_status_code = None
            self.last_error_message = ""
        elif self.open_reason == "quota_exhausted":
            self.open_reason = None
        self.last_state_change = time.time()
        logger.info("[%s] Quota-exhausted state reset (%s). Sarvam primary restored.", self.name, reason)

    def record_failure(
        self,
        status_code: Optional[int] = None,
        error_message: str = "",
        quota_exhausted: Optional[bool] = None,
        reason: Optional[str] = None,
    ) -> None:
        """
        Records a failed call.
        Only verified quota exhaustion (confirmed HTTP 402 or explicit exhausted-credits 429)
        sets is_quota_exhausted=True. Generic 429 rate-limits, 401/403, 5xx, timeouts,
        and network errors trip or count toward OPEN without setting quota_exhausted.
        """
        now = time.time()
        self.failure_count += 1
        self.last_failure_time = now
        self.last_status_code = status_code
        self.last_error_message = error_message or (f"HTTP {status_code}" if status_code is not None else "Unknown error")

        detected_quota, detected_reason = is_confirmed_sarvam_quota_exhaustion(
            status_code=status_code,
            error_message=self.last_error_message,
        )
        if quota_exhausted is not None:
            confirmed_quota = bool(quota_exhausted) and status_code in (402, 429)
        else:
            confirmed_quota = detected_quota

        effective_reason = reason or ("quota_exhausted" if confirmed_quota else detected_reason)

        if confirmed_quota:
            self.is_quota_exhausted = True
            self.quota_exhausted_reason = self.last_error_message or effective_reason
            self.quota_exhausted_at = now
            self.open_reason = "quota_exhausted"
            instant_trip = True
        else:
            instant_trip = status_code in (429, 503)

        if instant_trip or self.failure_count >= self.failure_threshold:
            self.state = CircuitState.OPEN
            self.last_state_change = now
            if not confirmed_quota:
                self.open_reason = effective_reason
            logger.warning(
                f"[{self.name}] Circuit breaker TRIPPED to OPEN! "
                f"(Reason: {effective_reason}, status={status_code}, quota_exhausted={self.is_quota_exhausted}, "
                f"failures={self.failure_count}/{self.failure_threshold}, "
                f"err='{error_message}'). Fallback active for {self.recovery_timeout}s."
            )

    def reset(self) -> None:
        """Manually forces the circuit back to CLOSED state and clears quota exhaustion."""
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.last_state_change = time.time()
        self.is_quota_exhausted = False
        self.open_reason = None
        self.quota_exhausted_reason = None
        self.quota_exhausted_at = None
        self.last_status_code = None
        self.last_error_message = ""

    def get_quota_status(self) -> dict:
        """Returns quota & health dictionary for diagnostics and UI."""
        return {
            "name": self.name,
            "state": self.state.value,
            "is_quota_exhausted": self.is_quota_exhausted,
            "quota_exhausted": self.is_quota_exhausted,
            "open_reason": self.open_reason,
            "quota_exhausted_reason": self.quota_exhausted_reason,
            "quota_exhausted_at": self.quota_exhausted_at,
            "last_status_code": self.last_status_code,
            "last_error": self.last_error_message,
            "can_execute": self.can_execute()
        }


# Global circuit breakers for external integrations
sarvam_circuit_breaker = CircuitBreaker("sarvam_api", failure_threshold=2, recovery_timeout=60.0)
groq_circuit_breaker = CircuitBreaker("groq_api", failure_threshold=2, recovery_timeout=30.0)
openai_circuit_breaker = CircuitBreaker("openai_api", failure_threshold=2, recovery_timeout=30.0)
