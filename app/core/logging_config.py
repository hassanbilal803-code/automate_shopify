"""
Day 6 [CRITICAL]: structured JSON logging.

Every module in this codebase logs via stdlib `logging.getLogger(name)`
(see app/tasks/*.py, app/webhooks/*.py, app/services/alerting.py, etc.) --
none of them call structlog directly. `structlog.configure()` on its own
only affects loggers obtained through structlog.get_logger(), so it would
silently do nothing for any of those real call sites. The fix is to make
stdlib logging's own output pass through structlog's JSON renderer, via
`structlog.stdlib.ProcessorFormatter` as the formatter on the root
logger's handler -- every existing `logger.info(...)` call anywhere in
the app then renders as JSON with no change to the call site itself.

Must be called from both the FastAPI process (app/main.py) and the
Celery worker/beat process (app/core/celery_app.py, via the `setup_logging`
signal) -- Celery does not import app.main, and installs its own default
logging config on worker startup unless something connects to that signal
first.
"""
from __future__ import annotations

import logging

import structlog

_SHARED_PROCESSORS = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.processors.add_log_level,
    structlog.stdlib.ExtraAdder(),
]


def configure_logging(level: int = logging.INFO) -> None:
    structlog.configure(
        processors=_SHARED_PROCESSORS + [structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=_SHARED_PROCESSORS,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = logging.StreamHandler()
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(level)
