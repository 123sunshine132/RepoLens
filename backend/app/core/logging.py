import logging
import re
from typing import Any

import structlog

_SENSITIVE_KEY_PATTERN = re.compile(r"(api[_-]?key|secret|token|password)", re.IGNORECASE)


def _redact_sensitive_values(
    _logger: Any,
    _method_name: str,
    event_dict: structlog.typing.EventDict,
) -> structlog.typing.EventDict:
    """Redact potential secret fields from structured log events."""
    for key, value in list(event_dict.items()):
        if _SENSITIVE_KEY_PATTERN.search(key) and isinstance(value, str) and value:
            event_dict[key] = "***REDACTED***"
    return event_dict


def configure_logging(debug: bool = False) -> None:
    """Configure structlog JSON/console logging with secret redaction."""
    log_level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(level=log_level, format="%(message)s")

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            _redact_sensitive_values,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger."""
    return structlog.get_logger(name)
