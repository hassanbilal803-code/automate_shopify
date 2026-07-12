"""Tests scripts/discover_products.py's CLI wiring: the interactive prompt, --count
override, and result summary -- fakes the underlying discovery async function."""
from __future__ import annotations

import scripts.discover_products as script_module


class _FakeSettings:
    product_discovery_max_new_products_per_run = 20


def test_count_flag_skips_prompt_and_uses_given_count(monkeypatch, capsys):
    captured = {}

    async def fake_discover(*, max_new_products):
        captured["max_new_products"] = max_new_products
        return {"google_trends": 2, "web_trend_search": 1}

    def _boom_input(prompt):
        raise AssertionError("should not prompt when --count is given")

    monkeypatch.setattr(script_module, "_discover_trending_products_async", fake_discover)
    monkeypatch.setattr("builtins.input", _boom_input)
    monkeypatch.setattr(script_module.sys, "argv", ["discover_products.py", "--count", "5"])

    script_module.main()

    assert captured["max_new_products"] == 5
    out = capsys.readouterr().out
    assert "Created and enqueued 3 product(s)" in out
    assert "google_trends: 2" in out
    assert "web_trend_search: 1" in out


def test_no_count_flag_prompts_interactively(monkeypatch, capsys):
    captured = {}

    async def fake_discover(*, max_new_products):
        captured["max_new_products"] = max_new_products
        return {"google_trends": 0}

    monkeypatch.setattr(script_module, "_discover_trending_products_async", fake_discover)
    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("builtins.input", lambda prompt: "7")
    monkeypatch.setattr(script_module.sys, "argv", ["discover_products.py"])

    script_module.main()

    assert captured["max_new_products"] == 7


def test_blank_prompt_response_uses_settings_default(monkeypatch, capsys):
    captured = {}

    async def fake_discover(*, max_new_products):
        captured["max_new_products"] = max_new_products
        return {}

    monkeypatch.setattr(script_module, "_discover_trending_products_async", fake_discover)
    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(script_module.sys, "argv", ["discover_products.py"])

    script_module.main()

    assert captured["max_new_products"] == 20


def test_non_numeric_prompt_response_falls_back_to_default(monkeypatch, capsys):
    captured = {}

    async def fake_discover(*, max_new_products):
        captured["max_new_products"] = max_new_products
        return {}

    monkeypatch.setattr(script_module, "_discover_trending_products_async", fake_discover)
    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr("builtins.input", lambda prompt: "a lot please")
    monkeypatch.setattr(script_module.sys, "argv", ["discover_products.py"])

    script_module.main()

    assert captured["max_new_products"] == 20
    assert "using the default of 20" in capsys.readouterr().out


def test_zero_candidates_prints_helpful_message(monkeypatch, capsys):
    async def fake_discover(*, max_new_products):
        return {"google_trends": 0, "web_trend_search": 0}

    monkeypatch.setattr(script_module, "_discover_trending_products_async", fake_discover)
    monkeypatch.setattr(script_module.sys, "argv", ["discover_products.py", "--count", "10"])

    script_module.main()

    out = capsys.readouterr().out
    assert "No candidates cleared" in out
