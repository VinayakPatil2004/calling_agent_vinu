"""
Logging configuration for CityLinc AI Voice Agent.
Configures UTF-8 safe console logging on Windows, correlation ID distributed tracing,
and proactive PII / secret redaction filters.
"""
import logging
import sys
import re
import contextvars
from typing import Optional

# Distributed tracing correlation context
correlation_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="")


def set_correlation_id(correlation_id: str) -> None:
    """Sets active request/call correlation ID in thread/asyncio context."""
    correlation_id_ctx.set((correlation_id or "").strip())


def get_correlation_id() -> str:
    """Retrieves active request/call correlation ID."""
    return correlation_id_ctx.get("")


def clear_correlation_id() -> None:
    """Clears active correlation ID."""
    correlation_id_ctx.set("")


class CorrelationIdFilter(logging.Filter):
    """Injects active correlation ID into log records for distributed tracing."""

    def filter(self, record: logging.LogRecord) -> bool:
        cid = getattr(record, "correlation_id", None) or get_correlation_id()
        record.correlation_id = f"[{cid}] " if cid else ""
        return True


class PIISanitizingFilter(logging.Filter):
    """
    Scans log message strings and redacts potential PII (unmasked 10-digit Indian phone numbers)
    and sensitive API tokens before output.
    """
    PHONE_REGEX = re.compile(r'(?<!\d)(?:\+?91[\-\s]?|%2B91)?([6-9]\d{2})\d{4}(\d{3})(?!\d)', re.IGNORECASE)
    TOKEN_REGEX = re.compile(
        r'(Authorization:\s*(?:Basic|Bearer|Token)\s+|Basic\s+|Bearer\s+|api[_\-]?key[\s:=]+|token[\s:=]+|sig[\s:=]+)(?!%)([a-zA-Z0-9_\-\.+/=]{8,})',
        re.IGNORECASE,
    )
    CALLER_QUERY_REGEX = re.compile(r'((?:caller|phone|from)=)(?!%)([^\s&"\']+)', re.IGNORECASE)

    def _sanitize_string(self, text: str) -> str:
        text = self.PHONE_REGEX.sub(r'+91\1XXXXX\2', text)
        text = self.CALLER_QUERY_REGEX.sub(r'\1***REDACTED_PHONE***', text)
        return self.TOKEN_REGEX.sub(r'\1***REDACTED_SECRET***', text)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._sanitize_string(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._sanitize_string(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (self._sanitize_string(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


class SafeStreamWrapper:
    """Wraps a stream to prevent Windows cp1252 UnicodeEncodeErrors when logging Indic scripts."""
    def __init__(self, stream):
        self.stream = stream

    def write(self, msg):
        try:
            self.stream.write(msg)
        except (UnicodeEncodeError, TypeError):
            # Fallback to ascii representation with backslash escapes
            safe_msg = msg.encode('ascii', errors='backslashreplace').decode('ascii')
            self.stream.write(safe_msg)

    def flush(self):
        try:
            self.stream.flush()
        except Exception:
            pass


def setup_logging(level: str = "INFO") -> logging.Logger:
    """Configures structured console logging with utf-8 safety, tracing, and sanitization."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger = logging.getLogger("citylinc")
    if logger.handlers:
        return logger
        
    logger.setLevel(numeric_level)
    handler = logging.StreamHandler(SafeStreamWrapper(sys.stdout))
    handler.addFilter(CorrelationIdFilter())
    handler.addFilter(PIISanitizingFilter())

    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s] %(correlation_id)s%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger


logger = setup_logging()
