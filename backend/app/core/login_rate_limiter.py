"""
Phase R2.4: Atomic, Multi-Worker Login Rate Limiting & Brute-Force Protection.

Design:
- Primary Store: Shared Redis (via existing context_engine.conn_manager when REDIS_URL
  is configured and healthy) using atomic Lua scripts so increment, TTL assignment, and
  lockout enforcement have zero race windows across Uvicorn workers.
- Multi-Worker Atomic Fallback: Shared call_storage SQLite WAL table
  (`admin_login_rate_limits`) using explicit `BEGIN IMMEDIATE` write-lock transactions
  when Redis is unconfigured or degraded (unless `ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE=True`,
  or if both Redis and database storage fail, in which case authentication fails closed
  with HTTP 503 Service Unavailable).
- No process-local in-memory counters are used as production protection.
- Throttling error responses and bucket keys never expose usernames or account existence.
"""
from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from backend.app.core.config import ip_matches_allowlist, settings
from backend.app.database.call_storage import call_storage

logger = logging.getLogger("citylinc.admin_auth.ratelimit")

_LUA_CHECK_LOCKS = """
for i = 1, #KEYS do
    local pttl = redis.call('PTTL', KEYS[i])
    if pttl > 0 then
        return {i, math.max(1, math.ceil(pttl / 1000))}
    end
end
return {0, 0}
"""

_LUA_RECORD_BUCKET_FAILURE = """
local cnt = redis.call('INCR', KEYS[1])
if cnt == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
if cnt >= tonumber(ARGV[2]) then
    redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[3]))
    redis.call('DEL', KEYS[1])
    local pttl = redis.call('PTTL', KEYS[2])
    return {cnt, 1, math.max(1, math.ceil(pttl / 1000))}
end
return {cnt, 0, 0}
"""


class LoginProtectionUnavailableError(RuntimeError):
    """Raised when both shared Redis and fallback persistent rate-limit stores fail."""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int = 0
    scope: Optional[str] = None
    backend: str = "sqlite_wal"


@dataclass(frozen=True)
class FailureOutcome:
    pair_fail_count: int
    locked_now: bool
    retry_after_seconds: int = 0
    progressive_delay_seconds: float = 0.0
    scope: Optional[str] = None
    backend: str = "sqlite_wal"


