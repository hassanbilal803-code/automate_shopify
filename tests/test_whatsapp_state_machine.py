from datetime import datetime, timedelta, timezone

import pytest

from app.services.whatsapp_state_machine import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    Intent,
    OutboundKind,
    ReplyAction,
    classify_button_reply,
    classify_free_text_reply,
    decide_next_action,
    decide_outbound_reply_kind,
    is_within_session_window,
)


class TestClassifyButtonReply:
    def test_confirm_button_full_confidence(self):
        result = classify_button_reply("confirm_order")
        assert result.intent == Intent.CONFIRM
        assert result.confidence == 1.0

    def test_cancel_button_full_confidence(self):
        result = classify_button_reply("cancel_order")
        assert result.intent == Intent.CANCEL
        assert result.confidence == 1.0

    def test_unknown_button_id(self):
        result = classify_button_reply("some_other_button")
        assert result.intent == Intent.UNKNOWN
        assert result.confidence == 0.0

    def test_case_and_whitespace_insensitive(self):
        result = classify_button_reply("  CONFIRM_ORDER  ")
        assert result.intent == Intent.CONFIRM


class TestClassifyFreeText:
    @pytest.mark.parametrize("text", ["confirm", "yes", "haan", "g", "theek hai", "Confirmed"])
    def test_exact_confirm_keywords_high_confidence(self, text):
        result = classify_free_text_reply(text)
        assert result.intent == Intent.CONFIRM
        assert result.confidence >= DEFAULT_CONFIDENCE_THRESHOLD

    @pytest.mark.parametrize("text", ["cancel", "no", "nahi", "cancel karo"])
    def test_exact_cancel_keywords_high_confidence(self, text):
        result = classify_free_text_reply(text)
        assert result.intent == Intent.CANCEL
        assert result.confidence >= DEFAULT_CONFIDENCE_THRESHOLD

    def test_keyword_embedded_in_longer_message_lower_confidence(self):
        result = classify_free_text_reply("yes please confirm this for me thanks")
        assert result.intent == Intent.CONFIRM
        assert result.confidence < 1.0

    def test_contradictory_signal_is_unknown_low_confidence(self):
        result = classify_free_text_reply("confirm ya cancel kr dein?")
        assert result.intent == Intent.UNKNOWN
        assert result.confidence < DEFAULT_CONFIDENCE_THRESHOLD

    def test_empty_text_is_unknown(self):
        result = classify_free_text_reply("   ")
        assert result.intent == Intent.UNKNOWN
        assert result.confidence == 0.0

    def test_unrelated_text_is_unknown(self):
        result = classify_free_text_reply("what time will it arrive?")
        assert result.intent == Intent.UNKNOWN
        assert result.confidence == 0.0

    @pytest.mark.parametrize(
        "text",
        [
            "not sure, maybe later?",  # "no" must not match inside "not"
            "I don't know what to do",  # "no" must not match inside "know"
            "call me now please",  # "no" must not match inside "now"
            "still charging the battery",  # "g" must not match inside "charging"
        ],
    )
    def test_keyword_does_not_false_positive_inside_unrelated_words(self, text):
        result = classify_free_text_reply(text)
        assert result.intent == Intent.UNKNOWN
        assert result.confidence == 0.0


class TestSessionWindow:
    def test_no_prior_message_is_outside_window(self):
        assert is_within_session_window(None, now=datetime.now(timezone.utc)) is False

    def test_recent_message_is_within_window(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        last = now - timedelta(hours=1)
        assert is_within_session_window(last, now=now) is True

    def test_exactly_24h_is_within_window(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        last = now - timedelta(hours=24)
        assert is_within_session_window(last, now=now) is True

    def test_over_24h_is_outside_window(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        last = now - timedelta(hours=24, seconds=1)
        assert is_within_session_window(last, now=now) is False

    def test_decide_outbound_reply_kind_matches_window(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        assert decide_outbound_reply_kind(now - timedelta(hours=1), now=now) == OutboundKind.FREE_TEXT
        assert decide_outbound_reply_kind(now - timedelta(hours=25), now=now) == OutboundKind.TEMPLATE_REQUIRED
        assert decide_outbound_reply_kind(None, now=now) == OutboundKind.TEMPLATE_REQUIRED


class TestDecideNextAction:
    def _classification(self, intent, confidence):
        from app.services.whatsapp_state_machine import ClassificationResult

        return ClassificationResult(intent=intent, confidence=confidence)

    def test_high_confidence_confirm(self):
        action = decide_next_action(
            order_is_pending_confirmation=True, classification=self._classification(Intent.CONFIRM, 1.0)
        )
        assert action == ReplyAction.CONFIRM_ORDER

    def test_high_confidence_cancel(self):
        action = decide_next_action(
            order_is_pending_confirmation=True, classification=self._classification(Intent.CANCEL, 0.95)
        )
        assert action == ReplyAction.CANCEL_ORDER

    def test_below_threshold_routes_to_human_even_if_confirm(self):
        action = decide_next_action(
            order_is_pending_confirmation=True, classification=self._classification(Intent.CONFIRM, 0.5)
        )
        assert action == ReplyAction.ROUTE_TO_HUMAN

    def test_unknown_intent_routes_to_human(self):
        action = decide_next_action(
            order_is_pending_confirmation=True, classification=self._classification(Intent.UNKNOWN, 0.9)
        )
        assert action == ReplyAction.ROUTE_TO_HUMAN

    def test_order_not_pending_confirmation_is_ignored(self):
        action = decide_next_action(
            order_is_pending_confirmation=False, classification=self._classification(Intent.CONFIRM, 1.0)
        )
        assert action == ReplyAction.IGNORE

    def test_custom_threshold_respected(self):
        action = decide_next_action(
            order_is_pending_confirmation=True,
            classification=self._classification(Intent.CONFIRM, 0.9),
            confidence_threshold=0.95,
        )
        assert action == ReplyAction.ROUTE_TO_HUMAN
