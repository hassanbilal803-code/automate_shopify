from app.services.ad_copy_filter import check_ad_copy_compliance


def test_clean_copy_passes():
    result = check_ad_copy_compliance(
        headline="Fast Wireless Charging Pad", body="Charges your phone in under two hours."
    )
    assert result.passed
    assert result.matched_keyword is None


def test_restricted_term_in_headline_caught():
    result = check_ad_copy_compliance(headline="Guaranteed Results in 7 Days", body="Try it today.")
    assert not result.passed
    assert result.matched_keyword == "guaranteed results"


def test_restricted_term_in_body_caught():
    result = check_ad_copy_compliance(headline="New Skincare Serum", body="This miracle cure works instantly.")
    assert not result.passed
    assert result.matched_keyword is not None


def test_personal_attribute_callout_caught():
    result = check_ad_copy_compliance(headline="Are you balding?", body="Try our new formula.")
    assert not result.passed
    assert result.matched_keyword == "are you balding"


def test_custom_keyword_set_respected():
    result = check_ad_copy_compliance(
        headline="Totally normal headline",
        body="Totally normal body copy",
        restricted_keywords=frozenset({"normal"}),
    )
    assert not result.passed
    assert result.matched_keyword == "normal"


def test_does_not_false_positive_on_unrelated_words():
    """Regression, same class of bug fixed in quality_filters.py: word-boundary matching only."""
    result = check_ad_copy_compliance(
        headline="Curated Home Decor Collection", body="Perfect for any living space."
    )
    assert result.passed
