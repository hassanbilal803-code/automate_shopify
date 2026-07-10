"""
Day 6 / Day 26 [CRITICAL]: proves configure_error_tracking() actually
calls sentry_sdk.init() when a DSN is configured (and does nothing
without one) -- the gap this session found was that this call only ever
ran in the FastAPI process, never in the Celery worker process where
nearly all of this app's real logic runs.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.core.error_tracking import configure_error_tracking


class _FakeSettings:
    def __init__(self, *, sentry_dsn, environment="development"):
        self.sentry_dsn = sentry_dsn
        self.environment = environment


def test_configure_error_tracking_initializes_sentry_when_dsn_present(monkeypatch):
    fake_sentry_sdk = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "sentry_sdk", fake_sentry_sdk)

    configure_error_tracking(_FakeSettings(sentry_dsn="https://fake@sentry.example/1", environment="staging"))

    fake_sentry_sdk.init.assert_called_once_with(
        dsn="https://fake@sentry.example/1", environment="staging", traces_sample_rate=0.1
    )


def test_configure_error_tracking_does_nothing_without_dsn(monkeypatch):
    fake_sentry_sdk = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "sentry_sdk", fake_sentry_sdk)

    configure_error_tracking(_FakeSettings(sentry_dsn=None))

    fake_sentry_sdk.init.assert_not_called()
