"""Tests scripts/approve_reviewed_product.py's CLI wiring (fakes the underlying async functions)."""
from __future__ import annotations

import pytest

import scripts.approve_reviewed_product as script_module


def test_approve_invokes_resume_with_parsed_product_id(monkeypatch, capsys):
    # main() is a plain sync function that calls asyncio.run() itself --
    # this test must not be async (pytest-asyncio's own running loop
    # would make main()'s internal asyncio.run() raise).
    captured = {}

    async def fake_resume(product_id):
        captured["product_id"] = product_id
        return f"product_id={product_id} approved and resumed"

    monkeypatch.setattr(script_module, "resume_reviewed_product_async", fake_resume)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py", "approve", "742"])

    script_module.main()

    assert captured["product_id"] == 742
    assert "approved and resumed" in capsys.readouterr().out


def _fake_session_engine(monkeypatch):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())


def test_show_not_found_prints_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(script_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py", "show", "999"])

    script_module.main()

    assert "not found" in capsys.readouterr().out


def test_show_held_product_prints_full_content(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    class _Enum:
        def __init__(self, value):
            self.value = value

    class _FakeProduct:
        id = 802
        status = _Enum("draft")
        category = _Enum("health")
        market = _Enum("international")
        requires_full_review = True
        raw_title = "raw supplier title"
        raw_cost = "10.00"
        currency = "USD"
        raw_image_urls = ["https://cdn.example.com/a.jpg"]
        title = "Resume Drill Health Widget Title"
        bullet_points = ["Supports wellness", "Doctor-inspired design", "Easy to use"]
        seo_search_terms = ["health widget", "wellness gadget"]
        listed_price = "34.99"

    async def fake_get_by_id(session, product_id):
        return _FakeProduct()

    monkeypatch.setattr(script_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py", "show", "802"])

    script_module.main()

    out = capsys.readouterr().out
    assert "Resume Drill Health Widget Title" in out
    assert "Supports wellness" in out
    assert "https://cdn.example.com/a.jpg" in out
    assert "health widget, wellness gadget" in out
    assert "approve 802" in out
    assert "reject 802" in out


def test_reject_invokes_reject_with_parsed_args(monkeypatch, capsys):
    captured = {}

    async def fake_reject(product_id, *, reason):
        captured["product_id"] = product_id
        captured["reason"] = reason
        return f"product_id={product_id} rejected: {reason}"

    monkeypatch.setattr(script_module, "reject_reviewed_product_async", fake_reject)
    monkeypatch.setattr(
        script_module.sys, "argv", ["approve_reviewed_product.py", "reject", "802", "bad claim"]
    )

    script_module.main()

    assert captured["product_id"] == 802
    assert captured["reason"] == "bad claim"
    assert "rejected" in capsys.readouterr().out


def test_missing_command_exits_nonzero(monkeypatch, capsys):
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py"])

    with pytest.raises(SystemExit) as exc_info:
        script_module.main()

    assert exc_info.value.code != 0


def test_list_with_no_products_held_prints_empty_message(monkeypatch, capsys):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    async def fake_list_pending(session, *, limit):
        return []

    monkeypatch.setattr(script_module.product_repo, "list_pending_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py", "list"])

    script_module.main()

    assert "No products currently held" in capsys.readouterr().out


def test_list_with_products_held_prints_each_one(monkeypatch, capsys):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    class _FakeCategory:
        value = "health"

    class _FakeProduct:
        id = 802
        category = _FakeCategory()
        requires_full_review = True
        title = "Resume Drill Health Widget Title"

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    async def fake_list_pending(session, *, limit):
        return [_FakeProduct()]

    monkeypatch.setattr(script_module.product_repo, "list_pending_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_reviewed_product.py", "list"])

    script_module.main()

    out = capsys.readouterr().out
    assert "802" in out
    assert "health" in out
    assert "yes" in out
    assert "Resume Drill Health Widget Title" in out