class AdminLoginRateLimiter:
    """
    Concurrency-safe rate limiter across per-IP, per-(account, IP), and bounded
    per-account global scopes.
    """

    @staticmethod
    def _hash_part(value: str) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:24]

    def build_buckets(self, client_ip: str, username: str) -> List[Tuple[str, str, int, int, int]]:
        """
        Returns policy tuples: (scope_name, bucket_key, window_sec, max_attempts, lockout_sec).
        Usernames are canonicalized (strip + lower) and SHA-256 hashed before storage.
        """
        ip_norm = (client_ip or "unknown").strip() or "unknown"
        user_norm = (username or "").strip().lower()
        ip_hash = self._hash_part(ip_norm)
        user_hash = self._hash_part(user_norm)

        window_sec = max(1, int(settings.ADMIN_LOGIN_WINDOW_SECONDS))
        ip_max = max(1, int(settings.ADMIN_LOGIN_IP_MAX_ATTEMPTS))
        pair_max = max(1, int(settings.ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS))
        acct_max = max(1, int(settings.ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS))
        lock_sec = max(1, int(settings.ADMIN_LOGIN_LOCKOUT_SECONDS))
        acct_lock_sec = max(1, int(settings.ADMIN_LOGIN_ACCOUNT_GLOBAL_LOCKOUT_SECONDS))

        buckets: List[Tuple[str, str, int, int, int]] = [
            ("ip", f"ip:{ip_hash}", window_sec, ip_max, lock_sec),
            ("acct_ip", f"acct_ip:{user_hash}:{ip_hash}", window_sec, pair_max, lock_sec),
        ]
        # M-04: Exempt loopback/break-glass ops IPs from cross-IP global account lockout DoS
        # while still enforcing strict per-IP and per-(account, IP) limits everywhere.
        breakglass_ips = list(getattr(settings, "ADMIN_LOGIN_BREAKGLASS_ALLOW_IPS", ["127.0.0.1", "::1"]))
        if not ip_matches_allowlist(ip_norm, breakglass_ips):
            buckets.append(("acct", f"acct:{user_hash}", window_sec, acct_max, acct_lock_sec))
        return buckets

    @staticmethod
    def _get_redis_conn_manager() -> Optional[Any]:
        try:
            from backend.app.services.conversation_context import context_engine
            return getattr(context_engine, "conn_manager", None)
        except Exception:
            return None

    def _get_redis_client(self) -> Tuple[Optional[Any], Optional[Any], bool]:
        """
        Returns (client, conn_manager, redis_expected_and_unavailable).
        """
        mgr = self._get_redis_conn_manager()
        if mgr is not None and getattr(mgr, "is_configured", False):
            client = mgr.get_client()
            if client is not None:
                return client, mgr, False
            return None, mgr, True
        return None, mgr, False

    def compute_progressive_delay(self, pair_fail_count: int) -> float:
        """
        Progressive delay prior to hard lockout:
        - Fails 1..2: 0.0s
        - Fail 3: 0.5s
        - Fail 4: 1.5s
        - Additional fails below threshold scale smoothly up to ADMIN_LOGIN_MAX_DELAY_SECONDS.
        """
        if not settings.ADMIN_LOGIN_PROGRESSIVE_DELAY_ENABLED:
            return 0.0
        if pair_fail_count < 3:
            return 0.0
        max_delay = max(0.0, float(settings.ADMIN_LOGIN_MAX_DELAY_SECONDS))
        delay = min(max_delay, 0.5 * (2 ** (pair_fail_count - 3)))
        return round(delay, 3)

    def check_allowed(self, client_ip: str, username: str, now_ts: Optional[float] = None) -> RateLimitDecision:
        policies = self.build_buckets(client_ip, username)
        lock_keys = [f"citylinc:admin_rl:lock:{bkey}" for _, bkey, _, _, _ in policies]
        scopes = [scope for scope, _, _, _, _ in policies]
        bucket_keys = [bkey for _, bkey, _, _, _ in policies]

        redis_client, mgr, redis_down = self._get_redis_client()
        if redis_client is not None:
            try:
                res = redis_client.eval(_LUA_CHECK_LOCKS, len(lock_keys), *lock_keys)
                if mgr is not None:
                    mgr.record_success()
                idx = int(res[0] or 0)
                retry_after = int(res[1] or 0)
                if idx > 0 and retry_after > 0:
                    scope = scopes[idx - 1] if 1 <= idx <= len(scopes) else "rate_limit"
                    return RateLimitDecision(
                        allowed=False,
                        retry_after_seconds=retry_after,
                        scope=scope,
                        backend="redis",
                    )
                return RateLimitDecision(allowed=True, backend="redis")
            except Exception as exc:
                if mgr is not None:
                    mgr.record_failure(exc)
                redis_down = True
                logger.warning("[LoginRateLimit] Redis check failed (%s); checking fallback policy.", exc)

        if redis_down and settings.ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE:
            raise LoginProtectionUnavailableError(
                "Shared login rate-limit Redis store is unavailable and strict fail-closed mode is enabled."
            )

        try:
            ts = time.time() if now_ts is None else float(now_ts)
            hit = call_storage.check_login_rate_limit(bucket_keys, ts)
            if hit:
                hit_bkey, retry_after = hit
                scope = next((s for s, bk, _, _, _ in policies if bk == hit_bkey), "rate_limit")
                return RateLimitDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                    scope=scope,
                    backend="sqlite_wal",
                )
            return RateLimitDecision(allowed=True, backend="sqlite_wal")
        except Exception as exc:
            logger.error("[LoginRateLimit] Fallback DB rate-limit check failed (%s); failing closed.", exc)
            raise LoginProtectionUnavailableError("Login rate-limit storage unavailable") from exc

    def record_failure(self, client_ip: str, username: str, now_ts: Optional[float] = None) -> FailureOutcome:
        policies = self.build_buckets(client_ip, username)
        redis_client, mgr, redis_down = self._get_redis_client()

        if redis_client is not None:
            try:
                pair_fail_count = 0
                locked_now = False
                max_retry = 0
                triggered_scope: Optional[str] = None
                for scope, bkey, win_sec, max_att, lock_sec in policies:
                    cnt_key = f"citylinc:admin_rl:cnt:{bkey}"
                    lock_key = f"citylinc:admin_rl:lock:{bkey}"
                    res = redis_client.eval(
                        _LUA_RECORD_BUCKET_FAILURE,
                        2,
                        cnt_key,
                        lock_key,
                        int(win_sec),
                        int(max_att),
                        int(lock_sec),
                    )
                    cnt = int(res[0] or 0)
                    is_locked = int(res[1] or 0) == 1
                    retry_after = int(res[2] or 0)
                    if scope == "acct_ip":
                        pair_fail_count = cnt
                    if is_locked:
                        locked_now = True
                        if retry_after > max_retry:
                            max_retry = retry_after
                            triggered_scope = scope
                if mgr is not None:
                    mgr.record_success()
                delay = 0.0 if locked_now else self.compute_progressive_delay(pair_fail_count)
                return FailureOutcome(
                    pair_fail_count=pair_fail_count,
                    locked_now=locked_now,
                    retry_after_seconds=max_retry,
                    progressive_delay_seconds=delay,
                    scope=triggered_scope,
                    backend="redis",
                )
            except Exception as exc:
                if mgr is not None:
                    mgr.record_failure(exc)
                redis_down = True
                logger.warning("[LoginRateLimit] Redis failure recording error (%s); checking fallback policy.", exc)

        if redis_down and settings.ADMIN_LOGIN_RL_FAIL_CLOSED_ON_REDIS_OUTAGE:
            raise LoginProtectionUnavailableError(
                "Shared login rate-limit Redis store is unavailable and strict fail-closed mode is enabled."
            )

        try:
            ts = time.time() if now_ts is None else float(now_ts)
            pair_fail_count, triggered = call_storage.record_login_failure_atomic(policies, ts)
            locked_now = triggered is not None
            delay = 0.0 if locked_now else self.compute_progressive_delay(pair_fail_count)
            return FailureOutcome(
                pair_fail_count=pair_fail_count,
                locked_now=locked_now,
                retry_after_seconds=triggered[1] if triggered else 0,
                progressive_delay_seconds=delay,
                scope=triggered[0] if triggered else None,
                backend="sqlite_wal",
            )
        except Exception as exc:
            logger.error("[LoginRateLimit] Fallback DB failure recording error (%s); failing closed.", exc)
            raise LoginProtectionUnavailableError("Login rate-limit storage unavailable") from exc

    def record_success(self, client_ip: str, username: str) -> None:
        """
        Resets per-(account, IP) and global account counters once the legitimate owner
        successfully authenticates. Leaves per-IP abuse buckets untouched or intact for other users.
        """
        policies = self.build_buckets(client_ip, username)
        acct_buckets = [bkey for scope, bkey, _, _, _ in policies if scope in ("acct_ip", "acct")]

        redis_client, mgr, _ = self._get_redis_client()
        if redis_client is not None:
            try:
                keys_to_del: List[str] = []
                for bkey in acct_buckets:
                    keys_to_del.append(f"citylinc:admin_rl:cnt:{bkey}")
                    keys_to_del.append(f"citylinc:admin_rl:lock:{bkey}")
                if keys_to_del:
                    redis_client.delete(*keys_to_del)
                if mgr is not None:
                    mgr.record_success()
            except Exception as exc:
                if mgr is not None:
                    mgr.record_failure(exc)
                logger.warning("[LoginRateLimit] Redis reset failed (%s); falling back to DB reset.", exc)

        try:
            call_storage.reset_login_rate_limits(acct_buckets)
        except Exception as exc:
            logger.warning("[LoginRateLimit] Fallback DB reset warning: %s", exc)


login_rate_limiter = AdminLoginRateLimiter()
