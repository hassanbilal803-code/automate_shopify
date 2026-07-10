"""
Day 6/29-adjacent: `.env.example` is documented (BLOCKED-ON-HUMAN #4 in
STATUS.md) as "every var name the vault needs to inject" -- a claim this
session's "keep auditing" pass found was false for 18 settings that had
drifted out of sync since they were added to app/core/config.py. This
guards against the same drift silently reappearing: every `Settings`
field's env alias must have a line in `.env.example`, and vice versa.
"""
from __future__ import annotations

from pathlib import Path

from app.core.config import Settings

_ENV_EXAMPLE_PATH = Path(__file__).resolve().parent.parent / ".env.example"


def _env_example_keys() -> set[str]:
    keys = set()
    for line in _ENV_EXAMPLE_PATH.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        keys.add(stripped.split("=", 1)[0])
    return keys


def test_every_settings_alias_is_documented_in_env_example():
    settings_aliases = {field.alias for field in Settings.model_fields.values() if field.alias}
    documented = _env_example_keys()

    missing = settings_aliases - documented
    assert not missing, f"Settings field(s) missing from .env.example: {sorted(missing)}"


def test_env_example_has_no_stale_entries_not_in_settings():
    settings_aliases = {field.alias for field in Settings.model_fields.values() if field.alias}
    documented = _env_example_keys()

    stale = documented - settings_aliases
    assert not stale, f".env.example entry(ies) with no matching Settings field: {sorted(stale)}"
