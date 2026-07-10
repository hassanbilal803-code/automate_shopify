"""
get_settings() is @lru_cache'd by design (Settings should be read once per
process in prod, not re-parsed from the environment on every call). That
means tests that monkeypatch env vars must clear the cache before AND
after, or state leaks between tests in a way that's order-dependent and
confusing to debug. Centralizing it here as an autouse fixture instead of
repeating it in every test module.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
