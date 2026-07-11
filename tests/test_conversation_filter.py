from app.services.conversation_filter import check_conversation_reply_compliance


def test_clean_reply_passes():
    result = check_conversation_reply_compliance(reply="Your order usually ships within 3-5 business days.")
    assert result.passed
    assert result.matched_keyword is None


def test_refund_promise_caught():
    result = check_conversation_reply_compliance(reply="Sure, I'll issue a full refund right away.")
    assert not result.passed
    # "refund" and "full refund" both match here -- frozenset iteration
    # order isn't guaranteed, so either is a correct detection.
    assert result.matched_keyword in {"refund", "full refund"}


def test_guarantee_caught():
    result = check_conversation_reply_compliance(reply="This is 100% guaranteed to work for you.")
    assert not result.passed
    assert result.matched_keyword is not None


def test_discount_promise_caught():
    result = check_conversation_reply_compliance(reply="I can give you a discount on your next order.")
    assert not result.passed
    assert result.matched_keyword == "discount"


def test_custom_keyword_set_respected():
    result = check_conversation_reply_compliance(
        reply="Totally normal reply text", restricted_keywords=frozenset({"normal"})
    )
    assert not result.passed
    assert result.matched_keyword == "normal"


def test_does_not_false_positive_on_unrelated_words():
    """Regression, same class of bug the word-boundary matcher already fixes elsewhere."""
    result = check_conversation_reply_compliance(
        reply="This product is curated for everyday use and ships quickly."
    )
    assert result.passed
