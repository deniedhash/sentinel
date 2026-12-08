import logging
import re

import structlog

_SECRET_PATTERNS = [
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED]"),
    (re.compile(r"\bsk-[0-9A-Za-z_\-]{12,}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[0-9A-Za-z._~+/=\-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)((?:x-goog-)?api[_-]?key|authorization|private-token)(['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"),
     r"\1\2[REDACTED]"),
]


def redact(text: str) -> str:
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def redact_secrets(_logger, _method, event_dict):
    """Last-line defence: mask credential-shaped strings (incl. rendered tracebacks) before output."""
    return {k: redact(v) if isinstance(v, str) else v for k, v in event_dict.items()}


def configure_logging(level: str = "INFO") -> None:
    """JSON structured logs. Callers must not log source code or secrets."""
    logging.basicConfig(level=level.upper(), format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.format_exc_info,
            redact_secrets,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = "sentinel"):
    return structlog.get_logger(name)
