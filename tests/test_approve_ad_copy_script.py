"""Tests scripts/approve_ad_copy.py's CLI wiring (fakes the underlying async functions)."""
from __future__ import annotations

import pytest

import scripts.approve_ad_copy as script_module


def _fake_session_engine(monkeypatch, *, get_result=None):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def commit(self):
            pass

        async def get(self, model, id_):
            return get_result

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())


def test_list_with_nothing_pending_prints_empty_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_list_pending(session, *, limit):
        return []

    monkeypatch.setattr(script_module.ad_copy_repo, "list_pending_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "list"])

    script_module.main()

    assert "No ad copy currently held for review" in capsys.readouterr().out


def test_list_with_pending_entries_prints_each_one(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    class _FakeComplianceStatus:
        value = "compliant"

    class _FakeEntry:
        id = 55
        product_id = 802
        compliance_status = _FakeComplianceStatus()
        headline = "Regulated Widget Ad"

    async def fake_list_pending(session, *, limit):
        return [_FakeEntry()]

    monkeypatch.setattr(script_module.ad_copy_repo, "list_pending_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "list"])

    script_module.main()

    out = capsys.readouterr().out
    assert "55" in out
    assert "802" in out
    assert "compliant" in out
    assert "Regulated Widget Ad" in out


def test_show_not_found_prints_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch, get_result=None)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "show", "999"])

    script_module.main()

    assert "not found" in capsys.readouterr().out


def test_show_held_ad_copy_prints_full_content(monkeypatch, capsys):
    class _FakeComplianceStatus:
        value = "compliant"

    class _FakeEntry:
        id = 55
        product_id = 802
        compliance_status = _FakeComplianceStatus()
        rewrite_attempts = 1
        requires_full_review = True
        reviewed_at = None
        headline = "Regulated Widget Ad"
        body = "This widget helps with everyday wellness."

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(script_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "show", "55"])

    script_module.main()

    out = capsys.readouterr().out
    assert "Regulated Widget Ad" in out
    assert "This widget helps with everyday wellness." in out
    assert "yes" in out  # requires_full_review
    assert "not yet reviewed" in out
    assert "approve 55" in out


def test_approve_marks_reviewed(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        requires_full_review = True
        reviewed_at = None
        compliance_status = script_module.AdCopyComplianceStatus.COMPLIANT

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    marked = {}

    async def fake_mark_reviewed(session, entry):
        marked["called"] = True

    monkeypatch.setattr(script_module.ad_copy_repo, "mark_reviewed", fake_mark_reviewed)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "approve", "55"])

    script_module.main()

    assert marked["called"] is True
    assert "approved and marked reviewed" in capsys.readouterr().out


def test_approve_not_found_prints_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch, get_result=None)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "approve", "999"])

    script_module.main()

    assert "not found" in capsys.readouterr().out


def test_approve_not_requiring_review_is_a_noop(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        requires_full_review = False
        reviewed_at = None
        compliance_status = script_module.AdCopyComplianceStatus.COMPLIANT

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    def _boom(session, entry):
        raise AssertionError("must not mark reviewed an entry that never required review")

    monkeypatch.setattr(script_module.ad_copy_repo, "mark_reviewed", _boom)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "approve", "55"])

    script_module.main()

    assert "does not require review" in capsys.readouterr().out


def test_approve_already_reviewed_is_a_noop(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        requires_full_review = True
        reviewed_at = "2026-07-10T00:00:00+00:00"
        compliance_status = script_module.AdCopyComplianceStatus.COMPLIANT

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    def _boom(session, entry):
        raise AssertionError("must not re-mark an already-reviewed entry")

    monkeypatch.setattr(script_module.ad_copy_repo, "mark_reviewed", _boom)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "approve", "55"])

    script_module.main()

    assert "already reviewed" in capsys.readouterr().out


def test_missing_command_exits_nonzero(monkeypatch):
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py"])

    with pytest.raises(SystemExit) as exc_info:
        script_module.main()

    assert exc_info.value.code != 0


def test_approve_refuses_a_needs_review_draft(monkeypatch, capsys):
    """
    Approving compliance-violating text as-is would defeat the keyword
    filter -- `approve` must refuse a NEEDS_REVIEW draft and point to
    `rewrite` instead, regardless of requires_full_review.
    """

    class _FakeEntry:
        id = 55
        requires_full_review = False
        reviewed_at = None
        compliance_status = script_module.AdCopyComplianceStatus.NEEDS_REVIEW

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    def _boom(session, entry):
        raise AssertionError("must not mark reviewed a still-violating draft")

    monkeypatch.setattr(script_module.ad_copy_repo, "mark_reviewed", _boom)
    monkeypatch.setattr(script_module.sys, "argv", ["approve_ad_copy.py", "approve", "55"])

    script_module.main()

    out = capsys.readouterr().out
    assert "still violates the keyword filter" in out
    assert "rewrite 55" in out


def test_rewrite_not_found_prints_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch, get_result=None)
    monkeypatch.setattr(
        script_module.sys, "argv", ["approve_ad_copy.py", "rewrite", "999", "New Headline", "New body"]
    )

    script_module.main()

    assert "not found" in capsys.readouterr().out


def test_rewrite_already_reviewed_is_a_noop(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        reviewed_at = "2026-07-10T00:00:00+00:00"

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    def _boom(session, entry, **kwargs):
        raise AssertionError("must not re-rewrite an already-reviewed entry")

    monkeypatch.setattr(script_module.ad_copy_repo, "rewrite_and_mark_reviewed", _boom)
    monkeypatch.setattr(
        script_module.sys, "argv", ["approve_ad_copy.py", "rewrite", "55", "New Headline", "New body"]
    )

    script_module.main()

    assert "already reviewed" in capsys.readouterr().out


def test_rewrite_still_violating_is_refused_and_not_saved(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        reviewed_at = None

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    def _boom(session, entry, **kwargs):
        raise AssertionError("must not save a rewrite that still violates the filter")

    monkeypatch.setattr(script_module.ad_copy_repo, "rewrite_and_mark_reviewed", _boom)
    monkeypatch.setattr(
        script_module.sys,
        "argv",
        ["approve_ad_copy.py", "rewrite", "55", "Guaranteed Cure Headline", "This miracle cure works."],
    )

    script_module.main()

    out = capsys.readouterr().out
    assert "still contains a restricted term" in out
    assert "not saved" in out


def test_rewrite_compliant_text_is_saved_and_marked_reviewed(monkeypatch, capsys):
    class _FakeEntry:
        id = 55
        reviewed_at = None

    _fake_session_engine(monkeypatch, get_result=_FakeEntry())

    captured = {}

    async def fake_rewrite_and_mark_reviewed(session, entry, *, headline, body, compliance_status):
        captured["headline"] = headline
        captured["body"] = body
        captured["compliance_status"] = compliance_status

    monkeypatch.setattr(script_module.ad_copy_repo, "rewrite_and_mark_reviewed", fake_rewrite_and_mark_reviewed)
    monkeypatch.setattr(
        script_module.sys,
        "argv",
        ["approve_ad_copy.py", "rewrite", "55", "Reliable Fast Charger", "Charges your phone efficiently."],
    )

    script_module.main()

    assert captured["headline"] == "Reliable Fast Charger"
    assert captured["body"] == "Charges your phone efficiently."
    assert captured["compliance_status"] == script_module.AdCopyComplianceStatus.COMPLIANT
    assert "rewritten and marked reviewed" in capsys.readouterr().out
