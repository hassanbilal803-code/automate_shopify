"""
Day 6 [CRITICAL]: proves stdlib `logging.getLogger(...)` calls -- the way
every module in this codebase actually logs -- render as structured JSON
once `configure_logging()` has run, not the plain text stdlib's default
formatter would otherwise produce.
"""
from __future__ import annotations

import json
import logging

from app.core.logging_config import configure_logging


def test_stdlib_logger_emits_structured_json(capsys):
    configure_logging()

    logger = logging.getLogger("tasks.whatsapp")
    logger.info("order_id=%s state-change ack sent (%s)", 42, "confirm_order")

    captured = capsys.readouterr()
    line = captured.err.strip() or captured.out.strip()

    payload = json.loads(line)
    assert payload["event"] == "order_id=42 state-change ack sent (confirm_order)"
    assert payload["level"] == "info"
    assert payload["logger"] == "tasks.whatsapp"
    assert "timestamp" in payload


def test_stdlib_logger_below_configured_level_is_suppressed(capsys):
    configure_logging(level=logging.WARNING)

    logger = logging.getLogger("tasks.whatsapp")
    logger.info("this should not be emitted at WARNING level")

    captured = capsys.readouterr()
    assert captured.err.strip() == ""
    assert captured.out.strip() == ""

    # Reset back to INFO so this test doesn't leak its level into others.
    configure_logging(level=logging.INFO)
